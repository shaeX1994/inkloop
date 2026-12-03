"""特权工作流（pull_request_target）的结构约束。

这类工作流带着密钥运行在 base 仓库上下文里。PR 一旦能让其中执行自己的代码、
或改指某个 action 标签，就能拿到密钥。
见 brain/review-learnings/privileged-workflow-trust-boundary.md。
"""

import re
from pathlib import Path

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
_FULL_SHA = re.compile(r"@[0-9a-f]{40}\b")


def _privileged() -> list[Path]:
    return [
        p
        for p in sorted(WORKFLOWS.glob("*.y*ml"))
        if "pull_request_target" in p.read_text(encoding="utf-8")
    ]


def check_privileged_workflow(text: str) -> list[str]:
    uses = re.findall(r"^\s*(?:-\s*)?uses:\s*(\S+)", text, re.MULTILINE)
    problems = [f"action 未固定到完整提交 SHA：{u}" for u in uses if not _FULL_SHA.search(u)]
    for m in re.finditer(r"uses:\s*actions/checkout@\S+.*?(?=\n\s*-\s|\Z)", text, re.DOTALL):
        block = m.group(0)
        if not re.search(r"persist-credentials:\s*false", block):
            problems.append("checkout 未设置 persist-credentials: false")
        if re.search(r"ref:.*pull_request\.head", block):
            problems.append("checkout 检出了 PR head：特权 job 不得检出并执行 PR 代码")
    return problems


def test_there_is_a_privileged_workflow_to_check() -> None:
    assert _privileged(), "未找到 pull_request_target 工作流：检查是否被改名或删除"


@pytest.mark.parametrize("path", _privileged(), ids=lambda p: p.name)
def test_privileged_workflow_constraints(path: Path) -> None:
    assert check_privileged_workflow(path.read_text(encoding="utf-8")) == []


def test_checker_catches_violations() -> None:
    bad = (
        "on: pull_request_target\n"
        "steps:\n"
        "  - uses: actions/checkout@v4\n"
        "    with:\n"
        "      ref: ${{ github.event.pull_request.head.sha }}\n"
        "  - uses: actions/setup-python@v5\n"
    )
    problems = check_privileged_workflow(bad)
    assert any("完整提交 SHA：actions/checkout@v4" in p for p in problems)
    assert any("setup-python@v5" in p for p in problems)
    assert any("persist-credentials" in p for p in problems)
    assert any("PR head" in p for p in problems)
