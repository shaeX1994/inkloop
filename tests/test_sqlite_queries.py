"""运行路径切换所需的只读查询：按日取任务、积压计数、恢复与重试列表。"""

from pathlib import Path

from inkloop.core.article import Article
from inkloop.core.sqlite_state import SqliteState


def _store(tmp_path: Path) -> SqliteState:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    return store


def _article(title: str = "标题") -> Article:
    return Article(title, "封面", "摘要", "正文")


def test_get_task_by_day(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_topic("t1", "选题")
    task = store.claim_next("2026-12-05")
    assert task is not None
    assert store.get_task_by_day("2026-12-05") == task
    assert store.get_task_by_day("2026-12-06") is None


def test_pending_review_count_includes_revising(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.pending_review_count() == 0
    store.create_topic("t1", "甲")
    store.create_topic("t2", "乙")
    first = store.claim_next("2026-12-05")
    assert first is not None
    store.save_version("v1", first.id, 1, _article())
    assert store.transition(first.id, first.revision, "awaiting_review") is not None
    assert store.pending_review_count() == 1
    second = store.claim_next("2026-12-06")
    assert second is not None
    assert store.pending_review_count() == 1  # writing 不计入
    review = store.record_review("r1", "v1", "rejected", "account", feedback="改")
    assert review.decision == "rejected"
    assert store.pending_review_count() >= 1


def test_next_pending_topic_respects_priority(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.next_pending_topic() is None
    store.create_topic("low", "低优先")
    store.create_topic("high", "高优先", priority=5)
    store.create_topic("mid", "中优先", priority=1)
    topic = store.next_pending_topic()
    assert topic is not None
    assert topic.id == "high"
    claimed = store.claim_next("2026-12-05")
    assert claimed is not None
    assert claimed.topic_id == "high"
    nxt = store.next_pending_topic()
    assert nxt is not None
    assert nxt.id == "mid"


def test_unfinished_tasks_ordered_by_day(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.unfinished_tasks() == []
    store.create_topic("t1", "甲")
    store.create_topic("t2", "乙")
    a = store.claim_next("2026-12-05")
    b = store.claim_next("2026-12-06")
    assert a is not None
    assert b is not None
    assert [t.day for t in store.unfinished_tasks()] == ["2026-12-05", "2026-12-06"]
    store.save_version("v1", a.id, 1, _article())
    assert store.transition(a.id, a.revision, "awaiting_review") is not None
    assert [t.day for t in store.unfinished_tasks()] == ["2026-12-06"]


def test_latest_version_returns_highest_number(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_topic("t1", "甲")
    task = store.claim_next("2026-12-05")
    assert task is not None
    assert store.latest_version(task.id) is None
    store.save_version("v1", task.id, 1, _article("初稿"))
    store.save_version("v2", task.id, 2, _article("改稿"))
    latest = store.latest_version(task.id)
    assert latest is not None
    assert latest.number == 2
    assert latest.article.title == "改稿"


def test_delivery_for_task_and_retryable_list(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create_topic("t1", "甲")
    task = store.claim_next("2026-12-05")
    assert task is not None
    assert store.delivery_for_task(task.id) is None
    assert store.retryable_deliveries() == []
    store.save_version("v1", task.id, 1, _article())
    waiting = store.transition(task.id, task.revision, "awaiting_review")
    assert waiting is not None
    store.record_review("r1", "v1", "approved", "account")
    delivery = store.prepare_delivery("d1", "r1", "account")
    assert store.delivery_for_task(task.id) == delivery
    assert store.retryable_deliveries() == [delivery]
    # 待对账的投递不进入自动重试列表
    pending = store.begin_upload(delivery.id, delivery.revision, "up-a")
    assert pending is not None
    uncertain = store.get_delivery(delivery.id)
    assert uncertain is not None
    assert uncertain.status == "upload_pending"
    assert store.retryable_deliveries() == []
    uploaded = store.resolve_upload(delivery.id, "up-a", "thumb")
    assert store.retryable_deliveries() == [uploaded]
    drafting = store.begin_draft(uploaded.id, uploaded.revision, "dr-a")
    assert drafting is not None
    assert store.retryable_deliveries() == []
    done = store.resolve_draft(uploaded.id, "dr-a", "draft")
    assert done.status == "drafted"
    assert store.retryable_deliveries() == []
