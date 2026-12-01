"""项目专属的 AST 规则：通用 linter 不知道、但本项目必须守住的约束。

规则：
- AST001 密钥只能在 adapters 中取值：`.get_secret_value()` 只允许出现在 src/inkloop/adapters/
  和 src/inkloop/config.py（注册脱敏）。其他地方拿到的应当是 SecretStr。
- AST002 网络调用必须显式超时：`urlopen(...)`、`<opener>.open(...)`、httpx 的请求函数与
  Client / AsyncClient 构造，都必须传 `timeout=`。
- AST003 不允许空的异常处理：except 块只有 `...` 或只有字符串（ruff 已覆盖 pass / continue）。

单行豁免：在该行末尾写 `# ast-ok: AST00x 理由`，理由必填。

用法：
    python scripts/check_ast_rules.py            # 检查 src/ 与 scripts/
    python scripts/check_ast_rules.py FILE...    # 检查指定文件
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("src", "scripts")

SECRET_ALLOWED = ("src/inkloop/adapters/", "src/inkloop/config.py")
HTTPX_FUNCS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "stream"}
HTTPX_CLIENTS = {"Client", "AsyncClient"}
_WAIVER = re.compile(r"#\s*ast-ok:\s*(AST\d{3})\s+\S")


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule} {self.message}"


def _call_name(node: ast.Call) -> tuple[str | None, str]:
    """返回 (接收者名, 函数名)，例如 httpx.get → ("httpx", "get")，urlopen → (None, "urlopen")。"""
    func = node.func
    if isinstance(func, ast.Attribute):
        owner = func.value
        owner_name = owner.id if isinstance(owner, ast.Name) else None
        if isinstance(owner, ast.Attribute):
            owner_name = owner.attr
        return owner_name, func.attr
    if isinstance(func, ast.Name):
        return None, func.id
    return None, ""


def _has_kw(node: ast.Call, name: str) -> bool:
    return any(kw.arg == name for kw in node.keywords) or any(
        kw.arg is None
        for kw in node.keywords  # **kwargs 无法静态判断，放行
    )


def _is_empty_handler(handler: ast.ExceptHandler) -> bool:
    body = handler.body
    return all(
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and (stmt.value.value is Ellipsis or isinstance(stmt.value.value, str))
        for stmt in body
    )


def check_source(rel_path: str, source: str) -> list[Violation]:
    tree = ast.parse(source, filename=rel_path)
    lines = source.splitlines()
    found: list[Violation] = []

    def waived(line: int, rule: str) -> bool:
        if 1 <= line <= len(lines):
            m = _WAIVER.search(lines[line - 1])
            return bool(m and m.group(1) == rule)
        return False

    def add(node: ast.AST, rule: str, message: str) -> None:
        line = getattr(node, "lineno", 0)
        if not waived(line, rule):
            found.append(Violation(rel_path, line, rule, message))

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            owner, name = _call_name(node)
            if name == "get_secret_value" and not rel_path.startswith(SECRET_ALLOWED):
                add(
                    node,
                    "AST001",
                    "密钥只能在 src/inkloop/adapters/ 中取值（其他地方传递 SecretStr）",
                )
            needs_timeout = (
                name == "urlopen"
                or (name == "open" and owner is not None and "opener" in owner.lower())
                or (owner == "httpx" and (name in HTTPX_FUNCS or name in HTTPX_CLIENTS))
            )
            if needs_timeout and not _has_kw(node, "timeout"):
                add(node, "AST002", f"网络调用 {name}() 必须显式传 timeout=")
        elif isinstance(node, ast.ExceptHandler) and _is_empty_handler(node):
            add(node, "AST003", "except 块不能为空：记录日志、转换异常，或说明为什么可以忽略")
    return found


def iter_files(args: list[str]) -> list[Path]:
    if args:
        return [Path(a).resolve() for a in args if a.endswith(".py")]
    return sorted(p for d in SCAN_DIRS for p in (ROOT / d).rglob("*.py"))


def main(argv: list[str]) -> int:
    violations: list[Violation] = []
    for path in iter_files(argv):
        rel = path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.as_posix()
        violations += check_source(rel, path.read_text(encoding="utf-8"))
    for v in violations:
        print(v)
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
