"""每日任务：选题 → 写作与自评 → 等待人工审稿。

可重复执行（计划任务会每小时重跑），按这几条保证不重复、不丢活：
- 工作区独占锁：由操作系统在进程退出时释放，不按文件年龄抢锁。
- 检查点：每生成一版、每评审一次、每完成一步都写入 out/<日期>/state.json；重跑从断点继续。
- 每天独立领取一个选题，上一天待审或待存草稿不阻塞新稿。
- 人工明确批准后的稿件，才允许生成封面和存入草稿箱。
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from inkloop.core.article import (
    DIGEST_MAX,
    PHRASE_MAX,
    TITLE_MAX,
    Article,
    ArticleError,
    render_html,
    write_and_refine,
)
from inkloop.core.cover import CoverError, is_valid_jpeg, make_cover
from inkloop.ports import DefiniteWriteFailure, Judge, Publisher, Writer

log = logging.getLogger(__name__)

TOPIC_LINE = re.compile(r"^- \[ \]\s*(.+)$")
CLAIM = re.compile(r"\s*<!-- inkloop:([0-9]{4}-[0-9]{2}-[0-9]{2}) -->$")
IP_NOT_LISTED = 40164


class Busy(RuntimeError):
    """另一个 daily 正在运行。"""


class PublicationUncertain(RuntimeError):
    """远端写入结果未知；等待对账，绝不自动重复提交。"""


@contextmanager
def workspace_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if handle.seek(0, 2) == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if sys.platform == "win32":
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Busy(f"另一个任务正在运行（锁文件 {path}）") from None
        try:
            yield
        finally:
            handle.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def topic_place(text: str) -> str:
    return re.split(r"[｜|:：，,（(]", text, maxsplit=1)[0].strip()


def next_topic(topics_file: Path) -> str | None:
    if not topics_file.is_file():
        return None
    for line in topics_file.read_text(encoding="utf-8").splitlines():
        m = TOPIC_LINE.match(line.strip())
        if m and not CLAIM.search(m.group(1)):
            return m.group(1).strip()
    return None


def claim_topic(topics_file: Path, day: str) -> str | None:
    """以日期作为本地任务 ID 占用一行；崩溃后可按标记恢复同一选题。"""
    if not topics_file.is_file():
        return None
    lines = topics_file.read_text(encoding="utf-8").splitlines()
    marker = f"<!-- inkloop:{day} -->"
    for line in lines:
        if marker in line:
            match = TOPIC_LINE.match(line.strip())
            if match:
                return CLAIM.sub("", match.group(1)).strip()
    for i, line in enumerate(lines):
        match = TOPIC_LINE.match(line.strip())
        if match and not CLAIM.search(match.group(1)):
            topic = match.group(1).strip()
            lines[i] = f"{line} {marker}"
            _atomic_write(topics_file, "\n".join(lines) + "\n")
            return topic
    return None


def mark_claimed_topic_done(topics_file: Path, day: str, note: str) -> bool:
    """只核销本任务拥有的选题；同名行和核销后崩溃都不会误勾。"""
    if not topics_file.is_file():
        return False
    lines = topics_file.read_text(encoding="utf-8").splitlines()
    marker = f"<!-- inkloop:{day} -->"
    for i, line in enumerate(lines):
        if marker not in line:
            continue
        if line.strip().startswith("- [x]"):
            return True
        if not TOPIC_LINE.match(line.strip()):
            return False
        lines[i] = line.replace("- [ ]", "- [x]", 1) + f"  <!-- {note} -->"
        _atomic_write(topics_file, "\n".join(lines) + "\n")
        return True
    return False


def mark_topic_done(topics_file: Path, text: str, note: str) -> bool:
    """按选题文本核销（不靠行号，期间用户调整顺序也不会勾错）。已核销或找不到返回 False。"""
    if not topics_file.is_file():
        return False
    lines = topics_file.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        m = TOPIC_LINE.match(line.strip())
        if m and m.group(1).strip() == text:
            lines[i] = line.replace("- [ ]", "- [x]", 1) + f"  <!-- {note} -->"
            _atomic_write(topics_file, "\n".join(lines) + "\n")
            return True
    return False


def load_style_guide(style_dir: Path) -> str:
    """取版本号最高的 style_guide.v{N}.md。"""
    best: tuple[int, Path] | None = None
    for p in style_dir.glob("style_guide.v*.md"):
        m = re.fullmatch(r"style_guide\.v(\d+)\.md", p.name)
        if m and (best is None or int(m.group(1)) > best[0]):
            best = (int(m.group(1)), p)
    return best[1].read_text(encoding="utf-8") if best else ""


class State:
    """一个任务的检查点：out/<日期>/state.json。"""

    def __init__(self, day_dir: Path) -> None:
        self.dir = day_dir
        self.path = day_dir / "state.json"
        data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}
        if not isinstance(data, dict):
            raise ValueError("检查点必须是 JSON 对象")  # noqa: TRY004 - 无效检查点按值错误统一隔离
        self.data: dict[str, Any] = data

    def get(self, key: str) -> Any:
        return self.data.get(key)

    def update(self, values: dict[str, Any]) -> None:
        self.data.update(values)
        self.dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(self.path, json.dumps(self.data, ensure_ascii=False, indent=2))

    def set(self, key: str, value: Any) -> None:
        self.update({key: value})

    @property
    def finished(self) -> bool:
        return bool(self.get("draft_media_id")) and bool(self.get("topic_marked"))


_DATE_DIR = re.compile(r"\d{4}-\d{2}-\d{2}")


def _states(out_dir: Path, failures: list[DailyResult] | None = None) -> list[State]:
    if not out_dir.is_dir():
        return []
    dated = (p for p in out_dir.iterdir() if p.is_dir() and _DATE_DIR.fullmatch(p.name))
    states = []
    for path in sorted(dated):
        try:
            states.append(State(path))
        except (OSError, ValueError, UnicodeError) as e:
            log.error(  # noqa: TRY400 - 异常详情可能包含检查点内容
                "检查点无法读取：%s（异常类型：%s）", path.name, type(e).__name__
            )
            if failures is not None:
                failures.append(
                    DailyResult("failed", "检查点无法读取，请人工核对 state.json", path)
                )
    return states


def _restore_orphan_claims(workspace: Path, today: str, failures: list[DailyResult]) -> None:
    """恢复已标记领取、却在写检查点前退出的旧任务。"""
    topics_file = workspace / "topics.md"
    if not topics_file.is_file():
        return
    for line in topics_file.read_text(encoding="utf-8").splitlines():
        match = TOPIC_LINE.match(line.strip())
        claim = CLAIM.search(match.group(1)) if match else None
        if match and claim and claim.group(1) < today:
            path = workspace / "out" / claim.group(1) / "state.json"
            if not path.exists():
                try:
                    State(path.parent).set("topic", CLAIM.sub("", match.group(1)).strip())
                except (OSError, ValueError, UnicodeError) as e:
                    log.error(  # noqa: TRY400 - 异常详情可能包含个人数据
                        "恢复旧领取失败：%s（异常类型：%s）", path.parent.name, type(e).__name__
                    )
                    failures.append(
                        DailyResult("failed", "恢复旧领取失败，请检查目录权限", path.parent)
                    )


def find_unfinished(out_dir: Path) -> State | None:
    """最早的一个已领题但未完成的任务（跨日期恢复）。"""
    for st in _states(out_dir):
        if st.get("topic") and not st.finished:
            return st
    return None


def pending_review_count(workspace: Path) -> int:
    """统计已生成、尚未经人工批准的稿件。"""
    return sum(
        bool(state.get("article") or state.get("candidate")) and not state.get("review_approved")
        for state in _states(workspace / "out")
    )


@dataclass
class DailyResult:
    status: str  # awaiting_review / already_done / no_topic / busy / failed
    message: str
    out_dir: Path | None = None
    recovery_failures: list[DailyResult] = field(default_factory=list)


def run_daily(
    workspace: Path,
    *,
    writer: Writer,
    judge: Judge,
    timezone: str = "Asia/Shanghai",
    max_rounds: int = 2,
    min_gain: float = 0.2,
    max_pending_review: int = 3,
    now: datetime | None = None,
) -> DailyResult:
    out_dir = workspace / "out"
    try:
        with workspace_lock(out_dir / ".daily.lock"):
            today = (now or datetime.now(ZoneInfo(timezone))).strftime("%Y-%m-%d")

            # 先恢复更早日期未完成的任务，避免它们永久停在断点上。
            # 恢复结果不决定今天的主状态，但失败要带回去供 CLI 告警。
            recovery_failures: list[DailyResult] = []
            _restore_orphan_claims(workspace, today, recovery_failures)
            for older in _states(out_dir, recovery_failures):
                if older.dir.name >= today:
                    continue
                if older.get("topic") and not older.finished:
                    exception_type: str | None = None
                    try:
                        older_result = _run(
                            workspace,
                            writer=writer,
                            judge=judge,
                            today=older.dir.name,
                            max_rounds=max_rounds,
                            min_gain=min_gain,
                            max_pending_review=max_pending_review,
                        )
                    except Exception as e:  # noqa: BLE001 - 逐篇隔离，失败不阻断今日任务
                        exception_type = type(e).__name__
                        older_result = DailyResult(
                            "failed", f"恢复旧稿失败：{exception_type}", older.dir
                        )
                    if exception_type is not None:
                        log.error(
                            "恢复旧稿失败：%s（异常类型：%s）",
                            older.dir.name,
                            exception_type,
                        )
                    if older_result.status == "failed":
                        recovery_failures.append(older_result)
                        if exception_type is None:
                            log.error("恢复旧稿失败：%s", older.dir.name)

            today_result = _run(
                workspace,
                writer=writer,
                judge=judge,
                today=today,
                max_rounds=max_rounds,
                min_gain=min_gain,
                max_pending_review=max_pending_review,
            )
            today_result.recovery_failures = recovery_failures
            return today_result
    except Busy as e:
        return DailyResult("busy", str(e))


def _run(
    workspace: Path,
    *,
    writer: Writer,
    judge: Judge,
    today: str,
    max_rounds: int,
    min_gain: float,
    max_pending_review: int,
) -> DailyResult:
    out_dir = workspace / "out"
    topics_file = workspace / "topics.md"

    # 每日写作独立于旧稿的人审和投递状态；同一天的检查点优先恢复。
    state = State(out_dir / today)
    article_file = state.dir / "article.md"
    if state.get("review_approved") or state.get("article"):
        article_data = (
            state.get("approved_article") or state.get("article")
            if state.get("review_approved")
            else state.get("article")
        )
        if article_data and not article_file.exists():
            _atomic_write(article_file, Article.from_dict(article_data).to_text())

        approved = bool(state.get("review_approved"))
        status = "already_done" if approved else "awaiting_review"
        message = f"{today} 的稿件已审定" if approved else f"{today} 的稿件已生成，等待人工审稿"
        return DailyResult(status, message, state.dir)
    if not state.get("topic"):
        pending = pending_review_count(workspace)
        if pending >= max_pending_review:
            return DailyResult("review_backlog", f"待审稿已有 {pending} 篇，暂停领取新选题")
        topic = claim_topic(topics_file, today)
        if topic is None:
            return DailyResult("no_topic", f"{topics_file} 里没有待写选题（格式：- [ ] 选题）")
        state.set("topic", topic)
    topic = str(state.get("topic"))
    log.info("选题：%s（%s）", topic, state.dir.name)

    # 2. 写作与自评（每一步都落检查点）
    if not state.get("article"):
        draft = write_and_refine(
            writer,
            judge,
            topic,
            load_style_guide(workspace / "style"),
            max_rounds=max_rounds,
            min_gain=min_gain,
            checkpoint=state.data,
            on_progress=state.update,
        )
        if not draft.reviewed:
            if state.get("phase") == "complete" and state.get("candidate"):
                if not article_file.exists():
                    _atomic_write(article_file, draft.article.to_text())
                return DailyResult(
                    "failed", "自动稿未达到交付边界；可人工修订 article.md 后显式批准", state.dir
                )
            return DailyResult("failed", "评审未完成，稿件已保存，下次重跑只补评审", state.dir)
        state.update({"article": draft.article.to_dict(), "score": draft.score})
        log.info("待审稿：《%s》 均分 %.2f", draft.article.title, draft.score)
    article = Article.from_dict(state.get("article"))
    _atomic_write(state.dir / "article.md", article.to_text())
    return DailyResult("awaiting_review", f"待人工审稿：《{article.title}》", state.dir)


def _checked_day(day: str) -> str:
    if not _DATE_DIR.fullmatch(day):
        raise ArticleError("任务日期格式应为 YYYY-MM-DD")
    return day


def _checked_article(article: Article) -> Article:
    if not article.title.strip() or len(article.title) > TITLE_MAX:
        raise ArticleError("审定标题不能为空且不得超过公众号上限")
    if not article.cover_phrase.strip() or len(article.cover_phrase) > PHRASE_MAX:
        raise ArticleError("封面短语不能为空且不得超过上限")
    if not article.digest.strip() or len(article.digest) > DIGEST_MAX:
        raise ArticleError("摘要不能为空且不得超过上限")
    if not article.body.strip():
        raise ArticleError("审定正文不能为空")
    return article


def approve_review(workspace: Path, day: str, reviewed_article: Article) -> None:
    """仅由人工审稿入口调用；保留初稿，另存审定稿供后续排版与投递。"""
    day = _checked_day(day)
    article = _checked_article(reviewed_article)
    with workspace_lock(workspace / "out" / ".daily.lock"):
        state = State(workspace / "out" / day)
        if not state.get("article") and not state.get("candidate"):
            raise ArticleError("该日期没有待审稿件")
        previous = state.get("approved_article")
        if previous != article.to_dict() and (
            state.get("thumb_media_id")
            or state.get("upload_pending")
            or state.get("draft_pending")
            or state.get("draft_media_id")
        ):
            raise ArticleError("封面或草稿已提交，不能原地替换审定稿")
        state.update(
            {
                "article": state.get("article") or state.get("candidate"),
                "approved_article": article.to_dict(),
                "review_approved": True,
            }
        )
        _atomic_write(state.dir / "article.md", article.to_text())


def publish_approved(
    workspace: Path, day: str, publisher: Publisher | None, *, author: str = ""
) -> DailyResult:
    """人审通过后进入排版与微信草稿阶段；不从模型得分推断批准。"""
    day = _checked_day(day)
    out_dir = workspace / "out"
    try:
        with workspace_lock(out_dir / ".daily.lock"):
            state = State(out_dir / day)
            approved = state.get("approved_article")
            if not state.get("review_approved") or not isinstance(approved, dict):
                return DailyResult("failed", "稿件尚未经过人工批准，不得存入草稿箱", state.dir)
            article = _checked_article(Article.from_dict(approved))
            content = render_html(article)  # 后续排版器接在这里、微信提交之前
            _atomic_write(state.dir / "article.html", content)
            failure = _cover_and_publish(
                state,
                publisher,
                article,
                content=content,
                topic=str(state.get("topic")),
                author=author,
            )
            if failure is not None:
                return failure
            if not state.get("topic_marked"):
                topics_file = workspace / "topics.md"
                if not mark_claimed_topic_done(topics_file, day, f"{day} 已存草稿"):
                    return DailyResult(
                        "failed", "草稿已存入，但选题核销失败；请检查选题文件", state.dir
                    )
                state.update({"topic_marked": True, "last_error": None})
            return DailyResult("done", f"已存入草稿箱：《{article.title}》", state.dir)
    except Busy as e:
        return DailyResult("busy", str(e))


def retry_approved(
    workspace: Path, publisher: Publisher | None, *, author: str = ""
) -> list[DailyResult]:
    """重试所有已批准但尚未完成的草稿；单篇失败不阻断其他稿件。"""
    results: list[DailyResult] = []
    for state in _states(workspace / "out", results):
        if not (state.get("review_approved") and not state.finished):
            continue
        day = state.dir.name
        try:
            results.append(publish_approved(workspace, day, publisher, author=author))
        except Exception as e:  # noqa: BLE001 - 逐篇隔离，返回安全失败结果供 CLI 告警
            log.warning("重试 %s 草稿失败", day)
            log.debug("失败类型：%s", type(e).__name__)
            results.append(DailyResult("failed", f"重试 {day} 草稿失败", state.dir))
    return results


def resolve_upload(
    workspace: Path,
    day: str,
    media_id: str | None,
    attempt_id: str,
    *,
    confirmed_absent: bool = False,
) -> None:
    """人工核对永久素材后记录 ID，或确认远端不存在后允许重试。"""
    day = _checked_day(day)
    if (not media_id and not confirmed_absent) or (
        media_id is not None and (confirmed_absent or not media_id.strip())
    ):
        raise ArticleError("必须提供素材 media_id，或明确确认远端不存在")
    with workspace_lock(workspace / "out" / ".daily.lock"):
        state = State(workspace / "out" / day)
        if not state.get("review_approved") or not state.get("upload_pending"):
            raise ArticleError("该任务没有待核对的封面上传")
        if not attempt_id or attempt_id != state.data.get("upload_attempt_id", "legacy"):
            raise ArticleError("封面上传尝试 ID 与当前待核对记录不一致")
        state.update(
            {"thumb_media_id": media_id, "upload_pending": False, "upload_attempt_id": None}
        )


def resolve_draft(
    workspace: Path,
    day: str,
    media_id: str | None,
    attempt_id: str,
    *,
    confirmed_absent: bool = False,
) -> None:
    """人工核对草稿后记录 ID，或确认远端不存在后允许重试。"""
    day = _checked_day(day)
    if (not media_id and not confirmed_absent) or (
        media_id is not None and (confirmed_absent or not media_id.strip())
    ):
        raise ArticleError("必须提供草稿 media_id，或明确确认远端不存在")
    with workspace_lock(workspace / "out" / ".daily.lock"):
        state = State(workspace / "out" / day)
        if not state.get("review_approved") or not state.get("draft_pending"):
            raise ArticleError("该任务没有待核对的草稿提交")
        if not attempt_id or attempt_id != state.data.get("draft_attempt_id", "legacy"):
            raise ArticleError("草稿提交尝试 ID 与当前待核对记录不一致")
        state.update({"draft_media_id": media_id, "draft_pending": False, "draft_attempt_id": None})


def _cover_and_publish(
    state: State,
    publisher: Publisher | None,
    article: Article,
    *,
    content: str,
    topic: str,
    author: str,
) -> DailyResult | None:
    """返回 None 表示草稿已在草稿箱；否则返回失败结果（产物已留在本地）。"""
    if state.get("draft_media_id"):
        return None
    cover = state.dir / "cover.jpg"
    if state.get("cover_phrase") != article.cover_phrase or not is_valid_jpeg(cover):
        try:
            make_cover(article.cover_phrase, topic_place(topic), cover)
        except CoverError as e:
            state.set("last_error", str(e))
            return DailyResult("failed", f"封面生成失败：{e}", state.dir)
        state.set("cover_phrase", article.cover_phrase)
    if publisher is None:
        return DailyResult("failed", "未配置公众号密钥，文章和封面已存在本地", state.dir)
    try:
        _publish(state, publisher, article, content=content, cover=cover, author=author)
    except Exception as e:  # noqa: BLE001 - 任何失败都落地本地产物与安全诊断
        error = (
            f"公众号接口错误码 {e.error_code}"
            if isinstance(e, DefiniteWriteFailure)
            else f"{type(e).__name__}（详情请查看服务端记录）"
        )
        state.set("last_error", error)
        if isinstance(e, DefiniteWriteFailure) and e.error_code == IP_NOT_LISTED:
            status = "ip_unlisted"
        elif state.get("upload_pending") or state.get("draft_pending"):
            status = "needs_reconciliation"
        else:
            status = "failed"
        pending_id = state.get("upload_attempt_id") or state.get("draft_attempt_id")
        attempt = (
            f"；待核对尝试 ID：{pending_id or 'legacy'}" if status == "needs_reconciliation" else ""
        )
        return DailyResult(
            status, f"存草稿失败：{error}{attempt}。文章与封面在 {state.dir}", state.dir
        )
    return None


def _publish(
    state: State, publisher: Publisher, article: Article, *, content: str, cover: Path, author: str
) -> None:
    if not state.get("thumb_media_id"):
        if state.get("upload_pending"):
            raise PublicationUncertain("封面上传结果未知，请先核对永久素材，避免重复上传")
        state.update({"upload_pending": True, "upload_attempt_id": uuid4().hex})
        try:
            image_id = publisher.upload_image(cover)
        except DefiniteWriteFailure:
            state.update({"upload_pending": False, "upload_attempt_id": None})
            raise
        state.update(
            {"thumb_media_id": image_id, "upload_pending": False, "upload_attempt_id": None}
        )
    if state.get("draft_pending"):
        # 上次提交结果未知（超时或进程退出）：先对账，查不到才重新提交
        found = publisher.find_draft(article.title, str(state.get("thumb_media_id")))
        if found:
            log.info("草稿箱里已有这篇，补记 media_id")
            state.update(
                {"draft_media_id": found, "draft_pending": False, "draft_attempt_id": None}
            )
            return
        raise PublicationUncertain("草稿提交结果未知，自动对账未找到，需确认后再重试")
    state.update({"draft_pending": True, "draft_attempt_id": uuid4().hex})
    try:
        media_id = publisher.add_draft(
            {
                "title": article.title,
                "author": author,
                "digest": article.digest,
                "content": content,
                "thumb_media_id": state.get("thumb_media_id"),
                "need_open_comment": 0,
                "only_fans_can_comment": 0,
            }
        )
    except DefiniteWriteFailure:
        state.update({"draft_pending": False, "draft_attempt_id": None})
        raise
    state.update({"draft_media_id": media_id, "draft_pending": False, "draft_attempt_id": None})
