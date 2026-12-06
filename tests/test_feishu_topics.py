"""飞书选题库分页、字段解析及重试均用假响应验证。"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from inkloop.adapters.feishu import FeishuError, FeishuNotifier
from inkloop.adapters.feishu_topics import FeishuTopicLibrary


def _library(monkeypatch: pytest.MonkeyPatch) -> FeishuTopicLibrary:
    monkeypatch.setattr(FeishuNotifier, "_access_token", lambda self: SecretStr("test-token"))
    return FeishuTopicLibrary("app", SecretStr("test-secret"), "base123", "table123")


def test_all_pages_are_loaded_and_text_fields_normalized(monkeypatch: pytest.MonkeyPatch) -> None:
    library = _library(monkeypatch)
    urls: list[str] = []

    def fake_request(url: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        urls.append(url)
        if len(urls) == 1:
            return {
                "code": 0,
                "data": {
                    "items": [
                        {
                            "record_id": "rec-a",
                            "fields": {
                                "选题": [{"text": "第一篇"}],
                                "优先级": 5.0,
                                "来源": "用户",
                                "状态": "待写",
                            },
                        }
                    ],
                    "has_more": True,
                    "page_token": "next page",
                },
            }
        return {
            "code": 0,
            "data": {
                "items": [
                    {
                        "record_id": "rec-b",
                        "fields": {
                            "记录 ID": "existing-id",
                            "选题": "第二篇",
                            "优先级": 2,
                            "状态": ["废弃"],
                        },
                    }
                ],
                "has_more": False,
            },
        }

    monkeypatch.setattr("inkloop.adapters.feishu_topics.request_json", fake_request)
    records = library.list_topics()
    assert len(records) == 2
    assert (records[0].record_id, records[0].title, records[0].priority) == (
        "rec-a",
        "第一篇",
        5,
    )
    assert (records[1].topic_id, records[1].status) == ("existing-id", "discarded")
    assert "page_token=next+page" in urls[1]


def test_incomplete_pagination_and_bad_field_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    library = _library(monkeypatch)
    monkeypatch.setattr(
        "inkloop.adapters.feishu_topics.request_json",
        lambda *args, **kwargs: {"code": 0, "data": {"items": [], "has_more": True}},
    )
    with pytest.raises(FeishuError, match="分页游标"):
        library.list_topics()

    monkeypatch.setattr(
        "inkloop.adapters.feishu_topics.request_json",
        lambda *args, **kwargs: {
            "code": 0,
            "data": {
                "items": [
                    {"record_id": "rec-a", "fields": {"选题": "题", "优先级": 1.5, "状态": "待写"}}
                ],
                "has_more": False,
            },
        },
    )
    with pytest.raises(FeishuError, match="优先级"):
        library.list_topics()


def test_status_write_is_idempotent_and_api_limit_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    library = _library(monkeypatch)
    calls: list[tuple[str, dict[str, Any] | None]] = []

    def fake_request(url: str, payload: dict[str, Any] | None, **kwargs: Any) -> dict[str, Any]:
        calls.append((url, payload))
        if len(calls) == 1:
            return {"code": 1254290}
        return {"code": 0, "data": {}}

    monkeypatch.setattr("inkloop.adapters.feishu_topics.request_json", fake_request)
    monkeypatch.setattr("inkloop.adapters.feishu_topics.time.sleep", lambda seconds: None)
    library.update_topic("rec-a", "feishu:rec-a", "writing")
    assert len(calls) == 2
    assert calls[0][1] == calls[1][1]
    assert calls[0][1] == {"fields": {"记录 ID": "feishu:rec-a", "状态": "写作中"}}


def test_unknown_api_failure_does_not_echo_remote_data(monkeypatch: pytest.MonkeyPatch) -> None:
    library = _library(monkeypatch)
    monkeypatch.setattr(
        "inkloop.adapters.feishu_topics.request_json",
        lambda *args, **kwargs: {"code": 1254001, "msg": "personal text"},
    )
    with pytest.raises(FeishuError, match="code=1254001") as error:
        library.list_topics()
    assert "personal text" not in str(error.value)


def test_missing_priority_and_boolean_code_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    library = _library(monkeypatch)
    monkeypatch.setattr(
        "inkloop.adapters.feishu_topics.request_json",
        lambda *args, **kwargs: {"code": False, "data": {"items": [], "has_more": False}},
    )
    with pytest.raises(FeishuError, match="响应格式"):
        library.list_topics()

    monkeypatch.setattr(
        "inkloop.adapters.feishu_topics.request_json",
        lambda *args, **kwargs: {
            "code": 0,
            "data": {
                "items": [{"record_id": "rec-a", "fields": {"选题": "题", "状态": "待写"}}],
                "has_more": False,
            },
        },
    )
    with pytest.raises(FeishuError, match="字段格式"):
        library.list_topics()


def test_expired_token_is_refreshed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    library = _library(monkeypatch)
    library._auth._token = SecretStr("old-token")

    def token(auth: FeishuNotifier) -> SecretStr:
        if auth._token is None:
            auth._token = SecretStr("new-token")
        return auth._token

    monkeypatch.setattr(FeishuNotifier, "_access_token", token)
    headers: list[str] = []

    def fake_request(url: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        headers.append(kwargs["headers"]["Authorization"])
        if len(headers) == 1:
            return {"code": 99991663}
        return {"code": 0, "data": {"items": [], "has_more": False}}

    monkeypatch.setattr("inkloop.adapters.feishu_topics.request_json", fake_request)
    assert library.list_topics() == []
    assert headers == ["Bearer old-token", "Bearer new-token"]
