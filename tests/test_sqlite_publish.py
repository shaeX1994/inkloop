"""SQLite 投递编排：封面缓存、对账、错误分类与逐篇隔离。"""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import IO, Any
from uuid import uuid4

import pytest

from inkloop.core.article import Article, render_html
from inkloop.core.cover import CoverError
from inkloop.core.daily import workspace_lock
from inkloop.core.sqlite_publish import (
    _cover_file_key,
    publish_delivery,
    resolve_delivery_draft,
    resolve_delivery_upload,
    retry_approved_deliveries,
)
from inkloop.core.sqlite_state import SqliteState
from inkloop.ports import DefiniteWriteFailure


class _Publisher:
    account_id = "account"

    def __init__(self) -> None:
        self.upload_calls = 0
        self.draft_calls = 0
        self.find_calls = 0
        self.found: str | None = None
        self.last_article: dict[str, Any] | None = None
        self.last_find_content: str | None = None
        self.last_find_digest: str | None = None

    def upload_image(self, path: Path) -> str:
        return self.upload_image_bytes(path.name, path.read_bytes())

    def upload_image_bytes(self, filename: str, content: bytes) -> str:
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
        self.find_calls += 1
        self.last_find_content = content
        self.last_find_digest = digest
        return self.found


def _approved(tmp_path: Path, day: str = "2026-12-05") -> tuple[SqliteState, str]:
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    store.create_topic("topic", "选题｜副题")
    task = store.claim_next(day)
    assert task is not None
    store.save_version("version", task.id, 1, Article("标题", "封面短语", "摘要", "正文"))
    assert store.transition(task.id, task.revision, "awaiting_review") is not None
    store.record_review("review", "version", "approved", "account")
    delivery = store.prepare_delivery("delivery", "review", "account")
    return store, delivery.id


def test_publish_creates_cover_html_and_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, delivery_id = _approved(tmp_path)
    made: list[str] = []

    def fake_cover(phrase: str, place: str, out: Path, font_path: Path | None = None) -> Path:
        made.append(f"{phrase}|{place}")
        out.write_bytes(b"jpeg")
        return out

    monkeypatch.setattr("inkloop.core.sqlite_publish.make_cover", fake_cover)
    monkeypatch.setattr("inkloop.core.sqlite_publish.is_valid_jpeg", lambda p: p.is_file())
    publisher = _Publisher()
    result = publish_delivery(tmp_path / "workspace", delivery_id, publisher, author="作者")
    assert result.status == "done"
    assert made == ["封面短语|选题"]
    assert publisher.last_article is not None
    assert publisher.last_article["title"] == "标题"
    assert publisher.last_article["author"] == "作者"
    out_dir = tmp_path / "workspace" / "out" / "2026-12-05"
    assert (out_dir / "article.html").is_file()
    assert (out_dir / f"cover.{_cover_file_key(delivery_id)}.jpg").is_file()
    done = store.get_delivery(delivery_id)
    assert done is not None
    assert done.status == "drafted"
    # 幂等：已完成再跑不触达远端，封面短语未变不重建
    again = publish_delivery(tmp_path / "workspace", delivery_id, publisher)
    assert again.status == "done"
    assert (publisher.upload_calls, publisher.draft_calls, len(made)) == (1, 1, 1)


def test_cover_regenerates_when_phrase_changes_or_file_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store, delivery_id = _approved(tmp_path)
    made: list[str] = []

    def fake_cover(phrase: str, place: str, out: Path, font_path: Path | None = None) -> Path:
        made.append(phrase)
        out.write_bytes(b"jpeg")
        return out

    monkeypatch.setattr("inkloop.core.sqlite_publish.make_cover", fake_cover)
    monkeypatch.setattr(
        "inkloop.core.sqlite_publish.is_valid_jpeg",
        lambda p: p.is_file() and p.read_bytes() == b"jpeg",
    )

    class FailUpload(_Publisher):
        def upload_image_bytes(self, filename: str, content: bytes) -> str:
            raise DefiniteWriteFailure("rejected", error_code=45009)

    # 两次都停在 ready：第一次生成封面，损坏后第二次必须重建
    first = publish_delivery(tmp_path / "workspace", delivery_id, FailUpload())
    assert first.status == "failed"
    assert made == ["封面短语"]
    cover = (
        tmp_path / "workspace" / "out" / "2026-12-05" / f"cover.{_cover_file_key(delivery_id)}.jpg"
    )
    cover.write_bytes(b"")
    second = publish_delivery(tmp_path / "workspace", delivery_id, FailUpload())
    assert second.status == "failed"
    assert made == ["封面短语", "封面短语"]


