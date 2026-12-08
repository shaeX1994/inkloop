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


def test_approve_requires_existing_task(tmp_path: Path) -> None:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    with pytest.raises(ValueError, match="没有任务"):
        approve_review_sqlite(tmp_path / "workspace", "2026-12-05", _article(), "wx")
    # 已废弃且无稿件：拒绝
    store2 = SqliteState(tmp_path / "second")
    store2.initialize()
    store2.create_topic("t2", "选题")
    task2 = store2.claim_next("2026-12-05")
    assert task2 is not None
    assert store2.transition(task2.id, task2.revision, "discarded") is not None
    with pytest.raises(ValueError, match="没有待审稿件"):
        approve_review_sqlite(tmp_path / "second", "2026-12-05", _article(), "wx")


def test_writing_task_manual_fallback_approval(tmp_path: Path) -> None:
    """自动稿未达标停在 writing 时，人工修订稿可显式送审并批准。"""
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    store.create_topic("t1", "选题")
    task = store.claim_next("2026-12-05")
    assert task is not None
    assert task.status == "writing"
    delivery_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article("人工兜底稿"), "wx-account"
    )
    after = store.get_task_by_day("2026-12-05")
    assert after is not None
    assert after.status == "approved"
    latest = store.latest_version(after.id)
    assert latest is not None
    assert latest.article.title == "人工兜底稿"
    delivery = store.get_delivery(delivery_id)
    assert delivery is not None
    assert delivery.status == "ready"


def test_no_replacement_after_remote_submission(tmp_path: Path) -> None:
    store = _awaiting(tmp_path)
    delivery_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    pending = store.begin_upload(delivery_id, 0, "up-a")
    assert pending is not None
    # 内容不同：远端写入已开始，禁止替换
    with pytest.raises(ValueError, match="不能原地替换"):
        approve_review_sqlite(
            tmp_path / "workspace", "2026-12-05", _article("另一个标题"), "wx-account"
        )
    # 同账号同内容：幂等返回已有投递，不重复发送
    again_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    assert again_id == delivery_id
    assert store.get_delivery(delivery_id).status == "upload_pending"  # type: ignore[union-attr]


def test_ready_delivery_allows_reapproval_before_remote_write(tmp_path: Path) -> None:
    """远端写入未开始（ready）：同账号修订稿重新批准并替代旧投递，历史保留。"""
    store = _awaiting(tmp_path)
    old_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    new_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article("改稿"), "wx-account"
    )
    assert new_id != old_id
    task = store.get_task_by_day("2026-12-05")
    assert task is not None
    assert task.status == "approved"
    latest = store.latest_version(task.id)
    assert latest is not None
    assert latest.number == 2
    assert latest.article.title == "改稿"
    new_delivery = store.get_delivery(new_id)
    assert new_delivery is not None
    assert new_delivery.status == "ready"
    review = store.get_review(new_delivery.review_id)
    assert review is not None
    assert review.version_id == latest.id
    # 历史批准与旧投递保留；canonical 同步为新稿
    old_delivery = store.get_delivery(old_id)
    assert old_delivery is not None
    old_review = store.get_review(old_delivery.review_id)
    assert old_review is not None
    assert old_review.decision == "approved"
    article_file = tmp_path / "workspace" / "out" / "2026-12-05" / "article.md"
    assert "改稿" in article_file.read_text(encoding="utf-8")
    # 替代后重试入口只推进新投递，不复活旧投递
    from inkloop.core.sqlite_publish import retry_approved_deliveries

    retry_approved_deliveries(tmp_path / "workspace", None)
    assert store.get_delivery(old_id).status == "ready"  # type: ignore[union-attr]
    # 再次批准新稿内容幂等返回新投递
    again_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article("改稿"), "wx-account"
    )
    assert again_id == new_id


def test_uploaded_delivery_rejects_replacement(tmp_path: Path) -> None:
    """封面已上传（uploaded）后远端写入已开始：修订稿替换仍被拒绝。"""
    store = _awaiting(tmp_path)
    delivery_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    pending = store.begin_upload(delivery_id, 0, "up-a")
    assert pending is not None
    store.resolve_upload(delivery_id, "up-a", "thumb")
    with pytest.raises(ValueError, match="不能原地替换"):
        approve_review_sqlite(tmp_path / "workspace", "2026-12-05", _article("改稿"), "wx-account")
    task = store.get_task_by_day("2026-12-05")
    assert task is not None
    latest = store.latest_version(task.id)
    assert latest is not None
    assert latest.number == 1


def test_account_change_requires_renewed_approval(tmp_path: Path) -> None:
    """批准后账号变化：不得改用新账号，须重新人工批准。"""
    store = _awaiting(tmp_path)
    approve_review_sqlite(tmp_path / "workspace", "2026-12-05", _article(), "wx-old")
    with pytest.raises(ValueError, match="账号已变化"):
        approve_review_sqlite(tmp_path / "workspace", "2026-12-05", _article(), "wx-new")
    delivery = store.delivery_for_task(store.get_task_by_day("2026-12-05").id)  # type: ignore[union-attr]
    assert delivery is not None
    assert delivery.account_id == "wx-old"


