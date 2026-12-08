"""inkloop daily / wechat-check 命令：用临时密钥文件与工作区，外部调用全部替换。"""

import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from PIL import ImageFont
from pydantic import SecretStr

from inkloop import cli
from inkloop.adapters import http, llm, wechat
from inkloop.adapters.http import HttpError
from inkloop.core import cover as cover_mod
from inkloop.core.cover import CoverError, is_valid_jpeg, make_cover
from inkloop.core.daily import DailyResult
from inkloop.ports import LLMError
from inkloop.redaction import clear_registered_secrets


@pytest.fixture(autouse=True)
def workspace_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    clear_registered_secrets()
    secrets = tmp_path / "home" / "secrets.toml"
    secrets.parent.mkdir()
    secrets.touch(mode=0o600)
    secrets.write_text(
        '[gemini]\napi_key = "g-key"\n[openai]\napi_key = "o-key"\n'
        '[wechat]\napp_id = "wx1"\napp_secret = "w-secret"\n'
        '[feishu]\napp_id = "cli-test"\napp_secret = "f-secret"\n',
        encoding="utf-8",
    )
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "settings.toml").write_text(
        '[gemini]\nwriter_model = "gemini-x"\n[feishu]\nalert_receive_id = "oc_test"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("INKLOOP_SECRETS_FILE", str(secrets))
    monkeypatch.setenv("INKLOOP_WORKSPACE", str(ws))
    return ws


def test_daily_wires_clients_and_maps_status(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake_run(ws: Path, **kw: Any) -> DailyResult:
        seen.update(kw)
        return DailyResult("done", "ok")

    monkeypatch.setattr(cli, "run_daily_sqlite", fake_run)
    monkeypatch.setattr(cli, "retry_approved_deliveries", lambda *a, **k: [])
    assert cli.main(["daily"]) == 0
    assert seen["max_rounds"] == 2  # 每日任务封顶 2 轮自评改写
    assert seen["max_pending_review"] == 3
    assert "publisher" not in seen  # 模型自评后必须等待人工审稿
    # 写作与评审客户端都必须传入，漏传会让每日任务失败
    assert isinstance(seen["writer"], cli.GeminiWriter)
    assert isinstance(seen["judge"], cli.OpenAIJudge)


@pytest.mark.parametrize(
    ("status", "rc", "alert_count"),
    [
        ("failed", 2, 1),
        ("already_done", 0, 0),
        ("awaiting_review", 0, 0),
        ("review_backlog", 0, 1),
    ],
)
def test_daily_exit_codes(
    monkeypatch: pytest.MonkeyPatch, status: str, rc: int, alert_count: int
) -> None:
    sent: list[dict[str, Any]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    monkeypatch.setattr(cli, "retry_approved_deliveries", lambda *a, **k: [])
    monkeypatch.setattr(cli, "run_daily_sqlite", lambda *a, **k: DailyResult(status, "m"))
    assert cli.main(["daily"]) == rc
    assert len(sent) == alert_count


def test_daily_crash_returns_1(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    monkeypatch.setattr(cli, "retry_approved_deliveries", lambda *a, **k: [])

    def boom(*_: Any, **__: Any) -> DailyResult:
        raise RuntimeError("x")

    monkeypatch.setattr(cli, "run_daily_sqlite", boom)
    assert cli.main(["daily"]) == 1
    assert len(sent) == 1
    assert "无人值守" in sent[0]["message"]


def test_daily_retry_crash_sends_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)

    def retry_boom(*_: Any, **__: Any) -> list[DailyResult]:
        raise RuntimeError("retry")

    monkeypatch.setattr(cli, "retry_approved_deliveries", retry_boom)
    assert cli.main(["daily"]) == 1
    assert len(sent) == 1
    assert "无人值守" in sent[0]["message"]


def test_daily_failure_deduplicates_sends_once(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    monkeypatch.setattr(cli, "retry_approved_deliveries", lambda *a, **k: [])
    monkeypatch.setattr(cli, "run_daily_sqlite", lambda *a, **k: DailyResult("failed", "x"))
    assert cli.main(["daily"]) == 2
    assert cli.main(["daily"]) == 2
    assert len(sent) == 1


def test_daily_retry_two_same_day_out_dirs_alert_each(
    monkeypatch: pytest.MonkeyPatch, workspace_dir: Path
) -> None:
    sent: list[dict[str, Any]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)

    out_dir_1 = Path("out/2025-01-01/article-one")
    out_dir_2 = Path("out/2025-01-01/article-two")

    def fake_retry(*args: Any, **kwargs: Any) -> list[DailyResult]:
        return [
            DailyResult(status="failed", message="bad-1", out_dir=out_dir_1),
            DailyResult(status="failed", message="bad-2", out_dir=out_dir_2),
        ]

    monkeypatch.setattr(cli, "retry_approved_deliveries", fake_retry)
    # 让 daily 主流程正常结束，只观察 retry 告警
    monkeypatch.setattr(cli, "run_daily_sqlite", lambda *a, **k: DailyResult("done", "ok"))

    assert cli.main(["daily"]) == 2  # retry_failed=True
    assert len(sent) == 2
    keys = [item["key"] for item in sent]
    assert keys[0] != keys[1]
    assert "article-one" in keys[0] or "article-one" in keys[1]
    assert "article-two" in keys[0] or "article-two" in keys[1]

    # 第二次执行：同一事件不再发送
    assert cli.main(["daily"]) == 2
    assert len(sent) == 2


def test_daily_recovery_failures_alert_each_and_deduplicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, Any]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    monkeypatch.setattr(cli, "retry_approved_deliveries", lambda *a, **k: [])

    out_dir_1 = Path("out/2025-01-01")
    out_dir_2 = Path("out/2025-01-02")

    def fake_run(ws: Path, **kw: Any) -> DailyResult:
        return DailyResult(
            "done",
            "ok",
            recovery_failures=[
                DailyResult("failed", "bad-1", out_dir_1),
                DailyResult("failed", "bad-2", out_dir_2),
            ],
        )

    monkeypatch.setattr(cli, "run_daily_sqlite", fake_run)
    assert cli.main(["daily"]) == 2
    assert len(sent) == 2
    keys = [item["key"] for item in sent]
    assert keys[0] != keys[1]
    assert "2025-01-01" in keys[0] or "2025-01-01" in keys[1]
    assert "2025-01-02" in keys[0] or "2025-01-02" in keys[1]

    # 第二次执行：稳定事件键去重，不再发送
    assert cli.main(["daily"]) == 2
    assert len(sent) == 2


def test_daily_recovery_no_failures_does_not_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, Any]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    monkeypatch.setattr(cli, "retry_approved_deliveries", lambda *a, **k: [])

    def fake_run(ws: Path, **kw: Any) -> DailyResult:
        return DailyResult("done", "ok")

    monkeypatch.setattr(cli, "run_daily_sqlite", fake_run)
    assert cli.main(["daily"]) == 0
    assert sent == []


def test_daily_requires_openai_section() -> None:
    p = Path(cli.secrets_path())
    p.write_text('[gemini]\napi_key = "g-key"\n', encoding="utf-8")
    assert cli.main(["daily"]) == 1


def test_daily_missing_model_alerts_when_feishu_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, Any]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    monkeypatch.setattr(cli, "retry_approved_deliveries", lambda *a, **k: [])
    Path(cli.secrets_path()).write_text(
        '[gemini]\napi_key = "g-key"\n[feishu]\napp_id = "cli-test"\napp_secret = "f-secret"\n',
        encoding="utf-8",
    )
    assert cli.main(["daily"]) == 1
    assert len(sent) == 1
    assert "缺少模型配置" in sent[0]["message"]


@pytest.mark.parametrize("provider", ["gemini", "openai"])
def test_daily_invalid_model_address_alerts_without_secret(
    monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    sent: list[dict[str, str]] = []

    class FakeNotifier:
        def __init__(self, app_id: str, app_secret: SecretStr) -> None:
            pass

        def send_text(self, target: str, target_type: str, message: str, *, event_key: str) -> str:
            sent.append({"message": message, "key": event_key})
            return "om_test"

    monkeypatch.setattr(cli, "FeishuNotifier", FakeNotifier)
    monkeypatch.setattr(cli, "retry_approved_deliveries", lambda *a, **k: [])
    sec = Path(cli.secrets_path())
    sec.write_text(
        '[gemini]\napi_key = "g-key"\n'
        + ('base_url = "http://private-gemini.example/secret"\n' if provider == "gemini" else "")
        + '[openai]\napi_key = "o-key"\n'
        + ('base_url = "http://private-openai.example/secret"\n' if provider == "openai" else "")
        + '[feishu]\napp_id = "cli-test"\napp_secret = "f-secret"\n',
        encoding="utf-8",
    )
    assert cli.main(["daily"]) == 1
    assert cli.main(["daily"]) == 1
    assert len(sent) == 1
    assert sent[0]["key"].endswith(":invalid_model")
    assert "模型接入配置不合法" in sent[0]["message"]
    assert "private-" not in sent[0]["message"]


def test_daily_bad_settings_returns_1(workspace_dir: Path) -> None:
    (workspace_dir / "settings.toml").write_text("[gemini]\n", encoding="utf-8")
    assert cli.main(["daily"]) == 1


def test_wechat_check(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(cli.WeChatClient, "draft_count", lambda self: 3)
    assert cli.main(["wechat-check"]) == 0
    assert "草稿箱现有 3 篇" in capsys.readouterr().out


def test_wechat_check_reports_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(self: object) -> int:
        raise HttpError("连接 api.weixin.qq.com 失败：w-secret")

    monkeypatch.setattr(cli.WeChatClient, "draft_count", fail)
    assert cli.main(["wechat-check"]) == 1
    output = capsys.readouterr()
    assert "[x]" in output.out
    assert "w-secret" not in output.out + output.err


def test_wechat_check_without_section(monkeypatch: pytest.MonkeyPatch) -> None:
    Path(cli.secrets_path()).write_text('[gemini]\napi_key = "g-key"\n', encoding="utf-8")
    assert cli.main(["wechat-check"]) == 1


# ---------------------------------------------------------------- Gemini 兜底


def _ok(text: str) -> dict[str, Any]:
    return {"candidates": [{"content": {"parts": [{"text": text}]}}]}


def test_gemini_drops_grounding_on_400(monkeypatch: pytest.MonkeyPatch) -> None:
    payloads: list[dict[str, Any]] = []

    def fake(url: str, payload: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        payloads.append(json.loads(json.dumps(payload)))
        if len(payloads) == 1:
            raise HttpError("bad", 400, "tools not supported")
        return _ok("正文")

    monkeypatch.setattr(llm, "request_json", fake)
    w = llm.GeminiWriter(llm.SecretStr("k"), "m")
    assert w.generate("p") == "正文"
    assert "tools" in payloads[0]
    assert "tools" not in payloads[1]


def test_gemini_falls_back_to_available_pro_model(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake(url: str, payload: dict[str, Any] | None = None, **_: Any) -> dict[str, Any]:
        calls.append(url)
        if url.endswith("pageSize=200"):
            models = [
                {
                    "name": "models/gemini-2.5-pro",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {"name": "models/gemini-3-pro", "supportedGenerationMethods": ["generateContent"]},
                # 名称含 -pro 但不是纯文本写作模型，不能被选中（今天的事故）
                {
                    "name": "models/nano-banana-pro-preview",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3-pro-image-preview",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-3.1-pro-preview-customtools",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {
                    "name": "models/gemini-2.9-pro-preview",
                    "supportedGenerationMethods": ["generateContent"],
                },
                {"name": "models/embed", "supportedGenerationMethods": ["embedContent"]},
            ]
            return {"models": models}
        if "/old-model:" in url:
            raise HttpError("nf", 404)
        return _ok("正文")

    monkeypatch.setattr(llm, "request_json", fake)
    w = llm.GeminiWriter(llm.SecretStr("k"), "old-model")
    assert w.generate("p") == "正文"
    assert w.model == "gemini-3-pro"


def test_gemini_empty_answer_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm, "request_json", lambda *a, **k: {"candidates": []})
    with pytest.raises(LLMError):
        llm.GeminiWriter(llm.SecretStr("k"), "m").generate("p")


def test_openai_judge_parses_json(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = {"choices": [{"message": {"content": '{"scores": {"hook": 4}}'}}]}
    monkeypatch.setattr(llm, "request_json", lambda *a, **k: resp)
    assert llm.OpenAIJudge(llm.SecretStr("k"), "m").judge("s", "u") == {"scores": {"hook": 4}}


def test_openai_judge_rejects_non_json(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = {"choices": [{"message": {"content": "not json"}}]}
    monkeypatch.setattr(llm, "request_json", lambda *a, **k: resp)
    with pytest.raises(LLMError):
        llm.OpenAIJudge(llm.SecretStr("k"), "m").judge("s", "u")


def test_cover_shrinks_long_phrase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cover_mod, "_font", lambda _p, size: ImageFont.load_default(size=size))
    out = make_cover(
        "一个非常非常非常非常非常长的封面短语", "芒市", tmp_path / "c.jpg", Path("fake.ttc")
    )
    assert is_valid_jpeg(out)


def test_cover_without_font_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cover_mod, "find_songti", lambda: None)
    with pytest.raises(CoverError):
        make_cover("芒市", "芒市", tmp_path / "c.jpg")


# ---------------------------------------------------------------- 传输安全


@pytest.mark.parametrize("url", ["http://relay.example.com", "ftp://x", "https://"])
def test_custom_base_url_must_be_https(url: str) -> None:
    with pytest.raises(ValueError, match="https"):
        llm.GeminiWriter(llm.SecretStr("k"), "m", llm.SecretStr(url))


def test_https_base_url_accepted() -> None:
    j = llm.OpenAIJudge(llm.SecretStr("k"), "m", llm.SecretStr("https://relay.example.com/v1/"))
    assert j._base == "https://relay.example.com/v1"


def test_opener_refuses_redirects() -> None:
    opener = http.build_opener()
    assert any(isinstance(h, http.NoRedirect) for h in opener.handlers)
    req = urllib.request.Request("https://a.example.com/x")
    assert (
        http.NoRedirect().redirect_request(req, None, 302, "Found", {}, "https://b.example.com/")
        is None
    )


def test_gemini_other_400_is_not_downgraded(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(*_: Any, **__: Any) -> dict[str, Any]:
        raise HttpError("bad", 400, "invalid generationConfig")

    monkeypatch.setattr(llm, "request_json", fake)
    with pytest.raises(HttpError):
        llm.GeminiWriter(llm.SecretStr("k"), "m").generate("p")


def test_gemini_no_pro_fallback_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(url: str, *_: Any, **__: Any) -> dict[str, Any]:
        if url.endswith("pageSize=200"):
            gen = {"supportedGenerationMethods": ["generateContent"]}
            return {"models": [{"name": "models/gemini-flash-lite", **gen}]}
        raise HttpError("nf", 404)

    monkeypatch.setattr(llm, "request_json", fake)
    with pytest.raises(LLMError):
        llm.GeminiWriter(llm.SecretStr("k"), "old").generate("p")


# ---------------------------------------------------------------- 微信接口


def _client(monkeypatch: pytest.MonkeyPatch, responses: dict[str, Any]) -> Any:
    calls: list[tuple[str, str]] = []

    def fake(url: str, payload: Any = None, *, method: str = "POST", **_: Any) -> Any:
        key = url.split("/cgi-bin/")[1].split("?", maxsplit=1)[0]
        calls.append((method, key))
        return responses[key]

    monkeypatch.setattr(wechat, "request_json", fake)
    c = wechat.WeChatClient("wx", llm.SecretStr("s"))
    c._token = SecretStr("t")
    return c, calls


def test_draft_count_uses_get_and_requires_total(monkeypatch: pytest.MonkeyPatch) -> None:
    c, calls = _client(monkeypatch, {"draft/count": {"total_count": 2}})
    assert c.draft_count() == 2
    assert calls == [("GET", "draft/count")]
    c, _ = _client(monkeypatch, {"draft/count": {}})
    with pytest.raises(wechat.WeChatError):
        c.draft_count()


def test_find_draft_matches_title(monkeypatch: pytest.MonkeyPatch) -> None:
    items = {
        "total_count": 3,
        "item": [
            {"media_id": "m1", "content": {"news_item": [{"title": "别的"}]}},
            {
                "media_id": "m2",
                "content": {
                    "news_item": [
                        {
                            "title": "芒市",
                            "thumb_media_id": "thumb-2",
                            "content": "<p>批准稿正文</p>",
                            "digest": "批准稿摘要",
                        }
                    ]
                },
            },
            {
                # 同标题同封面但正文不同的旧草稿：提供 content 时不能误认
                "media_id": "m3",
                "content": {
                    "news_item": [
                        {
                            "title": "芒市",
                            "thumb_media_id": "thumb-2",
                            "content": "<p>旧稿正文</p>",
                            "digest": "批准稿摘要",
                        }
                    ]
                },
            },
        ],
    }
    c, _ = _client(monkeypatch, {"draft/batchget": items})
    # 不提供内容核对：同标题同封面两篇，歧义拒绝
    with pytest.raises(wechat.WeChatError, match="人工确认"):
        c.find_draft("芒市", "thumb-2")
    assert c.find_draft("芒市", "别的封面") is None
    # 提供正文与摘要：唯一确认本次批准稿
    assert c.find_draft("芒市", "thumb-2", content="<p>批准稿正文</p>", digest="批准稿摘要") == "m2"
    assert c.find_draft("芒市", "thumb-2", content="<p>不存在</p>", digest="批准稿摘要") is None
    assert c.find_draft("芒市", "thumb-2", content="<p>批准稿正文</p>", digest="别的摘要") is None


# ---------------------------------------------------------------- preflight


def test_preflight_all_ok(monkeypatch: pytest.MonkeyPatch, workspace_dir: Path) -> None:
    store = cli.SqliteState(workspace_dir)
    store.initialize()
    store.create_topic("topic-1", "芒市")
    monkeypatch.setattr(cli.WeChatClient, "draft_count", lambda self: 1)
    monkeypatch.setattr(cli, "find_songti", lambda: Path("f.ttc"))
    monkeypatch.setattr(cli.ImageFont, "truetype", lambda *a, **k: object())
    monkeypatch.setattr(cli, "_check_schedule", lambda: (True, "计划任务已注册"))
    assert cli.main(["preflight"]) == 0


def test_preflight_rejects_unloadable_cover_font(
    monkeypatch: pytest.MonkeyPatch, workspace_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = cli.SqliteState(workspace_dir)
    store.initialize()
    store.create_topic("topic-1", "芒市")
    monkeypatch.setattr(cli.WeChatClient, "draft_count", lambda self: 1)
    monkeypatch.setattr(cli, "find_songti", lambda: Path("broken.otf"))

    def bad_font(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("cannot open resource")

    monkeypatch.setattr(cli.ImageFont, "truetype", bad_font)
    monkeypatch.setattr(cli, "_check_schedule", lambda: (True, "计划任务已注册"))
    assert cli.main(["preflight"]) == 1
    assert "[x] 没有可用的中文宋体" in capsys.readouterr().out


def test_preflight_reports_each_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(self: object) -> int:
        raise HttpError("连接失败")

    monkeypatch.setattr(cli.WeChatClient, "draft_count", fail)
    monkeypatch.setattr(cli, "find_songti", lambda: None)
    monkeypatch.setattr(cli, "_check_schedule", lambda: (False, "计划任务 inkloop-daily 不存在"))
    assert cli.main(["preflight"]) == 1
    out = capsys.readouterr().out
    assert out.count("[x]") == 4  # 接口、字体、选题、计划任务


def test_preflight_bad_config_returns_1(workspace_dir: Path) -> None:
    (workspace_dir / "settings.toml").write_text("[gemini]\n", encoding="utf-8")
    assert cli.main(["preflight"]) == 1


def test_check_schedule_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.sys, "platform", "linux")
    assert cli._check_schedule()[0]


def test_check_schedule_missing_task(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.sys, "platform", "win32")

    class R:
        returncode = 1

    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: R())
    ok, msg = cli._check_schedule()
    assert not ok
    assert "不存在" in msg


def test_check_schedule_query_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.sys, "platform", "win32")

    def boom(*_: Any, **__: Any) -> None:
        raise OSError("no schtasks")

    monkeypatch.setattr(cli.subprocess, "run", boom)
    assert not cli._check_schedule()[0]


def test_openai_judge_404_gives_config_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(*_: Any, **__: Any) -> dict[str, Any]:
        raise HttpError("nf", 404)

    monkeypatch.setattr(llm, "request_json", fake)
    with pytest.raises(LLMError, match="judge_model"):
        llm.OpenAIJudge(llm.SecretStr("k"), "gpt-x").judge("s", "u")
