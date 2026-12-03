"""最小 HTTP 客户端：只用标准库，带超时、有限重试和脱敏的错误信息。

代理：默认沿用系统代理（Windows 读注册表里的系统代理），可显式传入 proxy 覆盖。
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from inkloop.redaction import redact

log = logging.getLogger(__name__)

RETRY_STATUS = {429, 500, 502, 503, 504}
BODY_SNIPPET = 300


class HttpError(RuntimeError):
    """HTTP 失败。message 已脱敏，可直接写日志。"""

    def __init__(self, message: str, status: int | None = None, body: str = "") -> None:
        super().__init__(redact(message))
        self.status = status
        self.body = redact(body[:BODY_SNIPPET])


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """拒绝自动跳转：请求头里带着密钥，跟随跳转会把密钥转发给另一个源。

    这里调用的都是固定接口，正常情况下不会跳转；遇到跳转按 HTTP 错误处理。
    """

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def require_https(url: str) -> str:
    """自定义接入地址必须是 https，否则密钥会以明文发出。"""
    try:
        parts = urllib.parse.urlsplit(url)
        valid = parts.scheme == "https" and bool(parts.hostname) and parts.username is None
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("接入地址必须是无内嵌凭据的 https://主机名 形式")
    return url.rstrip("/")


def build_opener(proxy: str | None = None) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [NoRedirect()]
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


def _send(
    req: urllib.request.Request,
    opener: urllib.request.OpenerDirector,
    timeout: float,
    retries: int,
    backoff: float,
) -> bytes:
    host = urllib.parse.urlsplit(req.full_url).hostname or "<未知主机>"
    for attempt in range(retries + 1):
        try:
            with opener.open(req, timeout=timeout) as resp:
                data: bytes = resp.read()
                return data
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            if e.code in RETRY_STATUS and attempt < retries:
                log.warning("%s 返回 %s，%ss 后重试", host, e.code, backoff * (attempt + 1))
                time.sleep(backoff * (attempt + 1))
                continue
            raise HttpError(f"{host} 返回 HTTP {e.code}", e.code, body) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            reason = getattr(e, "reason", e)
            reason_type = type(reason).__name__
            if attempt < retries:
                log.warning(
                    "连接 %s 失败（%s），%ss 后重试", host, reason_type, backoff * (attempt + 1)
                )
                time.sleep(backoff * (attempt + 1))
                continue
            raise HttpError(f"连接 {host} 失败（{reason_type}）") from None
    raise AssertionError("unreachable")  # pragma: no cover


def _parse(data: bytes, host: str | None) -> dict[str, Any]:
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HttpError(
            f"{host} 返回的不是 JSON", body=data[:BODY_SNIPPET].decode("utf-8", "replace")
        ) from None
    if not isinstance(obj, dict):
        raise HttpError(f"{host} 返回的 JSON 不是对象")
    return obj


def request_json(
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    opener: urllib.request.OpenerDirector | None = None,
    timeout: float = 120,
    retries: int = 2,
    backoff: float = 5,
) -> dict[str, Any]:
    body = None
    hdrs = {"Accept": "application/json", **(headers or {})}
    if payload is not None:
        # ensure_ascii=False：微信草稿接口会把 \\uXXXX 原样显示，必须发 UTF-8 原文
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)  # noqa: S310 - 只访问固定的 https 接口
    data = _send(req, opener or build_opener(), timeout, retries, backoff)
    return _parse(data, urllib.parse.urlsplit(req.full_url).hostname)


def post_multipart(
    url: str,
    *,
    field: str,
    filename: str,
    content: bytes,
    content_type: str,
    opener: urllib.request.OpenerDirector | None = None,
    timeout: float = 120,
    retries: int = 2,
    backoff: float = 5,
) -> dict[str, Any]:
    boundary = uuid.uuid4().hex
    body = (
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode()
        + content
        + f"\r\n--{boundary}--\r\n".encode()
    )
    req = urllib.request.Request(  # noqa: S310 - 只访问固定的 https 接口
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    data = _send(req, opener or build_opener(), timeout, retries, backoff)
    return _parse(data, urllib.parse.urlsplit(req.full_url).hostname)
