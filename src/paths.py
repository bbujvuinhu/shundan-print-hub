"""项目路径解析、非 C 盘数据根目录与临时区隔离、首次运行资源自愈（兼容源码与 PyInstaller 打包运行）。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Sequence

# 打包单文件首次运行于空白目录时，从内嵌资源安全释放的默认外部配置文件（绝不覆盖用户已有文件）
DEFAULT_EXTERNAL_FILES: tuple[str, ...] = (
    "carriers.json",
    "config/settings.json",
    "config/sort_presets.json",
    "rules/00_sku_cluster_default.json",
    "rules/01_carrier_priority_zone.json",
    "rules/02_province_order_city.json",
    "rules/03_product_style_size.json",
    "rules/example_sku_plugin.py",
    "rules/README.md",
)

STORAGE_CONFIG_REL = Path("config") / "storage_path.json"
DEFAULT_MIGRATE_SUBDIRS: tuple[str, ...] = ("inbox", "data", "logs", "exports", "config", "rules")


def get_exe_dir() -> Path:
    """返回可执行文件所在目录（源码运行时返回项目根目录）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_app_dir() -> Path:
    """返回程序自身所在根目录（默认数据目录；不受 storage_path.json 重定向影响）。"""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        # 若在项目 dist\ 目录下运行，优先复用项目根目录的数据目录
        if exe_dir.name.lower() == "dist" and (exe_dir.parent / "src").is_dir():
            return exe_dir.parent
        return exe_dir

    return Path(__file__).resolve().parent.parent


def get_storage_config_path(app_dir: str | Path | None = None) -> Path:
    """返回保存自定义数据根目录引导配置的文件路径（固定位于程序目录 config/storage_path.json）。"""
    root = Path(app_dir).resolve() if app_dir is not None else get_app_dir()
    return root / STORAGE_CONFIG_REL


def load_storage_root(app_dir: str | Path | None = None) -> str:
    """读取持久化的自定义数据根目录（空字符串表示默认使用程序所在目录）。"""
    root = Path(app_dir).resolve() if app_dir is not None else get_app_dir()
    cfg_path = get_storage_config_path(root)
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                val = str(raw.get("storage_root", "") or "").strip()
                if val:
                    return val
        except (OSError, ValueError, TypeError):
            pass

    # 兼容备用：若引导文件无配置，检查程序目录下 config/settings.json 是否显式写入了 storage_root
    settings_path = root / "config" / "settings.json"
    if settings_path.is_file():
        try:
            raw = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                val = str(raw.get("storage_root", "") or "").strip()
                if val:
                    return val
        except (OSError, ValueError, TypeError):
            pass
    return ""


def save_storage_root(
    storage_root: str | Path | None,
    *,
    app_dir: str | Path | None = None,
) -> Path:
    """持久化自定义数据根目录到程序目录 config/storage_path.json（传入空值或等于默认目录时恢复默认空值）。"""
    root = Path(app_dir).resolve() if app_dir is not None else get_app_dir()
    cfg_path = get_storage_config_path(root)
    clean = str(storage_root or "").strip()
    if clean:
        resolved_target = Path(clean).resolve()
        if os.path.normcase(str(resolved_target)) == os.path.normcase(str(root)):
            clean = ""
        else:
            clean = str(resolved_target)

    payload = {"storage_root": clean}
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def is_system_c_drive(path: str | Path) -> bool:
    """判断路径是否位于 Windows 系统盘 C:。"""
    p = Path(path).resolve()
    drive = (p.drive or "").strip().upper()
    if not drive:
        s = str(p).strip().upper()
        if len(s) >= 2 and s[1] == ":":
            drive = s[:2]
    return drive == "C:"


def get_drive_free_space_info(path: str | Path) -> dict[str, Any]:
    """查询目标路径所在磁盘的盘符、实时可用空间与总容量。"""
    p = Path(path).resolve()
    probe = p
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    drive = (p.drive or "").strip().upper()
    if not drive and len(str(p)) >= 2 and str(p)[1] == ":":
        drive = str(p)[:2].upper()
    try:
        usage = shutil.disk_usage(probe)
        free_bytes = int(usage.free)
        total_bytes = int(usage.total)
    except OSError:
        free_bytes = 0
        total_bytes = 0
    return {
        "path": str(p),
        "drive": drive or str(probe),
        "free_bytes": free_bytes,
        "total_bytes": total_bytes,
        "free_gb": round(free_bytes / (1024**3), 1),
        "total_gb": round(total_bytes / (1024**3), 1),
        "is_c_drive": is_system_c_drive(p),
    }


