"""个人数据守卫：阻止选题库、风格沉淀、数据库、密钥等个人内容进入 git。

用法：
    python scripts/check_personal_data.py            # 检查所有已跟踪文件（CI）
    python scripts/check_personal_data.py FILE...    # 检查指定文件（pre-commit）
"""

from __future__ import annotations

import fnmatch
import subprocess
import sys

# 这些路径/文件名永远不允许进入仓库
FORBIDDEN_GLOBS: tuple[str, ...] = (
    "workspace/*",
    "secrets.toml",
    "*/secrets.toml",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
    ".env",
    "*/.env",
)

# 示例文件允许提交
ALLOWED_GLOBS: tuple[str, ...] = ("*.example.toml", "workspace.example/*")


def _tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "ls-files"],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def violations(paths: list[str]) -> list[str]:
    bad = []
    for raw in paths:
        p = raw.replace("\\", "/")
        if any(fnmatch.fnmatch(p, g) for g in ALLOWED_GLOBS):
            continue
        if any(fnmatch.fnmatch(p, g) for g in FORBIDDEN_GLOBS):
            bad.append(p)
    return bad


def main(argv: list[str]) -> int:
    paths = argv or _tracked_files()
    bad = violations(paths)
    if bad:
        print("以下文件属于个人数据/密钥，禁止提交：")
        for p in bad:
            print(f"  - {p}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
