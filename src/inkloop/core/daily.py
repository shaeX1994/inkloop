"""每日任务：选题 → 写作与自评 → 封面 → 存入公众号草稿箱。

可重复执行（计划任务会每小时重跑），按这几条保证不重复、不丢活：
- 工作区独占锁：同一时间只有一个 daily 在跑（计划任务与手动补跑重叠时，后来者直接退出）。
- 检查点：每生成一版、每评审一次、每完成一步都写入 out/<日期>/state.json；重跑从断点继续。
- 未完成的任务优先恢复，跨过零点也一样；完成之后才领取新选题。
- 建草稿前先记录「提交中」；结果未知时先在草稿箱按标题对账，查不到才重新提交。
- 选题按文本核销（不靠行号），草稿已存但选题未核销时，重跑会补上。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from inkloop.core.article import Article, render_html, write_and_refine
from inkloop.core.cover import CoverError, is_valid_jpeg, make_cover
from inkloop.ports import Judge, Publisher, Writer

log = logging.getLogger(__name__)

TOPIC_LINE = re.compile(r"^- \[ \]\s*(.+)$")
LOCK_STALE_SECONDS = 3 * 3600  # 超过 3 小时的锁视为上次进程异常退出残留


class Busy(RuntimeError):
    """另一个 daily 正在运行。"""


@contextmanager
def workspace_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            age = time.time() - path.stat().st_mtime
            if age < LOCK_STALE_SECONDS:
                raise Busy(f"另一个任务正在运行（锁文件 {path}）") from None
            log.warning("清理残留锁文件（%d 分钟前）", age // 60)
            path.unlink(missing_ok=True)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        try:
            yield
        finally:
            path.unlink(missing_ok=True)
        return
    raise Busy("无法获取锁")  # pragma: no cover - 两次都撞上新建的锁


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
        if m:
            return m.group(1).strip()
    return None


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
        self.data: dict[str, Any] = (
            json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}
        )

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


def find_unfinished(out_dir: Path) -> State | None:
    """最早的一个已领题但未完成的任务（跨日期恢复）。"""
    if not out_dir.is_dir():
        return None
    for d in sorted(p for p in out_dir.iterdir() if p.is_dir()):
        st = State(d)
        if st.get("topic") and not st.finished:
            return st
    return None


@dataclass
class DailyResult:
    status: str  # done / already_done / no_topic / busy / failed
    message: str
    out_dir: Path | None = None


def run_daily(
    workspace: Path,
    *,
    writer: Writer,
    judge: Judge,
    publisher: Publisher | None,
    timezone: str = "Asia/Shanghai",
    author: str = "",
    max_rounds: int = 2,
    min_gain: float = 0.2,
    now: datetime | None = None,
) -> DailyResult:
    out_dir = workspace / "out"
    try:
        with workspace_lock(out_dir / ".daily.lock"):
            return _run(
                workspace,
                writer=writer,
                judge=judge,
                publisher=publisher,
                today=(now or datetime.now(ZoneInfo(timezone))).strftime("%Y-%m-%d"),
                author=author,
                max_rounds=max_rounds,
                min_gain=min_gain,
            )
    except Busy as e:
        return DailyResult("busy", str(e))


def _run(
    workspace: Path,
    *,
    writer: Writer,
    judge: Judge,
    publisher: Publisher | None,
    today: str,
    author: str,
    max_rounds: int,
    min_gain: float,
) -> DailyResult:
    out_dir = workspace / "out"
    topics_file = workspace / "topics.md"

    # 1. 先恢复未完成的任务；没有才看今天是否已完成，再领新题
    state = find_unfinished(out_dir)
    if state is None:
        today_state = State(out_dir / today)
        if today_state.finished:
            return DailyResult("already_done", f"{today} 的草稿已存入，跳过", today_state.dir)
        topic = next_topic(topics_file)
        if topic is None:
            return DailyResult("no_topic", f"{topics_file} 里没有待写选题（格式：- [ ] 选题）")
        state = today_state
        state.set("topic", topic)
    topic = str(state.get("topic"))
    log.info("选题：%s（%s）", topic, state.dir.name)

    # 2. 写作与自评（每一步都落检查点）
    if not state.get("article"):
        resume = state.get("best") or state.get("candidate")
        draft = write_and_refine(
            writer,
            judge,
            topic,
            load_style_guide(workspace / "style"),
            max_rounds=max_rounds,
            min_gain=min_gain,
            start=Article.from_dict(resume) if resume else None,
            on_progress=state.update,
        )
        if not draft.reviewed:
            return DailyResult("failed", "评审未完成，稿件已保存，下次重跑只补评审", state.dir)
        state.update({"article": draft.article.to_dict(), "score": draft.score})
        log.info("定稿：《%s》 均分 %.2f", draft.article.title, draft.score)
    article = Article.from_dict(state.get("article"))
    content = render_html(article)
    _atomic_write(state.dir / "article.md", article.to_text())
    _atomic_write(state.dir / "article.html", content)

    # 3–4. 封面与草稿箱
    failure = _cover_and_publish(
        state, publisher, article, content=content, topic=topic, author=author
    )
    if failure is not None:
        return failure

    # 5. 核销选题（草稿已存但上次没来得及核销时，这里补上）
    if not state.get("topic_marked"):
        if not mark_topic_done(topics_file, topic, f"{state.dir.name} 已存草稿"):
            log.warning("topics.md 里没找到待写的「%s」，可能已被手动处理", topic)
        state.update({"topic_marked": True, "last_error": None})
    return DailyResult("done", f"已存入草稿箱：《{article.title}》", state.dir)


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
    cover = state.dir / "cover.jpg"
    if not is_valid_jpeg(cover):
        try:
            make_cover(article.cover_phrase, topic_place(topic), cover)
        except CoverError as e:
            state.set("last_error", str(e))
            return DailyResult("failed", f"封面生成失败：{e}", state.dir)
    if state.get("draft_media_id"):
        return None
    if publisher is None:
        return DailyResult("failed", "未配置公众号密钥，文章和封面已存在本地", state.dir)
    try:
        _publish(state, publisher, article, content=content, cover=cover, author=author)
    except Exception as e:  # noqa: BLE001 - 任何失败都落地本地产物与错误，等下次重跑或人工粘贴
        state.set("last_error", str(e))
        return DailyResult("failed", f"存草稿失败：{e}。文章与封面在 {state.dir}", state.dir)
    return None


def _publish(
    state: State, publisher: Publisher, article: Article, *, content: str, cover: Path, author: str
) -> None:
    if not state.get("thumb_media_id"):
        state.set("thumb_media_id", publisher.upload_image(cover))
    if state.get("draft_pending"):
        # 上次提交结果未知（超时或进程退出）：先对账，查不到才重新提交
        found = publisher.find_draft(article.title)
        if found:
            log.info("草稿箱里已有这篇，补记 media_id")
            state.update({"draft_media_id": found, "draft_pending": False})
            return
    state.set("draft_pending", True)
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
    state.update({"draft_media_id": media_id, "draft_pending": False})
