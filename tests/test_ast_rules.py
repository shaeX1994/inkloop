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
        ("src/inkloop/config.py", ["AST001"]),  # config.py 只放行指定函数，模块级不行
    ],
)
def test_secret_value_only_in_adapters(path: str, expected: list[str]) -> None:
    assert _codes(path, "key.get_secret_value()\n") == expected


@pytest.mark.parametrize(
    ("func", "expected"),
    [("_register_fields", []), ("_non_empty_secret", []), ("load_secrets", ["AST001"])],
)
def test_config_exemption_is_limited_to_named_functions(func: str, expected: list[str]) -> None:
    src = f"def {func}(v):\n    return v.get_secret_value()\n"
    assert _codes("src/inkloop/config.py", src) == expected


def test_secret_method_alias_is_caught() -> None:
    src = "reveal = key.get_secret_value\nreveal()\n"
    assert _codes("src/inkloop/core/x.py", src) == ["AST001"]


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
        ("httpx.post(url, **opts)\n", ["AST002"]),  # **kwargs 无法证明带了超时
        ("urlopen(req, **{})\n", ["AST002"]),
        ("urlopen(req, timeout=None)\n", ["AST002"]),  # None 等于不设超时
        ("import httpx as hx\nhx.get(url)\n", ["AST002"]),  # 模块别名
        ("from httpx import Client\nClient()\n", ["AST002"]),  # 直接导入
        ("from httpx import get as fetch\nfetch(url, timeout=5)\n", []),
        ("from urllib.request import urlopen as uo\nuo(req)\n", ["AST002"]),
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


def test_sqlite_delivery_mutations_require_locked_boundary() -> None:
    for method in ("begin_upload", "begin_draft", "resolve_upload", "resolve_draft"):
        source = f"store.{method}\n"
        assert _codes("src/inkloop/cli.py", source) == ["AST004"]
        assert _codes("src/inkloop/core/sqlite_delivery.py", source) == []


def test_locked_boundary_calls_are_allowed_everywhere_in_src() -> None:
    # 边界方法命名与底层存储区分（reconcile_*），经锁边界的调用不被 AST004 误伤
    for method in ("upload_cover", "submit_draft", "reconcile_upload", "reconcile_draft"):
        source = f"locked.{method}(delivery_id, attempt_id)\n"
        assert _codes("src/inkloop/cli.py", source) == []
        assert _codes("src/inkloop/core/daily.py", source) == []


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


def test_waiver_must_be_a_real_comment() -> None:
    src = 'message = "# ast-ok: AST001 理由"; reveal = key.get_secret_value\n'
    assert _codes("src/inkloop/core/x.py", src) == ["AST001"]
