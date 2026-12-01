from pathlib import Path

import pytest

from inkloop.config import ConfigError, load_secrets, load_settings
from inkloop.redaction import clear_registered_secrets, redact

SECRET = "gemini-real-key-should-never-leak"


@pytest.fixture(autouse=True)
def _clean() -> None:
    clear_registered_secrets()


def _write_secrets(dir_: Path) -> Path:
    p = dir_ / "secrets.toml"
    p.write_text(
        f'[gemini]\napi_key = "{SECRET}"\n'
        '[wechat]\napp_id = "wx1"\napp_secret = "wechat-secret-xyz"\n',
        encoding="utf-8",
    )
    return p


def test_secret_not_in_repr_or_str(tmp_path: Path) -> None:
    s = load_secrets(_write_secrets(tmp_path))
    assert s.gemini is not None
    assert SECRET not in repr(s)
    assert SECRET not in str(s)
    assert SECRET not in s.model_dump_json()
    assert s.gemini.api_key.get_secret_value() == SECRET


def test_loaded_secrets_are_registered_for_redaction(tmp_path: Path) -> None:
    load_secrets(_write_secrets(tmp_path))
    assert SECRET not in redact(f"oops {SECRET}")
    assert "wechat-secret-xyz" not in redact("wechat-secret-xyz")


def test_configured_sections(tmp_path: Path) -> None:
    s = load_secrets(_write_secrets(tmp_path))
    assert s.configured_sections() == {"gemini": True, "feishu": False, "wechat": True}


def test_refuses_secrets_inside_git_repo(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "cfg"
    sub.mkdir()
    with pytest.raises(ConfigError, match="git 仓库内"):
        load_secrets(_write_secrets(sub))


def test_invalid_field_error_does_not_echo_value(tmp_path: Path) -> None:
    p = tmp_path / "secrets.toml"
    p.write_text(f'[gemini]\napi_key = "{SECRET}"\nunknown = "{SECRET}"\n', encoding="utf-8")
    with pytest.raises(ConfigError) as ei:
        load_secrets(p)
    assert SECRET not in str(ei.value)


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="不存在"):
        load_secrets(tmp_path / "nope.toml")


def test_settings_example_is_valid() -> None:
    root = Path(__file__).resolve().parents[1]
    s = load_settings(root / "workspace.example" / "settings.toml")
    assert s.schedule.write_time == "03:00"
    assert s.pipeline.max_pending_review == 3


def test_settings_rejects_bad_time(tmp_path: Path) -> None:
    p = tmp_path / "settings.toml"
    p.write_text(
        '[schedule]\nwrite_time = "25:00"\n[gemini]\nwriter_model = "m"\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError, match=r"schedule\.write_time"):
        load_settings(p)
