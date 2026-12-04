from typing import Any

import pytest

from inkloop.core.article import DIMENSIONS, ArticleError, parse_article, write_and_refine
from inkloop.ports import LLMError


def _raw(body: str, reference: str = "- 2024年德宏州统计公报") -> str:
    return f"【标题】为什么爱吃苦？\n【正文】\n{body}\n【参考来源】\n{reference}"


class _Writer:
    def __init__(self, articles: list[str]) -> None:
        self.articles = iter(articles)

    def generate(self, _prompt: str) -> str:
        return next(self.articles)


class _Judge:
    def __init__(self, scores: list[int]) -> None:
        self.scores = iter(scores)

    def judge(self, _system: str, _user: str) -> dict[str, Any]:
        return {"scores": dict.fromkeys(DIMENSIONS, next(self.scores)), "must_fix": []}


def test_reference_starting_with_year_is_preserved() -> None:
    assert parse_article(_raw("正文" * 500)).references == ["2024年德宏州统计公报"]


def test_high_scoring_short_article_cannot_replace_eligible_article() -> None:
    short, eligible = "短" * 600, "合格" * 700
    draft = write_and_refine(
        _Writer([_raw(short), _raw(eligible)]),
        _Judge([5, 4]),
        "选题",
        "",
        max_rounds=1,
    )
    assert draft.reviewed
    assert draft.article.body == eligible
    assert draft.score == 4


def test_all_out_of_bounds_articles_are_not_deliverable() -> None:
    draft = write_and_refine(_Writer([_raw("短" * 600)]), _Judge([5]), "选题", "", max_rounds=0)
    assert not draft.reviewed


def test_exception_text_does_not_leak_in_judge_path(caplog: Any) -> None:
    class _TokenJudge:
        def judge(self, _system: str, _user: str) -> dict[str, Any]:
            raise LLMError("SENSITIVE_TOKEN_123")

    draft = write_and_refine(
        _Writer([_raw("正文" * 500)]),
        _TokenJudge(),
        "选题",
        "",
        max_rounds=0,
    )
    assert not draft.reviewed
    assert "SENSITIVE_TOKEN_123" not in caplog.text
    assert "SENSITIVE_TOKEN_123" not in draft.article.to_text()


def test_sensitive_exception_not_leaked_on_generation_failure(
    caplog: Any,
) -> None:
    class _TokenWriter:
        def generate(self, _prompt: str) -> str:
            raise LLMError("SENSITIVE_TOKEN_123")

    with pytest.raises(ArticleError) as exc_info:
        write_and_refine(
            _TokenWriter(),
            _Judge([5]),
            "选题",
            "",
            max_rounds=0,
        )
    assert "SENSITIVE_TOKEN_123" not in str(exc_info.value)
    assert "SENSITIVE_TOKEN_123" not in caplog.text
