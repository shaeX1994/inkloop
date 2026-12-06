"""配置加载。

两类配置严格分开：
- settings：非敏感运行参数，放在工作区 `workspace/settings.toml`（工作区整体不进 git）。
- secrets：所有 API 密钥，放在仓库之外的单独文件，默认 `~/.inkloop/secrets.toml`，
  可用环境变量 INKLOOP_SECRETS_FILE 覆盖。

密钥字段一律为 SecretStr：print / repr / 日志中只会显示 `**********`，
真实值只在调用外部 API 的那一刻通过 `.get_secret_value()` 取出。
"""

from __future__ import annotations

import os
import re
import stat
import sys
import tomllib
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
)

from inkloop.redaction import install_record_redaction, register_secret

ENV_SECRETS_FILE = "INKLOOP_SECRETS_FILE"
ENV_WORKSPACE = "INKLOOP_WORKSPACE"
DEFAULT_SECRETS_FILE = Path("~/.inkloop/secrets.toml")


class ConfigError(RuntimeError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _non_empty_secret(v: SecretStr) -> SecretStr:
    if not v.get_secret_value().strip():
        raise ValueError("不能为空")
    return v


# ---------- secrets ----------


class GeminiSecrets(_Strict):
    api_key: SecretStr
    base_url: SecretStr | None = None  # 自定义接入地址（中转/代理，可能含凭据），可选

    _check_key = field_validator("api_key")(_non_empty_secret)


class FeishuSecrets(_Strict):
    app_id: NonEmptyStr
    app_secret: SecretStr

    _check_secret = field_validator("app_secret")(_non_empty_secret)


class WeChatSecrets(_Strict):
    app_id: NonEmptyStr
    app_secret: SecretStr

    _check_secret = field_validator("app_secret")(_non_empty_secret)


class OpenAISecrets(_Strict):
    api_key: SecretStr
    base_url: SecretStr | None = None  # 自定义接入地址（中转/代理，可能含凭据），可选

    _check = field_validator("api_key")(_non_empty_secret)


class Secrets(_Strict):
    gemini: GeminiSecrets | None = None
    openai: OpenAISecrets | None = None
    feishu: FeishuSecrets | None = None
    wechat: WeChatSecrets | None = None

    def configured_sections(self) -> dict[str, bool]:
        return {name: getattr(self, name) is not None for name in type(self).model_fields}


# ---------- settings ----------


_HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


class ScheduleSettings(_Strict):
    write_time: str = "03:00"  # 每日写稿时间（本地时区）
    timezone: str = "Asia/Shanghai"

    @field_validator("write_time")
    @classmethod
    def _check_time(cls, v: str) -> str:
        if not _HHMM.fullmatch(v):
            raise ValueError("write_time 格式应为 HH:MM")
        return v

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("timezone 不是有效的 IANA 时区名，例如 Asia/Shanghai") from None
        return v


class PipelineSettings(_Strict):
    max_pending_review: int = Field(default=3, ge=1)  # 待审积压上限，超过则暂停写新稿
    max_self_revise_rounds: int = Field(default=3, ge=0, le=10)
    min_score_gain: float = Field(default=0.2, ge=0)  # 自评提升低于该值即停止迭代


class GeminiSettings(_Strict):
    writer_model: NonEmptyStr
    judge_model: NonEmptyStr | None = None  # 评审模型，不填则与写作模型相同（建议不同）


class OpenAISettings(_Strict):
    judge_model: NonEmptyStr = "gpt-6.2-astra"  # 文章自评模型（与写作模型跨厂商；与 CI 审查同款）


class WeChatSettings(_Strict):
    author: str = ""  # 草稿署名，可留空
    # 可选：通过固定出口 IP 的 HTTPS 代理调用微信接口，应对家宽 IP 变化
    proxy: SecretStr | None = None  # 可能含代理凭据


class FeishuSettings(_Strict):
    alert_receive_id: NonEmptyStr | None = None
    alert_receive_id_type: Literal["chat_id", "open_id"] = "chat_id"
    topic_base_token: NonEmptyStr | None = None
    topic_table_id: NonEmptyStr | None = None


class Settings(_Strict):
    schedule: ScheduleSettings = ScheduleSettings()
    pipeline: PipelineSettings = PipelineSettings()
    gemini: GeminiSettings
    openai: OpenAISettings = OpenAISettings()
    wechat: WeChatSettings = WeChatSettings()
    feishu: FeishuSettings = FeishuSettings()


# ---------- loading ----------


_UTF8_BOM = b"\xef\xbb\xbf"
_UTF16_BOMS = (b"\xff\xfe", b"\xfe\xff")
_TOML_POS = re.compile(r"\(at line (\d+), column (\d+)\)")
_TOML_HINT = (
    "常见原因：Windows 路径写在双引号里却用了单个反斜杠（改用单引号 '...' 或写成 \\\\）、"
    "值没加引号、用了中文引号、同一个键或段重复"
)


def _decode_toml_bytes(path: Path, raw: bytes) -> str:
    if raw.startswith(_UTF16_BOMS):
        raise ConfigError(
            f"配置文件格式错误: {path}（UTF-16 编码，常见于 PowerShell 5 的 > 或 Out-File；"
            "请用记事本或 VS Code 另存为 UTF-8）"
        )
    # 记事本 / PowerShell 的 -Encoding utf8 会写入 BOM；tomllib 不认，这里直接剥掉
    if raw.startswith(_UTF8_BOM):
        raw = raw[len(_UTF8_BOM) :]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"配置文件格式错误: {path}（不是 UTF-8 编码，请另存为 UTF-8）") from None


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        # Windows 上打开目录抛 PermissionError 而不是 IsADirectoryError，先显式判断
        if path.is_dir():
            raise IsADirectoryError(path)
        raw = path.read_bytes()
    except FileNotFoundError as e:
        raise ConfigError(f"配置文件不存在: {path}") from e
    except IsADirectoryError as e:
        raise ConfigError(f"配置路径是目录而不是文件: {path}") from e
    except OSError as e:
        raise ConfigError(f"配置文件无法读取: {path}（{e.__class__.__name__}）") from e
    text = _decode_toml_bytes(path, raw)
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        # 不回显文件内容：tomllib 的消息可能带出个别字符，只取行列号
        m = _TOML_POS.search(str(e))
        where = f"第 {m.group(1)} 行第 {m.group(2)} 列，" if m else ""
        raise ConfigError(
            f"配置文件格式错误: {path}（TOML 语法错误，{where}"
            f"需为 UTF-8 编码的 TOML；{_TOML_HINT}）"
        ) from None


