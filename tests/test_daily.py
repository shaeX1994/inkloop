import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from PIL import Image, ImageFont
from pydantic import SecretStr

from inkloop.adapters import wechat as wechat_mod
from inkloop.adapters.wechat import WeChatClient, WeChatError, WeChatUncertain, _check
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
from inkloop.core.daily import (
    approve_review,
    mark_claimed_topic_done,
    mark_topic_done,
    next_topic,
    publish_approved,
    resolve_draft,
    resolve_upload,
    retry_approved,
    run_daily,
    workspace_lock,
)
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
    account_id = "account"

    def __init__(
        self, fail: bool = False, existing: str | None = None, uncertain: bool = False
    ) -> None:
        self.fail = fail
        self.existing = existing
        self.uncertain = uncertain
        self.drafts: list[dict[str, Any]] = []
        self.uploads = 0

    def upload_image(self, path: Path) -> str:
        assert path.is_file()
        self.uploads += 1
        return "thumb-1"

    def add_draft(self, article: dict[str, Any]) -> str:
        if self.fail:
            raise WeChatError(48001, "api unauthorized", "draft/add")
        if self.uncertain:
            raise TimeoutError("响应丢失")
        self.drafts.append(article)
        return "draft-1"

    def find_draft(self, title: str, thumb_media_id: str) -> str | None:
        assert title == "芒市人为什么爱吃苦？"
        assert thumb_media_id == "thumb-1"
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
    kw.setdefault("now", NOW)
    return run_daily(ws, **kw)


def _approve(ws: Path, day: str = "2026-12-02") -> None:
    approve_review(ws, day, parse_article(RAW))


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


def test_render_heading_followed_immediately_by_body() -> None:
    article = parse_article(RAW)
    article.body = "## 小标题\n正文不应进入标题"
    out = render_html(article)
    assert "小标题</h3>" in out
    assert "正文不应进入标题</p>" in out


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
    class VersionedWriter(FakeWriter):
        def generate(self, prompt: str) -> str:
            self.calls += 1
            if self.calls == 1:
                return RAW.replace("芒市人为什么爱吃苦？", "首版标题")
            return RAW.replace("芒市人为什么爱吃苦？", "次版标题")

    writer = VersionedWriter()
    judge = FakeJudge([4, 3])
    draft = write_and_refine(writer, judge, "芒市", "", max_rounds=2, min_gain=0.2, pass_score=5.0)
    assert writer.calls == 2
    assert judge.calls == 2
    assert draft.score == 4.0
    assert draft.article.title == "首版标题"


def test_refine_keeps_best_checked_draft_when_rewrite_generation_fails() -> None:
    class FailingRewriteWriter(FakeWriter):
        def generate(self, prompt: str) -> str:
            self.calls += 1
            if self.calls == 1:
                return RAW
            raise LLMError("模型超时")

    writer = FailingRewriteWriter()
    judge = FakeJudge([3])
    checkpoint: dict[str, Any] = {}
    with pytest.raises(ArticleError):
        write_and_refine(
            writer,
            judge,
            "芒市",
            "",
            max_rounds=2,
            on_progress=checkpoint.update,
        )

    assert writer.calls == 3
    assert judge.calls == 1
    assert checkpoint.get("score") == 3.0
    best = checkpoint["best"]
    assert best["title"] == "芒市人为什么爱吃苦？"


def test_refine_reports_progress_and_marks_unreviewed() -> None:
    seen: list[dict[str, Any]] = []
    judge = FakeJudge([5], fail_first=1)
    d = write_and_refine(FakeWriter(), judge, "芒市", "", on_progress=seen.append)
    assert not d.reviewed
    assert "candidate" in seen[0]


