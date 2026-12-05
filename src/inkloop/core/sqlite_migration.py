"""旧工作区数据迁移前的固定快照。"""

from __future__ import annotations

import os
import re
import zipfile
from pathlib import Path

from inkloop.core.daily import workspace_lock

_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def create_legacy_backup(workspace: Path) -> Path:
    """在每日任务锁内保存一次旧选题和检查点，重复调用复用原快照。"""
    out_dir = workspace / "out"
    if out_dir.is_symlink():
        raise ValueError("旧数据目录不能是符号链接")
    with workspace_lock(out_dir / ".daily.lock"):
        backup_dir = workspace / "migration"
        if backup_dir.is_symlink():
            raise ValueError("备份目录不能是符号链接")
        backup_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            backup_dir.chmod(0o700)
        backup = backup_dir / "legacy-v1.zip"
        if backup.exists():
            if not backup.is_file() or not zipfile.is_zipfile(backup):
                raise ValueError("已有备份文件损坏")
            with zipfile.ZipFile(backup) as archive:
                if archive.testzip() is not None:
                    raise ValueError("已有备份文件损坏")
            return backup

        sources = [workspace / "topics.md"]
        if out_dir.is_dir():
            sources.extend(
                day / "state.json"
                for day in sorted(out_dir.iterdir())
                if day.is_dir() and not day.is_symlink() and _DAY.fullmatch(day.name)
            )
        for source in sources:
            if source.is_symlink() or (source.exists() and not source.is_file()):
                raise ValueError("旧数据文件必须是普通文件")
        sources = [source for source in sources if source.is_file()]

        temporary = backup.with_suffix(".zip.tmp")
        temporary.unlink(missing_ok=True)
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with (
                os.fdopen(descriptor, "wb") as handle,
                zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED) as archive,
            ):
                for source in sources:
                    archive.write(source, source.relative_to(workspace).as_posix())
            temporary.replace(backup)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return backup
