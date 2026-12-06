"""项目专属的 AST 规则：通用 linter 不知道、但本项目必须守住的约束。

规则：
- AST001 密钥只能在 adapters 中取值：任何对 `.get_secret_value` 的引用（调用或取方法赋给别名），
  只允许出现在 src/inkloop/adapters/，以及 src/inkloop/config.py 中注册脱敏与校验的函数里。
- AST002 网络调用必须显式超时：`urlopen(...)`、`<opener>.open(...)`、httpx 的请求函数与
  Client / AsyncClient 构造，都必须写出 `timeout=<非 None 的值>`。会解析 import 别名
  （`import httpx as hx`、`from httpx import Client`、`from urllib.request import urlopen as uo`）。
  用 `**kwargs` 传参无法静态证明带了超时，同样报错。
- AST003 不允许空的异常处理：except 块只有 `...` 或只有字符串（ruff 已覆盖 pass / continue）。
- AST004 SQLite 投递尝试及对账只能经 `core/sqlite_delivery.py` 调用，防止运行代码绕过跨进程锁。

单行豁免：在该行末尾写 `# ast-ok: AST00x 理由`，理由必填。

用法：
    python scripts/check_ast_rules.py            # 检查 src/ 与 scripts/
    python scripts/check_ast_rules.py FILE...    # 检查指定文件
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("src", "scripts")

SECRET_ALLOWED_DIRS = ("src/inkloop/adapters/",)
# config.py 中只有这些函数可以取值：注册脱敏、校验非空
SECRET_ALLOWED_FUNCS = {"src/inkloop/config.py": {"_register_fields", "_non_empty_secret"}}
HTTPX_FUNCS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "stream"}
HTTPX_CLIENTS = {"Client", "AsyncClient"}
SQLITE_DELIVERY_MUTATIONS = {"begin_upload", "begin_draft", "resolve_upload", "resolve_draft"}
_WAIVER = re.compile(r"#\s*ast-ok:\s*(AST\d{3})\s+\S")


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule} {self.message}"


def _collect_aliases(tree: ast.AST) -> tuple[set[str], dict[str, str]]:
    """返回 (httpx 模块的本地名, 直接导入的网络函数本地名 → 原名)。"""
    httpx_modules = {"httpx"}
    imported: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "httpx":
                    httpx_modules.add(alias.asname or "httpx")
        elif isinstance(node, ast.ImportFrom) and node.module in ("httpx", "urllib.request"):
            for alias in node.names:
                if node.module == "httpx" and alias.name in HTTPX_FUNCS | HTTPX_CLIENTS:
                    imported[alias.asname or alias.name] = f"httpx.{alias.name}"
                elif node.module == "urllib.request" and alias.name == "urlopen":
                    imported[alias.asname or alias.name] = "urlopen"
    return httpx_modules, imported


def _network_call_name(
    node: ast.Call, httpx_modules: set[str], imported: dict[str, str]
) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        if func.id == "urlopen" or func.id in imported:
            return imported.get(func.id, "urlopen")
        return None
    if isinstance(func, ast.Attribute):
        owner = func.value
        owner_name = owner.id if isinstance(owner, ast.Name) else None
        if isinstance(owner, ast.Attribute):
            owner_name = owner.attr
        if func.attr == "urlopen":
            return "urlopen"
        if func.attr == "open" and owner_name is not None and "opener" in owner_name.lower():
            return f"{owner_name}.open"
        if owner_name in httpx_modules and func.attr in HTTPX_FUNCS | HTTPX_CLIENTS:
            return f"httpx.{func.attr}"
    return None


def _has_effective_timeout(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg == "timeout":
            return not (isinstance(kw.value, ast.Constant) and kw.value.value is None)
    return False  # 没写，或只有 **kwargs（无法静态证明）


def _is_empty_handler(handler: ast.ExceptHandler) -> bool:
    return all(
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and (stmt.value.value is Ellipsis or isinstance(stmt.value.value, str))
        for stmt in handler.body
    )


def _comments_by_line(source: str) -> dict[int, str]:
    """用词法分析取出真正的注释（不会把字符串里的 '# ast-ok' 当成注释）。"""
    comments: dict[int, str] = {}
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            comments[tok.start[0]] = tok.string
    return comments


class _Checker(ast.NodeVisitor):
    def __init__(self, rel_path: str, comments: dict[int, str], tree: ast.AST) -> None:
        self.rel_path = rel_path
        self.comments = comments
        self.found: list[Violation] = []
        self.func_stack: list[str] = []
        self.httpx_modules, self.imported = _collect_aliases(tree)

    def _waived(self, line: int, rule: str) -> bool:
        m = _WAIVER.search(self.comments.get(line, ""))
        return bool(m and m.group(1) == rule)

    def _add(self, node: ast.AST, rule: str, message: str) -> None:
        line = getattr(node, "lineno", 0)
        if not self._waived(line, rule):
            self.found.append(Violation(self.rel_path, line, rule, message))

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.func_stack.append(node.name)
        self.generic_visit(node)
        self.func_stack.pop()

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    def _secret_allowed(self) -> bool:
        if self.rel_path.startswith(SECRET_ALLOWED_DIRS):
            return True
        allowed = SECRET_ALLOWED_FUNCS.get(self.rel_path, set())
        return bool(self.func_stack) and self.func_stack[-1] in allowed

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == "get_secret_value" and not self._secret_allowed():
            self._add(
                node, "AST001", "密钥只能在 src/inkloop/adapters/ 中取值（其他地方传递 SecretStr）"
            )
        if (
            node.attr in SQLITE_DELIVERY_MUTATIONS
            and self.rel_path.startswith("src/inkloop/")
            and self.rel_path != "src/inkloop/core/sqlite_delivery.py"
        ):
            self._add(node, "AST004", "SQLite 投递与对账只能通过持有工作区锁的边界调用")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = _network_call_name(node, self.httpx_modules, self.imported)
        if name and not _has_effective_timeout(node):
            self._add(node, "AST002", f"网络调用 {name}() 必须显式传 timeout=<非 None 的值>")
        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if _is_empty_handler(node):
            self._add(node, "AST003", "except 块不能为空：记录日志、转换异常，或说明为什么可以忽略")
        self.generic_visit(node)


def check_source(rel_path: str, source: str) -> list[Violation]:
    tree = ast.parse(source, filename=rel_path)
    checker = _Checker(rel_path, _comments_by_line(source), tree)
    checker.visit(tree)
    return checker.found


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
