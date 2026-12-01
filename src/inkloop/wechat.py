"""公众号接口：只做到"存入草稿箱"，不调用发布接口（发布时间由人决定）。"""

from __future__ import annotations

import logging
import urllib.request
from pathlib import Path
from typing import Any, Protocol

from pydantic import SecretStr

from inkloop.http import build_opener, post_multipart, request_json

log = logging.getLogger(__name__)

API = "https://api.weixin.qq.com/cgi-bin"

HINTS = {
    40164: "调用 IP 不在白名单：到 微信开发者平台 → 我的业务 → 公众号 → 开发密钥 里添加本机公网 IP",
    48001: "账号没有该接口权限：未认证的个人号可能已被回收草稿/素材接口权限",
    40125: "AppSecret 无效：检查 secrets.toml 的 [wechat] app_secret",
    40013: "AppID 无效：检查 secrets.toml 的 [wechat] app_id",
    45009: "接口调用次数已达今日上限",
}


class WeChatError(RuntimeError):
    def __init__(self, errcode: int, errmsg: str, api: str) -> None:
        hint = HINTS.get(errcode, "")
        super().__init__(
            f"微信 {api} 失败：errcode={errcode} {errmsg}" + (f"。{hint}" if hint else "")
        )
        self.errcode = errcode


class Publisher(Protocol):
    def upload_image(self, path: Path) -> str: ...
    def add_draft(self, article: dict[str, Any]) -> str: ...


def _check(resp: dict[str, Any], api: str) -> dict[str, Any]:
    code = int(resp.get("errcode", 0) or 0)
    if code != 0:
        raise WeChatError(code, str(resp.get("errmsg", "")), api)
    return resp


class WeChatClient:
    def __init__(self, app_id: str, app_secret: SecretStr, proxy: SecretStr | None = None) -> None:
        self._app_id = app_id
        self._secret = app_secret
        self._opener: urllib.request.OpenerDirector = build_opener(
            proxy.get_secret_value() if proxy else None
        )
        self._token: str | None = None

    def token(self) -> str:
        if self._token is None:
            # stable_token：比旧的 /token 更稳，不会因重复获取让旧 token 失效
            resp = _check(
                request_json(
                    f"{API}/stable_token",
                    {
                        "grant_type": "client_credential",
                        "appid": self._app_id,
                        "secret": self._secret.get_secret_value(),
                        "force_refresh": False,
                    },
                    opener=self._opener,
                    timeout=30,
                ),
                "stable_token",
            )
            self._token = str(resp["access_token"])
        return self._token

    def draft_count(self) -> int:
        resp = request_json(
            f"{API}/draft/count?access_token={self.token()}", {}, opener=self._opener, timeout=30
        )
        return int(_check(resp, "draft/count").get("total_count", 0))

    def upload_image(self, path: Path) -> str:
        """上传永久图片素材，返回 media_id（草稿封面 thumb_media_id 必须是永久素材）。"""
        resp = post_multipart(
            f"{API}/material/add_material?access_token={self.token()}&type=image",
            field="media",
            filename=path.name,
            content=path.read_bytes(),
            content_type="image/jpeg",
            opener=self._opener,
            timeout=60,
        )
        return str(_check(resp, "material/add_material")["media_id"])

    def add_draft(self, article: dict[str, Any]) -> str:
        resp = request_json(
            f"{API}/draft/add?access_token={self.token()}",
            {"articles": [article]},
            opener=self._opener,
            timeout=60,
            retries=0,  # 非幂等：失败不自动重试，避免重复草稿
        )
        return str(_check(resp, "draft/add")["media_id"])
