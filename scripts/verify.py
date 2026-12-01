"""一键验证：本地跑与 CI 相同的全部检查。AI 改完代码后必须先跑这个。

用法：
    uv run python scripts/verify.py          # 全部检查（有 origin/main 时含 PR 专属检查）
    uv run python scripts/verify.py --fast   # 跳过测试（只做静态检查，适合频繁调用）

每项失败时只打印该项输出的末尾，方便 agent 带着错误信息修复。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TAIL_LINES = 40

STATIC_CHECKS: list[tuple[str, list[str]]] = [
    ("格式", ["ruff", "format", "--check", "."]),
    ("lint", ["ruff", "check", "."]),
    ("类型", ["mypy"]),
    ("架构契约", ["lint-imports"]),
    ("项目 AST 规则", [sys.executable, "-I", "scripts/check_ast_rules.py"]),
    ("个人数据守卫", [sys.executable, "-I", "scripts/check_personal_data.py"]),
]
TEST_CHECK = (
    "测试与覆盖率",
    [sys.executable, "-m", "pytest", "-q", "--cov", "--cov-report=term", "--cov-report=xml"],
)
BASE_REF = "origin/main"


def _has_base() -> bool:
    """本地有 origin/main 时，才能跑与 PR 相关的检查。"""
    proc = subprocess.run(  # noqa: S603 - 命令固定
        ["git", "rev-parse", "--verify", "--quiet", BASE_REF],  # noqa: S607
        check=False,
        cwd=ROOT,
        capture_output=True,
    )
    return proc.returncode == 0


def pr_checks(*, with_tests: bool) -> list[tuple[str, list[str]]]:
    """与 CI 中 PR 专属检查一致：PR 卫生；跑了测试时再加改动行覆盖率。"""
    checks = [
        (
            "PR 卫生（相对 origin/main）",
            [
                sys.executable,
                "-I",
                "scripts/check_pr_hygiene.py",
                "--base",
                BASE_REF,
                "--include-worktree",  # 本地验证时改动通常还没提交
            ],
        )
    ]
    if with_tests:
        checks.append(
            (
                "改动行覆盖率 ≥ 90%",
                ["diff-cover", "coverage.xml", f"--compare-branch={BASE_REF}", "--fail-under=90"],
            )
        )
    return checks


def run(name: str, cmd: list[str]) -> bool:
    exe = shutil.which(cmd[0]) or cmd[0]
    proc = subprocess.run(  # noqa: S603 - 命令固定
        [exe, *cmd[1:]],
        check=False,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode == 0:
        print(f"[ok] {name}")
        return True
    output = (proc.stdout + proc.stderr).strip().splitlines()
    print(f"[x] {name}（退出码 {proc.returncode}）")
    for line in output[-TAIL_LINES:]:
        print(f"    {line}")
    return False


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fast", action="store_true", help="跳过测试")
    args = parser.parse_args(argv)
    checks = STATIC_CHECKS + ([] if args.fast else [TEST_CHECK])
    if _has_base():
        checks += pr_checks(with_tests=not args.fast)
    else:
        print(f"[--] PR 卫生与改动行覆盖率：本地没有 {BASE_REF}，跳过（CI 会跑）")
    if shutil.which("gitleaks"):
        checks.append(("密钥扫描", ["gitleaks", "dir", ".", "--no-banner", "-c", ".gitleaks.toml"]))
    else:
        print("[--] 密钥扫描：未安装 gitleaks，跳过（CI 会跑）")
    failed = [name for name, cmd in checks if not run(name, cmd)]
    if failed:
        print(f"\n未通过：{'、'.join(failed)}。修复后重新运行。")
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
