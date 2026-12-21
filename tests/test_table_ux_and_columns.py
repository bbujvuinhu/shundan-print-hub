"""主表格交互增强与列管理自动化测试套件。

严格零真实数据与零真实打印机触碰（全部使用隔离临时目录 + 匿名合成数据 + mock 打印接口）：
1. 表头原生三态全选复选框（未选/半选/全选联动、筛选态仅全选可见行、分组跳过标题行、Ctrl+A 不误抢搜索框）；
2. Shift 点击两下快速区间勾选（普通点+Shift点、全程按住Shift点两下、倒序从下往上、批量取消勾选、分组跳过标题行、筛选/重排后安全清空锚点、复制按钮优先不误改勾选）；
3. 表头右键隐藏列、3 个必显列（选/序、快递、运单号）不可隐藏保护、设置页双向实时同步、settings.json 持久化重载与损坏配置自愈；
4. 自定义表头丝滑左右拖动排序（跨多列左移/右移一步到位、快递/商品/状态/来源全自由可移、选/序锚定不可拖且他列左拖钳制于位 1、含隐藏列精准落点、边框调宽不误触发拖列、重排后复制按钮与复选框命中 100% 精准、重启恢复列顺序）。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["JUHE_MUTE_BEEP"] = "1"

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QHeaderView

from src import main_window as compat_main_window
from src.config import (
    DEFAULT_COLUMN_ORDER,
    FIXED_LEFT_COLUMN,
    MIN_SELECT_COLUMN_WIDTH,
    REQUIRED_VISIBLE_COLUMNS,
    load_table_column_config,
)
from src.models import (
    BATCH_STATE_PENDING,
    DUPLICATE_KIND_NONE,
    DUPLICATE_KIND_SESSION,
    ProductItem,
    WaybillRecord,
    apply_safety_review_policy,
)
from src.printer_manager import VirtualPrinterStatus
from src.ui.main_window import MainWindow
from src.ui.table_model import (
    COL_AI,
    COL_CARRIER,
    COL_PRODUCTS,
    COL_REGION,
    COL_REMARK,
    COL_SELECT,
    COL_SOURCE,
    COL_STATUS,
    COL_THREE_SEG,
    COL_TRACKING,
    ROLE_ROW_KIND,
    TABLE_COLUMNS,
    WaybillHeaderView,
    WaybillItemDelegate,
)
from src.ui.theme import apply_app_theme


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        apply_app_theme(app)
    return app


def _mock_virtual_status(spool_dir: Path) -> VirtualPrinterStatus:
    return VirtualPrinterStatus(
        installed=True,
        driver_ok=True,
        keep_printed_jobs=False,
        port_name="ShunDan_TCP_19000",
        spool_dir=spool_dir,
        state="tcp_ready",
        tcp_host="127.0.0.1",
        tcp_port=19000,
        detail="已安装 · 本地 TCP 19000 收单中",
    )


def _make_record(
    idx: int,
    *,
    carrier: str = "顺丰",
    tracking_no: str = "",
    selected: bool = False,
    is_duplicate: bool = False,
) -> WaybillRecord:
    rec = WaybillRecord(
        seq=idx,
        orig_order=idx,
        page=idx,
        page_index=idx,
        page_id=f"pg_uxtest00000000_{idx:04d}",
        file_sha256="uxtest0000000000000000000000000000000000000000000000000000000000",
        source_file="ux_synth.xps",
        source_path="synthetic://ux_synth.xps",
        source_job="SYNTH_BATCH",
        carrier=carrier,
        tracking_no=tracking_no or f"SF800000000{idx:04d}",
        three_seg_code=f"755-A{idx:02d}-01",
        province="浙江省",
        city="杭州市",
        recipient=f"合成收件{idx}",
        privacy_phone=f"1380000{idx:04d}",
        address=f"浙江省杭州市余杭区测试路{idx}号",
        items=[ProductItem(name=f"合成测试商品{idx}", sku=f"000{idx:03d}", quantity=1, unit="件", text=f"合成测试商品{idx} ×1")],
        product_info=f"合成测试商品{idx} ×1",
        order_remark=f"备注{idx}" if idx % 2 == 0 else "",
        is_duplicate=is_duplicate,
        duplicate_count=2 if is_duplicate else 1,
        duplicate_kind=DUPLICATE_KIND_SESSION if is_duplicate else DUPLICATE_KIND_NONE,
        batch_state=BATCH_STATE_PENDING,
    )
    apply_safety_review_policy(rec, preserve_manual_selection=False)
    rec.selected = selected
    return rec


def _click_table_cell(
    win: MainWindow,
    app: QApplication,
    proxy_row: int,
    logical_col: int,
    *,
    target: str = "center",  # "center" | "checkbox" | "copy"
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    idx = win.proxy_model.index(proxy_row, logical_col)
    rect = win.table_view.visualRect(idx)
    if target == "checkbox":
        pt = WaybillItemDelegate.checkbox_rect(rect).center()
    elif target == "copy":
        pt = WaybillItemDelegate.copy_button_rect(rect).center()
    else:
        pt = rect.center()
    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(pt),
        QPointF(pt),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        modifiers,
    )
    release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        QPointF(pt),
        QPointF(pt),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        modifiers,
    )
    win.table_view.mousePressEvent(press)
    win.table_view.mouseReleaseEvent(release)
    app.processEvents()


def _click_header_section(win: MainWindow, app: QApplication, logical_col: int) -> None:
    hdr = win.table_view.horizontalHeader()
    x = hdr.sectionViewportPosition(logical_col) + hdr.sectionSize(logical_col) // 2
    y = max(4, hdr.height() // 2)
    pt = QPointF(float(x), float(y))
    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        pt,
        pt,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        pt,
        pt,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    hdr.mousePressEvent(press)
    hdr.mouseReleaseEvent(release)
    app.processEvents()


def _drag_header_column(
    win: MainWindow,
    app: QApplication,
    src_logical: int,
    dst_x: int,
    *,
    steps: int = 8,
) -> None:
    hdr = win.table_view.horizontalHeader()
    start_x = hdr.sectionViewportPosition(src_logical) + hdr.sectionSize(src_logical) // 2
    y = max(4, hdr.height() // 2)

    p0 = QPointF(float(start_x), float(y))
    hdr.mousePressEvent(
        QMouseEvent(
            QEvent.Type.MouseButtonPress,
            p0,
            p0,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    for i in range(1, steps + 1):
        cur_x = start_x + (dst_x - start_x) * i / steps
        pm = QPointF(float(cur_x), float(y))
        hdr.mouseMoveEvent(
            QMouseEvent(
                QEvent.Type.MouseMove,
                pm,
                pm,
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
        )
    pe = QPointF(float(dst_x), float(y))
    hdr.mouseReleaseEvent(
        QMouseEvent(
            QEvent.Type.MouseButtonRelease,
            pe,
            pe,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
    )
    app.processEvents()


class _BaseUITestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = _get_qapp()
        self._tmp = tempfile.TemporaryDirectory(prefix="shundan_ux_")
        self.tmp_dir = Path(self._tmp.name)
        self.base_dir = self.tmp_dir / "appdata"
        self._patches = [
            mock.patch.object(
                compat_main_window,
                "get_virtual_printer_status",
                return_value=_mock_virtual_status(self.base_dir / "spool"),
            ),
            mock.patch.object(
                compat_main_window,
                "list_printers",
                return_value=["Thermal_Mock_A", "Thermal_Mock_B"],
            ),
            mock.patch.object(compat_main_window.SpoolHarvester, "poll_once", return_value=[]),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _create_window(self) -> MainWindow:
        win = MainWindow(
            base_dir=self.base_dir,
            enable_tray=False,
            enable_harvester=False,
            auto_check_devices=True,
        )
        win.async_jobs.wait_for_done(8000)
        win.resize(1360, 820)
        win.show()
        for _ in range(5):
            self.app.processEvents()
        return win


class TestHeaderSelectAllAndCtrlA(_BaseUITestCase):
    def test_01_tri_state_sync_and_click_toggle(self) -> None:
        win = self._create_window()
        try:
            recs = [_make_record(i, selected=False) for i in range(1, 6)]
            win.table_model.set_records(recs)
            self.app.processEvents()

            self.assertIsInstance(win.table_view.horizontalHeader(), WaybillHeaderView)
            self.assertEqual(win.table_view.header_check_state(), Qt.CheckState.Unchecked)

            # 部分勾选 -> 半选 [-]
            win.table_model.set_record_selected(recs[0].page_id, True)
            win.table_model.set_record_selected(recs[2].page_id, True)
            self.app.processEvents()
            self.assertEqual(win.table_view.header_check_state(), Qt.CheckState.PartiallyChecked)
            self.assertIn("2", win.btn_direct.text())
            self.assertIn("2/5", win.lbl_status_right.text())

            # 点击表头复选框（半选 -> 全选）
            _click_header_section(win, self.app, COL_SELECT)
            self.assertEqual(win.table_view.header_check_state(), Qt.CheckState.Checked)
            self.assertTrue(all(r.selected for r in recs))
            self.assertIn("5", win.btn_direct.text())
            self.assertIn("5/5", win.lbl_status_right.text())

            # 再次点击表头复选框（全选 -> 全部取消）
            _click_header_section(win, self.app, COL_SELECT)
            self.assertEqual(win.table_view.header_check_state(), Qt.CheckState.Unchecked)
            self.assertTrue(all(not r.selected for r in recs))
            self.assertFalse(win.btn_direct.isEnabled())
        finally:
            win.force_quit()
            self.app.processEvents()

    def test_02_filtered_and_grouped_select_all_only_affects_visible_orders(self) -> None:
        win = self._create_window()
        try:
            recs = [
                _make_record(1, carrier="圆通", tracking_no="YT1000000001", selected=False),
                _make_record(2, carrier="顺丰", tracking_no="SF1000000002", selected=False),
                _make_record(3, carrier="圆通", tracking_no="YT1000000003", selected=False, is_duplicate=True),
                _make_record(4, carrier="中通", tracking_no="751000000004", selected=False),
                _make_record(5, carrier="圆通", tracking_no="YT1000000005", selected=False),
            ]
            win.table_model.set_records(recs)
            win.btn_group_carrier.setChecked(True)
            win.edt_search.setText("圆通")
            self.app.processEvents()

            # 1 个分组标题行 + 3 个圆通订单行 = 4 行
            self.assertEqual(win.proxy_model.rowCount(), 4)
            self.assertEqual(win.table_view.header_check_state(), Qt.CheckState.Unchecked)

            # 点击表头全选：仅勾选当前可见的 3 条圆通单（自动跳过分组头，不勾选被隐藏的顺丰/中通）
            _click_header_section(win, self.app, COL_SELECT)
            self.assertEqual(win.table_view.header_check_state(), Qt.CheckState.Checked)
            self.assertTrue(recs[0].selected)
            self.assertFalse(recs[1].selected)
            self.assertTrue(recs[2].selected)
            self.assertFalse(recs[3].selected)
            self.assertTrue(recs[4].selected)

            # 清除搜索 -> 5 单中已选 3 单 -> 表头自动变为半选态
            win.edt_search.setText("")
            self.app.processEvents()
            self.assertEqual(win.table_view.header_check_state(), Qt.CheckState.PartiallyChecked)

            # 半选态下再点表头 -> 全部 5 单勾选
            _click_header_section(win, self.app, COL_SELECT)
            self.assertEqual(win.table_view.header_check_state(), Qt.CheckState.Checked)
            self.assertTrue(all(r.selected for r in recs))
        finally:
            win.force_quit()
            self.app.processEvents()

    def test_03_ctrl_a_respects_focus_between_table_and_search_input(self) -> None:
        win = self._create_window()
        try:
            recs = [
                _make_record(1, carrier="圆通", selected=False),
                _make_record(2, carrier="顺丰", selected=False),
                _make_record(3, carrier="圆通", selected=False),
            ]
            win.table_model.set_records(recs)
            win.edt_search.setText("圆通")
            self.app.processEvents()

            # 焦点在搜索框时按 Ctrl+A：只全选搜索框文本，不改动表格勾选
            win.edt_search.setFocus()
            self.app.processEvents()
            ev_search = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier, "a")
            QApplication.sendEvent(win.edt_search, ev_search)
            self.app.processEvents()
            self.assertEqual(win.edt_search.selectedText(), "圆通")
            self.assertTrue(all(not r.selected for r in recs))

            # 焦点切到主表格时按 Ctrl+A：一键勾选当前全部可见行（仅 2 条圆通）
            win.table_view.setFocus()
            self.app.processEvents()
            ev_tbl = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier, "a")
            win.table_view.keyPressEvent(ev_tbl)
            self.app.processEvents()
            self.assertTrue(recs[0].selected)
            self.assertFalse(recs[1].selected)
            self.assertTrue(recs[2].selected)
            self.assertEqual(win.table_view.header_check_state(), Qt.CheckState.Checked)
        finally:
            win.force_quit()
            self.app.processEvents()


class TestShiftTwoClickRangeSelection(_BaseUITestCase):
    def test_01_normal_checkbox_plus_shift_click_and_no_anchor_pollution(self) -> None:
        win = self._create_window()
        try:
            recs = [_make_record(i, selected=False) for i in range(1, 9)]
            win.table_model.set_records(recs)
            self.app.processEvents()

            # 1. 普通单击第 2 行（row=1）复选框 -> 勾选第 2 行并记录锚点=1
            _click_table_cell(win, self.app, 1, COL_SELECT, target="checkbox")
            self.assertEqual([r.selected for r in recs], [False, True, False, False, False, False, False, False])
            self.assertEqual(win.table_view.check_anchor_row, 1)

            # 2. 普通单击第 5 行（row=4）非复选框区域 -> 仅高亮与抽屉预览，不改勾选且不污染锚点
            _click_table_cell(win, self.app, 4, COL_CARRIER, target="center")
            self.assertEqual([r.selected for r in recs], [False, True, False, False, False, False, False, False])
            self.assertEqual(win.table_view.check_anchor_row, 1)
            self.assertEqual(win.table_view.current_page_id(), recs[4].page_id)

            # 3. 按住 Shift 点击第 6 行（row=5）非复选框区域 -> 批量勾选 [1..5]（第 2~6 行）
            _click_table_cell(win, self.app, 5, COL_PRODUCTS, target="center", modifiers=Qt.KeyboardModifier.ShiftModifier)
            self.assertEqual([r.selected for r in recs], [False, True, True, True, True, True, False, False])
            self.assertEqual(win.table_view.check_anchor_row, -1)  # 完成后重置锚点开启新一轮
            self.assertLessEqual(len(win.table_view.selectionModel().selectedRows()), 1)
        finally:
            win.force_quit()
            self.app.processEvents()

    def test_02_hold_shift_click_twice_forward_reverse_and_batch_uncheck(self) -> None:
        win = self._create_window()
        try:
            recs = [_make_record(i, selected=False) for i in range(1, 9)]
            win.table_model.set_records(recs)
            self.app.processEvents()

            # 全程按住 Shift 第 1 下（row=1）：切换勾选并锁定起点 + 状态栏轻提示
            _click_table_cell(win, self.app, 1, COL_CARRIER, target="center", modifiers=Qt.KeyboardModifier.ShiftModifier)
            self.assertTrue(recs[1].selected)
            self.assertEqual(win.table_view.check_anchor_row, 1)
            self.assertIn("已定起点", win.lbl_status_left.text())
            self.assertIn("Shift", win.lbl_status_left.text())

            # 全程按住 Shift 第 2 下（row=5）：立即批量勾选 [1..5]
            _click_table_cell(win, self.app, 5, COL_REGION, target="center", modifiers=Qt.KeyboardModifier.ShiftModifier)
            self.assertEqual([r.selected for r in recs], [False, True, True, True, True, True, False, False])
            self.assertEqual(win.table_view.check_anchor_row, -1)

            # 倒序（从下往上）Shift 两下批量取消勾选：先 Shift 点 row=5（取消并定起点），再 Shift 点 row=3
            _click_table_cell(win, self.app, 5, COL_SELECT, target="checkbox", modifiers=Qt.KeyboardModifier.ShiftModifier)
            self.assertFalse(recs[5].selected)
            self.assertEqual(win.table_view.check_anchor_row, 5)
            self.assertEqual(win.table_view.check_anchor_target, False)

            _click_table_cell(win, self.app, 3, COL_CARRIER, target="center", modifiers=Qt.KeyboardModifier.ShiftModifier)
            self.assertEqual([r.selected for r in recs], [False, True, True, False, False, False, False, False])
            self.assertEqual(win.table_view.check_anchor_row, -1)
        finally:
            win.force_quit()
            self.app.processEvents()

    def test_03_grouped_shift_range_skips_headers_and_anchor_resets_safely(self) -> None:
        win = self._create_window()
        try:
            recs = [
                _make_record(1, carrier="圆通", tracking_no="YT9000000001", selected=False),
                _make_record(2, carrier="顺丰", tracking_no="SF9000000002", selected=False),
                _make_record(3, carrier="圆通", tracking_no="YT9000000003", selected=False),
                _make_record(4, carrier="顺丰", tracking_no="SF9000000004", selected=False),
                _make_record(5, carrier="中通", tracking_no="759000000005", selected=False),
            ]
            win.table_model.set_records(recs)
            win.btn_group_carrier.setChecked(True)
            self.app.processEvents()

            # 分组行排布：0=圆通组头, 1=r1, 2=r3, 3=顺丰组头, 4=r2, 5=r4, 6=中通组头, 7=r5
            self.assertEqual(win.proxy_model.data(win.proxy_model.index(0, 0), ROLE_ROW_KIND), "group")
            self.assertEqual(win.proxy_model.data(win.proxy_model.index(3, 0), ROLE_ROW_KIND), "group")

            # Shift 跨越顺丰分组头：点 proxy_row=2 (r3) 再点 proxy_row=5 (r4) -> 勾选 r3, r2, r4
            _click_table_cell(win, self.app, 2, COL_CARRIER, modifiers=Qt.KeyboardModifier.ShiftModifier)
            _click_table_cell(win, self.app, 5, COL_CARRIER, modifiers=Qt.KeyboardModifier.ShiftModifier)
            self.assertFalse(recs[0].selected)
            self.assertTrue(recs[2].selected)
            self.assertTrue(recs[1].selected)
            self.assertTrue(recs[3].selected)
            self.assertFalse(recs[4].selected)

            # Shift 点击运单号复制按钮：优先复制运单号，不误改勾选态
            copied: list[str] = []
            win.table_view.tracking_copied.connect(copied.append)
            _click_table_cell(
                win, self.app, 1, COL_TRACKING, target="copy", modifiers=Qt.KeyboardModifier.ShiftModifier
            )
            self.assertEqual(copied, ["YT9000000001"])
            self.assertFalse(recs[0].selected)

            # 设置锚点后执行筛选 -> 锚点安全重置
            _click_table_cell(win, self.app, 1, COL_SELECT, target="checkbox")
            self.assertEqual(win.table_view.check_anchor_row, 1)
            win.edt_search.setText("顺丰")
            self.app.processEvents()
            self.assertEqual(win.table_view.check_anchor_row, -1)

            # 取消筛选与分组，设置锚点后调序 -> 锚点安全重置
            win.edt_search.setText("")
            win.btn_group_carrier.setChecked(False)
            self.app.processEvents()
            _click_table_cell(win, self.app, 0, COL_SELECT, target="checkbox")
            self.assertEqual(win.table_view.check_anchor_row, 0)
            self.assertTrue(win.proxy_model.move_visible_page(recs[0].page_id, +1))
            self.app.processEvents()
            self.assertEqual(win.table_view.check_anchor_row, -1)
        finally:
            win.force_quit()
            self.app.processEvents()


class TestColumnVisibilityAndSettingsSync(_BaseUITestCase):
    def test_01_header_context_menu_and_required_columns_protection(self) -> None:
        win = self._create_window()
        try:
            # 3 个必显列不可隐藏，菜单首项置灰提示
            for req_col in sorted(REQUIRED_VISIBLE_COLUMNS):
                menu = win.table_view.build_header_context_menu(req_col)
                actions = menu.actions()
                self.assertFalse(actions[0].isEnabled())
                self.assertIn("必显列，不可隐藏", actions[0].text())
                self.assertFalse(win.table_view.set_column_visible(req_col, False))
                self.assertFalse(win.table_view.isColumnHidden(req_col))

            # 可隐藏列（来源）：菜单首项可点击隐藏，立即同步到设置页并写入 settings.json
            menu_src = win.table_view.build_header_context_menu(COL_SOURCE)
            act_hide = menu_src.actions()[0]
            self.assertTrue(act_hide.isEnabled())
            self.assertIn("隐藏「来源」列", act_hide.text())
            act_hide.trigger()
            self.app.processEvents()

            self.assertTrue(win.table_view.isColumnHidden(COL_SOURCE))
            self.assertFalse(win.page_settings.column_checkboxes[COL_SOURCE].isChecked())

            saved_raw = json.loads((self.base_dir / "config" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_raw["table_columns"]["hidden"], [COL_SOURCE])
            self.assertEqual(saved_raw["tcp_port"], 19000)

            # 通过右键菜单「恢复默认列显示与顺序」一键还原
            menu_reset = win.table_view.build_header_context_menu(COL_CARRIER)
            act_reset = [a for a in menu_reset.actions() if "恢复默认列显示与顺序" in a.text()][0]
            act_reset.trigger()
            self.app.processEvents()
            self.assertFalse(win.table_view.isColumnHidden(COL_SOURCE))
            self.assertTrue(win.page_settings.column_checkboxes[COL_SOURCE].isChecked())
        finally:
            win.force_quit()
            self.app.processEvents()

    def test_02_settings_page_sync_and_restart_persistence(self) -> None:
        win1 = self._create_window()
        try:
            win1.switch_page(3)
            self.app.processEvents()

            # 必显列强制勾选且禁用
            for req_col in REQUIRED_VISIBLE_COLUMNS:
                cb = win1.page_settings.column_checkboxes[req_col]
                self.assertTrue(cb.isChecked())
                self.assertFalse(cb.isEnabled())
                self.assertIn("必显", cb.text())

            # 在设置页取消勾选「三段码」与「备注」-> 立即隐藏并持久化
            win1.page_settings.column_checkboxes[COL_THREE_SEG].setChecked(False)
            win1.page_settings.column_checkboxes[COL_REMARK].setChecked(False)
            self.app.processEvents()

            self.assertTrue(win1.table_view.isColumnHidden(COL_THREE_SEG))
            self.assertTrue(win1.table_view.isColumnHidden(COL_REMARK))
            self.assertEqual(sorted(win1.table_view.hidden_columns()), [COL_THREE_SEG, COL_REMARK])
        finally:
            win1.force_quit()
            self.app.processEvents()

        # 重启新窗口 -> 完整恢复隐藏列与设置页勾选态
        win2 = self._create_window()
        try:
            self.assertTrue(win2.table_view.isColumnHidden(COL_THREE_SEG))
            self.assertTrue(win2.table_view.isColumnHidden(COL_REMARK))
            self.assertFalse(win2.page_settings.column_checkboxes[COL_THREE_SEG].isChecked())
            self.assertFalse(win2.page_settings.column_checkboxes[COL_REMARK].isChecked())
            self.assertTrue(win2.page_settings.column_checkboxes[COL_PRODUCTS].isChecked())

            # 点击设置页「恢复默认列显示与顺序」按钮
            win2.page_settings.btn_reset_table_columns.click()
            self.app.processEvents()
            self.assertEqual(win2.table_view.hidden_columns(), [])
            self.assertTrue(win2.page_settings.column_checkboxes[COL_THREE_SEG].isChecked())
            self.assertTrue(win2.page_settings.column_checkboxes[COL_REMARK].isChecked())
        finally:
            win2.force_quit()
            self.app.processEvents()

    def test_03_corrupted_settings_json_backward_compat_and_invariants(self) -> None:
        settings_p = self.base_dir / "config" / "settings.json"
        settings_p.parent.mkdir(parents=True, exist_ok=True)
        settings_p.write_text(
            json.dumps(
                {
                    "tcp_host": "127.0.0.1",
                    "tcp_port": 19000,
                    "table_columns": {
                        "order": [7, 0, 99, 7, "bad", 2],
                        "hidden": [0, 1, 2, 6, 8, -1, 99, "oops"],
                        "widths": {"0": 12, "2": 9999, "bad": 100},
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cfg = load_table_column_config(settings_p)
        # 选/序恒在位 0，所有 10 列不重不漏
        self.assertEqual(cfg.order[0], FIXED_LEFT_COLUMN)
        self.assertEqual(sorted(cfg.order), sorted(DEFAULT_COLUMN_ORDER))
        self.assertEqual(cfg.order[:4], [0, COL_AI, 7, 2])
        # 必显列绝不能被隐藏
        self.assertEqual(cfg.hidden, [6, 8])
        # 异常宽度安全钳制
        self.assertGreaterEqual(cfg.widths[COL_SELECT], MIN_SELECT_COLUMN_WIDTH)
        self.assertLessEqual(cfg.widths[COL_TRACKING], 1200)


class TestHeaderColumnDragReorder(_BaseUITestCase):
    def test_01_multi_column_left_and_right_drag_and_all_business_columns_movable(self) -> None:
        win = self._create_window()
        try:
            hdr = win.table_view.horizontalHeader()
            # 确认全部列均为 Interactive（无 Stretch 冲突）
            for col in range(len(TABLE_COLUMNS)):
                self.assertEqual(hdr.sectionResizeMode(col), QHeaderView.ResizeMode.Interactive)

            # 1. 最右列「来源」(8) 跨 6 列大幅左移到「运单号」(2) 左侧 -> 一次松手精准落位（绝非只移一位！）
            dst_left_of_tracking = hdr.sectionViewportPosition(COL_TRACKING) + 10
            _drag_header_column(win, self.app, COL_SOURCE, dst_left_of_tracking)
            self.assertEqual(
                win.table_view.column_order(),
                [COL_SELECT, COL_CARRIER, COL_SOURCE, COL_TRACKING, COL_THREE_SEG, COL_REGION, COL_PRODUCTS, COL_REMARK, COL_AI, COL_STATUS],
            )

            # 2. 「快递」(1) 跨多列大幅右移到「备注」(6) 右侧 -> 自由可移
            dst_right_of_remark = hdr.sectionViewportPosition(COL_REMARK) + hdr.sectionSize(COL_REMARK) - 5
            _drag_header_column(win, self.app, COL_CARRIER, dst_right_of_remark)
            self.assertEqual(
                win.table_view.column_order(),
                [COL_SELECT, COL_SOURCE, COL_TRACKING, COL_THREE_SEG, COL_REGION, COL_PRODUCTS, COL_REMARK, COL_CARRIER, COL_AI, COL_STATUS],
            )

            # 3. 「状态」(7) 左移到最左业务位（位置 1）-> 自由可移
            dst_pos1 = hdr.sectionViewportPosition(COL_SOURCE) + 5
            _drag_header_column(win, self.app, COL_STATUS, dst_pos1)
            self.assertEqual(win.table_view.column_order()[0], COL_SELECT)
            self.assertEqual(win.table_view.column_order()[1], COL_STATUS)

            # 4. 「发货商品明细」(5) 左移到「来源」(8) 左侧 -> 自由可移（彻底消除 Stretch 不可移问题）
            dst_left_of_source = hdr.sectionViewportPosition(COL_SOURCE) + 5
            _drag_header_column(win, self.app, COL_PRODUCTS, dst_left_of_source)
            order = win.table_view.column_order()
            self.assertLess(order.index(COL_PRODUCTS), order.index(COL_SOURCE))
        finally:
            win.force_quit()
            self.app.processEvents()

    def test_02_select_column_immovable_and_left_clamp_to_visual_1(self) -> None:
        win = self._create_window()
        try:
            hdr = win.table_view.horizontalHeader()
            orig_order = win.table_view.column_order()

            # 企图拖动「选/序」(0) 向右 -> 被拦截，顺序纹丝不动
            _drag_header_column(win, self.app, COL_SELECT, hdr.sectionViewportPosition(COL_REGION) + 20)
            self.assertEqual(win.table_view.column_order(), orig_order)

            # 企图将「状态」(7) 拖到「选/序」左侧（x=4）-> 自动钳制在视觉位 1，选/序仍在位 0
            _drag_header_column(win, self.app, COL_STATUS, 4)
            new_order = win.table_view.column_order()
            self.assertEqual(new_order[0], COL_SELECT)
            self.assertEqual(new_order[1], COL_STATUS)
        finally:
            win.force_quit()
            self.app.processEvents()

    def test_03_drag_with_hidden_columns_hit_testing_and_restart_restore(self) -> None:
        win1 = self._create_window()
        try:
            recs = [
                _make_record(1, carrier="圆通", tracking_no="YT777788889999", selected=False),
                _make_record(2, carrier="顺丰", tracking_no="SF111122223333", selected=False),
            ]
            win1.table_model.set_records(recs)
            self.app.processEvents()

            # 隐藏「三段码」(3) 与「备注」(6)
            win1.table_view.set_column_visible(COL_THREE_SEG, False)
            win1.table_view.set_column_visible(COL_REMARK, False)
            self.app.processEvents()

            hdr = win1.table_view.horizontalHeader()
            # 在存在隐藏列的情况下将「运单号」(2) 拖到最右端（「来源」(8) 之后）
            dst_far_right = hdr.sectionViewportPosition(COL_SOURCE) + hdr.sectionSize(COL_SOURCE) + 20
            _drag_header_column(win1, self.app, COL_TRACKING, dst_far_right)
            vis_order = hdr.visible_logical_columns()
            self.assertEqual(vis_order[0], COL_SELECT)
            self.assertEqual(vis_order[-1], COL_TRACKING)

            # 再将「来源」(8) 拖到「快递」(1) 之前（视觉位 1）
            dst_before_carrier = hdr.sectionViewportPosition(COL_CARRIER) + 5
            _drag_header_column(win1, self.app, COL_SOURCE, dst_before_carrier)
            vis_order2 = hdr.visible_logical_columns()
            self.assertEqual(vis_order2[:2], [COL_SELECT, COL_SOURCE])
            self.assertEqual(vis_order2[-1], COL_TRACKING)

            # 验证重排 + 隐藏后：运单号复制按钮与复选框点击 100% 精准无偏移
            copied: list[str] = []
            win1.table_view.tracking_copied.connect(copied.append)
            _click_table_cell(win1, self.app, 0, COL_TRACKING, target="copy")
            self.assertEqual(copied, ["YT777788889999"])
            self.assertEqual(QApplication.clipboard().text(), "YT777788889999")

            _click_table_cell(win1, self.app, 0, COL_SELECT, target="checkbox")
            self.assertTrue(recs[0].selected)

            # 开启按快递分组：分组横条依然覆盖全部可见列宽度
            win1.btn_group_carrier.setChecked(True)
            self.app.processEvents()
            group_rect = win1.table_view.visualRect(win1.proxy_model.index(0, COL_SELECT))
            expected_vis_w = sum(win1.table_view.columnWidth(c) for c in vis_order2)
            self.assertGreaterEqual(group_rect.width(), expected_vis_w - 4)

            expected_full_order = win1.table_view.column_order()
        finally:
            win1.force_quit()
            self.app.processEvents()

        # 重启恢复自定义列顺序与隐藏列
        win2 = self._create_window()
        try:
            self.assertEqual(win2.table_view.column_order(), expected_full_order)
            self.assertEqual(sorted(win2.table_view.hidden_columns()), [COL_THREE_SEG, COL_REMARK])
        finally:
            win2.force_quit()
            self.app.processEvents()

    def test_04_border_resize_keeps_column_order_and_persists_width(self) -> None:
        win = self._create_window()
        try:
            hdr = win.table_view.horizontalHeader()
            orig_order = win.table_view.column_order()
            orig_w = win.table_view.columnWidth(COL_TRACKING)
            edge_x = hdr.sectionViewportPosition(COL_TRACKING) + orig_w
            y = max(4, hdr.height() // 2)

            p0 = QPointF(float(edge_x), float(y))
            p1 = QPointF(float(edge_x + 32), float(y))
            hdr.mousePressEvent(
                QMouseEvent(
                    QEvent.Type.MouseButtonPress,
                    p0,
                    p0,
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                )
            )
            hdr.mouseMoveEvent(
                QMouseEvent(
                    QEvent.Type.MouseMove,
                    p1,
                    p1,
                    Qt.MouseButton.NoButton,
                    Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                )
            )
            hdr.mouseReleaseEvent(
                QMouseEvent(
                    QEvent.Type.MouseButtonRelease,
                    p1,
                    p1,
                    Qt.MouseButton.LeftButton,
                    Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier,
                )
            )
            self.app.processEvents()

            # 列顺序不变，且运单号列宽已成功拉宽并持久化
            self.assertEqual(win.table_view.column_order(), orig_order)
            self.assertGreater(win.table_view.columnWidth(COL_TRACKING), orig_w + 15)
            reloaded = load_table_column_config(self.base_dir / "config" / "settings.json")
            self.assertEqual(reloaded.widths[COL_TRACKING], win.table_view.columnWidth(COL_TRACKING))
            self.assertTrue(reloaded.user_resized)
        finally:
            win.force_quit()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
