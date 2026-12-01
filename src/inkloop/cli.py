"""命令行入口。"""

from __future__ import annotations

import argparse
import logging
import sys

from inkloop import __version__
from inkloop.config import ConfigError, load_secrets, load_settings, secrets_path, workspace_path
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


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    parser = argparse.ArgumentParser(prog="inkloop")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="检查配置（不输出密钥）").set_defaults(func=cmd_doctor)
    args = parser.parse_args(argv)
    rc: int = args.func(args)
    return rc


if __name__ == "__main__":
    sys.exit(main())
