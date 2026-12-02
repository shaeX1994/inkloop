"""命令行入口。"""

from __future__ import annotations

import argparse
import logging
import subprocess
import sys

from inkloop import __version__
from inkloop.adapters.llm import GeminiWriter, OpenAIJudge
from inkloop.adapters.wechat import WeChatClient
from inkloop.config import (
    ConfigError,
    Secrets,
    Settings,
    load_secrets,
    load_settings,
    secrets_path,
    workspace_path,
)
from inkloop.core.cover import find_songti
from inkloop.core.daily import find_unfinished, next_topic, run_daily
from inkloop.redaction import redact, setup_logging

log = logging.getLogger("inkloop")


def _out(text: str) -> None:
    """CLI 输出统一走脱敏。"""
    print(redact(text))


def cmd_doctor(_: argparse.Namespace) -> int:
    """自检：只报告各项是否已配置，绝不输出任何密钥值。"""
    ok = True
    _out(f"inkloop {__version__}")
    _out(f"工作区: {workspace_path()}")
    _out(f"密钥文件: {secrets_path()}")

    try:
        settings = load_settings()
        _out(f"[ok] settings 已加载，每日写稿时间 {settings.schedule.write_time}")
    except ConfigError as e:
        ok = False
        _out(f"[x] {e}")

    try:
        secrets = load_secrets()
        for name, present in secrets.configured_sections().items():
            _out(f"[{'ok' if present else '--'}] {name}: {'已配置' if present else '未配置'}")
    except ConfigError as e:
        ok = False
        _out(f"[x] {e}")

    return 0 if ok else 1


def _utf8_stdio() -> None:
    """Windows 计划任务把输出重定向到文件时默认是 GBK，遇到生僻字会崩，统一改 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def _wechat_client(secrets: Secrets, settings: Settings) -> WeChatClient | None:
    if secrets.wechat is None:
        return None
    return WeChatClient(secrets.wechat.app_id, secrets.wechat.app_secret, settings.wechat.proxy)


def cmd_wechat_check(_: argparse.Namespace) -> int:
    """连通性检查：取 token 并查询草稿数量，不写入任何内容。"""
    try:
        settings, secrets = load_settings(), load_secrets()
        client = _wechat_client(secrets, settings)
        if client is None:
            _out("[x] secrets.toml 里没有 [wechat]")
            return 1
        _out(f"[ok] 公众号接口可用，草稿箱现有 {client.draft_count()} 篇")
    except Exception as e:  # noqa: BLE001 - 自检命令：任何失败都转成可读提示，不抛栈
        _out(f"[x] {e}")
        return 1
    return 0


TASK_NAME = "inkloop-daily"


def _check_schedule() -> tuple[bool, str]:
    """Windows 上确认计划任务确实注册了（昨晚就是因为没注册而整晚没跑）。"""
    if sys.platform != "win32":
        return True, "非 Windows，跳过计划任务检查"
    try:
        r = subprocess.run(  # noqa: S603 - 固定参数，不拼接外部输入
            ["schtasks", "/query", "/tn", TASK_NAME],  # noqa: S607 - 系统自带命令
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"无法查询计划任务：{type(e).__name__}"
    if r.returncode != 0:
        return False, f"计划任务 {TASK_NAME} 不存在，夜里不会运行"
    return True, f"计划任务 {TASK_NAME} 已注册"


def cmd_preflight(_: argparse.Namespace) -> int:
    """无人值守运行前的检查清单：全部 [ok] 才能放心离开。"""
    checks: list[tuple[bool, str]] = []
    try:
        settings, secrets = load_settings(), load_secrets()
    except ConfigError as e:
        _out(f"[x] 配置：{e}")
        return 1
    missing = [k for k in ("gemini", "openai", "wechat") if getattr(secrets, k) is None]
    checks.append(
        (not missing, "密钥段齐全" if not missing else f"缺少密钥段：{'、'.join(missing)}")
    )
    client = _wechat_client(secrets, settings)
    if client is not None:
        try:
            checks.append((True, f"公众号接口可用（草稿箱 {client.draft_count()} 篇）"))
        except Exception as e:  # noqa: BLE001 - 自检命令：任何失败都转成可读提示
            checks.append((False, f"公众号接口：{e}"))
    checks.append(
        (find_songti() is not None, "找到宋体字体" if find_songti() else "没有中文宋体，封面会失败")
    )
    ws = workspace_path()
    has_work = next_topic(ws / "topics.md") is not None or find_unfinished(ws / "out") is not None
    checks.append((has_work, "有待写选题或未完成任务" if has_work else "topics.md 里没有待写选题"))
    checks.append(_check_schedule())
    for ok, msg in checks:
        _out(f"[{'ok' if ok else 'x'}] {msg}")
    return 0 if all(ok for ok, _ in checks) else 1


def cmd_daily(_: argparse.Namespace) -> int:
    """每日任务，可重复执行。"""
    try:
        settings, secrets = load_settings(), load_secrets()
    except ConfigError as e:
        log.error("%s", e)  # noqa: TRY400 - ConfigError 已是可读提示，堆栈无用且可能更长
        return 1
    if secrets.gemini is None or secrets.openai is None:
        log.error("secrets.toml 需要 [gemini] 和 [openai] 两段")
        return 1
    try:
        writer = GeminiWriter(
            secrets.gemini.api_key, settings.gemini.writer_model, secrets.gemini.base_url
        )
        judge = OpenAIJudge(
            secrets.openai.api_key, settings.openai.judge_model, secrets.openai.base_url
        )
    except ValueError as e:
        log.error("模型接入配置不合法：%s", e)  # noqa: TRY400 - 配置错误给可读提示即可
        return 1
    try:
        result = run_daily(
            workspace_path(),
            writer=writer,
            judge=judge,
            publisher=_wechat_client(secrets, settings),
            timezone=settings.schedule.timezone,
            author=settings.wechat.author,
            max_rounds=min(settings.pipeline.max_self_revise_rounds, 2),
            min_gain=settings.pipeline.min_score_gain,
        )
    except Exception:
        log.exception("每日任务异常退出")
        return 1
    ok = {"done", "already_done", "no_topic", "busy"}
    level = logging.INFO if result.status in ok else logging.ERROR
    log.log(level, "[%s] %s", result.status, result.message)
    return 0 if level == logging.INFO else 2


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    setup_logging()
    parser = argparse.ArgumentParser(prog="inkloop")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="检查配置（不输出密钥）").set_defaults(func=cmd_doctor)
    sub.add_parser("wechat-check", help="检查公众号接口连通性").set_defaults(func=cmd_wechat_check)
    sub.add_parser("preflight", help="无人值守运行前的检查清单").set_defaults(func=cmd_preflight)
    sub.add_parser("daily", help="写今天的文章并存入草稿箱（可重复执行）").set_defaults(
        func=cmd_daily
    )
    args = parser.parse_args(argv)
    rc: int = args.func(args)
    return rc


if __name__ == "__main__":
    sys.exit(main())
