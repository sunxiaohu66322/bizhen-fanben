"""自适应拆书 · 数据库结构自举。

迁移脚本是唯一真源（migrations/014_adaptive_reading.sql、015_adaptive_legacy_import.sql），
这里只负责在启动/首次使用时幂等执行它们，避免"没跑迁移就 503"。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import text

MIGRATION_NAME = "014_adaptive_reading.sql"
MIGRATION_NAMES = ("014_adaptive_reading.sql", "015_adaptive_legacy_import.sql")
_READY: set[int] = set()


def _find_migration(name: str) -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "migrations" / name
        if candidate.is_file():
            return candidate
    return here.parents[3] / "migrations" / name


def migration_path() -> Path:
    return _find_migration(MIGRATION_NAME)


def _migration_files() -> list[Path]:
    return [path for path in (_find_migration(name) for name in MIGRATION_NAMES) if path.is_file()]


def schema_sql() -> str:
    files = _migration_files()
    if not files:
        raise FileNotFoundError(f"adaptive migration missing: {MIGRATION_NAME}")
    return "\n\n".join(path.read_text(encoding="utf-8") for path in files)


def ensure_schema(engine: Any) -> None:
    """幂等建表；同一 engine 只执行一次。

    兼容场景：容器内 app 服务未挂载 migrations 目录（镜像里是旧版），但 migrate 服务
    已经执行过迁移；此时探测 ar_config 表是否存在，存在即视为就绪，不再要求迁移文件可见。
    """

    key = id(engine)
    if key in _READY:
        return
    files = _migration_files()
    if not files:
        exists = None
        try:
            with engine.connect() as connection:
                result = connection.execute(text("select to_regclass('public.ar_config')"))
                exists = result.scalar()
        except Exception:  # noqa: BLE001
            exists = None
        if exists:
            _READY.add(key)
            return
        raise FileNotFoundError(f"adaptive migration missing: {MIGRATION_NAME}")
    sql = "\n\n".join(path.read_text(encoding="utf-8") for path in files)
    with engine.begin() as connection:
        connection.exec_driver_sql(sql)
    _READY.add(key)


def reset_ready_cache() -> None:
    _READY.clear()
