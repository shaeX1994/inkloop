"""文章：写作提示词、解析、自评改写循环、渲染成公众号 HTML。"""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any, TypedDict

from inkloop.ports import Judge, LLMError, Writer

log = logging.getLogger(__name__)

TITLE_MAX = 32  # 公众号标题上限（字）
DIGEST_MAX = 120  # 摘要上限留余量（接口上限 128）
PHRASE_MAX = 10
BODY_MIN, BODY_MAX = 900, 2600  # 正文字数硬边界；目标区间写在提示词里

SECTIONS = ("标题", "封面短语", "摘要", "正文", "参考来源")


class ArticleError(ValueError):
    pass


@dataclass
class Article:
    title: str
    cover_phrase: str
    digest: str
    body: str  # Markdown 子集：段落、## 小标题
    references: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Article:
        return cls(**d)

    def to_text(self) -> str:
        refs = "\n".join(f"- {r}" for r in self.references)
        return (
            f"【标题】{self.title}\n【封面短语】{self.cover_phrase}\n【摘要】{self.digest}\n"
            f"【正文】\n{self.body}\n【参考来源】\n{refs}\n"
        )


def checked_article(article: Article) -> Article:
    """校验人工审定稿与公众号草稿的共同内容边界。"""
    if not article.title.strip() or len(article.title) > TITLE_MAX:
        raise ArticleError("审定标题不能为空且不得超过公众号上限")
    if not article.cover_phrase.strip() or len(article.cover_phrase) > PHRASE_MAX:
        raise ArticleError("封面短语不能为空且不得超过上限")
    if not article.digest.strip() or len(article.digest) > DIGEST_MAX:
        raise ArticleError("摘要不能为空且不得超过上限")
    if not article.body.strip():
        raise ArticleError("审定正文不能为空")
    return article


def count_chars(text: str) -> int:
    """按公众号读者感知的"字数"：去掉空白和 Markdown 标记后的字符数。"""
    return len(re.sub(r"[\s#*>`-]", "", text))


def parse_article(raw: str) -> Article:
    text = raw.strip().removeprefix("```").removesuffix("```")
    pattern = re.compile(r"【(" + "|".join(SECTIONS) + r")】")
    pieces = pattern.split(text)
    found: dict[str, str] = {}
    for i in range(1, len(pieces) - 1, 2):
        found.setdefault(pieces[i], pieces[i + 1].strip())
    missing = [s for s in ("标题", "正文") if not found.get(s)]
    if missing:
        raise ArticleError(f"模型输出缺少：{'、'.join(missing)}")
    title = found["标题"].splitlines()[0].strip().strip('《》"“”')
    body = found["正文"]
    refs = [
        re.sub(r"^(?:[-*]\s+|\d+[.、]\s*)", "", line.strip())
        for line in found.get("参考来源", "").splitlines()
        if line.strip()
    ]
    digest = found.get("摘要", "").replace("\n", "") or body.split("\n", 1)[0]
    phrase = found.get("封面短语", "").splitlines()[0].strip() if found.get("封面短语") else ""
    return Article(
        title=title[:TITLE_MAX],
        cover_phrase=(phrase or title)[:PHRASE_MAX],
        digest=digest[:DIGEST_MAX],
        body=body,
        references=[r for r in refs if r],
    )


# ---------- 提示词 ----------

FORMAT_SPEC = """严格按以下格式输出，不要输出任何其他内容：
【标题】带钩子的问题式标题，不超过 28 个字
【封面短语】从标题里提炼 4–8 个字的短语，用于封面大字
【摘要】一句话，不超过 60 个字
【正文】
正文。段落之间空一行；可以用 2–4 个以“## ”开头的小标题。
【参考来源】
- 每行一条：文献/地方志/媒体报道名称（能查到的才写）"""


DEFAULT_STYLE = (
    "旅行者+美食爱好者的观察视角；汪曾祺式简淡白描为骨，洪爱珠式温度；用地理对比回答一个“为什么”。"
)


def build_write_prompt(topic: str, style_guide: str) -> str:
    return f"""你是一位中文非虚构美食写作者，为个人公众号写一篇地方饮食文化短文。

## 本篇选题
{topic}

## 风格指南（必须遵守）
{style_guide or DEFAULT_STYLE}

## 本篇硬性要求
- 正文 1300–1800 字。
- 先确定一个读者会好奇的“为什么”问题作为钩子，全篇围绕它展开，用至少一组具体的地理对比作答。
- 作者没有提供本地亲历素材：可以用观察者的笔法，但店名、人物原话、价格等具体“亲历”细节，
  只能写公开资料里能查到的；不确定的说法宁可不写。区分史料记载、民间说法和作者推测。
- 避开风格指南“不要写成这样”里的全部表达。

{FORMAT_SPEC}"""


