"""SQLite 投递记录在远端写入未知时保持可对账。"""

import sqlite3
from pathlib import Path

import pytest

from inkloop.core.article import Article
from inkloop.core.sqlite_state import SqliteState


def _approved(store: SqliteState) -> tuple[str, str, str]:
    topic = store.create_topic("topic-one", "选题")
    task = store.claim_next("2026-12-05")
    assert task is not None
    article = Article("标题", "封面", "摘要", "正文")
    version = store.save_version("version-one", task.id, 1, article)
    waiting = store.transition(task.id, task.revision, "awaiting_review")
    assert waiting is not None
    review = store.record_review("review-one", version.id, "approved", "account-a")
    return topic.id, task.id, review.id


def test_delivery_requires_approved_version_and_matching_account(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    _, task_id, review_id = _approved(store)

    with pytest.raises(ValueError, match="账号"):
        store.prepare_delivery("delivery-one", review_id, "account-b")
    delivery = store.prepare_delivery("delivery-one", review_id, "account-a")
    assert delivery.status == "ready"
    assert delivery.account_id == "account-a"
    assert store.prepare_delivery("delivery-one", review_id, "account-a") == delivery
    assert store.prepare_delivery("retry-new-id", review_id, "account-a") == delivery
    assert SqliteState(tmp_path / "workspace").get_delivery(delivery.id) == delivery
    task = store.get_task(task_id)
    assert task is not None
    with pytest.raises(ValueError, match="非法状态跳转"):
        store.transition(task_id, task.revision, "drafted")
    with pytest.raises(ValueError, match="投递已准备"):
        store.transition(task_id, task.revision, "discarded")


def test_approved_task_can_be_discarded_before_delivery(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    _, task_id, review_id = _approved(store)
    task = store.get_task(task_id)
    assert task is not None
    discarded = store.transition(task_id, task.revision, "discarded")
    assert discarded is not None
    assert discarded.status == "discarded"
    with pytest.raises(ValueError, match="未处于已批准"):
        store.prepare_delivery("delivery-one", review_id, "account-a")


def test_rejected_review_cannot_prepare_delivery(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    store.create_topic("topic-one", "选题")
    task = store.claim_next("2026-12-05")
    assert task is not None
    version = store.save_version("version-one", task.id, 1, Article("标题", "封面", "摘要", "正文"))
    assert store.transition(task.id, task.revision, "awaiting_review") is not None
    review = store.record_review("review-rejected", version.id, "rejected", "account-a")

    with pytest.raises(ValueError, match="人工批准"):
        store.prepare_delivery("delivery-one", review.id, "account-a")
    assert store.get_delivery("delivery-one") is None


def test_stale_write_confirmation_cannot_clear_new_attempt(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    topic_id, task_id, review_id = _approved(store)
    delivery = store.prepare_delivery("delivery-one", review_id, "account-a")

    first = store.begin_upload(delivery.id, delivery.revision, "upload-a")
    assert first is not None
    assert first.should_send is True
    with pytest.raises(ValueError, match="media_id"):
        store.resolve_upload(delivery.id, "upload-a", "", confirmed_absent=True)
    retry = SqliteState(tmp_path / "workspace").begin_upload(
        delivery.id, delivery.revision, "upload-a"
    )
    assert retry is not None
    assert retry.should_send is False
    assert retry.delivery.status == "upload_pending"
    absent = store.resolve_upload(delivery.id, "upload-a", None, confirmed_absent=True)
    assert absent.status == "ready"
    with pytest.raises(ValueError, match="尝试 ID 已用于"):
        store.begin_upload(delivery.id, absent.revision, "upload-a")

    second = store.begin_upload(delivery.id, absent.revision, "upload-b")
    assert second is not None
    assert second.should_send is True
    with pytest.raises(ValueError, match="尝试 ID"):
        store.resolve_upload(delivery.id, "upload-a", "old-thumb")
    assert store.get_delivery(delivery.id) == second.delivery
    uploaded = store.resolve_upload(delivery.id, "upload-b", "thumb-current")
    assert uploaded.status == "uploaded"
    assert uploaded.thumb_media_id == "thumb-current"

    draft_first = store.begin_draft(delivery.id, uploaded.revision, "draft-a")
    assert draft_first is not None
    assert draft_first.should_send is True
    draft_retry = store.begin_draft(delivery.id, uploaded.revision, "draft-a")
    assert draft_retry is not None
    assert draft_retry.should_send is False
    draft_absent = store.resolve_draft(delivery.id, "draft-a", None, confirmed_absent=True)
    assert draft_absent.status == "uploaded"
    with pytest.raises(ValueError, match="尝试 ID 已用于"):
        store.begin_draft(delivery.id, draft_absent.revision, "draft-a")
    draft_second = store.begin_draft(delivery.id, draft_absent.revision, "draft-b")
    assert draft_second is not None
    assert draft_second.should_send is True
    with pytest.raises(ValueError, match="尝试 ID"):
        store.resolve_draft(delivery.id, "draft-a", "old-draft")

    complete = store.resolve_draft(delivery.id, "draft-b", "draft-current")
    assert complete.status == "drafted"
    assert complete.draft_media_id == "draft-current"
    assert store.get_delivery(delivery.id) == complete
    task = store.get_task(task_id)
    topic = store.get_topic(topic_id)
    assert task is not None
    assert topic is not None
    assert task.status == "drafted"
    assert topic.status == "drafted"


def test_draft_confirmation_rolls_back_if_task_and_topic_disagree(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    topic_id, task_id, review_id = _approved(store)
    delivery = store.prepare_delivery("delivery-one", review_id, "account-a")
    upload = store.begin_upload(delivery.id, delivery.revision, "upload-a")
    assert upload is not None
    uploaded = store.resolve_upload(delivery.id, "upload-a", "thumb")
    draft = store.begin_draft(delivery.id, uploaded.revision, "draft-a")
    assert draft is not None
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE topics SET revision = revision + 1 WHERE id = ?", (topic_id,))

    with pytest.raises(RuntimeError, match="核销状态更新冲突"):
        store.resolve_draft(delivery.id, "draft-a", "draft-id")
    assert store.get_delivery(delivery.id) == draft.delivery
    task = store.get_task(task_id)
    assert task is not None
    assert task.status == "approved"
