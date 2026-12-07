"""SQLite 人工审稿批准：新版本、账号绑定、幂等与远端提交后禁改。"""

from pathlib import Path

import pytest

from inkloop.core.article import Article
from inkloop.core.sqlite_review import approve_review_sqlite
from inkloop.core.sqlite_state import SqliteState


def _article(title: str = "标题") -> Article:
    return Article(title, "封面", "摘要", "正文")


def _awaiting(tmp_path: Path) -> SqliteState:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    store.create_topic("t1", "选题")
    task = store.claim_next("2026-12-05")
    assert task is not None
    store.save_version("v1", task.id, 1, _article())
    assert store.transition(task.id, task.revision, "awaiting_review") is not None
    return store


def test_approve_same_content_records_approval_and_delivery(tmp_path: Path) -> None:
    store = _awaiting(tmp_path)
    delivery_id, day = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    assert day == "2026-12-05"
    delivery = store.get_delivery(delivery_id)
    assert delivery is not None
    assert delivery.status == "ready"
    assert delivery.account_id == "wx-account"
    task = store.get_task_by_day("2026-12-05")
    assert task is not None
    assert task.status == "approved"
    # 幂等：重复批准同一内容返回同一投递
    again_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    assert again_id == delivery_id


def test_approve_modified_content_saves_new_version(tmp_path: Path) -> None:
    store = _awaiting(tmp_path)
    delivery_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article("人工改过的标题"), "wx-account"
    )
    task = store.get_task_by_day("2026-12-05")
    assert task is not None
    latest = store.latest_version(task.id)
    assert latest is not None
    assert latest.number == 2
    assert latest.article.title == "人工改过的标题"
    delivery = store.get_delivery(delivery_id)
    assert delivery is not None
    review = store.get_review(delivery.review_id)
    assert review is not None
    assert review.version_id == latest.id


def test_approve_requires_waiting_task(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    with pytest.raises(ValueError, match="没有任务"):
        approve_review_sqlite(tmp_path / "workspace", "2026-12-05", _article(), "wx")
    store.create_topic("t1", "选题")
    assert store.claim_next("2026-12-05") is not None
    with pytest.raises(ValueError, match="没有待审稿件"):
        approve_review_sqlite(tmp_path / "workspace", "2026-12-05", _article(), "wx")


def test_no_replacement_after_remote_submission(tmp_path: Path) -> None:
    store = _awaiting(tmp_path)
    delivery_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    pending = store.begin_upload(delivery_id, 0, "up-a")
    assert pending is not None
    with pytest.raises(ValueError, match="不能原地替换"):
        approve_review_sqlite(
            tmp_path / "workspace", "2026-12-05", _article("另一个标题"), "wx-account"
        )
    # 即使内容相同，远端写入已开始也不允许再走批准入口
    with pytest.raises(ValueError, match="不能原地替换"):
        approve_review_sqlite(tmp_path / "workspace", "2026-12-05", _article(), "wx-account")


def test_ready_delivery_rejects_different_content(tmp_path: Path) -> None:
    store = _awaiting(tmp_path)
    approve_review_sqlite(tmp_path / "workspace", "2026-12-05", _article(), "wx-account")
    with pytest.raises(ValueError, match="不能原地替换"):
        approve_review_sqlite(tmp_path / "workspace", "2026-12-05", _article("改稿"), "wx-account")
    task = store.get_task_by_day("2026-12-05")
    assert task is not None
    assert task.status == "approved"
    latest = store.latest_version(task.id)
    assert latest is not None
    assert latest.number == 1
