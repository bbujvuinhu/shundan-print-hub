"""非 C 盘存储隔离、运行时 TEMP 重定向、自定义保存目录切换与陈旧 _MEI* 清理单元测试。"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest
from src import runtime
import pytest
from pathlib import Path
from unittest import mock

from PySide6.QtWidgets import QApplication

from src.history_db import HistoryDB
from src.paths import (
    cleanup_stale_meipass_dirs,
    cleanup_stale_temp_files,
    configure_runtime_temp_dir,
    ensure_app_dirs,
    get_base_dir,
    get_drive_free_space_info,
    get_storage_config_path,
    is_system_c_drive,
    load_storage_root,
    migrate_storage_data,
    save_storage_root,
    validate_storage_dir,
)
from src.printer_manager import SpoolHarvester, get_system_default_spool_dir
from src.ui.main_window import MainWindow

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _ensure_qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication(["pytest-off-c-drive"])
    return app


def _make_d_tempdir(prefix: str) -> Path:
    """在项目所在盘（非 C 盘 D:）下创建隔离临时测试目录，测试本身也不写 C 盘。"""
    base = PROJECT_ROOT / ".e2e_tmp"
    base.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=str(base))).resolve()


class TestOffCDriveRuntimeTempAndMeipass(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_temp = os.environ.get("TEMP")
        self._orig_tmp = os.environ.get("TMP")
        self._orig_tempdir = tempfile.tempdir
        self._root = _make_d_tempdir("unit_temp_")

    def tearDown(self) -> None:
        if self._orig_temp is None:
            os.environ.pop("TEMP", None)
        else:
            os.environ["TEMP"] = self._orig_temp
        if self._orig_tmp is None:
            os.environ.pop("TMP", None)
        else:
            os.environ["TMP"] = self._orig_tmp
        tempfile.tempdir = self._orig_tempdir
        import shutil

        shutil.rmtree(self._root, ignore_errors=True)

    def test_configure_runtime_temp_dir_points_to_non_c_storage_tmp(self) -> None:
        storage_root = self._root / "shundan_storage"
        tmp_dir = configure_runtime_temp_dir(storage_root)

        self.assertEqual(tmp_dir, (storage_root / "tmp").resolve())
        self.assertTrue(tmp_dir.is_dir())
        self.assertFalse(is_system_c_drive(tmp_dir))
        self.assertEqual(Path(os.environ["TEMP"]).resolve(), tmp_dir)
        self.assertEqual(Path(os.environ["TMP"]).resolve(), tmp_dir)
        self.assertEqual(Path(tempfile.gettempdir()).resolve(), tmp_dir)

        with tempfile.TemporaryDirectory(prefix="probe-off-c-") as sub:
            self.assertEqual(Path(sub).resolve().parent, tmp_dir)

    def test_cleanup_stale_temp_files_respects_age_and_exit_flush(self) -> None:
        tmp_dir = configure_runtime_temp_dir(self._root / "clean_tmp_case")
        old_file = tmp_dir / "old_render.png"
        old_dir = tmp_dir / "juhe-gdi-old"
        fresh_file = tmp_dir / "fresh_active.png"
        old_file.write_bytes(b"old")
        old_dir.mkdir(parents=True, exist_ok=True)
        (old_dir / "p1.png").write_bytes(b"p1")
        fresh_file.write_bytes(b"fresh")

        stale_ts = time.time() - 7200
        os.utime(old_file, (stale_ts, stale_ts))
        os.utime(old_dir, (stale_ts, stale_ts))

        res_startup = cleanup_stale_temp_files(tmp_dir, max_age_seconds=3600.0)
        self.assertEqual(res_startup["removed"], 2)
        self.assertFalse(old_file.exists())
        self.assertFalse(old_dir.exists())
        self.assertTrue(fresh_file.exists())

        res_exit = cleanup_stale_temp_files(tmp_dir, max_age_seconds=0.0)
        self.assertEqual(res_exit["removed"], 1)
        self.assertFalse(fresh_file.exists())

    def test_cleanup_stale_meipass_preserves_current_and_non_mei_dirs(self) -> None:
        rt_dir = self._root / "runtime_tmp"
        active_mei = rt_dir / "_MEI0000active1"
        stale_mei1 = rt_dir / "_MEI0000stale1"
        stale_mei2 = rt_dir / "_MEI0000stale2"
        other_dir = rt_dir / "keep_me_folder"
        for d in (active_mei, stale_mei1, stale_mei2, other_dir):
            d.mkdir(parents=True, exist_ok=True)
            (d / "marker.txt").write_text(d.name, encoding="utf-8")

        # 模拟一个被其他进程锁定的 _MEI 目录（Windows 下打开文件句柄阻止父目录重命名）
        locked_mei = rt_dir / "_MEI0000locked9"
        locked_mei.mkdir(parents=True, exist_ok=True)
        lock_file = locked_mei / "python314.dll"
        lock_file.write_bytes(b"dummy")

        with lock_file.open("rb"):
            res = cleanup_stale_meipass_dirs(rt_dir, current_meipass=active_mei)

        self.assertTrue(active_mei.is_dir(), "绝不可误删当前进程 sys._MEIPASS")
        self.assertTrue(other_dir.is_dir(), "绝不可误删非 _MEI* 目录")
        self.assertFalse(stale_mei1.exists(), "陈旧未锁定 _MEI* 目录应被清理")
        self.assertFalse(stale_mei2.exists(), "陈旧未锁定 _MEI* 目录应被清理")
        self.assertIn(active_mei.name, res["skipped"])
        self.assertEqual(res["removed_count"], 2)
        # 在 Windows 上打开文件句柄后父目录重命名会被拒绝，因而 locked_mei 应被安全跳过而非破坏
        if os.name == "nt":
            self.assertTrue(locked_mei.is_dir())
            self.assertTrue(lock_file.is_file())


class TestCustomStorageRootAndMigration(unittest.TestCase):
    def setUp(self) -> None:
        self._root = _make_d_tempdir("unit_storage_")
        self._orig_juhe_base = os.environ.get("JUHE_BASE_DIR")

    def tearDown(self) -> None:
        if self._orig_juhe_base is None:
            os.environ.pop("JUHE_BASE_DIR", None)
        else:
            os.environ["JUHE_BASE_DIR"] = self._orig_juhe_base
        import shutil

        shutil.rmtree(self._root, ignore_errors=True)

    def test_isolated_smoke_does_not_fall_back_to_the_installed_storage_config(self) -> None:
        isolated_root = self._root / "smoke_data"
        with (
            mock.patch.dict(os.environ, {"SHUNDAN_ISOLATED_SMOKE_TEST": "1"}),
            mock.patch("src.paths.load_storage_root") as load_storage,
        ):
            os.environ.pop("JUHE_BASE_DIR", None)
            with self.assertRaisesRegex(ValueError, "JUHE_BASE_DIR"):
                get_base_dir()
            os.environ["JUHE_BASE_DIR"] = str(isolated_root)
            self.assertEqual(get_base_dir(), isolated_root.resolve())
            load_storage.assert_not_called()

    def test_storage_root_persistence_resolution_and_default_fallback(self) -> None:
        app_dir = self._root / "app_home"
        custom_dir = self._root / "custom_drive_data"
        app_dir.mkdir(parents=True, exist_ok=True)

        # 默认为空，指向 app_dir
        self.assertEqual(load_storage_root(app_dir), "")
        os.environ.pop("JUHE_BASE_DIR", None)
        with mock.patch("src.paths.get_app_dir", return_value=app_dir), mock.patch.dict(os.environ, {"SHUNDAN_ISOLATED_SMOKE_TEST": "0"}):
            self.assertEqual(get_base_dir(), app_dir.resolve() / runtime.TRIAL)

            # 旧配置仍可读取，但普通启动只使用试用目录
            cfg_file = save_storage_root(custom_dir, app_dir=app_dir)
            self.assertEqual(cfg_file, get_storage_config_path(app_dir))
            self.assertEqual(Path(load_storage_root(app_dir)).resolve(), custom_dir.resolve())
            self.assertEqual(get_base_dir(), app_dir.resolve() / runtime.TRIAL)

            # 若配置的路径被设为不可用（例如不存在盘符 Z:），仍留在试用目录
            cfg_file.write_text('{"storage_root": "Q:\\\\non_existent_shundan_drive_999"}', encoding="utf-8")
            self.assertEqual(get_base_dir(), app_dir.resolve() / runtime.TRIAL)

            # 恢复默认（传入空或 app_dir）后清空 storage_root
            save_storage_root("", app_dir=app_dir)
            self.assertEqual(load_storage_root(app_dir), "")
            self.assertEqual(get_base_dir(), app_dir.resolve() / runtime.TRIAL)

    def test_validate_storage_dir_c_drive_detection_and_disk_info(self) -> None:
        ok_dir = self._root / "writable_target"
        ok, err = validate_storage_dir(ok_dir)
        self.assertTrue(ok, err)
        self.assertTrue(ok_dir.is_dir())
        # 不残留探针文件
        self.assertEqual(list(ok_dir.iterdir()), [])

        self.assertTrue(is_system_c_drive(r"C:\Temp\test"))
        self.assertFalse(is_system_c_drive(ok_dir))

        info = get_drive_free_space_info(ok_dir)
        self.assertEqual(info["drive"].upper(), ok_dir.drive.upper())
        self.assertGreater(info["free_gb"], 0.0)
        self.assertFalse(info["is_c_drive"])

        # 文件路径作为目录应被拒绝
        as_file = self._root / "not_a_dir.txt"
        as_file.write_text("x", encoding="utf-8")
        ok2, err2 = validate_storage_dir(as_file)
        self.assertFalse(ok2)
        self.assertIn("不是文件夹", err2)

    def test_migrate_storage_data_preserves_source_and_backups_sqlite_atomically(self) -> None:
        src = self._root / "src_data"
        dst = self._root / "dst_data"
        dirs = ensure_app_dirs(src)
        (dirs["inbox"] / "sample_001.xps").write_bytes(b"PK\x03\x04fake-xps-payload")
        (dirs["logs"] / "harvester.log").write_text("2026-12-15 ok\n", encoding="utf-8")
        (dirs["exports"] / "export_1.xlsx").write_bytes(b"xlsx-bytes")
        (dirs["config"] / "storage_path.json").write_text('{"storage_root": "should_skip"}', encoding="utf-8")

        # 打开 WAL 模式 SQLite 数据库并写入真实记录（保持连接打开状态下测试在线 backup 迁移）
        db = HistoryDB(dirs["data"] / "history.sqlite")
        try:
            db.add_operation_log("capture", item_count=3, status="captured", summary="迁移验证批次")
            res = migrate_storage_data(src, dst)
        finally:
            db.close()

        self.assertEqual(res["errors"], [])
        self.assertGreaterEqual(res["copied_files"], 4)
        # 源目录原件完全保留未删除
        self.assertTrue((dirs["inbox"] / "sample_001.xps").is_file())
        # 目标目录文件完整到达，且引导文件 storage_path.json 不被复制过去
        self.assertEqual((dst / "inbox" / "sample_001.xps").read_bytes(), b"PK\x03\x04fake-xps-payload")
        self.assertTrue((dst / "logs" / "harvester.log").is_file())
        self.assertTrue((dst / "exports" / "export_1.xlsx").is_file())
        self.assertFalse((dst / "config" / "storage_path.json").exists())

        # 验证迁移后的 SQLite 数据完整可读
        conn = sqlite3.connect(str(dst / "data" / "history.sqlite"))
        try:
            row = conn.execute("SELECT summary, item_count FROM operation_logs LIMIT 1").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "迁移验证批次")
            self.assertEqual(row[1], 3)
        finally:
            conn.close()


@pytest.mark.usefixtures("formal_session")
class TestSettingsUiStorageCardAndExportsDir(unittest.TestCase):
    def setUp(self) -> None:
        self._app = _ensure_qapp()
        self._root = _make_d_tempdir("unit_ui_storage_")
        self._orig_temp = os.environ.get("TEMP")
        self._orig_tmp = os.environ.get("TMP")
        self._orig_tempdir = tempfile.tempdir

    def tearDown(self) -> None:
        if self._orig_temp is None:
            os.environ.pop("TEMP", None)
        else:
            os.environ["TEMP"] = self._orig_temp
        if self._orig_tmp is None:
            os.environ.pop("TMP", None)
        else:
            os.environ["TMP"] = self._orig_tmp
        tempfile.tempdir = self._orig_tempdir
        import shutil

        shutil.rmtree(self._root, ignore_errors=True)

    def test_mainwindow_exports_dir_and_storage_switch_ui(self) -> None:
        app_dir = self._root / "app_home"
        new_dir = self._root / "moved_storage"
        win = MainWindow(
            base_dir=app_dir,
            app_dir=app_dir,
            enable_tray=False,
            enable_harvester=False,
            auto_check_devices=False,
            auto_prompt_unknown=False,
        )
        try:
            # 默认导出目录指向 <storage_root>\exports
            exp_dir = win.get_exports_dir()
            self.assertEqual(exp_dir, (app_dir / "exports").resolve())
            self.assertTrue(exp_dir.is_dir())
            self.assertFalse(is_system_c_drive(exp_dir))

            # 设置页卡片已渲染盘符、剩余空间与默认状态
            self.assertIn(str(app_dir.resolve()), win.page_settings.lbl_storage_dir.text())
            self.assertIn("剩余", win.page_settings.lbl_storage_dir.text())
            self.assertFalse(win.page_settings.btn_reset_storage_dir.isEnabled())

            # 写入一条源数据，通过 change_storage_root 切换并自动复制迁移
            (app_dir / "inbox" / "demo_keep.xps").write_bytes(b"PK\x03\x04demo")
            res = win.change_storage_root(new_dir, migrate_existing=True, interactive=False)
            self.assertTrue(res["ok"])
            self.assertTrue(res["changed"])
            self.assertEqual(Path(load_storage_root(app_dir)).resolve(), new_dir.resolve())
            self.assertTrue((new_dir / "inbox" / "demo_keep.xps").is_file())
            self.assertTrue((app_dir / "inbox" / "demo_keep.xps").is_file())
            # 导出目录与 TEMP/TMP 立即指向新目录
            self.assertEqual(win.get_exports_dir(), (new_dir / "exports").resolve())
            self.assertEqual(Path(os.environ["TEMP"]).resolve(), (new_dir / "tmp").resolve())
            self.assertTrue(win.page_settings.btn_reset_storage_dir.isEnabled())
            self.assertIn(str(new_dir.resolve()), win.page_settings.lbl_storage_dir.text())

            # 验证导出对话框默认路径指向 <new_dir>\exports\*.xlsx（绝不落到 C 盘桌面或文档）
            captured_paths: list[str] = []

            def _fake_save_dialog(_parent, _title, default_path, _filter):
                captured_paths.append(default_path)
                return ("", "")

            with mock.patch("src.ui.main_window.QFileDialog.getSaveFileName", side_effect=_fake_save_dialog):
                win._on_export_xlsx_clicked()
                win._on_export_completed_ledger_clicked()
                win._on_export_ledger_clicked()
                win._on_export_sorted_xps_clicked()

            self.assertEqual(len(captured_paths), 4)
            for p_str in captured_paths:
                self.assertEqual(Path(p_str).resolve().parent, (new_dir / "exports").resolve())
                self.assertFalse(is_system_c_drive(p_str))

            # 恢复默认目录
            res_reset = win.reset_storage_root(migrate_existing=False, interactive=False)
            self.assertTrue(res_reset["ok"])
            self.assertEqual(load_storage_root(app_dir), "")
            self.assertEqual(win.get_exports_dir(), (app_dir / "exports").resolve())
        finally:
            win.force_quit()
            win.deleteLater()
            self._app.processEvents()


class TestSystemDefaultSpoolDirExclusion(unittest.TestCase):
    def test_harvester_excludes_configured_default_spool_dir(self) -> None:
        root = _make_d_tempdir("unit_spool_excl_")
        try:
            fake_default_spool = Path(r"D:\PrintSpool")
            harvester = SpoolHarvester(
                inbox_dir=root / "inbox",
                fallback_spool_dir=root / "spool",
                printer_name="聚合单打印助手",
            )
            with (
                mock.patch("src.printer_manager.get_system_default_spool_dir", return_value=fake_default_spool),
                mock.patch("src.printer_manager.get_configured_spool_dir", return_value=fake_default_spool),
            ):
                ded = harvester._dedicated_spool_dirs()
                self.assertNotIn(fake_default_spool.resolve(), ded)
                self.assertIn((root / "spool").resolve(), ded)
        finally:
            import shutil

            shutil.rmtree(root, ignore_errors=True)

    def test_get_system_default_spool_dir_reads_registry(self) -> None:
        d = get_system_default_spool_dir()
        self.assertTrue(str(d))


if __name__ == "__main__":
    unittest.main()
