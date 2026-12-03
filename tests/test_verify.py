import importlib.util
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "verify", Path(__file__).resolve().parents[1] / "scripts" / "verify.py"
)
assert _spec
assert _spec.loader
verify = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify)

OK = [sys.executable, "-c", "print('fine')"]
FAIL = [sys.executable, "-c", "import sys; [print(f'line {i}') for i in range(100)]; sys.exit(3)"]


def test_run_reports_ok(capsys: pytest.CaptureFixture[str]) -> None:
    assert verify.run("好的检查", OK) is True
    assert "[ok] 好的检查" in capsys.readouterr().out


def test_run_shows_only_tail_of_failure(capsys: pytest.CaptureFixture[str]) -> None:
    assert verify.run("坏的检查", FAIL) is False
    out = capsys.readouterr().out
    assert "[x] 坏的检查（退出码 3）" in out
    assert "line 99" in out
    assert "line 10\n" not in out  # 只保留末尾，便于 agent 聚焦错误


def test_main_aggregates_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(verify, "_has_base", lambda: False)
    monkeypatch.setattr(verify, "STATIC_CHECKS", [("甲", OK), ("乙", FAIL)])
    monkeypatch.setattr(verify, "TEST_CHECK", ("丙", OK))
    monkeypatch.setattr(verify.shutil, "which", lambda _: None)
    assert verify.main([]) == 1
    out = capsys.readouterr().out
    assert "未通过：乙" in out


def test_main_fast_skips_tests(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(verify, "_has_base", lambda: False)
    monkeypatch.setattr(verify, "STATIC_CHECKS", [("甲", OK)])
    monkeypatch.setattr(verify, "TEST_CHECK", ("丙", FAIL))
    monkeypatch.setattr(verify.shutil, "which", lambda _: None)
    assert verify.main(["--fast"]) == 0
    assert "全部通过" in capsys.readouterr().out


def test_pr_checks_included_when_base_available(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(verify, "_has_base", lambda: True)
    monkeypatch.setattr(verify, "STATIC_CHECKS", [])
    monkeypatch.setattr(verify, "TEST_CHECK", ("测试", OK))
    monkeypatch.setattr(verify.shutil, "which", lambda _: None)
    monkeypatch.setattr(verify, "run", lambda name, cmd: ran.append(name) or True)
    assert verify.main([]) == 0
    assert any("PR 卫生" in n for n in ran)
    assert any("改动行覆盖率" in n for n in ran)
    ran.clear()
    assert verify.main(["--fast"]) == 0
    assert any("PR 卫生" in n for n in ran)
    assert not any("改动行覆盖率" in n for n in ran)  # 不跑测试就没有覆盖率数据


def test_has_base_detects_origin_main() -> None:
    assert isinstance(verify._has_base(), bool)
