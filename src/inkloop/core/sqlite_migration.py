"""旧工作区数据迁移前的可复核快照。"""

from __future__ import annotations

import hashlib
import os
import re
import zipfile
import zlib
from pathlib import Path

from inkloop.core.daily import workspace_lock

_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_CLAIM = re.compile(rb"<!-- inkloop:([0-9]{4}-[0-9]{2}-[0-9]{2}) -->")


def _source_bytes(source: Path, root: Path) -> bytes:
    if source.is_symlink() or not source.resolve().is_relative_to(root):
        raise ValueError("旧数据文件不能指向工作区之外")
    before = source.stat(follow_symlinks=False)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(source, flags)
    with os.fdopen(descriptor, "rb") as handle:
        opened = os.fstat(handle.fileno())
        data = handle.read()
        after = os.fstat(handle.fileno())
    identity = ("st_dev", "st_ino", "st_size", "st_mtime_ns")
    if any(getattr(before, key) != getattr(opened, key) for key in identity) or any(
        getattr(opened, key) != getattr(after, key) for key in identity
    ):
        raise ValueError("旧数据文件在备份时发生变化")
    return data


def _snapshot(workspace: Path, root: Path, out_dir: Path) -> dict[str, bytes]:
    sources = [workspace / "topics.md"]
    for day in sorted(out_dir.iterdir()):
        if _DAY.fullmatch(day.name):
            if day.is_symlink() or not day.is_dir():
                raise ValueError("日期目录必须是普通目录")
            sources.append(day / "state.json")
    snapshot: dict[str, bytes] = {}
    for source in sources:
        if source.is_symlink() or (source.exists() and not source.is_file()):
            raise ValueError("旧数据文件必须是普通文件")
        if source.is_file():
            snapshot[source.relative_to(workspace).as_posix()] = _source_bytes(source, root)
    for claim in _CLAIM.findall(snapshot.get("topics.md", b"")):
        day = claim.decode("ascii")
        if f"out/{day}/state.json" not in snapshot:
            raise ValueError("存在尚未写入检查点的选题领取，请先恢复任务")
    return snapshot


def create_legacy_backup(workspace: Path) -> Path:
    """同一份旧数据复用快照；源数据变化时保留旧版并创建新版。"""
    root = workspace.resolve()
    out_dir = workspace / "out"
    if out_dir.is_symlink() or not out_dir.resolve().is_relative_to(root):
        raise ValueError("旧数据目录不能指向工作区之外")
    with workspace_lock(out_dir / ".daily.lock"):
        backup_dir = workspace / "migration"
        if backup_dir.is_symlink() or not backup_dir.resolve().is_relative_to(root):
            raise ValueError("备份目录不能指向工作区之外")
        backup_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            backup_dir.chmod(0o700)
        snapshot = _snapshot(workspace, root, out_dir)

        digest = hashlib.sha256()
        for name, data in snapshot.items():
            digest.update(name.encode("utf-8"))
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(data)
        backup = backup_dir / f"legacy-v1-{digest.hexdigest()}.zip"
        if backup.exists() or backup.is_symlink():
            if backup.is_symlink() or not backup.is_file():
                raise ValueError("已有备份文件损坏")
            try:
                with zipfile.ZipFile(backup) as archive:
                    if archive.namelist() != list(snapshot) or any(
                        archive.read(name) != data for name, data in snapshot.items()
                    ):
                        raise ValueError("已有备份文件与源数据不一致")
            except (
                zipfile.BadZipFile,
                RuntimeError,
                OSError,
                EOFError,
                NotImplementedError,
                zlib.error,
            ):
                raise ValueError("已有备份文件损坏") from None
            return backup

        temporary = backup_dir / "legacy-v1.zip.tmp"
        temporary.unlink(missing_ok=True)
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with (
                os.fdopen(descriptor, "wb") as handle,
                zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED) as archive,
            ):
                for name, data in snapshot.items():
                    archive.writestr(name, data)
            temporary.replace(backup)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return backup
