"""每日任务：选题 → 写作与自评 → 封面 → 存入公众号草稿箱。

可重复执行（计划任务会每小时重跑）：每一步完成后写检查点，下一次从断点继续；
今天的草稿已存入时直接退出，不重复写稿、不重复建草稿。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from inkloop.core.article import Article, render_html, write_and_refine
from inkloop.core.cover import make_cover
from inkloop.ports import Judge, Publisher, Writer

log = logging.getLogger(__name__)

TOPIC_LINE = re.compile(r"^- \[ \]\s*(.+)$")


@dataclass
class Topic:
    line_no: int
    text: str

    @property
    def place(self) -> str:
        return re.split(r"[｜|:：，,（(]", self.text, maxsplit=1)[0].strip()


def next_topic(topics_file: Path) -> Topic | None:
    if not topics_file.is_file():
        return None
    for i, line in enumerate(topics_file.read_text(encoding="utf-8").splitlines()):
        m = TOPIC_LINE.match(line.strip())
        if m:
            return Topic(i, m.group(1).strip())
    return None


def mark_topic_done(topics_file: Path, topic: Topic, note: str) -> None:
    lines = topics_file.read_text(encoding="utf-8").splitlines()
    if topic.line_no < len(lines) and lines[topic.line_no].strip().startswith("- [ ]"):
        lines[topic.line_no] = (
            lines[topic.line_no].replace("- [ ]", "- [x]", 1) + f"  <!-- {note} -->"
        )
        topics_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_style_guide(style_dir: Path) -> str:
    """取版本号最高的 style_guide.v{N}.md。"""
    best: tuple[int, Path] | None = None
    for p in style_dir.glob("style_guide.v*.md"):
        m = re.fullmatch(r"style_guide\.v(\d+)\.md", p.name)
        if m and (best is None or int(m.group(1)) > best[0]):
            best = (int(m.group(1)), p)
    return best[1].read_text(encoding="utf-8") if best else ""


class State:
    """当天的检查点，存在 workspace/out/<日期>/state.json。"""

    def __init__(self, day_dir: Path) -> None:
        self.dir = day_dir
        self.path = day_dir / "state.json"
        self.data: dict[str, Any] = (
            json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {}
        )

    def get(self, key: str) -> Any:
        return self.data.get(key)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)


@dataclass
class DailyResult:
    status: str  # done / already_done / no_topic / failed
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
    today = (now or datetime.now(ZoneInfo(timezone))).strftime("%Y-%m-%d")
    state = State(workspace / "out" / today)
    if state.get("draft_media_id"):
        return DailyResult("already_done", f"{today} 的草稿已存入，跳过", state.dir)

    # 1. 选题（当天锁定，重跑不换题）
    topic_text = state.get("topic")
    topics_file = workspace / "topics.md"
    topic = next_topic(topics_file)
    if not topic_text:
        if topic is None:
            return DailyResult("no_topic", f"{topics_file} 里没有待写选题（格式：- [ ] 选题）")
        topic_text = topic.text
        state.set("topic", topic_text)
    place = Topic(0, topic_text).place
    log.info("今日选题：%s", topic_text)

    # 2. 写作与自评
    if not state.get("article"):
        draft = write_and_refine(
            writer,
            judge,
            topic_text,
            load_style_guide(workspace / "style"),
            max_rounds=max_rounds,
            min_gain=min_gain,
        )
        state.set("review_history", draft.history)
        state.set("score", draft.score)
        state.set("article", draft.article.to_dict())
        log.info(
            "定稿：《%s》 均分 %.2f，共评审 %d 轮", draft.article.title, draft.score, draft.rounds
        )
    article = Article.from_dict(state.get("article"))
    content = render_html(article)
    (state.dir / "article.md").write_text(article.to_text(), encoding="utf-8")
    (state.dir / "article.html").write_text(content, encoding="utf-8")

    # 3. 封面
    cover = state.dir / "cover.jpg"
    if not cover.is_file():
        make_cover(article.cover_phrase, place, cover)
        log.info("封面已生成：%s", cover)

    # 4. 存入草稿箱
    if publisher is None:
        return DailyResult("failed", "未配置公众号密钥，文章和封面已存在本地", state.dir)
    try:
        if not state.get("thumb_media_id"):
            state.set("thumb_media_id", publisher.upload_image(cover))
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
    except Exception as e:  # noqa: BLE001 - 任何失败都要落地本地产物与错误，等下次重跑或人工粘贴
        state.set("last_error", str(e))
        return DailyResult("failed", f"存草稿失败：{e}。文章与封面在 {state.dir}", state.dir)
    state.set("draft_media_id", media_id)
    state.set("last_error", None)
    if topic is not None and topic.text == topic_text:
        mark_topic_done(topics_file, topic, f"{today} 已存草稿")
    return DailyResult("done", f"已存入草稿箱：《{article.title}》", state.dir)
