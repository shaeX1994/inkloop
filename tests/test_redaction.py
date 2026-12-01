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


@pytest.mark.parametrize(
    ("text", "leak"),
    [
        ('{"password": "alpha,beta"}', "beta"),
        ('{"token": "al\\"pha beta"}', "beta"),
        ("secret='alpha;beta'", "beta"),
        ("https://bob:alpha@beta@relay.example.com/v1", "beta"),
        ("ftp://u:p%40ss@host/path?x=1", "p%40ss"),
    ],
)
def test_full_value_is_masked(text: str, leak: str) -> None:
    assert leak not in redact(text)


def test_url_redaction_does_not_cross_path() -> None:
    out = redact("https://example.com/a:b@c")  # 路径里的 @ 不是凭据
    assert out == "https://example.com/a:b@c"


def test_record_redaction_covers_plain_handlers() -> None:
    """库使用者用普通 handler（不调用 setup_logging）时，日志也要脱敏。"""
    import io

    from inkloop.redaction import install_record_redaction

    install_record_redaction()
    register_secret("library-secret-789")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("test.library")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        logger.warning("value=%s", "library-secret-789")
        try:
            raise RuntimeError("boom library-secret-789")
        except RuntimeError:
            logger.exception("failed")
    finally:
        logger.removeHandler(handler)
    assert "library-secret-789" not in stream.getvalue()
    assert MASK in stream.getvalue()


def test_format_failure_does_not_leak_args(capsys: pytest.CaptureFixture[str]) -> None:
    import io

    from inkloop.redaction import install_record_redaction

    install_record_redaction()
    register_secret("format-fail-secret-321")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("test.formatfail")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        logger.warning("%d", "format-fail-secret-321")  # 参数类型不匹配，格式化失败
    finally:
        logger.removeHandler(handler)
    output = stream.getvalue() + capsys.readouterr().err
    assert "format-fail-secret-321" not in output
    assert "格式化失败" in output
