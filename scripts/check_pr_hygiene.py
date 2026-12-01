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

_FIX_TITLE = re.compile(r"^fix(\([^)]*\))?!?:", re.IGNORECASE)
_WAIVER = re.compile(r"^\s*no-test:\s*\S", re.IGNORECASE | re.MULTILINE)


def check(title: str, body: str, changed: list[str]) -> list[str]:
    if _WAIVER.search(body or ""):
        return []
    touches_tests = any(p.startswith("tests/") for p in changed)
    touches_code = any(p.endswith(".py") and p.startswith(("src/", "scripts/")) for p in changed)
    problems: list[str] = []
    if touches_code and not touches_tests:
        problems.append("HYG001 改了 src/ 或 scripts/ 的代码，但没有改 tests/：新行为需要新测试")
    if _FIX_TITLE.match(title.strip()) and not touches_tests:
        problems.append("HYG002 修复类 PR 必须附带回归测试（或属性测试），防止同一个 bug 复发")
    return problems


def changed_files(base: str) -> list[str]:
    out = subprocess.run(  # noqa: S603 - 参数固定
        ["git", "-c", "core.quotePath=false", "diff", "--name-only", "-z", f"{base}...HEAD"],  # noqa: S607
        check=True,
        capture_output=True,
    ).stdout
    return [p for p in out.decode("utf-8", errors="replace").split("\0") if p]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    args = parser.parse_args(argv)
    problems = check(
        os.environ.get("PR_TITLE", ""), os.environ.get("PR_BODY", ""), changed_files(args.base)
    )
    for p in problems:
        print(p)
    if problems:
        print("如确实不需要测试，在 PR 描述中写一行 `no-test: 理由`。")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
