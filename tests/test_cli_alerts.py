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

    class FakeStore:
        def __init__(self, _ws: Path) -> None:
            pass

        def pending_review_count(self) -> int:
            return 3

    monkeypatch.setattr(cli, "SqliteState", FakeStore)
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    cli._alert_review_backlog(settings, secrets)
    cli._alert_review_backlog(settings, secrets)
    assert len(sent) == 1
    assert "3 篇" in sent[0]


def test_report_publish_result_failure_alerts_and_deduplicates(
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
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"target": target, "message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    result = DailyResult("failed", "publish-error")
    assert cli._report_publish_result(result, settings, secrets) == 2
    assert cli._report_publish_result(result, settings, secrets) == 2
    assert len(sent) == 1
    assert "无人值守" in sent[0]["message"]


def test_report_publish_result_done_does_not_alert(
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
    sent: list[str] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append(message)
            return "om_test"

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    result = DailyResult("done", "ok")
    assert cli._report_publish_result(result, settings, secrets) == 0
    assert sent == []


def test_report_publish_result_no_feishu_does_not_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(gemini=GeminiSettings(writer_model="gemini-test"))
    secrets = Secrets(wechat=WeChatSecrets(app_id="wx_test", app_secret=SecretStr("wechat-secret")))

    class UnexpectedNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            raise AssertionError("should not send alert")

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "FeishuNotifier", UnexpectedNotifier)
    result = DailyResult("failed", "publish-error")
    assert cli._report_publish_result(result, settings, secrets) == 2


def test_report_publish_result_two_articles_fail_send_each_alert(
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
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"target": target, "message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    r1 = DailyResult("failed", "bad")
    r2 = DailyResult("failed", "bad")
    assert cli._report_publish_result(r1, settings, secrets, day="2025-01-01") == 2
    assert cli._report_publish_result(r1, settings, secrets, day="2025-01-01") == 2
    assert cli._report_publish_result(r2, settings, secrets, day="2025-01-02") == 2
    assert len(sent) == 2
    assert sent[0]["key"] == "publish:2025-01-01:failed"
    assert sent[1]["key"] == "publish:2025-01-02:failed"


def test_report_publish_result_busy_does_not_alert(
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
    sent: list[str] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append(message)
            return "om_test"

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    result = DailyResult("busy", "busy")
    assert cli._report_publish_result(result, settings, secrets, day="2025-01-01") == 0
    assert sent == []


def test_alert_stage_includes_safe_task_date_and_status(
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
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"target": target, "message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    cli._alert_unattended_failure(settings, secrets, "publish", "failed", task_date="2025-01-31")
    assert len(sent) == 1
    assert "2025-01-31" in sent[0]["message"]
    assert "failed" in sent[0]["message"]
    assert "wechat-secret" not in sent[0]["message"]
    assert "feishu-secret" not in sent[0]["message"]


def test_send_alert_once_keeps_per_event_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        gemini=GeminiSettings(writer_model="gemini-test"),
        feishu=FeishuSettings(alert_receive_id="oc_test"),
    )
    secrets = Secrets(feishu=FeishuSecrets(app_id="cli_test", app_secret=SecretStr("secret")))
    sent: list[dict[str, Any]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"target": target, "message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    cli._send_alert_once(
        settings,
        secrets,
        marker_name=".unattended_failure_alert.json",
        event_key="A",
        message="first",
    )
    cli._send_alert_once(
        settings,
        secrets,
        marker_name=".unattended_failure_alert.json",
        event_key="B",
        message="second",
    )
    cli._send_alert_once(
        settings,
        secrets,
        marker_name=".unattended_failure_alert.json",
        event_key="A",
        message="first-again",
    )
    assert len(sent) == 2
    assert sent[0]["key"] == "A"
    assert sent[1]["key"] == "B"


def test_send_alert_once_deduplicates_per_receiver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secrets = Secrets(feishu=FeishuSecrets(app_id="app-one", app_secret=SecretStr("secret")))
    sent: list[tuple[str, str, str]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            self.app_id = app_id

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append((self.app_id, target, target_type))
            return "om_test"

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    for app_id, target, target_type in [
        ("app-one", "oc_one", "chat_id"),
        ("app-one", "oc_one", "chat_id"),
        ("app-one", "oc_two", "chat_id"),
        ("app-one", "oc_two", "open_id"),
        ("app-two", "oc_two", "open_id"),
    ]:
        settings = Settings(
            gemini=GeminiSettings(writer_model="gemini-test"),
            feishu=FeishuSettings(alert_receive_id=target, alert_receive_id_type=target_type),
        )
        secrets = Secrets(feishu=FeishuSecrets(app_id=app_id, app_secret=SecretStr("secret")))
        cli._send_alert_once(
            settings, secrets, marker_name="failure", event_key="same", message="x"
        )
    assert sent == [
        ("app-one", "oc_one", "chat_id"),
        ("app-one", "oc_two", "chat_id"),
        ("app-one", "oc_two", "open_id"),
        ("app-two", "oc_two", "open_id"),
    ]


def test_manual_and_scheduled_publish_failure_share_article_key(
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
            sent.append(event_key)
            return "om_test"

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    one = DailyResult("failed", "bad", tmp_path / "out" / "2025-01-01")
    two = DailyResult("failed", "bad", tmp_path / "out" / "2025-01-02")
    assert cli._report_publish_result(one, settings, secrets, day="2025-01-01") == 2
    assert cli._report_publish_result(one, settings, secrets) == 2
    assert cli._report_publish_result(two, settings, secrets) == 2
    assert sent == ["publish:2025-01-01:failed", "publish:2025-01-02:failed"]


def test_store_approved_generic_exception_alerts(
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
    calls: list[tuple[str, str, str | None]] = []

    def fake_alert(
        _settings: Settings,
        _secrets: Secrets,
        category: str,
        detail: str,
        *,
        task_date: str | None = None,
    ) -> None:
        calls.append((category, detail, task_date))

    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "load_secrets", lambda: secrets)
    monkeypatch.setattr(cli, "_wechat_client", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(cli, "_alert_unattended_failure", fake_alert)
    monkeypatch.setattr(cli, "_delivery_for_day", lambda day: f"delivery-{day}")

    def boom(*_args: Any, **_kwargs: Any) -> DailyResult:
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "publish_delivery", boom)
    assert cli._store_approved("2025-01-01") == 1
    assert calls == [("publish", "exception", "2025-01-01")]


def test_pending_alerts_distinguished_by_delivery_and_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """两个待对账投递分别告警（事件键含投递与尝试），正文附对账信息；同尝试去重。"""
    settings = Settings(
        gemini=GeminiSettings(writer_model="gemini-test"),
        feishu=FeishuSettings(alert_receive_id="oc_test"),
    )
    secrets = Secrets(feishu=FeishuSecrets(app_id="cli_test", app_secret=SecretStr("secret")))
    sent: list[dict[str, Any]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    first = DailyResult(
        "needs_reconciliation",
        "m1",
        delivery_id="delivery-a",
        delivery_stage="封面上传",
        attempt_id="up-a",
    )
    second = DailyResult(
        "needs_reconciliation",
        "m2",
        delivery_id="delivery-b",
        delivery_stage="草稿提交",
        attempt_id="dr-b",
    )
    assert cli._report_publish_result(first, settings, secrets) == 2
    assert cli._report_publish_result(second, settings, secrets) == 2
    assert len(sent) == 2  # 不同投递不合并
    assert sent[0]["key"] != sent[1]["key"]
    assert "delivery-a" in sent[0]["message"]
    assert "up-a" in sent[0]["message"]
    assert "封面上传" in sent[0]["message"]
    assert "dr-b" in sent[1]["message"]
    # 同一投递同一次尝试重复运行仍去重
    assert cli._report_publish_result(first, settings, secrets) == 2
    assert len(sent) == 2
