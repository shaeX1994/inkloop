"""公众号接口：只做到"存入草稿箱"，不调用发布接口（发布时间由人决定）。"""

from __future__ import annotations

import logging
import urllib.request
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from inkloop.adapters.http import build_opener, post_multipart, request_json
from inkloop.ports import DefiniteWriteFailure
from inkloop.redaction import redact, register_secret

log = logging.getLogger(__name__)

API = "https://api.weixin.qq.com/cgi-bin"

HINTS = {
    40164: "调用 IP 不在白名单：到 微信开发者平台 → 我的业务 → 公众号 → 开发密钥 里添加本机公网 IP",
    48001: "账号没有该接口权限：未认证的个人号可能已被回收草稿/素材接口权限",
    40125: "AppSecret 无效：检查 secrets.toml 的 [wechat] app_secret",
    40013: "AppID 无效：检查 secrets.toml 的 [wechat] app_id",
    45009: "接口调用次数已达今日上限",
}
DEFINITE_WRITE_CODES = set(HINTS)


class WeChatError(DefiniteWriteFailure):
    def __init__(self, errcode: int, errmsg: str, api: str) -> None:
        hint = HINTS.get(errcode, "")
        super().__init__(
            f"微信 {api} 失败：errcode={errcode} {redact(errmsg)}" + (f"。{hint}" if hint else ""),
            error_code=errcode,
        )
        self.errcode = errcode


class WeChatUncertain(RuntimeError):
    """写入响应没有可用 media_id，远端可能已保存，不能盲目重传。"""


def _check(resp: dict[str, Any], api: str) -> dict[str, Any]:
    code = int(resp.get("errcode", 0) or 0)
    if code != 0:
        if api in {"draft/add", "material/add_material"} and code not in DEFINITE_WRITE_CODES:
            raise WeChatUncertain(f"微信 {api} 返回 errcode={code}，写入结果需核对")
        raise WeChatError(code, str(resp.get("errmsg", "")), api)
    return resp


def _written_media_id(resp: dict[str, Any], api: str) -> str:
    value = _check(resp, api).get("media_id")
    if not isinstance(value, str) or not value.strip():
        raise WeChatUncertain(f"微信 {api} 响应缺少有效 media_id，提交结果需核对")
    return value


class WeChatClient:
    def __init__(self, app_id: str, app_secret: SecretStr, proxy: SecretStr | None = None) -> None:
        self._app_id = app_id
        self._secret = app_secret
        self._opener: urllib.request.OpenerDirector = build_opener(
            proxy.get_secret_value() if proxy else None
        )
        self._token: SecretStr | None = None

    @property
    def account_id(self) -> str:
        return self._app_id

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
            value = resp.get("access_token")
            if not isinstance(value, str) or not value:
                raise WeChatError(-1, "响应缺少 access_token", "stable_token")
            register_secret(value)
            self._token = SecretStr(value)
        return self._token.get_secret_value()

    def _write_token(self) -> str:
        try:
            return self.token()
        except DefiniteWriteFailure:
            raise
        except Exception:  # noqa: BLE001 - token 获取的任何失败都发生在目标写入请求前
            raise DefiniteWriteFailure("微信 stable_token 获取失败，写入请求未发送") from None

    def draft_count(self) -> int:
        resp = _check(
            request_json(
                f"{API}/draft/count?access_token={self.token()}",
                method="GET",
                opener=self._opener,
                timeout=30,
            ),
            "draft/count",
        )
        total = resp.get("total_count")
        if not isinstance(total, int):
            raise WeChatError(-1, "响应缺少 total_count", "draft/count")
        return total

    def find_draft(
        self,
        title: str,
        thumb_media_id: str,
        *,
        content: str | None = None,
        digest: str | None = None,
    ) -> str | None:
        """查遍全部草稿，按标题及本次封面素材对账；歧义时停止自动提交。

        提供 content/digest 时还须正文与摘要一致：同标题同封面的旧草稿
        （如上次成功提交后本地丢失响应、重试前又有旧稿）不能误认为本次结果。
        """
        offset = 0
        matches: list[str] = []
        while True:
            resp = _check(
                request_json(
                    f"{API}/draft/batchget?access_token={self.token()}",
                    {"offset": offset, "count": 20, "no_content": 0},
                    opener=self._opener,
                    timeout=30,
                ),
                "draft/batchget",
            )
            total, items = resp.get("total_count"), resp.get("item")
            if total == 0 and items is None:
                items = []
            if not isinstance(total, int) or not isinstance(items, list):
                raise WeChatError(-1, "草稿列表响应缺少数量或条目", "draft/batchget")
            if not items and offset < total:
                raise WeChatError(-1, "草稿列表分页不完整", "draft/batchget")
            for item in items:
                if not isinstance(item, dict):
                    raise WeChatError(-1, "草稿条目格式错误", "draft/batchget")
                item_content = item.get("content")
                news = item_content.get("news_item") if isinstance(item_content, dict) else None
                if not isinstance(news, list):
                    raise WeChatError(-1, "草稿内容缺失，无法安全对账", "draft/batchget")
                if any(
                    isinstance(article, dict)
                    and article.get("title") == title
                    and article.get("thumb_media_id") == thumb_media_id
                    and (content is None or article.get("content") == content)
                    and (digest is None or article.get("digest") == digest)
                    for article in news
                ):
                    media_id = item.get("media_id")
                    if not isinstance(media_id, str) or not media_id:
                        raise WeChatError(-1, "草稿缺少 media_id", "draft/batchget")
                    matches.append(media_id)
            offset += len(items)
            if offset >= total:
                break
        if len(matches) > 1:
            raise WeChatError(-1, "存在多篇同标题同封面草稿，需人工确认", "draft/batchget")
        return matches[0] if matches else None

    def upload_image(self, path: Path) -> str:
        """上传永久图片素材，返回 media_id（草稿封面 thumb_media_id 必须是永久素材）。"""
        return self.upload_image_bytes(path.name, path.read_bytes())

    def upload_image_bytes(self, filename: str, content: bytes) -> str:
        """调用前已取得本地图片字节，避免把文件读取失败记成远端结果未知。"""
        token = self._write_token()
        resp = post_multipart(
            f"{API}/material/add_material?access_token={token}&type=image",
            field="media",
            filename=filename,
            content=content,
            content_type="image/jpeg",
            opener=self._opener,
            timeout=60,
            retries=0,  # 非幂等：服务端可能已保存，自动重传会留下孤儿素材
        )
        return _written_media_id(resp, "material/add_material")

    def add_draft(self, article: dict[str, Any]) -> str:
        token = self._write_token()
        resp = request_json(
            f"{API}/draft/add?access_token={token}",
            {"articles": [article]},
            opener=self._opener,
            timeout=60,
            retries=0,  # 非幂等：失败不自动重试，避免重复草稿
        )
        return _written_media_id(resp, "draft/add")
