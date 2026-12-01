"""属性测试（hypothesis）：对"任意输入都必须成立"的不变量做大量随机检验。

修过的 bug 优先在这里写成属性：比手写的几个例子更难绕过。
"""

import importlib.util
import string
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from inkloop.config import ConfigError, load_settings
from inkloop.redaction import MASK, clear_registered_secrets, redact, register_secret

_spec = importlib.util.spec_from_file_location(
    "guard", Path(__file__).resolve().parents[1] / "scripts" / "check_personal_data.py"
)
assert _spec
assert _spec.loader
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

SECRET_CHARS = string.ascii_letters + string.digits + "_-."
secrets_st = st.text(alphabet=SECRET_CHARS, min_size=6, max_size=40)
# 任意可打印文本，包括中文、引号、换行、URL 符号
context_st = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="*"), max_size=60
)


@pytest.fixture(autouse=True)
def _clean() -> None:
    clear_registered_secrets()


@settings(max_examples=300)
@given(secret=secrets_st, prefix=context_st, suffix=context_st)
def test_registered_secret_never_survives_redaction(secret: str, prefix: str, suffix: str) -> None:
    clear_registered_secrets()
    register_secret(secret)
    out = redact(prefix + secret + suffix)
    assert secret not in out


@settings(max_examples=200)
@given(
    key=st.sampled_from(["password", "token", "api_key", "app_secret", "ACCESS_TOKEN", "Secret"]),
    key_quote=st.sampled_from(["", '"', "'"]),
    sep=st.sampled_from(["=", ": ", " = ", ":"]),
    value=st.text(alphabet=SECRET_CHARS + ",;@ ", min_size=8, max_size=30).filter(
        lambda v: v.strip(" ,;") == v and "  " not in v
    ),
    quote=st.sampled_from(['"', "'"]),
)
def test_quoted_credential_value_fully_masked(
    key: str, key_quote: str, sep: str, value: str, quote: str
) -> None:
    # 覆盖 password="…"、"token": "…"、'api_key' = '…' 等写法
    out = redact(f"{key_quote}{key}{key_quote}{sep}{quote}{value}{quote}")
    assert f"{quote}{value}{quote}" not in out  # 值可能恰好是键名的子串，所以按"带引号的值"判断
    assert f"{quote}{MASK}{quote}" in out


@settings(max_examples=200)
@given(
    user=st.text(alphabet=string.ascii_letters, min_size=1, max_size=10),
    password=st.text(alphabet=SECRET_CHARS + "@:!$", min_size=6, max_size=20).filter(
        lambda p: not p.startswith(":")
    ),
    host=st.from_regex(r"[a-z]{3,10}\.example\.com", fullmatch=True),
)
def test_url_password_fully_masked(user: str, password: str, host: str) -> None:
    out = redact(f"https://{user}:{password}@{host}/v1")
    assert f":{password}@" not in out
    assert host in out  # 主机名保留，方便排查


FORBIDDEN = ["workspace/topics.csv", "config/secrets.toml", "data/a.db", ".env", "x/.env.local"]


@settings(max_examples=200)
@given(
    path=st.sampled_from(FORBIDDEN),
    flips=st.lists(st.booleans(), min_size=30, max_size=30),
    backslash=st.booleans(),
    dot_prefix=st.integers(min_value=0, max_value=2),
)
def test_guard_is_robust_to_spelling_variants(
    path: str, flips: list[bool], backslash: bool, dot_prefix: int
) -> None:
    variant = "".join(c.upper() if f else c for c, f in zip(path, flips, strict=False))
    variant += path[len(flips) :]
    if backslash:
        variant = variant.replace("/", "\\")
    variant = "./" * dot_prefix + variant
    assert guard.violations([variant]) != []


@settings(max_examples=100)
@given(hh=st.integers(0, 30), mm=st.integers(0, 70))
def test_write_time_accepts_exactly_valid_clock_times(
    tmp_path_factory: object, hh: int, mm: int
) -> None:
    tmp = tmp_path_factory.mktemp("s")  # type: ignore[attr-defined]
    p = tmp / "settings.toml"
    p.write_text(
        f'[schedule]\nwrite_time = "{hh:02d}:{mm:02d}"\n[gemini]\nwriter_model = "m"\n',
        encoding="utf-8",
    )
    if hh < 24 and mm < 60:
        assert load_settings(p).schedule.write_time == f"{hh:02d}:{mm:02d}"
    else:
        with pytest.raises(ConfigError):
            load_settings(p)
