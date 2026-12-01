"""个人数据守卫：阻止选题库、风格沉淀、数据库、密钥等个人内容进入 git。

用法：
    python scripts/check_personal_data.py                 # 检查所有已跟踪文件
    python scripts/check_personal_data.py --since BASE    # 另查 BASE..HEAD 历史（CI）
    python scripts/check_personal_data.py FILE...         # 检查指定文件（pre-commit）

规则顺序：先执行不可豁免的禁止规则，未命中时才看示例白名单。
匹配不区分大小写（Windows / macOS 文件系统默认不区分）。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys

# 不可豁免：命中即拒绝
_FORBIDDEN: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"^workspace/",  # 个人工作区
        r"(^|/)secrets\.toml$",  # 真实密钥文件
        r"(^|/)\.env(\..+)?$",  # .env、.env.local、.env.production ...
        r"\.(db|sqlite|sqlite3)(-wal|-shm|-journal)?$",  # 数据库及其 sidecar
    )
)

# 示例工作区只允许放模板（.toml / .md）
_EXAMPLE_DIR = re.compile(r"^workspace\.example/", re.IGNORECASE)
_EXAMPLE_FILE = re.compile(r"\.(toml|md)$", re.IGNORECASE)


def normalize(path: str) -> str:
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def violations(paths: list[str]) -> list[str]:
    bad: list[str] = []
    for raw in paths:
        p = normalize(raw)
        if any(rule.search(p) for rule in _FORBIDDEN) or (
            _EXAMPLE_DIR.match(p) and not _EXAMPLE_FILE.search(p)
        ):
            bad.append(p)
    return bad


def _git_paths(args: list[str]) -> list[str]:
    out = subprocess.run(  # noqa: S603 - 参数固定，不拼接外部输入
        ["git", *args],  # noqa: S607
        check=True,
        capture_output=True,
    ).stdout
    # -z：NUL 分隔、不加引号转义，中文路径原样保留
    return [p for p in out.decode("utf-8", errors="surrogateescape").split("\0") if p.strip()]


def tracked_files() -> list[str]:
    return _git_paths(["ls-files", "-z"])


def files_in_history_since(base: str) -> list[str]:
    """BASE..HEAD 之间任何一次提交新增或修改过的文件，即使之后又被删除。"""
    return _git_paths(
        ["log", "-m", "-z", "--format=", "--name-only", "--diff-filter=AMR", f"{base}..HEAD"]
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--since", help="同时检查该提交之后历史中出现过的文件")
    parser.add_argument("files", nargs="*")
    args = parser.parse_args(argv)

    paths: list[str] = list(args.files) or tracked_files()
    if args.since:
        paths += files_in_history_since(args.since)
    bad = sorted(set(violations(paths)))
    if bad:
        print("以下文件属于个人数据/密钥，禁止提交（若已进入提交历史，需改写历史后再推送）：")
        for p in bad:
            print(f"  - {p}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
