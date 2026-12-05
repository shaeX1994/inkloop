"""旧工作区迁移备份必须可重试且保留原始字节。"""

import zipfile
from pathlib import Path

import pytest

from inkloop import cli
from inkloop.core.sqlite_migration import create_legacy_backup


def test_legacy_backup_preserves_files_and_reuses_snapshot(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    state = workspace / "out" / "2026-12-02" / "state.json"
    state.parent.mkdir(parents=True)
    topics = workspace / "topics.md"
    topics.write_bytes("- [ ] 同名选题\n".encode())
    state.write_bytes(b'{"draft_pending": true}\n')
    (state.parent / "article.md").write_text("个人稿件", encoding="utf-8")
    (workspace / "out" / "misc").mkdir()
    (workspace / "out" / "misc" / "state.json").write_text("{}", encoding="utf-8")

    backup = create_legacy_backup(workspace)
    with zipfile.ZipFile(backup) as archive:
        assert archive.namelist() == ["topics.md", "out/2026-12-02/state.json"]
        assert archive.read("topics.md") == topics.read_bytes()
        assert archive.read("out/2026-12-02/state.json") == state.read_bytes()

    state.write_text("changed", encoding="utf-8")
    assert create_legacy_backup(workspace) == backup
    with zipfile.ZipFile(backup) as archive:
        assert archive.read("out/2026-12-02/state.json") == b'{"draft_pending": true}\n'


def test_backup_replaces_interrupted_temporary_file(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    temporary = workspace / "migration" / "legacy-v1.zip.tmp"
    temporary.parent.mkdir(parents=True)
    temporary.write_bytes(b"incomplete")
    (workspace / "topics.md").write_text("选题", encoding="utf-8")

    backup = create_legacy_backup(workspace)
    assert not temporary.exists()
    with zipfile.ZipFile(backup) as archive:
        assert archive.read("topics.md") == "选题".encode()


def test_backup_rejects_corrupt_existing_archive(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    backup = workspace / "migration" / "legacy-v1.zip"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b"incomplete")

    with pytest.raises(ValueError, match="损坏"):
        create_legacy_backup(workspace)
    assert backup.read_bytes() == b"incomplete"


def test_backup_rejects_checkpoint_directory(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "out" / "2026-12-02" / "state.json").mkdir(parents=True)

    with pytest.raises(ValueError, match="普通文件"):
        create_legacy_backup(workspace)


def test_migration_backup_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("INKLOOP_WORKSPACE", str(workspace))

    assert cli.main(["migrate-backup"]) == 0
    assert (workspace / "migration" / "legacy-v1.zip").is_file()
    assert "旧数据已备份" in capsys.readouterr().out


def test_migration_backup_cli_reports_failure_without_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("INKLOOP_WORKSPACE", str(tmp_path))

    def fail(_: Path) -> Path:
        raise ValueError("private-checkpoint-content")

    monkeypatch.setattr(cli, "create_legacy_backup", fail)
    assert cli.main(["migrate-backup"]) == 1
    output = capsys.readouterr()
    assert "旧数据备份失败" in output.out
    assert "private-checkpoint-content" not in output.out + output.err
