import subprocess

import pytest

from inkloop import cli


def _xml(*, task_enabled: bool = True, trigger_enabled: bool = True, daily: bool = True) -> bytes:
    task = "true" if task_enabled else "false"
    trigger = "true" if trigger_enabled else "false"
    argument = "/c uv run inkloop daily" if daily else "/c uv run inkloop doctor"
    return (
        '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        f"<Triggers><CalendarTrigger><Enabled>{trigger}</Enabled></CalendarTrigger></Triggers>"
        f"<Settings><Enabled>{task}</Enabled></Settings>"
        f"<Actions><Exec><Command>cmd.exe</Command><Arguments>{argument}</Arguments></Exec></Actions>"
        "</Task>"
    ).encode()


@pytest.mark.parametrize(
    ("task_enabled", "trigger_enabled", "daily"),
    [(False, True, True), (True, False, True), (True, True, False)],
)
def test_preflight_rejects_task_that_will_not_run_daily(
    monkeypatch: pytest.MonkeyPatch, task_enabled: bool, trigger_enabled: bool, daily: bool
) -> None:
    monkeypatch.setattr(cli.sys, "platform", "win32")
    output = _xml(task_enabled=task_enabled, trigger_enabled=trigger_enabled, daily=daily)
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, stdout=output),
    )
    assert not cli._check_schedule()[0]


def test_preflight_accepts_enabled_daily_task(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, stdout=_xml()),
    )
    assert cli._check_schedule()[0]