def test_refine_resumes_pending_candidate_without_rewriting() -> None:
    class DistinctWriter(FakeWriter):
        def generate(self, prompt: str) -> str:
            self.calls += 1
            return RAW if self.calls == 1 else RAW.replace("芒市人为什么爱吃苦？", "第二版标题")

    writer = DistinctWriter()
    checkpoint: dict[str, Any] = {}

    def stop_after_revision(progress: dict[str, Any]) -> None:
        checkpoint.update(progress)
        if progress.get("round") == 1 and progress.get("phase") == "judge":
            raise InterruptedError

    with pytest.raises(InterruptedError):
        write_and_refine(writer, FakeJudge([3, 5]), "芒市", "", on_progress=stop_after_revision)
    assert writer.calls == 2
    resumed_judge = FakeJudge([5])
    draft = write_and_refine(
        writer, resumed_judge, "芒市", "", checkpoint=checkpoint, on_progress=checkpoint.update
    )
    assert writer.calls == 2
    assert resumed_judge.calls == 1
    assert draft.article.title == "第二版标题"
    assert [entry["round"] for entry in draft.history] == [0, 1]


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
    r = _run(ws)
    assert r.status == "awaiting_review", r.message
    assert pub.drafts == []
    assert pub.uploads == 0
    assert not (ws / "out/2026-12-02/cover.jpg").exists()
    assert publish_approved(ws, "2026-12-02", pub).status == "failed"
    _approve(ws)
    assert publish_approved(ws, "2026-12-02", pub).status == "done"
    state = _state(ws)
    assert state["upload_pending"] is False
    assert state["upload_attempt_id"] is None
    assert state["draft_pending"] is False
    assert state["draft_attempt_id"] is None
    assert pub.drafts[0]["thumb_media_id"] == "thumb-1"
    assert pub.uploads == 1
    with Image.open(ws / "out/2026-12-02/cover.jpg") as cover:
        assert cover.format == "JPEG"
        assert cover.size == cover_mod.SIZE
    assert "- [x] 芒市" in (ws / "topics.md").read_text(encoding="utf-8")
    again = _run(ws)
    assert again.status == "already_done"
    assert publish_approved(ws, "2026-12-02", pub).status == "done"
    assert len(pub.drafts) == 1


