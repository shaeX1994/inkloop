"""飞书机器人文本告警。收件目标来自工作区配置，凭据只来自仓库外密钥文件。"""

from __future__ import annotations

import ipaddress
import json
import uuid

from pydantic import SecretStr

from inkloop.adapters.http import build_opener, request_json
from inkloop.redaction import register_secret

OAUTH_URL = "https://accounts.feishu.cn/oauth/v3/token"
MESSAGE_URL = "https://open.feishu.cn/open-apis/im/v1/messages"
IP_URL = "https://api.ipify.org?format=json"


class FeishuError(RuntimeError):
    pass


def _success(data: dict[str, object], action: str) -> None:
    if data.get("code") != 0:
        code = data.get("code")
        raise FeishuError(f"飞书{action}失败（code={code if isinstance(code, int) else '未知'}）")


def public_ip(proxy: SecretStr | None = None) -> str:
    """查询并校验当前公网 IP，供白名单告警使用。"""
    opener = build_opener(proxy.get_secret_value()) if proxy else None
    data = request_json(IP_URL, method="GET", opener=opener, timeout=10)
    value = data.get("ip")
    if not isinstance(value, str):
        raise FeishuError("公网 IP 查询结果无效")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        raise FeishuError("公网 IP 查询结果无效") from None


class FeishuNotifier:
    def __init__(self, app_id: str, app_secret: SecretStr) -> None:
        self._app_id = app_id
        self._secret = app_secret
        self._token: SecretStr | None = None

    def _access_token(self) -> SecretStr:
        if self._token is None:
            data = request_json(
                OAUTH_URL,
                {
                    "grant_type": "client_credentials",
                    "client_id": self._app_id,
                    "client_secret": self._secret.get_secret_value(),
                },
                timeout=30,
            )
            _success(data, "获取访问凭证")
            value = data.get("access_token")
            if not isinstance(value, str) or not value:
                raise FeishuError("飞书访问凭证响应缺失")
            register_secret(value)
            self._token = SecretStr(value)
        return self._token

    def send_text(self, receive_id: str, receive_id_type: str, text: str, *, event_key: str) -> str:
        """同一事件使用稳定 UUID，飞书在一小时内对重复请求去重。"""
        if receive_id_type not in {"chat_id", "open_id"}:
            raise ValueError("飞书接收目标类型无效")
        dedupe = str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"inkloop:{self._app_id}:{receive_id}:{event_key}")
        )
        data = request_json(
            f"{MESSAGE_URL}?receive_id_type={receive_id_type}",
            {
                "receive_id": receive_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
                "uuid": dedupe,
            },
            headers={"Authorization": f"Bearer {self._access_token().get_secret_value()}"},
            timeout=30,
        )
        _success(data, "发送告警")
        info = data.get("data")
        message_id = info.get("message_id") if isinstance(info, dict) else None
        if not isinstance(message_id, str) or not message_id:
            raise FeishuError("飞书告警响应缺少 message_id，发送结果待确认")
        return message_id
