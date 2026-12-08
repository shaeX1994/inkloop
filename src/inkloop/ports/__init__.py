"""端口：core 依赖的抽象接口（Protocol）。

例如 LLM、选题来源、审稿渠道、发布渠道、通知。只定义接口和数据类型，不含实现，
也不依赖任何厂商 SDK。分层约束见 pyproject.toml 的 [tool.importlinter]。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol


class LLMError(RuntimeError):
    """模型调用成功但结果不可用（空文本、格式不对、模型不存在等）。"""


class DefiniteWriteFailure(RuntimeError):
    """远端明确拒绝写入；可安全清除提交中的标记并在问题修复后重试。"""

    def __init__(self, message: str, error_code: int | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


class Writer(Protocol):
    """写作模型：输入提示词，输出纯文本。"""

    def generate(self, prompt: str) -> str: ...


class Judge(Protocol):
    """评审模型：输出 JSON 对象。"""

    def judge(self, system: str, user: str) -> dict[str, Any]: ...


class Publisher(Protocol):
    """发布渠道：只到"存草稿"，不发布。"""

    @property
    def account_id(self) -> str:
        """目标公众号账号标识；投递前须与批准绑定的账号一致。"""
        ...

    def upload_image(self, path: Path) -> str: ...
    def upload_image_bytes(self, filename: str, content: bytes) -> str: ...
    def add_draft(self, article: dict[str, Any]) -> str: ...
    def find_draft(
        self,
        title: str,
        thumb_media_id: str,
        *,
        content: str | None = None,
        digest: str | None = None,
    ) -> str | None:
        """分页按标题与本次封面素材核对，返回唯一匹配的草稿。

        提供 content/digest 时还须正文与摘要一致才认定是本次批准的草稿；
        仅标题封面相同不足以确认身份（同素材重试可能留下旧稿）。
        """
        ...