def test_cover_file_key_bounded_for_long_delivery_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """220 字符投递 ID：封面与标记文件名固定长度，临时文件不超 255 字节上限。"""
    long_id = "d" * 220
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    store.create_topic("topic", "选题｜副题")
    task = store.claim_next("2026-12-05")
    assert task is not None
    store.save_version("version", task.id, 1, Article("标题", "封面短语", "摘要", "正文"))
    assert store.transition(task.id, task.revision, "awaiting_review") is not None
    store.record_review("review", "version", "approved", "account")
    store.prepare_delivery(long_id, "review", "account")
    monkeypatch.setattr(
        "inkloop.core.sqlite_publish.make_cover",
        lambda phrase, place, out, font_path=None: out.write_bytes(b"jpeg") or out,
    )
    monkeypatch.setattr("inkloop.core.sqlite_publish.is_valid_jpeg", lambda p: p.is_file())
    result = publish_delivery(tmp_path / "workspace", long_id, _Publisher())
    assert result.status == "done"
    out_dir = tmp_path / "workspace" / "out" / "2026-12-05"
    key = _cover_file_key(long_id)
    assert len(key) == 32
    assert (out_dir / f"cover.{key}.jpg").is_file()
    assert (out_dir / f"cover.{key}.phrase").is_file()
    # 临时文件名（含 UUID 后缀）也在文件系统上限内
    assert len(f"cover.{key}.phrase.{uuid4().hex}.tmp") < 255


def test_cover_failure_returns_failed_without_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, delivery_id = _approved(tmp_path)

    def broken_cover(phrase: str, place: str, out: Path, font_path: Path | None = None) -> Path:
        raise CoverError("找不到中文字体")

    monkeypatch.setattr("inkloop.core.sqlite_publish.make_cover", broken_cover)
    publisher = _Publisher()
    result = publish_delivery(tmp_path / "workspace", delivery_id, publisher)
    assert result.status == "failed"
    assert "封面生成失败" in result.message
    assert (publisher.upload_calls, publisher.draft_calls) == (0, 0)