def build_revise_prompt(article: Article, feedback: dict[str, Any]) -> str:
    return f"""下面是一篇公众号文章初稿和编辑部的审稿意见。请按意见修改，输出完整的新版本。
保持原有选题和优点；只改意见指出的问题；正文控制在 1300–1800 字。

## 审稿意见
{_format_feedback(feedback)}

## 初稿
{article.to_text()}

{FORMAT_SPEC}"""


JUDGE_SYSTEM = """你是一家人文地理类公众号的编辑部，同时担任三个角色：事实核查官、主编、删减编辑。
对文章按以下 7 项各打 1–5 分（整数）：
hook 钩子与立意；geo 地理对比；culture 人文深度；facts 考据可靠；prose 文字（简练、去 AI 味）；
voice 温度与视角（观察者而非科普腔）；pace 节奏与可读性。
事实核查官重点查：可疑或无出处的事实、没有来源的具体亲历细节（店名、原话、价格）。
主编查钩子、结构和立意；删减编辑指出可删的段落，并控制正文在 1300–1800 字。
只输出 JSON：{"scores": {"hook": n, ...}, "must_fix": ["必须修改的问题，具体到句子"],
"suggestions": ["可选的改进"], "cut": ["建议删减的部分"]}"""


def _format_feedback(feedback: dict[str, Any]) -> str:
    lines: list[str] = []
    for key, label in (("must_fix", "必须修改"), ("cut", "建议删减"), ("suggestions", "可选改进")):
        items = feedback.get(key) or []
        if isinstance(items, list) and items:
            lines.append(f"{label}：")
            lines.extend(f"- {x}" for x in items)
    scores = feedback.get("scores")
    if isinstance(scores, dict):
        lines.append("分项得分：" + "，".join(f"{k} {v}" for k, v in scores.items()))
    return "\n".join(lines) or "（无具体意见）"


DIMENSIONS = ("hook", "geo", "culture", "facts", "prose", "voice", "pace")
FEEDBACK_LISTS = ("must_fix", "suggestions", "cut")
SCORE_MIN, SCORE_MAX = 1, 5


def validate_feedback(fb: dict[str, Any]) -> dict[str, Any]:
    """评审结果必须包含全部七项 1–5 的整数分；意见字段是字符串列表。不合格视为评审失败。"""
    scores = fb.get("scores")
    if not isinstance(scores, dict):
        raise LLMError("评审结果缺少 scores")
    clean: dict[str, int] = {}
    for dim in DIMENSIONS:
        v = scores.get(dim)
        if isinstance(v, bool) or not isinstance(v, int) or not SCORE_MIN <= v <= SCORE_MAX:
            raise LLMError(f"评审分项 {dim} 缺失或不是 1–5 的整数")
        clean[dim] = v
    out: dict[str, Any] = {"scores": clean}
    for key in FEEDBACK_LISTS:
        items = fb.get(key, [])
        if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
            raise LLMError(f"评审字段 {key} 不是字符串列表")
        out[key] = items
    return out


def average_score(feedback: dict[str, Any]) -> float:
    scores: dict[str, int] = feedback["scores"]
    return round(float(sum(scores.values())) / len(scores), 2)


@dataclass
class Draft:
    article: Article
    score: float
    rounds: int
    history: list[dict[str, Any]]
    reviewed: bool = True  # False：一次有效评审都没拿到，不能当作定稿


class Checkpoint(TypedDict, total=False):
    """写作检查点的共享结构；生产者（write_and_refine）与消费者（存储层）一致。

    渐进填充，故 total=False；JSON 读取边界负责类型收窄，内部不重复校验。
    """

    candidate: dict[str, Any]
    best: dict[str, Any]
    score: float
    round: int
    round_limit: int
    phase: str
    feedback: dict[str, Any]
    review_history: list[dict[str, Any]]


Progress = Callable[[Checkpoint], None]


