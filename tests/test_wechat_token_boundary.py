"""获取 token 与发送非幂等写入请求之间的失败边界。"""

from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import SecretStr

from inkloop.adapters import wechat
from inkloop.adapters.http import HttpError
from inkloop.ports import DefiniteWriteFailure


def test_upload_token_failure_does_not_send_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = wechat.WeChatClient("app-id", SecretStr("fake-secret"))
    token_request = Mock(side_effect=HttpError("sensitive upstream detail"))
    upload_request = Mock()
    monkeypatch.setattr(wechat, "request_json", token_request)
    monkeypatch.setattr(wechat, "post_multipart", upload_request)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"fake image")

    with pytest.raises(DefiniteWriteFailure, match="写入请求未发送") as error:
        client.upload_image(cover)

    assert "sensitive upstream detail" not in str(error.value)
    assert token_request.call_args.args[0] == f"{wechat.API}/stable_token"
    upload_request.assert_not_called()


def test_draft_token_failure_does_not_send_write(monkeypatch: pytest.MonkeyPatch) -> None:
    client = wechat.WeChatClient("app-id", SecretStr("fake-secret"))
    requests = Mock(side_effect=HttpError("sensitive upstream detail"))
    monkeypatch.setattr(wechat, "request_json", requests)

    with pytest.raises(DefiniteWriteFailure, match="写入请求未发送") as error:
        client.add_draft({"title": "test"})

    assert "sensitive upstream detail" not in str(error.value)
    requests.assert_called_once()
    assert requests.call_args.args[0] == f"{wechat.API}/stable_token"


def test_upload_response_failure_remains_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = wechat.WeChatClient("app-id", SecretStr("fake-secret"))
    client._token = SecretStr("fake-token")
    request = Mock(side_effect=HttpError("write response lost"))
    monkeypatch.setattr(wechat, "post_multipart", request)
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"fake image")

    with pytest.raises(HttpError) as error:
        client.upload_image(cover)

    assert not isinstance(error.value, DefiniteWriteFailure)
    request.assert_called_once()


def test_draft_response_failure_remains_uncertain(monkeypatch: pytest.MonkeyPatch) -> None:
    client = wechat.WeChatClient("app-id", SecretStr("fake-secret"))
    client._token = SecretStr("fake-token")
    request = Mock(side_effect=HttpError("write response lost"))
    monkeypatch.setattr(wechat, "request_json", request)

    with pytest.raises(HttpError) as error:
        client.add_draft({"title": "test"})

    assert not isinstance(error.value, DefiniteWriteFailure)
    request.assert_called_once()
