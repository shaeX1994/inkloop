"""端口：core 依赖的抽象接口（Protocol）。

例如 LLM、选题来源、审稿渠道、发布渠道、通知。只定义接口和数据类型，不含实现，
也不依赖任何厂商 SDK。分层约束见 pyproject.toml 的 [tool.importlinter]。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol


class LLMError(RuntimeError):
    """模型调用成功但结果不可用（空文本、格式不对、模型不存在等）。"""


class Writer(Protocol):
    """写作模型：输入提示词，输出纯文本。"""

    def generate(self, prompt: str) -> str: ...


class Judge(Protocol):
    """评审模型：输出 JSON 对象。"""

    def judge(self, system: str, user: str) -> dict[str, Any]: ...


class Publisher(Protocol):
    """发布渠道：只到"存草稿"，不发布。"""

    def upload_image(self, path: Path) -> str: ...
    def add_draft(self, article: dict[str, Any]) -> str: ...
    def find_draft(self, title: str) -> str | None:
        """在最近的草稿里按标题查找，返回 media_id。用于提交结果未知时对账。"""
        ...
