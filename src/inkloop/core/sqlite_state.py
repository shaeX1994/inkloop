"""SQLite 业务状态：稳定选题 ID、按日领取和事务性状态流转。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal
from uuid import uuid4

TaskStatus = Literal["writing", "awaiting_review", "revising", "approved", "drafted", "discarded"]
Status = Literal["pending"] | TaskStatus

_NEXT: dict[str, frozenset[str]] = {
    "pending": frozenset({"writing", "discarded"}),
    "writing": frozenset({"awaiting_review", "discarded"}),
    "awaiting_review": frozenset({"revising", "approved", "discarded"}),
    "revising": frozenset({"awaiting_review", "discarded"}),
    "approved": frozenset({"drafted", "discarded"}),
    "drafted": frozenset(),
    "discarded": frozenset(),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
    id TEXT NOT NULL PRIMARY KEY,
    title TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'writing', 'awaiting_review', 'revising',
                          'approved', 'drafted', 'discarded')),
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT NOT NULL PRIMARY KEY,
    day TEXT NOT NULL UNIQUE,
    topic_id TEXT NOT NULL UNIQUE REFERENCES topics(id),
    status TEXT NOT NULL CHECK (status IN ('writing', 'awaiting_review', 'revising',
                                           'approved', 'drafted', 'discarded')),
    revision INTEGER NOT NULL DEFAULT 0
);
"""


@dataclass(frozen=True)
class Topic:
    id: str
    title: str
    priority: int
    source: str | None
    status: Status
    revision: int


@dataclass(frozen=True)
class Task:
    id: str
    day: str
    topic_id: str
    status: TaskStatus
    revision: int


class SqliteState:
    """业务数据库位于调用者传入的 workspace 内。每次操作使用独立连接。"""

    def __init__(self, workspace: Path) -> None:
        self.path = workspace / "inkloop.db"

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            self.path.parent.chmod(0o700)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            self.path.chmod(0o600)
        with closing(self._connect()) as conn:
            conn.executescript(_SCHEMA)

    def create_topic(
        self, topic_id: str, title: str, *, priority: int = 0, source: str | None = None
    ) -> Topic:
        """以调用方持久化的稳定 ID 创建选题；相同请求重试返回现有记录。"""
        if not topic_id.strip() or not title.strip():
            raise ValueError("选题 ID 和标题不能为空")
        topic = Topic(topic_id, title.strip(), priority, source, "pending", 0)
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT INTO topics(id, title, priority, source, status) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                (topic.id, topic.title, topic.priority, topic.source, topic.status),
            )
            row = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
        if row is None:
            raise RuntimeError("选题创建失败")
        existing = _topic(row)
        if (existing.title, existing.priority, existing.source) != (
            topic.title,
            topic.priority,
            topic.source,
        ):
            raise ValueError("选题 ID 已用于不同内容")
        return existing

    def get_topic(self, topic_id: str) -> Topic | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
        return _topic(row) if row else None

    def get_task(self, task_id: str) -> Task | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _task(row) if row else None

    def discard_pending(self, topic_id: str, expected_revision: int) -> Topic | None:
        """废弃尚未领取的选题；已领取或版本已变化时不修改。"""
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                "UPDATE topics SET status = 'discarded', revision = revision + 1 "
                "WHERE id = ? AND status = 'pending' AND revision = ?",
                (topic_id, expected_revision),
            )
            if updated.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if row is None:
                raise RuntimeError("选题状态更新失败")
            return _topic(row)

    def claim_next(self, day: str) -> Task | None:
        """同一天重复调用返回同一任务；并发执行只会领取一次。"""
        try:
            parsed_day = date.fromisoformat(day)
        except ValueError:
            raise ValueError("日期格式必须是 YYYY-MM-DD") from None
        if parsed_day.isoformat() != day:
            raise ValueError("日期格式必须是 YYYY-MM-DD")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM tasks WHERE day = ?", (day,)).fetchone()
            if existing:
                return _task(existing)
            topic = conn.execute(
                "SELECT id FROM topics WHERE status = 'pending' "
                "ORDER BY priority DESC, rowid LIMIT 1"
            ).fetchone()
            if topic is None:
                return None
            task = Task(uuid4().hex, day, str(topic["id"]), "writing", 0)
            updated = conn.execute(
                "UPDATE topics SET status = 'writing', revision = revision + 1 "
                "WHERE id = ? AND status = 'pending'",
                (task.topic_id,),
            )
            if updated.rowcount != 1:
                raise RuntimeError("选题领取冲突")
            conn.execute(
                "INSERT INTO tasks(id, day, topic_id, status) VALUES (?, ?, ?, ?)",
                (task.id, task.day, task.topic_id, task.status),
            )
            return task

    def transition(self, task_id: str, expected_revision: int, status: TaskStatus) -> Task | None:
        """仅在任务版本和合法前置状态均匹配时更新任务与选题。"""
        if status not in _NEXT:
            raise ValueError("未知状态")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None or row["revision"] != expected_revision:
                return None
            current = _task(row)
            if status not in _NEXT[current.status]:
                raise ValueError("非法状态跳转")
            topic = conn.execute(
                "UPDATE topics SET status = ?, revision = revision + 1 "
                "WHERE id = ? AND status = ? AND revision = ?",
                (status, current.topic_id, current.status, expected_revision + 1),
            )
            if topic.rowcount != 1:
                raise RuntimeError("选题与任务状态不一致")
            updated = conn.execute(
                "UPDATE tasks SET status = ?, revision = revision + 1 "
                "WHERE id = ? AND status = ? AND revision = ?",
                (status, task_id, current.status, expected_revision),
            )
            if updated.rowcount != 1:
                raise RuntimeError("任务状态更新冲突")
            return Task(current.id, current.day, current.topic_id, status, expected_revision + 1)


def _topic(row: sqlite3.Row) -> Topic:
    return Topic(
        row["id"], row["title"], row["priority"], row["source"], row["status"], row["revision"]
    )


def _task(row: sqlite3.Row) -> Task:
    return Task(row["id"], row["day"], row["topic_id"], row["status"], row["revision"])
