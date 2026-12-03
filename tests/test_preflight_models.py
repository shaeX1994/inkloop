import argparse
from pathlib import Path

import pytest
from pydantic import SecretStr

from inkloop import cli
from inkloop.config import (
    GeminiSecrets,
    GeminiSettings,
    OpenAISecrets,
    Secrets,
    Settings,
    WeChatSecrets,
)


def test_preflight_rejects_invalid_model_url_without_echoing_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(gemini=GeminiSettings(writer_model="gemini-test"))
    secrets = Secrets(
        gemini=GeminiSecrets(api_key=SecretStr("gemini-test-key")),
        openai=OpenAISecrets(
            api_key=SecretStr("openai-test-key"),
            base_url=SecretStr("http://user:private-password@example.test/v1"),
        ),
        wechat=WeChatSecrets(app_id="wx-test", app_secret=SecretStr("wechat-test-key")),
    )
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "load_secrets", lambda: secrets)
    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(cli, "find_songti", lambda: tmp_path / "font.ttc")
    monkeypatch.setattr(cli, "next_topic", lambda _path: "选题")
    monkeypatch.setattr(cli, "_check_schedule", lambda: (True, "已注册"))
    monkeypatch.setattr(cli.WeChatClient, "draft_count", lambda self: 0)

    assert cli.cmd_preflight(argparse.Namespace()) == 1
    streams = capsys.readouterr()
    output = streams.out + streams.err
    assert "模型接入配置" in output
    assert "private-password" not in output
    assert "gemini-test-key" not in output
    assert "openai-test-key" not in output
    assert "wechat-test-key" not in output
