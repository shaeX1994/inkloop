"""SQLite 投递编排：封面生成缓存、人工对账、错误分类与本地产物落盘。

远端写入、尝试状态与自动对账都由 LockedDelivery 在跨调用工作区锁内完成；
本层只做锁外的本地准备（封面、HTML）与失败后的安全诊断，不持久化远端状态。
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from uuid import uuid4

from inkloop.core.article import Article, render_html
from inkloop.core.cover import CoverError, is_valid_jpeg, make_cover
from inkloop.core.daily import (
    IP_NOT_LISTED,
    Busy,
    DailyResult,
    PublicationUncertain,
    topic_place,
)
from inkloop.core.sqlite_delivery import LockedDelivery
from inkloop.core.sqlite_state import Delivery, SqliteState
from inkloop.ports import DefiniteWriteFailure, Publisher

log = logging.getLogger(__name__)


def _atomic_write(path: Path, text: str) -> None:
    # 每次调用独占临时文件：并行准备不会互相移走对方的 .tmp。
    # 替换失败（目标被目录占用等）时清理本次临时文件，重试不累积残留。
    tmp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _failure_result(
    delivery_id: str,
    error: object,
    store: SqliteState,
    out_dir: Path,
) -> DailyResult:
    """按当前投递状态分类失败；待对账时附当前尝试 ID，绝不自动重发。"""
    message = (
        f"公众号接口错误码 {error.error_code}"
        if isinstance(error, DefiniteWriteFailure)
        else f"{type(error).__name__}（详情请查看服务端记录）"
    )
    current = store.get_delivery(delivery_id)
    pending_id = None
    stage = ""
    if current is not None:
        if current.status == "upload_pending":
            pending_id = current.upload_attempt_id
            stage = "封面上传"
        elif current.status == "draft_pending":
            pending_id = current.draft_attempt_id
            stage = "草稿提交"
    if isinstance(error, DefiniteWriteFailure) and error.error_code == IP_NOT_LISTED:
        status = "ip_unlisted"
    elif pending_id is not None:
        status = "needs_reconciliation"
    else:
        status = "failed"
    attempt = (
        f"；投递 {delivery_id} 的{stage}结果待核对（尝试 ID：{pending_id}）"
        if status == "needs_reconciliation"
        else ""
    )
    return DailyResult(
        status,
        f"存草稿失败：{message}{attempt}。文章与封面在 {out_dir}",
        out_dir,
        delivery_id=delivery_id if status == "needs_reconciliation" else None,
        delivery_stage=stage or None,
        attempt_id=pending_id,
    )


def _cover_file_key(delivery_id: str) -> str:
    """投递 ID 的稳定摘要作文件键：任意长度业务 ID 都不超出文件名上限。"""
    return hashlib.sha256(delivery_id.encode("utf-8")).hexdigest()[:32]


def _prepare_cover(out_dir: Path, article: Article, topic_title: str, delivery_id: str) -> Path:
    """封面短语变化或图片损坏时重建；生成失败抛 CoverError 由调用方分类。

    封面按投递隔离（cover.<ID摘要>.jpg）：过渡期旧流程共用 cover.jpg，
    各自准备不替换对方即将上传的文件。
    """
    key = _cover_file_key(delivery_id)
    cover = out_dir / f"cover.{key}.jpg"
    marker = out_dir / f"cover.{key}.phrase"
    cached_phrase = marker.read_text(encoding="utf-8") if marker.is_file() else None
    if cached_phrase != article.cover_phrase or not is_valid_jpeg(cover):
        tmp = cover.with_name(f"cover.{uuid4().hex}.jpg")
        try:
            make_cover(article.cover_phrase, topic_place(topic_title), tmp)
            tmp.replace(cover)
        finally:
            tmp.unlink(missing_ok=True)
        _atomic_write(marker, article.cover_phrase)
    return cover


def _reconcile_pending_draft(
    locked: LockedDelivery,
    delivery_id: str,
    article: Article,
    publisher: Publisher,
) -> None:
    """对账上次结果未知的草稿提交；查远端与补记在锁边界内一次完成。"""
    reconciled = locked.find_and_reconcile_draft(delivery_id, article.title, publisher)
    if reconciled is not None:
        log.info("草稿箱里已有这篇，补记 media_id")
        return
    raise PublicationUncertain("草稿提交结果未知，自动对账未找到，需确认后再重试")


def _send_steps(
    store: SqliteState,
    locked: LockedDelivery,
    delivery_id: str,
    *,
    article: Article,
    cover: Path | None,
    publisher: Publisher,
    author: str,
    local_preparation_failed: bool = False,
) -> None:
    """按当前状态推进上传与草稿提交；每步的锁与尝试持久化由 LockedDelivery 完成。

    本地准备失败时只允许待对账诊断，绝不发起新写入：入口快照与锁内状态之间
    人工对账可能把 draft_pending 核销为 uploaded，此时不得借恢复豁免开始新草稿。
    """
    current = store.get_delivery(delivery_id)
    if current is None:
        raise ValueError("投递记录不存在")
    if current.status == "upload_pending":
        raise PublicationUncertain("封面上传结果未知，请先核对永久素材，避免重复上传")
    if current.status == "draft_pending":
        _reconcile_pending_draft(locked, delivery_id, article, publisher)
        return
    if local_preparation_failed:
        raise ValueError("本地准备失败，不能开始新的远端写入；请修复本地产物后重试")
    if current.status == "ready":
        if cover is None:
            raise ValueError("封面未准备好，不能开始上传")
        uploaded = locked.upload_cover(delivery_id, current.revision, uuid4().hex, cover, publisher)
        if uploaded is None:
            raise ValueError("封面上传未开始：投递状态已变化")
        current = uploaded
    if current.status == "uploaded":
        drafted = locked.submit_draft(delivery_id, current.revision, uuid4().hex, author, publisher)
        if drafted is None:
            raise ValueError("草稿提交未开始：投递状态已变化")


def _prepare_products(
    out_dir: Path, article: Article, topic_title: str, delivery_id: str, *, need_cover: bool
) -> tuple[Path | None, str | None]:
    """落盘 HTML；仅 ready 状态发送前要求有效封面，其余状态不阻断恢复。"""
    content = render_html(article)  # 后续排版器接在这里、微信提交之前
    _atomic_write(out_dir / "article.html", content)
    if not need_cover:
        return None, None
    try:
        return _prepare_cover(out_dir, article, topic_title, delivery_id), None
    except CoverError as e:
        return None, f"封面生成失败：{e}"


def _delivery_context(store: SqliteState, delivery: Delivery) -> tuple[Article, str, Path] | None:
    """解析投递关联的批准稿件与选题；记录不完整时返回 None。"""
    review = store.get_review(delivery.review_id)
    version = store.get_version(review.version_id) if review else None
    task = store.get_task(version.task_id) if version else None
    topic = store.get_topic(task.topic_id) if task else None
    if review is None or version is None or task is None or topic is None:
        return None
    return version.article, topic.title, store.path.parent / "out" / task.day


def publish_delivery(
    workspace: Path,
    delivery_id: str,
    publisher: Publisher | None,
    *,
    author: str = "",
) -> DailyResult:
    """已批准投递的封面与草稿编排；批准与账号绑定由存储层守卫。"""
    store = SqliteState(workspace)
    locked = LockedDelivery(store)
    delivery = store.get_delivery(delivery_id)
    if delivery is None:
        return DailyResult("failed", "投递记录不存在")
    context = _delivery_context(store, delivery)
    if context is None:
        return DailyResult("failed", "投递缺少完整的批准、稿件或选题记录")
    article, topic_title, out_dir = context
    if delivery.status == "drafted":
        return DailyResult("done", f"已存入草稿箱：《{article.title}》", out_dir)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        cover, local_error = _prepare_products(
            out_dir, article, topic_title, delivery_id, need_cover=delivery.status == "ready"
        )
    except OSError as e:
        # 本地准备失败（目录创建或 article.html 被占用）：待对账恢复不依赖本地
        # 产物，继续走远端对账/诊断；需要本地准备的状态仍安全失败
        log.warning("本地产物准备失败：%s", type(e).__name__)
        cover, local_error = None, f"本地产物准备失败：{type(e).__name__}"
    if local_error is None and publisher is None:
        local_error = "未配置公众号密钥，文章和封面已存在本地"
    account_mismatch = publisher is not None and publisher.account_id != delivery.account_id
    if account_mismatch:
        # 账号变化不得把旧批准稿发到新账号：须对新账号重新人工批准
        local_error = "目标公众号账号与批准绑定不一致，须重新人工批准"
    # 待对账恢复不依赖本地产物：落盘失败仍走远端对账/诊断；
    # 账号不一致与缺密钥任何状态都拒绝；需要本地准备的状态失败安全返回
    recovery_states = ("upload_pending", "draft_pending")
    if publisher is None or account_mismatch:
        return DailyResult("failed", local_error or "本地准备失败", out_dir)
    if local_error is not None and delivery.status not in recovery_states:
        return DailyResult("failed", local_error, out_dir)
    return _send_and_classify(
        store,
        locked,
        delivery_id,
        article,
        cover,
        publisher=publisher,
        author=author,
        out_dir=out_dir,
        local_preparation_failed=local_error is not None,
    )


def _send_and_classify(
    store: SqliteState,
    locked: LockedDelivery,
    delivery_id: str,
    article: Article,
    cover: Path | None,
    *,
    publisher: Publisher,
    author: str,
    out_dir: Path,
    local_preparation_failed: bool = False,
) -> DailyResult:
    try:
        _send_steps(
            store,
            locked,
            delivery_id,
            article=article,
            cover=cover,
            publisher=publisher,
            author=author,
            local_preparation_failed=local_preparation_failed,
        )
    except Busy as e:
        return DailyResult("busy", str(e))
    except Exception as e:  # noqa: BLE001 - 任何失败都返回安全诊断供 CLI 告警
        return _failure_result(delivery_id, e, store, out_dir)
    return DailyResult("done", f"已存入草稿箱：《{article.title}》", out_dir)


def _retry_one(
    workspace: Path, delivery_id: str, publisher: Publisher | None, author: str
) -> DailyResult:
    try:
        return publish_delivery(workspace, delivery_id, publisher, author=author)
    except Exception as e:  # noqa: BLE001 - 逐篇隔离，返回安全失败结果供 CLI 告警
        log.warning("重试投递失败")
        log.debug("失败类型：%s", type(e).__name__)
        return DailyResult("failed", "重试草稿失败")


def _restore_canonical(out_dir: Path, article: Article) -> bool:
    """补建投递前恢复 canonical 导出；人工改稿保留原文件并报告冲突。

    与批准稿一致时直接返回，不重写（避免比较与写入之间编辑器保存被覆盖）；
    文件不存在时用独占创建（不覆盖已有目标）；创建撞上已出现的目标则重新
    比较，不一致返回 False。服务锁约束不了编辑器，通过/不覆盖由结构保证。
    """
    text = article.to_text()
    article_file = out_dir / "article.md"
    if article_file.exists():
        return article_file.read_text(encoding="utf-8") == text
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        with article_file.open("x", encoding="utf-8") as f:
            f.write(text)
    except FileExistsError:
        # 比较后编辑器刚保存：重新比较，绝不覆盖
        return article_file.read_text(encoding="utf-8") == text
    return True


def backfill_approved_delivery(store: SqliteState, review_id: str) -> Delivery:
    """幂等补建一条已批准缺投递的记录；自动与手动入口共用同一守卫。

    补建前恢复 canonical 导出：文件缺失独占创建，与批准稿一致不重写，
    人工改稿保留原文件并抛 ValueError（不创建投递）。记录不完整同样拒绝。
    """
    review = store.get_review(review_id)
    version = store.get_version(review.version_id) if review else None
    task = store.get_task(version.task_id) if version else None
    if review is None or version is None or task is None:
        raise ValueError("补建投递失败：批准、稿件或任务记录不完整")
    latest = store.approved_review_for_task(task.id)
    if latest is not None and latest.id != review.id:
        # 修订稿已替代该批准：历史保留但不得补建旧投递，避免旧稿重回发送队列
        raise ValueError("补建投递失败：该批准已被修订稿替代，请用最新批准补建")
    out_dir = store.path.parent / "out" / task.day
    if not _restore_canonical(out_dir, version.article):
        raise ValueError(
            f"补建投递冲突：{task.day} 的 article.md 与批准稿不一致，"
            "已保留人工修改，请重新走审稿批准流程"
        )
    # 先恢复 canonical 再建投递：只要投递存在，本地文件就与批准版本一致
    return store.prepare_delivery(uuid4().hex, review.id, review.account_id)


def _delivery_out_dir(store: SqliteState, delivery: Delivery) -> Path | None:
    """投递关联任务的目录：告警按稿件区分。"""
    review = store.get_review(delivery.review_id)
    version = store.get_version(review.version_id) if review else None
    task = store.get_task(version.task_id) if version else None
    return store.path.parent / "out" / task.day if task else None


def _backfill_out_dir(store: SqliteState, review_id: str) -> Path | None:
    """补建失败结果的任务目录：告警按稿件区分，不同日期不合并。"""
    review = store.get_review(review_id)
    version = store.get_version(review.version_id) if review else None
    task = store.get_task(version.task_id) if version else None
    return store.path.parent / "out" / task.day if task else None


def _backfill_one(store: SqliteState, review_id: str) -> DailyResult | None:
    """自动补建的逐篇包装：失败转为结果（保留任务身份），不抛出。"""
    try:
        backfill_approved_delivery(store, review_id)
    except ValueError as e:
        return DailyResult("failed", str(e), _backfill_out_dir(store, review_id))
    return None


def retry_approved_deliveries(
    workspace: Path, publisher: Publisher | None, *, author: str = ""
) -> list[DailyResult]:
    """按任务日期先后重试可自动重试的投递；单篇失败不阻断其他稿件。

    先幂等补建「已批准但缺投递」的记录（record_review 提交后、prepare_delivery 前
    崩溃的情形），按原批准账号补建，不重复批准；补建前恢复 canonical 导出，
    人工改稿保留原文件并报告冲突。逐篇隔离失败（含写锁超时），不中止本次运行。
    待对账的投递不自动重发，但逐篇报告（附投递 ID、阶段与尝试 ID）：尝试
    持久化后中断的批准不会在后续批量运行中被静默搁置。本轮重试已返回结果
    的投递不重复报告。
    """
    store = SqliteState(workspace)
    backfill_failures: list[DailyResult] = []
    for review in store.approved_reviews_without_delivery():
        try:
            failure = _backfill_one(store, review.id)
        except Exception as e:  # noqa: BLE001 - 逐篇隔离，返回安全失败结果供 CLI 告警
            log.warning("补建投递失败")
            log.debug("失败类型：%s", type(e).__name__)
            failure = DailyResult("failed", "补建投递失败", _backfill_out_dir(store, review.id))
        if failure is not None:
            backfill_failures.append(failure)
    retryable = store.retryable_deliveries()
    results = backfill_failures + [
        _retry_one(workspace, delivery.id, publisher, author) for delivery in retryable
    ]
    processed = {delivery.id for delivery in retryable}
    for delivery in store.pending_deliveries():
        if delivery.id in processed:
            continue  # 本轮重试已返回该投递的结果（含进入待对账的诊断）
        if delivery.status == "upload_pending":
            stage, attempt = "封面上传", delivery.upload_attempt_id or ""
        else:
            stage, attempt = "草稿提交", delivery.draft_attempt_id or ""
        results.append(
            DailyResult(
                "needs_reconciliation",
                f"投递 {delivery.id} 的{stage}结果待人工核对"
                f"（尝试 ID：{attempt}）；核对前不自动重发",
                _delivery_out_dir(store, delivery),
                delivery_id=delivery.id,
                delivery_stage=stage,
                attempt_id=attempt,
            )
        )
    return results


def _checked_resolution(media_id: str | None, confirmed_absent: bool, attempt_id: str) -> None:
    if (not media_id and not confirmed_absent) or (
        media_id is not None and (confirmed_absent or not media_id.strip())
    ):
        raise ValueError("必须提供 media_id，或明确确认远端不存在")
    if not attempt_id.strip():
        raise ValueError("必须提供待核对的尝试 ID")


def resolve_delivery_upload(
    workspace: Path,
    delivery_id: str,
    attempt_id: str,
    media_id: str | None,
    *,
    confirmed_absent: bool = False,
) -> Delivery:
    """人工核对永久素材后经锁边界记录；尝试 ID 必须匹配当前待对账记录。"""
    _checked_resolution(media_id, confirmed_absent, attempt_id)
    store = SqliteState(workspace)
    return LockedDelivery(store).reconcile_upload(
        delivery_id, attempt_id, media_id, confirmed_absent=confirmed_absent
    )


def resolve_delivery_draft(
    workspace: Path,
    delivery_id: str,
    attempt_id: str,
    media_id: str | None,
    *,
    confirmed_absent: bool = False,
) -> Delivery:
    """人工核对草稿后经锁边界记录；确认存在时在同一事务核销任务与选题。"""
    _checked_resolution(media_id, confirmed_absent, attempt_id)
    store = SqliteState(workspace)
    return LockedDelivery(store).reconcile_draft(
        delivery_id, attempt_id, media_id, confirmed_absent=confirmed_absent
    )
