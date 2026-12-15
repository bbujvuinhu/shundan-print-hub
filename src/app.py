"""顺单聚合打印台旗舰版应用入口（高 DPI 策略、单实例互斥锁、主题与图标、首次部署引导与自动化验收参数）。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMessageBox

try:  # 确保 QtSvg 插件在 PyInstaller 单文件打包时随主程序被显式发现与加载
    import PySide6.QtSvg  # noqa: F401
except Exception:  # noqa: BLE001
    pass

from .batch_printer import build_raw_concat_bytes
from .gdi_print import compute_gdi_page_placement
from .paths import (
    cleanup_stale_meipass_dirs,
    cleanup_stale_temp_files,
    configure_runtime_temp_dir,
    ensure_default_external_files,
    get_app_dir,
    get_base_dir,
    get_resource_path,
)
from .print_settings import PrinterPrintSettings
from .single_instance import (
    SingleInstanceGuard,
    SingleInstanceWakeServer,
    notify_existing_instance,
)
from .ui.dialogs import PrintSettingsDialog
from .ui.main_window import MainWindow
from .ui.theme import apply_app_theme
from .xps_rewriter import PageSpec, build_reordered_xps_bytes


def _resolve_icon(base_dir: Path) -> QIcon:
    for rel in ("assets/shundan_icon.ico", "assets/shundan_icon.png"):
        for cand in (base_dir / rel, get_resource_path(rel)):
            if cand.is_file():
                icon = QIcon(str(cand))
                if not icon.isNull():
                    return icon
    return QIcon()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="顺单聚合打印台（旗舰版）")
    parser.add_argument("--import-file", action="append", default=[], help="启动后自动导入的面单文件")
    parser.add_argument("--import-erp", default="", help="启动后自动导入并合并的 ERP CSV/Excel 文件")
    parser.add_argument("--wait-jobs", type=int, default=0, help="验收模式：等待自动收单作业数量后执行后续动作")
    parser.add_argument("--wait-timeout", type=int, default=30, help="等待自动收单超时秒数")
    parser.add_argument("--sort-preset", default="", help="验收模式：按指定内置方案名排序")
    parser.add_argument("--sort-rule", default="", help="验收模式：按 rules\\ 中的规则名/文件名排序")
    parser.add_argument("--search", default="", help="验收模式：在搜索框输入关键词过滤")
    parser.add_argument("--scan", default="", help="验收模式：模拟扫码枪输入运单号并回车定位")
    parser.add_argument("--group-by-carrier", action="store_true", help="验收模式：开启按快递分组视图")
    parser.add_argument("--page", type=int, default=0, help="验收模式：切换到指定侧栏页（0=工作台 1=规则 2=台账 3=设置）")
    parser.add_argument("--window-size", default="", help="验收模式：指定窗口尺寸，例如 1024x640 或 1440x900")
    parser.add_argument("--check-all-before-print", action="store_true", help="验收模式：打印前强制勾选全部行")
    parser.add_argument("--duplicate-policy", default="block", help="验收模式重复单策略：block|skip|reprint")
    parser.add_argument("--open-print-settings", action="store_true", help="验收模式：打开打印设置弹窗并截图")
    parser.add_argument("--open-rules-dropdown", action="store_true", help="验收模式：展开规则下拉并截图")
    parser.add_argument("--open-wizard", action="store_true", help="验收模式：打开 3 步部署向导并截图")
    parser.add_argument("--export-xps", default="", help="验收模式：导出排序后的 XPS 路径")
    parser.add_argument("--export-xps-with-pt", action="store_true", help="验收模式：导出 XPS 时同时写入 Job_PT.xml 与单次几何变换")
    parser.add_argument("--export-raw-tspl", default="", help="验收模式：导出排序后拼接的 RAW TSPL 字节流路径")
    parser.add_argument("--verify-gdi-geometry", action="store_true", help="验收模式：校验 GDI 通道 XPS 无重复烘焙几何且 GDI 单次偏移准确")
    parser.add_argument("--select-tracking", default="", help="验收模式：截图前选中指定运单号以展示右侧详情抽屉")
    parser.add_argument("--export-xlsx", default="", help="验收模式：导出当前筛选屏序 Excel 路径")
    parser.add_argument("--print-to", default="", help="验收模式：静默打印到指定目标打印机")
    parser.add_argument("--screenshot", default="", help="验收模式：保存截图路径")
    parser.add_argument("--result-json", default="", help="验收模式：输出结果摘要 JSON 路径")
    parser.add_argument("--auto-exit", action="store_true", help="验收模式：完成后自动退出窗口")
    parser.add_argument("--minimized", action="store_true", help="静默启动并最小化到系统托盘（适合开机自启）")
    parser.add_argument("--wait-wake-timeout", type=float, default=0.0, help="验收模式：等待同目录二次启动唤醒信号的最长秒数")
    parser.add_argument("--skip-wizard", action="store_true", help="跳过首次未部署引导弹窗")
    parser.add_argument("--allow-multi-instance", action="store_true", help="跳过同目录单实例互斥锁检查")
    args, qt_args = parser.parse_known_args(argv if argv is not None else sys.argv[1:])

    # 最早期将 TEMP/TMP/tempfile.tempdir 全量重定向至当前数据根目录\tmp（零 C 盘临时写入）
    base_dir = get_base_dir()
    runtime_tmp_dir = configure_runtime_temp_dir(base_dir)

    # 高 DPI 缩放策略（125%/150% 缩放清晰锐利）
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    ensure_default_external_files(base_dir)
    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName("顺单聚合打印台")
    app.setApplicationDisplayName("顺单聚合打印台")
    apply_app_theme(app)

    icon = _resolve_icon(base_dir)
    if not icon.isNull():
        app.setWindowIcon(icon)

    guard: SingleInstanceGuard | None = None
    wake_server: SingleInstanceWakeServer | None = None
    if not args.allow_multi_instance:
        guard = SingleInstanceGuard(base_dir)
        if not guard.acquire():
            woke = notify_existing_instance(base_dir, files=args.import_file)
            if woke:
                return 0
            if not args.auto_exit:
                QMessageBox.warning(
                    None,
                    "程序已在运行",
                    f"顺单聚合打印台已在当前目录运行：\n{base_dir}\n"
                    "请从系统托盘或任务栏切换到已打开的窗口，避免争抢 19000 收单端口。",
                )
            return 2

    # 仅在确认获得同目录主实例所有权后，才安全清理陈旧临时文件与残留 _MEI* 目录（绝不干扰已运行的主实例）
    cleanup_stale_temp_files(runtime_tmp_dir, max_age_seconds=3600.0)
    cleanup_stale_meipass_dirs()

    has_automation = any(
        [
            args.wait_jobs > 0,
            bool(args.sort_preset),
            bool(args.sort_rule),
            bool(args.search),
            bool(args.scan),
            args.group_by_carrier,
            args.page != 0,
            bool(args.window_size),
            bool(args.open_print_settings),
            bool(args.open_rules_dropdown),
            bool(args.open_wizard),
            bool(args.export_xps),
            bool(args.export_raw_tspl),
            bool(args.verify_gdi_geometry),
            bool(args.export_xlsx),
            bool(args.print_to),
            bool(args.screenshot),
            bool(args.result_json),
            args.auto_exit,
            args.wait_wake_timeout > 0,
        ]
    )

    try:
        win = MainWindow(
            base_dir=base_dir,
            app_dir=get_app_dir(),
            enable_tray=(not has_automation) or bool(args.minimized),
            auto_prompt_unknown=(not has_automation) and (not args.minimized),
        )
        if guard is not None:
            wake_server = SingleInstanceWakeServer(
                base_dir,
                on_activate=win.request_external_activate,
            )
            wake_server.start()

        if args.window_size and "x" in args.window_size.lower():
            parts = args.window_size.lower().split("x", 1)
            try:
                win.resize(int(parts[0]), int(parts[1]))
            except ValueError:
                pass

        if args.minimized and win.tray_icon is not None and win.tray_icon.isVisible():
            win.hide()
        else:
            win.show()

        if args.import_file:
            win.load_xps_files([Path(p) for p in args.import_file])
        if args.import_erp:
            win.import_erp_file(Path(args.import_erp), interactive=False)

        if has_automation:
            _attach_automation(win, app, args, wake_server=wake_server)
        elif not args.skip_wizard and not args.minimized:
            # 正常交互启动：若异步只读体检发现虚拟打印机未部署、仍为旧版 NUL 或配置异常，温和拉起 3 步部署向导
            def _maybe_prompt_first_run_wizard() -> None:
                st = win._last_virtual_status
                if st is None:
                    return
                if st.state in ("not_installed", "legacy_nul", "needs_repair") and not win.pending_unknown_batches:
                    win.open_deployment_wizard()

            QTimer.singleShot(900, _maybe_prompt_first_run_wizard)

        return app.exec()
    finally:
        if wake_server is not None:
            wake_server.stop()
        if guard is not None:
            guard.release()
        # 优雅退出时清理当前数据盘 tmp 目录中未锁定的临时文件
        cleanup_stale_temp_files(runtime_tmp_dir, max_age_seconds=0.0)


def _attach_automation(
    win: MainWindow,
    app: QApplication,
    args: argparse.Namespace,
    *,
    wake_server: SingleInstanceWakeServer | None = None,
) -> None:
    """自动化验收与视觉截图钩子（完全走真实 Model/View、筛选、排序、导出与异步内核）。"""
    state = {"elapsed": 0.0, "done": False, "woke": False}
    result: dict = {
        "frozen": bool(getattr(sys, "frozen", False)),
        "meipass": str(getattr(sys, "_MEIPASS", "") or ""),
        "base_dir": str(win.base_dir),
        "temp_dir": str(win.dirs["tmp"]),
        "exports_dir": str(win.dirs["exports"]),
        "env_temp": str(os.environ.get("TEMP", "")),
        "env_tmp": str(os.environ.get("TMP", "")),
        "tempfile_gettempdir": str(tempfile.gettempdir()),
        "minimized_start": bool(args.minimized),
        "window_visible_initial": bool(win.isVisible()),
        "window_visible": bool(win.isVisible()),
        "external_wake_received": False,
        "single_instance_wake_server_running": bool(wake_server and wake_server.is_running),
        "tcp_receiver_listening": bool(win._tcp_receiver and win._tcp_receiver.is_listening),
        "tcp_endpoint": (
            f"{win._tcp_receiver.tcp_host}:{win._tcp_receiver.bound_port}"
            if win._tcp_receiver is not None
            else ""
        ),
        "window_icon_valid": not win.windowIcon().isNull(),
        "svg_icons": {},
        "external_rules_loaded": [],
        "privacy_redacted": bool(win._prefs.get("privacy_redacted", True)),
        "drawer_snapshot": {},
        "received_jobs": 0,
        "total_rows": 0,
        "duplicate_rows": 0,
        "needs_review_rows": 0,
        "anomaly_all_unchecked": True,
        "alert_visible": False,
        "alert_text": "",
        "visible_rows": 0,
        "visible_printable_page_ids": [],
        "hidden_selected_count": 0,
        "scan_found": None,
        "selected_page_id": "",
        "sorted_order": [],
        "all_records": [],
        "pending_unknown_batches": [],
        "export_count": 0,
        "export_raw_bytes": 0,
        "gdi_geometry_check": None,
        "export_xlsx_result": None,
        "print_result": None,
        "screenshot": "",
    }

    def _on_external_wake(_files: list) -> None:
        state["woke"] = True

    win._harvester_bridge.external_activate.connect(_on_external_wake)

    timer = QTimer(win)
    timer.setInterval(200)

    def _finish_actions() -> None:
        if state["done"]:
            return
        state["done"] = True
        timer.stop()

        if args.page:
            win.switch_page(args.page)

        if args.group_by_carrier:
            win.btn_group_carrier.setChecked(True)

        if args.sort_rule:
            win.reload_external_rules(show_errors=False)
            win.apply_rule_by_name(args.sort_rule)
        elif args.sort_preset:
            win.apply_preset_by_name(args.sort_preset)

        if args.search:
            win.edt_search.setText(args.search)
            win.flush_pending_search()

        if args.scan:
            win.edt_search.setText(args.scan)
            win.flush_pending_search()
            result["scan_found"] = win.locate_by_scanner(args.scan)

        app.processEvents()

        vis_recs = win.proxy_model.visible_records()
        vis_printable = win.get_selected_printable_records(visible_only=True)
        _, hidden_sel_cnt = win.proxy_model.visible_selected_records()
        result["received_jobs"] = win._received_job_count
        result["total_rows"] = len(win.records)
        result["duplicate_rows"] = sum(1 for r in win.records if r.is_duplicate)
        result["needs_review_rows"] = sum(1 for r in win.records if r.needs_review)
        result["anomaly_all_unchecked"] = all(
            not r.selected for r in win.records if (r.is_duplicate or r.needs_review)
        )
        result["external_rules_loaded"] = [r.name for r in win.external_rules]
        result["pending_unknown_batches"] = list(win.pending_unknown_batches)
        result["svg_icons"] = {
            name: {
                "path": str(p),
                "exists": p.is_file(),
                "pixmap_valid": (not QPixmap(str(p)).isNull()) if p.is_file() else False,
            }
            for name in ("check_white.svg", "chevron_down.svg", "spin_up.svg", "spin_down.svg")
            for p in (get_resource_path(f"assets/icons/{name}"),)
        }
        result["alert_visible"] = win.alert_banner.isVisible()
        result["alert_text"] = win.lbl_alert.text()
        result["visible_rows"] = len(vis_recs)
        result["visible_printable_page_ids"] = [r.page_id for r in vis_printable]
        result["hidden_selected_count"] = hidden_sel_cnt
        result["all_records"] = [
            {
                "page_id": r.page_id,
                "carrier": r.carrier,
                "tracking_no": r.tracking_no,
                "source_format": r.source_format,
                "selected": r.selected,
                "is_duplicate": r.is_duplicate,
                "needs_review": r.needs_review,
                "review_reasons": list(r.review_reasons),
                "sku": r.sku,
                "items": [
                    {
                        "name": it.name,
                        "specification": it.specification,
                        "sku": it.sku,
                        "quantity": it.quantity,
                        "unit": it.unit,
                    }
                    for it in (r.items or [])
                ],
                "print_status": r.print_status,
                "batch_state": r.batch_state,
            }
            for r in win.records
        ]
        result["sorted_order"] = [
            {
                "seq": idx,
                "page_id": r.page_id,
                "carrier": r.carrier,
                "tracking_no": r.tracking_no,
                "three_seg_code": r.three_seg_code,
                "province": r.province,
                "city": r.city,
                "sku": r.sku,
                "source_format": r.source_format,
                "source_job": r.source_job,
                "page": r.page,
                "is_duplicate": r.is_duplicate,
                "needs_review": r.needs_review,
                "selected": r.selected,
                "print_status": r.print_status,
            }
            for idx, r in enumerate(vis_recs, start=1)
        ]

        if args.select_tracking:
            target = next((r for r in vis_recs if r.tracking_no == args.select_tracking), None)
            if target is not None:
                win.table_view.select_page_id(target.page_id, scroll=True)
                app.processEvents()
        elif vis_recs and not win.table_view.current_page_id():
            win.table_view.select_page_id(vis_recs[0].page_id, scroll=False)
            app.processEvents()

        result["selected_page_id"] = win.table_view.current_page_id()
        result["drawer_snapshot"] = {
            "privacy_badge": win.detail_drawer.lbl_privacy_badge.text(),
            "recipient": win.detail_drawer.lbl_recipient.text(),
            "phone": win.detail_drawer.lbl_phone.text(),
            "address": win.detail_drawer.lbl_address.text(),
            "items_badge": win.detail_drawer.lbl_items_badge.text(),
            "tracking": win.detail_drawer.lbl_tracking.text(),
        }

        if args.export_xps:
            if args.export_xps_with_pt:
                pt_cfg = PrinterPrintSettings(
                    paper_preset="100x150",
                    width_mm=100.0,
                    height_mm=150.0,
                    orientation="portrait",
                    scale_mode="actual",
                    offset_x_mm=1.5,
                    offset_y_mm=-1.0,
                    copies=1,
                    compat_gdi=False,
                    dpi=203,
                )
                result["export_count"] = win.export_sorted_xps_to(
                    Path(args.export_xps),
                    print_settings=pt_cfg,
                    apply_geometry=True,
                )
            else:
                result["export_count"] = win.export_sorted_xps_to(Path(args.export_xps))

        if args.export_raw_tspl:
            raw_recs = [
                r
                for r in win.get_selected_printable_records(visible_only=True)
                if (r.source_format or "").upper() == "RAW"
            ]
            raw_bytes = build_raw_concat_bytes(raw_recs) if raw_recs else b""
            out_raw = Path(args.export_raw_tspl)
            out_raw.parent.mkdir(parents=True, exist_ok=True)
            out_raw.write_bytes(raw_bytes)
            result["export_raw_bytes"] = len(raw_bytes)

        if args.verify_gdi_geometry:
            xps_recs = [
                r
                for r in win.get_selected_printable_records(visible_only=True)
                if (r.source_format or "XPS").upper() == "XPS"
            ]
            if xps_recs:
                specs = [PageSpec(r.source_path, r.page_index) for r in xps_recs[:2]]
                gdi_cfg = PrinterPrintSettings(
                    paper_preset="100x150",
                    width_mm=100.0,
                    height_mm=150.0,
                    orientation="portrait",
                    scale_mode="actual",
                    offset_x_mm=2.54,
                    offset_y_mm=-1.27,
                    copies=2,
                    compat_gdi=True,
                    dpi=203,
                )
                gdi_xps_bytes = build_reordered_xps_bytes(
                    specs, print_settings=None, apply_geometry=False
                )
                import io as _io

                with zipfile.ZipFile(_io.BytesIO(gdi_xps_bytes), "r") as zf:
                    names = zf.namelist()
                    has_job_pt = any("job_pt.xml" in n.lower() for n in names)
                    fpage_texts = [
                        zf.read(n).decode("utf-8", errors="ignore")
                        for n in names
                        if n.lower().endswith(".fpage")
                    ]
                    has_baked_canvas = any("<Canvas RenderTransform=" in t for t in fpage_texts)
                # GDI 单次偏移精确换算校验：2.54mm @ 203DPI = 20px，-1.27mm @ 203DPI = -10px
                dst_x, dst_y, dst_w, dst_h = compute_gdi_page_placement(
                    800,
                    1200,
                    dev_w=800,
                    dev_h=1200,
                    dev_dpi_x=203,
                    dev_dpi_y=203,
                    phys_off_x=0,
                    phys_off_y=0,
                    settings=gdi_cfg,
                )
                result["gdi_geometry_check"] = {
                    "page_count": len(specs),
                    "has_job_pt": has_job_pt,
                    "has_baked_canvas": has_baked_canvas,
                    "dst_rect": [dst_x, dst_y, dst_w, dst_h],
                    "expected_offset_px": [20, -10],
                    "no_double_geometry": (not has_job_pt)
                    and (not has_baked_canvas)
                    and (dst_x == 20 and dst_y == -10 and dst_w == 800 and dst_h == 1200),
                }

        if args.export_xlsx:
            out_xlsx = Path(args.export_xlsx)
            done_box: list[dict] = []
            win.async_jobs.export_finished.connect(lambda _jid, res: done_box.append(res))
            win.export_current_view_xlsx_async(out_xlsx)
            win.async_jobs.wait_for_done(10000)
            app.processEvents()
            result["export_xlsx_result"] = done_box[-1] if done_box else None

        if args.print_to:
            if args.check_all_before_print:
                for r in win.records:
                    if r.page_index > 0:
                        win.table_model.set_record_selected(r.page_id, True)
            win.refresh_target_printers()
            idx = win.cb_printer.findText(args.print_to)
            if idx >= 0:
                win.cb_printer.setCurrentIndex(idx)
            result["print_result"] = win.print_selected_to(
                args.print_to,
                silent=True,
                duplicate_policy=args.duplicate_policy,
            )

        def _capture_and_exit() -> None:
            if args.screenshot:
                shot_path = Path(args.screenshot)
                shot_path.parent.mkdir(parents=True, exist_ok=True)
                if args.open_print_settings:
                    pname = win.cb_printer.currentText().strip() or "热敏面单打印机"
                    dlg = PrintSettingsDialog(
                        pname,
                        win._get_current_print_settings(pname),
                        ocr_enabled=win.print_settings_store.ocr_enabled,
                        parent=win,
                    )
                    dlg.show()
                    app.processEvents()
                    dlg.grab().save(str(shot_path), "PNG")
                    dlg.close()
                elif args.open_wizard:
                    from .ui.dialogs import DeploymentWizardDialog

                    dlg = DeploymentWizardDialog(
                        win.dirs["spool"],
                        initial_status=win._last_virtual_status,
                        parent=win,
                    )
                    dlg.show()
                    app.processEvents()
                    dlg.grab().save(str(shot_path), "PNG")
                    dlg.close()
                elif args.open_rules_dropdown:
                    win.cb_rules.showPopup()
                    app.processEvents()
                    base_pix = win.grab()
                    popup = win.cb_rules.view().window()
                    if popup is not None and popup.isVisible():
                        pop_pix = popup.grab()
                        rel_pos = popup.mapToGlobal(QPoint(0, 0)) - win.mapToGlobal(QPoint(0, 0))
                        painter = QPainter(base_pix)
                        painter.drawPixmap(rel_pos, pop_pix)
                        painter.end()
                    base_pix.save(str(shot_path), "PNG")
                    win.cb_rules.hidePopup()
                else:
                    if vis_recs and not win.table_view.current_page_id():
                        win.table_view.select_page_id(vis_recs[0].page_id, scroll=False)
                        app.processEvents()
                    pix = win.grab()
                    pix.save(str(shot_path), "PNG")
                result["screenshot"] = str(shot_path)

            result["window_visible"] = bool(win.isVisible())
            result["external_wake_received"] = bool(state["woke"])
            if args.result_json:
                rj = Path(args.result_json)
                rj.parent.mkdir(parents=True, exist_ok=True)
                rj.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

            if args.auto_exit:
                win.force_quit()
                app.quit()

        delay_ms = 1400 if (args.screenshot and vis_recs) else 300
        QTimer.singleShot(delay_ms, _capture_and_exit)

    def _run_finish_safely() -> None:
        try:
            _finish_actions()
        except Exception as exc:  # noqa: BLE001
            result["automation_error"] = repr(exc)
            result["window_visible"] = bool(win.isVisible())
            result["external_wake_received"] = bool(state["woke"])
            if args.result_json:
                rj = Path(args.result_json)
                rj.parent.mkdir(parents=True, exist_ok=True)
                rj.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            if args.auto_exit:
                win.force_quit()
                app.quit()

    def _tick() -> None:
        state["elapsed"] += 0.2
        if args.wait_wake_timeout > 0:
            if state["woke"] or state["elapsed"] >= args.wait_wake_timeout:
                _run_finish_safely()
        elif args.wait_jobs > 0:
            if win._received_job_count >= args.wait_jobs or state["elapsed"] >= args.wait_timeout:
                _run_finish_safely()
        else:
            _run_finish_safely()

    timer.timeout.connect(_tick)
    QTimer.singleShot(300, timer.start)
