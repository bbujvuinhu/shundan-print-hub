"""隔离验收随包合成材料。仅替换文件选择和打印机列表，不连接打印或发货设备。"""
from __future__ import annotations

from pathlib import Path
import time
from unittest.mock import patch

from openpyxl import load_workbook
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QFileDialog, QMessageBox, QPushButton
from ..paths import is_isolated_smoke_test
from ..dispatch import summarize
from ..history_db import compute_file_sha256
from ..mdparse import parse_file
from .dialogs import BatchPrintConfirmDialog
from .dispatch import DispatchWindow, MappingDialog, selected
from .thermal_smoke import wait_for
from .supplement_dialog import SupplementDialog

LEFT = Qt.MouseButton.LeftButton
EXPECTED = {"早班": (4, 5, 8), "午班": (5, 4, 9)}


def click(dlg, name):
    buttons = [b for b in dlg.findChildren(QPushButton) if b.isVisible()]
    btn = next((b for b in buttons if b.text() == name), None)
    if btn is None:
        for b in buttons:
            menu=b.menu()
            if not menu:
                continue
            action=next((a for a in menu.actions() if a.text()==name),None)
            if action:
                from PySide6.QtTest import QSignalSpy
                fired=QSignalSpy(action.triggered)
                menu.popup(b.mapToGlobal(b.rect().bottomLeft()))
                QTest.qWait(50)
                point=menu.actionGeometry(action).center()
                QTest.mouseMove(menu,point)
                QTest.mouseClick(menu,LEFT,pos=point)
                QApplication.processEvents()
                assert fired.count()==1, (name,point,menu.size())
                return
        raise AssertionError("找不到操作 "+name)
    assert btn.isEnabled(),name
    QTest.mouseClick(btn, LEFT)
    QApplication.processEvents()


def snap(widget, dest, name):
    QApplication.processEvents()
    assert widget.grab().save(str(dest / (name + ".png")))


def wait_operation(dialog):
    # 显式释放解释器锁，避免连续的 Qt 测试等待阻塞 Python 快照线程。
    end = time.monotonic() + 25
    while dialog.job:
        QApplication.processEvents()
        time.sleep(.025)
        if time.monotonic() > end:
            raise TimeoutError("备份演练未在规定时间完成")


def preflight(win, screens, expected, name):
    # 只打开确认框再取消，决不进入提交、探测设备分支。
    win._apply_printer_list(["隔离演示 · 不连接设备"])
    win.table_view.select_all_visible()
    assert len(win.get_selected_printable_records()) == 11
    answers = []
    def inspect():
        dlg = QApplication.activeModalWidget()
        try:
            if isinstance(dlg, BatchPrintConfirmDialog):
                answers.append([r.page_id for r in dlg.get_confirmed_records()])
                snap(dlg, screens, name)
                dlg.chk_skip_shipping.click()
                answers.append([r.page_id for r in dlg.get_confirmed_records()])
                dlg.chk_authorize_risk.click()
                answers.append([r.page_id for r in dlg.get_confirmed_records()])
        finally:
            if dlg:
                dlg.reject()
    QTimer.singleShot(60, inspect)
    QTest.mouseClick(win.btn_print, LEFT)
    assert list(map(len, answers)) == [expected, expected, 11], list(map(len, answers))
    assert not win.history_db.list_print_batches()
    for b in win.shipping.batches():
        ids = [p["page_id"] for p in b["parcels"]]
        assert [i for i in answers[0] if i in ids] == ids
    return list(map(len, answers))


