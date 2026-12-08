"""SQLite 投递边界：远端写入和人工对账共用工作区进程锁。

对账方法命名为 reconcile_*，与底层存储的 resolve_* 区分：
AST004 按方法名拦截绕过本边界的运行代码，重名会误伤经锁边界的合法调用。
"""

from __future__ import annotations

import json
from pathlib import Path

from inkloop.core.article import render_html
from inkloop.core.daily import workspace_lock
from inkloop.core.sqlite_state import Delivery, SqliteState
from inkloop.ports import DefiniteWriteFailure, Publisher


class LockedDelivery:
    def __init__(self, store: SqliteState) -> None:
        self.store = store
        self.lock_path = store.path.parent / "out" / ".daily.lock"

    def upload_cover(
        self,
        delivery_id: str,
        expected_revision: int,
        attempt_id: str,
        image_path: Path,
        publisher: Publisher,
    ) -> Delivery | None:
        with workspace_lock(self.lock_path):
            current = self.store.get_delivery(delivery_id)
            if current is None:
                return None
            if current.status == "upload_pending" and current.upload_attempt_id == attempt_id:
                return current
            if current.status != "ready" or current.revision != expected_revision:
                return None
            image_bytes = image_path.read_bytes()
            start = self.store.begin_upload(delivery_id, expected_revision, attempt_id)
            if start is None:
                return None
            if not start.should_send:
                return start.delivery
            try:
                media_id = publisher.upload_image_bytes(image_path.name, image_bytes)
            except DefiniteWriteFailure:
                self.store.resolve_upload(delivery_id, attempt_id, None, confirmed_absent=True)
                raise
            return self.store.resolve_upload(delivery_id, attempt_id, media_id)

    def submit_draft(
        self,
        delivery_id: str,
        expected_revision: int,
        attempt_id: str,
        author: str,
        publisher: Publisher,
    ) -> Delivery | None:
        with workspace_lock(self.lock_path):
            delivery = self.store.get_delivery(delivery_id)
            if delivery is None:
                return None
            review = self.store.get_review(delivery.review_id)
            version = self.store.get_version(review.version_id) if review else None
            if (
                review is None
                or review.decision != "approved"
                or review.account_id != delivery.account_id
                or version is None
            ):
                raise ValueError("投递未绑定有效的人工批准稿件")
            article = version.article
            payload = {
                "title": article.title,
                "author": author,
                "digest": article.digest,
                "content": render_html(article),
                "thumb_media_id": delivery.thumb_media_id,
                "need_open_comment": 0,
                "only_fans_can_comment": 0,
            }
            json.dumps(payload, ensure_ascii=False)
            start = self.store.begin_draft(delivery_id, expected_revision, attempt_id)
            if start is None:
                return None
            if not start.should_send:
                return start.delivery
            try:
                media_id = publisher.add_draft(payload)
            except DefiniteWriteFailure:
                self.store.resolve_draft(delivery_id, attempt_id, None, confirmed_absent=True)
                raise
            return self.store.resolve_draft(delivery_id, attempt_id, media_id)

    def reconcile_upload(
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

    def reconcile_draft(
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

    def find_and_reconcile_draft(
        self, delivery_id: str, title: str, publisher: Publisher
    ) -> Delivery | None:
        """草稿提交结果未知时，锁内按标题、封面素材与正文摘要对账。

        只有唯一匹配且内容确为本次批准稿才补记；同标题同封面的旧草稿不算。
        查不到返回 None，保持待人工核对；绝不重新提交。
        """
        with workspace_lock(self.lock_path):
            current = self.store.get_delivery(delivery_id)
            if current is None or current.status != "draft_pending":
                return None
            review = self.store.get_review(current.review_id)
            version = self.store.get_version(review.version_id) if review else None
            if version is None:
                raise ValueError("投递未绑定有效稿件，无法安全对账")
            found = publisher.find_draft(
                title,
                current.thumb_media_id or "",
                content=render_html(version.article),
                digest=version.article.digest,
            )
            if not found:
                return None
            return self.store.resolve_draft(delivery_id, current.draft_attempt_id or "", found)
