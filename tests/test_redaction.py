import logging

import pytest

from inkloop.redaction import (
    MASK,
    RedactingFormatter,
    clear_registered_secrets,
    redact,
    register_secret,
)


@pytest.fixture(autouse=True)
def _clean() -> None:
    clear_registered_secrets()


def test_registered_secret_is_masked() -> None:
    register_secret("my-super-secret-value")
    assert redact("key=my-super-secret-value end").count("my-super-secret-value") == 0


def test_google_key_pattern_masked_without_registration() -> None:
    key = "AIza" + "A" * 35
    assert key not in redact(f"calling with {key}")


def test_query_param_masked() -> None:
    out = redact("https://api.weixin.qq.com/cgi-bin/draft/add?access_token=abc123xyz")
    assert "abc123xyz" not in out
    assert f"access_token={MASK}" in out


def test_short_values_not_registered() -> None:
    register_secret("abc")
    assert redact("abc") == "abc"


def test_formatter_masks_exception_traceback() -> None:
    register_secret("leaky-secret-123")
    fmt = RedactingFormatter("%(message)s")
    try:
        raise ValueError("boom leaky-secret-123")
    except ValueError:
        import sys

        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
    assert "leaky-secret-123" not in fmt.format(record)


@pytest.mark.parametrize(
    "text",
    [
        '{"access_token": "tok_abcdef123456"}',
        "token: tok_abcdef123456",
        "app_secret = 'tok_abcdef123456'",
        "Authorization: Basic dXNlcjpwYXNzd29yZA==",
        "Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
        "proxy=http://user:tok_abcdef123456@1.2.3.4:8080",
        "https://bob:tok_abcdef123456@relay.example.com/v1",
        "using sk-proj_abcdefghijklmnop1234",
    ],
)
def test_pattern_rules_mask_unregistered_credentials(text: str) -> None:
    out = redact(text)
    assert "tok_abcdef123456" not in out
    assert "dXNlcjpwYXNzd29yZA" not in out
    assert "abcdefghijklmnopqrstuvwxyz" not in out
    assert "sk-proj_abcdefghijklmnop1234" not in out


def test_normal_text_untouched() -> None:
    text = "[ok] wechat: 已配置；密钥文件: C:/Users/a/.inkloop/secrets.toml"
    assert redact(text) == text


def test_formatter_does_not_leave_unredacted_cache() -> None:
    register_secret("leaky-secret-456")
    fmt = RedactingFormatter("%(message)s")
    try:
        raise ValueError("boom leaky-secret-456")
    except ValueError:
        import sys

        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "failed", None, sys.exc_info())
    fmt.format(record)
    # 另一个普通 formatter 复用 record 时，不能拿到我们缓存的未脱敏堆栈
    assert record.exc_text is None
