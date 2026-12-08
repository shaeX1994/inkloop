"""SQLite 每日写作：领取、待审落库、断点恢复、积压与逐篇隔离。"""

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from inkloop.core.article import DIMENSIONS, LLMError, parse_article
from inkloop.core.daily import workspace_lock
from inkloop.core.sqlite_daily import run_daily_sqlite
from inkloop.core.sqlite_state import SqliteState

BODY = "\n\n".join(["## 一碗撒撇", "我在芒市的早市上吃到撒撇。" * 80, "这是推测。" * 30])
RAW = f"""【标题】芒市人为什么爱吃苦？
【封面短语】芒市的苦
【摘要】从一碗撒撇说起。
【正文】
{BODY}
【参考来源】
- 《德宏州志》
"""
NOW = datetime(2026, 12, 2, 3, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
TOMORROW = datetime(2026, 12, 3, 3, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def _fb(score: int) -> dict[str, Any]:
    return {
        "scores": dict.fromkeys(DIMENSIONS, score),
        "must_fix": [] if score >= 4 else ["改开头"],
    }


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
        return _fb(self.scores[min(self.calls - self.fail_first - 1, len(self.scores) - 1)])


def _store(tmp_path: Path) -> SqliteState:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    return store


def _run(ws: Path, **kw: Any) -> Any:
    kw.setdefault("writer", FakeWriter())
    kw.setdefault("judge", FakeJudge([5]))
    kw.setdefault("now", NOW)
    return run_daily_sqlite(ws, **kw)


def test_daily_claims_writes_and_saves_for_review(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_topic("t1", "芒市｜从一样傣味小吃切入")
    result = _run(tmp_path / "workspace")
    assert result.status == "awaiting_review"
    task = store.get_task_by_day("2026-12-02")
    assert task is not None
    assert task.status == "awaiting_review"
    version = store.latest_version(task.id)
    assert version is not None
    assert version.article.title == "芒市人为什么爱吃苦？"
    assert (tmp_path / "workspace" / "out" / "2026-12-02" / "article.md").is_file()
    assert store.get_topic("t1").status == "awaiting_review"
    # 同日重跑幂等：不重新生成
    writer = FakeWriter()
    again = _run(tmp_path / "workspace", writer=writer)
    assert again.status == "awaiting_review"
    assert writer.calls == 0


def test_rerun_reuses_saved_first_version_after_crash(tmp_path: Path) -> None:
    """save_version 已提交但状态未流转时，重跑复用首版而不是再分配版本 1。"""
    import sqlite3

    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    first = _run(tmp_path / "workspace")
    assert first.status == "awaiting_review"
    task = store.get_task_by_day("2026-12-02")
    assert task is not None
    version = store.latest_version(task.id)
    assert version is not None
    # 模拟崩溃回退：任务回到 writing，但首版已保存
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE tasks SET status = 'writing', revision = 0 WHERE id = ?", (task.id,))
        conn.execute("UPDATE topics SET status = 'writing', revision = 1 WHERE id = 't1'")
    writer = FakeWriter()
    again = _run(tmp_path / "workspace", writer=writer)
    assert again.status == "awaiting_review"
    assert writer.calls == 0  # 检查点已完成，不重新生成
    after = store.get_task_by_day("2026-12-02")
    assert after is not None
    assert after.status == "awaiting_review"
    reused = store.latest_version(after.id)
    assert reused is not None
    assert reused.id == version.id


def test_rerun_does_not_overwrite_human_edited_article(tmp_path: Path) -> None:
    """自动稿未达标后人工修订了 article.md，重跑不得覆盖。"""

    class MustFixThenFailJudge(FakeJudge):
        """首轮评审成功但带 must_fix（未达标、不终止），次轮起异常 → 未定稿且 rounds>0。"""

        def __init__(self) -> None:
            super().__init__([5])

        def judge(self, system: str, user: str) -> dict[str, Any]:
            self.calls += 1
            if self.calls > 1:
                raise LLMError("评审服务不可用")
            fb = _fb(5)
            fb["must_fix"] = ["必须改开头"]
            return fb

    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    failed = _run(tmp_path / "workspace", judge=MustFixThenFailJudge())
    assert failed.status == "failed"
    article_file = tmp_path / "workspace" / "out" / "2026-12-02" / "article.md"
    assert article_file.is_file()
    article_file.write_text("【标题】人工修订稿\n【正文】\n人工内容", encoding="utf-8")
    # 恢复时已有 best，首次评审即失败 → 仍未定稿；article.md 已存在不得被覆盖
    again = _run(tmp_path / "workspace", judge=FakeJudge([5], fail_first=1))
    assert again.status == "failed"
    assert article_file.read_text(encoding="utf-8") == "【标题】人工修订稿\n【正文】\n人工内容"
    task = store.get_task_by_day("2026-12-02")
    assert task is not None
    assert task.status == "writing"


def test_no_topic_and_backlog(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert _run(tmp_path / "workspace").status == "no_topic"
    store.create_topic("t1", "选题")
    task = store.claim_next("2026-12-01")
    assert task is not None
    from inkloop.core.article import Article

    store.save_version("v1", task.id, 1, Article("标题", "封面", "摘要", "正文"))
    assert store.transition(task.id, task.revision, "awaiting_review") is not None
    result = _run(tmp_path / "workspace", max_pending_review=1)
    assert result.status == "review_backlog"
    assert store.get_task_by_day("2026-12-02") is None


def test_judge_failure_keeps_progress_and_resumes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    writer = FakeWriter()
    failed = _run(tmp_path / "workspace", writer=writer, judge=FakeJudge([5], fail_first=1))
    assert failed.status == "failed"
    task = store.get_task_by_day("2026-12-02")
    assert task is not None
    assert task.status == "writing"
    checkpoint = store.get_writing_checkpoint(task.id)
    assert checkpoint.get("candidate")
    # 重跑只补评审，不重新生成
    resumed_writer = FakeWriter()
    resumed = _run(tmp_path / "workspace", writer=resumed_writer, judge=FakeJudge([5]))
    assert resumed.status == "awaiting_review"
    assert resumed_writer.calls == 0
    assert store.get_task_by_day("2026-12-02").status == "awaiting_review"


def test_older_unfinished_task_recovered_first(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_topic("t-old", "旧选题")
    store.create_topic("t-new", "新选题")
    old = store.claim_next("2026-12-01")
    assert old is not None
    result = _run(tmp_path / "workspace")
    assert result.status == "awaiting_review"
    assert store.get_task_by_day("2026-12-01").status == "awaiting_review"
    assert store.get_task_by_day("2026-12-02").status == "awaiting_review"
    assert result.recovery_failures == []


def test_recovery_failure_isolated_from_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    store.create_topic("t-old", "旧选题")
    store.create_topic("t-new", "新选题")
    old = store.claim_next("2026-12-01")
    assert old is not None

    class BoomWriter(FakeWriter):
        def generate(self, prompt: str) -> str:
            if "旧选题" in prompt:
                raise RuntimeError("模型故障")
            return super().generate(prompt)

    result = _run(tmp_path / "workspace", writer=BoomWriter())
    assert result.status == "awaiting_review"
    assert len(result.recovery_failures) == 1
    assert store.get_task_by_day("2026-12-01").status == "writing"
    assert store.get_task_by_day("2026-12-02").status == "awaiting_review"


def test_busy_lock_returns_busy(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    with workspace_lock(tmp_path / "workspace" / "out" / ".daily.lock"):
        result = _run(tmp_path / "workspace")
    assert result.status == "busy"


def test_revising_task_not_rewritten_by_daily(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    result = _run(tmp_path / "workspace")
    assert result.status == "awaiting_review"
    task = store.get_task_by_day("2026-12-02")
    assert task is not None
    version = store.latest_version(task.id)
    assert version is not None
    store.record_review("r1", version.id, "rejected", "account", feedback="改")
    writer = FakeWriter()
    again = _run(tmp_path / "workspace", writer=writer, now=TOMORROW)
    # 修改中的旧稿不由每日流程重写；今日无待写选题
    assert again.status == "no_topic"
    assert writer.calls == 0
    assert store.get_task_by_day("2026-12-02").status == "revising"


def test_rerun_updates_unedited_auto_article_to_better_draft(tmp_path: Path) -> None:
    """未被人工修改的自动稿，重跑评审成功后文件与数据库都收敛到更好的 B。"""
    raw_a = RAW.replace("芒市人为什么爱吃苦？", "A稿标题")
    raw_b = RAW.replace("芒市人为什么爱吃苦？", "B稿标题")

    class TwoVersionWriter(FakeWriter):
        def generate(self, prompt: str) -> str:
            self.calls += 1
            return raw_a if self.calls == 1 else raw_b

    class LowThenFailJudge(FakeJudge):
        """A 评审低分带 must_fix（不终止）→ 改写 B → B 评审异常，保留 best=A。"""

        def __init__(self) -> None:
            super().__init__([3])
            self.round = 0

        def judge(self, system: str, user: str) -> dict[str, Any]:
            self.round += 1
            if self.round == 1:
                fb = _fb(3)
                fb["must_fix"] = ["必须改开头"]
                return fb
            raise LLMError("评审服务不可用")

    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    writer = TwoVersionWriter()
    first = _run(tmp_path / "workspace", writer=writer, judge=LowThenFailJudge())
    assert first.status == "failed"
    article_file = tmp_path / "workspace" / "out" / "2026-12-02" / "article.md"
    assert "A稿标题" in article_file.read_text(encoding="utf-8")
    # 重跑：检查点已有 B 候选，评审成功 → 文件未被人工修改，更新到 B
    again = _run(tmp_path / "workspace", writer=writer, judge=FakeJudge([5]))
    assert again.status == "awaiting_review"
    assert "B稿标题" in article_file.read_text(encoding="utf-8")
    task = store.get_task_by_day("2026-12-02")
    assert task is not None
    version = store.latest_version(task.id)
    assert version is not None
    assert version.article.title == parse_article(raw_b).title


def test_daily_resumes_imported_legacy_checkpoint(tmp_path: Path) -> None:
    """迁移导入的旧写作进度被接续，不重新生成初稿。"""
    import json

    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    task = store.claim_next("2026-12-02")
    assert task is not None
    # 模拟迁移导入的旧检查点：已有候选稿，处于评审阶段
    legacy = {"candidate": parse_article(RAW).to_dict(), "round": 0, "phase": "judge"}
    import sqlite3

    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO legacy_checkpoints(day, state_json) VALUES (?, ?)",
            ("2026-12-02", json.dumps(legacy, ensure_ascii=False)),
        )
    writer = FakeWriter()
    result = _run(tmp_path / "workspace", writer=writer)
    assert result.status == "awaiting_review"
    assert writer.calls == 0  # 接续旧候选稿，只补评审，不重新生成


def test_imported_task_rerun_saves_new_version_when_draft_differs(tmp_path: Path) -> None:
    """导入任务已有旧候选版本 A，重跑生成新稿 B：待审必须指向 B，不能停在 A。"""
    import sqlite3

    from inkloop.core.article import Article

    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    task = store.claim_next("2026-12-02")
    assert task is not None
    # 模拟迁移导入：候选稿已保存为版本 1，任务仍在 writing，无新式检查点
    article_a = Article("A稿标题", "封面", "摘要", "正文")
    store.save_version("v-old", task.id, 1, article_a)
    legacy = {"candidate": article_a.to_dict(), "round": 0, "phase": "judge"}
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO legacy_checkpoints(day, state_json) VALUES (?, ?)",
            ("2026-12-02", json.dumps(legacy, ensure_ascii=False)),
        )

    raw_b = RAW.replace("芒市人为什么爱吃苦？", "B稿标题")

    class NewDraftWriter(FakeWriter):
        def generate(self, prompt: str) -> str:
            self.calls += 1
            return raw_b

    class ReviseOnceJudge(FakeJudge):
        """首轮低分带 must_fix 触发修订，第二轮高分通过。"""

        def __init__(self) -> None:
            super().__init__([3, 5])

        def judge(self, system: str, user: str) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                fb = _fb(3)
                fb["must_fix"] = ["必须改开头"]
                return fb
            return _fb(5)

    result = _run(tmp_path / "workspace", writer=NewDraftWriter(), judge=ReviseOnceJudge())
    assert result.status == "awaiting_review"
    latest = store.latest_version(task.id)
    assert latest is not None
    assert latest.number == 2
    assert latest.article.title == parse_article(raw_b).title
    article_file = tmp_path / "workspace" / "out" / "2026-12-02" / "article.md"
    assert "B稿标题" in article_file.read_text(encoding="utf-8")


def test_interrupted_auto_export_recovers_on_rerun(tmp_path: Path) -> None:
    """article.md 已写而标记未写时中断：重跑凭导出意图完成对账，不误判为人工修改。"""
    from inkloop.core.article import Article

    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    task = store.claim_next("2026-12-02")
    assert task is not None
    out_dir = tmp_path / "workspace" / "out" / "2026-12-02"
    out_dir.mkdir(parents=True)
    article_a = Article("A稿标题", "封面", "摘要", "正文")
    article_b = Article("B稿标题", "封面", "摘要", "正文")
    # 模拟中断：article.md 已是 A，导出意图已持久化为 A，标记缺失
    (out_dir / "article.md").write_text(article_a.to_text(), encoding="utf-8")
    (out_dir / ".article.auto.pending").write_text(article_a.to_text(), encoding="utf-8")
    # 数据库已保存更好的 B（崩溃前 save_version 已提交）
    store.save_version("v1", task.id, 1, article_b)
    assert store.transition(task.id, task.revision, "awaiting_review") is not None
    again = _run(tmp_path / "workspace", writer=FakeWriter())
    assert again.status == "awaiting_review"
    article_file = out_dir / "article.md"
    assert "B稿标题" in article_file.read_text(encoding="utf-8")
    assert (out_dir / ".article.auto").read_text(encoding="utf-8") == article_b.to_text()
    assert not (out_dir / ".article.auto.pending").exists()


def test_second_interruption_during_recovery_still_converges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """恢复导出 B 时意图已换、文件未写又中断：重跑仍收敛到 B，不误判 A 为人工稿。"""
    from inkloop.core.article import Article
    from inkloop.core.sqlite_daily import _write_auto_article

    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    task = store.claim_next("2026-12-02")
    assert task is not None
    out_dir = tmp_path / "workspace" / "out" / "2026-12-02"
    out_dir.mkdir(parents=True)
    article_a = Article("A稿标题", "封面", "摘要", "正文")
    article_b = Article("B稿标题", "封面", "摘要", "正文")
    article_file = out_dir / "article.md"
    article_file.write_text(article_a.to_text(), encoding="utf-8")
    (out_dir / ".article.auto.pending").write_text(article_a.to_text(), encoding="utf-8")
    store.save_version("v1", task.id, 1, article_b)
    assert store.transition(task.id, task.revision, "awaiting_review") is not None

    real_write = _write_auto_article
    interrupted = False

    def crash_after_intent(out: Path, text: str) -> None:
        nonlocal interrupted
        if not interrupted and text == article_b.to_text():
            # 先正常走到「旧意图对账＋写新意图」，在写 article.md 前模拟再次退出
            import inkloop.core.sqlite_daily as mod

            original = mod._atomic_write

            def exploding_atomic(path: Path, content: str) -> None:
                if path.name == "article.md":
                    raise RuntimeError("再次中断")
                original(path, content)

            monkeypatch.setattr(mod, "_atomic_write", exploding_atomic)
            try:
                real_write(out, text)
            except RuntimeError:
                interrupted = True
            finally:
                monkeypatch.setattr(mod, "_atomic_write", original)
            # 中断后状态：文件仍 A，意图已 B，标记应已固化为 A
            assert article_file.read_text(encoding="utf-8") == article_a.to_text()
            assert (out / ".article.auto.pending").read_text(
                encoding="utf-8"
            ) == article_b.to_text()
            assert (out / ".article.auto").read_text(encoding="utf-8") == article_a.to_text()
            return
        real_write(out, text)

    monkeypatch.setattr("inkloop.core.sqlite_daily._write_auto_article", crash_after_intent)
    first = _run(tmp_path / "workspace", writer=FakeWriter())
    assert interrupted
    assert first.status == "awaiting_review"
    # 重跑：A 与标记一致视为未人工编辑，收敛到数据库的 B
    again = _run(tmp_path / "workspace", writer=FakeWriter())
    assert again.status == "awaiting_review"
    assert "B稿标题" in article_file.read_text(encoding="utf-8")
    assert (out_dir / ".article.auto").read_text(encoding="utf-8") == article_b.to_text()
    assert not (out_dir / ".article.auto.pending").exists()


def test_human_edit_still_protected_with_pending_marker(tmp_path: Path) -> None:
    """导出意图存在但文件被人工改成第三稿：保留人工修改，不覆盖。"""
    from inkloop.core.article import Article

    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    task = store.claim_next("2026-12-02")
    assert task is not None
    out_dir = tmp_path / "workspace" / "out" / "2026-12-02"
    out_dir.mkdir(parents=True)
    article_a = Article("A稿标题", "封面", "摘要", "正文")
    article_b = Article("B稿标题", "封面", "摘要", "正文")
    (out_dir / "article.md").write_text("人工第三稿", encoding="utf-8")
    (out_dir / ".article.auto.pending").write_text(article_a.to_text(), encoding="utf-8")
    store.save_version("v1", task.id, 1, article_b)
    assert store.transition(task.id, task.revision, "awaiting_review") is not None
    again = _run(tmp_path / "workspace", writer=FakeWriter())
    assert again.status == "awaiting_review"
    assert (out_dir / "article.md").read_text(encoding="utf-8") == "人工第三稿"


def test_cross_day_recovery_completes_pending_review_export(tmp_path: Path) -> None:
    """旧日待审任务的导出中断（文件缺失/标记缺失）：隔日重跑补齐，不重新写作。"""
    from inkloop.core.article import Article

    store = _store(tmp_path)
    store.create_topic("t-old", "旧选题")
    store.create_topic("t-new", "新选题")
    old = store.claim_next("2026-12-01")
    assert old is not None
    article_b = Article("B稿标题", "封面", "摘要", "正文")
    store.save_version("v1", old.id, 1, article_b)
    assert store.transition(old.id, old.revision, "awaiting_review") is not None
    # 模拟导出中断：数据库已保存版本，但 article.md 与标记都缺失
    writer = FakeWriter()
    result = _run(tmp_path / "workspace", writer=writer)
    assert result.status == "awaiting_review"  # 今日新选题正常写作
    assert result.recovery_failures == []
    old_file = tmp_path / "workspace" / "out" / "2026-12-01" / "article.md"
    assert old_file.read_text(encoding="utf-8") == article_b.to_text()
    old_task = store.get_task_by_day("2026-12-01")
    assert old_task is not None
    assert old_task.status == "awaiting_review"  # 状态不变，只补导出
    # 旧待审恢复不调用模型：writer 只被今日新选题使用（初稿 1 次）
    assert writer.calls == 1


def test_cross_day_recovery_keeps_human_edited_pending_review(tmp_path: Path) -> None:
    """旧日待审稿已被人工修改：隔日恢复保留人工稿，不覆盖。"""
    from inkloop.core.article import Article

    store = _store(tmp_path)
    store.create_topic("t-old", "旧选题")
    old = store.claim_next("2026-12-01")
    assert old is not None
    article_b = Article("B稿标题", "封面", "摘要", "正文")
    store.save_version("v1", old.id, 1, article_b)
    assert store.transition(old.id, old.revision, "awaiting_review") is not None
    out_dir = tmp_path / "workspace" / "out" / "2026-12-01"
    out_dir.mkdir(parents=True)
    (out_dir / "article.md").write_text("人工修订稿", encoding="utf-8")
    (out_dir / ".article.auto").write_text(article_b.to_text(), encoding="utf-8")
    result = _run(tmp_path / "workspace", now=TOMORROW)
    assert (out_dir / "article.md").read_text(encoding="utf-8") == "人工修订稿"
    assert result.recovery_failures == []


def test_finished_recovery_updates_unedited_auto_article(tmp_path: Path) -> None:
    """结束态恢复（awaiting_review）也按标记更新未被人工修改的旧自动稿。"""
    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    first = _run(tmp_path / "workspace")
    assert first.status == "awaiting_review"
    out_dir = tmp_path / "workspace" / "out" / "2026-12-02"
    article_file = out_dir / "article.md"
    # 模拟旧失败运行留下的自动稿 A 与标记，数据库已是更好的 B
    from inkloop.core.article import Article

    article_a = Article("A稿标题", "封面", "摘要", "正文")
    article_file.write_text(article_a.to_text(), encoding="utf-8")
    (out_dir / ".article.auto").write_text(article_a.to_text(), encoding="utf-8")
    task = store.get_task_by_day("2026-12-02")
    assert task is not None
    # 数据库保存 B（模拟崩溃前已 save_version 但导出前退出）
    import sqlite3

    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE article_versions SET article_json = ? WHERE task_id = ?",
            (
                json.dumps(
                    Article("B稿标题", "封面", "摘要", "正文").to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                task.id,
            ),
        )
    again = _run(tmp_path / "workspace", writer=FakeWriter())
    assert again.status == "awaiting_review"
    assert "B稿标题" in article_file.read_text(encoding="utf-8")
