from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from inkloop import cli
from inkloop.config import (
    FeishuSecrets,
    FeishuSettings,
    GeminiSettings,
    Secrets,
    Settings,
    WeChatSecrets,
)
from inkloop.core.daily import DailyResult


def test_40164_alert_includes_ip_and_is_deduplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        gemini=GeminiSettings(writer_model="gemini-test"),
        feishu=FeishuSettings(alert_receive_id="oc_test"),
    )
    secrets = Secrets(
        wechat=WeChatSecrets(app_id="wx_test", app_secret=SecretStr("wechat-secret")),
        feishu=FeishuSecrets(app_id="cli_test", app_secret=SecretStr("feishu-secret")),
    )
    sent: list[dict[str, Any]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            assert app_id == "cli_test"

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append(
                {"target": target, "target_type": target_type, "message": message, "key": event_key}
            )
            return "om_test"

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "public_ip", lambda _proxy: "203.0.113.9")
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    result = DailyResult("ip_unlisted", "40164")
    assert cli._report_publish_result(result, settings, secrets) == 2
    assert cli._report_publish_result(result, settings, secrets) == 2
    assert len(sent) == 1
    assert "203.0.113.9" in sent[0]["message"]
    assert sent[0]["target"] == "oc_test"


def test_review_backlog_alert_is_deduplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        gemini=GeminiSettings(writer_model="gemini-test"),
        feishu=FeishuSettings(alert_receive_id="oc_test"),
    )
    secrets = Secrets(feishu=FeishuSecrets(app_id="cli_test", app_secret=SecretStr("secret")))
    sent: list[str] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append(message)
            return "om_test"

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "pending_review_count", lambda _ws: 3)
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    cli._alert_review_backlog(settings, secrets)
    cli._alert_review_backlog(settings, secrets)
    assert len(sent) == 1
    assert "3 篇" in sent[0]
