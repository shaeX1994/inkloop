from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from inkloop import cli
from inkloop.core.sqlite_state import SqliteState
from inkloop.ports import RemoteTopic


def test_cli_sync_requires_migrated_db_and_never_uses_remote_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "settings.toml").write_text(
        '[gemini]\nwriter_model = "m"\n[feishu]\n'
        'topic_base_token = "base"\ntopic_table_id = "table"\n',
        encoding="utf-8",
    )
    secret = tmp_path / "secrets.toml"
    secret.write_text('[feishu]\napp_id = "app"\napp_secret = "test-secret"\n', encoding="utf-8")
    secret.chmod(0o600)
    monkeypatch.setenv("INKLOOP_WORKSPACE", str(workspace))
    monkeypatch.setenv("INKLOOP_SECRETS_FILE", str(secret))

    assert cli.main(["topics-sync"]) == 1
    assert "尚未迁移" in capsys.readouterr().out

    store = SqliteState(workspace)
    store.initialize()
    assert cli.main(["topics-sync"]) == 1
    assert "尚未迁移" in capsys.readouterr().out
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS legacy_migrations "
            "(id TEXT PRIMARY KEY, backup_name TEXT NOT NULL, "
            "topics_count INTEGER NOT NULL, tasks_count INTEGER NOT NULL)"
        )
        conn.execute(
            "INSERT INTO legacy_migrations(id, backup_name, topics_count, tasks_count) "
            "VALUES ('v1', 'backup.zip', 0, 0)"
        )

    writes: list[tuple[str, str, str | None]] = []

    class FakeLibrary:
        def __init__(self, *args: object) -> None:
            pass

        def list_topics(self) -> list[RemoteTopic]:
            return [RemoteTopic("rec-a", None, "模拟选题", 4, None, "pending")]

        def update_topic(self, record_id: str, topic_id: str, status: str | None) -> None:
            writes.append((record_id, topic_id, status))

    monkeypatch.setattr(cli, "FeishuTopicLibrary", FakeLibrary)
    assert cli.main(["topics-sync"]) == 0
    assert "新增 1" in capsys.readouterr().out
    assert writes == [("rec-a", "feishu:rec-a", None)]
    topic = store.get_topic("feishu:rec-a")
    assert topic is not None
    assert topic.title == "模拟选题"