def write_and_refine(
    writer: Writer,
    judge: Judge,
    topic: str,
    style_guide: str,
    *,
    max_rounds: int = 2,
    pass_score: float = 4.0,
    min_gain: float = 0.2,
    start: Article | None = None,
    checkpoint: Checkpoint | None = None,
    on_progress: Progress | None = None,
) -> Draft:
    """写初稿 → 评审 → 按意见改写，直到达标、提升停滞或用完轮数。返回得分最高的一版。

    每生成一版、每评审一次都通过 on_progress 报告，调用方据此落检查点；
    checkpoint 记录待评候选、已评最佳稿、轮次和下一步；恢复时不重做已完成的步骤。
    """
    report = on_progress or (lambda _: None)
    saved = checkpoint or {}
    article = Article.from_dict(saved["candidate"]) if saved.get("candidate") else start
    if article is None:
        article = _generate(writer, build_write_prompt(topic, style_guide))
        report(
            {
                "candidate": article.to_dict(),
                "round": 0,
                "phase": "judge",
                "round_limit": max_rounds,
            }
        )
    best = (
        (float(saved["score"]), Article.from_dict(saved["best"]))
        if saved.get("best") and saved.get("score") is not None
        else None
    )
    history: list[dict[str, Any]] = list(saved.get("review_history") or [])
    rnd = int(saved.get("round", 0))
    limit = int(saved.get("round_limit", max_rounds))
    phase = str(saved.get("phase", "judge"))
    while True:
        if phase == "complete":
            break
        if phase == "revise":
            feedback = saved.get("feedback")
            if not isinstance(feedback, dict):
                raise ArticleError("检查点缺少改稿意见")
            article = _generate(writer, build_revise_prompt(article, feedback))
            rnd += 1
            report({"candidate": article.to_dict(), "round": rnd, "phase": "judge"})
            phase = "judge"
        try:
            fb = validate_feedback(judge.judge(JUDGE_SYSTEM, article.to_text()))
        except Exception as e:  # noqa: BLE001 - 评审失败要记录并让调用方决定是否重试，不能静默当作通过
            log.warning("评审失败：%s", type(e).__name__)
            return Draft(
                best[1] if best else article, best[0] if best else 0.0, rnd, history, reviewed=False
            )
        score = average_score(fb)
        chars = count_chars(article.body)
        history.append({"round": rnd, "score": score, "chars": chars, "feedback": fb})
        log.info("第 %d 版：均分 %.2f，正文 %d 字", rnd, score, chars)
        prev_best = best[0] if best else None
        if BODY_MIN <= chars <= BODY_MAX and (best is None or score > best[0]):
            best = (score, article)
        stop = (
            (score >= pass_score and not fb["must_fix"] and BODY_MIN <= chars <= BODY_MAX)
            or (prev_best is not None and score - prev_best < min_gain)
            or rnd >= limit
        )
        progress: Checkpoint = {
            "review_history": history,
            "round": rnd,
            "phase": "complete" if stop else "revise",
            "feedback": fb,
        }
        if best is not None:
            progress.update({"best": best[1].to_dict(), "score": best[0]})
        report(progress)
        if stop:
            break
        saved = progress
        phase = "revise"
    if best is None:
        return Draft(article, 0.0, len(history), history, reviewed=False)
    return Draft(best[1], best[0], len(history), history)


def _generate(writer: Writer, prompt: str) -> Article:
    for _ in range(2):
        try:
            art = parse_article(writer.generate(prompt))
        except (ArticleError, LLMError) as e:
            log.warning("生成或解析失败，重试：%s", type(e).__name__)
            continue
        if count_chars(art.body) < BODY_MIN // 2:
            log.warning("正文过短，重试")
            continue
        return art
    raise ArticleError("两次生成都失败")


# ---------- 渲染 ----------

P_STYLE = (
    "margin:0 0 1.2em;line-height:1.9;font-size:16px;color:#333;"
    "letter-spacing:0.5px;text-align:justify;"
)
H_STYLE = "margin:1.8em 0 0.8em;font-size:17px;font-weight:bold;color:#7a4b2a;"
REF_STYLE = "margin:0 0 0.4em;font-size:13px;line-height:1.7;color:#888;"


def _inline(text: str) -> str:
    escaped = html.escape(text, quote=False)
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)


def render_html(article: Article) -> str:
    out: list[str] = []
    for raw in re.split(r"\n\s*\n", article.body.strip()):
        block = raw.strip()
        if not block:
            continue
        if block.startswith("#"):
            heading, _, block = block.partition("\n")
            out.append(f'<h3 style="{H_STYLE}">{_inline(heading.lstrip("#").strip())}</h3>')
            block = block.strip()
        if block:
            text = "<br/>".join(_inline(x.strip()) for x in block.splitlines())
            out.append(f'<p style="{P_STYLE}">{text}</p>')
    if article.references:
        out.append(f'<p style="{REF_STYLE}margin-top:2.5em;">参考来源</p>')
        out.extend(f'<p style="{REF_STYLE}">{_inline(r)}</p>' for r in article.references)
    return "\n".join(out)
