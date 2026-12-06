"""飞书多维表格选题库读写；只接受固定字段和完整分页。"""

from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import quote, urlencode

from pydantic import SecretStr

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
    fields = item["fields"]
    if not isinstance(record_id, str) or not record_id:
        raise FeishuError("飞书选题记录缺少 ID")
    priority = fields.get("优先级", 0)
    if priority is None:
        priority = 0
    if isinstance(priority, bool) or not isinstance(priority, (int, float)):
        raise FeishuError("飞书选题优先级必须为整数")
    if isinstance(priority, float) and not priority.is_integer():
        raise FeishuError("飞书选题优先级必须为整数")
    status = _STATUS_FROM_REMOTE.get(_text(fields.get("状态")))
    if status is None:
        raise FeishuError("飞书选题状态不在已知列表中")
    topic_id = _text(fields.get("记录 ID")) or None
    source = _text(fields.get("来源")) or None
    return RemoteTopic(
        record_id, topic_id, _text(fields.get("选题")), int(priority), source, status
    )


class FeishuTopicLibrary:
    def __init__(self, app_id: str, app_secret: SecretStr, base_token: str, table_id: str) -> None:
        if not _TOKEN.fullmatch(base_token) or not _TOKEN.fullmatch(table_id):
            raise ValueError("飞书选题库 token 格式无效")
        self._auth = FeishuNotifier(app_id, app_secret)
        self._url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base_token}/tables/{table_id}/records"

    def _call(
        self, url: str, *, method: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._auth._access_token().get_secret_value()}"}
        for attempt in range(_MAX_ATTEMPTS):
            response = request_json(
                url, payload, method=method, headers=headers, timeout=30, retries=2, backoff=1
            )
            code = response.get("code")
            if code == 0:
                data = response.get("data")
                if not isinstance(data, dict):
                    raise FeishuError("飞书选题库响应缺少数据")
                return data
            if code in _RETRY_CODES and attempt < _MAX_ATTEMPTS - 1:
                time.sleep(attempt + 1)
                continue
            raise FeishuError(
                f"飞书选题库请求失败（code={code if isinstance(code, int) else '未知'}）"
            )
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
            items, has_more = data.get("items"), data.get("has_more")
            if not isinstance(items, list) or not isinstance(has_more, bool):
                raise FeishuError("飞书选题库分页响应不完整")
            topics.extend(_record(item) for item in items)
            if not has_more:
                return topics
            next_token = data.get("page_token")
            if not isinstance(next_token, str) or not next_token or next_token in seen_tokens:
                raise FeishuError("飞书选题库分页游标无效")
            seen_tokens.add(next_token)
            page_token = next_token

    def update_topic(self, record_id: str, topic_id: str, status: str) -> None:
        remote_status = _STATUS_TO_REMOTE.get(status)
        if remote_status is None or not record_id:
            raise ValueError("飞书选题回写参数无效")
        self._call(
            f"{self._url}/{quote(record_id, safe='')}",
            method="PUT",
            payload={"fields": {"记录 ID": topic_id, "状态": remote_status}},
        )
