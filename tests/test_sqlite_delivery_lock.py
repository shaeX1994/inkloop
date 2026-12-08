"""远端发送者和人工对账必须在同一把 OS 锁下完成。"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import get_context
from multiprocessing.synchronize import Event as ProcessEvent
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from PIL import Image

from inkloop.core.article import Article, render_html
from inkloop.core.daily import Busy, publish_approved, workspace_lock
from inkloop.core.sqlite_delivery import LockedDelivery
from inkloop.core.sqlite_state import SqliteState
from inkloop.ports import DefiniteWriteFailure


def _approved(tmp_path: Path) -> tuple[LockedDelivery, SqliteState, str]:
    workspace = tmp_path / "workspace"
    store = SqliteState(workspace)
    store.initialize()
    store.create_topic("topic", "选题")
    task = store.claim_next("2026-12-05")
    assert task is not None
    version = store.save_version("version", task.id, 1, Article("标题", "封面", "摘要", "正文"))
    assert store.transition(task.id, task.revision, "awaiting_review") is not None
    review = store.record_review("review", version.id, "approved", "account")
    delivery = store.prepare_delivery("delivery", review.id, "account")
    (tmp_path / "cover.jpg").write_bytes(b"image")
    return LockedDelivery(store), store, delivery.id


class _Publisher:
    account_id = "account"

    def __init__(self) -> None:
        self.upload_calls = 0
        self.draft_calls = 0
        self.last_article: dict[str, Any] | None = None

    def upload_image(self, path: Path) -> str:
        self.upload_calls += 1
        return "thumb"

    def upload_image_bytes(self, filename: str, content: bytes) -> str:
        assert filename == "cover.jpg"
        assert content == b"image"
        self.upload_calls += 1
        return "thumb"

    def add_draft(self, article: dict[str, Any]) -> str:
        self.draft_calls += 1
        self.last_article = article
        return "draft"

    def find_draft(
        self,
        title: str,
        thumb_media_id: str,
        *,
        content: str | None = None,
        digest: str | None = None,
    ) -> str | None:
        return None


def _hold_lock(lock_path: str, entered: ProcessEvent, release: ProcessEvent) -> None:
    with workspace_lock(Path(lock_path)):
        entered.set()
        release.wait(10)


class _SlowPublisher(_Publisher):
    """在远端写入中途暂停，模拟结果未知的慢发送者。"""

    def __init__(self, entered: ProcessEvent, release: ProcessEvent) -> None:
        super().__init__()
        self.entered = entered
        self.release = release

    def upload_image(self, path: Path) -> str:
        self.entered.set()
        assert self.release.wait(10)
        return super().upload_image(path)

    def upload_image_bytes(self, filename: str, content: bytes) -> str:
        self.entered.set()
        assert self.release.wait(10)
        return super().upload_image_bytes(filename, content)


def _send_upload_in_process(
    workspace: str,
    delivery_id: str,
    attempt_id: str,
    *,
    entered: ProcessEvent,
    release: ProcessEvent,
    outcome: str,
) -> None:
    store = SqliteState(Path(workspace))
    locked = LockedDelivery(store)
    cover = Path(workspace).parent / "cover.jpg"
    current = store.get_delivery(delivery_id)
    revision = current.revision if current is not None else 0
    try:
        locked.upload_cover(
            delivery_id, revision, attempt_id, cover, _SlowPublisher(entered, release)
        )
    except Busy:
        Path(outcome).write_text("busy", encoding="utf-8")
    else:
        Path(outcome).write_text("sent", encoding="utf-8")


def _write_jpeg_cover(path: Path) -> None:
    """生成真实 JPEG 封面，使旧流程跳过封面生成（CI 无思源宋体）。"""
    Image.new("RGB", (4, 4), (200, 200, 200)).save(path, format="JPEG")


def _legacy_publish_in_process(
    workspace: str,
    day: str,
    *,
    entered: ProcessEvent,
    release: ProcessEvent,
    outcome: str,
) -> None:
    """在独立进程运行旧 JSON 流程的真实发送代码（publish_approved）。"""
    result = publish_approved(Path(workspace), day, _SlowPublisher(entered, release), author="作者")
    Path(outcome).write_text(result.status, encoding="utf-8")


def test_send_and_retry_use_one_attempt_without_duplicate_remote_write(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)
    publisher = _Publisher()

    uploaded = locked.upload_cover(delivery_id, 0, "upload-a", tmp_path / "cover.jpg", publisher)
    assert uploaded is not None
    assert uploaded.status == "uploaded"
    retry_upload = locked.upload_cover(
        delivery_id, 0, "upload-a", tmp_path / "cover.jpg", publisher
    )
    assert retry_upload is None
    drafted = locked.submit_draft(delivery_id, uploaded.revision, "draft-a", "作者", publisher)
    assert drafted is not None
    assert drafted.status == "drafted"
    assert locked.submit_draft(delivery_id, uploaded.revision, "draft-a", "作者", publisher) is None
    assert (publisher.upload_calls, publisher.draft_calls) == (1, 1)
    assert publisher.last_article is not None
    assert publisher.last_article["title"] == "标题"
    assert "正文" in publisher.last_article["content"]
    assert store.get_delivery(delivery_id) == drafted


def test_paused_sender_blocks_manual_absence_and_new_attempt(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)
    entered, release = Event(), Event()

    class PausedPublisher(_Publisher):
        def upload_image_bytes(self, filename: str, content: bytes) -> str:
            entered.set()
            assert release.wait(5)
            return super().upload_image_bytes(filename, content)

    publisher = PausedPublisher()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            locked.upload_cover, delivery_id, 0, "upload-a", tmp_path / "cover.jpg", publisher
        )
        try:
            assert entered.wait(5)
            with pytest.raises(Busy):
                locked.reconcile_upload(delivery_id, "upload-a", None, confirmed_absent=True)
            with pytest.raises(Busy):
                locked.upload_cover(delivery_id, 0, "upload-b", tmp_path / "cover.jpg", publisher)
            pending = store.get_delivery(delivery_id)
            assert pending is not None
            assert pending.status == "upload_pending"
        finally:
            release.set()
        assert future.result(timeout=5) is not None
    assert publisher.upload_calls == 1
    uploaded = store.get_delivery(delivery_id)
    assert uploaded is not None
    assert uploaded.status == "uploaded"


def test_uncertain_failure_keeps_attempt_for_manual_reconciliation(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)

    class UncertainPublisher(_Publisher):
        def upload_image_bytes(self, filename: str, content: bytes) -> str:
            self.upload_calls += 1
            raise TimeoutError("unknown result")

    publisher = UncertainPublisher()
    with pytest.raises(TimeoutError):
        locked.upload_cover(delivery_id, 0, "upload-a", tmp_path / "cover.jpg", publisher)
    pending = store.get_delivery(delivery_id)
    assert pending is not None
    assert pending.status == "upload_pending"
    retry_upload = locked.upload_cover(
        delivery_id, 0, "upload-a", tmp_path / "cover.jpg", publisher
    )
    assert retry_upload == pending
    assert publisher.upload_calls == 1
    ready = locked.reconcile_upload(delivery_id, "upload-a", None, confirmed_absent=True)
    assert ready.status == "ready"


def test_paused_draft_sender_blocks_manual_absence(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)
    publisher = _Publisher()
    uploaded = locked.upload_cover(delivery_id, 0, "upload-a", tmp_path / "cover.jpg", publisher)
    assert uploaded is not None
    entered, release = Event(), Event()

    class PausedPublisher(_Publisher):
        def add_draft(self, article: dict[str, Any]) -> str:
            entered.set()
            assert release.wait(5)
            return super().add_draft(article)

    paused = PausedPublisher()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            locked.submit_draft, delivery_id, uploaded.revision, "draft-a", "作者", paused
        )
        try:
            assert entered.wait(5)
            with pytest.raises(Busy):
                locked.reconcile_draft(delivery_id, "draft-a", None, confirmed_absent=True)
            pending = store.get_delivery(delivery_id)
            assert pending is not None
            assert pending.status == "draft_pending"
        finally:
            release.set()
        assert future.result(timeout=5) is not None
    drafted = store.get_delivery(delivery_id)
    assert drafted is not None
    assert drafted.status == "drafted"


def test_definite_failure_clears_pending_attempt_under_lock(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)

    class RejectedPublisher(_Publisher):
        def upload_image_bytes(self, filename: str, content: bytes) -> str:
            raise DefiniteWriteFailure("rejected")

    with pytest.raises(DefiniteWriteFailure):
        locked.upload_cover(delivery_id, 0, "upload-a", tmp_path / "cover.jpg", RejectedPublisher())
    ready = store.get_delivery(delivery_id)
    assert ready is not None
    assert ready.status == "ready"
    assert ready.upload_attempt_id is None


def test_unreadable_cover_never_starts_remote_attempt(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)
    with pytest.raises(FileNotFoundError):
        locked.upload_cover(delivery_id, 0, "upload-a", tmp_path / "missing.jpg", _Publisher())
    ready = store.get_delivery(delivery_id)
    assert ready is not None
    assert ready.status == "ready"


def test_another_process_cannot_reconcile_while_workspace_lock_is_held(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)
    assert locked.lock_path == store.path.parent / "out" / ".daily.lock"
    pending = store.begin_upload(delivery_id, 0, "upload-a")
    assert pending is not None
    context = get_context("spawn")
    entered, release = context.Event(), context.Event()
    worker = context.Process(target=_hold_lock, args=(str(locked.lock_path), entered, release))
    worker.start()
    try:
        assert entered.wait(10)
        with pytest.raises(Busy):
            locked.reconcile_upload(delivery_id, "upload-a", None, confirmed_absent=True)
    finally:
        release.set()
        worker.join(10)
    assert worker.exitcode == 0
    ready = locked.reconcile_upload(delivery_id, "upload-a", None, confirmed_absent=True)
    assert ready.status == "ready"


def test_missing_delivery_never_touches_publisher(tmp_path: Path) -> None:
    locked, _, _ = _approved(tmp_path)
    publisher = _Publisher()
    assert locked.upload_cover("missing", 0, "up-x", tmp_path / "cover.jpg", publisher) is None
    assert locked.submit_draft("missing", 0, "draft-x", "作者", publisher) is None
    assert (publisher.upload_calls, publisher.draft_calls) == (0, 0)


def test_find_and_reconcile_draft_only_records_unique_match(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)
    publisher = _Publisher()
    uploaded = locked.upload_cover(delivery_id, 0, "upload-a", tmp_path / "cover.jpg", publisher)
    assert uploaded is not None

    class UncertainPublisher(_Publisher):
        def add_draft(self, article: dict[str, Any]) -> str:
            self.draft_calls += 1
            raise TimeoutError("unknown result")

    with pytest.raises(TimeoutError):
        locked.submit_draft(delivery_id, uploaded.revision, "draft-a", "作者", UncertainPublisher())

    class Searching(_Publisher):
        def __init__(self, found: str | None) -> None:
            super().__init__()
            self.found = found
            self.searches = 0

        def find_draft(
            self,
            title: str,
            thumb_media_id: str,
            *,
            content: str | None = None,
            digest: str | None = None,
        ) -> str | None:
            self.searches += 1
            assert title == "标题"
            assert thumb_media_id == "thumb"
            # 对账必须携带批准稿正文与摘要，确认远端草稿身份
            version = store.latest_version(store.get_task_by_day("2026-12-05").id)  # type: ignore[union-attr]
            assert version is not None
            assert content == render_html(version.article)
            assert digest == version.article.digest
            return self.found

    miss = Searching(None)
    assert locked.find_and_reconcile_draft(delivery_id, "标题", miss) is None
    assert miss.searches == 1
    pending = store.get_delivery(delivery_id)
    assert pending is not None
    assert pending.status == "draft_pending"

    hit = Searching("draft-existing")
    reconciled = locked.find_and_reconcile_draft(delivery_id, "标题", hit)
    assert reconciled is not None
    assert reconciled.status == "drafted"
    assert reconciled.draft_media_id == "draft-existing"
    # 已完成后再次对账不触达远端
    again = Searching("other")
    assert locked.find_and_reconcile_draft(delivery_id, "标题", again) is None
    assert again.searches == 0
    assert locked.find_and_reconcile_draft("missing", "标题", hit) is None


def test_stale_revision_never_starts_attempt(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)
    publisher = _Publisher()
    assert locked.upload_cover(delivery_id, 99, "up-x", tmp_path / "cover.jpg", publisher) is None
    assert publisher.upload_calls == 0
    ready = store.get_delivery(delivery_id)
    assert ready is not None
    assert ready.status == "ready"


def test_draft_requires_valid_approval_and_uploads_first(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)
    publisher = _Publisher()
    # 封面未上传时存储层拒绝开始草稿尝试：安全返回 None，绝不触达远端
    assert locked.submit_draft(delivery_id, 0, "draft-x", "作者", publisher) is None
    assert publisher.draft_calls == 0
    uploaded = locked.upload_cover(delivery_id, 0, "upload-a", tmp_path / "cover.jpg", publisher)
    assert uploaded is not None
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE reviews SET decision = 'rejected'")
    with pytest.raises(ValueError, match="人工批准"):
        locked.submit_draft(delivery_id, uploaded.revision, "draft-x", "作者", publisher)
    assert publisher.draft_calls == 0


def test_definite_draft_failure_clears_pending_attempt(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)
    uploaded = locked.upload_cover(delivery_id, 0, "upload-a", tmp_path / "cover.jpg", _Publisher())
    assert uploaded is not None

    class RejectedPublisher(_Publisher):
        def add_draft(self, article: dict[str, Any]) -> str:
            raise DefiniteWriteFailure("rejected")

    with pytest.raises(DefiniteWriteFailure):
        locked.submit_draft(delivery_id, uploaded.revision, "draft-a", "作者", RejectedPublisher())
    current = store.get_delivery(delivery_id)
    assert current is not None
    assert current.status == "uploaded"
    assert current.draft_attempt_id is None


def test_uncertain_draft_keeps_attempt_until_reconciled(tmp_path: Path) -> None:
    locked, store, delivery_id = _approved(tmp_path)
    publisher = _Publisher()
    uploaded = locked.upload_cover(delivery_id, 0, "upload-a", tmp_path / "cover.jpg", publisher)
    assert uploaded is not None

    class UncertainPublisher(_Publisher):
        def add_draft(self, article: dict[str, Any]) -> str:
            self.draft_calls += 1
            raise TimeoutError("unknown result")

    uncertain = UncertainPublisher()
    with pytest.raises(TimeoutError):
        locked.submit_draft(delivery_id, uploaded.revision, "draft-a", "作者", uncertain)
    pending = store.get_delivery(delivery_id)
    assert pending is not None
    assert pending.status == "draft_pending"
    retry = locked.submit_draft(delivery_id, uploaded.revision, "draft-a", "作者", uncertain)
    assert retry == pending
    assert uncertain.draft_calls == 1
    absent = locked.reconcile_draft(delivery_id, "draft-a", None, confirmed_absent=True)
    assert absent.status == "uploaded"
    assert absent.draft_attempt_id is None


def test_second_process_cannot_start_new_attempt_while_sender_is_paused(tmp_path: Path) -> None:
    """发送进程暂停在远端写入中时，另一进程的新尝试与人工对账都必须被拒绝。"""
    locked, store, delivery_id = _approved(tmp_path)
    context = get_context("spawn")
    entered, release = context.Event(), context.Event()
    outcome = tmp_path / "outcome.txt"
    worker = context.Process(
        target=_send_upload_in_process,
        args=(str(store.path.parent), delivery_id, "upload-a"),
        kwargs={"entered": entered, "release": release, "outcome": str(outcome)},
    )
    worker.start()
    try:
        assert entered.wait(10)
        pending = store.get_delivery(delivery_id)
        assert pending is not None
        assert pending.status == "upload_pending"
        with pytest.raises(Busy):
            locked.upload_cover(delivery_id, 0, "upload-b", tmp_path / "cover.jpg", _Publisher())
        with pytest.raises(Busy):
            locked.reconcile_upload(delivery_id, "upload-a", None, confirmed_absent=True)
    finally:
        release.set()
        worker.join(10)
    assert worker.exitcode == 0
    assert outcome.read_text(encoding="utf-8") == "sent"
    uploaded = store.get_delivery(delivery_id)
    assert uploaded is not None
    assert uploaded.status == "uploaded"
    assert uploaded.thumb_media_id == "thumb"


def test_paused_legacy_sender_blocks_sqlite_attempt_in_process(tmp_path: Path) -> None:
    """旧流程发送者暂停在封面上传中时，同进程的 SQLite 尝试与对账被拒绝。"""
    locked, store, delivery_id = _approved(tmp_path)
    workspace = store.path.parent
    day = "2026-12-06"
    legacy_dir = workspace / "out" / day
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (workspace / "topics.md").write_text(f"- [ ] 旧选题 <!-- inkloop:{day} -->\n", encoding="utf-8")
    article = Article("旧稿标题", "封面", "摘要", "正文")
    (legacy_dir / "state.json").write_text(
        json.dumps(
            {
                "topic": "旧选题",
                "review_approved": True,
                "approved_article": article.to_dict(),
                "cover_phrase": article.cover_phrase,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _write_jpeg_cover(legacy_dir / "cover.jpg")
    entered, release = Event(), Event()

    class PausedLegacyPublisher(_Publisher):
        def upload_image(self, path: Path) -> str:
            entered.set()
            assert release.wait(5)
            return super().upload_image(path)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            publish_approved, workspace, day, PausedLegacyPublisher(), author="作者"
        )
        try:
            assert entered.wait(5)
            with pytest.raises(Busy):
                locked.upload_cover(
                    delivery_id, 0, "upload-b", tmp_path / "cover.jpg", _Publisher()
                )
            with pytest.raises(Busy):
                locked.reconcile_upload(delivery_id, "upload-b", None, confirmed_absent=True)
        finally:
            release.set()
        assert future.result(timeout=5).status == "done"
    legacy_state = json.loads((legacy_dir / "state.json").read_text(encoding="utf-8"))
    assert legacy_state["draft_media_id"] == "draft"


def test_paused_legacy_sender_blocks_new_attempt_in_another_process(tmp_path: Path) -> None:
    """真实旧流程发送者暂停在远端写入中时，新进程的 SQLite 尝试必须被拒绝。

    子进程运行 publish_approved 的完整发送代码（不是模拟持锁），
    证明旧 JSON 流程与 SQLite 边界共用同一把跨进程锁。
    """
    locked, store, delivery_id = _approved(tmp_path)
    workspace = store.path.parent
    day = "2026-12-06"
    legacy_dir = workspace / "out" / day
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (workspace / "topics.md").write_text(f"- [ ] 旧选题 <!-- inkloop:{day} -->\n", encoding="utf-8")
    article = Article("旧稿标题", "封面", "摘要", "正文")
    (legacy_dir / "state.json").write_text(
        json.dumps(
            {
                "topic": "旧选题",
                "review_approved": True,
                "approved_article": article.to_dict(),
                "cover_phrase": article.cover_phrase,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    _write_jpeg_cover(legacy_dir / "cover.jpg")
    context = get_context("spawn")
    entered, release = context.Event(), context.Event()
    outcome = tmp_path / "legacy-outcome.txt"
    worker = context.Process(
        target=_legacy_publish_in_process,
        args=(str(workspace), day),
        kwargs={"entered": entered, "release": release, "outcome": str(outcome)},
    )
    worker.start()
    try:
        assert entered.wait(10)
        with pytest.raises(Busy):
            locked.upload_cover(delivery_id, 0, "upload-b", tmp_path / "cover.jpg", _Publisher())
        with pytest.raises(Busy):
            locked.reconcile_upload(delivery_id, "upload-b", None, confirmed_absent=True)
        ready = store.get_delivery(delivery_id)
        assert ready is not None
        assert ready.status == "ready"
    finally:
        release.set()
        worker.join(10)
    assert worker.exitcode == 0
    assert outcome.read_text(encoding="utf-8") == "done"
    legacy_state = json.loads((legacy_dir / "state.json").read_text(encoding="utf-8"))
    assert legacy_state["draft_media_id"] == "draft"
    assert legacy_state["thumb_media_id"] == "thumb"