def _is_bare_repo_dir(p: Path) -> bool:
    return (p / "HEAD").is_file() and (p / "objects").is_dir() and (p / "refs").is_dir()


def _find_git_root(start: Path) -> Path | None:
    """向上查找 git 仓库，包括普通仓库（含 .git）和裸仓库（目录本身就是 git 目录）。"""
    for p in (start, *start.parents):
        if (p / ".git").exists() or _is_bare_repo_dir(p):
            return p
    return None


def secrets_path() -> Path:
    raw = os.environ.get(ENV_SECRETS_FILE)
    return (Path(raw) if raw else DEFAULT_SECRETS_FILE).expanduser().resolve()


def workspace_path() -> Path:
    return Path(os.environ.get(ENV_WORKSPACE, "workspace")).expanduser().resolve()


def load_secrets(path: Path | None = None) -> Secrets:
    path = (path or secrets_path()).expanduser().resolve()
    git_root = _find_git_root(path.parent)
    if git_root is not None:
        raise ConfigError(
            f"拒绝加载：密钥文件位于 git 仓库内（{git_root}）。"
            f"请移到仓库之外，例如 {DEFAULT_SECRETS_FILE}"
        )
    _check_permissions(path)
    try:
        secrets = Secrets.model_validate(_read_toml(path))
    except ValidationError as e:
        # pydantic 的报错可能包含输入值，这里只保留字段位置
        raise ConfigError(f"密钥文件字段不合法: {path}（{_safe_error(e)}）") from None
    _register_all(secrets)
    return secrets


def load_settings(path: Path | None = None) -> Settings:
    path = path or (workspace_path() / "settings.toml")
    try:
        settings = Settings.model_validate(_read_toml(path))
    except ValidationError as e:
        raise ConfigError(f"settings 字段不合法: {path}（{_safe_error(e)}）") from None
    _register_all(settings)
    return settings


def _check_permissions(path: Path) -> None:
    """POSIX 上拒绝组/其他用户可读的密钥文件。Windows 依赖用户目录 ACL，不做检查。"""
    if sys.platform == "win32" or not path.is_file():
        return
    mode = path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ConfigError(f"密钥文件权限过宽: {path}，请执行 chmod 600 {path}")


def _safe_error(e: Exception) -> str:
    errors = getattr(e, "errors", None)
    if callable(errors):
        parts: list[str] = []
        for err in errors():
            loc = [str(x) for x in err.get("loc", ())]
            if err.get("type") == "extra_forbidden" and loc:
                # 未知字段名来自用户文件，可能误填了凭据，不回显
                loc[-1] = "<未知字段>"
            parts.append(".".join(loc))
        return "问题字段: " + ", ".join(parts)
    return e.__class__.__name__


def _register_all(model: BaseModel) -> None:
    # 一旦有密钥进入进程，就对所有日志记录做脱敏（不依赖调用方配置 formatter）
    install_record_redaction()
    _register_fields(model)


def _register_fields(model: BaseModel) -> None:
    for name in type(model).model_fields:
        value = getattr(model, name)
        if isinstance(value, SecretStr):
            register_secret(value.get_secret_value())
        elif isinstance(value, BaseModel):
            _register_fields(value)
