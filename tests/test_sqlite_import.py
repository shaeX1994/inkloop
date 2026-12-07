"""旧任务导入必须原子、可重试，并保留历史草稿来源。"""

import json
import sqlite3
from pathlib import Path

import pytest

from inkloop import cli
from inkloop.core.sqlite_import import import_legacy_workspace, rebuild_legacy_import
from inkloop.core.sqlite_state import SqliteState


def _state(workspace: Path, day: str, data: dict[str, object]) -> None:
    path = workspace / "out" / day / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _article() -> dict[str, object]:
    return {
        "title": "标题",
        "cover_phrase": "封面",
        "digest": "摘要",
        "body": "正文",
        "references": [],
    }


@pytest.mark.parametrize("topic_marked", [None, True])
def test_import_preserves_pending_review_and_historic_draft(
    tmp_path: Path, topic_marked: bool | None
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text(
        "- [ ] 待写\n"
        "- [x] 已存稿 <!-- 2026-12-02 已存草稿 -->\n"
        "- [ ] 待审 <!-- inkloop:2026-12-03 -->\n",
        encoding="utf-8",
    )
    checkpoint: dict[str, object] = {
        "topic": "已存稿",
        "article": _article(),
        "draft_media_id": "draft-old",
    }
    if topic_marked is not None:
        checkpoint["topic_marked"] = topic_marked
    _state(workspace, "2026-12-02", checkpoint)
    _state(workspace, "2026-12-03", {"topic": "待审", "article": _article()})

    result = import_legacy_workspace(workspace)
    assert (result.topics, result.tasks, result.already_imported) == (3, 2, False)
    store = SqliteState(workspace)
    assert store.get_task("legacy-task-2026-12-02").status == "drafted"
    assert store.get_task("legacy-task-2026-12-03").status == "awaiting_review"
    assert store.get_version("legacy-version-2026-12-03").article.title == "标题"
    assert store.get_topic("legacy-topic-1").status == "pending"
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT draft_media_id FROM legacy_drafts").fetchone()[0] == "draft-old"
        assert conn.execute("SELECT COUNT(*) FROM legacy_checkpoints").fetchone()[0] == 2
    assert import_legacy_workspace(workspace).already_imported is True


def test_incomplete_candidate_remains_writing(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    _state(workspace, "2026-12-02", {"topic": "选题", "candidate": _article(), "phase": "judge"})

    result = import_legacy_workspace(workspace)
    assert result.topics == 1
    assert SqliteState(workspace).get_task("legacy-task-2026-12-02").status == "writing"
    assert import_legacy_workspace(workspace).topics == 1


def test_completed_review_checkpoint_imports_best_article_for_review(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    best = {**_article(), "title": "最佳稿"}
    candidate = {**_article(), "title": "未提升的候选稿"}
    _state(
        workspace,
        "2026-12-02",
        {
            "topic": "选题",
            "phase": "complete",
            "best": best,
            "candidate": candidate,
            "score": 4.1,
        },
    )

    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    task = store.get_task("legacy-task-2026-12-02")
    version = store.get_version("legacy-version-2026-12-02")
    assert task is not None
    assert task.status == "awaiting_review"
    assert version is not None
    assert version.article.title == "最佳稿"


def test_incomplete_best_checkpoint_remains_writing(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    _state(
        workspace,
        "2026-12-02",
        {"topic": "选题", "phase": "judge", "best": _article(), "score": 4.1},
    )

    import_legacy_workspace(workspace)
    task = SqliteState(workspace).get_task("legacy-task-2026-12-02")
    assert task is not None
    assert task.status == "writing"


def test_retry_preserves_original_import_counts_after_new_business_topic(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text("- [ ] 旧选题\n", encoding="utf-8")

    first = import_legacy_workspace(workspace)
    assert (first.topics, first.tasks) == (1, 0)
    store = SqliteState(workspace)
    store.create_topic("new-topic", "迁移后的新选题")

    retry = import_legacy_workspace(workspace)
    assert (retry.topics, retry.tasks, retry.already_imported) == (1, 0, True)
    assert store.get_topic("new-topic") is not None


def test_drafted_import_uses_reviewed_article(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text(
        "- [x] 选题 <!-- 2026-12-02 已存草稿 -->\n", encoding="utf-8"
    )
    initial = _article()
    reviewed = {**initial, "title": "审定标题"}
    _state(
        workspace,
        "2026-12-02",
        {
            "topic": "选题",
            "article": initial,
            "approved_article": reviewed,
            "review_approved": True,
            "draft_media_id": "draft-old",
            "topic_marked": True,
        },
    )

    import_legacy_workspace(workspace)
    version = SqliteState(workspace).get_version("legacy-version-2026-12-02")
    assert version is not None
    assert version.article.title == "审定标题"


def test_completed_topic_without_checkpoint_is_rejected(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text(
        "- [x] 已存稿 <!-- 2026-12-02 已存草稿 -->\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="缺少对应"):
        import_legacy_workspace(workspace)


def test_import_rejects_linked_database(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = tmp_path / "unrelated.db"
    external.write_bytes(b"original")
    try:
        (workspace / "inkloop.db").symlink_to(external)
    except OSError:
        pytest.skip("当前平台不允许创建文件符号链接")

    with pytest.raises(ValueError, match="符号链接"):
        import_legacy_workspace(workspace)
    assert external.read_bytes() == b"original"


def test_import_rejects_changed_source_after_commit(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 第一篇\n", encoding="utf-8")
    import_legacy_workspace(workspace)
    topics.write_text("- [ ] 第二篇\n", encoding="utf-8")

    with pytest.raises(ValueError, match="已迁移"):
        import_legacy_workspace(workspace)
    assert SqliteState(workspace).get_topic("legacy-topic-1").title == "第一篇"


def test_import_rejects_ambiguous_same_title_without_claim(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text("- [ ] 同名\n- [ ] 同名\n", encoding="utf-8")
    _state(workspace, "2026-12-02", {"topic": "同名", "article": _article()})

    with pytest.raises(ValueError, match="同名"):
        import_legacy_workspace(workspace)
    with sqlite3.connect(SqliteState(workspace).path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM topics").fetchone()[0] == 0


def test_import_rejects_claimed_topic_mismatch(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text(
        "- [ ] 选题甲 <!-- inkloop:2026-12-02 -->\n", encoding="utf-8"
    )
    _state(workspace, "2026-12-02", {"topic": "选题乙", "article": _article()})

    with pytest.raises(ValueError, match="不一致"):
        import_legacy_workspace(workspace)
    with sqlite3.connect(SqliteState(workspace).path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM topics").fetchone()[0] == 0


def test_import_rejects_unbound_approval_without_partial_write(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text("- [ ] 待写\n", encoding="utf-8")
    _state(
        workspace,
        "2026-12-02",
        {"topic": "待写", "review_approved": True, "approved_article": _article()},
    )

    with pytest.raises(ValueError, match="待投递"):
        import_legacy_workspace(workspace)
    with sqlite3.connect(SqliteState(workspace).path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM topics").fetchone()[0] == 0


def test_draft_recorded_before_writeoff_is_rejected(tmp_path: Path) -> None:
    """旧流程记录草稿 ID 后、核销选题前退出的检查点不能当作完整交接。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text(
        "- [ ] 已存稿 <!-- inkloop:2026-12-02 -->\n", encoding="utf-8"
    )
    _state(
        workspace,
        "2026-12-02",
        {"topic": "已存稿", "article": _article(), "draft_media_id": "draft-old"},
    )

    with pytest.raises(ValueError, match="核销"):
        import_legacy_workspace(workspace)
    with sqlite3.connect(SqliteState(workspace).path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM topics").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM legacy_drafts").fetchone()[0] == 0


def test_draft_with_marked_flag_but_unchecked_topic_is_rejected(tmp_path: Path) -> None:
    """检查点自称已核销但选题文件未打勾：两份源数据不一致，拒绝导入。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text(
        "- [ ] 已存稿 <!-- inkloop:2026-12-02 -->\n", encoding="utf-8"
    )
    _state(
        workspace,
        "2026-12-02",
        {
            "topic": "已存稿",
            "article": _article(),
            "draft_media_id": "draft-old",
            "topic_marked": True,
        },
    )

    with pytest.raises(ValueError, match="核销"):
        import_legacy_workspace(workspace)
    with sqlite3.connect(SqliteState(workspace).path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM topics").fetchone()[0] == 0


@pytest.mark.parametrize("pending", ["upload_pending", "draft_pending"])
def test_pending_delivery_checkpoint_is_rejected(tmp_path: Path, pending: str) -> None:
    workspace = tmp_path / "workspace"
    _state(workspace, "2026-12-02", {"topic": "选题", "article": _article(), pending: True})

    with pytest.raises(ValueError, match="待投递"):
        import_legacy_workspace(workspace)
    with sqlite3.connect(SqliteState(workspace).path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


@pytest.mark.parametrize("pending", ["upload_pending", "draft_pending"])
def test_pending_flag_overrides_draft_id(tmp_path: Path, pending: str) -> None:
    """结果未知的写入即使留有草稿 ID 且选题已打勾，也不能当作完成。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text(
        "- [x] 已存稿 <!-- 2026-12-02 已存草稿 -->\n", encoding="utf-8"
    )
    _state(
        workspace,
        "2026-12-02",
        {
            "topic": "已存稿",
            "article": _article(),
            "draft_media_id": "draft-old",
            "topic_marked": True,
            pending: True,
        },
    )

    with pytest.raises(ValueError, match="待投递"):
        import_legacy_workspace(workspace)
    with sqlite3.connect(SqliteState(workspace).path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM legacy_drafts").fetchone()[0] == 0


def test_idempotent_rerun_rechecks_previously_imported_drafts(tmp_path: Path) -> None:
    """旧版本把未核销草稿导入为已完成后，升级重跑必须发现并要求对账。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text(
        "- [x] 已存稿 <!-- 2026-12-02 已存草稿 -->\n", encoding="utf-8"
    )
    _state(
        workspace,
        "2026-12-02",
        {
            "topic": "已存稿",
            "article": _article(),
            "draft_media_id": "draft-old",
            "topic_marked": True,
        },
    )
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    # 模拟旧版本导入的不完整交接：检查点带待对账标记但任务已 drafted
    checkpoint = {
        "topic": "已存稿",
        "article": _article(),
        "draft_media_id": "draft-old",
        "topic_marked": True,
        "draft_pending": True,
    }
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE legacy_checkpoints SET state_json = ? WHERE day = '2026-12-02'",
            (json.dumps(checkpoint, ensure_ascii=False, sort_keys=True),),
        )

    with pytest.raises(ValueError, match="核销"):
        import_legacy_workspace(workspace)
    # 同快照的重建入口也必须复核，不能报“无需重建”掩盖待对账记录
    with pytest.raises(ValueError, match="核销"):
        rebuild_legacy_import(workspace)


def test_import_cli_reports_failure_without_personal_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text("- [ ] personal-title\n", encoding="utf-8")
    _state(workspace, "2026-12-02", {"topic": "personal-title", "review_approved": True})
    monkeypatch.setenv("INKLOOP_WORKSPACE", str(workspace))

    assert cli.main(["migrate-import"]) == 1
    output = capsys.readouterr()
    assert "旧数据导入失败" in output.out
    assert "personal-title" not in output.out + output.err


def test_import_cli_reports_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text("- [ ] 第一篇\n", encoding="utf-8")
    monkeypatch.setenv("INKLOOP_WORKSPACE", str(workspace))

    assert cli.main(["migrate-import"]) == 0
    assert "1 个选题、0 个任务" in capsys.readouterr().out


def test_rebuild_replaces_stale_copy_after_legacy_writes(tmp_path: Path) -> None:
    """旧 JSON 在导入后继续写入：显式重建用新快照替换迁移副本。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 第一篇\n- [ ] 将被删除\n", encoding="utf-8")
    first = import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    assert store.get_topic("legacy-topic-2") is not None

    # 源数据：改标题、删一行、新增带检查点的选题——重建必须反映全部变化
    topics.write_text("- [ ] 第一篇改题\n- [ ] 第二篇\n", encoding="utf-8")
    _state(workspace, "2026-12-03", {"topic": "第二篇", "article": _article()})
    with pytest.raises(ValueError, match="已迁移"):
        import_legacy_workspace(workspace)

    result = rebuild_legacy_import(workspace)
    assert (result.topics, result.tasks, result.rebuilt) == (2, 1, True)
    assert store.get_topic("legacy-topic-1").title == "第一篇改题"
    assert store.get_topic("legacy-topic-2").title == "第二篇"
    assert store.get_task("legacy-task-2026-12-03").status == "awaiting_review"
    with sqlite3.connect(store.path) as conn:
        titles = [r[0] for r in conn.execute("SELECT title FROM topics ORDER BY id")]
        assert titles == ["第一篇改题", "第二篇"]  # 陈旧行不残留
    # 重建后重复执行幂等，且旧备份保留供回退
    retry = rebuild_legacy_import(workspace)
    assert (retry.topics, retry.tasks, retry.already_imported) == (2, 1, True)
    assert first.backup.exists()
    assert result.backup.exists()
    assert import_legacy_workspace(workspace).already_imported is True


def test_rebuild_replaces_imported_article_versions(tmp_path: Path) -> None:
    """首次导入已含稿件版本时，重建应替换自有版本而不是误判为外部引用。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 第一篇 <!-- inkloop:2026-12-02 -->\n", encoding="utf-8")
    _state(workspace, "2026-12-02", {"topic": "第一篇", "article": _article()})
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)

    changed = {**_article(), "title": "改后标题"}
    _state(workspace, "2026-12-02", {"topic": "第一篇", "article": changed})
    result = rebuild_legacy_import(workspace)
    assert result.rebuilt is True
    version = store.get_version("legacy-version-2026-12-02")
    assert version is not None
    assert version.article.title == "改后标题"


def _simulate_pre_ownership_import(store: SqliteState) -> None:
    """模拟旧版导入：有迁移标记但没有归属与基线记录。"""
    with sqlite3.connect(store.path) as conn:
        conn.execute("DELETE FROM legacy_rows")
        conn.execute("DELETE FROM legacy_baseline")


def test_rebuild_upgrades_pre_ownership_database_from_original_backup(tmp_path: Path) -> None:
    """旧版导入的库按原备份核验后补登归属，源变化时可正常重建。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 第一篇 <!-- inkloop:2026-12-02 -->\n", encoding="utf-8")
    _state(workspace, "2026-12-02", {"topic": "第一篇", "article": _article()})
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    _simulate_pre_ownership_import(store)

    topics.write_text("- [ ] 第一篇改题 <!-- inkloop:2026-12-02 -->\n", encoding="utf-8")
    _state(workspace, "2026-12-02", {"topic": "第一篇改题", "article": _article()})
    result = rebuild_legacy_import(workspace)
    assert result.rebuilt is True
    assert store.get_topic("legacy-topic-1").title == "第一篇改题"
    # 升级后的重建再次执行走正常归属守卫，幂等返回
    assert rebuild_legacy_import(workspace).already_imported is True


def test_upgrade_refuses_business_rows_and_modifications(tmp_path: Path) -> None:
    """旧库升级不凭前缀：新增业务行或业务修改都拒绝，且不改库内数据。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 第一篇\n", encoding="utf-8")
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    _simulate_pre_ownership_import(store)
    store.create_topic("legacy-custom", "调用方自建选题")
    topics.write_text("- [ ] 第一篇\n- [ ] 第二篇\n", encoding="utf-8")
    with pytest.raises(ValueError, match="不一致"):
        rebuild_legacy_import(workspace)
    assert store.get_topic("legacy-custom") is not None
    assert store.get_topic("legacy-topic-1").title == "第一篇"

    # 业务修改（废弃待写选题）同样拒绝升级
    with sqlite3.connect(store.path) as conn:
        conn.execute("DELETE FROM topics WHERE id = 'legacy-custom'")
    assert store.discard_pending("legacy-topic-1", 0) is not None
    with pytest.raises(ValueError, match="不一致"):
        rebuild_legacy_import(workspace)
    assert store.get_topic("legacy-topic-1").status == "discarded"


def test_import_rejects_wrong_article_field_types(tmp_path: Path) -> None:
    """旧稿件字段类型错误必须在导入时拒绝，不能留到审稿才失败。"""
    workspace = tmp_path / "workspace"
    _state(workspace, "2026-12-02", {"topic": "选题", "article": {**_article(), "body": 123}})
    with pytest.raises(ValueError, match="类型无效"):
        import_legacy_workspace(workspace)
    assert SqliteState(workspace).get_task("legacy-task-2026-12-02") is None
    _state(
        workspace,
        "2026-12-02",
        {"topic": "选题", "article": {**_article(), "references": [1]}},
    )
    with pytest.raises(ValueError, match="类型无效"):
        import_legacy_workspace(workspace)


def test_recheck_requires_source_topic_checked(tmp_path: Path) -> None:
    """旧版导入的未核销草稿：源选题未打勾时，两个同快照入口都必须拒绝。"""
    import hashlib
    import zipfile

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    # 源选题未打勾，但检查点已有草稿 ID（旧版导入器会记为 drafted）
    topics.write_text("- [ ] 已存稿 <!-- inkloop:2026-12-02 -->\n", encoding="utf-8")
    checkpoint = {"topic": "已存稿", "article": _article(), "draft_media_id": "draft-old"}
    _state(workspace, "2026-12-02", checkpoint)
    # 手工构造与当前源一致的备份和旧版遗留库
    members = {
        "topics.md": topics.read_bytes(),
        "out/2026-12-02/state.json": (workspace / "out" / "2026-12-02" / "state.json").read_bytes(),
    }
    digest = hashlib.sha256()
    for name, data in members.items():
        digest.update(name.encode("utf-8"))
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    (workspace / "migration").mkdir()
    backup_name = f"legacy-v1-{digest.hexdigest()}.zip"
    with zipfile.ZipFile(workspace / "migration" / backup_name, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    store = SqliteState(workspace)
    store.initialize()
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO topics(id, title, source, status, revision) "
            "VALUES ('legacy-topic-1', '已存稿', 'legacy', 'drafted', 1)"
        )
        conn.execute(
            "INSERT INTO tasks(id, day, topic_id, status) "
            "VALUES ('legacy-task-2026-12-02', '2026-12-02', 'legacy-topic-1', 'drafted')"
        )
        conn.execute(
            "INSERT INTO legacy_checkpoints(day, state_json) VALUES ('2026-12-02', ?)",
            (json.dumps(checkpoint, ensure_ascii=False, sort_keys=True),),
        )
        conn.execute(
            "INSERT INTO legacy_drafts(day, draft_media_id) VALUES ('2026-12-02', 'draft-old')"
        )
        conn.execute(
            "INSERT INTO legacy_migrations(id, backup_name, topics_count, tasks_count) "
            "VALUES ('v1', ?, 1, 1)",
            (backup_name,),
        )
    with pytest.raises(ValueError, match="核销"):
        import_legacy_workspace(workspace)
    with pytest.raises(ValueError, match="核销"):
        rebuild_legacy_import(workspace)


def test_rebuild_refuses_draft_regression(tmp_path: Path) -> None:
    """恢复较早检查点会使已存草稿任务倒退时，重建必须整笔拒绝。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [x] 已存稿 <!-- 2026-12-02 已存草稿 -->\n", encoding="utf-8")
    _state(
        workspace,
        "2026-12-02",
        {"topic": "已存稿", "article": _article(), "draft_media_id": "draft-old"},
    )
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    # 操作者恢复了较早的检查点：草稿 ID 消失，选题回到待审
    topics.write_text("- [ ] 已存稿 <!-- inkloop:2026-12-02 -->\n", encoding="utf-8")
    _state(workspace, "2026-12-02", {"topic": "已存稿", "article": _article()})
    with pytest.raises(ValueError, match="倒退"):
        rebuild_legacy_import(workspace)
    task = store.get_task("legacy-task-2026-12-02")
    assert task is not None
    assert task.status == "drafted"
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT draft_media_id FROM legacy_drafts").fetchone()[0] == "draft-old"


def test_rebuild_refuses_draft_rebound_to_other_topic(tmp_path: Path) -> None:
    """新快照把同一天的核销选题换成另一个时，重建不得把草稿改绑过去。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [x] 选题A <!-- 2026-12-02 已存草稿 -->\n", encoding="utf-8")
    _state(
        workspace,
        "2026-12-02",
        {"topic": "选题A", "article": _article(), "draft_media_id": "draft-old"},
    )
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    topics.write_text("- [x] 选题B <!-- 2026-12-02 已存草稿 -->\n", encoding="utf-8")
    _state(
        workspace,
        "2026-12-02",
        {"topic": "选题B", "article": _article(), "draft_media_id": "draft-old"},
    )
    with pytest.raises(ValueError, match="改绑"):
        rebuild_legacy_import(workspace)
    task = store.get_task("legacy-task-2026-12-02")
    assert task is not None
    assert task.topic_id == "legacy-topic-1"
    assert store.get_topic("legacy-topic-1").title == "选题A"


def test_upgrade_accepts_original_backup_with_bad_article_types(tmp_path: Path) -> None:
    """旧版导入过类型错误稿件时，归属升级按历史语义核验；重建仍拒绝坏数据。"""
    import hashlib
    import zipfile

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 选题 <!-- inkloop:2026-12-02 -->\n", encoding="utf-8")
    bad_article = {**_article(), "body": 123}
    checkpoint = {"topic": "选题", "article": bad_article}
    _state(workspace, "2026-12-02", checkpoint)
    # 手工构造旧版遗留库：body=123 的稿件已被写入
    members = {
        "topics.md": topics.read_bytes(),
        "out/2026-12-02/state.json": (workspace / "out" / "2026-12-02" / "state.json").read_bytes(),
    }
    digest = hashlib.sha256()
    for name, data in members.items():
        digest.update(name.encode("utf-8"))
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    (workspace / "migration").mkdir()
    backup_name = f"legacy-v1-{digest.hexdigest()}.zip"
    with zipfile.ZipFile(workspace / "migration" / backup_name, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    store = SqliteState(workspace)
    store.initialize()
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "INSERT INTO topics(id, title, source, status, revision) "
            "VALUES ('legacy-topic-1', '选题', 'legacy', 'awaiting_review', 1)"
        )
        conn.execute(
            "INSERT INTO tasks(id, day, topic_id, status) "
            "VALUES ('legacy-task-2026-12-02', '2026-12-02', 'legacy-topic-1', 'awaiting_review')"
        )
        conn.execute(
            "INSERT INTO article_versions(id, task_id, number, article_json) "
            "VALUES ('legacy-version-2026-12-02', 'legacy-task-2026-12-02', 1, ?)",
            (json.dumps(bad_article, ensure_ascii=False, sort_keys=True),),
        )
        conn.execute(
            "INSERT INTO legacy_checkpoints(day, state_json) VALUES ('2026-12-02', ?)",
            (json.dumps(checkpoint, ensure_ascii=False, sort_keys=True),),
        )
        conn.execute(
            "INSERT INTO legacy_migrations(id, backup_name, topics_count, tasks_count) "
            "VALUES ('v1', ?, 1, 1)",
            (backup_name,),
        )
    # 新增选题触发重建：升级核验通过，但当前快照仍含坏稿件时拒绝
    topics.write_text("- [ ] 选题 <!-- inkloop:2026-12-02 -->\n- [ ] 新选题\n", encoding="utf-8")
    with pytest.raises(ValueError, match="类型无效"):
        rebuild_legacy_import(workspace)
    # 修正当前稿件后重建成功
    _state(workspace, "2026-12-02", {"topic": "选题", "article": _article()})
    result = rebuild_legacy_import(workspace)
    assert result.rebuilt is True
    assert store.get_topic("legacy-topic-2").status == "pending"


def test_upgrade_accepts_original_backup_with_pending_flag(tmp_path: Path) -> None:
    """原备份含旧版待对账标记、当前快照已修正时，归属升级与重建应成功。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [x] 已存稿 <!-- 2026-12-02 已存草稿 -->\n", encoding="utf-8")
    _state(
        workspace,
        "2026-12-02",
        {"topic": "已存稿", "article": _article(), "draft_media_id": "draft-old"},
    )
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    # 模拟旧版导入：原备份的检查点带 draft_pending，但当时被记为 drafted
    backup = next((workspace / "migration").glob("legacy-v1-*.zip"))
    import zipfile

    with zipfile.ZipFile(backup) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    old_state = json.loads(members["out/2026-12-02/state.json"].decode("utf-8"))
    old_state["draft_pending"] = True
    members["out/2026-12-02/state.json"] = json.dumps(old_state, ensure_ascii=False).encode()
    import hashlib

    digest = hashlib.sha256()
    for name, data in members.items():
        digest.update(name.encode("utf-8"))
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    renamed = backup.with_name(f"legacy-v1-{digest.hexdigest()}.zip")
    with zipfile.ZipFile(renamed, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    backup.unlink()
    with sqlite3.connect(store.path) as conn:
        conn.execute("DELETE FROM legacy_rows")
        conn.execute("DELETE FROM legacy_baseline")
        conn.execute("UPDATE legacy_migrations SET backup_name = ?", (renamed.name,))
        conn.execute(
            "UPDATE legacy_checkpoints SET state_json = ? WHERE day = '2026-12-02'",
            (json.dumps(old_state, ensure_ascii=False, sort_keys=True),),
        )
    # 当前快照已修正（无待对账标记），新增一个待写选题触发重建
    topics.write_text("- [x] 已存稿 <!-- 2026-12-02 已存草稿 -->\n- [ ] 新选题\n", encoding="utf-8")
    result = rebuild_legacy_import(workspace)
    assert result.rebuilt is True
    assert store.get_task("legacy-task-2026-12-02").status == "drafted"
    assert store.get_topic("legacy-topic-2").status == "pending"


def test_upgrade_refuses_tampered_backup_content(tmp_path: Path) -> None:
    """备份内容被替换（即使重打包）时，名称摘要核验必须拒绝升级。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text("- [ ] 第一篇\n", encoding="utf-8")
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    _simulate_pre_ownership_import(store)
    backup = next((workspace / "migration").glob("legacy-v1-*.zip"))
    import zipfile

    with zipfile.ZipFile(backup) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    members["topics.md"] = "- [ ] 被篡改\n".encode()
    with zipfile.ZipFile(backup, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    (workspace / "topics.md").write_text("- [ ] 第一篇\n- [ ] 第二篇\n", encoding="utf-8")
    with pytest.raises(ValueError, match="摘要不一致"):
        rebuild_legacy_import(workspace)


def test_rebuild_preserves_caller_owned_legacy_prefixed_rows(tmp_path: Path) -> None:
    """调用方自建的 legacy- 前缀 ID 不是迁移行，重建不得删除。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 第一篇\n", encoding="utf-8")
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    store.create_topic("legacy-custom", "调用方自建选题")
    topics.write_text("- [ ] 第一篇\n- [ ] 第二篇\n", encoding="utf-8")

    with pytest.raises(ValueError, match="新业务"):
        rebuild_legacy_import(workspace)
    assert store.get_topic("legacy-custom") is not None
    assert store.get_topic("legacy-topic-1").title == "第一篇"


def test_rebuild_refuses_when_migrated_rows_were_modified(tmp_path: Path) -> None:
    """迁移行被业务操作改过（如废弃）时拒绝重建，防止决策丢失或状态倒退。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 第一篇\n", encoding="utf-8")
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    discarded = store.discard_pending("legacy-topic-1", 0)
    assert discarded is not None
    topics.write_text("- [ ] 第一篇\n- [ ] 第二篇\n", encoding="utf-8")

    with pytest.raises(ValueError, match="业务操作修改"):
        rebuild_legacy_import(workspace)
    topic = store.get_topic("legacy-topic-1")
    assert topic is not None
    assert topic.status == "discarded"


def test_rebuild_requires_previous_import(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text("- [ ] 第一篇\n", encoding="utf-8")

    with pytest.raises(ValueError, match="尚未导入"):
        rebuild_legacy_import(workspace)


def test_rebuild_refuses_when_new_business_rows_exist(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 第一篇\n", encoding="utf-8")
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    store.create_topic("new-topic", "迁移后的新选题")
    topics.write_text("- [ ] 第一篇\n- [ ] 第二篇\n", encoding="utf-8")

    with pytest.raises(ValueError, match="新业务"):
        rebuild_legacy_import(workspace)
    assert store.get_topic("legacy-topic-1").title == "第一篇"
    assert store.get_topic("new-topic") is not None
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM topics").fetchone()[0] == 2


def test_rebuild_refuses_when_legacy_rows_are_referenced(tmp_path: Path) -> None:
    """迁移行被人为接入审稿后不能重建覆盖。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 第一篇 <!-- inkloop:2026-12-02 -->\n", encoding="utf-8")
    _state(workspace, "2026-12-02", {"topic": "第一篇", "article": _article()})
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    store.record_review(
        "manual-review",
        "legacy-version-2026-12-02",
        "rejected",
        "account",
        expected_article_json=json.dumps(_article(), ensure_ascii=False, sort_keys=True),
    )
    topics.write_text("- [ ] 第一篇 <!-- inkloop:2026-12-02 -->\n- [ ] 第二篇\n", encoding="utf-8")

    # 审稿会推进任务/选题状态，基线守卫先发现业务修改；同样拒绝重建
    with pytest.raises(ValueError, match="业务操作修改"):
        rebuild_legacy_import(workspace)
    assert store.get_review("manual-review") is not None
    assert store.get_topic("legacy-topic-1").title == "第一篇"


def test_rebuild_is_atomic_on_invalid_new_snapshot(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 第一篇\n", encoding="utf-8")
    import_legacy_workspace(workspace)
    store = SqliteState(workspace)
    topics.write_text("- [ ] 第一篇\n", encoding="utf-8")
    _state(workspace, "2026-12-03", {"topic": "第二篇", "review_approved": True})

    with pytest.raises(ValueError, match="待投递"):
        rebuild_legacy_import(workspace)
    assert store.get_topic("legacy-topic-1").title == "第一篇"
    with sqlite3.connect(store.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_rebuild_cli_reports_failure_without_personal_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "topics.md").write_text("- [ ] personal-title\n", encoding="utf-8")
    monkeypatch.setenv("INKLOOP_WORKSPACE", str(workspace))

    def leaky_rebuild(_: Path) -> None:
        raise ValueError("重建冲突：personal-title 与 secret-token-123")

    monkeypatch.setattr(cli, "rebuild_legacy_import", leaky_rebuild)
    assert cli.main(["migrate-rebuild"]) == 1
    output = capsys.readouterr()
    assert "旧数据重建失败" in output.out
    assert "personal-title" not in output.out + output.err
    assert "secret-token-123" not in output.out + output.err


def test_rebuild_cli_reports_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    topics = workspace / "topics.md"
    topics.write_text("- [ ] 第一篇\n", encoding="utf-8")
    monkeypatch.setenv("INKLOOP_WORKSPACE", str(workspace))
    assert cli.main(["migrate-import"]) == 0
    capsys.readouterr()
    topics.write_text("- [ ] 第一篇\n- [ ] 第二篇\n", encoding="utf-8")

    assert cli.main(["migrate-rebuild"]) == 0
    assert "已重建迁移副本：2 个选题、0 个任务" in capsys.readouterr().out
    assert cli.main(["migrate-rebuild"]) == 0
    assert "无需重建" in capsys.readouterr().out
