"""远端发送者和人工对账必须在同一把 OS 锁下完成。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from multiprocessing import get_context
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from inkloop.core.article import Article
from inkloop.core.daily import Busy, workspace_lock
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

    def find_draft(self, title: str, thumb_media_id: str) -> str | None:
        return None


def _hold_lock(lock_path: str, entered: Any, release: Any) -> None:
    with workspace_lock(Path(lock_path)):
        entered.set()
        release.wait(10)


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
                locked.resolve_upload(delivery_id, "upload-a", None, confirmed_absent=True)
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
    ready = locked.resolve_upload(delivery_id, "upload-a", None, confirmed_absent=True)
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
                locked.resolve_draft(delivery_id, "draft-a", None, confirmed_absent=True)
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
            locked.resolve_upload(delivery_id, "upload-a", None, confirmed_absent=True)
    finally:
        release.set()
        worker.join(10)
    assert worker.exitcode == 0
    ready = locked.resolve_upload(delivery_id, "upload-a", None, confirmed_absent=True)
    assert ready.status == "ready"
