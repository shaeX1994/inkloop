"""SQLite 选题领取与状态流转的事务边界。"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from inkloop.core.sqlite_state import SqliteState


def test_same_title_topics_keep_distinct_identity_and_priority(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    low = store.create_topic("同名题", priority=1)
    high = store.create_topic("同名题", priority=9)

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


def test_same_day_concurrent_claim_is_idempotent(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    first_topic = store.create_topic("第一题")
    second_topic = store.create_topic("第二题")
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
    topic = store.create_topic("任务题")
    task = store.claim_next("2026-12-05")
    assert task is not None

    with pytest.raises(ValueError, match="非法状态跳转"):
        store.transition(task.id, task.revision, "drafted")
    assert store.get_task(task.id) == task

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
    with pytest.raises(ValueError, match="选题不能为空"):
        store.create_topic("  ")
    with pytest.raises(ValueError, match="日期格式"):
        store.claim_next("today")
    assert store.claim_next("2026-12-05") is None


def test_inconsistent_topic_revision_rolls_back_transition(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    store.create_topic("题目")
    task = store.claim_next("2026-12-05")
    assert task is not None
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE topics SET revision = revision + 1 WHERE id = ?", (task.topic_id,))

    with pytest.raises(RuntimeError, match="选题与任务状态不一致"):
        store.transition(task.id, task.revision, "awaiting_review")
    assert store.get_task(task.id) == task
