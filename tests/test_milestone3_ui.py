"""Milestone 3 旗舰 PySide6 Model/View UI 自动化验收测试套件。

严格全程 mock Windows 打印队列与 Spooler，绝不修改本机任何打印环境或注册表：
1. 主窗口实例化、自定义图标、4 个侧栏页切换、1024×640 与 1440×900 视口布局及离屏渲染验收；
2. 筛选态安全打印：visible_selected_records() 与 hidden_selected_count 精确上报，隐藏行绝不进入放行清单；
3. 按快递分组开/关切换 + 拖拽重排 + 上移/下移与 visible_page_ids() 顺序严格一致；
4. 后台新单追加与单页补识别原地更新期间 model_reset_count == 0，Pause Guard 暂存与平滑合入；
5. 重复单、缺单号待核单、unknown 单默认 selected=False 且在 BatchPrintConfirmDialog 默认跳过拦截，显式授权后才放行；
6. 启动存在 unknown 批次时自动检测恢复，核对出纸/未出纸后状态与 SQLite 历史库同步更新；
7. 默认隐私脱敏红线断言（主表 + 右侧核验抽屉绝不露明文手机号/姓名/详址 + 默认原单遮罩）与点击运单号复制按钮写剪贴板；
8. 工作台触发按当前筛选与屏序经 AsyncJobManager 导出 .xlsx，回读校验屏序、一单多款保原序、文本单元格与隐私脱敏。
"""

from __future__ import annotations

import os
import tempfile
import unittest
import pytest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["JUHE_MUTE_BEEP"] = "1"

import openpyxl
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from src import main_window as compat_main_window
from src.history_db import HistoryDB
from src.models import (
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_PENDING,
    BATCH_STATE_SUBMITTED,
    BATCH_STATE_UNKNOWN,
    DUPLICATE_KIND_NONE,
    DUPLICATE_KIND_SESSION,
    ProductItem,
    WaybillRecord,
    apply_safety_review_policy,
)
from src.print_settings import PrinterPrintSettings
from src.printer_manager import VirtualPrinterStatus
from src.ui.dialogs import BatchPrintConfirmDialog, DeploymentWizardDialog, ManualOverrideDialog
from src.ui.main_window import MainWindow
from src.ui.table_model import (
    COL_TRACKING,
    ROLE_ROW_KIND,
    TABLE_COLUMNS,
    WaybillItemDelegate,
)
from src.ui.theme import apply_app_theme


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        apply_app_theme(app)
    return app


def _mock_virtual_status(installed: bool = True, spool_dir: Path | None = None) -> VirtualPrinterStatus:
    return VirtualPrinterStatus(
        installed=installed,
        driver_ok=installed,
        keep_printed_jobs=installed,
        port_name="NUL" if installed else "",
        spool_dir=spool_dir,
        detail="已安装 · 收单中（端口 NUL）" if installed else "未安装虚拟打印机",
    )


def _make_record(
    idx: int,
    *,
    carrier: str = "顺丰",
    tracking_no: str = "",
    three_seg: str = "755-A01-01",
    province: str = "浙江省",
    city: str = "杭州市",
    recipient: str = "张三丰",
    phone: str = "13812345678",
    address: str = "浙江省杭州市西湖区文三路88号科技园A栋502室",
    items: list[ProductItem] | None = None,
    order_remark: str = "",
    is_duplicate: bool = False,
    batch_state: str = BATCH_STATE_PENDING,
    selected: bool | None = None,
) -> WaybillRecord:
    rec = WaybillRecord(
        seq=idx,
        orig_order=idx,
        page=idx,
        page_index=idx,
        page_id=f"pg_m3ui0000000000_{idx:04d}",
        file_sha256="m3ui000000000000000000000000000000000000000000000000000000000000",
        source_file="batch_test.xps",
        source_path="fake_batch.xps",
        source_job="ERP_Batch_01",
        carrier=carrier,
        tracking_no=tracking_no,
        three_seg_code=three_seg,
        province=province,
        city=city,
        recipient=recipient,
        privacy_phone=phone,
        address=address,
        items=items or [],
        product_info="; ".join(it.text or it.name for it in (items or [])),
        order_remark=order_remark,
        is_duplicate=is_duplicate,
        duplicate_count=2 if is_duplicate else 1,
        duplicate_kind=DUPLICATE_KIND_SESSION if is_duplicate else DUPLICATE_KIND_NONE,
        duplicate_info="重复（第 2 次，首次 2026-12-14）" if is_duplicate else "",
        batch_state=batch_state,
    )
    apply_safety_review_policy(rec, preserve_manual_selection=False)
    if selected is not None:
        rec.selected = selected
    return rec


