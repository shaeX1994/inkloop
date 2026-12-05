"""SQLite 投递边界：远端写入和人工对账共用工作区进程锁。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from inkloop.core.daily import workspace_lock
from inkloop.core.sqlite_state import Delivery, SqliteState
from inkloop.ports import DefiniteWriteFailure, Publisher


class LockedDelivery:
    def __init__(self, workspace: Path, store: SqliteState) -> None:
        self.store = store
        self.lock_path = workspace / "out" / ".daily.lock"

    def upload_cover(
        self,
        delivery_id: str,
        expected_revision: int,
        attempt_id: str,
        image_path: Path,
        publisher: Publisher,
    ) -> Delivery | None:
        with workspace_lock(self.lock_path):
            start = self.store.begin_upload(delivery_id, expected_revision, attempt_id)
            if start is None:
                return None
            if not start.should_send:
                return start.delivery
            try:
                media_id = publisher.upload_image(image_path)
            except DefiniteWriteFailure:
                self.store.resolve_upload(delivery_id, attempt_id, None, confirmed_absent=True)
                raise
            return self.store.resolve_upload(delivery_id, attempt_id, media_id)

    def submit_draft(
        self,
        delivery_id: str,
        expected_revision: int,
        attempt_id: str,
        article: dict[str, Any],
        publisher: Publisher,
    ) -> Delivery | None:
        with workspace_lock(self.lock_path):
            start = self.store.begin_draft(delivery_id, expected_revision, attempt_id)
            if start is None:
                return None
            if not start.should_send:
                return start.delivery
            try:
                media_id = publisher.add_draft(article)
            except DefiniteWriteFailure:
                self.store.resolve_draft(delivery_id, attempt_id, None, confirmed_absent=True)
                raise
            return self.store.resolve_draft(delivery_id, attempt_id, media_id)

    def resolve_upload(
        self,
        delivery_id: str,
        attempt_id: str,
        media_id: str | None,
        *,
        confirmed_absent: bool = False,
    ) -> Delivery:
        with workspace_lock(self.lock_path):
            return self.store.resolve_upload(
                delivery_id, attempt_id, media_id, confirmed_absent=confirmed_absent
            )

    def resolve_draft(
        self,
        delivery_id: str,
        attempt_id: str,
        media_id: str | None,
        *,
        confirmed_absent: bool = False,
    ) -> Delivery:
        with workspace_lock(self.lock_path):
            return self.store.resolve_draft(
                delivery_id, attempt_id, media_id, confirmed_absent=confirmed_absent
            )
