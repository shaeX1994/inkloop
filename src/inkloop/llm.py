"""模型客户端：Gemini 写作，OpenAI 评审。密钥只在发请求时取值。"""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

from pydantic import SecretStr

from inkloop.http import HttpError, request_json

log = logging.getLogger(__name__)

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
OPENAI_BASE = "https://api.openai.com/v1"


class LLMError(RuntimeError):
    pass


class Writer(Protocol):
    def generate(self, prompt: str) -> str: ...


class Judge(Protocol):
    def judge(self, system: str, user: str) -> dict[str, Any]: ...


def _base(url: SecretStr | None, default: str) -> str:
    return (url.get_secret_value() if url else default).rstrip("/")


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
            f"{self._base}/models?pageSize=200", method="GET", headers=self._headers()
        )
        names = [
            str(m.get("name", "")).removeprefix("models/")
            for m in data.get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
        ]
        pro = sorted((n for n in names if "pro" in n and "vision" not in n), reverse=True)
        return pro[0] if pro else (names[0] if names else None)

    def generate(self, prompt: str) -> str:
        try:
            data = self._call(prompt)
        except HttpError as e:
            if e.status == 400 and self._grounding:
                log.warning("Gemini 不接受联网检索参数，改为不联网重试：%s", e.body[:120])
                self._grounding = False
                data = self._call(prompt)
            elif e.status == 404:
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
            reason = data.get("promptFeedback") or data.get("candidates", [{}])[0].get(
                "finishReason"
            )
            raise LLMError(f"Gemini 没有返回正文（{reason}）") from None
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
        data = request_json(f"{self._base}/chat/completions", payload, headers=headers, timeout=300)
        try:
            content = data["choices"][0]["message"]["content"]
            result = json.loads(content)
        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
            raise LLMError("OpenAI 评审结果无法解析为 JSON") from None
        if not isinstance(result, dict):
            raise LLMError("OpenAI 评审结果不是 JSON 对象")
        return result
