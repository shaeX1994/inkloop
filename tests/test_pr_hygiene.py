import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "check_pr_hygiene", Path(__file__).resolve().parents[1] / "scripts" / "check_pr_hygiene.py"
)
assert _spec
assert _spec.loader
hyg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hyg)


def _rules(
    title: str, changed: list[str], body: str = "", deleted: tuple[str, ...] = ()
) -> list[str]:
    kept = [p for p in changed if p not in deleted]
    return [p.split()[0] for p in hyg.check(title, body, changed, kept)]


@pytest.mark.parametrize(
    ("title", "changed", "expected"),
    [
        ("feat: 新功能", ["src/inkloop/core/a.py"], ["HYG001"]),
        ("feat: 新功能", ["src/inkloop/core/a.py", "tests/test_a.py"], []),
        ("fix: 修复", ["src/inkloop/core/a.py"], ["HYG001", "HYG002"]),
        ("fix(config): 修复", ["docs/a.md"], ["HYG002"]),
        ("Fix!: 修复", ["tests/test_a.py", "src/inkloop/a.py"], []),
        ("docs: 文档", ["docs/a.md", "AGENTS.md"], []),
        ("ci: 调整", ["scripts/x.py"], ["HYG001"]),
        ("feat: prefix", ["src/inkloop/a.md"], []),  # 非 .py 不要求
    ],
)
def test_rules(title: str, changed: list[str], expected: list[str]) -> None:
    assert _rules(title, changed) == expected


def test_waiver_requires_reason() -> None:
    assert _rules("fix: x", ["src/a.py"], body="说明\nno-test: 只改了注释\n") == []
    assert _rules("fix: x", ["src/a.py"], body="no-test:\n") == ["HYG001", "HYG002"]


def test_waiver_reason_must_be_on_same_line() -> None:
    body = "no-test:\n\n## 测试\n"  # 下一节标题不能被当成理由
    assert _rules("fix: x", ["src/a.py"], body=body) == ["HYG001", "HYG002"]


def test_deleting_tests_does_not_count() -> None:
    changed = ["src/inkloop/a.py", "tests/test_a.py"]
    assert _rules("fix: x", changed, deleted=("tests/test_a.py",)) == ["HYG001", "HYG002"]


def _git(repo: Path, *args: str) -> None:
    import subprocess

    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_main_reads_changed_files_from_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess

    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "README.md").write_text("x", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "模块.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "change")

    monkeypatch.chdir(tmp_path)
    assert hyg.changed_files(base) == ["src/模块.py"]  # 中文路径不被转义
    monkeypatch.setenv("PR_TITLE", "fix: 修复")
    monkeypatch.setenv("PR_BODY", "")
    assert hyg.main(["--base", base]) == 1
    assert "HYG002" in capsys.readouterr().out
    monkeypatch.setenv("PR_BODY", "no-test: 演示")
    assert hyg.main(["--base", base]) == 0


def test_worktree_changes_are_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess

    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PR_TITLE", "feat: x")
    monkeypatch.setenv("PR_BODY", "")

    (tmp_path / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")  # 未提交的代码改动
    assert hyg.main(["--base", base]) == 0  # CI 模式只看提交，HEAD 与 base 相同
    assert hyg.main(["--base", base, "--include-worktree"]) == 1  # 本地模式能发现
    assert "HYG001" in capsys.readouterr().out

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    assert hyg.main(["--base", base, "--include-worktree"]) == 0  # 新建未跟踪的测试也算

    _git(tmp_path, "add", "src/a.py")  # 暂存区改动同样计入
    assert hyg.main(["--base", base, "--include-worktree"]) == 0


def test_test_deleted_in_worktree_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()
    (tmp_path / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "code + test")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PR_TITLE", "feat: x")
    monkeypatch.setenv("PR_BODY", "")
    assert hyg.main(["--base", base, "--include-worktree"]) == 0

    (tmp_path / "tests" / "test_a.py").unlink()  # 本地又把测试删了
    assert hyg.main(["--base", base, "--include-worktree"]) == 1
