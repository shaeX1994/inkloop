"""SQLite 业务状态：稳定选题 ID、按日领取和事务性状态流转。"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Literal
from uuid import uuid4

from inkloop.core.article import Article, checked_article

TaskStatus = Literal["writing", "awaiting_review", "revising", "approved", "drafted", "discarded"]
Status = Literal["pending"] | TaskStatus
Decision = Literal["approved", "rejected"]

_NEXT: dict[str, frozenset[str]] = {
    "pending": frozenset({"writing", "discarded"}),
    "writing": frozenset({"awaiting_review", "discarded"}),
    "awaiting_review": frozenset({"discarded"}),
    "revising": frozenset({"awaiting_review", "discarded"}),
    "approved": frozenset({"discarded"}),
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
CREATE TABLE IF NOT EXISTS topic_links (
    record_id TEXT NOT NULL PRIMARY KEY,
    topic_id TEXT NOT NULL UNIQUE REFERENCES topics(id)
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT NOT NULL PRIMARY KEY,
    day TEXT NOT NULL UNIQUE,
    topic_id TEXT NOT NULL UNIQUE REFERENCES topics(id),
    status TEXT NOT NULL CHECK (status IN ('writing', 'awaiting_review', 'revising',
                                           'approved', 'drafted', 'discarded')),
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS article_versions (
    id TEXT NOT NULL PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    number INTEGER NOT NULL CHECK (number > 0),
    article_json TEXT NOT NULL,
    UNIQUE (task_id, number)
);
CREATE TABLE IF NOT EXISTS reviews (
    id TEXT NOT NULL PRIMARY KEY,
    version_id TEXT NOT NULL UNIQUE REFERENCES article_versions(id),
    decision TEXT NOT NULL CHECK (decision IN ('approved', 'rejected')),
    account_id TEXT NOT NULL,
    feedback TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS deliveries (
    id TEXT NOT NULL PRIMARY KEY,
    review_id TEXT NOT NULL UNIQUE REFERENCES reviews(id),
    account_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN
        ('ready', 'upload_pending', 'uploaded', 'draft_pending', 'drafted')),
    upload_attempt_id TEXT,
    draft_attempt_id TEXT,
    thumb_media_id TEXT,
    draft_media_id TEXT,
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS delivery_attempts (
    id TEXT NOT NULL PRIMARY KEY,
    delivery_id TEXT NOT NULL REFERENCES deliveries(id),
    kind TEXT NOT NULL CHECK (kind IN ('upload', 'draft'))
);
CREATE TABLE IF NOT EXISTS legacy_migrations (
    id TEXT NOT NULL PRIMARY KEY,
    backup_name TEXT NOT NULL,
    topics_count INTEGER NOT NULL,
    tasks_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS legacy_checkpoints (
    day TEXT NOT NULL PRIMARY KEY REFERENCES tasks(day),
    state_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS legacy_drafts (
    day TEXT NOT NULL PRIMARY KEY REFERENCES tasks(day),
    draft_media_id TEXT NOT NULL,
    thumb_media_id TEXT
);
CREATE TABLE IF NOT EXISTS legacy_rows (
    kind TEXT NOT NULL CHECK (kind IN ('topic', 'task', 'version')),
    row_id TEXT NOT NULL,
    PRIMARY KEY (kind, row_id)
);
CREATE TABLE IF NOT EXISTS legacy_baseline (
    kind TEXT NOT NULL CHECK (kind IN ('topic', 'task')),
    row_id TEXT NOT NULL,
    status TEXT NOT NULL,
    revision INTEGER NOT NULL,
    PRIMARY KEY (kind, row_id)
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


@dataclass(frozen=True)
class ArticleVersion:
    id: str
    task_id: str
    number: int
    article: Article


@dataclass(frozen=True)
class Review:
    id: str
    version_id: str
    decision: Decision
    account_id: str
    feedback: str


DeliveryStatus = Literal["ready", "upload_pending", "uploaded", "draft_pending", "drafted"]


@dataclass(frozen=True)
class Delivery:
    id: str
    review_id: str
    account_id: str
    status: DeliveryStatus
    upload_attempt_id: str | None
    draft_attempt_id: str | None
    thumb_media_id: str | None
    draft_media_id: str | None
    revision: int


@dataclass(frozen=True)
class AttemptStart:
    delivery: Delivery
    should_send: bool


class SqliteState:
    """业务数据库位于调用者传入的 workspace 内。每次操作使用独立连接。"""

    def __init__(self, workspace: Path) -> None:
        self.path = workspace / "inkloop.db"

    def _connect(self) -> sqlite3.Connection:
        if self.path.is_symlink():
            raise ValueError("SQLite 数据库不能是符号链接")
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise ValueError("SQLite 数据库不能是符号链接")
        if os.name != "nt":
            self.path.parent.chmod(0o700)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            self.path.chmod(0o600)
        with closing(self._connect()) as conn:
            conn.executescript(_SCHEMA)

    def has_legacy_migration(self) -> bool:
        with closing(self._connect()) as conn:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'legacy_migrations'"
            ).fetchone()
            if table is None:
                return False
            marker = conn.execute("SELECT 1 FROM legacy_migrations WHERE id = 'v1'").fetchone()
        return marker is not None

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

    def list_topics(self) -> list[Topic]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM topics ORDER BY rowid").fetchall()
        return [_topic(row) for row in rows]

    def get_topic_link(self, record_id: str) -> str | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT topic_id FROM topic_links WHERE record_id = ?", (record_id,)
            ).fetchone()
        return str(row["topic_id"]) if row else None

    def list_topic_links(self) -> list[tuple[str, str]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT record_id, topic_id FROM topic_links").fetchall()
        return [(str(row["record_id"]), str(row["topic_id"])) for row in rows]

    def create_remote_topic(
        self, record_id: str, title: str, priority: int, source: str | None
    ) -> Topic:
        topic_id = f"feishu:{record_id}"
        if not record_id.strip() or not title.strip():
            raise ValueError("飞书记录 ID 和选题标题不能为空")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT 1 FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if existing is not None:
                raise ValueError("飞书记录 ID 与无关本地选题冲突")
            conn.execute(
                "INSERT INTO topics(id, title, priority, source) VALUES (?, ?, ?, ?)",
                (topic_id, title.strip(), priority, source),
            )
            conn.execute(
                "INSERT INTO topic_links(record_id, topic_id) VALUES (?, ?)",
                (record_id, topic_id),
            )
        return Topic(topic_id, title.strip(), priority, source, "pending", 0)

    def update_pending_topic(
        self,
        topic_id: str,
        expected_revision: int,
        title: str,
        priority: int,
        source: str | None,
    ) -> Topic | None:
        """领取前接受飞书编辑；领取后或版本变化时不覆盖本地任务。"""
        if not title.strip():
            raise ValueError("选题标题不能为空")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                "UPDATE topics SET title = ?, priority = ?, source = ?, revision = revision + 1 "
                "WHERE id = ? AND status = 'pending' AND revision = ?",
                (title.strip(), priority, source, topic_id, expected_revision),
            )
            if updated.rowcount != 1:
                return None
            row = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
            if row is None:
                raise RuntimeError("选题更新失败")
            return _topic(row)

    def get_task(self, task_id: str) -> Task | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _task(row) if row else None

    def save_version(
        self, version_id: str, task_id: str, number: int, article: Article
    ) -> ArticleVersion:
        """保存一版稿件；同一版本 ID 的同内容重试返回原记录。"""
        if not version_id.strip() or number < 1:
            raise ValueError("稿件版本 ID 或编号无效")
        payload = json.dumps(article.to_dict(), ensure_ascii=False, sort_keys=True)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM article_versions WHERE id = ?", (version_id,)
            ).fetchone()
            if existing is not None:
                if (existing["task_id"], existing["number"], existing["article_json"]) != (
                    task_id,
                    number,
                    payload,
                ):
                    raise ValueError("稿件版本 ID 已用于不同内容")
                return _version(existing)
            task = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if task is None or task["status"] not in {"writing", "revising"}:
                raise ValueError("任务当前不可保存新稿件版本")
            next_number = conn.execute(
                "SELECT COALESCE(MAX(number), 0) + 1 FROM article_versions WHERE task_id = ?",
                (task_id,),
            ).fetchone()[0]
            if number != next_number:
                raise ValueError("稿件版本编号不连续")
            conn.execute(
                "INSERT INTO article_versions(id, task_id, number, article_json) "
                "VALUES (?, ?, ?, ?)",
                (version_id, task_id, number, payload),
            )
            return ArticleVersion(
                version_id, task_id, number, Article.from_dict(json.loads(payload))
            )

    def get_version(self, version_id: str) -> ArticleVersion | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM article_versions WHERE id = ?", (version_id,)
            ).fetchone()
        return _version(row) if row else None

    def record_review(
        self,
        review_id: str,
        version_id: str,
        decision: Decision,
        account_id: str,
        *,
        feedback: str = "",
        expected_article_json: str | None = None,
    ) -> Review:
        """审稿决定、选题和任务状态在同一事务提交。

        expected_article_json 是审阅者实际读到的稿件内容（规范化 JSON）；
        提供时必须与库内当前内容一致，防止版本内容被替换后陈旧批准生效。
        """
        if not review_id.strip() or not account_id.strip():
            raise ValueError("审稿 ID 和目标账号不能为空")
        if decision not in {"approved", "rejected"}:
            raise ValueError("未知审稿决定")
        review = Review(review_id, version_id, decision, account_id, feedback)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
            if existing is not None:
                if _review(existing) != review:
                    raise ValueError("审稿 ID 已用于不同决定")
                return review
            version = conn.execute(
                "SELECT task_id, number, article_json FROM article_versions WHERE id = ?",
                (version_id,),
            ).fetchone()
            if version is None:
                raise ValueError("稿件版本不存在")
            replaceable = conn.execute(
                "SELECT 1 FROM legacy_rows WHERE kind = 'version' AND row_id = ?",
                (version_id,),
            ).fetchone()
            if replaceable is not None and expected_article_json is None:
                raise ValueError("迁移版本可被重建替换，必须提供审阅时的稿件内容")
            if expected_article_json is not None:
                try:
                    expected = json.dumps(
                        json.loads(expected_article_json), ensure_ascii=False, sort_keys=True
                    )
                except (TypeError, ValueError):
                    raise ValueError("审阅稿件内容不是合法 JSON") from None
                if expected != version["article_json"]:
                    raise ValueError("稿件内容与审阅时不一致，须重新审阅")
            latest = conn.execute(
                "SELECT MAX(number) FROM article_versions WHERE task_id = ?",
                (version["task_id"],),
            ).fetchone()[0]
            if version["number"] != latest:
                raise ValueError("不能审定旧稿件版本")
            if decision == "approved":
                checked_article(Article.from_dict(json.loads(version["article_json"])))
            task_row = conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (version["task_id"],)
            ).fetchone()
            if task_row is None or task_row["status"] != "awaiting_review":
                raise ValueError("任务当前不等待审稿")
            already_reviewed = conn.execute(
                "SELECT id FROM reviews WHERE version_id = ?", (version_id,)
            ).fetchone()
            if already_reviewed is not None:
                raise ValueError("该稿件版本已经审定")
            task = _task(task_row)
            next_status: TaskStatus = "approved" if decision == "approved" else "revising"
            conn.execute(
                "INSERT INTO reviews(id, version_id, decision, account_id, feedback) "
                "VALUES (?, ?, ?, ?, ?)",
                (review.id, review.version_id, review.decision, review.account_id, review.feedback),
            )
            topic_update = conn.execute(
                "UPDATE topics SET status = ?, revision = revision + 1 "
                "WHERE id = ? AND status = 'awaiting_review' AND revision = ?",
                (next_status, task.topic_id, task.revision + 1),
            )
            task_update = conn.execute(
                "UPDATE tasks SET status = ?, revision = revision + 1 "
                "WHERE id = ? AND status = 'awaiting_review' AND revision = ?",
                (next_status, task.id, task.revision),
            )
            if topic_update.rowcount != 1 or task_update.rowcount != 1:
                raise RuntimeError("审稿状态更新冲突")
            return review

    def get_review(self, review_id: str) -> Review | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
        return _review(row) if row else None

    def prepare_delivery(self, delivery_id: str, review_id: str, account_id: str) -> Delivery:
        """只为目标账号一致的人工批准记录创建投递。"""
        if not delivery_id.strip() or not account_id.strip():
            raise ValueError("投递 ID 和目标账号不能为空")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM deliveries WHERE id = ?", (delivery_id,)
            ).fetchone()
            if existing is not None:
                delivery = _delivery(existing)
                if (delivery.review_id, delivery.account_id) != (review_id, account_id):
                    raise ValueError("投递 ID 已用于其他审稿记录")
                return delivery
            existing = conn.execute(
                "SELECT * FROM deliveries WHERE review_id = ?", (review_id,)
            ).fetchone()
            if existing is not None:
                delivery = _delivery(existing)
                if delivery.account_id != account_id:
                    raise ValueError("投递账号与人工批准目标不一致")
                return delivery
            review = conn.execute(
                "SELECT r.decision, r.account_id, v.task_id FROM reviews r "
                "JOIN article_versions v ON v.id = r.version_id WHERE r.id = ?",
                (review_id,),
            ).fetchone()
            if review is None or review["decision"] != "approved":
                raise ValueError("投递必须绑定人工批准记录")
            if review["account_id"] != account_id:
                raise ValueError("投递账号与人工批准目标不一致")
            task = conn.execute(
                "SELECT status FROM tasks WHERE id = ?", (review["task_id"],)
            ).fetchone()
            if task is None or task["status"] != "approved":
                raise ValueError("任务当前未处于已批准状态")
            conn.execute(
                "INSERT INTO deliveries(id, review_id, account_id, status) "
                "VALUES (?, ?, ?, 'ready')",
                (delivery_id, review_id, account_id),
            )
            return Delivery(delivery_id, review_id, account_id, "ready", None, None, None, None, 0)

    def get_delivery(self, delivery_id: str) -> Delivery | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
        return _delivery(row) if row else None

    def begin_upload(
        self, delivery_id: str, expected_revision: int, attempt_id: str
    ) -> AttemptStart | None:
        """先持久化尝试 ID；同 ID 重试只返回待对账状态，不再次发送。"""
        if not attempt_id.strip():
            raise ValueError("上传尝试 ID 不能为空")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
            if row is None:
                return None
            delivery = _delivery(row)
            if delivery.status == "upload_pending" and delivery.upload_attempt_id == attempt_id:
                return AttemptStart(delivery, False)
            if delivery.status != "ready" or delivery.revision != expected_revision:
                return None
            inserted = conn.execute(
                "INSERT OR IGNORE INTO delivery_attempts(id, delivery_id, kind) "
                "VALUES (?, ?, 'upload')",
                (attempt_id, delivery_id),
            )
            if inserted.rowcount != 1:
                raise ValueError("尝试 ID 已用于其他写入")
            conn.execute(
                "UPDATE deliveries SET status = 'upload_pending', upload_attempt_id = ?, "
                "revision = revision + 1 WHERE id = ? AND status = 'ready' AND revision = ?",
                (attempt_id, delivery_id, expected_revision),
            )
            return AttemptStart(
                replace(
                    delivery,
                    status="upload_pending",
                    upload_attempt_id=attempt_id,
                    revision=delivery.revision + 1,
                ),
                True,
            )

    def resolve_upload(
        self,
        delivery_id: str,
        attempt_id: str,
        media_id: str | None,
        *,
        confirmed_absent: bool = False,
    ) -> Delivery:
        """只允许当前待对账尝试确认存在或明确不存在。"""
        _checked_resolution(media_id, confirmed_absent)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
            if (
                row is None
                or row["status"] != "upload_pending"
                or row["upload_attempt_id"] != attempt_id
            ):
                raise ValueError("上传尝试 ID 与当前待对账记录不一致")
            delivery = _delivery(row)
            next_status: DeliveryStatus = "uploaded" if media_id else "ready"
            conn.execute(
                "UPDATE deliveries SET status = ?, thumb_media_id = ?, upload_attempt_id = NULL, "
                "revision = revision + 1 WHERE id = ?",
                (next_status, media_id, delivery_id),
            )
            return replace(
                delivery,
                status=next_status,
                thumb_media_id=media_id,
                upload_attempt_id=None,
                revision=delivery.revision + 1,
            )

    def begin_draft(
        self, delivery_id: str, expected_revision: int, attempt_id: str
    ) -> AttemptStart | None:
        """已确认封面素材后，持久化草稿提交尝试 ID。"""
        if not attempt_id.strip():
            raise ValueError("草稿尝试 ID 不能为空")
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
            if row is None:
                return None
            delivery = _delivery(row)
            if delivery.status == "draft_pending" and delivery.draft_attempt_id == attempt_id:
                return AttemptStart(delivery, False)
            if (
                delivery.status != "uploaded"
                or delivery.revision != expected_revision
                or not delivery.thumb_media_id
            ):
                return None
            inserted = conn.execute(
                "INSERT OR IGNORE INTO delivery_attempts(id, delivery_id, kind) "
                "VALUES (?, ?, 'draft')",
                (attempt_id, delivery_id),
            )
            if inserted.rowcount != 1:
                raise ValueError("尝试 ID 已用于其他写入")
            conn.execute(
                "UPDATE deliveries SET status = 'draft_pending', draft_attempt_id = ?, "
                "revision = revision + 1 WHERE id = ? AND status = 'uploaded' AND revision = ?",
                (attempt_id, delivery_id, expected_revision),
            )
            return AttemptStart(
                replace(
                    delivery,
                    status="draft_pending",
                    draft_attempt_id=attempt_id,
                    revision=delivery.revision + 1,
                ),
                True,
            )

    def resolve_draft(
        self,
        delivery_id: str,
        attempt_id: str,
        media_id: str | None,
        *,
        confirmed_absent: bool = False,
    ) -> Delivery:
        """草稿确认存在时，在同一事务核销任务与选题。"""
        _checked_resolution(media_id, confirmed_absent)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
            if (
                row is None
                or row["status"] != "draft_pending"
                or row["draft_attempt_id"] != attempt_id
            ):
                raise ValueError("草稿尝试 ID 与当前待对账记录不一致")
            delivery = _delivery(row)
            if media_id is not None:
                task_row = conn.execute(
                    "SELECT t.* FROM tasks t JOIN article_versions v ON v.task_id = t.id "
                    "JOIN reviews r ON r.version_id = v.id WHERE r.id = ?",
                    (row["review_id"],),
                ).fetchone()
                if task_row is None or task_row["status"] != "approved":
                    raise ValueError("任务当前未处于已批准状态")
                task = _task(task_row)
                topic_update = conn.execute(
                    "UPDATE topics SET status = 'drafted', revision = revision + 1 "
                    "WHERE id = ? AND status = 'approved' AND revision = ?",
                    (task.topic_id, task.revision + 1),
                )
                task_update = conn.execute(
                    "UPDATE tasks SET status = 'drafted', revision = revision + 1 "
                    "WHERE id = ? AND status = 'approved' AND revision = ?",
                    (task.id, task.revision),
                )
                if topic_update.rowcount != 1 or task_update.rowcount != 1:
                    raise RuntimeError("草稿核销状态更新冲突")
            next_status: DeliveryStatus = "drafted" if media_id else "uploaded"
            conn.execute(
                "UPDATE deliveries SET status = ?, draft_media_id = ?, draft_attempt_id = NULL, "
                "revision = revision + 1 WHERE id = ?",
                (next_status, media_id, delivery_id),
            )
            return replace(
                delivery,
                status=next_status,
                draft_media_id=media_id,
                draft_attempt_id=None,
                revision=delivery.revision + 1,
            )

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
                "SELECT id, revision FROM topics WHERE status = 'pending' "
                "ORDER BY priority DESC, rowid LIMIT 1"
            ).fetchone()
            if topic is None:
                return None
            task = Task(uuid4().hex, day, str(topic["id"]), "writing", int(topic["revision"]))
            updated = conn.execute(
                "UPDATE topics SET status = 'writing', revision = revision + 1 "
                "WHERE id = ? AND status = 'pending' AND revision = ?",
                (task.topic_id, task.revision),
            )
            if updated.rowcount != 1:
                raise RuntimeError("选题领取冲突")
            conn.execute(
                "INSERT INTO tasks(id, day, topic_id, status, revision) VALUES (?, ?, ?, ?, ?)",
                (task.id, task.day, task.topic_id, task.status, task.revision),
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
            if current.status == "approved" and status == "discarded":
                delivery = conn.execute(
                    "SELECT 1 FROM deliveries d JOIN reviews r ON r.id = d.review_id "
                    "JOIN article_versions v ON v.id = r.version_id WHERE v.task_id = ?",
                    (task_id,),
                ).fetchone()
                if delivery is not None:
                    raise ValueError("投递已准备，不能废弃已批准任务")
            if status == "awaiting_review":
                latest = conn.execute(
                    "SELECT id FROM article_versions WHERE task_id = ? "
                    "ORDER BY number DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if latest is None:
                    raise ValueError("没有待审的稿件版本")
                reviewed = conn.execute(
                    "SELECT 1 FROM reviews WHERE version_id = ?", (latest["id"],)
                ).fetchone()
                if reviewed is not None:
                    raise ValueError("最新稿件版本已经审定")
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


def _version(row: sqlite3.Row) -> ArticleVersion:
    return ArticleVersion(
        row["id"], row["task_id"], row["number"], Article.from_dict(json.loads(row["article_json"]))
    )


def _review(row: sqlite3.Row) -> Review:
    return Review(row["id"], row["version_id"], row["decision"], row["account_id"], row["feedback"])


def _delivery(row: sqlite3.Row) -> Delivery:
    return Delivery(
        row["id"],
        row["review_id"],
        row["account_id"],
        row["status"],
        row["upload_attempt_id"],
        row["draft_attempt_id"],
        row["thumb_media_id"],
        row["draft_media_id"],
        row["revision"],
    )


def _checked_resolution(media_id: str | None, confirmed_absent: bool) -> None:
    if (media_id is not None and not media_id.strip()) or (
        (media_id is not None) == confirmed_absent
    ):
        raise ValueError("必须提供远端 media_id，或明确确认不存在")
