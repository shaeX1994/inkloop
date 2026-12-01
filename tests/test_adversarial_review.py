import importlib.util
import json
import sys
from pathlib import Path

import pytest

_path = Path(__file__).resolve().parents[1] / "scripts" / "adversarial_review.py"
_spec = importlib.util.spec_from_file_location("adversarial_review", _path)
assert _spec and _spec.loader
ar = importlib.util.module_from_spec(_spec)
sys.modules["adversarial_review"] = ar  # dataclass 需要模块可被找到
_spec.loader.exec_module(ar)


def _file_diff(path: str, added: int) -> str:
    body = "".join(f"+line {i}\n" for i in range(added))
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{added} @@\n{body}"
    )


def test_filter_diff_drops_lockfiles() -> None:
    diff = _file_diff("uv.lock", 500) + _file_diff("src/a.py", 3)
    out = ar.filter_diff(diff)
    assert "uv.lock" not in out
    assert "src/a.py" in out


def test_diff_stats_ignores_headers() -> None:
    assert ar.diff_stats(_file_diff("a.py", 7) + _file_diff("b.py", 3)) == (10, 2)


@pytest.mark.parametrize(
    ("lines", "files", "expected"),
    [
        (10, 1, ["skeptic"]),
        (49, 2, ["skeptic"]),
        (60, 2, ["skeptic", "architect"]),
        (10, 4, ["skeptic", "architect"]),
        (250, 3, ["skeptic", "architect", "minimalist"]),
        (10, 9, ["skeptic", "architect", "minimalist"]),
    ],
)
def test_select_lenses(lines: int, files: int, expected: list[str]) -> None:
    assert [lens.key for lens in ar.select_lenses(lines, files)] == expected


def test_parse_findings_normalizes_and_ids() -> None:
    text = json.dumps(
        {
            "findings": [
                {
                    "severity": "HIGH",
                    "location": "a.py:1",
                    "description": "boom",
                    "recommendation": "fix",
                },
                {"severity": "weird", "description": "meh"},
                {"severity": "low", "description": ""},
            ]
        }
    )
    fs = ar.parse_findings(text, "skeptic")
    assert [(f.id, f.severity) for f in fs] == [("S1", "high"), ("S2", "medium")]


def test_parse_findings_accepts_code_fence() -> None:
    fs = ar.parse_findings('```json\n{"findings": []}\n```', "architect")
    assert fs == []


def _finding(fid: str, sev: str) -> object:
    return ar.Finding(fid, "skeptic", sev, "x", "d", "r")


def test_verdicts() -> None:
    high, low = _finding("S1", "high"), _finding("S2", "low")
    assert ar.decide_verdict([low], {}, []) == "PASS"
    assert ar.decide_verdict([high], {}, []) == "REJECT"  # 主审未判断 → 保守接受
    rejected = {"S1": ar.Decision("S1", False, "误报")}
    assert ar.decide_verdict([high, low], rejected, []) == "CONTESTED"
    assert ar.decide_verdict([], {}, ["boom"]) == "ERROR"


def test_run_review_end_to_end_with_fake_model() -> None:
    calls: list[str] = []

    def fake_chat(messages: list[dict[str, str]]) -> str:
        system = messages[0]["content"]
        calls.append(system[:6])
        if "主审" in system:
            return json.dumps({"decisions": [{"id": "S1", "accept": True, "reason": "真实问题"}]})
        return json.dumps(
            {
                "findings": [
                    {
                        "severity": "high",
                        "location": "a.py:1",
                        "description": "泄露密钥",
                        "recommendation": "用 SecretStr",
                    }
                ]
            }
        )

    result = ar.run_review("意图", "原则", _file_diff("src/a.py", 5), fake_chat)
    assert result.verdict == "REJECT"
    assert len(calls) == 2  # 1 个审查员 + 1 次主审
    body = ar.render_comment(result, "test-model")
    assert ar.COMMENT_MARKER in body and "REJECT" in body and "泄露密钥" in body


def test_reviewer_failure_is_error() -> None:
    def broken(_: list[dict[str, str]]) -> str:
        raise RuntimeError("down")

    assert ar.run_review("i", "p", _file_diff("a.py", 3), broken).verdict == "ERROR"


def test_empty_diff_passes_without_calls() -> None:
    def never(_: list[dict[str, str]]) -> str:
        raise AssertionError("不应调用模型")

    assert ar.run_review("i", "p", _file_diff("uv.lock", 3), never).verdict == "PASS"


def test_redact() -> None:
    assert ar._redact("key sk-abc123 here", ["sk-abc123"]) == "key *** here"


def test_main_without_key_fails_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for k in (
        "OPENAI_API_KEY",
        "GITHUB_TOKEN",
        "GITHUB_STEP_SUMMARY",
        "GITHUB_REPOSITORY",
        "PR_NUMBER",
    ):
        monkeypatch.delenv(k, raising=False)
    assert ar.main() == 1
    assert "verdict=ERROR" in capsys.readouterr().out
