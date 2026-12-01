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
