"""稿件版本与人工审稿决定的事务测试。"""

import sqlite3
from pathlib import Path

import pytest

from inkloop.core.article import Article, ArticleError
from inkloop.core.sqlite_state import SqliteState


def _article(title: str) -> Article:
    return Article(title, "封面", "摘要", "正文", ["来源一"])


def _task(store: SqliteState) -> str:
    store.create_topic("topic-one", "选题")
    task = store.claim_next("2026-12-05")
    assert task is not None
    return task.id


def test_version_and_approval_bind_article_and_account(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    task_id = _task(store)
    article = _article("第一版")
    version = store.save_version("version-one", task_id, 1, article)

    assert store.get_version(version.id) == version
    assert (
        SqliteState(tmp_path / "workspace").save_version(version.id, task_id, 1, article) == version
    )
    with pytest.raises(ValueError, match="不同内容"):
        store.save_version(version.id, task_id, 1, _article("不同稿件"))

    task = store.get_task(task_id)
    assert task is not None
    waiting = store.transition(task_id, task.revision, "awaiting_review")
    assert waiting is not None
    with pytest.raises(ValueError, match="非法状态跳转"):
        store.transition(task_id, waiting.revision, "approved")
    review = store.record_review("review-one", version.id, "approved", "wechat-account")

    assert review.version_id == version.id
    assert review.account_id == "wechat-account"
    assert store.get_review(review.id) == review
    assert store.record_review("review-one", version.id, "approved", "wechat-account") == review
    approved = store.get_task(task_id)
    assert approved is not None
    assert approved.status == "approved"
    with pytest.raises(ValueError, match="不可保存"):
        store.save_version("version-two", task_id, 2, _article("第二版"))


def test_rejection_allows_new_version_but_old_version_cannot_be_approved(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    task_id = _task(store)
    old = store.save_version("version-one", task_id, 1, _article("第一版"))
    task = store.get_task(task_id)
    assert task is not None
    waiting = store.transition(task_id, task.revision, "awaiting_review")
    assert waiting is not None

    rejected = store.record_review(
        "review-rejected", old.id, "rejected", "wechat-account", feedback="补充来源"
    )
    assert rejected.feedback == "补充来源"
    revising = store.get_task(task_id)
    assert revising is not None
    assert revising.status == "revising"
    with pytest.raises(ValueError, match="已经审定"):
        store.transition(task_id, revising.revision, "awaiting_review")
    new = store.save_version("version-two", task_id, 2, _article("第二版"))
    assert store.transition(task_id, revising.revision, "awaiting_review") is not None

    with pytest.raises(ValueError, match="旧稿件版本"):
        store.record_review("review-stale", old.id, "approved", "wechat-account")
    assert store.get_review("review-stale") is None
    approved = store.record_review("review-approved", new.id, "approved", "wechat-account")
    assert approved.version_id == new.id


def test_task_needs_version_before_entering_review(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    task_id = _task(store)
    task = store.get_task(task_id)
    assert task is not None
    with pytest.raises(ValueError, match="没有待审"):
        store.transition(task_id, task.revision, "awaiting_review")
    assert store.get_task(task_id) == task


def test_invalid_version_cannot_be_approved(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    task_id = _task(store)
    version = store.save_version("version-invalid", task_id, 1, _article(""))
    task = store.get_task(task_id)
    assert task is not None
    waiting = store.transition(task_id, task.revision, "awaiting_review")
    assert waiting is not None

    with pytest.raises(ArticleError, match="标题不能为空"):
        store.record_review("review-invalid", version.id, "approved", "wechat-account")
    assert store.get_review("review-invalid") is None
    assert store.get_task(task_id) == waiting


def test_review_and_state_update_roll_back_together(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    task_id = _task(store)
    version = store.save_version("version-one", task_id, 1, _article("第一版"))
    task = store.get_task(task_id)
    assert task is not None
    assert store.transition(task_id, task.revision, "awaiting_review") is not None
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE topics SET revision = revision + 1 WHERE id = ?", (task.topic_id,))

    with pytest.raises(RuntimeError, match="审稿状态更新冲突"):
        store.record_review("review-one", version.id, "approved", "wechat-account")
    assert store.get_review("review-one") is None
    waiting = store.get_task(task_id)
    assert waiting is not None
    assert waiting.status == "awaiting_review"
