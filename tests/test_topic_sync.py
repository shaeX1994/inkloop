"""飞书编辑优先于领取前选题；已领取状态只能由 SQLite 决定。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from inkloop.core.article import Article
from inkloop.core.sqlite_state import SqliteState
from inkloop.core.topic_sync import SyncResult, sync_topics
from inkloop.ports import RemoteTopic


class Library:
    def __init__(self, records: list[RemoteTopic]) -> None:
        self.records = records
        self.writes: list[tuple[str, str, str | None]] = []
        self.fail_update = False

    def list_topics(self) -> list[RemoteTopic]:
        return self.records

    def update_topic(self, record_id: str, topic_id: str, status: str | None) -> None:
        if self.fail_update:
            raise TimeoutError("remote write interrupted")
        self.writes.append((record_id, topic_id, status))
        self.records = [
            replace(item, topic_id=topic_id, status=status or item.status)
            if item.record_id == record_id
            else item
            for item in self.records
        ]


def _store(tmp_path: Path) -> SqliteState:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    return store


def test_manual_feishu_rows_are_imported_once_and_priority_controls_claim(tmp_path: Path) -> None:
    store = _store(tmp_path)
    library = Library(
        [
            RemoteTopic("rec-a", None, "低优先", 1, "人工", "pending"),
            RemoteTopic("rec-b", None, "高优先", 9, "人工", "pending"),
        ]
    )

    assert sync_topics(store, library) == SyncResult(created=2, written_back=2)
    assert sync_topics(store, library) == SyncResult()
    task = store.claim_next("2026-12-05")
    assert task is not None
    assert task.topic_id == "feishu:rec-b"
    assert len(store.list_topics()) == 2


def test_feishu_edit_before_claim_changes_next_priority(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_remote_topic("rec-a", "旧标题", 1, None)
    store.create_topic("other", "其他", priority=2)
    library = Library([RemoteTopic("rec-a", "feishu:rec-a", "新标题", 10, "用户", "pending")])

    assert sync_topics(store, library) == SyncResult(updated=1)
    task = store.claim_next("2026-12-05")
    assert task is not None
    assert task.topic_id == "feishu:rec-a"
    topic = store.get_topic(task.topic_id)
    assert topic is not None
    assert (topic.title, topic.priority, topic.source) == ("新标题", 10, "用户")
    store.save_version("version-a", task.id, 1, Article("标题", "封面", "摘要", "正文"))
    waiting = store.transition(task.id, task.revision, "awaiting_review")
    assert waiting is not None
    assert waiting.status == "awaiting_review"


def test_claimed_topic_overwrites_remote_status(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_remote_topic("rec-a", "原标题", 4, None)
    task = store.claim_next("2026-12-05")
    assert task is not None
    library = Library([RemoteTopic("rec-a", "feishu:rec-a", "误改标题", 99, None, "pending")])

    assert sync_topics(store, library) == SyncResult(written_back=1)
    assert library.writes == [("rec-a", "feishu:rec-a", "writing")]
    topic = store.get_topic(task.topic_id)
    assert topic is not None
    assert (topic.title, topic.priority, topic.status) == ("原标题", 4, "writing")


def test_remote_discard_only_changes_unclaimed_topic(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_remote_topic("rec-a", "待废弃", 0, None)
    library = Library([RemoteTopic("rec-a", "feishu:rec-a", "待废弃", 0, None, "discarded")])

    assert sync_topics(store, library) == SyncResult(discarded=1)
    topic = store.get_topic("feishu:rec-a")
    assert topic is not None
    assert topic.status == "discarded"


def test_duplicate_id_or_invalid_page_rejects_before_local_changes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = RemoteTopic("rec-a", None, "正常", 0, None, "pending")
    for second in (
        RemoteTopic("rec-a", None, "重复记录", 0, None, "pending"),
        RemoteTopic("rec-b", "feishu:rec-a", "重复 ID", 0, None, "pending"),
        RemoteTopic("rec-b", None, "坏优先级", True, None, "pending"),
    ):
        with pytest.raises(ValueError, match="飞书选题"):
            sync_topics(store, Library([first, second]))
        assert store.list_topics() == []


def test_remote_write_interruption_replays_without_duplicate_topic(tmp_path: Path) -> None:
    store = _store(tmp_path)
    library = Library([RemoteTopic("rec-a", None, "选题", 5, None, "pending")])
    library.fail_update = True

    with pytest.raises(TimeoutError):
        sync_topics(store, library)
    assert len(store.list_topics()) == 1
    library.fail_update = False
    assert sync_topics(store, library) == SyncResult(written_back=1)
    assert len(store.list_topics()) == 1


def test_unrelated_local_id_collision_is_rejected(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_topic("feishu:rec-a", "无关的本地选题")
    library = Library([RemoteTopic("rec-a", None, "飞书选题", 10, None, "pending")])

    with pytest.raises(ValueError, match="冲突"):
        sync_topics(store, library)
    topic = store.get_topic("feishu:rec-a")
    assert topic is not None
    assert topic.title == "无关的本地选题"


def test_deleted_remote_row_deactivates_pending_local_topic(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_remote_topic("rec-a", "已删除", 5, None)

    assert sync_topics(store, Library([])) == SyncResult(discarded=1)
    assert store.claim_next("2026-12-05") is None


def test_id_writeback_preserves_concurrent_remote_discard(tmp_path: Path) -> None:
    store = _store(tmp_path)
    library = Library([RemoteTopic("rec-a", None, "选题", 1, None, "pending")])

    def concurrent_discard(record_id: str, topic_id: str, status: str | None) -> None:
        library.records = [replace(library.records[0], status="discarded", topic_id=topic_id)]
        library.writes.append((record_id, topic_id, status))

    library.update_topic = concurrent_discard  # type: ignore[method-assign]
    assert sync_topics(store, library) == SyncResult(created=1, written_back=1)
    assert library.records[0].status == "discarded"
    assert library.writes == [("rec-a", "feishu:rec-a", None)]
    assert sync_topics(store, library) == SyncResult(discarded=1)
