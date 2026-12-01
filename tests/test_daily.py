import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from inkloop.adapters.wechat import WeChatError, _check
from inkloop.core.article import (
    ArticleError,
    average_score,
    count_chars,
    parse_article,
    render_html,
    write_and_refine,
)
from inkloop.core.daily import next_topic, run_daily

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


class FakeWriter:
    def __init__(self) -> None:
        self.calls = 0

    def generate(self, prompt: str) -> str:
        self.calls += 1
        return RAW


class FakeJudge:
    def __init__(self, scores: list[float]) -> None:
        self.scores = scores
        self.calls = 0

    def judge(self, system: str, user: str) -> dict[str, Any]:
        s = self.scores[min(self.calls, len(self.scores) - 1)]
        self.calls += 1
        return {"scores": {"hook": s, "geo": s}, "must_fix": [] if s >= 4 else ["改开头"]}


class FakePublisher:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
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


def _ws(tmp_path: Path) -> Path:
    (tmp_path / "topics.md").write_text(
        "# 选题\n- [x] 旧题\n- [ ] 芒市｜从一样傣味小吃切入\n", encoding="utf-8"
    )
    return tmp_path


NOW = datetime(2026, 12, 2, 3, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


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
    a = parse_article(RAW.replace("这是推测。", "<script>x</script>"))
    out = render_html(a)
    assert "<script>" not in out
    assert "<h3" in out
    assert "参考来源" in out


def test_average_score_ignores_bad_values() -> None:
    assert average_score({"scores": {"a": 4, "b": 5, "c": "x"}}) == 4.5
    assert average_score({}) == 0.0


def test_refine_stops_when_passing() -> None:
    w, j = FakeWriter(), FakeJudge([4.5])
    d = write_and_refine(w, j, "芒市", "", max_rounds=2)
    assert (w.calls, j.calls, d.score) == (1, 1, 4.5)


def test_refine_stops_when_no_gain_and_keeps_best() -> None:
    w, j = FakeWriter(), FakeJudge([3.0, 3.1])
    d = write_and_refine(w, j, "芒市", "", max_rounds=2, min_gain=0.2)
    assert j.calls == 2
    assert d.score == 3.1


def test_next_topic_skips_done(tmp_path: Path) -> None:
    t = next_topic(_ws(tmp_path) / "topics.md")
    assert t is not None
    assert t.place == "芒市"


def test_daily_end_to_end_and_idempotent(tmp_path: Path) -> None:
    ws, pub = _ws(tmp_path), FakePublisher()
    r = run_daily(ws, writer=FakeWriter(), judge=FakeJudge([4.5]), publisher=pub, now=NOW)
    assert r.status == "done", r.message
    assert pub.drafts[0]["thumb_media_id"] == "thumb-1"
    assert (ws / "out/2026-12-02/cover.jpg").is_file()
    assert "- [x] 芒市" in (ws / "topics.md").read_text(encoding="utf-8")
    again = run_daily(ws, writer=FakeWriter(), judge=FakeJudge([4.5]), publisher=pub, now=NOW)
    assert again.status == "already_done"
    assert len(pub.drafts) == 1


def test_daily_resumes_without_rewriting_after_publish_failure(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    w = FakeWriter()
    r = run_daily(ws, writer=w, judge=FakeJudge([4.5]), publisher=FakePublisher(fail=True), now=NOW)
    assert r.status == "failed"
    assert "48001" in r.message
    state = json.loads((ws / "out/2026-12-02/state.json").read_text(encoding="utf-8"))
    assert state["article"]
    assert state["thumb_media_id"] == "thumb-1"
    assert (ws / "out/2026-12-02/article.html").is_file()
    pub = FakePublisher()
    r2 = run_daily(ws, writer=w, judge=FakeJudge([4.5]), publisher=pub, now=NOW)
    assert r2.status == "done"
    assert w.calls == 1
    assert pub.uploads == 0


def test_daily_no_topic(tmp_path: Path) -> None:
    r = run_daily(tmp_path, writer=FakeWriter(), judge=FakeJudge([5]), publisher=None, now=NOW)
    assert r.status == "no_topic"


def test_wechat_error_hint() -> None:
    with pytest.raises(WeChatError, match="白名单"):
        _check({"errcode": 40164, "errmsg": "invalid ip"}, "stable_token")
    assert _check({"errcode": 0, "media_id": "m"}, "x")["media_id"] == "m"


class BrokenJudge:
    def judge(self, system: str, user: str) -> dict[str, Any]:
        raise RuntimeError("评审服务不可用")


def test_refine_keeps_draft_when_judge_fails() -> None:
    d = write_and_refine(FakeWriter(), BrokenJudge(), "芒市", "", max_rounds=2)
    assert d.score == 0.0
    assert "error" in d.history[0]