def preview(win, desk, folder, screens):
    assert desk.tabs.currentIndex() == 4 and len(desk.labels) == 11
    clean = [p for p in desk.labels if not p["issue"]]
    groups = {p["group"] for p in clean}
    wanted = {p["page"]: sum(int(r["qty"]) for r in p["items"]) for p in clean}
    assert wanted == {1: 2, 2: 1, 3: 2, 4: 1, 5: 2, 6: 2, 7: 1, 9: 4}, wanted
    assert len(groups) == 5
    assert not selected(desk.table) and not win.shipping.batches() and not win.shipping.pending()
    before = [r.page_id for r in win.records]
    ready = [p["page_id"] for p in clean]
    click(desk, "同步分组顺序")
    ordered = [r.page_id for r in win.records]
    assert ordered != before and [i for i in ordered if i in ready] == ready
    assert all(a == b for a,b in zip(before,ordered) if a not in ready)
    click(desk, "撤销")
    assert [r.page_id for r in win.records] == before
    click(desk, "同步分组顺序")
    assert [r.page_id for r in win.history_db.load_active_pages()] == ordered
    dest = folder / "仅面单整理-待补表.xlsx"
    with patch.object(QFileDialog, "getSaveFileName", return_value=(str(dest), "")):
        click(desk, "导出整理表")
    snap(desk, screens, "02-仅面单整理")
    book = load_workbook(dest, read_only=True)
    try:
        rows = list(book["商品明细"].values)[1:]
        assert len(rows) == 10 and sum(r[6] for r in rows) == 15
        assert all(not any(r[7:10]) and "待关联" in r[0] and "未发货" in r[0] for r in rows)
        assert [r[2] for r in list(book["整理运单"].values)[1:]] == [p["items"][0]["tracking"] for p in clean]
        assert {r[4] for r in list(book["待核"].values)[1:]} == {8, 10, 11}
    finally:
        book.close()
    return dict(ready=len(clean), groups=len(groups), lines=len(rows), units=sum(wanted.values()),
                held=len(desk.labels)-len(clean), pending_orders=len(win.shipping.pending()), undo=True)


def import_sheet(desk, table, screens):
    observed = []
    def approve():
        dlg = QApplication.activeModalWidget()
        if isinstance(dlg,SupplementDialog):
            snap(dlg,screens,"04b-预览补表")
            QTest.mouseClick(dlg.ok,LEFT)
            return
        if not isinstance(dlg, MappingDialog):
            if dlg:
                dlg.reject()
            elif desk.flow.job:
                QTimer.singleShot(30, approve)
            return
        observed.append((dlg.source.currentText(), dlg.remember.isChecked()))
        snap(dlg, screens, "04-核对导入列")
        ok = dlg.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok)
        QTest.mouseClick(ok, LEFT)
        QTimer.singleShot(40,approve)
    QTimer.singleShot(70, approve)
    with patch.object(QFileDialog, "getOpenFileNames", return_value=([str(table)], "")):
        click(desk, "导入文件")
        wait_for(lambda: not desk.flow.job,timeout=30)
    assert observed == [("装箱表", True)] and desk.desk.settings("template")


def export_check(desk, folder, screens):
    desk.tabs.setCurrentIndex(2)
    click(desk, "全选")
    assert len(selected(desk.history)) == 2
    snap(desk, screens, "08-批次记录")
    with patch.object(QFileDialog, "getExistingDirectory", return_value=str(folder)):
        click(desk, "按批导出 Excel")
        click(desk, "顺序面单")
    result = {}
    tracks = set()
    for batch in desk.logs:
        name = batch["name"]
        assert batch["status"] == "待发" and len(list(folder.glob(name + "-*.xlsx"))) == 1
        excel = next(folder.glob(name + "-*.xlsx"))
        xps = excel.with_suffix(".xps")
        book = load_workbook(excel, read_only=True)
        try:
            summary = list(book["批次汇总"].values)[1]
            counts = tuple(summary[2:5])
            assert counts == EXPECTED[name] and summary[1] == "待发" and not summary[5]
            assert sum(r[4] for r in list(book["拣货汇总"].values)[1:]) == counts[2]
            assert len(list(book["订单对照"].values)) == counts[0]+1
            rows = list(book["发货明细"].values)[1:]
            assert sum(r[11] for r in rows) == counts[2] and sum(r[13] for r in rows) == counts[0]
            ids = [r[0] for r in list(book["纯运单"].values)[1:]]
            assert all(r[0].data_type == "s" for r in book["纯运单"].iter_rows(min_row=2))
            assert ids == [p["items"][0]["tracking"] for p in batch["parcels"]]
            assert ids == [r.tracking_no for r in parse_file(xps, enable_ocr=False)]
            assert not tracks.intersection(ids)
            tracks.update(ids)
            result[name] = counts
        finally:
            book.close()
    assert result == EXPECTED and len(tracks) == 9
    return result


