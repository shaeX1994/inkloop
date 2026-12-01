import importlib.util
import subprocess
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "guard", Path(__file__).resolve().parents[1] / "scripts" / "check_personal_data.py"
)
assert _spec
assert _spec.loader
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


@pytest.mark.parametrize(
    "path",
    [
        "workspace/style/style_guide.v1.md",
        "workspace/settings.toml",
        "workspace\\topics.csv",
        "Workspace/选题.csv",  # 大小写变体 + 中文
        "workspace/private.example.toml",  # 白名单不能覆盖禁令
        "config/secrets.toml",
        "data/inkloop.db",
        "data/inkloop.db-wal",
        "data/inkloop.sqlite3-journal",
        ".env",
        ".env.local",
        "app/.env.production",
        "workspace.example/inkloop.db",  # 示例目录不能借道放数据库
        "workspace.example/topics.csv",  # 示例目录只允许 .toml / .md
    ],
)
def test_blocks_personal_files(path: str) -> None:
    assert guard.violations([path]) != []


@pytest.mark.parametrize(
    "path",
    [
        "config/secrets.example.toml",
        "workspace.example/settings.toml",
        "workspace.example/style/README.md",
        "src/inkloop/config.py",
        "./README.md",
        "docs/environment.md",
    ],
)
def test_allows_examples_and_code(path: str) -> None:
    assert guard.violations([path]) == []


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_git_paths_handle_chinese_and_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "README.md").write_text("x", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()

    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace" / "选题.csv").write_text("x", encoding="utf-8")
    _git(tmp_path, "add", "-f", ".")
    _git(tmp_path, "commit", "-qm", "leak")
    monkeypatch.chdir(tmp_path)
    assert guard.violations(guard.tracked_files()) == ["workspace/选题.csv"]

    # 之后删除也逃不过历史检查
    _git(tmp_path, "rm", "-q", "workspace/选题.csv")
    _git(tmp_path, "commit", "-qm", "remove")
    assert guard.violations(guard.tracked_files()) == []
    assert guard.main(["--since", base]) == 1


def test_history_catches_file_added_only_in_merge_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "README.md").write_text("x", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()

    _git(tmp_path, "checkout", "-q", "-b", "side")
    (tmp_path / "side.txt").write_text("s", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "side")
    _git(tmp_path, "checkout", "-q", "main")
    (tmp_path / "main.txt").write_text("m", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "main")
    # 合并时额外塞进个人数据（"邪恶合并"），随后删除
    _git(tmp_path, "merge", "-q", "--no-commit", "--no-ff", "side")
    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace" / "topics.csv").write_text("x", encoding="utf-8")
    _git(tmp_path, "add", "-f", "workspace/topics.csv")
    _git(tmp_path, "commit", "-qm", "merge")
    _git(tmp_path, "rm", "-q", "workspace/topics.csv")
    _git(tmp_path, "commit", "-qm", "remove")

    monkeypatch.chdir(tmp_path)
    assert guard.violations(guard.tracked_files()) == []
    assert "workspace/topics.csv" in guard.violations(guard.files_in_history_since(base))