def validate_storage_dir(target_dir: str | Path) -> tuple[bool, str]:
    """校验目标数据保存目录是否可创建且可读写（不残留测试文件）。"""
    raw = str(target_dir or "").strip()
    if not raw:
        return False, "目录路径不能为空"
    try:
        p = Path(raw).resolve()
    except OSError as exc:
        return False, f"无效目录路径：{exc}"

    if p.exists() and not p.is_dir():
        return False, f"目标路径不是文件夹：{p}"

    # 检查盘符根目录是否存在（防止拔出的移动盘/不存在盘符）
    if p.drive:
        drive_root = Path(p.drive + "\\")
        if not drive_root.exists():
            return False, f"目标磁盘 {p.drive} 不存在或未就绪"

    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"无法创建目标目录：{exc}"

    probe = p / f".shundan_write_probe_{os.getpid()}_{int(time.time() * 1000)}.tmp"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        try:
            if probe.exists():
                probe.unlink()
        except OSError:
            pass
        return False, f"目标目录不可写入：{exc}"
    return True, "ok"


def _can_use_storage_root(candidate: Path) -> bool:
    """启动阶段快速判断自定义 storage_root 是否可用。"""
    try:
        if candidate.drive and not Path(candidate.drive + "\\").exists():
            return False
        if candidate.exists() and not candidate.is_dir():
            return False
        candidate.mkdir(parents=True, exist_ok=True)
        return True
    except OSError:
        return False


def get_base_dir() -> Path:
    """返回应用数据根目录（存放 inbox / data / logs / exports / tmp / spool / config / rules）。

    解析优先级：
    1. 环境变量 JUHE_BASE_DIR（自动化测试与显式隔离优先）；
    2. 程序目录 config/storage_path.json 中的自定义 storage_root（不可达时自动安全回退程序目录）；
    3. 程序所在目录（默认 D:\\反重力文件夹\\顺单聚合打印台）。
    """
    env_override = os.environ.get("JUHE_BASE_DIR", "").strip()
    if env_override:
        return Path(env_override).resolve()

    app_dir = get_app_dir()
    custom_root = load_storage_root(app_dir)
    if custom_root:
        cand = Path(custom_root).resolve()
        if _can_use_storage_root(cand):
            return cand
    return app_dir


def get_resource_path(relative_path: str | Path) -> Path:
    """解析随应用分发的只读静态资源（兼容源码运行、临时测试目录与 PyInstaller 打包）。"""
    rel = Path(relative_path)
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / rel)
    candidates.append(Path(__file__).resolve().parent.parent / rel)
    candidates.append(get_app_dir() / rel)
    candidates.append(get_base_dir() / rel)
    for cand in candidates:
        if cand.exists():
            return cand.resolve()
    return candidates[0].resolve()


def _find_bundled_template(relative_path: str | Path) -> Path | None:
    """优先从 PyInstaller _MEIPASS、其次从源码根目录定位内嵌默认模板文件。"""
    rel = Path(relative_path)
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / rel)
    candidates.append(Path(__file__).resolve().parent.parent / rel)
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def ensure_app_dirs(base_dir: Path | None = None) -> dict[str, Path]:
    """确保应用运行所需的子目录存在并返回路径字典（含 exports 与 tmp）。"""
    root = Path(base_dir).resolve() if base_dir else get_base_dir()
    dirs = {
        "base": root,
        "inbox": root / "inbox",
        "spool": root / "spool",
        "logs": root / "logs",
        "config": root / "config",
        "data": root / "data",
        "rules": root / "rules",
        "exports": root / "exports",
        "tmp": root / "tmp",
    }
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    return dirs


