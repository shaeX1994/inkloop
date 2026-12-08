from pathlib import Path
from typing import Any

import pytest

from inkloop import cli
from inkloop.core.daily import Busy
from inkloop.core.sqlite_state import SqliteState
from inkloop.redaction import clear_registered_secrets


@pytest.fixture(autouse=True)
def workspace_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    clear_registered_secrets()
    secrets = tmp_path / "home" / "secrets.toml"
    secrets.parent.mkdir()
    secrets.touch(mode=0o600)
    secrets.write_text(
        '[gemini]\napi_key = "g-key"\n[openai]\napi_key = "o-key"\n'
        '[wechat]\napp_id = "wx1"\napp_secret = "w-secret"\n',
        encoding="utf-8",
    )
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "settings.toml").write_text('[gemini]\nwriter_model = "gemini-x"\n', encoding="utf-8")
    monkeypatch.setenv("INKLOOP_SECRETS_FILE", str(secrets))
    monkeypatch.setenv("INKLOOP_WORKSPACE", str(ws))
    return ws


def test_review_approve_uses_explicit_reviewed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = tmp_path / "reviewed.md"
    reviewed.write_text("【标题】人工改过的标题\n【正文】\n人工改过的正文", encoding="utf-8")
    seen: dict[str, Any] = {}
    ws = tmp_path / "ws"

    def approve(workspace: Path, day: str, article: Any, account_id: str) -> tuple[str, str]:
        seen.update(workspace=workspace, day=day, article=article, account=account_id)
        return "delivery-1", day

    monkeypatch.setattr(cli, "approve_review_sqlite", approve)
    monkeypatch.setattr(cli, "_store_approved", lambda day: seen.setdefault("stored", day) and 0)

    assert cli.main(["review-approve", "2026-12-03", "--file", str(reviewed)]) == 0
    assert seen["workspace"] == ws
    assert seen["day"] == seen["stored"] == "2026-12-03"
    assert seen["article"].title == "人工改过的标题"
    assert seen["account"] == "wx1"


def test_review_approve_rejects_unparseable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = tmp_path / "bad.md"
    reviewed.write_text("没有文章结构", encoding="utf-8")
    monkeypatch.setattr(cli, "approve_review_sqlite", lambda *_: pytest.fail("should not approve"))
    assert cli.main(["review-approve", "2026-12-03", "--file", str(reviewed)]) == 1


def test_draft_retry_does_not_approve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "approve_review_sqlite", lambda *_: pytest.fail("should not approve"))
    monkeypatch.setattr(cli, "_store_approved", lambda day: 0 if day == "2026-12-03" else 1)
    assert cli.main(["draft-retry", "2026-12-03"]) == 0


def test_upload_resolve_requires_explicit_remote_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    ws = tmp_path / "ws"
    monkeypatch.setattr(cli, "_existing_delivery_for_day", lambda day: f"delivery-{day}")

    def resolve(
        workspace: Path,
        delivery_id: str,
        attempt_id: str,
        media_id: str | None,
        *,
        confirmed_absent: bool,
    ) -> None:
        seen.update(
            workspace=workspace,
            delivery=delivery_id,
            media_id=media_id,
            attempt_id=attempt_id,
            absent=confirmed_absent,
        )

    monkeypatch.setattr(cli, "resolve_delivery_upload", resolve)
    assert (
        cli.main(
            ["upload-resolve", "2026-12-03", "--attempt-id", "attempt-a", "--confirmed-absent"]
        )
        == 0
    )
    assert seen == {
        "workspace": ws,
        "delivery": "delivery-2026-12-03",
        "media_id": None,
        "attempt_id": "attempt-a",
        "absent": True,
    }


@pytest.mark.parametrize("command", ["upload-resolve", "draft-resolve"])
def test_resolve_requires_attempt_id(command: str) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main([command, "2026-12-03", "--confirmed-absent"])
    assert exc.value.code == 2


