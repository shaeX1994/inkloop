"""飞书多维表格选题库读写；只接受固定字段和完整分页。"""

from __future__ import annotations

import re
import time
from math import isfinite
from typing import Any
from urllib.parse import quote, urlencode

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictInt, ValidationError

from inkloop.adapters.feishu import FeishuError, FeishuNotifier
from inkloop.adapters.http import request_json
from inkloop.ports import RemoteTopic

_STATUS_FROM_REMOTE = {
    "待写": "pending",
    "写作中": "writing",
    "待审": "awaiting_review",
    "修改中": "revising",
    "已定稿": "approved",
    "已存草稿": "drafted",
    "废弃": "discarded",
}
_STATUS_TO_REMOTE = {value: key for key, value in _STATUS_FROM_REMOTE.items()}
_TOKEN = re.compile(r"[A-Za-z0-9_]+")
_RETRY_CODES = {1254290, 1254291, 1254607, 1255040}
_MAX_ATTEMPTS = 3
_TOKEN_EXPIRED = 99991663


class _Envelope(BaseModel):
    model_config = ConfigDict(strict=True)
    code: StrictInt
    data: dict[str, Any] | None = None


class _Page(BaseModel):
    model_config = ConfigDict(strict=True)
    items: list[dict[str, Any]]
    has_more: bool
    page_token: str | None = None


class _Fields(BaseModel):
    model_config = ConfigDict(strict=True)
    topic_id: Any = Field(default=None, alias="记录 ID")
    title: Any = Field(alias="选题")
    priority: int | float = Field(alias="优先级")
    source: Any = Field(default=None, alias="来源")
    status: Any = Field(alias="状态")


def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                raise FeishuError("飞书选题文本字段格式无效")
        return "".join(parts)
    if value is None:
        return ""
    raise FeishuError("飞书选题文本字段格式无效")


def _record(item: object) -> RemoteTopic:
    if not isinstance(item, dict) or not isinstance(item.get("fields"), dict):
        raise FeishuError("飞书选题记录格式无效")
    record_id = item.get("record_id")
    try:
        fields = _Fields.model_validate(item["fields"])
    except ValidationError:
        raise FeishuError("飞书选题字段格式无效") from None
    if not isinstance(record_id, str) or not record_id:
        raise FeishuError("飞书选题记录缺少 ID")
    priority = fields.priority
    if not isfinite(priority) or int(priority) != priority:
        raise FeishuError("飞书选题优先级必须为整数")
    status = _STATUS_FROM_REMOTE.get(_text(fields.status))
    if status is None:
        raise FeishuError("飞书选题状态不在已知列表中")
    topic_id = _text(fields.topic_id) or None
    source = _text(fields.source) or None
    return RemoteTopic(record_id, topic_id, _text(fields.title), int(priority), source, status)


class FeishuTopicLibrary:
    def __init__(self, app_id: str, app_secret: SecretStr, base_token: str, table_id: str) -> None:
        if not _TOKEN.fullmatch(base_token) or not _TOKEN.fullmatch(table_id):
            raise ValueError("飞书选题库 token 格式无效")
        self._auth = FeishuNotifier(app_id, app_secret)
        self._url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base_token}/tables/{table_id}/records"

    def _call(
        self, url: str, *, method: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        refreshed = False
        for attempt in range(_MAX_ATTEMPTS):
            headers = {"Authorization": f"Bearer {self._auth._access_token().get_secret_value()}"}
            raw = request_json(
                url, payload, method=method, headers=headers, timeout=30, retries=2, backoff=1
            )
            try:
                response = _Envelope.model_validate(raw)
            except ValidationError:
                raise FeishuError("飞书选题库响应格式无效") from None
            code = response.code
            if code == 0:
                if response.data is None:
                    raise FeishuError("飞书选题库响应缺少数据")
                return response.data
            if code == _TOKEN_EXPIRED and not refreshed:
                self._auth._token = None
                refreshed = True
                continue
            if code in _RETRY_CODES and attempt < _MAX_ATTEMPTS - 1:
                time.sleep(attempt + 1)
                continue
            raise FeishuError(f"飞书选题库请求失败（code={code}）")
        raise AssertionError("unreachable")  # pragma: no cover

    def list_topics(self) -> list[RemoteTopic]:
        topics: list[RemoteTopic] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        while True:
            query = {"page_size": "100"}
            if page_token is not None:
                query["page_token"] = page_token
            data = self._call(f"{self._url}?{urlencode(query)}", method="GET")
            try:
                page = _Page.model_validate(data)
            except ValidationError:
                raise FeishuError("飞书选题库分页响应不完整") from None
            topics.extend(_record(item) for item in page.items)
            if not page.has_more:
                return topics
            next_token = page.page_token
            if not isinstance(next_token, str) or not next_token or next_token in seen_tokens:
                raise FeishuError("飞书选题库分页游标无效")
            seen_tokens.add(next_token)
            page_token = next_token

    def update_topic(self, record_id: str, topic_id: str, status: str | None) -> None:
        remote_status = _STATUS_TO_REMOTE.get(status) if status is not None else None
        if (status is not None and remote_status is None) or not record_id:
            raise ValueError("飞书选题回写参数无效")
        fields = {"记录 ID": topic_id}
        if remote_status is not None:
            fields["状态"] = remote_status
        self._call(
            f"{self._url}/{quote(record_id, safe='')}",
            method="PUT",
            payload={"fields": fields},
        )
