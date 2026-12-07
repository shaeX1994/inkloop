"""SQLite 人工审稿批准：保存审定稿新版本、绑定账号记录批准、准备投递。

批准永远由人显式发起；模型得分不能代替批准。已上传封面或已提交草稿后
不能原地替换审定稿，避免本地稿件与远端草稿不一致。
"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from inkloop.core.article import Article, checked_article
from inkloop.core.daily import workspace_lock
from inkloop.core.sqlite_state import SqliteState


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
        version = store.latest_version(task.id)
        if version is None:
            if task.status != "writing":
                raise ValueError("该日期没有待审稿件")
            # 自动稿未达标时任务停在 writing：人工修订稿是显式兜底，
            # 先送审再批准，全程仍由人发起
            version = store.save_version(uuid4().hex, task.id, 1, article)
            updated = store.transition(task.id, task.revision, "awaiting_review")
            if updated is None:
                raise ValueError("任务状态已变化，请重跑")
            task = updated
        delivery = store.delivery_for_task(task.id)
        if delivery is not None:
            if delivery.status != "ready" or delivery.thumb_media_id or delivery.draft_media_id:
                raise ValueError("封面或草稿已提交，不能原地替换审定稿")
            approved_payload = json.dumps(
                version.article.to_dict(), ensure_ascii=False, sort_keys=True
            )
            if approved_payload != json.dumps(
                article.to_dict(), ensure_ascii=False, sort_keys=True
            ):
                raise ValueError("已有批准记录，不能原地替换审定稿")
            return delivery.id, task.day
        if task.status not in ("awaiting_review", "revising", "writing"):
            raise ValueError("任务当前不等待人工审稿")
        payload = json.dumps(article.to_dict(), ensure_ascii=False, sort_keys=True)
        current_payload = json.dumps(version.article.to_dict(), ensure_ascii=False, sort_keys=True)
        if payload == current_payload:
            approved_version = version
        else:
            if task.status == "awaiting_review":
                # record_review 在同一事务把任务推进到 revising，重读拿到新修订号
                store.record_review(
                    uuid4().hex,
                    version.id,
                    "rejected",
                    account_id,
                    feedback="人工修订后重新送审",
                )
                refreshed = store.get_task(task.id)
                if refreshed is None or refreshed.status != "revising":
                    raise ValueError("任务状态已变化，请重跑")
                task = refreshed
            elif task.status == "writing":
                updated = store.transition(task.id, task.revision, "awaiting_review")
                if updated is None:
                    raise ValueError("任务状态已变化，请重跑")
                task = updated
            approved_version = store.save_version(uuid4().hex, task.id, version.number + 1, article)
            updated = store.transition(task.id, task.revision, "awaiting_review")
            if updated is None:
                raise ValueError("任务状态已变化，请重跑")
            task = updated
        review = store.record_review(uuid4().hex, approved_version.id, "approved", account_id)
        prepared = store.prepare_delivery(uuid4().hex, review.id, account_id)
        return prepared.id, task.day
