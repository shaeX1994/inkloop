"""SQLite 版每日写作流程：领取、写作自评、待审落库与跨日恢复。

状态流转全部走 SqliteState 的事务条件更新；写作进度逐步落 writing_checkpoints，
崩溃重跑只补未完成步骤。模型调用复用 article.write_and_refine，不重复实现。
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from inkloop.core.article import Checkpoint, write_and_refine
from inkloop.core.daily import Busy, DailyResult, load_style_guide, workspace_lock
from inkloop.core.sqlite_state import SqliteState, Task
from inkloop.ports import Judge, Writer

log = logging.getLogger(__name__)


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _write_auto_article(out_dir: Path, text: str) -> None:
    """落盘自动稿；仅当文件未被人工修改时更新，保护人工修订。

    .article.auto 标记记录上次自动落盘的内容：当前 article.md 不存在或与标记
    一致时视为未人工编辑，可更新为最新自动稿；不一致说明人工改过，保留。
    .article.auto.pending 先持久化本次导出意图：article.md 已写而标记未写时
    中断，重跑凭意图完成对账，不把导出中断误判为人工修改。替换旧意图前先
    对账：当前文件等于旧意图时先把它固化为标记，再写新意图——恢复途中再次
    中断（意图已换、文件未写）也不会把旧自动稿误判为人工修改。
    """
    article_file = out_dir / "article.md"
    marker = out_dir / ".article.auto"
    pending = out_dir / ".article.auto.pending"
    intent = pending.read_text(encoding="utf-8") if pending.is_file() else None
    last_auto = marker.read_text(encoding="utf-8") if marker.is_file() else None
    current = article_file.read_text(encoding="utf-8") if article_file.exists() else None
    if current is not None and current not in (last_auto, intent):
        return  # 人工修改过，保留；导出意图命中的中断状态除外
    if current is not None and current == intent and current != last_auto:
        # 旧意图对账：先固化上一份自动稿身份，再替换意图
        _atomic_write(marker, current)
    _atomic_write(pending, text)
    _atomic_write(article_file, text)
    _atomic_write(marker, text)
    pending.unlink(missing_ok=True)


def _finished_result(store: SqliteState, task: Task, out_dir: Path) -> DailyResult:
    """非写作态：按自动稿标记对账本地稿件后按当前状态短路返回。"""
    version = store.latest_version(task.id)
    if version is not None:
        # 未被人工修改的旧自动稿更新为已保存版本；人工修订保留
        _write_auto_article(out_dir, version.article.to_text())
    if task.status == "awaiting_review":
        return DailyResult("awaiting_review", f"{task.day} 的稿件已生成，等待人工审稿", out_dir)
    return DailyResult("already_done", f"{task.day} 的任务已推进到 {task.status}", out_dir)


def _run_task(
    store: SqliteState,
    workspace: Path,
    task: Task,
    *,
    writer: Writer,
    judge: Judge,
    max_rounds: int,
    min_gain: float,
    max_pending_review: int,
) -> DailyResult:
    out_dir = workspace / "out" / task.day
    out_dir.mkdir(parents=True, exist_ok=True)
    if task.status != "writing":
        return _finished_result(store, task, out_dir)
    topic = store.get_topic(task.topic_id)
    if topic is None:
        return DailyResult("failed", "任务缺少对应选题", out_dir)
    checkpoint = store.get_writing_checkpoint(task.id)
    if not checkpoint:
        # 迁移导入的旧任务可能已有写作进度（legacy_checkpoints）：接续而非重新生成初稿
        legacy = store.legacy_checkpoint_for_day(task.day)
        resumed = cast(
            Checkpoint,
            {
                key: legacy[key]
                for key in (
                    "candidate",
                    "best",
                    "score",
                    "round",
                    "round_limit",
                    "phase",
                    "feedback",
                    "review_history",
                )
                if key in legacy
            },
        )
        if resumed:
            store.save_writing_checkpoint(task.id, resumed)
            checkpoint = resumed
    if not checkpoint:
        pending = store.pending_review_count()
        if pending >= max_pending_review:
            return DailyResult("review_backlog", f"待审稿已有 {pending} 篇，暂停写作")
    log.info("选题：%s（%s）", topic.title, task.day)
    draft = write_and_refine(
        writer,
        judge,
        topic.title,
        load_style_guide(workspace / "style"),
        max_rounds=max_rounds,
        min_gain=min_gain,
        checkpoint=checkpoint,
        on_progress=lambda update: store.save_writing_checkpoint(task.id, update),
    )
    if not draft.reviewed:
        if draft.rounds > 0:
            _write_auto_article(out_dir, draft.article.to_text())
            message = "自动稿未达到交付边界；可人工修订 article.md 后运行 review-approve 显式批准"
        else:
            message = "评审未完成，稿件进度已保存，下次重跑只补评审"
        return DailyResult("failed", message, out_dir)
    # 进入 awaiting_review 前，最新版本必须与本次返回的稿件一致：
    # - 无版本：保存首版；
    # - 最新版即本次稿件（save_version 已提交但状态未流转的崩溃恢复）：复用，不重新分配 ID；
    # - 最新版是旧导入候选稿而本次重跑生成了新稿：保存为新版本，不能让待审稿指向旧稿。
    latest = store.latest_version(task.id)
    if latest is None:
        store.save_version(uuid4().hex, task.id, 1, draft.article)
    elif latest.article.to_dict() != draft.article.to_dict():
        store.save_version(uuid4().hex, task.id, latest.number + 1, draft.article)
    updated = store.transition(task.id, task.revision, "awaiting_review")
    if updated is None:
        return DailyResult("failed", "任务状态已变化，请重跑", out_dir)
    _write_auto_article(out_dir, draft.article.to_text())
    log.info("待审稿：《%s》 均分 %.2f", draft.article.title, draft.score)
    return DailyResult("awaiting_review", f"待人工审稿：《{draft.article.title}》", out_dir)


def run_daily_sqlite(
    workspace: Path,
    *,
    writer: Writer,
    judge: Judge,
    timezone: str = "Asia/Shanghai",
    max_rounds: int = 2,
    min_gain: float = 0.2,
    max_pending_review: int = 3,
    now: datetime | None = None,
) -> DailyResult:
    """每天写一篇：先恢复更早的未完成任务，再处理今日；单篇失败不阻断其他。"""
    store = SqliteState(workspace)
    store.initialize()
    try:
        with workspace_lock(workspace / "out" / ".daily.lock"):
            today = (now or datetime.now(ZoneInfo(timezone))).strftime("%Y-%m-%d")
            recovery_failures: list[DailyResult] = []
            for older in store.unfinished_tasks():
                if older.day >= today:
                    continue
                if older.status == "awaiting_review":
                    # 跨日补齐旧待审稿未完成的导出：只对账本地文件，不重新写作、不覆盖人工修改
                    try:
                        _run_task(
                            store,
                            workspace,
                            older,
                            writer=writer,
                            judge=judge,
                            max_rounds=max_rounds,
                            min_gain=min_gain,
                            max_pending_review=max_pending_review,
                        )
                    except Exception as e:  # noqa: BLE001 - 逐篇隔离，失败不阻断今日任务
                        log.error(  # noqa: TRY400 - 异常详情可能包含个人数据
                            "恢复旧稿导出失败：%s（异常类型：%s）", older.day, type(e).__name__
                        )
                        recovery_failures.append(
                            DailyResult(
                                "failed",
                                f"恢复旧稿导出失败：{type(e).__name__}",
                                workspace / "out" / older.day,
                            )
                        )
                    continue
                if older.status != "writing":
                    continue
                try:
                    older_result = _run_task(
                        store,
                        workspace,
                        older,
                        writer=writer,
                        judge=judge,
                        max_rounds=max_rounds,
                        min_gain=min_gain,
                        max_pending_review=max_pending_review,
                    )
                except Exception as e:  # noqa: BLE001 - 逐篇隔离，失败不阻断今日任务
                    # 只记异常类型，避免模型异常原文进入日志（与旧流程一致）
                    log.error(  # noqa: TRY400 - 异常详情可能包含个人数据
                        "恢复旧稿失败：%s（异常类型：%s）", older.day, type(e).__name__
                    )
                    older_result = DailyResult(
                        "failed", f"恢复旧稿失败：{type(e).__name__}", workspace / "out" / older.day
                    )
                if older_result.status == "failed":
                    recovery_failures.append(older_result)

            task = store.get_task_by_day(today)
            if task is None:
                pending = store.pending_review_count()
                if pending >= max_pending_review:
                    result = DailyResult(
                        "review_backlog", f"待审稿已有 {pending} 篇，暂停领取新选题"
                    )
                else:
                    task = store.claim_next(today)
                    if task is None:
                        result = DailyResult("no_topic", "没有待写选题")
                    else:
                        result = _run_task(
                            store,
                            workspace,
                            task,
                            writer=writer,
                            judge=judge,
                            max_rounds=max_rounds,
                            min_gain=min_gain,
                            max_pending_review=max_pending_review,
                        )
            else:
                result = _run_task(
                    store,
                    workspace,
                    task,
                    writer=writer,
                    judge=judge,
                    max_rounds=max_rounds,
                    min_gain=min_gain,
                    max_pending_review=max_pending_review,
                )
            result.recovery_failures = recovery_failures
            return result
    except Busy as e:
        return DailyResult("busy", str(e))
