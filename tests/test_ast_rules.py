import importlib.util
import sys
from pathlib import Path

import pytest

_path = Path(__file__).resolve().parents[1] / "scripts" / "check_ast_rules.py"
_spec = importlib.util.spec_from_file_location("check_ast_rules", _path)
assert _spec
assert _spec.loader
rules = importlib.util.module_from_spec(_spec)
sys.modules["check_ast_rules"] = rules  # dataclass 需要模块可被找到
_spec.loader.exec_module(rules)


def _codes(path: str, src: str) -> list[str]:
    return [v.rule for v in rules.check_source(path, src)]


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/inkloop/core/writer.py", ["AST001"]),
        ("src/inkloop/cli.py", ["AST001"]),
        ("src/inkloop/adapters/gemini.py", []),
        ("src/inkloop/config.py", []),
    ],
)
def test_secret_value_only_in_adapters(path: str, expected: list[str]) -> None:
    assert _codes(path, "key.get_secret_value()\n") == expected


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        ("urllib.request.urlopen(req)\n", ["AST002"]),
        ("urlopen(req, timeout=10)\n", []),
        ("opener.open(req)\n", ["AST002"]),
        ("self.opener.open(req, timeout=5)\n", []),
        ("httpx.get(url)\n", ["AST002"]),
        ("httpx.Client()\n", ["AST002"]),
        ("httpx.AsyncClient(timeout=30)\n", []),
        ("httpx.post(url, **opts)\n", []),  # **kwargs 无法静态判断，放行
        ("path.open('r')\n", []),  # 普通文件打开不受影响
    ],
)
def test_network_calls_need_timeout(src: str, expected: list[str]) -> None:
    assert _codes("src/inkloop/adapters/x.py", src) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("    ...", ["AST003"]),
        ('    "忽略"', ["AST003"]),
        ("    log.warning('x')", []),
        ("    raise", []),
    ],
)
def test_empty_except(body: str, expected: list[str]) -> None:
    src = f"try:\n    f()\nexcept ValueError:\n{body}\n"
    assert _codes("src/inkloop/core/x.py", src) == expected


def test_waiver_requires_rule_and_reason() -> None:
    assert (
        _codes("src/inkloop/core/x.py", "k.get_secret_value()  # ast-ok: AST001 迁移期临时\n") == []
    )
    assert _codes("src/inkloop/core/x.py", "k.get_secret_value()  # ast-ok: AST001\n") == ["AST001"]
    assert _codes("src/inkloop/core/x.py", "k.get_secret_value()  # ast-ok: AST002 错规则\n") == [
        "AST001"
    ]


def test_repository_is_clean() -> None:
    assert rules.main([]) == 0