def _wait_async(win: MainWindow, app: QApplication, timeout_ms: int = 8000) -> None:
    win.async_jobs.wait_for_done(timeout_ms)
    for _ in range(5):
        app.processEvents()


class TestMilestone3FlagshipUI(unittest.TestCase):
    def setUp(self) -> None:
        self.app = _get_qapp()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.base_dir = self.tmp_dir / "appdata"
        self._patches = [
            mock.patch.object(
                compat_main_window,
                "get_virtual_printer_status",
                return_value=_mock_virtual_status(installed=True, spool_dir=self.base_dir / "spool"),
            ),
            mock.patch.object(
                compat_main_window,
                "list_printers",
                return_value=["Thermal_76x130", "Thermal_100x150"],
            ),
            mock.patch.object(compat_main_window.SpoolHarvester, "poll_once", return_value=[]),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _create_window(self, **kwargs) -> MainWindow:
        win = MainWindow(
            base_dir=self.base_dir,
            enable_tray=False,
            enable_harvester=False,
            auto_check_devices=True,
            **kwargs,
        )
        _wait_async(win, self.app)
        return win

    # ------------------------------------------------------------------
    # 1. 主窗口实例化、图标、侧栏切换与 1024×640 / 1440×900 视口布局验收
    # ------------------------------------------------------------------
    def test_01_window_instantiation_icon_pages_and_viewports(self) -> None:
        win = self._create_window()
        try:
            self.assertFalse(win.windowIcon().isNull(), "主窗口应正确加载专属图标 shundan_icon")
            self.assertEqual(win.page_stack.count(), 6)
            self.assertEqual(win.table_model.columnCount(), len(TABLE_COLUMNS))
            self.assertEqual(len(TABLE_COLUMNS), 10)
            self.assertIn("AI 状态", TABLE_COLUMNS)

            for page_idx in (0, 1, 2, 3, 4, 5, 0):
                win.switch_page(page_idx)
                self.app.processEvents()
                self.assertEqual(win.page_stack.currentIndex(), page_idx)

            # 分别验证 1024×640（1280×800 @ 125% DPI 逻辑屏）与 1440×900 无越界/裁剪异常
            for width, height in ((1024, 640), (1440, 900)):
                win.resize(width, height)
                win.show()
                self.app.processEvents()

                # 主 CTA 按钮与工具栏控件必须在窗口可见区域内完整容纳
                btn_geo = win.btn_print.geometry()
                top_right_in_win = win.btn_print.mapTo(win, btn_geo.bottomRight() - btn_geo.topLeft())
                self.assertLessEqual(top_right_in_win.x(), width + 2, f"{width}x{height} 下确认打印按钮不应越出右边界")
                self.assertGreater(win.table_view.width(), 400, f"{width}x{height} 下主表格宽度应充裕可读")

                # 离屏抓图验证实际绘制不崩溃
                pix = win.grab()
                self.assertFalse(pix.isNull())
                self.assertEqual(pix.width(), width)
                self.assertEqual(pix.height(), height)

            # 首次部署向导只读检测渲染（绝不触碰 Spooler）
            wiz = DeploymentWizardDialog(
                win.dirs["spool"],
                initial_status=_mock_virtual_status(installed=False),
                parent=win,
            )
            wiz.show()
            self.app.processEvents()
            self.assertFalse(wiz.grab().isNull())
            wiz.close()
        finally:
            win.force_quit()
            self.app.processEvents()

    # ------------------------------------------------------------------
    # 2. 筛选态安全打印：隐藏行绝不进入 BatchPrintConfirmDialog 放行清单
    # ------------------------------------------------------------------
    def test_02_filtered_safe_print_and_hidden_selected_guard(self) -> None:
        win = self._create_window()
        try:
            recs = [
                _make_record(1, carrier="圆通", tracking_no="YT1000000000001", selected=True),
                _make_record(2, carrier="顺丰", tracking_no="SF1000000000002", selected=True),
                _make_record(3, carrier="圆通", tracking_no="YT1000000000003", selected=True),
                _make_record(4, carrier="顺丰", tracking_no="SF1000000000004", selected=True),
                _make_record(5, carrier="中通", tracking_no="75100000000005", selected=False),
            ]
            win.table_model.set_records(recs)

            # 筛选仅显示「圆通」
            win.edt_search.setText("圆通")
            self.app.processEvents()

            vis_sel, hidden_cnt = win.proxy_model.visible_selected_records()
            self.assertEqual([r.tracking_no for r in vis_sel], ["YT1000000000001", "YT1000000000003"])
            self.assertEqual(hidden_cnt, 2)

            dlg = BatchPrintConfirmDialog(
                vis_sel,
                "Thermal_76x130",
                PrinterPrintSettings(),
                hidden_selected_count=hidden_cnt,
                parent=win,
            )
            self.assertFalse(dlg.hidden_banner.isHidden())
            self.assertIn("2", dlg.lbl_hidden_warning.text())
            confirmed = dlg.get_confirmed_records()
            self.assertEqual([r.tracking_no for r in confirmed], ["YT1000000000001", "YT1000000000003"])
            self.assertNotIn("SF1000000000002", [r.tracking_no for r in confirmed])
            self.assertNotIn("SF1000000000004", [r.tracking_no for r in confirmed])
            dlg.close()
        finally:
            win.force_quit()
            self.app.processEvents()

    # ------------------------------------------------------------------
    # 3. 快递分组开/关 + 拖拽重排 + 上移/下移与 visible_page_ids() 完全一致
    # ------------------------------------------------------------------
    def test_03_carrier_grouping_drag_and_move_order_consistency(self) -> None:
        win = self._create_window()
        try:
            recs = [
                _make_record(1, carrier="圆通", tracking_no="YT2000000000001", selected=True),
                _make_record(2, carrier="顺丰", tracking_no="SF2000000000002", selected=False),
                _make_record(3, carrier="圆通", tracking_no="YT2000000000003", selected=True),
                _make_record(4, carrier="顺丰", tracking_no="SF2000000000004", selected=True),
                _make_record(5, carrier="中通", tracking_no="75200000000005", selected=True),
            ]
            win.table_model.set_records(recs)
            selected_before = {r.page_id: r.selected for r in recs}

            # 开启按快递分组：按首次出现顺序（圆通 -> 顺丰 -> 中通）
            win.btn_group_carrier.setChecked(True)
            self.app.processEvents()
            self.assertTrue(win.table_model.grouped_by_carrier)

            # 存在 3 个分组头行 + 5 个记录行 = 8 行
            self.assertEqual(win.proxy_model.rowCount(), 8)
            group_rows = [
                r for r in range(win.proxy_model.rowCount())
                if win.proxy_model.data(win.proxy_model.index(r, 0), ROLE_ROW_KIND) == "group"
            ]
            self.assertEqual(len(group_rows), 3)
            self.assertEqual(
                win.proxy_model.visible_page_ids(),
                [recs[0].page_id, recs[2].page_id, recs[1].page_id, recs[3].page_id, recs[4].page_id],
            )
            # 勾选态与 page_id 身份完全保留
            self.assertEqual({r.page_id: r.selected for r in win.records}, selected_before)

            # 分组态下筛选「顺丰」：自动隐藏空组头（仅保留 1 个顺丰组头 + 2 条记录 = 3 行）
            win.edt_search.setText("顺丰")
            self.app.processEvents()
            self.assertEqual(win.proxy_model.rowCount(), 3)
            self.assertEqual(win.proxy_model.visible_page_ids(), [recs[1].page_id, recs[3].page_id])

            # 组内下移一位：SF2 与 SF4 互换
            self.assertTrue(win.proxy_model.move_visible_page(recs[1].page_id, +1))
            self.assertEqual(win.proxy_model.visible_page_ids(), [recs[3].page_id, recs[1].page_id])

            # 清空搜索并关闭分组
            win.edt_search.setText("")
            win.btn_group_carrier.setChecked(False)
            self.app.processEvents()
            self.assertFalse(win.table_model.grouped_by_carrier)
            self.assertEqual(win.proxy_model.rowCount(), 5)

            # 拖拽重排：把最后一条（中通 #5）拖到首位
            vis_before_drag = win.proxy_model.visible_page_ids()
            self.assertTrue(win.proxy_model.reorder_visible_drag(vis_before_drag[-1], vis_before_drag[0]))
            vis_after_drag = win.proxy_model.visible_page_ids()
            self.assertEqual(vis_after_drag[0], vis_before_drag[-1])
            self.assertEqual(vis_after_drag[1:], vis_before_drag[:-1])

            # 上移/下移校验
            second_pid = vis_after_drag[1]
            self.assertTrue(win.proxy_model.move_visible_page(second_pid, -1))
            self.assertEqual(win.proxy_model.visible_page_ids()[0], second_pid)
        finally:
            win.force_quit()
            self.app.processEvents()

    # ------------------------------------------------------------------
    # 4. 零 reset 增量追加 / 单页原地刷新 + Pause Guard 暂存与平滑合入
    # ------------------------------------------------------------------
    def test_04_zero_reset_incremental_updates_and_pause_guard(self) -> None:
        win = self._create_window()
        try:
            r1 = _make_record(1, carrier="圆通", tracking_no="YT3000000000001")
            r2 = _make_record(2, carrier="待确认", tracking_no="")
            win.table_model.set_records([r1, r2])
            self.assertEqual(win.table_model.model_reset_count, 0)

            # 1. 后台追加新单：beginInsertRows 增量插入，model_reset_count == 0
            r3 = _make_record(3, carrier="顺丰", tracking_no="SF3000000000003")
            win.table_model.append_records([r3])
            self.assertEqual(win.table_model.record_count(), 3)
            self.assertEqual(win.table_model.model_reset_count, 0)

            # 2. 单页补识别原地刷新：dataChanged 原地更新，model_reset_count == 0
            r2_fixed = _make_record(2, carrier="中通", tracking_no="75300000000002")
            r2_fixed.page_id = r2.page_id
            self.assertTrue(win.table_model.update_record_in_place(r2_fixed))
            self.assertEqual(win.table_model.get_record(r2.page_id).tracking_no, "75300000000002")
            self.assertEqual(win.table_model.model_reset_count, 0)

            # 3. 开启 Pause Guard：新单与补识别暂存不打断当前视图
            win.table_model.set_mutations_paused(True)
            r4 = _make_record(4, carrier="韵达", tracking_no="43300000000004")
            r1_upd = _make_record(1, carrier="圆通", tracking_no="YT3000000000001", order_remark="加急发出")
            r1_upd.page_id = r1.page_id

            win.table_model.append_records([r4])
            win.table_model.update_record_in_place(r1_upd)

            # 暂停期间视图行数与旧内容保持静止
            self.assertEqual(win.table_model.record_count(), 3)
            self.assertEqual(win.table_model.get_record(r1.page_id).order_remark, "")
            self.assertEqual(win.table_model.pending_mutation_count, 2)

            # 解除 Pause Guard -> 自动一次性平滑合入，仍保持 model_reset_count == 0
            win.table_model.set_mutations_paused(False)
            self.assertEqual(win.table_model.record_count(), 4)
            self.assertEqual(win.table_model.get_record(r1.page_id).order_remark, "加急发出")
            self.assertEqual(win.table_model.pending_mutation_count, 0)
            self.assertEqual(win.table_model.model_reset_count, 0)
        finally:
            win.force_quit()
            self.app.processEvents()

    # ------------------------------------------------------------------
    # 5. 重复单 / 缺单号待核单 / unknown 单默认不勾 + 弹窗三类默认跳过拦截与显式授权
    # ------------------------------------------------------------------
    def test_05_anomaly_safety_defaults_and_batch_confirm_interception(self) -> None:
        win = self._create_window()
        try:
            rec_safe = _make_record(1, carrier="顺丰", tracking_no="SF4000000000001")
            rec_dup = _make_record(2, carrier="圆通", tracking_no="YT4000000000002", is_duplicate=True)
            rec_missing = _make_record(3, carrier="待确认", tracking_no="")
            rec_unknown = _make_record(4, carrier="中通", tracking_no="75400000000004", batch_state=BATCH_STATE_UNKNOWN)

            # 默认安全策略断言：异常单全部 selected=False，仅安全单 selected=True
            self.assertTrue(rec_safe.selected)
            self.assertFalse(rec_dup.selected)
            self.assertFalse(rec_missing.selected)
            self.assertFalse(rec_unknown.selected)

            # 即便操作员手动全部勾上，进入 BatchPrintConfirmDialog 后三类异常仍默认勾选跳过！
            all_recs = [rec_safe, rec_dup, rec_missing, rec_unknown]
            for r in all_recs:
                r.selected = True
            win.table_model.set_records(all_recs)

            dlg = BatchPrintConfirmDialog(all_recs, "Thermal_76x130", PrinterPrintSettings(), parent=win)
            self.assertTrue(dlg.chk_skip_duplicates.isChecked())
            self.assertTrue(dlg.chk_skip_review.isChecked())
            self.assertTrue(dlg.chk_skip_unknown.isChecked())
            self.assertFalse(dlg.chk_authorize_risk.isChecked())

            # 默认仅放行安全单
            self.assertEqual([r.page_id for r in dlg.get_confirmed_records()], [rec_safe.page_id])

            # 取消跳过重复但尚未勾选人工授权 -> 仍被拦截，提交按钮禁用
            dlg.chk_skip_duplicates.setChecked(False)
            self.assertFalse(dlg.btn_confirm.isEnabled())
            self.assertEqual([r.page_id for r in dlg.get_confirmed_records()], [rec_safe.page_id])

            # 勾选显式人工授权 -> 仅放行安全单 + 授权的重复单（待核和 unknown 仍保持跳过）
            dlg.chk_authorize_risk.setChecked(True)
            self.assertTrue(dlg.btn_confirm.isEnabled())
            self.assertTrue(dlg.has_reprint_override())
            self.assertEqual(
                [r.page_id for r in dlg.get_confirmed_records()],
                [rec_safe.page_id, rec_dup.page_id],
            )
            dlg.close()
        finally:
            win.force_quit()
            self.app.processEvents()

    # ------------------------------------------------------------------
    # 6. 启动存在 unknown 批次恢复检测 + 人工核对出纸/未出纸同步数据库与界面
    # ------------------------------------------------------------------
    @pytest.mark.usefixtures("formal_session")
    def test_06_startup_unknown_recovery_and_reconcile_sync(self) -> None:
        # 预先写入数据库模拟上次打印进程在 submitting 状态崩溃
        db_path = self.base_dir / "data" / "history.sqlite"
        db = HistoryDB(db_path)
        r1 = _make_record(1, carrier="顺丰", tracking_no="SF5000000000001")
        r2 = _make_record(2, carrier="圆通", tracking_no="YT5000000000002")
        db.record_received_batch([r1, r2])
        b1 = db.begin_print_batch("idem_crash_1", [r1.page_id], "Thermal_76x130")
        b2 = db.begin_print_batch("idem_crash_2", [r2.page_id], "Thermal_76x130")
        db.close()

        # 启动主窗口 -> 自动把 submitting 转为 unknown 并收集到 pending_unknown_batches
        win = self._create_window()
        try:
            self.assertEqual(len(win.pending_unknown_batches), 2)
            self.assertFalse(win.alert_banner.isHidden())
            self.assertEqual(win.table_model.get_record(r1.page_id).batch_state, BATCH_STATE_UNKNOWN)
            self.assertFalse(win.table_model.get_record(r1.page_id).selected)

            dlg = win.open_unknown_recovery_dialog(auto_exec=False)
            self.assertIsNotNone(dlg)

            # 定位两个批次所在行并分别核对：b1 已确认出纸，b2 未出纸允许重打
            bid_to_row = {str(b["batch_id"]): i for i, b in enumerate(dlg._batches)}
            dlg.reconcile_batch_at(bid_to_row[b1["batch_id"]], "confirmed")
            dlg.reconcile_batch_at(bid_to_row[b2["batch_id"]], "not_printed")
            self.app.processEvents()

            # 验证内存模型与 SQLite 双同步
            self.assertEqual(win.table_model.get_record(r1.page_id).batch_state, BATCH_STATE_CONFIRMED)
            self.assertEqual(win.table_model.get_record(r2.page_id).batch_state, BATCH_STATE_PENDING)
            self.assertFalse(win.table_model.get_record(r2.page_id).selected)  # 绝不自动重勾重打
            self.assertEqual(len(win.pending_unknown_batches), 0)

            b1_db = win.history_db.get_print_batch(b1["batch_id"])
            b2_db = win.history_db.get_print_batch(b2["batch_id"])
            self.assertEqual(b1_db["status"], BATCH_STATE_CONFIRMED)
            self.assertEqual(b2_db["status"], "failed")
            dlg.close()
        finally:
            win.force_quit()
            self.app.processEvents()

    # ------------------------------------------------------------------
    # 7. 默认隐私脱敏红线断言 + 点击运单号复制按钮写剪贴板
    # ------------------------------------------------------------------
    def test_07_default_privacy_redaction_and_copy_tracking_button(self) -> None:
        win = self._create_window()
        try:
            secret_name = "诸葛孔明"
            secret_phone = "13987654321"
            secret_street = "文三路88号科技园A栋502室"

            rec = _make_record(
                1,
                carrier="顺丰",
                tracking_no="SF6000000000123456",
                recipient=secret_name,
                phone=secret_phone,
                address=f"浙江省杭州市西湖区{secret_street}",
                items=[
                    ProductItem(name="纯棉圆领T恤", sku="001234", specification="白色/L", quantity=2, unit="件", text="纯棉圆领T恤 白色/L ×2件"),
                    ProductItem(name="运动休闲短裤", sku="005678", specification="黑色/XL", quantity=1, unit="条", text="运动休闲短裤 黑色/XL ×1条"),
                ],
                order_remark="请勿放菜鸟驿站，电话联系 13987654321",
            )
            win.table_model.set_records([rec])
            win.resize(1360, 820)
            win.show()
            win.table_view.select_page_id(rec.page_id)
            self.app.processEvents()

            # 1. 主表全部列 DisplayRole 与 ToolTip 绝不包含明文姓名、手机号、街道门牌
            table_texts: list[str] = []
            for col in range(win.proxy_model.columnCount()):
                idx = win.proxy_model.index(0, col)
                for role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
                    val = win.proxy_model.data(idx, role)
                    if val is not None:
                        table_texts.append(str(val))
            joined_table = "\n".join(table_texts)
            self.assertNotIn(secret_name, joined_table)
            self.assertNotIn(secret_phone, joined_table)
            self.assertNotIn(secret_street, joined_table)
            self.assertIn("SF6000000000123456", joined_table)

            # 2. 右侧核验抽屉默认文本绝不包含明文姓名、手机号、街道门牌，且原单高清图处于遮罩态
            self.assertTrue(win.detail_drawer.isHidden())
            win.btn_toggle_drawer.click()
            self.app.processEvents()
            drawer_text = win.detail_drawer.collect_visible_text()
            self.assertNotIn(secret_name, drawer_text)
            self.assertNotIn(secret_phone, drawer_text)
            self.assertNotIn(secret_street, drawer_text)
            self.assertIn("诸**明", drawer_text)
            self.assertIn("139****4321", drawer_text)
            self.assertIn("已脱敏", drawer_text)
            self.assertFalse(win.detail_drawer.preview_mask_box.isHidden())
            self.assertTrue(win.detail_drawer.preview_image_label.isHidden())

            # 3. 模拟点击表格运单号列右侧复制微按钮 -> 写入剪贴板并发射 tracking_copied
            copied_events: list[str] = []
            win.table_view.tracking_copied.connect(copied_events.append)

            tracking_idx = win.proxy_model.index(0, COL_TRACKING)
            cell_rect = win.table_view.visualRect(tracking_idx)
            copy_center = WaybillItemDelegate.copy_button_rect(cell_rect).center()
            ev = QMouseEvent(
                QEvent.Type.MouseButtonPress,
                QPointF(copy_center),
                QPointF(copy_center),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            win.table_view.mousePressEvent(ev)
            self.app.processEvents()

            self.assertEqual(copied_events, ["SF6000000000123456"])
            self.assertEqual(QApplication.clipboard().text(), "SF6000000000123456")
        finally:
            win.force_quit()
            self.app.processEvents()

    # ------------------------------------------------------------------
    # 8. 工作台按当前筛选与屏序经 AsyncJobManager 导出 .xlsx 并回读校验
    # ------------------------------------------------------------------
    def test_08_async_screen_order_xlsx_export_with_multi_items_and_text_cells(self) -> None:
        win = self._create_window()
        try:
            r1 = _make_record(
                1,
                carrier="圆通",
                tracking_no="78901234567890123456",
                three_seg="001-002-003",
                items=[
                    ProductItem(name="纯棉T恤", sku="000123", specification="白/M", quantity=2, unit="件", text="纯棉T恤 白/M ×2"),
                    ProductItem(name="冰丝袜", sku="000456", specification="黑/均码", quantity=3, unit="双", text="冰丝袜 黑/均码 ×3"),
                ],
                order_remark="周末送达",
            )
            r2 = _make_record(
                2,
                carrier="顺丰",
                tracking_no="SF999999999999999",
                items=[ProductItem(name="隐藏项", sku="999999", quantity=1, unit="件", text="隐藏项 ×1")],
            )
            r3 = _make_record(
                3,
                carrier="圆通",
                tracking_no="78901234567890123499",
                three_seg="009-010-011",
                items=[ProductItem(name="帆布包", sku="000789", specification="米白", quantity=1, unit="个", text="帆布包 米白 ×1")],
            )
            win.table_model.set_records([r1, r2, r3])

            # 筛选仅看「圆通」，再把 r3 移到 r1 之前（屏幕顺序变为：r3 -> r1）
            win.edt_search.setText("圆通")
            self.app.processEvents()
            self.assertTrue(win.proxy_model.move_visible_page(r3.page_id, -1))
            self.assertEqual(win.proxy_model.visible_page_ids(), [r3.page_id, r1.page_id])

            out_xlsx = self.tmp_dir / "workbench_export.xlsx"
            finished_results: list[dict] = []
            win.async_jobs.export_finished.connect(lambda _jid, res: finished_results.append(res))

            win.export_current_view_xlsx_async(out_xlsx)
            _wait_async(win, self.app)

            self.assertEqual(len(finished_results), 1)
            self.assertTrue(out_xlsx.is_file())

            wb = openpyxl.load_workbook(str(out_xlsx))
            try:
                ws = wb["面单明细"]
                headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
                col_map = {h: i + 1 for i, h in enumerate(headers)}

                # 不应包含明文隐私列
                self.assertNotIn("收件人", headers)
                self.assertNotIn("隐私号", headers)
                self.assertNotIn("地址", headers)

                # 共 3 行明细：屏序1=r3(1款)，屏序2=r1(第1款)，屏序2=r1(第2款)
                self.assertEqual(ws.max_row, 4)

                # 校验屏序与多款连续保原序
                self.assertEqual(ws.cell(2, col_map["屏序"]).value, 1)
                self.assertEqual(ws.cell(2, col_map["运单号"]).value, "78901234567890123499")
                self.assertEqual(ws.cell(2, col_map["SKU"]).value, "000789")

                self.assertEqual(ws.cell(3, col_map["屏序"]).value, 2)
                self.assertEqual(ws.cell(3, col_map["运单号"]).value, "78901234567890123456")
                self.assertEqual(ws.cell(3, col_map["款序"]).value, 1)
                self.assertEqual(ws.cell(3, col_map["商品名称"]).value, "纯棉T恤")
                self.assertEqual(ws.cell(3, col_map["SKU"]).value, "000123")

                self.assertEqual(ws.cell(4, col_map["屏序"]).value, 2)
                self.assertEqual(ws.cell(4, col_map["款序"]).value, 2)
                self.assertEqual(ws.cell(4, col_map["商品名称"]).value, "冰丝袜")
                self.assertEqual(ws.cell(4, col_map["SKU"]).value, "000456")

                # 严格文本单元格红线：20位数字运单号与前导零 SKU 绝不变科学计数法或去零
                for r_idx in (2, 3, 4):
                    for col_name in ("运单号", "三段码", "SKU", "page_id"):
                        cell = ws.cell(r_idx, col_map[col_name])
                        self.assertEqual(cell.data_type, "s", f"{col_name} 必须为字符串单元格")
                        self.assertEqual(cell.number_format, "@", f"{col_name} 必须设置文本格式 @")
            finally:
                wb.close()
        finally:
            win.force_quit()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