def test_corrupt_cover_is_regenerated_before_upload(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    day_dir = ws / "out" / "2026-12-02"
    cover_path = day_dir / "cover.jpg"
    cover_path.parent.mkdir(parents=True, exist_ok=True)
    cover_path.write_bytes(b"")

    article = parse_article(RAW)
    state = _state(ws)
    state["cover_phrase"] = article.cover_phrase
    (day_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")

    pub = FakePublisher()
    result = publish_approved(ws, "2026-12-02", pub)

    assert result.status == "done"
    assert pub.uploads == 1
    assert cover_mod.is_valid_jpeg(cover_path) is True
    with Image.open(cover_path) as im:
        assert im.format == "JPEG"


def test_publish_failure_resumes_without_rewriting(tmp_path: Path) -> None:
    ws, w = _ws(tmp_path), FakeWriter()
    assert _run(ws, writer=w).status == "awaiting_review"
    _approve(ws)
    failing_pub = FakePublisher(fail=True)
    r = publish_approved(ws, "2026-12-02", failing_pub)
    assert r.status == "failed"
    assert "48001" in r.message
    assert _state(ws)["thumb_media_id"] == "thumb-1"
    assert failing_pub.uploads == 1
    assert (ws / "out/2026-12-02/article.html").is_file()
    pub = FakePublisher()
    r2 = publish_approved(ws, "2026-12-02", pub)
    assert r2.status == "done"
    assert w.calls == 1
    assert _run(ws, writer=w, now=TOMORROW).status == "awaiting_review"
    assert w.calls == 2
    assert pub.uploads == 0
    assert (ws / "out/2026-12-03").exists()


def test_unknown_draft_result_is_reconciled_not_resubmitted(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    assert publish_approved(ws, "2026-12-02", FakePublisher(uncertain=True)).status == (
        "needs_reconciliation"
    )
    assert _state(ws)["draft_pending"] is True  # 提交前已记下「提交中」
    pub = FakePublisher(existing="draft-found")
    assert publish_approved(ws, "2026-12-02", pub).status == "done"
    assert pub.drafts == []
    assert _state(ws)["draft_media_id"] == "draft-found"


def test_unknown_draft_not_found_requires_reconciliation(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    publish_approved(ws, "2026-12-02", FakePublisher(uncertain=True))
    pub = FakePublisher()
    assert publish_approved(ws, "2026-12-02", pub).status == "needs_reconciliation"
    assert pub.drafts == []


def test_manual_draft_reconciliation_allows_safe_completion(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    publish_approved(ws, "2026-12-02", FakePublisher(uncertain=True))
    resolve_draft(ws, "2026-12-02", "draft-found", _state(ws)["draft_attempt_id"])
    pub = FakePublisher()
    assert publish_approved(ws, "2026-12-02", pub).status == "done"
    assert pub.drafts == []
    assert _state(ws)["draft_media_id"] == "draft-found"


def test_unknown_image_upload_needs_manual_reconciliation(tmp_path: Path) -> None:
    class LostImage(FakePublisher):
        def upload_image(self, path: Path) -> str:
            raise TimeoutError("响应丢失")

    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    assert publish_approved(ws, "2026-12-02", LostImage()).status == "needs_reconciliation"
    pub = FakePublisher()
    assert publish_approved(ws, "2026-12-02", pub).status == "needs_reconciliation"
    assert pub.uploads == 0
    resolve_upload(ws, "2026-12-02", "thumb-1", _state(ws)["upload_attempt_id"])
    assert publish_approved(ws, "2026-12-02", pub).status == "done"
    assert pub.uploads == 0


@pytest.mark.parametrize("stage", ["upload", "draft"])
def test_stale_resolution_cannot_clear_new_attempt(tmp_path: Path, stage: str) -> None:
    class UncertainPublisher(FakePublisher):
        def upload_image(self, path: Path) -> str:
            if stage == "upload":
                assert _state(ws)["upload_pending"] is True
                assert _state(ws)["upload_attempt_id"]
                raise TimeoutError("响应丢失")
            return super().upload_image(path)

        def add_draft(self, article: dict[str, Any]) -> str:
            if stage == "draft":
                assert _state(ws)["draft_pending"] is True
                assert _state(ws)["draft_attempt_id"]
                raise TimeoutError("响应丢失")
            return super().add_draft(article)

    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    pending_key = f"{stage}_pending"
    attempt_key = f"{stage}_attempt_id"
    resolve = resolve_upload if stage == "upload" else resolve_draft
    assert publish_approved(ws, "2026-12-02", UncertainPublisher()).status == "needs_reconciliation"
    attempt_a = _state(ws)[attempt_key]
    resolve(ws, "2026-12-02", None, attempt_a, confirmed_absent=True)
    cleared = _state(ws)
    assert cleared[pending_key] is False
    assert cleared[attempt_key] is None

    assert publish_approved(ws, "2026-12-02", UncertainPublisher()).status == "needs_reconciliation"
    attempt_b = _state(ws)[attempt_key]
    assert attempt_b != attempt_a
    with pytest.raises(ArticleError, match="尝试 ID"):
        resolve(ws, "2026-12-02", "remote-old", attempt_a)
    assert _state(ws)[pending_key] is True
    assert _state(ws)[attempt_key] == attempt_b
    resolve(ws, "2026-12-02", "remote-current", attempt_b)
    assert _state(ws)[pending_key] is False
    assert _state(ws)[attempt_key] is None


@pytest.mark.parametrize("stage", ["upload", "draft"])
def test_legacy_pending_can_be_resolved_without_clearing_new_attempt(
    tmp_path: Path, stage: str
) -> None:
    class UncertainImage(FakePublisher):
        def upload_image(self, path: Path) -> str:
            raise TimeoutError("响应丢失")

    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    publisher = UncertainImage() if stage == "upload" else FakePublisher(uncertain=True)
    assert publish_approved(ws, "2026-12-02", publisher).status == "needs_reconciliation"
    state = _state(ws)
    state.pop(f"{stage}_attempt_id", None)
    (ws / "out/2026-12-02/state.json").write_text(json.dumps(state), encoding="utf-8")
    resolve = resolve_upload if stage == "upload" else resolve_draft
    resolve(ws, "2026-12-02", None, "legacy", confirmed_absent=True)
    assert _state(ws)[f"{stage}_pending"] is False
    assert _state(ws)[f"{stage}_attempt_id"] is None
    assert publish_approved(ws, "2026-12-02", publisher).status == "needs_reconciliation"
    current = _state(ws)[f"{stage}_attempt_id"]
    with pytest.raises(ArticleError, match="尝试 ID"):
        resolve(ws, "2026-12-02", "remote-old", "legacy")
    assert _state(ws)[f"{stage}_pending"] is True
    assert _state(ws)[f"{stage}_attempt_id"] == current


@pytest.mark.parametrize("stage", ["upload", "draft"])
def test_definite_write_failure_clears_attempt(tmp_path: Path, stage: str) -> None:
    class DefiniteFailure(FakePublisher):
        def upload_image(self, path: Path) -> str:
            if stage == "upload":
                raise WeChatError(48001, "api unauthorized", "material/add_material")
            return super().upload_image(path)

        def add_draft(self, article: dict[str, Any]) -> str:
            if stage == "draft":
                raise WeChatError(48001, "api unauthorized", "draft/add")
            return super().add_draft(article)

    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    assert publish_approved(ws, "2026-12-02", DefiniteFailure()).status == "failed"
    assert _state(ws)[f"{stage}_pending"] is False
    assert _state(ws)[f"{stage}_attempt_id"] is None


@pytest.mark.parametrize("stage", ["upload", "draft"])
def test_publisher_exception_does_not_persist_or_report_sensitive_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, stage: str
) -> None:
    class SensitivePublisher(FakePublisher):
        def upload_image(self, path: Path) -> str:
            if stage == "upload":
                raise RuntimeError("SENSITIVE_TOKEN_123")
            return super().upload_image(path)

        def add_draft(self, article: dict[str, Any]) -> str:
            raise RuntimeError("SENSITIVE_TOKEN_123")

    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    with caplog.at_level(logging.DEBUG):
        result = publish_approved(ws, "2026-12-02", SensitivePublisher())

    assert result.status == "needs_reconciliation"
    assert "SENSITIVE_TOKEN_123" not in result.message
    assert "SENSITIVE_TOKEN_123" not in caplog.text
    assert "SENSITIVE_TOKEN_123" not in (ws / "out/2026-12-02/state.json").read_text(
        encoding="utf-8"
    )
    assert _state(ws)["upload_pending" if stage == "upload" else "draft_pending"] is True


def test_judge_failure_keeps_draft_and_retries_only_review(tmp_path: Path) -> None:
    ws, w, pub = _ws(tmp_path), FakeWriter(), FakePublisher()
    r = _run(ws, writer=w, judge=FakeJudge([5], fail_first=1))
    assert r.status == "failed"
    assert pub.drafts == []
    assert _run(ws, writer=w).status == "awaiting_review"
    assert w.calls == 1  # 只补评审，不重写初稿


def test_missing_mark_is_completed_on_rerun(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    assert publish_approved(ws, "2026-12-02", FakePublisher()).status == "done"
    state = _state(ws)
    state["topic_marked"] = False  # 模拟上次在核销前退出
    (ws / "out/2026-12-02/state.json").write_text(json.dumps(state), encoding="utf-8")
    pub = FakePublisher()
    assert publish_approved(ws, "2026-12-02", pub).status == "done"
    assert pub.drafts == []
    assert "- [x]" in (ws / "topics.md").read_text(encoding="utf-8")


def test_completed_draft_can_mark_topic_without_regenerating_cover(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    assert publish_approved(ws, "2026-12-02", FakePublisher()).status == "done"
    state = _state(ws)
    state["topic_marked"] = False
    (ws / "out/2026-12-02/state.json").write_text(json.dumps(state), encoding="utf-8")
    (ws / "out/2026-12-02/cover.jpg").unlink()
    assert publish_approved(ws, "2026-12-02", FakePublisher()).status == "done"
    assert _state(ws)["topic_marked"] is True


def test_claimed_topic_checkbox_ignores_topic_text(tmp_path: Path) -> None:
    topics = tmp_path / "topics.md"
    topics.write_text("- [ ] 题目包含 - [x] 字样 <!-- inkloop:2026-12-02 -->\n", encoding="utf-8")
    assert mark_claimed_topic_done(topics, "2026-12-02", "已存草稿")
    assert topics.read_text(encoding="utf-8").startswith("- [x] 题目包含 - [x]")


def test_missing_topic_file_does_not_mark_done(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    (ws / "topics.md").unlink()
    assert publish_approved(ws, "2026-12-02", FakePublisher()).status == "failed"
    assert not _state(ws).get("topic_marked")


def test_review_approval_uses_edited_article(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _run(ws)
    edited = parse_article(RAW)
    approve_review(ws, "2026-12-02", edited)
    edited.title = "审稿人修改的标题"
    approve_review(ws, "2026-12-02", edited)
    pub = FakePublisher()
    assert publish_approved(ws, "2026-12-02", pub).status == "done"
    assert pub.drafts[0]["title"] == "审稿人修改的标题"
    assert _state(ws)["article"]["title"] != pub.drafts[0]["title"]


def test_review_rejects_empty_article_and_post_upload_edit(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    _run(ws)
    empty = parse_article(RAW)
    empty.body = ""
    with pytest.raises(ArticleError):
        approve_review(ws, "2026-12-02", empty)
    _approve(ws)
    publish_approved(ws, "2026-12-02", FakePublisher(fail=True))
    changed = parse_article(RAW)
    changed.cover_phrase = "新封面"
    with pytest.raises(ArticleError):
        approve_review(ws, "2026-12-02", changed)


def test_out_of_bounds_auto_draft_can_be_repaired_by_human(tmp_path: Path) -> None:
    class ShortWriter(FakeWriter):
        def generate(self, prompt: str) -> str:
            self.calls += 1
            return RAW.replace(BODY, "短" * 600)

    ws = _ws(tmp_path)
    result = _run(ws, writer=ShortWriter(), max_rounds=0)
    assert result.status == "failed"
    article_file = ws / "out/2026-12-02/article.md"
    assert article_file.is_file()
    article_file.write_text("人工修改中的稿件", encoding="utf-8")
    assert _run(ws, writer=ShortWriter(), max_rounds=0).status == "failed"
    assert article_file.read_text(encoding="utf-8") == "人工修改中的稿件"
    approve_review(ws, "2026-12-02", parse_article(RAW))
    assert publish_approved(ws, "2026-12-02", FakePublisher()).status == "done"


def test_previous_day_awaiting_review_does_not_block_today(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    assert _run(ws).status == "awaiting_review"
    assert _run(ws, now=TOMORROW).status == "awaiting_review"
    assert _state(ws, "2026-12-03")["topic"] == "腾冲"
    assert _run(ws, now=TOMORROW, max_pending_review=2).status == "awaiting_review"


def test_future_dir_is_not_recovered(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    future = ws / "out" / "2026-12-03"
    future.mkdir(parents=True)
    future_state = {"topic": "未来题", "candidate": {"title": "未完成", "body": ""}}
    (future / "state.json").write_text(json.dumps(future_state), encoding="utf-8")
    before = (future / "state.json").read_text(encoding="utf-8")

    result = _run(ws)

    assert result.status == "awaiting_review"
    assert (future / "state.json").read_text(encoding="utf-8") == before
    assert not (future / "article.md").exists()
    assert not (future / "article.html").exists()


def test_older_daily_failed_result_does_not_block_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inkloop.core import daily as daily_mod

    ws = _ws(tmp_path)
    older = ws / "out" / "2026-12-01"
    older.mkdir(parents=True)
    (older / "state.json").write_text(json.dumps({"topic": "旧题"}), encoding="utf-8")

    real_run = daily_mod._run

    def fake_run(
        workspace: Path,
        *,
        writer: Any,
        judge: Any,
        today: str,
        max_rounds: int,
        min_gain: float,
        max_pending_review: int,
    ) -> Any:
        if today == "2026-12-01":
            return daily_mod.DailyResult("failed", "旧稿失败", workspace / "out" / "2026-12-01")
        return real_run(
            workspace,
            writer=writer,
            judge=judge,
            today=today,
            max_rounds=max_rounds,
            min_gain=min_gain,
            max_pending_review=max_pending_review,
        )

    monkeypatch.setattr(daily_mod, "_run", fake_run)
    result = _run(ws)

    assert result.status == "awaiting_review"
    assert len(result.recovery_failures) == 1
    assert result.recovery_failures[0].out_dir == ws / "out" / "2026-12-01"


def test_older_daily_exception_does_not_leak_sensitive_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from inkloop.core import daily as daily_mod

    ws = _ws(tmp_path)
    older = ws / "out" / "2026-12-01"
    older.mkdir(parents=True)
    (older / "state.json").write_text(json.dumps({"topic": "旧题"}), encoding="utf-8")

    real_run = daily_mod._run

    def fake_run(
        workspace: Path,
        *,
        writer: Any,
        judge: Any,
        today: str,
        max_rounds: int,
        min_gain: float,
        max_pending_review: int,
    ) -> Any:
        if today == "2026-12-01":
            raise RuntimeError("敏感异常内容 SECRET")
        return real_run(
            workspace,
            writer=writer,
            judge=judge,
            today=today,
            max_rounds=max_rounds,
            min_gain=min_gain,
            max_pending_review=max_pending_review,
        )

    monkeypatch.setattr(daily_mod, "_run", fake_run)
    with caplog.at_level(logging.ERROR, logger="inkloop.core.daily"):
        result = _run(ws)

    assert result.status == "awaiting_review"
    assert len(result.recovery_failures) == 1
    assert result.recovery_failures[0].out_dir == ws / "out" / "2026-12-01"
    assert "敏感异常内容 SECRET" not in result.recovery_failures[0].message
    assert "敏感异常内容 SECRET" not in caplog.text


@pytest.mark.parametrize("contents", ["{broken", "[]", '"text"', "null"])
def test_corrupt_old_checkpoint_is_isolated_and_preserved(tmp_path: Path, contents: str) -> None:
    ws = _ws(tmp_path)
    corrupt = ws / "out" / "2026-12-01" / "state.json"
    corrupt.parent.mkdir(parents=True)
    corrupt.write_text(contents, encoding="utf-8")

    today = _run(ws)
    assert today.status == "awaiting_review"
    assert [(r.status, r.out_dir) for r in today.recovery_failures] == [("failed", corrupt.parent)]
    assert corrupt.read_text(encoding="utf-8") == contents

    _approve(ws)
    retries = retry_approved(ws, FakePublisher())
    assert [(r.status, r.out_dir) for r in retries] == [
        ("failed", corrupt.parent),
        ("done", ws / "out" / "2026-12-02"),
    ]
    assert corrupt.read_text(encoding="utf-8") == contents
    assert _run(ws, now=TOMORROW).status == "awaiting_review"
    assert _state(ws, "2026-12-03")["topic"] == "腾冲"


def test_orphan_claim_is_recovered_without_reclaiming_todays_topic(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws / "topics.md").write_text(
        "- [ ] 旧题 <!-- inkloop:2026-12-01 -->\n- [ ] 今日题\n", encoding="utf-8"
    )
    writer = FakeWriter()

    result = _run(ws, writer=writer)

    assert result.status == "awaiting_review"
    assert _state(ws, "2026-12-01")["topic"] == "旧题"
    assert _state(ws, "2026-12-01")["article"]
    assert _state(ws)["topic"] == "今日题"
    assert writer.calls == 2
    assert (ws / "topics.md").read_text(encoding="utf-8").count("inkloop:2026-12-01") == 1
    assert _run(ws).status == "awaiting_review"


def test_unwritable_orphan_claim_does_not_block_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inkloop.core import daily as daily_mod

    ws = _ws(tmp_path)
    (ws / "topics.md").write_text(
        "- [ ] 旧题 <!-- inkloop:2026-12-01 -->\n- [ ] 今日题\n", encoding="utf-8"
    )
    original_set = daily_mod.State.set

    def fail_old_topic(state: Any, key: str, value: Any) -> None:
        if state.dir.name == "2026-12-01" and key == "topic":
            raise PermissionError("旧目录不可写")
        original_set(state, key, value)

    monkeypatch.setattr(daily_mod.State, "set", fail_old_topic)
    result = _run(ws)

    assert result.status == "awaiting_review"
    assert _state(ws)["topic"] == "今日题"
    assert [(failure.status, failure.out_dir) for failure in result.recovery_failures] == [
        ("failed", ws / "out" / "2026-12-01")
    ]


def test_review_backlog_pauses_new_topic(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    assert _run(ws).status == "awaiting_review"
    assert _run(ws, now=TOMORROW, max_pending_review=1).status == "review_backlog"
    assert not (ws / "out/2026-12-03/state.json").exists()


def test_same_title_topics_are_claimed_and_marked_by_day(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    (ws / "topics.md").write_text("- [ ] 同名题\n- [ ] 同名题\n", encoding="utf-8")
    assert _run(ws).status == "awaiting_review"
    assert _run(ws, now=TOMORROW).status == "awaiting_review"
    _approve(ws)
    assert publish_approved(ws, "2026-12-02", FakePublisher()).status == "done"
    lines = (ws / "topics.md").read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("- [x]")
    assert lines[1].startswith("- [ ]")
    state = _state(ws)
    state["topic_marked"] = False
    (ws / "out/2026-12-02/state.json").write_text(json.dumps(state), encoding="utf-8")
    assert publish_approved(ws, "2026-12-02", FakePublisher()).status == "done"
    assert (ws / "topics.md").read_text(encoding="utf-8").splitlines()[1].startswith("- [ ]")


def test_concurrent_run_is_refused(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    with workspace_lock(ws / "out/.daily.lock"):
        assert _run(ws).status == "busy"


def test_old_lock_file_does_not_block(tmp_path: Path) -> None:
    lock = tmp_path / "out/.daily.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("1", encoding="utf-8")
    old = time.time() - 4 * 3600
    os.utime(lock, (old, old))
    with workspace_lock(lock):
        assert lock.exists()
    assert lock.exists()  # 文件不删除，锁由进程释放
    with workspace_lock(lock):
        pass


def test_missing_font_fails_without_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cover_mod, "find_songti", lambda: None)
    pub = FakePublisher()
    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    r = publish_approved(ws, "2026-12-02", pub)
    assert r.status == "failed"
    assert "思源宋体" in r.message
    assert pub.uploads == 0


def test_ip_whitelist_failure_is_typed_for_alert(tmp_path: Path) -> None:
    class BadIp(FakePublisher):
        def add_draft(self, article: dict[str, Any]) -> str:
            raise WeChatError(40164, "invalid ip", "draft/add")

    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    assert publish_approved(ws, "2026-12-02", BadIp()).status == "ip_unlisted"
    assert _state(ws)["review_approved"] is True
    assert _state(ws)["draft_pending"] is False


def test_retry_approved_does_not_block_on_one_failed_draft(tmp_path: Path) -> None:
    class FirstFails(FakePublisher):
        def add_draft(self, article: dict[str, Any]) -> str:
            if not self.drafts:
                self.drafts.append({"failed": True})
                raise WeChatError(40164, "invalid ip", "draft/add")
            return super().add_draft(article)

    ws = _ws(tmp_path)
    _run(ws)
    _approve(ws)
    _run(ws, now=TOMORROW)
    approve_review(ws, "2026-12-03", parse_article(RAW))
    results = retry_approved(ws, FirstFails())
    assert [r.status for r in results] == ["ip_unlisted", "done"]


def test_daily_no_topic(tmp_path: Path) -> None:
    assert _run(tmp_path).status == "no_topic"


def test_previous_day_interrupted_candidate_recovers_and_today_still_runs(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    day1 = "2026-12-01"
    day1_now = datetime(2026, 12, 1, 3, 0, tzinfo=ZoneInfo("Asia/Shanghai"))

    r1 = run_daily(ws, writer=FakeWriter(), judge=FakeJudge([5], fail_first=1), now=day1_now)
    assert r1.status == "failed"
    state1 = _state(ws, day1)
    assert state1.get("topic") == "芒市｜从一样傣味小吃切入"
    assert state1.get("candidate") is not None

    r2 = run_daily(ws, writer=FakeWriter(), judge=FakeJudge([5]), now=TOMORROW)
    assert r2.status == "awaiting_review"
    assert _state(ws, day1).get("article") is not None
    assert (ws / "out" / day1 / "article.md").is_file()
    assert _state(ws, "2026-12-03").get("topic") == "腾冲"


def test_article_json_writes_missing_md_and_preserves_manual_edit(tmp_path: Path) -> None:
    ws = _ws(tmp_path)
    day = "2026-12-02"
    day_dir = ws / "out" / day
    day_dir.mkdir(parents=True)
    article = parse_article(RAW)
    (day_dir / "state.json").write_text(
        json.dumps({"topic": "芒市", "article": article.to_dict()}), encoding="utf-8"
    )

    r1 = run_daily(ws, writer=FakeWriter(), judge=FakeJudge([5]), now=NOW)
    assert r1.status == "awaiting_review"
    md = day_dir / "article.md"
    assert md.is_file()
    assert "芒市人为什么爱吃苦？" in md.read_text(encoding="utf-8")

    modified = "人工修改后的稿件\n"
    md.write_text(modified, encoding="utf-8")
    r2 = run_daily(ws, writer=FakeWriter(), judge=FakeJudge([5]), now=NOW)
    assert r2.status == "awaiting_review"
    assert md.read_text(encoding="utf-8") == modified


def test_retry_approved_isolates_exception_and_keeps_out_dir_safe_message(
    tmp_path: Path,
) -> None:
    ws = _ws(tmp_path)
    day1 = "2026-12-01"
    day2 = "2026-12-02"
    article = parse_article(RAW)

    for day in (day1, day2):
        d = ws / "out" / day
        d.mkdir(parents=True)
        approved = article.to_dict()
        if day == day1:
            approved = {**article.to_dict(), "title": ""}
        data = {
            "topic": "芒市",
            "article": article.to_dict(),
            "approved_article": approved,
            "review_approved": True,
            "topic_marked": True,
        }
        (d / "state.json").write_text(json.dumps(data), encoding="utf-8")

    results = retry_approved(ws, FakePublisher())
    assert len(results) == 2

    failed, ok = results[0], results[1]
    assert failed.status == "failed"
    assert failed.out_dir == ws / "out" / day1
    assert "ArticleError" not in failed.message
    assert "标题" not in failed.message
    assert "None" not in failed.message

    assert ok.status == "done"
    assert ok.out_dir == ws / "out" / day2
    assert _state(ws, day2).get("draft_media_id") == "draft-1"


def test_wechat_error_hint() -> None:
    with pytest.raises(WeChatError, match="白名单"):
        _check({"errcode": 40164, "errmsg": "invalid ip"}, "stable_token")
    assert _check({"errcode": 0, "media_id": "m"}, "x")["media_id"] == "m"


@pytest.mark.parametrize("api", ["draft/add", "material/add_material"])
def test_wechat_ambiguous_write_code_keeps_result_uncertain(api: str) -> None:
    with pytest.raises(wechat_mod.WeChatUncertain):
        _check({"errcode": -1, "errmsg": "system busy"}, api)
    with pytest.raises(WeChatError):
        _check({"errcode": 40164, "errmsg": "invalid ip"}, api)


def test_wechat_rejects_missing_access_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wechat_mod, "request_json", lambda *a, **k: {"access_token": None})
    client = WeChatClient("wx", SecretStr("test-secret"))
    with pytest.raises(WeChatError, match="access_token"):
        client.token()


def test_wechat_write_rejects_null_media_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = WeChatClient("app-id", SecretStr("fake-secret"))
    client._token = SecretStr("test-token")
    monkeypatch.setattr(wechat_mod, "post_multipart", lambda *a, **k: {"media_id": None})
    monkeypatch.setattr(wechat_mod, "request_json", lambda *a, **k: {"media_id": None})
    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"fake")
    with pytest.raises(WeChatUncertain):
        client.upload_image(cover)
    with pytest.raises(WeChatUncertain):
        client.add_draft({"title": "test"})


def test_wechat_draft_reconciliation_pages_and_matches_thumb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = WeChatClient("app-id", SecretStr("fake-secret"))
    client._token = SecretStr("test-token")
    pages = [
        {
            "total_count": 21,
            "item": [
                {
                    "media_id": f"old-{i}",
                    "content": {"news_item": [{"title": "同标题", "thumb_media_id": "old-thumb"}]},
                }
                for i in range(20)
            ],
        },
        {
            "total_count": 21,
            "item": [
                {
                    "media_id": "ours",
                    "content": {
                        "news_item": [
                            {
                                "title": "同标题",
                                "thumb_media_id": "our-thumb",
                                "content": "<p>本次正文</p>",
                                "digest": "本次摘要",
                            }
                        ]
                    },
                }
            ],
        },
    ]
    offsets: list[int] = []

    def fake_request(_url: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        offsets.append(payload["offset"])
        return pages[len(offsets) - 1]

    monkeypatch.setattr(wechat_mod, "request_json", fake_request)
    assert (
        client.find_draft("同标题", "our-thumb", content="<p>本次正文</p>", digest="本次摘要")
        == "ours"
    )
    assert offsets == [0, 20]


def test_find_unfinished_ignores_backup_dirs(tmp_path: Path) -> None:
    from inkloop.core.daily import find_unfinished

    for name in ("2026-12-02.bak", "2026-12-03"):
        d = tmp_path / name
        d.mkdir()
        (d / "state.json").write_text(json.dumps({"topic": name}), encoding="utf-8")
    st = find_unfinished(tmp_path)
    assert st is not None
    assert st.dir.name == "2026-12-03"
