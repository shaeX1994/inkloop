from typing import Any

import pytest
from pydantic import SecretStr

from inkloop.adapters import feishu
from inkloop.redaction import clear_registered_secrets, redact


def test_send_text_uses_bot_token_and_stable_dedupe_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_registered_secrets()
    calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def fake(url: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        calls.append((url, payload, kwargs))
        if url == feishu.OAUTH_URL:
            return {"code": 0, "access_token": "sensitive-token"}
        return {"code": 0, "data": {"message_id": "om_1"}}

    monkeypatch.setattr(feishu, "request_json", fake)
    client = feishu.FeishuNotifier("cli_test", SecretStr("private-app-secret"))
    assert client.send_text("oc_test", "chat_id", "IP 已变化", event_key="wx:1.2.3.4") == "om_1"
    assert client.send_text("oc_test", "chat_id", "IP 已变化", event_key="wx:1.2.3.4") == "om_1"
    assert len([call for call in calls if call[0] == feishu.OAUTH_URL]) == 1
    assert calls[1][1]["uuid"] == calls[2][1]["uuid"]
    assert calls[1][2]["timeout"] == 30
    assert "sensitive-token" not in redact("Bearer sensitive-token")


def test_send_failure_does_not_echo_remote_message(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(url: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if url == feishu.OAUTH_URL:
            return {"code": 0, "access_token": "sensitive-token"}
        return {"code": 230035, "msg": "private-app-secret"}

    monkeypatch.setattr(feishu, "request_json", fake)
    client = feishu.FeishuNotifier("cli_test", SecretStr("private-app-secret"))
    with pytest.raises(feishu.FeishuError) as exc:
        client.send_text("oc_test", "chat_id", "告警", event_key="wx:1.2.3.4")
    assert "private-app-secret" not in str(exc.value)


def test_public_ip_rejects_untrusted_response(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feishu, "request_json", lambda *a, **k: {"ip": "not an ip"})
    with pytest.raises(feishu.FeishuError, match="无效"):
        feishu.public_ip()


def test_public_ip_uses_wechat_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    opener = object()
    monkeypatch.setattr(
        feishu, "build_opener", lambda proxy: seen.setdefault("proxy", proxy) and opener
    )

    def fake(url: str, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"ip": "203.0.113.9"}

    monkeypatch.setattr(feishu, "request_json", fake)
    assert feishu.public_ip(SecretStr("https://proxy.example.test")) == "203.0.113.9"
    assert seen["proxy"] == "https://proxy.example.test"
    assert seen["opener"] is opener
