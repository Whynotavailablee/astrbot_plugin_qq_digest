"""自定义存储目录解析与 SQLite 安全迁移。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

MAIN_DB_NAME = "qq_digest.sqlite3"
ORIGINALS_DB_NAME = "originals.sqlite3"
STORAGE_MARKER_NAME = ".storage_location"


class StorageUnavailable(RuntimeError):
    """配置的存储目录无法创建或写入。"""


def resolve_storage_dir(default_dir: str | Path, storage_dir: str) -> Path:
    """解析并验证存储目录；留空时沿用 AstrBot 插件数据目录。

    配置了自定义目录却不可用时抛错，不静默回退到 C 盘。
    """
    default_path = Path(default_dir)
    raw = str(storage_dir or "").strip()
    if not raw:
        default_path.mkdir(parents=True, exist_ok=True)
        return default_path
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = default_path / path
    try:
        path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            raise OSError("not a directory")
        probe = path / ".qq_digest_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        raise StorageUnavailable(f"存储目录不可用: {path} ({type(exc).__name__})") from exc
    return path


def _copy_sqlite(source: Path, target: Path) -> bool:
    """用 SQLite backup API 复制一个一致的数据库快照；目标已存在则不覆盖。"""
    if not source.exists() or target.exists():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    return True


def read_recorded_storage_dir(default_dir: str | Path) -> Path | None:
    """读取上次成功使用的自定义目录，用于 custom A -> custom B 的迁移。"""
    marker = Path(default_dir) / STORAGE_MARKER_NAME
    try:
        raw = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(default_dir) / path
    return path


def remember_storage_dir(default_dir: str | Path, target_dir: str | Path) -> None:
    """记录当前存储目录；只写路径，不写任何消息内容。"""
    marker = Path(default_dir) / STORAGE_MARKER_NAME
    try:
        marker.write_text(str(Path(target_dir).resolve()), encoding="utf-8")
    except OSError:
        # 标记失败不影响主流程；下次切换只会退回从默认目录尝试迁移。
        pass


def migrate_storage(default_dir: str | Path, target_dir: str | Path) -> list[str]:
    """首次切换目录时把旧主库/原文库复制到新目录，旧文件保留作备份。

    若存在上次成功使用的自定义目录记录，则从该目录而不是从默认目录复制，
    以支持 custom A -> custom B。目标目录已有同名数据库时不覆盖。
    """
    fallback = Path(default_dir).resolve()
    target = Path(target_dir).resolve()
    previous = read_recorded_storage_dir(default_dir)
    source_dir = previous.resolve() if previous is not None else fallback
    if source_dir == target:
        return []
    copied: list[str] = []
    for name in (MAIN_DB_NAME, ORIGINALS_DB_NAME):
        if _copy_sqlite(source_dir / name, target / name):
            copied.append(name)
    return copied
