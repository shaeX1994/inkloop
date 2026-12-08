"""命令行入口。"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import ImageFont

from inkloop import __version__
from inkloop.adapters.feishu import FeishuNotifier, public_ip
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
from inkloop.core.article import ArticleError, parse_article
from inkloop.core.cover import find_songti
from inkloop.core.daily import Busy, DailyResult
from inkloop.core.sqlite_daily import run_daily_sqlite
from inkloop.core.sqlite_import import import_legacy_workspace, rebuild_legacy_import
from inkloop.core.sqlite_migration import create_legacy_backup
from inkloop.core.sqlite_publish import (
    backfill_approved_delivery,
    publish_delivery,
    resolve_delivery_draft,
    resolve_delivery_upload,
    retry_approved_deliveries,
)
from inkloop.core.sqlite_review import approve_review_sqlite
from inkloop.core.sqlite_state import SqliteState
from inkloop.redaction import redact, setup_logging

log = logging.getLogger("inkloop")


def _out(text: str) -> None:
    """CLI 输出统一走脱敏。"""
    print(redact(text))


def cmd_migration_backup(_: argparse.Namespace) -> int:
    try:
        backup = create_legacy_backup(workspace_path())
    except (Busy, OSError, ValueError) as error:
        log.error(  # noqa: TRY400 - 异常详情可能包含个人数据
            "旧数据备份失败（%s）", type(error).__name__
        )
        _out("旧数据备份失败，请检查工作区和日志")
        return 1
    _out(f"旧数据已备份：{backup}")
    return 0


def cmd_migration_import(_: argparse.Namespace) -> int:
    try:
        result = import_legacy_workspace(workspace_path())
    except Exception as error:  # noqa: BLE001 - 迁移边界统一报告，避免回显个人数据
        log.error(  # noqa: TRY400 - 异常详情可能包含个人数据
            "旧数据导入失败（%s）", type(error).__name__
        )
        _out("旧数据导入失败，请检查工作区和日志")
        return 1
    _out(f"已导入旧数据：{result.topics} 个选题、{result.tasks} 个任务")
    return 0


def cmd_migration_rebuild(_: argparse.Namespace) -> int:
    try:
        result = rebuild_legacy_import(workspace_path())
    except Exception as error:  # noqa: BLE001 - 迁移边界统一报告，避免回显个人数据
        log.error(  # noqa: TRY400 - 异常详情可能包含个人数据
            "旧数据重建失败（%s）", type(error).__name__
        )
        _out("旧数据重建失败，请确认旧流程已停止并检查工作区和日志")
        return 1
    if result.already_imported:
        _out(f"旧数据与迁移快照一致，无需重建：{result.topics} 个选题、{result.tasks} 个任务")
    else:
        _out(f"已重建迁移副本：{result.topics} 个选题、{result.tasks} 个任务")
    return 0


def _safe_article_id(out_dir: Path | None) -> str | None:
    """从 out_dir 提取安全、稳定的稿件标识，只保留安全的 ASCII 字符。"""
    if out_dir is None:
        return None
    token = re.sub(r"[^A-Za-z0-9_-]", "_", out_dir.name).strip("_")[:64]
    return token or None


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


def _runs_daily(command: str, arguments: str) -> bool:
    executable = Path(command.strip().strip('"').replace("\\", "/")).name.lower()
    args = arguments.strip()
    if executable in {"inkloop", "inkloop.exe"}:
        return args == "daily"
    if executable in {"uv", "uv.exe"}:
        return args == "run inkloop daily"
    if executable in {"cmd", "cmd.exe"}:
        if args[:2].lower() != "/c" or not args[2:3].isspace():
            return False
        shell_command = args[2:].strip()
        candidates = [shell_command]
        if shell_command.startswith('"') and shell_command.endswith('"'):
            candidates.append(shell_command[1:-1])
        for candidate in candidates:
            if candidate.startswith('"'):
                end = candidate.find('"', 1)
                if end == -1:
                    continue
                program, rest = candidate[1:end], candidate[end + 1 :]
            else:
                try:
                    program, rest = candidate.split(maxsplit=1)
                except ValueError:
                    continue
                if any(char in program for char in "&|<>^()"):
                    continue
            if program.replace("\\", "/").rsplit("/", 1)[-1].lower() in {
                "uv",
                "uv.exe",
            } and rest.split() == [
                "run",
                "inkloop",
                "daily",
            ]:
                return True
    return False


def _check_schedule() -> tuple[bool, str]:
    """Windows 上确认计划任务已启用，且动作会运行 daily。"""
    if sys.platform != "win32":
        return True, "非 Windows，跳过计划任务检查"
    try:
        r = subprocess.run(  # noqa: S603 - 固定参数，不拼接外部输入
            ["schtasks", "/query", "/tn", TASK_NAME, "/xml"],  # noqa: S607 - 系统自带命令
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"无法查询计划任务：{type(e).__name__}"
    if r.returncode != 0:
        return False, f"计划任务 {TASK_NAME} 不存在，夜里不会运行"
    return _validate_schedule_xml(r.stdout)


def _validate_schedule_xml(raw: bytes) -> tuple[bool, str]:
    try:
        root = ET.fromstring(raw.decode("utf-8", errors="replace"))  # noqa: S314 - 本机 schtasks 输出
    except (AttributeError, ET.ParseError):
        return False, f"无法解析计划任务 {TASK_NAME} 的定义"
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    if root.findtext("t:Settings/t:Enabled", "true", ns).lower() == "false":
        return False, f"计划任务 {TASK_NAME} 已禁用"
    triggers = root.findall("t:Triggers/*", ns)
    if not triggers or all(
        t.findtext("t:Enabled", "true", ns).lower() == "false" for t in triggers
    ):
        return False, f"计划任务 {TASK_NAME} 没有启用的触发器"
    actions = root.findall("t:Actions/t:Exec", ns)
    if not any(
        _runs_daily(a.findtext("t:Command", "", ns), a.findtext("t:Arguments", "", ns))
        for a in actions
    ):
        return False, f"计划任务 {TASK_NAME} 的动作不是 inkloop daily"
    return True, f"计划任务 {TASK_NAME} 已启用"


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
    if secrets.gemini is not None and secrets.openai is not None:
        try:
            GeminiWriter(
                secrets.gemini.api_key, settings.gemini.writer_model, secrets.gemini.base_url
            )
            OpenAIJudge(
                secrets.openai.api_key, settings.openai.judge_model, secrets.openai.base_url
            )
        except ValueError as e:
            checks.append((False, f"模型接入配置：{e}"))
        else:
            checks.append((True, "模型接入地址格式有效（凭据与模型尚未探测）"))
    alert_ready = secrets.feishu is not None and settings.feishu.alert_receive_id is not None
    checks.append((alert_ready, "飞书告警目标已配置" if alert_ready else "飞书告警未配置"))
    client = _wechat_client(secrets, settings)
    if client is not None:
        try:
            checks.append((True, f"公众号接口可用（草稿箱 {client.draft_count()} 篇）"))
        except Exception as e:  # noqa: BLE001 - 自检命令：任何失败都转成可读提示
            checks.append((False, f"公众号接口：{e}"))
    font_path = find_songti()
    font_ready = False
    if font_path is not None:
        try:
            ImageFont.truetype(str(font_path), size=96)
            font_ready = True
        except OSError:
            pass
    checks.append((font_ready, "找到宋体字体" if font_ready else "没有可用的中文宋体，封面会失败"))
    ws = workspace_path()
    store = SqliteState(ws)
    store.initialize()
    has_topic = store.next_pending_topic() is not None
    checks.append((has_topic, "有待写选题" if has_topic else "SQLite 里没有待写选题"))
    pending = store.pending_review_count()
    room = pending < settings.pipeline.max_pending_review
    checks.append(
        (
            room,
            f"待审稿 {pending} 篇，低于上限" if room else f"待审稿 {pending} 篇，已达积压上限",
        )
    )
    checks.append(_check_schedule())
    for ok, msg in checks:
        _out(f"[{'ok' if ok else 'x'}] {msg}")
    return 0 if all(ok for ok, _ in checks) else 1


# 这些状态表示今日任务正常结束或无需告警，不应触发无人值守失败告警。
_NON_ALERT_STATUSES = frozenset({"done", "already_done", "awaiting_review", "busy", "no_topic"})


def cmd_daily(_: argparse.Namespace) -> int:
    """每日任务，可重复执行。"""
    try:
        settings, secrets = load_settings(), load_secrets()
    except ConfigError as e:
        log.error("%s", e)  # noqa: TRY400 - ConfigError 已是可读提示，堆栈无用且可能更长
        return 1
    try:
        SqliteState(workspace_path()).initialize()
        retries = retry_approved_deliveries(
            workspace_path(), _wechat_client(secrets, settings), author=settings.wechat.author
        )
        retry_failed = False
        for retry in retries:
            retry_failed |= _report_publish_result(retry, settings, secrets) != 0
    except Exception:
        log.exception("重试已审核稿异常退出")
        _alert_unattended_failure(settings, secrets, "retry", "exception")
        return 1

    if secrets.gemini is None or secrets.openai is None:
        missing_sections = []
        if secrets.gemini is None:
            missing_sections.append("gemini")
        if secrets.openai is None:
            missing_sections.append("openai")
        missing_text = "、".join(missing_sections)
        log.error("secrets.toml 缺少模型配置：%s", missing_text)
        if secrets.feishu is not None and settings.feishu.alert_receive_id is not None:
            _alert_unattended_failure(
                settings,
                secrets,
                "config",
                "missing_model",
                display_detail="缺少模型配置",
            )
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
        _alert_unattended_failure(
            settings, secrets, "config", "invalid_model", display_detail="模型接入配置不合法"
        )
        return 1
    try:
        result = run_daily_sqlite(
            workspace_path(),
            writer=writer,
            judge=judge,
            timezone=settings.schedule.timezone,
            max_rounds=min(settings.pipeline.max_self_revise_rounds, 2),
            min_gain=settings.pipeline.min_score_gain,
            max_pending_review=settings.pipeline.max_pending_review,
        )
    except Exception:
        log.exception("每日任务异常退出")
        _alert_unattended_failure(settings, secrets, "daily", "exception")
        return 1
    recovery_failed = False
    for failure in result.recovery_failures:
        recovery_failed = True
        _alert_unattended_failure(
            settings,
            secrets,
            "daily",
            "recovery",
            task_date=failure.out_dir.name if failure.out_dir else None,
            article_id=_safe_article_id(failure.out_dir),
        )
    ok = {"done", "already_done", "awaiting_review", "review_backlog", "no_topic", "busy"}
    if result.status == "review_backlog":
        _alert_review_backlog(settings, secrets)
    if result.status not in ok:
        _alert_unattended_failure(settings, secrets, "daily", result.status)
    level = logging.INFO if result.status in ok else logging.ERROR
    log.log(level, "[%s] %s", result.status, result.message)
    return 0 if level == logging.INFO and not retry_failed and not recovery_failed else 2


def _delivery_for_day(day: str) -> str:
    store = SqliteState(workspace_path())
    task = store.get_task_by_day(day)
    if task is None:
        raise ValueError("该日期没有任务")
    delivery = store.delivery_for_task(task.id)
    if delivery is None:
        # 已批准但缺投递（崩溃恢复）：按原批准账号幂等补建；
        # 与自动入口同一守卫——先恢复 canonical，人工改稿冲突时不建投递
        approved = store.approved_review_for_task(task.id)
        if approved is None:
            raise ValueError("该日期没有已批准的投递")
        delivery = backfill_approved_delivery(store, approved.id)
    return delivery.id


def _store_approved(day: str) -> int:
    try:
        settings, secrets = load_settings(), load_secrets()
    except ConfigError as e:
        log.error("无法存入已审核稿：%s", e)  # noqa: TRY400 - 配置错误只需可读提示
        return 1
    except ValueError as e:
        log.error("无法存入已审核稿：%s", e)  # noqa: TRY400 - 输入错误只需可读提示
        return 1

    try:
        delivery_id = _delivery_for_day(day)
        result = publish_delivery(
            workspace_path(),
            delivery_id,
            _wechat_client(secrets, settings),
            author=settings.wechat.author,
        )
    except (ConfigError, ValueError) as e:
        log.error("无法存入已审核稿：%s", e)  # noqa: TRY400 - 配置或输入错误只需可读提示
        return 1
    except Exception:
        log.exception("存入已审核稿异常退出")
        _alert_unattended_failure(settings, secrets, "publish", "exception", task_date=day)
        return 1
    return _report_publish_result(result, settings, secrets, day=day)


def _report_publish_result(
    result: DailyResult,
    settings: Settings,
    secrets: Secrets,
    *,
    day: str | None = None,
) -> int:
    if result.status == "ip_unlisted":
        _alert_ip_unlisted(settings, secrets)
        level = logging.ERROR
        log.log(level, "[%s] %s", result.status, result.message)
        return 2

    if result.status in _NON_ALERT_STATUSES:
        level = logging.INFO
    else:
        out_dir = result.out_dir
        out_name = out_dir.name if out_dir is not None else None
        out_date = out_name if out_name and re.fullmatch(r"\d{4}-\d{2}-\d{2}", out_name) else None
        parent_name = out_dir.parent.name if out_dir is not None else None
        parent_date = (
            parent_name if parent_name and re.fullmatch(r"\d{4}-\d{2}-\d{2}", parent_name) else None
        )
        task_date = day or out_date or parent_date
        article_id = None if out_date else _safe_article_id(out_dir)
        extra_detail = None
        if result.delivery_id:
            # 结构化投递身份：不同投递分别告警，同一投递同一次尝试仍去重
            article_id = f"{result.delivery_id}:{result.attempt_id or ''}"
            extra_detail = (
                f"{result.delivery_stage or '远端写入'}待核对，"
                f"尝试 ID {result.attempt_id or '未知'}"
            )
        _alert_unattended_failure(
            settings,
            secrets,
            "publish",
            result.status,
            task_date=task_date,
            article_id=article_id,
            extra_detail=extra_detail,
        )
        level = logging.ERROR

    log.log(level, "[%s] %s", result.status, result.message)
    return 0 if level == logging.INFO else 2


def _alert_unattended_failure(
    settings: Settings,
    secrets: Secrets,
    category: str,
    detail: str,
    *,
    task_date: str | None = None,
    display_detail: str | None = None,
    article_id: str | None = None,
    extra_detail: str | None = None,
) -> None:
    """无人值守普通失败告警：稳定事件键按事件逐条去重，发送失败只记录不改变任务结果。"""
    if secrets.feishu is None or settings.feishu.alert_receive_id is None:
        log.error("无人值守失败但飞书告警未配置，跳过发送")
        return
    today = datetime.now(ZoneInfo(settings.schedule.timezone)).date().isoformat()
    event_date = task_date or today
    event_key = f"{category}:{event_date}:{detail}"
    if article_id:
        event_key = f"{event_key}:{article_id}"
    displayed_detail = display_detail if display_detail is not None else detail
    message = f"inkloop：无人值守任务失败（{category}），日期 {event_date}，状态 {displayed_detail}"
    if article_id:
        message += f"，稿件 {article_id}"
    if extra_detail:
        message += f"；{extra_detail}"
    message += "。请检查配置或 API。"
    try:
        _send_alert_once(
            settings,
            secrets,
            marker_name=".unattended_failure_alert.json",
            event_key=event_key,
            message=message,
        )
    except Exception:
        log.exception("飞书无人值守失败告警发送失败")


def _alert_ip_unlisted(settings: Settings, secrets: Secrets) -> None:
    """按公众号与公网 IP 去重；告警失败不把稿件标成已存草稿。"""
    if secrets.wechat is None:
        log.error("公众号 IP 白名单失效，但公众号配置缺失")
        return
    try:
        try:
            ip = public_ip(settings.wechat.proxy)
        except Exception:
            log.exception("无法获取当前公网 IP；仍尝试发送飞书告警")
            ip = "未能自动查询"
        _send_alert_once(
            settings,
            secrets,
            marker_name=".wechat_ip_alert.json",
            event_key=f"wechat-40164:{secrets.wechat.app_id}:{ip}",
            message=(
                "inkloop：公众号接口 IP 白名单失效（40164）。"
                f"请将公网 IP {ip} 加入白名单；已审核稿保留待重试。"
            ),
        )
    except Exception:
        log.exception("飞书 IP 白名单告警发送失败")


def _alert_review_backlog(settings: Settings, secrets: Secrets) -> None:
    pending = SqliteState(workspace_path()).pending_review_count()
    today = datetime.now(ZoneInfo(settings.schedule.timezone)).date().isoformat()
    try:
        _send_alert_once(
            settings,
            secrets,
            marker_name=".review_backlog_alert.json",
            event_key=f"review-backlog:{today}:{pending}",
            message=f"inkloop：待人工审稿已有 {pending} 篇，已暂停领取新选题；请审稿后恢复。",
        )
    except Exception:
        log.exception("飞书待审积压告警发送失败")


def _send_alert_once(
    settings: Settings, secrets: Secrets, *, marker_name: str, event_key: str, message: str
) -> None:
    target = settings.feishu.alert_receive_id
    if secrets.feishu is None or target is None:
        raise ConfigError("飞书告警未配置")

    identity = (
        marker_name,
        event_key,
        secrets.feishu.app_id,
        target,
        settings.feishu.alert_receive_id_type,
    )
    digest = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()[:16]
    marker_dir = workspace_path() / "out" / "alert-markers"
    marker = marker_dir / f"{digest}.json"

    if marker.is_file():
        try:
            previous = json.loads(marker.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            previous = None
        if isinstance(previous, dict) and previous.get("event_key") == event_key:
            return

    notifier = FeishuNotifier(secrets.feishu.app_id, secrets.feishu.app_secret)
    message_id = notifier.send_text(
        target,
        settings.feishu.alert_receive_id_type,
        message,
        event_key=event_key,
    )
    marker_dir.mkdir(parents=True, exist_ok=True)
    temp = marker.with_name(f".{marker.name}.tmp")
    temp.write_text(
        json.dumps({"event_key": event_key, "message_id": message_id}), encoding="utf-8"
    )
    temp.replace(marker)


def cmd_review_approve(args: argparse.Namespace) -> int:
    """明确批准人工修订稿，然后尝试存入公众号草稿箱。"""
    try:
        secrets = load_secrets()
        reviewed = parse_article(Path(args.file).read_text(encoding="utf-8"))
        if secrets.wechat is None:
            raise ValueError("缺少公众号配置，无法绑定批准账号")
        approve_review_sqlite(workspace_path(), args.day, reviewed, secrets.wechat.app_id)
    except (ConfigError, OSError, ValueError, ArticleError, Busy) as e:
        log.error("无法批准审稿：%s", e)  # noqa: TRY400 - 输入错误只需可读提示
        return 1
    return _store_approved(args.day)


def cmd_draft_retry(args: argparse.Namespace) -> int:
    """仅重试已人工批准的稿件。"""
    return _store_approved(args.day)


def _existing_delivery_for_day(day: str) -> str:
    """只查已有投递，绝不补建：对账命令即使拒绝也不改变未来投递行为。"""
    store = SqliteState(workspace_path())
    task = store.get_task_by_day(day)
    if task is None:
        raise ValueError("该日期没有任务")
    delivery = store.delivery_for_task(task.id)
    if delivery is None:
        raise ValueError("该日期没有投递记录；如需补建请运行 draft-retry")
    return delivery.id


def _resolve_pending(args: argparse.Namespace, *, upload: bool) -> int:
    resolve = resolve_delivery_upload if upload else resolve_delivery_draft
    kind = "封面素材" if upload else "公众号草稿"
    try:
        delivery_id = _existing_delivery_for_day(args.day)
        resolve(
            workspace_path(),
            delivery_id,
            args.attempt_id,
            args.media_id,
            confirmed_absent=args.confirmed_absent,
        )
    except (OSError, ValueError, Busy) as e:
        log.error("%s对账失败：%s", kind, e)  # noqa: TRY400 - 输入错误只需可读提示
        return 1
    log.info("%s对账已记录；需要时运行 draft-retry", kind)
    return 0


def cmd_delivery_status(args: argparse.Namespace) -> int:
    """输出某日投递的当前状态与待对账尝试 ID（SQLite 为唯一来源）。"""
    try:
        store = SqliteState(workspace_path())
        store.initialize()
        task = store.get_task_by_day(args.day)
        if task is None:
            _out(f"{args.day} 没有任务")
            return 1
        delivery = store.delivery_for_task(task.id)
        if delivery is None:
            _out(f"{args.day} 没有投递记录")
            return 1
    except (OSError, ValueError) as e:
        log.error("查询投递状态失败：%s", e)  # noqa: TRY400 - 输入错误只需可读提示
        return 1
    _out(f"{args.day} 投递状态：{delivery.status}")
    if delivery.upload_attempt_id:
        _out(f"待核对封面上传尝试 ID：{delivery.upload_attempt_id}")
    if delivery.draft_attempt_id:
        _out(f"待核对草稿提交尝试 ID：{delivery.draft_attempt_id}")
    return 0


def cmd_upload_resolve(args: argparse.Namespace) -> int:
    return _resolve_pending(args, upload=True)


def cmd_draft_resolve(args: argparse.Namespace) -> int:
    return _resolve_pending(args, upload=False)


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    setup_logging()
    parser = argparse.ArgumentParser(prog="inkloop")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="检查配置（不输出密钥）").set_defaults(func=cmd_doctor)
    sub.add_parser("migrate-backup", help="备份旧选题和检查点以准备 SQLite 迁移").set_defaults(
        func=cmd_migration_backup
    )
    sub.add_parser("migrate-import", help="把旧选题和检查点导入 SQLite").set_defaults(
        func=cmd_migration_import
    )
    sub.add_parser(
        "migrate-rebuild", help="旧数据在上次导入后又有写入时重建迁移副本（须先停旧流程）"
    ).set_defaults(func=cmd_migration_rebuild)
    sub.add_parser("wechat-check", help="检查公众号接口连通性").set_defaults(func=cmd_wechat_check)
    sub.add_parser("preflight", help="无人值守运行前的检查清单").set_defaults(func=cmd_preflight)
    sub.add_parser("daily", help="写今天的文章并等待人工审稿（可重复执行）").set_defaults(
        func=cmd_daily
    )
    approve = sub.add_parser("review-approve", help="批准人工审稿并存入草稿箱")
    approve.add_argument("day", help="稿件日期，YYYY-MM-DD")
    approve.add_argument("--file", required=True, help="人工修订稿文件")
    approve.set_defaults(func=cmd_review_approve)
    retry = sub.add_parser("draft-retry", help="重试存入已批准的稿件")
    retry.add_argument("day", help="稿件日期，YYYY-MM-DD")
    retry.set_defaults(func=cmd_draft_retry)
    status = sub.add_parser("delivery-status", help="查询某日投递状态与待对账尝试 ID")
    status.add_argument("day", help="稿件日期，YYYY-MM-DD")
    status.set_defaults(func=cmd_delivery_status)
    for name, func in (
        ("upload-resolve", cmd_upload_resolve),
        ("draft-resolve", cmd_draft_resolve),
    ):
        reconcile = sub.add_parser(name, help="人工核对远端结果并解除待确认状态")
        reconcile.add_argument("day", help="稿件日期，YYYY-MM-DD")
        reconcile.add_argument("--attempt-id", required=True, help="当前待核对尝试 ID")
        choice = reconcile.add_mutually_exclusive_group(required=True)
        choice.add_argument("--media-id", help="远端确实存在时记录其 media_id")
        choice.add_argument("--confirmed-absent", action="store_true", help="已确认远端不存在")
        reconcile.set_defaults(func=func)
    args = parser.parse_args(argv)
    rc: int = args.func(args)
    return rc


if __name__ == "__main__":
    sys.exit(main())
