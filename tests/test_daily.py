import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from PIL import ImageFont

from inkloop.adapters.wechat import WeChatError, _check
from inkloop.core import cover as cover_mod
from inkloop.core.article import (
    DIMENSIONS,
    ArticleError,
    average_score,
    count_chars,
    parse_article,
    render_html,
    validate_feedback,
    write_and_refine,
)
from inkloop.core.daily import mark_topic_done, next_topic, run_daily, workspace_lock
from inkloop.ports import LLMError

BODY = "\n\n".join(["## 一碗撒撇", "我在芒市的早市上吃到撒撇。" * 80, "这是推测。" * 30])
RAW = f"""【标题】芒市人为什么爱吃苦？
【封面短语】芒市的苦
【摘要】从一碗撒撇说起。
【正文】
{BODY}
【参考来源】
- 《德宏州志》
- 某媒体报道
"""
NOW = datetime(2026, 12, 2, 3, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
TOMORROW = datetime(2026, 12, 3, 3, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


@pytest.fixture(autouse=True)
def _fake_font(monkeypatch: pytest.MonkeyPatch) -> None:
    """CI 机器不一定装了中文字体；测试只验证流程，不验证字形。"""
    monkeypatch.setattr(cover_mod, "find_songti", lambda: Path("fake.ttc"))
    monkeypatch.setattr(cover_mod, "_font", lambda _p, size: ImageFont.load_default(size=size))


def _fb(score: int, must_fix: list[str] | None = None) -> dict[str, Any]:
    return {"scores": dict.fromkeys(DIMENSIONS, score), "must_fix": must_fix or []}


class FakeWriter:
    def __init__(self) -> None:
        self.calls = 0

    def generate(self, prompt: str) -> str:
        self.calls += 1
        return RAW


class FakeJudge:
    def __init__(self, scores: list[int], fail_first: int = 0) -> None:
        self.scores = scores
        self.fail_first = fail_first
        self.calls = 0

    def judge(self, system: str, user: str) -> dict[str, Any]:
        self.calls += 1
        if self.calls <= self.fail_first:
            raise LLMError("评审服务不可用")
        s = self.scores[min(self.calls - self.fail_first - 1, len(self.scores) - 1)]
        return _fb(s, [] if s >= 4 else ["改开头"])


class FakePublisher:
    def __init__(self, fail: bool = False, existing: str | None = None) -> None:
        self.fail = fail
        self.existing = existing
        self.drafts: list[dict[str, Any]] = []
        self.uploads = 0

    def upload_image(self, path: Path) -> str:
        assert path.is_file()
        self.uploads += 1
        return "thumb-1"

    def add_draft(self, article: dict[str, Any]) -> str:
        if self.fail:
            raise WeChatError(48001, "api unauthorized", "draft/add")
        self.drafts.append(article)
        return "draft-1"

    def find_draft(self, title: str) -> str | None:
        return self.existing


def _ws(tmp_path: Path) -> Path:
    (tmp_path / "topics.md").write_text(
        "# 选题\n- [x] 旧题\n- [ ] 芒市｜从一样傣味小吃切入\n- [ ] 腾冲\n", encoding="utf-8"
    )
    return tmp_path


def _state(ws: Path, day: str = "2026-12-02") -> dict[str, Any]:
    data: dict[str, Any] = json.loads((ws / "out" / day / "state.json").read_text(encoding="utf-8"))
    return data


def _run(ws: Path, **kw: Any) -> Any:
    kw.setdefault("writer", FakeWriter())
    kw.setdefault("judge", FakeJudge([5]))
    kw.setdefault("publisher", FakePublisher())
    kw.setdefault("now", NOW)
    return run_daily(ws, **kw)


# ---------------------------------------------------------------- 文章


def test_parse_article() -> None:
    a = parse_article(RAW)
    assert a.title == "芒市人为什么爱吃苦？"
    assert a.cover_phrase == "芒市的苦"
    assert a.references == ["《德宏州志》", "某媒体报道"]
    assert count_chars(a.body) > 500


def test_parse_missing_body_raises() -> None:
    with pytest.raises(ArticleError):
        parse_article("【标题】只有标题")


def test_render_escapes_html() -> None:
    out = render_html(parse_article(RAW.replace("这是推测。", "<script>x</script>")))
    assert "<script>" not in out
    assert "<h3" in out
    assert "参考来源" in out


@pytest.mark.parametrize(
    "fb",
    [
        {"scores": {"hook": 5}},  # 缺六项
        {"scores": {**dict.fromkeys(DIMENSIONS, 4), "hook": 6}},  # 越界
        {"scores": {**dict.fromkeys(DIMENSIONS, 4), "hook": True}},  # 布尔不是分数
        {"scores": dict.fromkeys(DIMENSIONS, 4), "must_fix": "改开头"},  # 不是列表
        {},
    ],
)
def test_incomplete_feedback_rejected(fb: dict[str, Any]) -> None:
    with pytest.raises(LLMError):
        validate_feedback(fb)


def test_average_score() -> None:
    assert average_score(validate_feedback(_fb(4))) == 4.0


def test_refine_stops_when_passing() -> None:
    w, j = FakeWriter(), FakeJudge([5])
    d = write_and_refine(w, j, "芒市", "", max_rounds=2)
    assert (w.calls, j.calls, d.score) == (1, 1, 5.0)


def test_refine_stops_when_no_gain_and_keeps_best() -> None:
    j = FakeJudge([3, 3])
    d = write_and_refine(FakeWriter(), j, "芒市", "", max_rounds=2, min_gain=0.2)
    assert j.calls == 2
    assert d.score == 3.0


def test_refine_reports_progress_and_marks_unreviewed() -> None:
    seen: list[dict[str, Any]] = []
    judge = FakeJudge([5], fail_first=1)
    d = write_and_refine(FakeWriter(), judge, "芒市", "", on_progress=seen.append)
    assert not d.reviewed
    assert "candidate" in seen[0]


# ---------------------------------------------------------------- 选题


def test_next_topic_skips_done(tmp_path: Path) -> None:
    assert next_topic(_ws(tmp_path) / "topics.md") == "芒市｜从一样傣味小吃切入"


def test_mark_topic_by_text_survives_reorder(tmp_path: Path) -> None:
    f = _ws(tmp_path) / "topics.md"
    f.write_text("- [ ] 新插入的题\n- [ ] 芒市｜从一样傣味小吃切入\n", encoding="utf-8")
    assert mark_topic_done(f, "芒市｜从一样傣味小吃切入", "done")
    text = f.read_text(encoding="utf-8")
    assert "- [ ] 新插入的题" in text
    assert "- [x] 芒市" in text
    assert not mark_topic_done(f, "芒市｜从一样傣味小吃切入", "done")  # 已核销


# ---------------------------------------------------------------- 每日任务


def test_daily_end_to_end_and_idempotent(tmp_path: Path) -> None:
    ws, pub = _ws(tmp_path), FakePublisher()
    r = _run(ws, publisher=pub)
    assert r.status == "done", r.message
    assert pub.drafts[0]["thumb_media_id"] == "thumb-1"
    assert (ws / "out/2026-12-02/cover.jpg").is_file()
    assert "- [x] 芒市" in (ws / "topics.md").read_text(encoding="utf-8")
    again = _run(ws, publisher=pub)
    assert again.status == "already_done"
    assert len(pub.drafts) == 1
    assert not (ws / "out/.daily.lock").exists()


def test_publish_failure_resumes_without_rewriting(tmp_path: Path) -> None:
    ws, w = _ws(tmp_path), FakeWriter()
    r = _run(ws, writer=w, publisher=FakePublisher(fail=True))
    assert r.status == "failed"
    assert "48001" in r.message
    assert _state(ws)["thumb_media_id"] == "thumb-1"
    assert (ws / "out/2026-12-02/article.html").is_file()
    pub = FakePublisher()
    r2 = _run(ws, writer=w, publisher=pub, now=TOMORROW)
    assert r2.status == "done"  # 跨过零点也恢复原任务
    assert w.calls == 1
    assert pub.uploads == 0
    assert not (ws / "out/2026-12-03").exists()


def test_unknown_draft_result_is_reconciled_not_resubmitted(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _run(ws, publisher=FakePublisher(fail=True))
    assert _state(ws)["draft_pending"] is True  # 提交前已记下「提交中」
    pub = FakePublisher(existing="draft-found")
    assert _run(ws, publisher=pub).status == "done"
    assert pub.drafts == []
    assert _state(ws)["draft_media_id"] == "draft-found"


def test_judge_failure_keeps_draft_and_retries_only_review(tmp_path: Path) -> None:
    ws, w, pub = _ws(tmp_path), FakeWriter(), FakePublisher()
    r = _run(ws, writer=w, judge=FakeJudge([5], fail_first=1), publisher=pub)
    assert r.status == "failed"
    assert pub.drafts == []  # 没评审过的稿不进草稿箱
    assert _run(ws, writer=w, publisher=pub).status == "done"
    assert w.calls == 1  # 只补评审，不重写初稿


def test_missing_mark_is_completed_on_rerun(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _run(ws)
    state = _state(ws)
    state["topic_marked"] = False  # 模拟上次在核销前退出
    (ws / "out/2026-12-02/state.json").write_text(json.dumps(state), encoding="utf-8")
    (ws / "topics.md").write_text("- [ ] 芒市｜从一样傣味小吃切入\n", encoding="utf-8")
    pub = FakePublisher()
    assert _run(ws, publisher=pub).status == "done"
    assert pub.drafts == []
    assert "- [x]" in (ws / "topics.md").read_text(encoding="utf-8")


def test_concurrent_run_is_refused(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    with workspace_lock(ws / "out/.daily.lock"):
        assert _run(ws).status == "busy"


def test_stale_lock_is_cleared(tmp_path: Path) -> None:
    lock = tmp_path / "out/.daily.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("1", encoding="utf-8")
    old = time.time() - 4 * 3600
    os.utime(lock, (old, old))
    with workspace_lock(lock):
        assert lock.exists()
    assert not lock.exists()


def test_missing_font_fails_without_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cover_mod, "find_songti", lambda: None)
    pub = FakePublisher()
    r = _run(_ws(tmp_path), publisher=pub)
    assert r.status == "failed"
    assert "字体" in r.message
    assert pub.uploads == 0


def test_daily_no_topic(tmp_path: Path) -> None:
    assert _run(tmp_path, publisher=None).status == "no_topic"


def test_wechat_error_hint() -> None:
    with pytest.raises(WeChatError, match="白名单"):
        _check({"errcode": 40164, "errmsg": "invalid ip"}, "stable_token")
    assert _check({"errcode": 0, "media_id": "m"}, "x")["media_id"] == "m"
