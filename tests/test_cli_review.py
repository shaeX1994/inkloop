from pathlib import Path
from typing import Any

import pytest

from inkloop import cli
from inkloop.core.daily import Busy


def test_review_approve_uses_explicit_reviewed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = tmp_path / "reviewed.md"
    reviewed.write_text("【标题】人工改过的标题\n【正文】\n人工改过的正文", encoding="utf-8")
    seen: dict[str, Any] = {}
    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)

    def approve(workspace: Path, day: str, article: Any) -> None:
        seen.update(workspace=workspace, day=day, article=article)

    monkeypatch.setattr(cli, "approve_review", approve)
    monkeypatch.setattr(cli, "_store_approved", lambda day: seen.setdefault("stored", day) and 0)

    assert cli.main(["review-approve", "2026-12-03", "--file", str(reviewed)]) == 0
    assert seen["workspace"] == tmp_path
    assert seen["day"] == seen["stored"] == "2026-12-03"
    assert seen["article"].title == "人工改过的标题"


def test_review_approve_rejects_unparseable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = tmp_path / "bad.md"
    reviewed.write_text("没有文章结构", encoding="utf-8")
    monkeypatch.setattr(cli, "approve_review", lambda *_: pytest.fail("should not approve"))
    assert cli.main(["review-approve", "2026-12-03", "--file", str(reviewed)]) == 1


def test_draft_retry_does_not_approve(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "approve_review", lambda *_: pytest.fail("should not approve"))
    monkeypatch.setattr(cli, "_store_approved", lambda day: 0 if day == "2026-12-03" else 1)
    assert cli.main(["draft-retry", "2026-12-03"]) == 0


def test_upload_resolve_requires_explicit_remote_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(cli, "workspace_path", lambda: tmp_path)

    def resolve(
        workspace: Path, day: str, media_id: str | None, attempt_id: str, *, confirmed_absent: bool
    ) -> None:
        seen.update(
            workspace=workspace,
            day=day,
            media_id=media_id,
            attempt_id=attempt_id,
            absent=confirmed_absent,
        )

    monkeypatch.setattr(cli, "resolve_upload", resolve)
    assert (
        cli.main(
            ["upload-resolve", "2026-12-03", "--attempt-id", "attempt-a", "--confirmed-absent"]
        )
        == 0
    )
    assert seen == {
        "workspace": tmp_path,
        "day": "2026-12-03",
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

    monkeypatch.setattr(cli, "approve_review", busy)
    monkeypatch.setattr(cli, "resolve_upload", busy)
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
