"""将旧工作区选题和检查点导入 SQLite，保留原文件供回退。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import zipfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from inkloop.core.article import Article
from inkloop.core.daily import workspace_lock
from inkloop.core.sqlite_migration import _snapshot, create_legacy_backup
from inkloop.core.sqlite_state import SqliteState

_TOPIC = re.compile(r"^- \[([ xX])\]\s*(.+)$")
_CLAIM = re.compile(r"\s*<!-- inkloop:(\d{4}-\d{2}-\d{2}) -->")
_DONE = re.compile(r"\s*<!-- (\d{4}-\d{2}-\d{2}) 已存草稿 -->")


@dataclass
class _Topic:
    id: str
    title: str
    status: str
    day: str | None


@dataclass(frozen=True)
class ImportResult:
    backup: Path
    topics: int
    tasks: int
    already_imported: bool
    rebuilt: bool = False


def _topics(raw: bytes) -> list[_Topic]:
    topics = []
    for line_number, line in enumerate(raw.decode("utf-8").splitlines(), 1):
        match = _TOPIC.match(line.strip())
        if match is None:
            continue
        text = match.group(2)
        claim = _CLAIM.search(text)
        done = _DONE.search(text)
        title = _DONE.sub("", _CLAIM.sub("", text)).strip()
        if not title:
            raise ValueError("旧选题存在空标题")
        day = claim.group(1) if claim else done.group(1) if done else None
        status = "drafted" if match.group(1).lower() == "x" else "pending"
        topics.append(_Topic(f"legacy-topic-{line_number}", title, status, day))
    return topics


def _states(snapshot: dict[str, bytes]) -> dict[str, dict[str, Any]]:
    states = {}
    for name, raw in snapshot.items():
        if not name.startswith("out/"):
            continue
        day = name.split("/")[1]
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("旧检查点必须是 JSON 对象")  # noqa: TRY004 - 无效旧数据统一报告
        states[day] = data
    return states


def _status(state: dict[str, Any], topic: _Topic) -> str:
    # 待投递标记优先于草稿 ID：结果未知的写入即使留有 ID 也不能当作完成。
    if state.get("upload_pending") or state.get("draft_pending"):
        raise ValueError("存在待投递的旧任务，需先在旧流程完成或人工对账")
    if state.get("draft_media_id"):
        if not isinstance(state["draft_media_id"], str):
            raise ValueError("旧草稿 ID 无效")
        # 旧流程先记草稿 ID、再核销选题（打勾）、最后写 topic_marked（daily.State.finished）。
        # 选题已打勾即核销证据（兼容无 topic_marked 的早期检查点）；
        # 未打勾的中途退出检查点须先在旧流程重试核销或对账，不能当作完整交接。
        if topic.status != "drafted":
            raise ValueError("旧草稿已记录但选题未完成核销，须先在旧流程完成核销或对账")
        return "drafted"
    if (
        state.get("review_approved")
        or state.get("thumb_media_id")
        or state.get("upload_pending")
        or state.get("draft_pending")
    ):
        raise ValueError("存在待投递的旧任务，需先在旧流程完成或人工对账")
    complete_best = (
        state.get("phase") == "complete" and state.get("best") and state.get("score") is not None
    )
    return "awaiting_review" if state.get("article") or complete_best else "writing"


def _validated_article(data: dict[str, Any]) -> Article:
    """迁移只要求旧稿件可安全表达：校验字段类型，不套用审定的长度上限。"""
    article = Article.from_dict(data)
    for name in ("title", "cover_phrase", "digest", "body"):
        if not isinstance(getattr(article, name), str):
            raise ValueError("旧稿件字段类型无效")  # noqa: TRY004 - 无效旧数据统一报告 ValueError
    if not isinstance(article.references, list) or not all(
        isinstance(item, str) for item in article.references
    ):
        raise ValueError("旧稿件参考来源类型无效")
    return article


def _article_data(state: dict[str, Any]) -> Any:
    return (
        state.get("approved_article")
        or state.get("article")
        or (state.get("best") if state.get("phase") == "complete" else None)
        or state.get("candidate")
    )


def _snapshot_digest(snapshot: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name, data in snapshot.items():
        digest.update(name.encode("utf-8"))
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _link_topics(topics: list[_Topic], states: dict[str, dict[str, Any]]) -> dict[str, _Topic]:
    if any(topic.status == "drafted" and topic.day not in states for topic in topics):
        raise ValueError("已完成选题缺少对应的旧检查点")
    by_day = {topic.day: topic for topic in topics if topic.day is not None}
    if len(by_day) != sum(topic.day is not None for topic in topics):
        raise ValueError("多个旧选题绑定同一日期")
    linked: dict[str, _Topic] = {}
    used_ids: set[str] = set()
    for day, state in states.items():
        topic = by_day.get(day)
        if topic is None:
            title = state.get("topic")
            if not isinstance(title, str) or not title.strip():
                raise ValueError("旧检查点缺少选题")
            matches = [item for item in topics if item.title == title and item.day is None]
            if len(matches) > 1:
                raise ValueError("同名旧选题无法确定检查点归属")
            topic = matches[0] if matches else _Topic(f"legacy-topic-{day}", title, "pending", None)
            if not matches:
                topics.append(topic)
        if topic.id in used_ids:
            raise ValueError("一个旧选题被多个检查点占用")
        if state.get("topic") and state["topic"] != topic.title:
            raise ValueError("旧检查点与已领取选题不一致")
        topic.status = _status(state, topic)
        linked[day] = topic
        used_ids.add(topic.id)
    return linked


def _status_legacy(state: dict[str, Any]) -> str:
    """旧版导入器的历史语义：有草稿 ID 即 drafted，不查待投递标记与核销。

    仅用于解析原迁移备份以核验归属；当前快照仍走 _status 的严格规则。
    """
    if state.get("draft_media_id"):
        if not isinstance(state["draft_media_id"], str):
            raise ValueError("旧草稿 ID 无效")
        return "drafted"
    if state.get("review_approved") or state.get("thumb_media_id"):
        raise ValueError("原迁移备份包含旧版无法导入的待投递任务")
    complete_best = (
        state.get("phase") == "complete" and state.get("best") and state.get("score") is not None
    )
    return "awaiting_review" if state.get("article") or complete_best else "writing"


def _link_topics_legacy(
    topics: list[_Topic], states: dict[str, dict[str, Any]]
) -> dict[str, _Topic]:
    """按历史语义关联备份中的选题与检查点；结构约束与当前规则一致。"""
    if any(topic.status == "drafted" and topic.day not in states for topic in topics):
        raise ValueError("已完成选题缺少对应的旧检查点")
    by_day = {topic.day: topic for topic in topics if topic.day is not None}
    if len(by_day) != sum(topic.day is not None for topic in topics):
        raise ValueError("多个旧选题绑定同一日期")
    linked: dict[str, _Topic] = {}
    used_ids: set[str] = set()
    for day, state in states.items():
        topic = by_day.get(day)
        if topic is None:
            title = state.get("topic")
            if not isinstance(title, str) or not title.strip():
                raise ValueError("旧检查点缺少选题")
            matches = [item for item in topics if item.title == title and item.day is None]
            if len(matches) > 1:
                raise ValueError("同名旧选题无法确定检查点归属")
            topic = matches[0] if matches else _Topic(f"legacy-topic-{day}", title, "pending", None)
            if not matches:
                topics.append(topic)
        if topic.id in used_ids:
            raise ValueError("一个旧选题被多个检查点占用")
        if state.get("topic") and state["topic"] != topic.title:
            raise ValueError("旧检查点与已领取选题不一致")
        topic.status = _status_legacy(state)
        linked[day] = topic
        used_ids.add(topic.id)
    return linked


def _recheck_imported_drafts(conn: sqlite3.Connection, topics: list[_Topic]) -> None:
    """旧版本可能把未核销的草稿导入为已完成；幂等重跑时按当前语义复核。

    源选题的打勾状态由调用方从当前 topics.md 解析传入；
    不依赖可能缺失的 topic_marked 字段。
    """
    by_day = {topic.day: topic for topic in topics if topic.day is not None}
    rows = conn.execute(
        "SELECT d.day, c.state_json, t.status FROM legacy_drafts d "
        "JOIN legacy_checkpoints c ON c.day = d.day "
        "JOIN tasks t ON t.day = d.day"
    ).fetchall()
    for row in rows:
        state = json.loads(row["state_json"])
        source = by_day.get(row["day"])
        if (
            state.get("upload_pending")
            or state.get("draft_pending")
            or row["status"] != "drafted"
            or source is None
            or source.status != "drafted"
        ):
            raise ValueError("已导入的旧草稿未完成核销或待对账，须先对账并重建迁移副本")


def import_legacy_workspace(workspace: Path) -> ImportResult:
    """只迁移可安全表达的旧状态；任何冲突使整笔导入回滚。"""
    backup = create_legacy_backup(workspace)
    out_dir = workspace / "out"
    store = SqliteState(workspace)
    store.initialize()
    with workspace_lock(out_dir / ".daily.lock"):
        snapshot = _snapshot(workspace, workspace.resolve(), out_dir)
        with zipfile.ZipFile(backup) as archive:
            if archive.namelist() != list(snapshot) or any(
                archive.read(name) != data for name, data in snapshot.items()
            ):
                raise ValueError("旧数据在备份后发生变化，请重试迁移")
        topics = _topics(snapshot.get("topics.md", b""))
        states = _states(snapshot)
        with closing(store._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                "SELECT backup_name, topics_count, tasks_count "
                "FROM legacy_migrations WHERE id = 'v1'"
            ).fetchone()
            if previous is not None:
                if previous["backup_name"] != backup.name:
                    raise ValueError("旧数据已迁移，当前工作区内容与迁移快照不同")
                _recheck_imported_drafts(conn, topics)
                return ImportResult(backup, previous["topics_count"], previous["tasks_count"], True)
            if conn.execute("SELECT 1 FROM topics LIMIT 1").fetchone() is not None:
                raise ValueError("SQLite 已有选题，不能覆盖现有业务状态")

            _insert_legacy(conn, topics, states)
            conn.execute(
                "INSERT INTO legacy_migrations(id, backup_name, topics_count, tasks_count) "
                "VALUES ('v1', ?, ?, ?)",
                (backup.name, len(topics), len(states)),
            )
    return ImportResult(backup, len(topics), len(states), False)


def _record_legacy_row(
    conn: sqlite3.Connection, kind: str, row_id: str, status: str, revision: int
) -> None:
    """记录迁移行归属与导入时基线；重建据此识别自有行并发现业务修改。"""
    conn.execute("INSERT INTO legacy_rows(kind, row_id) VALUES (?, ?)", (kind, row_id))
    conn.execute(
        "INSERT INTO legacy_baseline(kind, row_id, status, revision) VALUES (?, ?, ?, ?)",
        (kind, row_id, status, revision),
    )


def _insert_legacy(
    conn: sqlite3.Connection,
    topics: list[_Topic],
    states: dict[str, dict[str, Any]],
) -> None:
    """在同一事务内写入旧数据行；迁移标记由首次导入与重建各自维护。"""
    linked = _link_topics(topics, states)

    for topic in topics:
        revision = 0 if topic.status == "pending" else 1
        conn.execute(
            "INSERT INTO topics(id, title, source, status, revision, created_seq) "
            "VALUES (?, ?, ?, ?, ?, "
            "(SELECT COALESCE(MAX(created_seq), 0) + 1 FROM topics))",
            (topic.id, topic.title, "legacy", topic.status, revision),
        )
        _record_legacy_row(conn, "topic", topic.id, topic.status, revision)
    for day, state in states.items():
        topic = linked[day]
        conn.execute(
            "INSERT INTO tasks(id, day, topic_id, status) VALUES (?, ?, ?, ?)",
            (f"legacy-task-{day}", day, topic.id, topic.status),
        )
        _record_legacy_row(conn, "task", f"legacy-task-{day}", topic.status, 0)
        conn.execute(
            "INSERT INTO legacy_checkpoints(day, state_json) VALUES (?, ?)",
            (day, json.dumps(state, ensure_ascii=False, sort_keys=True)),
        )
        article_data = _article_data(state)
        if article_data:
            if not isinstance(article_data, dict):
                raise ValueError("旧稿件结构无效")
            article = _validated_article(article_data)
            conn.execute(
                "INSERT INTO article_versions(id, task_id, number, article_json) "
                "VALUES (?, ?, 1, ?)",
                (
                    f"legacy-version-{day}",
                    f"legacy-task-{day}",
                    json.dumps(article.to_dict(), ensure_ascii=False, sort_keys=True),
                ),
            )
            conn.execute(
                "INSERT INTO legacy_rows(kind, row_id) VALUES ('version', ?)",
                (f"legacy-version-{day}",),
            )
        if topic.status == "drafted":
            conn.execute(
                "INSERT INTO legacy_drafts(day, draft_media_id, thumb_media_id) VALUES (?, ?, ?)",
                (day, state["draft_media_id"], state.get("thumb_media_id")),
            )


def _owned_ids(conn: sqlite3.Connection, kind: str) -> list[str]:
    rows = conn.execute("SELECT row_id FROM legacy_rows WHERE kind = ?", (kind,)).fetchall()
    return [row["row_id"] for row in rows]


def _guard_unchanged_baseline(
    conn: sqlite3.Connection, owned_topics: list[str], owned_tasks: list[str]
) -> None:
    """迁移行被业务操作改过（状态或修订号变化）时拒绝重建，防止决策丢失或倒退。"""
    # 固定语句按表查询，避免动态拼接 SQL；值全部参数绑定
    queries = {
        "topic": "SELECT status, revision FROM topics WHERE id = ?",
        "task": "SELECT status, revision FROM tasks WHERE id = ?",
    }
    for kind, ids in (("topic", owned_topics), ("task", owned_tasks)):
        for row_id in ids:
            base = conn.execute(
                "SELECT status, revision FROM legacy_baseline WHERE kind = ? AND row_id = ?",
                (kind, row_id),
            ).fetchone()
            current = conn.execute(queries[kind], (row_id,)).fetchone()
            if base is None or current is None:
                raise ValueError("迁移行归属记录不完整，不能重建覆盖")
            if (current["status"], current["revision"]) != (base["status"], base["revision"]):
                raise ValueError("迁移数据已被业务操作修改，不能重建覆盖")


def _guard_no_draft_regression(
    conn: sqlite3.Connection, topics: list[_Topic], states: dict[str, dict[str, Any]]
) -> None:
    """已存草稿的任务不得因重建倒退：远端草稿可能仍在，本地记录不能丢。

    新快照必须保留每个已导入 drafted 任务的核销选题与草稿 ID；
    否则拒绝整笔重建，须先在远端撤销草稿或完成对账。
    """
    rows = conn.execute(
        "SELECT t.day, t.status, t.topic_id, p.title, d.draft_media_id FROM tasks t "
        "JOIN topics p ON p.id = t.topic_id JOIN legacy_drafts d ON d.day = t.day"
    ).fetchall()
    if not rows:
        return
    linked = _link_topics(topics, states)
    for row in rows:
        if row["status"] != "drafted":
            continue
        topic = linked.get(row["day"])
        state = states.get(row["day"])
        if (
            topic is None
            or topic.id != row["topic_id"]
            or topic.title != row["title"]
            or topic.status != "drafted"
            or state is None
            or state.get("draft_media_id") != row["draft_media_id"]
        ):
            raise ValueError(
                "重建会使已存草稿任务倒退、改绑选题或丢失草稿记录，须先撤销远端草稿或对账"
            )


_BACKUP_NAME = re.compile(r"^legacy-v1-[0-9a-f]{64}\.zip$")


def _backfill_ownership(conn: sqlite3.Connection, workspace: Path, backup_name: str) -> None:
    """旧版导入没有归属记录：按原迁移备份的内容核验后补登，不凭 ID 前缀。

    库内行必须与备份推导出的迁移行完全一致（含内容）；任何新增业务行或
    业务修改都拒绝升级，保持拒绝重建的保守语义。
    """
    if conn.execute("SELECT 1 FROM legacy_rows LIMIT 1").fetchone() is not None:
        return
    if not _BACKUP_NAME.match(backup_name):
        raise ValueError("迁移备份名无效，不能核验归属")
    backup_path = workspace / "migration" / backup_name
    resolved = backup_path.resolve()
    if not resolved.is_relative_to(workspace.resolve()) or not resolved.is_file():
        raise ValueError("原迁移备份缺失或路径异常，不能核验归属")
    with zipfile.ZipFile(resolved) as archive:
        snapshot = {name: archive.read(name) for name in archive.namelist()}
    if _snapshot_digest(snapshot) != backup_name[len("legacy-v1-") : -len(".zip")]:
        raise ValueError("原迁移备份内容与名称摘要不一致，不能核验归属")
    topics = _topics(snapshot.get("topics.md", b""))
    states = _states(snapshot)
    linked = _link_topics_legacy(topics, states)
    expected: dict[str, dict[str, tuple[Any, ...]]] = {
        "topics": {},
        "tasks": {},
        "article_versions": {},
    }
    for topic in topics:
        revision = 0 if topic.status == "pending" else 1
        expected["topics"][topic.id] = (topic.title, "legacy", topic.status, revision)
    for day, state in states.items():
        topic = linked[day]
        expected["tasks"][f"legacy-task-{day}"] = (day, topic.id, topic.status, 0)
        article_data = _article_data(state)
        if article_data:
            if not isinstance(article_data, dict):
                raise ValueError("原迁移备份中的稿件结构无效")
            # 按旧版构造语义解析：原库可能含类型错误的稿件，核验须与库内一致；
            # 当前快照的严格类型校验在 _insert_legacy，重建时会拒绝坏数据
            payload = json.dumps(
                Article.from_dict(article_data).to_dict(), ensure_ascii=False, sort_keys=True
            )
            expected["article_versions"][f"legacy-version-{day}"] = (
                f"legacy-task-{day}",
                1,
                payload,
            )
    actual = {
        "topics": {
            row["id"]: (row["title"], row["source"], row["status"], row["revision"])
            for row in conn.execute("SELECT id, title, source, status, revision FROM topics")
        },
        "tasks": {
            row["id"]: (row["day"], row["topic_id"], row["status"], row["revision"])
            for row in conn.execute("SELECT id, day, topic_id, status, revision FROM tasks")
        },
        "article_versions": {
            row["id"]: (row["task_id"], row["number"], row["article_json"])
            for row in conn.execute(
                "SELECT id, task_id, number, article_json FROM article_versions"
            )
        },
    }
    if actual != expected:
        raise ValueError("库内数据与原迁移备份不一致，须先人工核对再重建")
    for table, kind in (("topics", "topic"), ("tasks", "task")):
        for row_id, values in expected[table].items():
            _record_legacy_row(conn, kind, row_id, values[-2], values[-1])
    for row_id in expected["article_versions"]:
        conn.execute("INSERT INTO legacy_rows(kind, row_id) VALUES ('version', ?)", (row_id,))


def _delete_owned(conn: sqlite3.Connection, table: str, ids: list[str]) -> None:
    # 固定语句按表删除，避免动态拼接 SQL；值全部参数绑定
    statements = {
        "article_versions": "DELETE FROM article_versions WHERE id = ?",
        "tasks": "DELETE FROM tasks WHERE id = ?",
        "topics": "DELETE FROM topics WHERE id = ?",
    }
    statement = statements[table]
    for row_id in ids:
        conn.execute(statement, (row_id,))


def rebuild_legacy_import(workspace: Path) -> ImportResult:
    """旧 JSON 在上次导入后又有写入时，显式重建 SQLite 中的迁移副本。

    前提：旧发送者已退出（工作区锁空闲）、SQLite 尚无迁移后新增的业务记录。
    只删除并重建 legacy-* 迁移行；任何冲突使整笔重建回滚，原库保持不变。
    """
    backup = create_legacy_backup(workspace)
    out_dir = workspace / "out"
    store = SqliteState(workspace)
    store.initialize()
    with workspace_lock(out_dir / ".daily.lock"):
        snapshot = _snapshot(workspace, workspace.resolve(), out_dir)
        with zipfile.ZipFile(backup) as archive:
            if archive.namelist() != list(snapshot) or any(
                archive.read(name) != data for name, data in snapshot.items()
            ):
                raise ValueError("旧数据在备份后发生变化，请重试迁移")
        topics = _topics(snapshot.get("topics.md", b""))
        states = _states(snapshot)
        with closing(store._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute(
                "SELECT backup_name, topics_count, tasks_count "
                "FROM legacy_migrations WHERE id = 'v1'"
            ).fetchone()
            if previous is None:
                raise ValueError("尚未导入旧数据，请先执行 migrate-import")
            if previous["backup_name"] == backup.name:
                _recheck_imported_drafts(conn, topics)
                return ImportResult(backup, previous["topics_count"], previous["tasks_count"], True)
            _backfill_ownership(conn, workspace, previous["backup_name"])
            owned_topics = _owned_ids(conn, "topic")
            owned_tasks = _owned_ids(conn, "task")
            owned_versions = _owned_ids(conn, "version")
            if (
                conn.execute(
                    "SELECT 1 FROM topics WHERE id NOT IN (SELECT row_id FROM legacy_rows "
                    "WHERE kind = 'topic') LIMIT 1"
                ).fetchone()
                is not None
            ):
                raise ValueError("SQLite 已有迁移后的新业务选题，不能重建覆盖")
            if (
                conn.execute(
                    "SELECT 1 FROM tasks WHERE id NOT IN (SELECT row_id FROM legacy_rows "
                    "WHERE kind = 'task') LIMIT 1"
                ).fetchone()
                is not None
            ):
                raise ValueError("SQLite 已有迁移后的新业务任务，不能重建覆盖")
            _guard_unchanged_baseline(conn, owned_topics, owned_tasks)
            # 迁移自有版本可随重建替换；新增版本或任何审稿引用都拒绝。
            if (
                conn.execute(
                    "SELECT 1 FROM article_versions WHERE id NOT IN "
                    "(SELECT row_id FROM legacy_rows WHERE kind = 'version') LIMIT 1"
                ).fetchone()
                is not None
            ):
                raise ValueError("迁移数据已有新增稿件版本，不能重建覆盖")
            if conn.execute("SELECT 1 FROM reviews LIMIT 1").fetchone() is not None:
                raise ValueError("迁移数据已被审稿或投递引用，不能重建覆盖")
            _guard_no_draft_regression(conn, topics, states)
            conn.execute("DELETE FROM legacy_drafts")
            conn.execute("DELETE FROM legacy_checkpoints")
            _delete_owned(conn, "article_versions", owned_versions)
            _delete_owned(conn, "tasks", owned_tasks)
            _delete_owned(conn, "topics", owned_topics)
            conn.execute("DELETE FROM legacy_rows")
            conn.execute("DELETE FROM legacy_baseline")
            _insert_legacy(conn, topics, states)
            conn.execute(
                "UPDATE legacy_migrations SET backup_name = ?, topics_count = ?, tasks_count = ? "
                "WHERE id = 'v1'",
                (backup.name, len(topics), len(states)),
            )
    return ImportResult(backup, len(topics), len(states), False, rebuilt=True)
