import sys
from pathlib import Path

import pytest

from inkloop.config import ConfigError, load_secrets, load_settings
from inkloop.redaction import clear_registered_secrets, redact

SECRET = "gemini-real-key-should-never-leak"
OPENAI_KEY = "openai-fake-key-should-never-leak"
OPENAI_URL = "https://user:fake-pass@relay.example.test/v1"


@pytest.fixture(autouse=True)
def _clean() -> None:
    clear_registered_secrets()


def _write_secrets(dir_: Path) -> Path:
    p = dir_ / "secrets.toml"
    p.touch(mode=0o600)
    p.write_text(
        f'[gemini]\napi_key = "{SECRET}"\n'
        f'[openai]\napi_key = "{OPENAI_KEY}"\nbase_url = "{OPENAI_URL}"\n'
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
    assert OPENAI_KEY not in repr(s) + str(s) + s.model_dump_json()
    assert OPENAI_URL not in repr(s) + str(s) + s.model_dump_json()
    assert s.gemini.api_key.get_secret_value() == SECRET


def test_loaded_secrets_are_registered_for_redaction(tmp_path: Path) -> None:
    load_secrets(_write_secrets(tmp_path))
    assert SECRET not in redact(f"oops {SECRET}")
    assert "wechat-secret-xyz" not in redact("wechat-secret-xyz")
    assert OPENAI_KEY not in redact(OPENAI_KEY)
    assert OPENAI_URL not in redact(OPENAI_URL)


def test_configured_sections(tmp_path: Path) -> None:
    s = load_secrets(_write_secrets(tmp_path))
    assert s.configured_sections() == {
        "gemini": True,
        "feishu": False,
        "wechat": True,
        "openai": True,
    }


def test_refuses_secrets_inside_git_repo(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    sub = tmp_path / "cfg"
    sub.mkdir()
    with pytest.raises(ConfigError, match="git 仓库内"):
        load_secrets(_write_secrets(sub))


def test_invalid_field_error_does_not_echo_value(tmp_path: Path) -> None:
    p = tmp_path / "secrets.toml"
    p.touch(mode=0o600)
    p.write_text(f'[gemini]\napi_key = "{SECRET}"\nunknown = "{SECRET}"\n', encoding="utf-8")
    with pytest.raises(ConfigError) as ei:
        load_secrets(p)
    assert SECRET not in str(ei.value)


def test_empty_secret_values_rejected(tmp_path: Path) -> None:
    p = tmp_path / "secrets.toml"
    p.write_text('[wechat]\napp_id = ""\napp_secret = "  "\n', encoding="utf-8")
    p.chmod(0o600)
    with pytest.raises(ConfigError, match="wechat"):
        load_secrets(p)


def test_empty_openai_key_rejected_without_echo(tmp_path: Path) -> None:
    p = tmp_path / "secrets.toml"
    p.write_text('[openai]\napi_key = "  "\n', encoding="utf-8")
    p.chmod(0o600)
    with pytest.raises(ConfigError, match=r"openai\.api_key") as error:
        load_secrets(p)
    assert "api_key =" not in str(error.value)


def test_base_url_is_secret_and_registered(tmp_path: Path) -> None:
    p = tmp_path / "secrets.toml"
    url = "https://bob:relaypass123@relay.example.com/v1"
    p.write_text(f'[gemini]\napi_key = "k-123456789"\nbase_url = "{url}"\n', encoding="utf-8")
    p.chmod(0o600)
    s = load_secrets(p)
    assert url not in repr(s)
    assert url not in redact(f"calling {url}")


def test_directory_path_gives_clear_error(tmp_path: Path) -> None:
    d = tmp_path / "secrets.toml"
    d.mkdir()
    with pytest.raises(ConfigError, match="目录"):
        load_secrets(d)


def test_non_utf8_file(tmp_path: Path) -> None:
    p = tmp_path / "secrets.toml"
    p.write_bytes('[gemini]\napi_key = "中文"\n'.encode("gbk"))
    p.chmod(0o600)
    with pytest.raises(ConfigError, match="UTF-8"):
        load_secrets(p)


def _write_raw(dir_: Path, data: bytes) -> Path:
    p = dir_ / "secrets.toml"
    p.write_bytes(data)
    p.chmod(0o600)
    return p


def test_utf8_bom_is_accepted(tmp_path: Path) -> None:
    body = f'[gemini]\napi_key = "{SECRET}"\n'.encode()
    s = load_secrets(_write_raw(tmp_path, b"\xef\xbb\xbf" + body))
    assert s.gemini is not None
    assert s.gemini.api_key.get_secret_value() == SECRET


def test_utf16_file_gives_specific_hint(tmp_path: Path) -> None:
    p = _write_raw(tmp_path, f'[gemini]\napi_key = "{SECRET}"\n'.encode("utf-16"))
    with pytest.raises(ConfigError, match="UTF-16") as ei:
        load_secrets(p)
    assert SECRET not in str(ei.value)


def test_syntax_error_reports_position_without_content(tmp_path: Path) -> None:
    # 双引号里的 Windows 路径：\U 是非法转义
    p = _write_raw(tmp_path, f'[gemini]\napi_key = "{SECRET}\\Uzzleak"\n'.encode())
    with pytest.raises(ConfigError, match="第 2 行") as ei:
        load_secrets(p)
    assert SECRET not in str(ei.value)
    assert "zzleak" not in str(ei.value)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows 依赖目录 ACL")
def test_rejects_world_readable_secrets(tmp_path: Path) -> None:
    p = _write_secrets(tmp_path)
    p.chmod(0o644)
    with pytest.raises(ConfigError, match="权限过宽"):
        load_secrets(p)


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


def test_unknown_key_name_not_echoed(tmp_path: Path) -> None:
    p = tmp_path / "secrets.toml"
    p.write_text('[gemini]\napi_key = "k-123456789"\nsk-leaked-as-key = "x"\n', encoding="utf-8")
    p.chmod(0o600)
    with pytest.raises(ConfigError) as ei:
        load_secrets(p)
    assert "sk-leaked-as-key" not in str(ei.value)
    assert "<未知字段>" in str(ei.value)


def test_settings_rejects_bad_timezone(tmp_path: Path) -> None:
    p = tmp_path / "settings.toml"
    p.write_text(
        '[schedule]\ntimezone = "Asia/Shanhai"\n[gemini]\nwriter_model = "m"\n', encoding="utf-8"
    )
    with pytest.raises(ConfigError, match=r"schedule\.timezone"):
        load_settings(p)


def test_refuses_secrets_inside_bare_repo(tmp_path: Path) -> None:
    import subprocess

    bare = tmp_path / "repo.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    with pytest.raises(ConfigError, match="git 仓库内"):
        load_secrets(_write_secrets(bare))
