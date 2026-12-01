from pathlib import Path

import pytest

from inkloop.cli import main
from inkloop.redaction import clear_registered_secrets

SECRET = "doctor-must-never-print-this-777"


@pytest.fixture(autouse=True)
def _clean() -> None:
    clear_registered_secrets()


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, secrets: str, settings: str) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "settings.toml").write_text(settings, encoding="utf-8")
    sec_dir = tmp_path / "home"
    sec_dir.mkdir()
    sec = sec_dir / "secrets.toml"
    sec.write_text(secrets, encoding="utf-8")
    sec.chmod(0o600)
    monkeypatch.setenv("INKLOOP_WORKSPACE", str(ws))
    monkeypatch.setenv("INKLOOP_SECRETS_FILE", str(sec))


def test_doctor_ok_and_never_prints_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup(
        tmp_path,
        monkeypatch,
        secrets=f'[gemini]\napi_key = "{SECRET}"\n',
        settings='[gemini]\nwriter_model = "m"\n',
    )
    assert main(["doctor"]) == 0
    captured = capsys.readouterr()
    assert "[ok] gemini: 已配置" in captured.out
    assert "[--] wechat: 未配置" in captured.out
    assert SECRET not in captured.out + captured.err


def test_doctor_reports_config_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup(
        tmp_path,
        monkeypatch,
        secrets=f'[gemini]\napi_key = "{SECRET}"\nunexpected = "{SECRET}"\n',
        settings='[schedule]\nwrite_time = "99:99"\n[gemini]\nwriter_model = "m"\n',
    )
    assert main(["doctor"]) == 1
    captured = capsys.readouterr()
    assert captured.out.count("[x]") == 2
    assert SECRET not in captured.out + captured.err


def test_command_is_required() -> None:
    with pytest.raises(SystemExit):
        main([])