def reject_queue_export(win, screens):
    prompts = []
    def reject():
        box = QApplication.activeModalWidget()
        if not isinstance(box, QMessageBox):
            return
        prompts.append((box.defaultButton() == box.button(QMessageBox.StandardButton.No), "2 张" in box.text()))
        snap(box, screens, "11-导出前提醒")
        box.reject()
    QTimer.singleShot(60, reject)
    with patch.object(QFileDialog, "getSaveFileName", return_value=("", "")) as save:
        click(win, "导出·发货信息")
        save.assert_not_called()
    assert prompts == [(True, True)]


def exercise_demo(win, material: Path, folder: Path, order_first=False):
    if not is_isolated_smoke_test() or folder.resolve().drive.lower() != "d:":
        raise ValueError("仅允许 D 盘隔离验收")
    source, table = material / "01-模拟面单.xps", material / "02-模拟装箱表.xlsx"
    known = {"YT" + str(n).zfill(13) for n in range(1, 12)}
    assert {r.tracking_no for r in parse_file(source, enable_ocr=False)} == known
    restarting = bool(win.records)
    if restarting:
        digest = compute_file_sha256(source)
        assert all(r.file_sha256 == digest for r in win.records)
        assert len(win.records) == 11 and {r.tracking_no for r in win.records} == known
        assert len(win.shipping.batches()) == 2 and len(win.shipping.pending(win.records)) == 2
    elif win.shipping.batches() or win.shipping.pending():
        raise ValueError("请使用空库或同一套已完成的合成数据")
    folder.mkdir(exist_ok=False, parents=True)
    screens = folder / "界面"
    screens.mkdir()
    outputs = folder / "导出样表"
    outputs.mkdir()
    result = dict(restart=restarting, order_first=order_first)
    desk = DispatchWindow(win)
    win.dispatch_window = desk
    desk.resize(1230, 830)
    desk.show()
    QApplication.processEvents()
    if not restarting:
        if order_first:
            import_sheet(desk, table, screens)
            assert len(desk.parcels) == 11 and not selected(desk.table)
            assert not win.shipping.batches() and all(p["issue"] for p in desk.parcels)
            snap(desk, screens, "00-仅表无面单")
            result["unlinked_before"] = len(desk.parcels)
        with patch.object(QFileDialog, "getOpenFileNames", return_value=([str(source)], "")):
            click(desk, "导入文件")
        wait_for(lambda: len(win.records) == 11 and len(desk.parcels) == 11 and not desk.flow.job, timeout=30)
        assert not any(r.is_multi_piece for r in win.records)
        if not order_first:
            assert win.badge_goods.text() == "3"
            result["only"] = preview(win, desk, outputs, screens)
            desk.hide()
            result["before_print"] = preflight(win, screens, 0, "03-仅面单默认跳过")
            desk.show()
            import_sheet(desk, table, screens)
        assert not desk.labels and len(desk.parcels) == 11
        assert sum(len(p["items"]) for p in desk.parcels) == 13
        assert summarize(desk.parcels) == (9, 9, 17), [p["issue"] for p in desk.parcels]
        assert len(selected(desk.table)) == 9
        assert next(r for r in win.records if r.page_index == 8).items[0].quantity == 2
        click(desk, "同步面单顺序")
        snap(desk, screens, "05-包裹分单")
        desk.tabs.setCurrentIndex(1)
        snap(desk, screens, "06-商品管理")
        desk.tabs.setCurrentIndex(0)
        desk.filter.setCurrentIndex(1)
        click(desk, "全选正常包裹")
        assert len(desk.preview) == 2 and not selected(desk.table)
        try:
            desk.confirm_named("不能确认待核")
        except ValueError:
            pass
        else:
            raise AssertionError("待核被错误入批")
        snap(desk, screens, "07-待核包裹")
        desk.filter.setCurrentIndex(0)
        for name, counts in EXPECTED.items():
            desk.tabs.setCurrentIndex(0)
            desk.wave.setCurrentText(name)
            assert summarize(desk.checked_parcels()) == counts
            desk.confirm_named(name)
        result["mapped_rows"] = 13
    assert not win.load_xps_files([source], allow_duplicate_prompt=False)
    assert desk.ingest_paths([table]) == 0
    assert not desk.labels and len(desk.parcels) == 2 and all(p["issue"] for p in desk.parcels)
    assert len(desk.logs) == 2 and len(win.shipping.settings("template")) == 1
    assert sum(r.product_source == "订单表" for r in win.records) == 9
    result["counts"] = export_check(desk, outputs, screens)
    desk.close()
    win.activateWindow()
    wait_for(win.isActiveWindow)
    assert (win.badge_safe.text(), win.badge_review.text(), win.badge_goods.text()) == ("11", "0", "2")
    QTest.mouseClick(win._status_pills["goods"], LEFT)
    assert {r.page_index for r in win.proxy_model.visible_records()} == {10, 11}
    win.table_view.select_all_visible()
    assert len(win.get_selected_printable_records()) == 2
    win.set_drawer_visible(True,user_action=False)
    win.table_view.select_page_id(next(r.page_id for r in win.records if r.page_index==11),scroll=True)
    snap(win, screens, "09-主界面商品筛选")
    assert next(r.goods_reason for r in win.records if r.page_index==11) == "件数缺失"
    from .upgrade_dialog import UpgradeDialog
    dialog = UpgradeDialog(win)
    dialog.show()
    snap(dialog,screens,"12-备份与切换")
    assert not dialog.live.isEnabled() and not dialog.migrated.isEnabled()
    if not restarting:
        version = "0.1" if order_first else "0.6"
        example = material / ("模拟库-v"+version)
        if (example/"仅供演练.txt").is_file():
            from .. import upgrade
            bundle, recovery = folder/"模拟预演", folder/"模拟回退"
            dialog.source.setText(str(example))
            dialog.bundle.setText(str(bundle))
            for action in ("备份并预演","重新对账"):
                click(dialog,action)
                wait_operation(dialog)
                report = dialog.report.toPlainText()
                assert "核对一致" in report and "试用数据只能演练" in report, report
            snap(dialog,screens,"13-模拟库对账")
            info = upgrade.load_bundle(bundle)
            assert info["version"]==version and info["trial"]
            with (patch.object(dialog,"fresh",return_value=recovery),
                  patch.object(QMessageBox,"question",return_value=QMessageBox.StandardButton.Yes)):
                click(dialog,"生成回退副本")
                wait_operation(dialog)
            assert "已生成原结构回退副本" in dialog.report.toPlainText(), dialog.report.toPlainText()
            assert upgrade.summary(recovery / upgrade.DB)==info["before"]
            assert (bundle / upgrade.CLOSED).is_file()
            snap(dialog,screens,"14-生成回退副本")
            result["rollback_verified"] = version
    dialog.reject()
    win.activateWindow()
    wait_for(win.isActiveWindow)
    reject_queue_export(win, screens)
    result["queue_export_default_cancel"] = True
    QTest.mouseClick(win._status_pills["all"], LEFT)
    win.table_view.select_all_visible()
    result["after_print"] = preflight(win, screens, 9, "10-全选打印预检")
    snap(win, screens, "01-面单列表")
    result.update(labels=len(win.records), printable=int(win.badge_safe.text()), print_review=int(win.badge_review.text()),
                  goods_review=int(win.badge_goods.text()), awaiting=len(desk.parcels), reimport=0,
                  actual_prints=len(win.history_db.list_print_batches()), xps_excel_order=True)
    return result
