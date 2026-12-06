"""飞书选题编辑同步到 SQLite；领取后的执行状态由本地事务决定。"""

from __future__ import annotations

from dataclasses import dataclass

from inkloop.core.sqlite_state import SqliteState, Topic
from inkloop.ports import RemoteTopic, TopicLibrary

_STATUSES = frozenset(
    {"pending", "writing", "awaiting_review", "revising", "approved", "drafted", "discarded"}
)


@dataclass(frozen=True)
class SyncResult:
    created: int = 0
    updated: int = 0
    discarded: int = 0
    written_back: int = 0


def _checked_records(records: list[RemoteTopic]) -> list[tuple[str, RemoteTopic]]:
    checked = []
    record_ids: set[str] = set()
    topic_ids: set[str] = set()
    for record in records:
        topic_id = record.topic_id or f"feishu:{record.record_id}"
        if (
            not record.record_id.strip()
            or not topic_id.strip()
            or not record.title.strip()
            or isinstance(record.priority, bool)
            or not isinstance(record.priority, int)
            or record.status not in _STATUSES
        ):
            raise ValueError("飞书选题字段无效")
        if record.record_id in record_ids or topic_id in topic_ids:
            raise ValueError("飞书选题记录或稳定 ID 重复")
        record_ids.add(record.record_id)
        topic_ids.add(topic_id)
        checked.append((topic_id, record))
    return checked


def _update_pending(store: SqliteState, existing: Topic, record: RemoteTopic) -> bool:
    if (existing.title, existing.priority, existing.source) == (
        record.title.strip(),
        record.priority,
        record.source,
    ):
        return False
    updated = store.update_pending_topic(
        existing.id, existing.revision, record.title, record.priority, record.source
    )
    if updated is None:
        raise RuntimeError("飞书选题同步时本地状态发生变化，请重试")
    return True


def sync_topics(store: SqliteState, library: TopicLibrary) -> SyncResult:
    """先读完并校验整张表，再应用编辑；中断后重跑不会新增重复选题。"""
    records = _checked_records(library.list_topics())
    for topic_id, record in records:
        if store.get_topic(topic_id) is None and record.status not in {"pending", "discarded"}:
            raise ValueError("飞书新选题不能直接进入执行状态")
    created = updated = discarded = written_back = 0
    for topic_id, record in records:
        existing = store.get_topic(topic_id)
        if existing is None:
            if record.status == "pending":
                store.create_topic(
                    topic_id, record.title, priority=record.priority, source=record.source
                )
                created += 1
            status = record.status
        elif existing.status == "pending":
            if record.status == "discarded":
                if store.discard_pending(topic_id, existing.revision) is None:
                    raise RuntimeError("飞书选题废弃时本地状态发生变化，请重试")
                discarded += 1
                status = "discarded"
            else:
                if _update_pending(store, existing, record):
                    updated += 1
                status = "pending"
        else:
            status = existing.status
        if record.topic_id != topic_id or record.status != status:
            library.update_topic(record.record_id, topic_id, status)
            written_back += 1
    return SyncResult(created, updated, discarded, written_back)
