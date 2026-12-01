"""PR 卫生检查：改代码必须带测试，修 bug 必须带回归测试。

规则：
- HYG001 改了 src/ 或 scripts/ 下的 .py，就必须同时改 tests/ 下的文件。
- HYG002 PR 标题以 fix 开头（fix: / fix(x): / fix!:），必须同时改 tests/：
  修过的 bug 要变成回归测试或属性测试，防止复发。
豁免：PR 描述中写一行 `no-test: 理由`（理由必填），例如纯重构、只改注释。

用法（CI）：
    PR_TITLE=... PR_BODY=... python scripts/check_pr_hygiene.py --base <BASE_SHA>
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

_FIX_TITLE = re.compile(r"^fix(\([^)]*\))?!?:", re.IGNORECASE)
# 理由必须和 no-test: 在同一行（只允许水平空白），不能借用下一行的内容
_WAIVER = re.compile(r"^[ \t]*no-test:[ \t]*\S", re.IGNORECASE | re.MULTILINE)


def check(
    title: str, body: str, changed: list[str], tests_added_or_modified: list[str]
) -> list[str]:
    """changed：全部改动的文件；tests_added_or_modified：新增 / 修改 / 改名后的文件（不含删除）。"""
    if _WAIVER.search(body or ""):
        return []
    # 只删测试不算"带了测试"
    touches_tests = any(p.startswith("tests/") for p in tests_added_or_modified)
    touches_code = any(p.endswith(".py") and p.startswith(("src/", "scripts/")) for p in changed)
    problems: list[str] = []
    if touches_code and not touches_tests:
        problems.append("HYG001 改了 src/ 或 scripts/ 的代码，但没有改 tests/：新行为需要新测试")
    if _FIX_TITLE.match(title.strip()) and not touches_tests:
        problems.append("HYG002 修复类 PR 必须附带回归测试（或属性测试），防止同一个 bug 复发")
    return problems


def _git_names(args: list[str]) -> list[str]:
    out = subprocess.run(  # noqa: S603 - 参数固定
        ["git", "-c", "core.quotePath=false", *args],  # noqa: S607
        check=True,
        capture_output=True,
    ).stdout
    return [p for p in out.decode("utf-8", errors="replace").split("\0") if p]


def worktree_files(diff_filter: str | None = None) -> list[str]:
    """尚未提交的改动：暂存区、工作区，以及新建但未跟踪的文件。"""
    flt = [f"--diff-filter={diff_filter}"] if diff_filter else []
    files = _git_names(["diff", "--name-only", "-z", *flt, "HEAD"])  # 暂存区 + 工作区
    files += _git_names(["ls-files", "--others", "--exclude-standard", "-z"])  # 未跟踪即新增
    return files


def changed_files(base: str, diff_filter: str | None = None) -> list[str]:
    args = ["git", "-c", "core.quotePath=false", "diff", "--name-only", "-z"]
    if diff_filter:
        args.append(f"--diff-filter={diff_filter}")
    out = subprocess.run(  # noqa: S603 - 参数固定
        [*args, f"{base}...HEAD"],
        check=True,
        capture_output=True,
    ).stdout
    return [p for p in out.decode("utf-8", errors="replace").split("\0") if p]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    parser.add_argument(
        "--include-worktree", action="store_true", help="本地使用：把未提交的改动也算进去"
    )
    args = parser.parse_args(argv)
    changed = changed_files(args.base)
    tests_kept = changed_files(args.base, diff_filter="ACMR")
    if args.include_worktree:
        changed = sorted({*changed, *worktree_files()})
        # 以工作区的实际状态为准：已提交过、但在工作区被删掉的测试不算
        tests_kept = sorted(
            p for p in {*tests_kept, *worktree_files(diff_filter="ACMR")} if Path(p).is_file()
        )
    problems = check(
        os.environ.get("PR_TITLE", ""), os.environ.get("PR_BODY", ""), changed, tests_kept
    )
    for p in problems:
        print(p)
    if problems:
        print("如确实不需要测试，在 PR 描述中写一行 `no-test: 理由`。")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