def test_review_commands_report_busy_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    reviewed = tmp_path / "reviewed.md"
    reviewed.write_text("【标题】人工标题\n【正文】\n人工正文", encoding="utf-8")

    def busy(*_args: object, **_kwargs: object) -> None:
        raise Busy("另一个任务正在运行")

    monkeypatch.setattr(cli, "approve_review_sqlite", busy)
    monkeypatch.setattr(cli, "_existing_delivery_for_day", lambda day: "delivery-1")
    monkeypatch.setattr(cli, "resolve_delivery_upload", busy)
    assert cli.main(["review-approve", "2026-12-03", "--file", str(reviewed)]) == 1
    assert (
        cli.main(
            ["upload-resolve", "2026-12-03", "--attempt-id", "attempt-a", "--confirmed-absent"]
        )
        == 1
    )
    output = capsys.readouterr().err
    assert "另一个任务正在运行" in output
    assert "Traceback" not in output


def test_delivery_status_reports_attempt_id_from_sqlite(
    workspace_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from inkloop.core.article import Article
    from inkloop.core.sqlite_state import SqliteState

    store = SqliteState(workspace_dir)
    store.initialize()
    store.create_topic("t1", "选题")
    task = store.claim_next("2026-12-03")
    assert task is not None
    store.save_version("v1", task.id, 1, Article("标题", "封面", "摘要", "正文"))
    assert store.transition(task.id, task.revision, "awaiting_review") is not None
    store.record_review("r1", "v1", "approved", "wx1")
    delivery = store.prepare_delivery("d1", "r1", "wx1")
    assert store.begin_upload(delivery.id, delivery.revision, "attempt-xyz") is not None

    assert cli.main(["delivery-status", "2026-12-03"]) == 0
    out = capsys.readouterr().out
    assert "upload_pending" in out
    assert "attempt-xyz" in out


def test_delivery_status_no_task(workspace_dir: Path) -> None:
    assert cli.main(["delivery-status", "2026-12-03"]) == 1


def _approved_without_delivery(workspace: Path) -> SqliteState:
    from inkloop.core.article import Article

    store = SqliteState(workspace)
    store.initialize()
    store.create_topic("t1", "选题")
    task = store.claim_next("2026-12-03")
    assert task is not None
    store.save_version("v1", task.id, 1, Article("标题", "封面", "摘要", "正文"))
    assert store.transition(task.id, task.revision, "awaiting_review") is not None
    store.record_review("r1", "v1", "approved", "wx1")
    return store


def test_manual_backfill_restores_canonical_article(workspace_dir: Path) -> None:
    """手动补建与自动入口同一守卫：文件缺失时恢复 canonical 再建投递。"""
    store = _approved_without_delivery(workspace_dir)
    delivery_id = cli._delivery_for_day("2026-12-03")
    version = store.get_version("v1")
    assert version is not None
    article_file = workspace_dir / "out" / "2026-12-03" / "article.md"
    assert article_file.read_text(encoding="utf-8") == version.article.to_text()
    task = store.get_task_by_day("2026-12-03")
    assert task is not None
    assert store.delivery_for_task(task.id) is not None
    # 幂等：再取返回同一投递
    assert cli._delivery_for_day("2026-12-03") == delivery_id


def test_resolve_command_never_backfills_delivery(workspace_dir: Path) -> None:
    """对账命令只查已有投递：无投递时拒绝，不产生未来可发送的补建副作用。"""
    store = _approved_without_delivery(workspace_dir)
    assert (
        cli.main(
            ["upload-resolve", "2026-12-03", "--attempt-id", "attempt-a", "--confirmed-absent"]
        )
        == 1
    )
    task = store.get_task_by_day("2026-12-03")
    assert task is not None
    assert store.delivery_for_task(task.id) is None  # 拒绝的命令不创建投递
    assert not (workspace_dir / "out" / "2026-12-03" / "article.md").exists()


def test_manual_backfill_keeps_human_edit_and_refuses(workspace_dir: Path) -> None:
    """人工改稿与批准稿不一致：手动补建保留文件、不建投递、明确报错。"""
    store = _approved_without_delivery(workspace_dir)
    out_dir = workspace_dir / "out" / "2026-12-03"
    out_dir.mkdir(parents=True)
    article_file = out_dir / "article.md"
    article_file.write_text("人工修改过的内容", encoding="utf-8")
    with pytest.raises(ValueError, match="冲突"):
        cli._delivery_for_day("2026-12-03")
    assert article_file.read_text(encoding="utf-8") == "人工修改过的内容"
    task = store.get_task_by_day("2026-12-03")
    assert task is not None
    assert store.delivery_for_task(task.id) is None
