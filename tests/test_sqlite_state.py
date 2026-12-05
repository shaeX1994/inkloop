"""SQLite 选题领取与状态流转的事务边界。"""

import os
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from inkloop.core.article import Article
from inkloop.core.sqlite_state import SqliteState


def test_same_title_topics_keep_distinct_identity_and_priority(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    low = store.create_topic("topic-low", "同名题", priority=1)
    high = store.create_topic("topic-high", "同名题", priority=9)

    first = store.claim_next("2026-12-05")
    second = store.claim_next("2026-12-06")

    assert first is not None
    assert first.topic_id == high.id
    assert second is not None
    assert second.topic_id == low.id
    assert first.id != second.id
    assert store.get_topic(high.id) is not None
    assert store.get_topic(low.id) is not None
    assert SqliteState(tmp_path / "workspace").get_task(first.id) == first


def test_create_topic_retry_returns_same_id_and_rejects_conflicting_data(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    first = store.create_topic("request-123", "同名题", priority=2)

    assert (
        SqliteState(tmp_path / "workspace").create_topic("request-123", "同名题", priority=2)
        == first
    )
    with pytest.raises(ValueError, match="不同内容"):
        store.create_topic("request-123", "另一个选题", priority=2)
    assert store.get_topic("request-123") == first


def test_same_day_concurrent_claim_is_idempotent(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    first_topic = store.create_topic("topic-first", "第一题")
    second_topic = store.create_topic("topic-second", "第二题")
    barrier = Barrier(2)

    def claim() -> object:
        barrier.wait()
        return SqliteState(tmp_path / "workspace").claim_next("2026-12-05")

    with ThreadPoolExecutor(max_workers=2) as pool:
        left = pool.submit(claim)
        right = pool.submit(claim)
        results = [left.result(), right.result()]

    assert results[0] == results[1]
    assert results[0] is not None
    first_saved = store.get_topic(first_topic.id)
    second_saved = store.get_topic(second_topic.id)
    assert first_saved is not None
    assert second_saved is not None
    assert first_saved.status == "writing"
    assert second_saved.status == "pending"


def test_transition_requires_current_revision_and_legal_edge(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    topic = store.create_topic("topic-task", "任务题")
    task = store.claim_next("2026-12-05")
    assert task is not None

    with pytest.raises(ValueError, match="非法状态跳转"):
        store.transition(task.id, task.revision, "drafted")
    assert store.get_task(task.id) == task

    store.save_version("version-task", task.id, 1, Article("题", "封面", "摘要", "正文"))
    awaiting = store.transition(task.id, task.revision, "awaiting_review")
    assert awaiting is not None
    assert awaiting.revision == task.revision + 1
    assert store.transition(task.id, task.revision, "approved") is None
    assert store.get_task(task.id) == awaiting
    saved_topic = store.get_topic(topic.id)
    assert saved_topic is not None
    assert saved_topic.status == "awaiting_review"


def test_claim_validates_date_and_empty_topic(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    with pytest.raises(ValueError, match="选题 ID 和标题不能为空"):
        store.create_topic("topic-blank", "  ")
    with pytest.raises(ValueError, match="日期格式"):
        store.claim_next("today")
    assert store.claim_next("2026-12-05") is None


def test_pending_topic_can_be_discarded_by_revision(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    unwanted = store.create_topic("topic-unwanted", "废弃题", priority=9)
    wanted = store.create_topic("topic-wanted", "保留题")

    discarded = store.discard_pending(unwanted.id, unwanted.revision)
    assert discarded is not None
    assert discarded.status == "discarded"
    assert store.discard_pending(unwanted.id, unwanted.revision) is None
    task = store.claim_next("2026-12-05")
    assert task is not None
    assert task.topic_id == wanted.id


def test_schema_rejects_null_ids(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    with (
        sqlite3.connect(store.path) as conn,
        pytest.raises(sqlite3.IntegrityError, match="NOT NULL"),
    ):
        conn.execute("INSERT INTO topics(id, title) VALUES (NULL, '题目')")


@pytest.mark.skipif(os.name == "nt", reason="Windows 文件权限由 ACL 控制")
def test_workspace_database_is_owner_only(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_inconsistent_topic_revision_rolls_back_transition(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    store.create_topic("topic-rollback", "题目")
    task = store.claim_next("2026-12-05")
    assert task is not None
    store.save_version("version-rollback", task.id, 1, Article("题", "封面", "摘要", "正文"))
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE topics SET revision = revision + 1 WHERE id = ?", (task.topic_id,))

    with pytest.raises(RuntimeError, match="选题与任务状态不一致"):
        store.transition(task.id, task.revision, "awaiting_review")
    assert store.get_task(task.id) == task
