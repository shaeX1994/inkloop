"""日志与输出脱敏。

两层防护：
1. 精确匹配：加载密钥时把每个真实值注册进来，任何输出里出现即替换。
2. 模式匹配：兜底拦截常见密钥格式（即使没注册过）。
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable
from typing import Any

MASK = "***REDACTED***"

_KEY_NAMES = (
    r"access_token|refresh_token|app_secret|client_secret|api_key|apikey"
    r"|secret|token|password|passwd"
)


def _mask_value(m: re.Match[str]) -> str:
    value = m.group(2)
    quote = value[0] if value[:1] in ('"', "'") else ""
    return f"{m.group(1)}{quote}{MASK}{quote}"


# (模式, 替换函数)。替换时保留键名/前缀，只遮住值，方便排查。
_RULES: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], str]], ...] = (
    # Google / Gemini API key
    (re.compile(r"AIza[0-9A-Za-z_\-]{35}"), lambda _m: MASK),
    # OpenAI 风格的 key
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), lambda _m: MASK),
    # key=value / key: value / "key": "value"（含 JSON、查询参数、YAML）
    # 带引号的值匹配到对应的结束引号（支持转义），不带引号的值到分隔符为止
    (
        re.compile(
            r"(?i)([\"']?(?:" + _KEY_NAMES + r")[\"']?\s*[=:]\s*)"
            r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\s&,;}\"']+)"
        ),
        _mask_value,
    ),
    # Authorization 头：Bearer / Basic
    (
        re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/\-]+=*"),
        lambda m: f"{m.group(1)} {MASK}",
    ),
    # URL 中的 user:password@：限定在 authority 内（不跨 / ? #），遮住到最后一个 @ 为止
    (
        re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://)[^/?#\s@]*:[^/?#\s]*@"),
        lambda m: f"{m.group(1)}{MASK}@",
    ),
)

_MIN_SECRET_LEN = 6  # 太短的值做精确替换会误伤正常文本


class _Registry:
    def __init__(self) -> None:
        self._values: set[str] = set()
        self._lock = threading.Lock()

    def add(self, value: str) -> None:
        if len(value) >= _MIN_SECRET_LEN:
            with self._lock:
                self._values.add(value)

    def snapshot(self) -> list[str]:
        with self._lock:
            # 长的先替换，避免子串先被替换导致残留
            return sorted(self._values, key=len, reverse=True)

    def clear(self) -> None:
        with self._lock:
            self._values.clear()


_registry = _Registry()


def register_secret(value: str) -> None:
    _registry.add(value)


def clear_registered_secrets() -> None:
    """仅供测试使用。"""
    _registry.clear()


def redact(text: str) -> str:
    for value in _registry.snapshot():
        if value in text:
            text = text.replace(value, MASK)
    for pattern, repl in _RULES:
        text = pattern.sub(repl, text)
    return text


class RedactingFormatter(logging.Formatter):
    """对最终格式化后的字符串（含异常堆栈）整体脱敏。

    logging.Formatter 会把未脱敏的堆栈缓存到 record.exc_text，其他 handler 会直接复用。
    这里格式化后恢复原值，避免把未脱敏的缓存留给别的 handler。
    """

    def format(self, record: logging.LogRecord) -> str:
        cached = record.exc_text
        try:
            return redact(super().format(record))
        finally:
            record.exc_text = cached


_factory_lock = threading.Lock()
_factory_installed = threading.Event()


def install_record_redaction() -> None:
    """在日志记录创建时就脱敏，对所有 handler / formatter 生效（包括库使用者自己的配置）。

    幂等：重复调用只安装一次。加载任何密钥时会自动调用。
    """
    with _factory_lock:
        if _factory_installed.is_set():
            return
        base_factory = logging.getLogRecordFactory()

        def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
            record = base_factory(*args, **kwargs)
            try:
                record.msg = redact(record.getMessage())
            except Exception:  # noqa: BLE001 - 用户参数可能引发任意异常，日志系统不能因此中断
                # 格式化失败时不保留原始参数，避免后续 handler 重试格式化时把它们原样输出
                record.msg = "<日志格式化失败，原始内容已隐藏>"
            record.args = None
            if record.exc_info and not record.exc_text:
                record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            if record.stack_info:
                record.stack_info = redact(record.stack_info)
            return record

        logging.setLogRecordFactory(factory)
        _factory_installed.set()


def setup_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
