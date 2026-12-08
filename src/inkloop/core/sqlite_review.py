"""SQLite 人工审稿批准：保存审定稿新版本、绑定账号记录批准、准备投递。

批准永远由人显式发起；模型得分不能代替批准。远端写入尚未开始（投递 ready
且无任何尝试痕迹）时，同账号修订稿可重新批准并原子替代旧投递，历史版本与
批准保留；已上传封面或已提交草稿后不能替换，避免本地稿件与远端草稿不一致。
批准与投递准备可从中断恢复：已批准但缺投递时按原批准账号补建，不重复记录批准。
"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from inkloop.core.article import Article, checked_article
from inkloop.core.daily import workspace_lock
from inkloop.core.sqlite_state import ArticleVersion, SqliteState, Task


def _atomic_write(path: Path, text: str) -> None:
    # 独占临时文件 + 失败清理：替换失败不累积残留（与 sqlite_publish 同一协议）
    tmp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _payload(article: Article) -> str:
    return json.dumps(article.to_dict(), ensure_ascii=False, sort_keys=True)


def _save_approved_article(workspace: Path, day: str, article: Article) -> None:
    """把审定稿写入工作区 canonical article.md，保持本地与批准内容一致。"""
    out_dir = workspace / "out" / day
    out_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write(out_dir / "article.md", article.to_text())


def approve_review_sqlite(
    workspace: Path, day: str, reviewed: Article, account_id: str
) -> tuple[str, str]:
    """记录人工批准并返回 (投递 ID, 任务日期)；重复批准同一内容幂等返回。"""
    article = checked_article(reviewed)
    store = SqliteState(workspace)
    with workspace_lock(workspace / "out" / ".daily.lock"):
        task = store.get_task_by_day(day)
        if task is None:
            raise ValueError("该日期没有任务")

        # 崩溃恢复：已批准但投递未建（record_review 提交后、prepare_delivery 前退出）。
        # 按原批准账号补建投递；账号变化须重新人工批准，不能改用新账号。
        approved = store.approved_review_for_task(task.id)
        existing_delivery = store.delivery_for_task(task.id)
        if approved is not None and existing_delivery is None:
            if approved.account_id != account_id:
                raise ValueError("目标公众号账号已变化，须对新账号重新人工批准")
            approved_version = store.get_version(approved.version_id)
            # 崩溃后用户改稿再提交：尚无任何投递即远端未写入，允许显式替代批准；
            # 历史版本与批准保留，绝不静默发旧稿
            if approved_version is not None and _payload(approved_version.article) != _payload(
                article
            ):
                replacement = store.reapprove_before_remote_write(
                    task.id,
                    task.revision,
                    version_id=uuid4().hex,
                    review_id=uuid4().hex,
                    delivery_id=uuid4().hex,
                    article=article,
                    account_id=account_id,
                )
                _save_approved_article(workspace, day, article)
                return replacement.id, task.day
            # 先写 canonical 再建投递：只要投递存在，本地文件就与批准版本一致
            if approved_version is not None:
                _save_approved_article(workspace, day, approved_version.article)
            prepared = store.prepare_delivery(uuid4().hex, approved.id, approved.account_id)
            return prepared.id, task.day

        version = store.latest_version(task.id)
        if version is None:
            if task.status != "writing":
                raise ValueError("该日期没有待审稿件")
            # 自动稿未达标时任务停在 writing：人工修订稿是显式兜底，先送审再批准
            version = store.save_version(uuid4().hex, task.id, 1, article)
            updated = store.transition(task.id, task.revision, "awaiting_review")
            if updated is None:
                raise ValueError("任务状态已变化，请重跑")
            task = updated

        if existing_delivery is not None:
            if existing_delivery.account_id != account_id:
                raise ValueError("目标公众号账号已变化，须对新账号重新人工批准")
            approved = store.approved_review_for_task(task.id)
            approved_version = store.get_version(approved.version_id) if approved else None
            approved_article = (
                approved_version.article if approved_version is not None else version.article
            )
            if _payload(approved_article) != _payload(article):
                # 修订稿替代：存储层单事务守卫只放行远端写入未开始（ready 且无
                # 任何尝试/素材痕迹）的投递；已开始则拒绝。历史批准保留。
                replacement = store.reapprove_before_remote_write(
                    task.id,
                    task.revision,
                    version_id=uuid4().hex,
                    review_id=uuid4().hex,
                    delivery_id=uuid4().hex,
                    article=article,
                    account_id=account_id,
                )
                _save_approved_article(workspace, day, article)
                return replacement.id, task.day
            # 同账号同内容：幂等返回已有投递，不重复发送（无论 ready/待对账/已存草稿）
            return existing_delivery.id, task.day

        if task.status not in ("awaiting_review", "revising", "writing"):
            raise ValueError("任务当前不等待人工审稿")
        task = _ensure_awaiting(store, task, version, article, account_id)
        version = store.latest_version(task.id)
        if version is None:
            raise ValueError("送审后缺少稿件版本，请重跑")
        review = store.record_review(
            uuid4().hex,
            version.id,
            "approved",
            account_id,
            expected_article_json=_payload(version.article),
        )
        # 先写 canonical 再建投递：只要投递存在，本地文件就与批准版本一致
        _save_approved_article(workspace, day, article)
        prepared = store.prepare_delivery(uuid4().hex, review.id, account_id)
        return prepared.id, task.day


def _ensure_awaiting(
    store: SqliteState,
    task: Task,
    version: ArticleVersion,
    article: Article,
    account_id: str,
) -> Task:
    """把任务推进到 awaiting_review 并保存审定稿版本。

    awaiting_review 且内容未变时复用最新版；revising 的最新版已被退回，
    必须保存新版本（即使内容相同）才能重新送审，不能复用已审定版本。
    """
    if task.status == "awaiting_review":
        if _payload(article) == _payload(version.article):
            return task
        # record_review 在同一事务把任务推进到 revising，重读拿到新修订号
        store.record_review(
            uuid4().hex,
            version.id,
            "rejected",
            account_id,
            feedback="人工修订后重新送审",
            expected_article_json=_payload(version.article),
        )
        refreshed = store.get_task(task.id)
        if refreshed is None or refreshed.status != "revising":
            raise ValueError("任务状态已变化，请重跑")
        task = refreshed
    # revising（含内容相同）与 writing 有版本：保存新版本再送审。
    # writing/revising 都允许 save_version；保存后任务仍在原状态，再流转 awaiting_review。
    store.save_version(uuid4().hex, task.id, version.number + 1, article)
    updated = store.transition(task.id, task.revision, "awaiting_review")
    if updated is None:
        raise ValueError("任务状态已变化，请重跑")
    return updated