def test_missing_publisher_keeps_local_products(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, delivery_id = _approved(tmp_path)
    monkeypatch.setattr(
        "inkloop.core.sqlite_publish.make_cover",
        lambda phrase, place, out, font_path=None: out.write_bytes(b"jpeg") or out,
    )
    monkeypatch.setattr("inkloop.core.sqlite_publish.is_valid_jpeg", lambda p: p.is_file())
    result = publish_delivery(tmp_path / "workspace", delivery_id, None)
    assert result.status == "failed"
    assert "未配置公众号密钥" in result.message


def test_ip_unlisted_and_unknown_result_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, delivery_id = _approved(tmp_path)
    monkeypatch.setattr(
        "inkloop.core.sqlite_publish.make_cover",
        lambda phrase, place, out, font_path=None: out.write_bytes(b"jpeg") or out,
    )
    monkeypatch.setattr("inkloop.core.sqlite_publish.is_valid_jpeg", lambda p: True)

    class IpRejected(_Publisher):
        def upload_image_bytes(self, filename: str, content: bytes) -> str:
            raise DefiniteWriteFailure("ip not listed", error_code=40164)

    ip_result = publish_delivery(tmp_path / "workspace", delivery_id, IpRejected())
    assert ip_result.status == "ip_unlisted"
    assert "40164" in ip_result.message

    class Uncertain(_Publisher):
        def upload_image_bytes(self, filename: str, content: bytes) -> str:
            raise TimeoutError("unknown")

    uncertain = publish_delivery(tmp_path / "workspace", delivery_id, Uncertain())
    assert uncertain.status == "needs_reconciliation"
    assert "待核对（尝试 ID" in uncertain.message
    pending = store.get_delivery(delivery_id)
    assert pending is not None
    assert pending.status == "upload_pending"
    # 待对账时再次运行不自动重发
    publisher = _Publisher()
    blocked = publish_delivery(tmp_path / "workspace", delivery_id, publisher)
    assert blocked.status == "needs_reconciliation"
    assert publisher.upload_calls == 0


def test_draft_pending_auto_reconciliation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, delivery_id = _approved(tmp_path)
    monkeypatch.setattr(
        "inkloop.core.sqlite_publish.make_cover",
        lambda phrase, place, out, font_path=None: out.write_bytes(b"jpeg") or out,
    )
    monkeypatch.setattr("inkloop.core.sqlite_publish.is_valid_jpeg", lambda p: True)
    uploaded = store.begin_upload(delivery_id, 0, "up-a")
    assert uploaded is not None
    done_upload = store.resolve_upload(delivery_id, "up-a", "thumb")
    pending = store.begin_draft(delivery_id, done_upload.revision, "dr-a")
    assert pending is not None

    publisher = _Publisher()
    publisher.found = "draft-existing"
    found_result = publish_delivery(tmp_path / "workspace", delivery_id, publisher)
    assert found_result.status == "done"
    assert publisher.draft_calls == 0
    # 对账携带批准稿正文与摘要，确认远端草稿身份
    version = store.get_version("version")
    assert version is not None
    assert publisher.last_find_content == render_html(version.article)
    assert publisher.last_find_digest == version.article.digest
    reconciled = store.get_delivery(delivery_id)
    assert reconciled is not None
    assert reconciled.status == "drafted"
    assert reconciled.draft_media_id == "draft-existing"
    task = store.get_task_by_day("2026-12-05")
    assert task is not None
    assert task.status == "drafted"

    # 查不到时保持待人工核对，不自动重发
    store2, delivery2 = _approved(tmp_path / "second")
    up = store2.begin_upload(delivery2, 0, "up-b")
    assert up is not None
    up_done = store2.resolve_upload(delivery2, "up-b", "thumb")
    assert store2.begin_draft(delivery2, up_done.revision, "dr-b") is not None
    miss = _Publisher()
    miss.found = None
    miss_result = publish_delivery(tmp_path / "second" / "workspace", delivery2, miss)
    assert miss_result.status == "needs_reconciliation"
    assert miss.draft_calls == 0
    still = store2.get_delivery(delivery2)
    assert still is not None
    assert still.status == "draft_pending"


def test_pending_recovery_independent_of_local_html_failure(tmp_path: Path) -> None:
    """article.html 被目录占用无法落盘：待对账恢复仍走远端查找与尝试诊断。"""
    store, delivery_id = _approved(tmp_path)
    uploaded = store.begin_upload(delivery_id, 0, "up-a")
    assert uploaded is not None
    done_upload = store.resolve_upload(delivery_id, "up-a", "thumb")
    assert store.begin_draft(delivery_id, done_upload.revision, "dr-a") is not None
    out_dir = tmp_path / "workspace" / "out" / "2026-12-05"
    (out_dir / "article.html").mkdir(parents=True)  # 占位目录使原子替换失败
    publisher = _Publisher()
    publisher.found = "draft-existing"
    result = publish_delivery(tmp_path / "workspace", delivery_id, publisher)
    assert result.status == "done"
    assert publisher.find_calls == 1
    assert publisher.draft_calls == 0
    reconciled = store.get_delivery(delivery_id)
    assert reconciled is not None
    assert reconciled.status == "drafted"

    # 查不到时仍返回带尝试 ID 的对账诊断，而不是本地落盘错误
    store2, delivery2 = _approved(tmp_path / "second")
    up = store2.begin_upload(delivery2, 0, "up-b")
    assert up is not None
    up_done = store2.resolve_upload(delivery2, "up-b", "thumb")
    assert store2.begin_draft(delivery2, up_done.revision, "dr-b") is not None
    out2 = tmp_path / "second" / "workspace" / "out" / "2026-12-05"
    (out2 / "article.html").mkdir(parents=True)
    miss = _Publisher()
    miss.found = None
    miss_result = publish_delivery(tmp_path / "second" / "workspace", delivery2, miss)
    assert miss_result.status == "needs_reconciliation"
    assert "待核对（尝试 ID" in miss_result.message

    # upload_pending 同样不依赖本地 HTML：返回待对账诊断，不自动重发
    store3, delivery3 = _approved(tmp_path / "third")
    assert store3.begin_upload(delivery3, 0, "up-c") is not None
    out3 = tmp_path / "third" / "workspace" / "out" / "2026-12-05"
    (out3 / "article.html").mkdir(parents=True)
    blocked = _Publisher()
    blocked_result = publish_delivery(tmp_path / "third" / "workspace", delivery3, blocked)
    assert blocked_result.status == "needs_reconciliation"
    assert blocked.upload_calls == 0


def test_mkdir_failure_still_reaches_pending_diagnostic(tmp_path: Path) -> None:
    """日期目录创建失败（被文件占用）：待对账诊断仍返回尝试 ID。"""
    store, delivery_id = _approved(tmp_path)
    assert store.begin_upload(delivery_id, 0, "up-a") is not None
    out_root = tmp_path / "workspace" / "out"
    out_root.mkdir(parents=True)
    (out_root / "2026-12-05").write_text("占位文件", encoding="utf-8")  # mkdir 必然失败
    publisher = _Publisher()
    result = publish_delivery(tmp_path / "workspace", delivery_id, publisher)
    assert result.status == "needs_reconciliation"
    assert "待核对（尝试 ID" in result.message
    assert publisher.upload_calls == 0


def test_local_failure_recovery_never_starts_new_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本地准备失败后人工核销使状态变 uploaded：同次调用不得开始新草稿。"""
    store, delivery_id = _approved(tmp_path)
    uploaded = store.begin_upload(delivery_id, 0, "up-a")
    assert uploaded is not None
    done_upload = store.resolve_upload(delivery_id, "up-a", "thumb")
    assert store.begin_draft(delivery_id, done_upload.revision, "dr-a") is not None
    out_dir = tmp_path / "workspace" / "out" / "2026-12-05"
    (out_dir / "article.html").mkdir(parents=True)
    # 在本地准备期间（入口快照之后、_send_steps 读状态之前）注入人工核销：
    # 快照是 draft_pending（允许恢复豁免），读到的状态已是 uploaded
    real_render = render_html

    def racing_render(article: Article) -> str:
        store.resolve_draft(delivery_id, "dr-a", None, confirmed_absent=True)
        return real_render(article)

    monkeypatch.setattr("inkloop.core.sqlite_publish.render_html", racing_render)
    publisher = _Publisher()
    result = publish_delivery(tmp_path / "workspace", delivery_id, publisher)
    assert result.status == "failed"
    assert publisher.draft_calls == 0  # local_preparation_failed 守卫阻止新草稿
    assert publisher.find_calls == 0  # 状态已非 pending，不走对账
    current = store.get_delivery(delivery_id)
    assert current is not None
    assert current.status == "uploaded"


def test_uploaded_and_pending_resume_without_local_cover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """封面已上传或草稿待对账时，本地封面损坏/缺字体不阻断恢复。"""
    store, delivery_id = _approved(tmp_path)

    def broken_cover(phrase: str, place: str, out: Path, font_path: Path | None = None) -> Path:
        raise CoverError("找不到中文字体")

    monkeypatch.setattr("inkloop.core.sqlite_publish.make_cover", broken_cover)
    monkeypatch.setattr("inkloop.core.sqlite_publish.is_valid_jpeg", lambda p: False)
    uploaded = store.begin_upload(delivery_id, 0, "up-a")
    assert uploaded is not None
    done_upload = store.resolve_upload(delivery_id, "up-a", "thumb")
    assert done_upload.status == "uploaded"
    publisher = _Publisher()
    result = publish_delivery(tmp_path / "workspace", delivery_id, publisher)
    assert result.status == "done"
    assert publisher.draft_calls == 1
    final = store.get_delivery(delivery_id)
    assert final is not None
    assert final.status == "drafted"

    # draft_pending：无本地封面也能走远端对账
    store2, delivery2 = _approved(tmp_path / "second")
    up = store2.begin_upload(delivery2, 0, "up-b")
    assert up is not None
    up_done = store2.resolve_upload(delivery2, "up-b", "thumb")
    assert store2.begin_draft(delivery2, up_done.revision, "dr-b") is not None
    miss = _Publisher()
    miss.found = None
    miss_result = publish_delivery(tmp_path / "second" / "workspace", delivery2, miss)
    assert miss_result.status == "needs_reconciliation"
    assert miss.find_calls == 1


def test_busy_lock_returns_busy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, delivery_id = _approved(tmp_path)
    monkeypatch.setattr(
        "inkloop.core.sqlite_publish.make_cover",
        lambda phrase, place, out, font_path=None: out.write_bytes(b"jpeg") or out,
    )
    monkeypatch.setattr("inkloop.core.sqlite_publish.is_valid_jpeg", lambda p: True)
    lock_path = store.path.parent / "out" / ".daily.lock"
    with workspace_lock(lock_path):
        result = publish_delivery(tmp_path / "workspace", delivery_id, _Publisher())
    assert result.status == "busy"


def test_retry_isolates_failures_and_orders_by_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _approved(tmp_path, day="2026-12-05")
    store.create_topic("topic2", "选题二")
    task2 = store.claim_next("2026-12-06")
    assert task2 is not None
    store.save_version("version2", task2.id, 1, Article("标题二", "封面二", "摘要", "正文"))
    assert store.transition(task2.id, task2.revision, "awaiting_review") is not None
    store.record_review("review2", "version2", "approved", "account")
    store.prepare_delivery("delivery2", "review2", "account")
    monkeypatch.setattr(
        "inkloop.core.sqlite_publish.make_cover",
        lambda phrase, place, out, font_path=None: out.write_bytes(b"jpeg") or out,
    )
    monkeypatch.setattr("inkloop.core.sqlite_publish.is_valid_jpeg", lambda p: True)
    calls: list[str] = []

    class FirstFails(_Publisher):
        def upload_image_bytes(self, filename: str, content: bytes) -> str:
            calls.append(filename)
            if len(calls) == 1:
                raise DefiniteWriteFailure("rejected", error_code=45009)
            return "thumb"

    results = retry_approved_deliveries(tmp_path / "workspace", FirstFails())
    assert [r.status for r in results] == ["failed", "done"]
    assert len(calls) == 2


def _approved_without_delivery(tmp_path: Path, day: str = "2026-12-05") -> SqliteState:
    """已批准但缺投递：模拟 record_review 提交后、prepare_delivery 前崩溃。"""
    store = SqliteState(tmp_path / "workspace")
    store.initialize()
    store.create_topic("topic", "选题｜副题")
    task = store.claim_next(day)
    assert task is not None
    store.save_version("version", task.id, 1, Article("标题", "封面短语", "摘要", "正文"))
    assert store.transition(task.id, task.revision, "awaiting_review") is not None
    store.record_review("review", "version", "approved", "account")
    return store


def test_backfill_restores_canonical_article(tmp_path: Path) -> None:
    """补建投递前恢复 canonical 导出：文件缺失或与批准稿一致时落盘。"""
    store = _approved_without_delivery(tmp_path)
    out_dir = tmp_path / "workspace" / "out" / "2026-12-05"
    article_file = out_dir / "article.md"
    assert not article_file.exists()
    results = retry_approved_deliveries(tmp_path / "workspace", None)
    # 补建成功；重试因未配置 publisher 返回本地失败，不属于补建失败
    assert all("补建" not in r.message for r in results)
    version = store.get_version("version")
    assert version is not None
    assert article_file.read_text(encoding="utf-8") == version.article.to_text()
    assert store.delivery_for_task(store.get_task_by_day("2026-12-05").id) is not None  # type: ignore[union-attr]
    # 再跑幂等：文件一致不报错，不重复建投递
    again = retry_approved_deliveries(tmp_path / "workspace", None)
    assert all("补建" not in r.message for r in again)


def test_backfill_keeps_human_edited_article_and_reports_conflict(tmp_path: Path) -> None:
    """人工改稿与批准稿不一致：保留文件、不建投递、明确报告冲突。"""
    store = _approved_without_delivery(tmp_path)
    out_dir = tmp_path / "workspace" / "out" / "2026-12-05"
    out_dir.mkdir(parents=True)
    article_file = out_dir / "article.md"
    article_file.write_text("人工修改过的内容", encoding="utf-8")
    results = retry_approved_deliveries(tmp_path / "workspace", None)
    assert len(results) == 1
    assert results[0].status == "failed"
    assert "冲突" in results[0].message
    assert article_file.read_text(encoding="utf-8") == "人工修改过的内容"
    task = store.get_task_by_day("2026-12-05")
    assert task is not None
    assert store.delivery_for_task(task.id) is None


def test_backfill_does_not_rewrite_matching_article(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """文件与批准稿一致时直接返回，不重写（避免比较后编辑器保存被覆盖）。"""
    store = _approved_without_delivery(tmp_path)
    out_dir = tmp_path / "workspace" / "out" / "2026-12-05"
    out_dir.mkdir(parents=True)
    version = store.get_version("version")
    assert version is not None
    article_file = out_dir / "article.md"
    article_file.write_text(version.article.to_text(), encoding="utf-8")
    # 直接监视写入：匹配分支不得对 article.md 发生任何写入（含原地重写）
    writes: list[Path] = []
    real_write_text = Path.write_text
    real_open = Path.open

    def spy_write_text(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        writes.append(self)
        return real_write_text(self, data, *args, **kwargs)

    def spy_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> IO[Any]:
        if self == article_file and any(c in mode for c in "wxa+"):
            writes.append(self)
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", spy_write_text)
    monkeypatch.setattr(Path, "open", spy_open)
    results = retry_approved_deliveries(tmp_path / "workspace", None)
    assert all("补建" not in r.message for r in results)
    assert article_file not in writes
    assert article_file.read_text(encoding="utf-8") == version.article.to_text()


def test_backfill_exclusive_create_collision_keeps_human_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """独占创建撞上比较后刚保存的人工稿：重新比较、保留文件、报告冲突。"""
    store = _approved_without_delivery(tmp_path)
    out_dir = tmp_path / "workspace" / "out" / "2026-12-05"
    article_file = out_dir / "article.md"
    real_open = Path.open

    def racing_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> IO[Any]:
        if self == article_file and mode == "x":
            # 模拟编辑器在存在性检查后、独占创建前保存人工稿
            self.write_text("比较后保存的人工稿", encoding="utf-8")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", racing_open)
    results = retry_approved_deliveries(tmp_path / "workspace", None)
    assert len(results) == 1
    assert results[0].status == "failed"
    assert "冲突" in results[0].message
    assert article_file.read_text(encoding="utf-8") == "比较后保存的人工稿"
    task = store.get_task_by_day("2026-12-05")
    assert task is not None
    assert store.delivery_for_task(task.id) is None


def test_backfill_isolates_lock_failure_and_continues(tmp_path: Path) -> None:
    """补建遇写锁超时逐篇隔离：失败不中止其余补建与重试。"""
    store = _approved_without_delivery(tmp_path)
    # 第二篇已批准且有投递（可重试）
    store.create_topic("topic2", "选题二")
    task2 = store.claim_next("2026-12-06")
    assert task2 is not None
    store.save_version("version2", task2.id, 1, Article("标题二", "封面二", "摘要", "正文"))
    assert store.transition(task2.id, task2.revision, "awaiting_review") is not None
    store.record_review("review2", "version2", "approved", "account")
    store.prepare_delivery("delivery2", "review2", "account")
    # 同进程另一连接持写事务超过 prepare_delivery 的 5 秒等待：补建必然超时
    with closing(sqlite3.connect(store.path, timeout=5.0, isolation_level=None)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        results = retry_approved_deliveries(tmp_path / "workspace", None)
        holder.execute("COMMIT")
    # 补建失败被隔离为逐篇结果；第二篇重试也失败但不中止本次运行
    assert any(r.status == "failed" and "补建" in r.message for r in results)
    assert len(results) == 2
    assert store.delivery_for_task(store.get_task_by_day("2026-12-05").id) is None  # type: ignore[union-attr]


def test_backfill_failures_keep_task_identity(tmp_path: Path) -> None:
    """不同日期的补建失败保留各自任务目录，告警不合并；同任务重复仍去重。"""
    store = _approved_without_delivery(tmp_path, day="2026-12-05")
    store.create_topic("topic2", "选题二")
    task2 = store.claim_next("2026-12-06")
    assert task2 is not None
    store.save_version("version2", task2.id, 1, Article("标题二", "封面二", "摘要", "正文"))
    assert store.transition(task2.id, task2.revision, "awaiting_review") is not None
    store.record_review("review2", "version2", "approved", "account")
    for day in ("2026-12-05", "2026-12-06"):
        out_dir = tmp_path / "workspace" / "out" / day
        out_dir.mkdir(parents=True)
        (out_dir / "article.md").write_text(f"人工稿 {day}", encoding="utf-8")
    results = retry_approved_deliveries(tmp_path / "workspace", None)
    failures = [r for r in results if r.status == "failed" and "冲突" in r.message]
    assert len(failures) == 2
    assert {r.out_dir.name for r in failures if r.out_dir} == {"2026-12-05", "2026-12-06"}


def test_publish_rejects_mismatched_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """发布器账号与批准绑定不一致时拒绝，不把旧批准稿发到新账号。"""
    store, delivery_id = _approved(tmp_path)
    # 隔离思源宋体依赖（CI 无字体），让流程到达真实账号校验
    monkeypatch.setattr(
        "inkloop.core.sqlite_publish.make_cover",
        lambda phrase, place, out, font_path=None: out.write_bytes(b"jpeg") or out,
    )
    monkeypatch.setattr("inkloop.core.sqlite_publish.is_valid_jpeg", lambda p: True)

    class OtherAccount(_Publisher):
        account_id = "other-account"

    result = publish_delivery(tmp_path / "workspace", delivery_id, OtherAccount())
    assert result.status == "failed"
    assert "账号" in result.message
    assert store.get_delivery(delivery_id).status == "ready"  # type: ignore[union-attr]


def test_batch_surfaces_pending_deliveries_with_attempt_id(tmp_path: Path) -> None:
    """待对账投递不自动重发，但批量运行逐篇报告尝试 ID，不静默搁置。"""
    store, delivery_id = _approved(tmp_path)
    assert store.begin_upload(delivery_id, 0, "up-stranded") is not None
    publisher = _Publisher()
    results = retry_approved_deliveries(tmp_path / "workspace", publisher)
    assert len(results) == 1
    assert results[0].status == "needs_reconciliation"
    assert "up-stranded" in results[0].message
    assert delivery_id in results[0].message  # 携带投递身份
    assert "封面上传" in results[0].message  # 区分阶段
    assert publisher.upload_calls == 0  # 绝不自动重发
    assert publisher.draft_calls == 0
    # 人工核销后不再报告
    resolve_delivery_upload(
        tmp_path / "workspace", delivery_id, "up-stranded", None, confirmed_absent=True
    )
    again = retry_approved_deliveries(tmp_path / "workspace", publisher)
    assert all(r.status != "needs_reconciliation" for r in again)


def test_batch_does_not_double_report_delivery_entering_pending_this_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本轮重试后进入待对账的投递只返回一条结果，不重复报告、不重发。"""
    store, delivery_id = _approved(tmp_path)
    monkeypatch.setattr(
        "inkloop.core.sqlite_publish.make_cover",
        lambda phrase, place, out, font_path=None: out.write_bytes(b"jpeg") or out,
    )
    monkeypatch.setattr("inkloop.core.sqlite_publish.is_valid_jpeg", lambda p: True)

    class UncertainUpload(_Publisher):
        def upload_image_bytes(self, filename: str, content: bytes) -> str:
            self.upload_calls += 1
            raise TimeoutError("响应丢失")

    publisher = UncertainUpload()
    results = retry_approved_deliveries(tmp_path / "workspace", publisher)
    assert len(results) == 1  # 重试诊断已含尝试 ID，不再追加待对账报告
    assert results[0].status == "needs_reconciliation"
    assert "待核对" in results[0].message
    assert delivery_id in results[0].message  # 唯一保留的结果携带投递身份
    assert "封面上传" in results[0].message  # 与阶段
    assert publisher.upload_calls == 1
    current = store.get_delivery(delivery_id)
    assert current is not None
    assert current.status == "upload_pending"


def test_atomic_write_failure_leaves_no_temp_files(tmp_path: Path) -> None:
    """目标被目录占用导致替换失败：本次独占临时文件被清理，重试不累积。"""
    from inkloop.core.sqlite_publish import _atomic_write

    target = tmp_path / "article.html"
    target.mkdir()  # 同名目录占用：replace 必然失败
    # Windows 对目录目标报 PermissionError，Linux 报 IsADirectoryError
    for _ in range(3):
        with pytest.raises((PermissionError, IsADirectoryError)):
            _atomic_write(target, "<p>正文</p>")
    assert list(tmp_path.glob("article.html.*.tmp")) == []


def test_cover_replace_failure_leaves_no_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """封面目标被目录占用：生成成功但替换失败时清理本次独占封面临时文件。"""
    _store, delivery_id = _approved(tmp_path)
    out_dir = tmp_path / "workspace" / "out" / "2026-12-05"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"cover.{_cover_file_key(delivery_id)}.jpg").mkdir()
    monkeypatch.setattr(
        "inkloop.core.sqlite_publish.make_cover",
        lambda phrase, place, out, font_path=None: out.write_bytes(b"jpeg") or out,
    )
    monkeypatch.setattr("inkloop.core.sqlite_publish.is_valid_jpeg", lambda p: p.is_file())
    result = publish_delivery(tmp_path / "workspace", delivery_id, _Publisher())
    assert result.status == "failed"
    assert list(out_dir.glob("cover.*.jpg")) == [
        out_dir / f"cover.{_cover_file_key(delivery_id)}.jpg"
    ]  # 只剩占位目录，无残留临时 jpg


def test_missing_delivery_and_resolution_validation(tmp_path: Path) -> None:
    store, delivery_id = _approved(tmp_path)
    missing = publish_delivery(tmp_path / "workspace", "no-such", _Publisher())
    assert missing.status == "failed"
    with pytest.raises(ValueError, match="media_id"):
        resolve_delivery_upload(tmp_path / "workspace", delivery_id, "up-a", None)
    with pytest.raises(ValueError, match="media_id"):
        resolve_delivery_draft(
            tmp_path / "workspace", delivery_id, "dr-a", "x", confirmed_absent=True
        )
    with pytest.raises(ValueError, match="尝试 ID"):
        resolve_delivery_upload(tmp_path / "workspace", delivery_id, " ", "thumb")
    pending = store.begin_upload(delivery_id, 0, "up-a")
    assert pending is not None
    ready = resolve_delivery_upload(
        tmp_path / "workspace", delivery_id, "up-a", None, confirmed_absent=True
    )
    assert ready.status == "ready"
