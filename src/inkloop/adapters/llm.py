"""模型客户端：Gemini 写作，OpenAI 评审。密钥只在发请求时取值。"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from pydantic import SecretStr

from inkloop.adapters.http import HttpError, request_json, require_https
from inkloop.ports import LLMError

log = logging.getLogger(__name__)

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
OPENAI_BASE = "https://api.openai.com/v1"
HTTP_BAD_REQUEST, HTTP_NOT_FOUND = 400, 404


def _base(url: SecretStr | None, default: str) -> str:
    return require_https(url.get_secret_value()) if url else default


TEXT_PRO_MODEL = re.compile(r"gemini-(\d+(?:\.\d+)?)-pro(?:-preview)?")


def _version(name: str) -> tuple[float, bool]:
    m = TEXT_PRO_MODEL.fullmatch(name)
    return (float(m.group(1)) if m else 0.0, not name.endswith("-preview"))


def _is_tool_error(body: str) -> bool:
    """只有明确是联网检索工具不被支持的 400 才降级，其他 400 照常报错。"""
    low = body.lower()
    unsupported = ("not supported", "unsupported", "unknown name", "unrecognized")
    return ("google_search" in low and any(s in low for s in unsupported)) or any(
        s in low for s in ("tool not supported", "tools not supported", "unsupported tool")
    )


class GeminiWriter:
    def __init__(self, api_key: SecretStr, model: str, base_url: SecretStr | None = None) -> None:
        self._key = api_key
        self.model = model
        self._base = _base(base_url, GEMINI_BASE)
        self._grounding = True  # 联网检索提高考据可靠性；接口不支持时自动关闭

    def _headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self._key.get_secret_value()}

    def _call(self, prompt: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.8},
        }
        if self._grounding:
            payload["tools"] = [{"google_search": {}}]
        url = f"{self._base}/models/{self.model}:generateContent"
        return request_json(url, payload, headers=self._headers(), timeout=300)

    def _pick_fallback_model(self) -> str | None:
        """配置的模型不存在时，从账号可用模型中挑一个 pro 级写作模型。"""
        data = request_json(
            f"{self._base}/models?pageSize=200", method="GET", headers=self._headers(), timeout=30
        )
        names = [
            str(m.get("name", "")).removeprefix("models/")
            for m in data.get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
        ]
        # 只在同档的纯文本 pro 模型里替换：名称必须是 gemini-<版本>-pro[-preview]，
        # 排除图像、语音、工具专用等变体（今天的事故：名称含 -pro 的图像模型被选中写了第二版）
        pro = sorted((n for n in names if TEXT_PRO_MODEL.fullmatch(n)), key=_version, reverse=True)
        return pro[0] if pro else None

    def generate(self, prompt: str) -> str:
        try:
            data = self._call(prompt)
        except HttpError as e:
            if e.status == HTTP_BAD_REQUEST and self._grounding and _is_tool_error(e.body):
                log.warning("Gemini 不接受联网检索参数，改为不联网重试")
                self._grounding = False
                data = self._call(prompt)
            elif e.status == HTTP_NOT_FOUND:
                fallback = self._pick_fallback_model()
                if not fallback or fallback == self.model:
                    raise LLMError(f"Gemini 模型 {self.model} 不可用，也没找到替代模型") from None
                log.warning(
                    "Gemini 模型 %s 不可用，改用 %s（请更新 settings.toml）", self.model, fallback
                )
                self.model = fallback
                data = self._call(prompt)
            else:
                raise
        try:
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(str(p.get("text", "")) for p in parts)
        except (KeyError, IndexError, TypeError):
            # 响应中的原因可能包含外部文本，不写入异常或日志。
            raise LLMError("Gemini 没有返回正文") from None
        if not text.strip():
            raise LLMError("Gemini 返回了空文本")
        return text


class OpenAIJudge:
    def __init__(self, api_key: SecretStr, model: str, base_url: SecretStr | None = None) -> None:
        self._key = api_key
        self.model = model
        self._base = _base(base_url, OPENAI_BASE)

    def judge(self, system: str, user: str) -> dict[str, Any]:
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_object"},
        }
        headers = {"Authorization": f"Bearer {self._key.get_secret_value()}"}
        try:
            data = request_json(
                f"{self._base}/chat/completions", payload, headers=headers, timeout=300
            )
        except HttpError as e:
            if e.status == HTTP_NOT_FOUND:
                raise LLMError(
                    f"OpenAI 模型 {self.model} 不可用（404）："
                    "请在 workspace/settings.toml 的 [openai] judge_model 填写账号可用的模型"
                ) from None
            raise
        try:
            content = data["choices"][0]["message"]["content"]
            result = json.loads(content)
        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
            raise LLMError("OpenAI 评审结果无法解析为 JSON") from None
        if not isinstance(result, dict):
            raise LLMError("OpenAI 评审结果不是 JSON 对象")
        return result
