"""Copy a quiescent store without replacing any existing directory."""

import os
import shutil
from os import stat_result
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import HTTPException

from app.conf.app_config import project_root, resolve_project_path


def storage_root():
    return resolve_project_path(
        os.getenv("SDQA_STORAGE_ROOT", ".sdqa-storage")
    ).resolve()


def destination(value: str, source: Path) -> Path:
    raw = Path(value)
    root = storage_root()
    if not raw.is_absolute():
        raw = root / raw
    target = raw.resolve()
    if (
        target == root
        or not target.is_relative_to(root)
        or source.is_relative_to(target)
        or target.is_relative_to(source)
        or target == project_root
        or target.exists()
    ):
        raise HTTPException(
            422, "请在存储根目录下选择一个尚不存在的新目录，不能与原目录重叠。"
        )
    return target


def copy_store(source: Path, target: Path, progress) -> stat_result:
    def ignore(directory, names):
        skipped = set()
        for name in names:
            path = Path(directory) / name
            if path.is_symlink() or path.is_junction():
                raise ValueError("数据目录含链接")
            if path in {
                source / "admin" / "knowledge.lock",
                source / "admin" / "runtime.json",
                source / "qdrant" / ".lock",
            }:
                skipped.add(name)
        return skipped

    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".migration-") as temp:
        staging = Path(temp) / "data"
        copied = 0

        def copy_file(src, dst):
            nonlocal copied
            result = shutil.copy2(src, dst)
            copied += 1
            progress(f"正在迁移本地数据，已复制 {copied} 个文件")
            return result

        shutil.copytree(source, staging, ignore=ignore, copy_function=copy_file)
        if target.exists():
            raise FileExistsError()
        identity = staging.stat()
        staging.rename(target)
        return identity


def discard_copy(target: Path, identity: stat_result):
    """Only clean up the fresh, unpublished copy created by this switch."""
    root = storage_root()
    if (
        target != root
        and target.resolve() == target
        and target.is_relative_to(root)
        and os.path.samestat(target.stat(), identity)
    ):
        shutil.rmtree(target)
