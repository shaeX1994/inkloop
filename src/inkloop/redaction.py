"""日志与输出脱敏。

两层防护：
1. 精确匹配：加载密钥时把每个真实值注册进来，任何输出里出现即替换。
2. 模式匹配：兜底拦截常见密钥格式（即使没注册过）。
"""

from __future__ import annotations

import logging
import re
import threading

MASK = "***REDACTED***"

# 常见密钥格式兜底
_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"AIza[0-9A-Za-z_\-]{35}"),  # Google / Gemini API key
    re.compile(r"(?i)(access_token|app_secret|api_key|secret|token)=([^&\s\"']+)"),
    re.compile(r"(?i)bearer\s+[0-9A-Za-z._\-]{16,}"),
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
    for pattern in _PATTERNS:
        if pattern.groups >= 2:
            text = pattern.sub(lambda m: f"{m.group(1)}={MASK}", text)
        else:
            text = pattern.sub(MASK, text)
    return text


class RedactingFormatter(logging.Formatter):
    """对最终格式化后的字符串（含异常堆栈）整体脱敏。"""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(level: int = logging.INFO) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
