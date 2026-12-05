"""HTTP 和模型适配层在失败时不得回显凭据或远端原始文本。"""

from __future__ import annotations

import logging
import urllib.error
from typing import Any

import pytest
from pydantic import SecretStr

from inkloop.adapters import http, llm
from inkloop.adapters.http import HttpError
from inkloop.ports import LLMError
from inkloop.redaction import clear_registered_secrets, register_secret


@pytest.mark.parametrize(
    "url",
    [
        "https://user:password@relay.example.com/v1",
        "https://:password@relay.example.com/v1",
        "https://[invalid/v1",
    ],
)
def test_custom_base_rejects_userinfo_and_malformed_host(url: str) -> None:
    with pytest.raises(ValueError, match="https") as error:
        llm.GeminiWriter(SecretStr("api-key"), "model", SecretStr(url))
    assert "password" not in str(error.value)


def test_connection_error_does_not_echo_url_or_reason(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class FailingOpener:
        calls = 0

        def open(self, _req: object, *, timeout: float) -> None:
            assert timeout == 7
            self.calls += 1
            raise urllib.error.URLError("reason-secret-from-remote")

    opener = FailingOpener()
    monkeypatch.setattr(http.time, "sleep", lambda _delay: None)
    with caplog.at_level(logging.WARNING), pytest.raises(HttpError) as error:
        http.request_json(
            "https://user:password@relay.example.com/v1",
            method="GET",
            opener=opener,  # type: ignore[arg-type]
            timeout=7,
            retries=1,
        )
    output = caplog.text + str(error.value)
    assert opener.calls == 2
    assert str(error.value) == "连接 relay.example.com 失败（str）"
    assert "user" not in output
    assert "password" not in output
    assert "reason-secret-from-remote" not in output


def test_invalid_json_error_uses_hostname_only() -> None:
    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return b"not-json"

    class Opener:
        def open(self, _req: object, *, timeout: float) -> Response:
            return Response()

    with pytest.raises(HttpError) as error:
        http.request_json(
            "https://user:password@relay.example.com/v1",
            method="GET",
            opener=Opener(),  # type: ignore[arg-type]
            retries=0,
        )
    assert str(error.value) == "relay.example.com 返回的不是 JSON"
    assert "user:password" not in str(error.value)


def test_http_error_redacts_full_body_before_truncating() -> None:
    secret = "sensitive-needle-123456789"
    register_secret(secret)
    try:
        error = HttpError("upstream failed", body="x" * 295 + secret)
        assert "sensi" not in error.body
        assert secret not in error.body
        assert len(error.body) <= http.BODY_SNIPPET
    finally:
        clear_registered_secrets()


def test_parse_non_json_redacts_before_truncation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "needle-abcde-123456789"
    register_secret(secret)
    try:
        body_bytes = b"x" * 295 + secret.encode() + b"y" * 50
        assert len(body_bytes) > http.BODY_SNIPPET

        class Response:
            def __enter__(self) -> Response:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def read(self) -> bytes:
                return body_bytes

        class Opener:
            def open(self, _req: object, *, timeout: float) -> Response:
                return Response()

        with caplog.at_level(logging.WARNING), pytest.raises(HttpError) as error:
            http.request_json(
                "https://relay.example.com/v1",
                method="GET",
                opener=Opener(),  # type: ignore[arg-type]
                retries=0,
            )
    finally:
        clear_registered_secrets()

    output = caplog.text + str(error.value) + error.value.body
    for i in range(len(secret)):
        for j in range(i + 1, len(secret) + 1):
            if j - i >= 4:
                assert secret[i:j] not in output
    assert len(error.value.body) <= http.BODY_SNIPPET


def test_gemini_tool_failure_does_not_log_remote_body(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = 0

    def fake_request(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise HttpError("bad", 400, "google_search not supported; private-prompt-content")
        return {"candidates": [{"content": {"parts": [{"text": "正文"}]}}]}

    monkeypatch.setattr(llm, "request_json", fake_request)
    with caplog.at_level(logging.WARNING):
        assert llm.GeminiWriter(SecretStr("api-key"), "model").generate("prompt") == "正文"
    assert calls == 2
    assert "private-prompt-content" not in caplog.text


@pytest.mark.parametrize(
    "body", ["google_search is not supported", "tools not supported by this model"]
)
def test_gemini_downgrades_only_explicit_unsupported_tool(
    monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    calls = 0

    def fake_request(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise HttpError("bad", 400, body)
        return {"candidates": [{"content": {"parts": [{"text": "正文"}]}}]}

    monkeypatch.setattr(llm, "request_json", fake_request)
    assert llm.GeminiWriter(SecretStr("api-key"), "model").generate("prompt") == "正文"
    assert calls == 2


def test_gemini_ambiguous_tool_400_stays_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def fake_request(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise HttpError("bad", 400, "tool call payload invalid")

    monkeypatch.setattr(llm, "request_json", fake_request)
    with pytest.raises(HttpError):
        llm.GeminiWriter(SecretStr("api-key"), "model").generate("prompt")
    assert calls == 1


def test_gemini_bad_response_does_not_echo_remote_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        llm,
        "request_json",
        lambda *_args, **_kwargs: {"candidates": [{"finishReason": "private-prompt-content"}]},
    )
    with pytest.raises(LLMError) as error:
        llm.GeminiWriter(SecretStr("api-key"), "model").generate("prompt")
    assert "private-prompt-content" not in str(error.value)