def test_crash_after_approval_resumes_delivery(tmp_path: Path) -> None:
    """批准已提交但投递未建时，重跑按原账号补建投递，不重复批准。"""
    import sqlite3

    store = _awaiting(tmp_path)
    delivery_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    # 模拟崩溃：删除投递，保留已批准记录与 approved 任务
    with sqlite3.connect(store.path) as conn:
        conn.execute("DELETE FROM deliveries WHERE id = ?", (delivery_id,))
    assert store.delivery_for_task(store.get_task_by_day("2026-12-05").id) is None  # type: ignore[union-attr]
    resumed_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    resumed = store.get_delivery(resumed_id)
    assert resumed is not None
    assert resumed.status == "ready"
    assert resumed.account_id == "wx-account"


def test_crash_resume_replaces_with_changed_article(tmp_path: Path) -> None:
    """崩溃后用户改稿再提交：无任何投递即远端未写入，替代批准而非静默发旧稿。"""
    import sqlite3

    store = _awaiting(tmp_path)
    delivery_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    with sqlite3.connect(store.path) as conn:
        conn.execute("DELETE FROM deliveries WHERE id = ?", (delivery_id,))
    new_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article("用户改过的稿"), "wx-account"
    )
    delivery = store.get_delivery(new_id)
    assert delivery is not None
    assert delivery.status == "ready"
    review = store.get_review(delivery.review_id)
    assert review is not None
    version = store.get_version(review.version_id)
    assert version is not None
    assert version.article.title == "用户改过的稿"
    article_file = tmp_path / "workspace" / "out" / "2026-12-05" / "article.md"
    assert "用户改过的稿" in article_file.read_text(encoding="utf-8")


def test_revising_same_content_can_be_approved(tmp_path: Path) -> None:
    """revising 任务提交与当前版本相同的内容时，先回到待审再批准。"""
    store = _awaiting(tmp_path)
    task = store.get_task_by_day("2026-12-05")
    assert task is not None
    version = store.latest_version(task.id)
    assert version is not None
    store.record_review("reject", version.id, "rejected", "wx-account", feedback="改")
    revising = store.get_task_by_day("2026-12-05")
    assert revising is not None
    assert revising.status == "revising"
    delivery_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", version.article, "wx-account"
    )
    after = store.get_task_by_day("2026-12-05")
    assert after is not None
    assert after.status == "approved"
    assert store.get_delivery(delivery_id) is not None


def test_approval_writes_canonical_article(tmp_path: Path) -> None:
    """批准把审定稿写入 canonical article.md，本地与批准内容一致。"""
    _awaiting(tmp_path)
    approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article("人工定稿标题"), "wx-account"
    )
    article_file = tmp_path / "workspace" / "out" / "2026-12-05" / "article.md"
    assert article_file.is_file()
    assert "人工定稿标题" in article_file.read_text(encoding="utf-8")


def test_migrated_version_can_be_approved(tmp_path: Path) -> None:
    """迁移版本（legacy_rows 标记）原样提交可批准，不因缺内容比较条件失败。"""
    import sqlite3

    store = _awaiting(tmp_path)
    task = store.get_task_by_day("2026-12-05")
    assert task is not None
    version = store.latest_version(task.id)
    assert version is not None
    with sqlite3.connect(store.path) as conn:
        conn.execute("INSERT INTO legacy_rows(kind, row_id) VALUES ('version', ?)", (version.id,))
    delivery_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", version.article, "wx-account"
    )
    assert store.get_delivery(delivery_id) is not None


def test_repeat_approval_after_drafted_is_idempotent(tmp_path: Path) -> None:
    """草稿已存入后同账号同内容重复批准幂等返回，不报错不重发。"""
    store = _awaiting(tmp_path)
    delivery_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    up = store.begin_upload(delivery_id, 0, "up-a")
    assert up is not None
    uploaded = store.resolve_upload(delivery_id, "up-a", "thumb")
    dr = store.begin_draft(delivery_id, uploaded.revision, "dr-a")
    assert dr is not None
    store.resolve_draft(delivery_id, "dr-a", "draft")
    again_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    assert again_id == delivery_id
    assert store.get_delivery(delivery_id).status == "drafted"  # type: ignore[union-attr]


def test_retry_rebuilds_missing_delivery(tmp_path: Path) -> None:
    """已批准但缺投递时，重试入口按原账号幂等补建。"""
    import sqlite3

    from inkloop.core.sqlite_publish import retry_approved_deliveries

    store = _awaiting(tmp_path)
    delivery_id, _ = approve_review_sqlite(
        tmp_path / "workspace", "2026-12-05", _article(), "wx-account"
    )
    with sqlite3.connect(store.path) as conn:
        conn.execute("DELETE FROM deliveries WHERE id = ?", (delivery_id,))
    results = retry_approved_deliveries(tmp_path / "workspace", None)
    rebuilt = store.delivery_for_task(store.get_task_by_day("2026-12-05").id)  # type: ignore[union-attr]
    assert rebuilt is not None
    assert rebuilt.account_id == "wx-account"
    assert rebuilt.status == "ready"
    assert len(results) == 1