def ensure_default_external_files(base_dir: Path | None = None) -> list[Path]:
    """确保首次运行时在运行目录释放默认外部配置与规则文件（绝不覆盖用户已存在的文件）。"""
    root = Path(base_dir).resolve() if base_dir else get_base_dir()
    ensure_app_dirs(root)
    copied: list[Path] = []
    for rel in DEFAULT_EXTERNAL_FILES:
        dst = root / rel
        if dst.exists():
            continue
        src = _find_bundled_template(rel)
        if src is None:
            continue
        try:
            if src.resolve() == dst.resolve():
                continue
        except OSError:
            pass
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(dst)
    return copied


def configure_runtime_temp_dir(base_dir: str | Path | None = None) -> Path:
    """将进程及子进程的 TEMP/TMP 与 Python tempfile.tempdir 全量重定向至 <数据根目录>\\tmp\\。"""
    root = Path(base_dir).resolve() if base_dir else get_base_dir()
    tmp_dir = (root / "tmp").resolve()
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_str = str(tmp_dir)
    os.environ["TEMP"] = tmp_str
    os.environ["TMP"] = tmp_str
    tempfile.tempdir = tmp_str
    return tmp_dir


def cleanup_stale_temp_files(
    tmp_dir: str | Path | None = None,
    *,
    max_age_seconds: float = 3600.0,
) -> dict[str, int]:
    """安全清理 <数据根目录>\\tmp\\ 中已过期且未被锁定的临时文件/子目录。

    max_age_seconds <= 0 表示清理所有未锁定条目（适用于程序优雅退出阶段）。
    """
    target = Path(tmp_dir).resolve() if tmp_dir is not None else (get_base_dir() / "tmp").resolve()
    removed = 0
    skipped = 0
    if not target.is_dir():
        return {"removed": 0, "skipped": 0}

    now = time.time()
    for entry in list(target.iterdir()):
        try:
            if max_age_seconds > 0:
                age = now - entry.stat().st_mtime
                if age < max_age_seconds:
                    skipped += 1
                    continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            removed += 1
        except OSError:
            skipped += 1
    return {"removed": removed, "skipped": skipped}


def _is_dir_in_use_win32(directory: Path) -> bool:
    """在 Windows 上以零破坏方式探测目录下是否存在被其他进程打开或以 DLL 映像加载的文件。

    对每个文件尝试以 GENERIC_WRITE + share=0 打开句柄并立即关闭（不写入任何字节）：
    - 若另一进程正运行并加载了其中的 .dll/.pyd 或打开了文件，Win32 会立即返回 INVALID_HANDLE_VALUE；
    - 绝不重命名或部分删除仍在使用的 _MEI* 目录。
    """
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    GENERIC_WRITE = 0x40000000
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    try:
        for item in directory.rglob("*"):
            if not item.is_file() or item.is_symlink():
                continue
            h = k32.CreateFileW(
                str(item),
                GENERIC_WRITE,
                0,
                None,
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                None,
            )
            if not h or h == INVALID_HANDLE_VALUE:
                return True
            k32.CloseHandle(h)
    except OSError:
        return True
    return False


def cleanup_stale_meipass_dirs(
    runtime_tmp_dir: str | Path | None = None,
    *,
    current_meipass: str | Path | None = None,
) -> dict[str, Any]:
    """安全清理 <exe_dir>\\runtime_tmp 中不属于当前进程 sys._MEIPASS 且未被锁定的陈旧 _MEI* 目录。

    采用 Win32 逐文件排他句柄无损探锁策略：只要目录内任一 DLL/PYD 或文件正被另一进程占用，
    立即整目录跳过，绝不重命名或破坏任何运行中实例的 _MEI* 目录。
    """
    active_raw = current_meipass if current_meipass is not None else getattr(sys, "_MEIPASS", None)
    active_norm = ""
    if active_raw:
        try:
            active_norm = os.path.normcase(str(Path(active_raw).resolve()))
        except OSError:
            active_norm = os.path.normcase(str(active_raw))

    candidate_roots: list[Path] = []
    if runtime_tmp_dir is not None:
        candidate_roots.append(Path(runtime_tmp_dir).resolve())
    else:
        if active_raw:
            try:
                mp_parent = Path(active_raw).resolve().parent
                if mp_parent.name.lower() == "runtime_tmp":
                    candidate_roots.append(mp_parent)
            except OSError:
                pass
        exe_rt = (get_exe_dir() / "runtime_tmp").resolve()
        if exe_rt not in candidate_roots:
            candidate_roots.append(exe_rt)

    removed: list[str] = []
    skipped: list[str] = []

    for rt_dir in candidate_roots:
        if not rt_dir.is_dir():
            continue
        for entry in list(rt_dir.iterdir()):
            if not entry.is_dir() or entry.is_symlink():
                continue
            name_up = entry.name.upper()
            if not name_up.startswith("_MEI"):
                continue
            try:
                entry_norm = os.path.normcase(str(entry.resolve()))
            except OSError:
                entry_norm = os.path.normcase(str(entry))
            if active_norm and entry_norm == active_norm:
                skipped.append(entry.name)
                continue

            if _is_dir_in_use_win32(entry):
                skipped.append(entry.name)
                continue

            try:
                shutil.rmtree(entry)
                removed.append(entry.name)
            except OSError:
                skipped.append(entry.name)

    return {"removed": removed, "skipped": skipped, "removed_count": len(removed)}


