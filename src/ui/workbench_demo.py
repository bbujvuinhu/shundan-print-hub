"""受隔离开关保护的成品回归。仅操作指定合成样本和模拟库，不调用设备。"""
from pathlib import Path
import time
from unittest.mock import patch

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QFileDialog, QMessageBox

from ..dispatch import DEFAULT, summarize
from ..paths import is_isolated_smoke_test
from .. import runtime
from .dispatch import DispatchWindow, MappingDialog, selected
from .label_demo import click, snap
from .product_library import ProductLibrary
from .workflow import BatchDialog, SupplementDialog
from ..batch_plan import inspect_exports
from .thermal_smoke import wait_for


def wait(w):
    end=time.monotonic()+60
    while w.flow.job:
        QApplication.processEvents()
        time.sleep(.01)
        if time.monotonic()>end:
            w.flow.cancel()
            raise RuntimeError("后台任务超时 "+w.status.text())
    QApplication.processEvents()
    assert "失败" not in w.status.text() and "未全部" not in w.status.text(),w.status.text()


def exercise(win, material: Path, folder: Path, order_first=False):
    if not is_isolated_smoke_test() or runtime.formal() or any(p.resolve().drive.upper()!="D:" for p in [material,folder]):
        raise ValueError("仅供 D 盘隔离样本验收")
    if any((p/"data/history.sqlite").exists() and p!=runtime.root() for p in folder.resolve().parents):
        raise ValueError("禁止在其他数据目录内验收")
    restarting=bool(win.records)
    known={f"YT{i:013d}" for i in range(1,17)}
    if restarting:
        assert len(win.records)==16 and {r.tracking_no for r in win.records}==known
        assert len(win.shipping.batches())==2
    else:
        assert not win.shipping.pending() and not win.shipping.batches()
    folder.mkdir(parents=True,exist_ok=False)
    screens=folder/"界面"
    screens.mkdir()
    labels=[material/"01-正常面单.xps",material/"05-异常面单.xps"]
    sheets=[material/name for name in ("02-淘宝.xlsx","03-拼多多.csv","04-抖音.xlsx","06-异常订单.csv")]
    from .workspace_smoke import exercise_document,exercise_supplement,exercise_sort
    if not restarting:
        exercise_document(win,screens)
    w=DispatchWindow(win)
    win.dispatch_window=w
    w.resize(1260,810)
    w.show()
    QApplication.processEvents()
    errors=[]
    mappings=[]
    def accept_map(d):
        def ready():
            mappings.append((d.source.currentText(),d.templates.currentText()))
            if len(mappings)==1:
                snap(d,screens,"01-平台与列预览")
            QTest.mouseClick(d.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok),Qt.MouseButton.LeftButton)
        QTimer.singleShot(25,ready)
        return QDialog.exec(d)
    def accept_draft(d):
        def ready():
            snap(d,screens,"02b-收录差异")
            QTest.mouseClick(d.ok,Qt.MouseButton.LeftButton)
        QTimer.singleShot(30,ready)
        return QDialog.exec(d)

    def run_files(paths,pause=False):
        with patch.object(QFileDialog,"getOpenFileNames",return_value=([str(f) for f in paths],"")), \
             patch.object(MappingDialog,"exec",accept_map),patch.object(SupplementDialog,"exec",accept_draft):
            if pause:
                w.flow.start(paths)
                w.flow.pause.click()
                QTest.qWait(50)
                assert w.flow.job and not w.flow.gate.go.is_set()
                snap(w,screens,"02-后台暂停")
                w.flow.pause.click()
            else:
                click(w,"导入文件")
            wait(w)
            assert not errors,errors
    def preview(d,ok):
        def ready():
            if ok:
                snap(d,screens,"06-核实批内顺序")
            key=QDialogButtonBox.StandardButton.Ok if ok else QDialogButtonBox.StandardButton.Cancel
            QTest.mouseClick(d.findChild(QDialogButtonBox).button(key),Qt.MouseButton.LeftButton)
        QTimer.singleShot(25,ready)
        return QDialog.exec(d)
    with patch.object(QMessageBox,"warning",side_effect=lambda *a:errors.append(str(a[-1]))):
        if not restarting:
            run_files(sheets if order_first else labels,True)
            assert not selected(w.table) and not w.logs
            if not order_first:
                exercise_supplement(w,sheets[0],screens)
            run_files(labels if order_first else sheets)
            assert len(w.parcels)==16 and summarize(w.parcels)==(9,9,17),[p["issue"] for p in w.parcels]
            assert mappings==[("装箱表","按列名识别")]*3+[("订单表","按列名识别")],mappings
            assert len(w.desk.settings("template"))==4
            snap(w,screens,"03-发货工作台")
            exercise_sort(w,screens)
            if w.rule_panel.isHidden():
                click(w,"分单规则")
            w.prompt.setText("平台、店铺、商品、规格、件数、快递、货位")
            click(w,"预览分单")
            snap(w,screens,"04-规则命中与原序")
            click(w,"撤销")
            assert w.rule==DEFAULT
            click(w,"核对异常")
            assert len(w.preview)==7 and not selected(w.table)
            try:
                w.checked_parcels()
            except ValueError:
                pass
            else:
                raise AssertionError("异常包被选中")
            i=next(i for i,p in enumerate(w.preview) if p["items"][0]["tracking"].endswith("0016"))
            w.table.scrollToItem(w.table.item(i,1))
            QTest.mouseClick(w.table.viewport(),Qt.MouseButton.LeftButton,pos=w.table.visualItemRect(w.table.item(i,1)).center())
            wait_for(lambda: not w.proof.timer.isActive() and not w.proof.busy,20)
            text=w.proof.body.toPlainText()
            assert all(s in text for s in ("黑色","米白","第 7 页","第 10 行")),text
            assert not w.proof.crop.pixmap().isNull(),w.proof.crop.text()
            snap(w,screens,"05-异常与拦截原因")
            w.activateWindow()
            w.table.setFocus()
            wait_for(w.table.hasFocus)
            QTest.keyClick(w.table,Qt.Key.Key_N,Qt.KeyboardModifier.AltModifier)
            assert w.table.currentRow()!=i and len(w.preview)==7
            w.command.setText("只看跨店冲突")
            QTest.keyClick(w.command,Qt.Key.Key_Return)
            assert len(w.preview)==1 and len(w.preview[0]["items"])==2
            assert not selected(w.table)
            wait_for(lambda: not w.proof.timer.isActive() and not w.proof.busy,20)
            row=w.table.currentRow()
            click(w,"收起")
            wait_for(w.table.hasFocus)
            assert w.proof.isHidden() and w.table.currentRow()==row and len(w.preview)==1
            w.filter.setCurrentIndex(0)
            # 在原本就有规格冲突的行上复现建议，查看后恢复。
            r=next(p["items"][0] for p in w.parcels if p["items"][0]["tracking"].endswith("0016"))
            w.desk.revise(r["_id"],{"location":"B88"})
            w.sync()
            w.refresh()
            library=ProductLibrary(w,True)
            library.show()
            assert len(library.items)==1 and not w.desk.settings("alias")
            snap(library,screens,"07-人工修正建议")
            with patch("src.ui.product_library.ask",return_value=True):
                library.accept_proposal()
                assert len(w.desk.settings("alias"))==1
                library.tabs.setCurrentIndex(0)
                library.table.selectRow(0)
                snap(library,screens,"08-店铺商品库")
                library.toggle()
                assert not w.desk.settings("alias")
                library.undo()
                assert len(w.desk.settings("alias"))==1
                library.table.selectRow(0)
                library.toggle()
            library.close()
            w.desk.revise(r["_id"])
            w.sync()
            w.refresh()
            with patch.object(BatchDialog,"exec",lambda d:preview(d,False)):
                click(w,"预览并按批导出")
            assert not w.logs and not w.desk.batches()
        before_reimport=len(mappings)
        run_files([*labels,*sheets])
        assert w.flow.added==0 and len(win.records)==16 and len(w.desk.settings("template"))==4
        assert len(mappings)==before_reimport,mappings
        assert {r.tracking_no for r in win.records}==known
        if not restarting:
            assert len(selected(w.table))==9
            with patch.object(BatchDialog,"exec",lambda d:preview(d,True)):
                click(w,"预览并按批导出")
        else:
            w.tabs.setCurrentIndex(2)
            click(w,"全选")
            with patch.object(QFileDialog,"getExistingDirectory",return_value=str(win.dirs["exports"])):
                click(w,"整批导出")
        wait(w)
        assert not errors,errors
        assert w.flow.last_export,w.status.text()
        dest,report=w.flow.last_export
        assert report["全部完成"] and report["完整批数"]==2,report
        checks=inspect_exports(w.desk,[b["id"] for b in w.logs])
        assert all(i["complete"] and not i["missing"] for i in checks),checks
        w.tabs.setCurrentIndex(2)
        snap(w,screens,"09-按批导出结果")
        counts={b["name"]:list(summarize(b["parcels"])) for b in w.logs}
        assert counts=={"早班":[4,5,8],"午班":[5,4,9]}
        assert all(b["status"]=="待发" for b in w.logs)
        assert len(w.parcels)==7 and all(p["issue"] for p in w.parcels)
        assert not any(r.items for r in win.records if r.tracking_no.endswith("0010"))
        assert all(not i.quantity for r in win.records if r.tracking_no.endswith("0011") for i in r.items)
        assert not win.history_db.list_print_batches()
        w.tabs.setCurrentIndex(0)
        w.table.selectRow(0)
        page=w.preview[0]["page_id"]
        click(w,"回到原页")
        assert win.table_view.current_page_id()==page and not errors, errors
        snap(win,screens,"10-原页定位")
        return dict(restart=restarting,order_first=order_first,counts=counts,added_again=0,
                    held={p["items"][0]["tracking"]:p["issue"] for p in w.parcels},output=str(dest),
                    templates=4,actions_after_import=2 if not restarting else None,
                    assistant=not restarting, supplement=not order_first and not restarting,
                    checked_files=len(checks), scope_undo=not restarting)