def _backup_sqlite_file(src_db: Path, dst_db: Path) -> None:
    """使用 SQLite 在线 backup API 安全快照复制数据库（兼容 WAL 打开状态，绝不损坏原库）。"""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src_db), timeout=5.0)
    try:
        dst_conn = sqlite3.connect(str(dst_db), timeout=5.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def migrate_storage_data(
    src_root: str | Path,
    dst_root: str | Path,
    *,
    subdirs: Sequence[str] = DEFAULT_MIGRATE_SUBDIRS,
) -> dict[str, Any]:
    """将源数据目录中的面单/历史库/日志/导出/配置安全复制到新目录（绝不删除源目录已有数据）。"""
    src = Path(src_root).resolve()
    dst = Path(dst_root).resolve()
    if os.path.normcase(str(src)) == os.path.normcase(str(dst)):
        return {"copied_files": 0, "copied_bytes": 0, "skipped_files": 0, "errors": []}

    ensure_app_dirs(dst)
    copied_files = 0
    copied_bytes = 0
    skipped_files = 0
    errors: list[str] = []

    # 同步根目录 carriers.json（若源存在且目标尚不存在）
    src_carriers = src / "carriers.json"
    dst_carriers = dst / "carriers.json"
    if src_carriers.is_file() and not dst_carriers.exists():
        try:
            shutil.copy2(src_carriers, dst_carriers)
            copied_files += 1
            copied_bytes += dst_carriers.stat().st_size
        except OSError as exc:
            errors.append(f"carriers.json: {exc}")

    for sub in subdirs:
        src_sub = src / sub
        if not src_sub.is_dir():
            continue
        dst_sub = dst / sub
        dst_sub.mkdir(parents=True, exist_ok=True)
        for item in src_sub.rglob("*"):
            if not item.is_file():
                continue
            rel = item.relative_to(src_sub)
            # 绝不迁移引导配置文件本身或 SQLite WAL/SHM 临时伴生文件
            if sub == "config" and rel.name.lower() == STORAGE_CONFIG_REL.name.lower():
                skipped_files += 1
                continue
            lower_name = rel.name.lower()
            if lower_name.endswith(("-wal", "-shm", "-journal")):
                skipped_files += 1
                continue

            dst_item = dst_sub / rel
            dst_item.parent.mkdir(parents=True, exist_ok=True)
            try:
                if lower_name.endswith(".sqlite") or lower_name.endswith(".db"):
                    _backup_sqlite_file(item, dst_item)
                    copied_files += 1
                    copied_bytes += dst_item.stat().st_size
                else:
                    if dst_item.exists() and dst_item.stat().st_size == item.stat().st_size:
                        skipped_files += 1
                        continue
                    shutil.copy2(item, dst_item)
                    copied_files += 1
                    copied_bytes += dst_item.stat().st_size
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{sub}/{rel}: {exc}")

    return {
        "copied_files": copied_files,
        "copied_bytes": copied_bytes,
        "skipped_files": skipped_files,
        "errors": errors,
    }
