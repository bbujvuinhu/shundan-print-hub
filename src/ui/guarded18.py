"""Offline acceptance of the packaged window. No access to the production profile."""
import json
import os
from pathlib import Path
import traceback

from PySide6.QtWidgets import QFileDialog
from PySide6.QtCore import QTimer

from .. import isolated_guard, runtime, priority, vault
from . import priority as ui


def run(w, app):
    if not isolated_guard.active() or w._tcp_receiver is not None:
        raise PermissionError()
    out = Path(os.environ["JUHE_BASE_DIR"])
    try:
        def take(name, widget=w):
            app.processEvents()
            assert widget.grab().save(str(out / (name+".png")))
        w.resize(*( (1092, 540) if float(os.environ.get("QT_SCALE_FACTOR","1"))>1 else (1366,720)))
        take("启动")
        if (out/"batch.test").is_file():
            from .guarded_batch import exercise as batch
            batch(w,app,out,take)
        if (out/"reopen.test").is_file():
            assert w.fast.isChecked() == (out/"fast.test").is_file()
            assert len(w.records)==(120 if (out/"stream.test").exists() else 104)
            assert not w.async_jobs.recognition_depth()
            take("重开")
        if (out/"speed.test").is_file():
            from ..ocr_benchmark import report
            from PySide6.QtCore import QEventLoop
            from .recognition import RecognitionDialog
            def open_speed():
                dlg=app.activeModalWidget()
                if isinstance(dlg,RecognitionDialog):
                    dlg.speed.click()
                    check=QTimer(dlg)
                    def ready():
                        if dlg.busy:
                            return
                        check.stop()
                        take("本机测速",dlg)
                        def close_speed():
                            box=app.activeModalWidget()
                            if box and box!=dlg:
                                take("测速结果",box)
                                box.accept()
                        QTimer.singleShot(140,close_speed)
                        dlg.results.click()
                        original=QFileDialog.getSaveFileName
                        try:
                            QFileDialog.getSaveFileName=lambda *a:(str(out/"诊断.json"),"JSON")
                            dlg.export_diag.click()
                        finally:
                            QFileDialog.getSaveFileName=original
                        dlg.reject()
                    check.timeout.connect(ready)
                    check.start(100)
            QTimer.singleShot(120,open_speed)
            w.open_recognition()
            assert (out/"诊断.json").exists() and len(report()["tests"])==4 and all(t["cpu"] for t in report()["tests"])
        if (out / "ocr.test").is_file():
            from .recognition import RecognitionDialog
            # Run the Qt event loop as in normal use. Repeated QTest waits can
            # starve the Python background thread during directory copies.
            from PySide6.QtCore import QEventLoop
            def wait_for(ready,seconds):
                loop=QEventLoop()
                deadline=QTimer()
                deadline.setSingleShot(True)
                deadline.timeout.connect(loop.quit)
                deadline.start(seconds*1000)
                tick=QTimer()
                tick.timeout.connect(lambda:loop.quit() if ready() else None)
                tick.start(50)
                if not ready():loop.exec()
                tick.stop()
                deadline.stop()
                assert ready(),"识别设置超时"
            from ..mdparse import parse_product_items
            panel=RecognitionDialog(w)
            panel.show()
            panel.local_test.click()
            wait_for(lambda:not panel.busy,30)
            msg=panel.message.text()
            assert "通过" in msg and "ONNX CPU" in msg, msg
            assert not w.recognition.meter.status()[1]
            take("本机自测",panel)
            if (out/"choice.test").is_file():
                from .. import ocr_choice
                panel.pick.click()
                wait_for(lambda:not panel.busy,90)
                diag=ocr_choice.detail()
                (out/"choice-result.txt").write_text(diag,"utf8")
                assert diag.count("正确 10/10")==2 and ("缓存校验通过" in diag or "随包轻量模型校验通过" in diag),diag
                take("一键优选",panel)
                def details():
                    box=app.activeModalWidget()
                    if box:
                        take("优选详情",box)
                        box.accept()
                QTimer.singleShot(180,details)
                panel.details.click()
                panel.restore.click()
                wait_for(lambda:not panel.busy,20)
                assert ocr_choice.current()==ocr_choice.BASE
                assert not w.recognition.meter.status()[1]
            panel.reject()
            code="QA01-AB-114-ZYX"
            items,_=parse_product_items([code+"内衣肤","色,M(1);"+code+"内衣","肤色,L(1)","共2件"])
            assert [(it.sku,it.specification,it.quantity) for it in items]==[(code,"肤色 M",1),(code,"肤色 L",1)]
            (out / "ocr-pass.txt").write_text(msg,"utf8")
        if (out / "fixtures").is_dir():
            exercise(w, app, out, take)
        if (out / "updates.test").is_file():
            from .update_dialog import UpdateDialog
            from .. import updates, __version__
            def menu_capture():
                menu = app.activePopupWidget()
                if menu:
                    first = menu.actions()[0]
                    if first.text() == "检查更新" and menu.rect().contains(menu.actionGeometry(first)):
                        (out/"update-menu.txt").write_text(first.text(), "utf8")
                    take("更多菜单", menu)
                    menu.close()
            QTimer.singleShot(100, menu_capture)
            w.btn_more.click()
            panel = UpdateDialog(w)
            panel.show()
            assert (out/"update-menu.txt").read_text("utf8") == "检查更新"
            take("检查更新", panel)
            if (out/"stable.json").is_file():
                release = updates.verify((out/"stable.json").read_bytes())
                assert release.version == __version__
                panel.describe(release)
                panel.adjustSize()
                take("正式清单", panel)
            panel.close()
            (out/"version.txt").write_text(__version__, "utf8")
        if (out / "health").exists():
            from .vault_dialog import Protection
            panel = Protection(w)
            panel.show()
            take("目录保护",panel)
            panel.close()
            from .dialogs import DeploymentWizardDialog
            from ..printer_manager import VirtualPrinterStatus
            status = VirtualPrinterStatus(False, False, False, "", None, "未安装虚拟打印机", listener_alive=True)
            wizard = DeploymentWizardDialog(w.dirs["spool"],initial_status=status,parent=w)
            wizard.show()
            take("向导-未安装",wizard)
            wizard.btn_next.click()
            take("向导-配置说明",wizard)
            assert not wizard.btn_next.isEnabled()
            wizard.reject()
        (out/"passed.txt").write_text(str((w.size().toTuple(),runtime.formal(),len(w.records))),"utf8")
    except Exception:
        (out / "fault.txt").write_text(traceback.format_exc(),"utf8")
    finally:
        w.force_quit()
        app.quit()


def exercise(w, app, out, take):
    from ..models import WaybillRecord, ProductItem, make_page_id
    from ..desk_sample import label
    from ..preview_worker import get_default_preview_worker
    from ..xps_rewriter import build_reordered_xps_bytes, PageSpec
    from .queue_print import review
    source = out / "fixtures"
    initial = (source/"入队原序.txt").read_text("utf-8-sig").splitlines()
    db = w.history_db
    if not w.records:
        recs = []
        for i,code in enumerate(initial,1):
            product = ("茶杯","收纳篮","棉毛巾","手套","折叠伞","背包","茶壶","垫子")[i-1]
            data = label(i,code,"上午","示例店",product,"白色",1,"浙江省 杭州")
            path,h = vault.active.archive(data,".xps")
            db.register_source_file(h,path.name,str(path))
            recs.append(WaybillRecord(seq=i, orig_order=i, source_file=path.name, source_path=str(path),
                page=1,page_index=1,source_hash=h,file_sha256=h,page_id=make_page_id(h,0),carrier="快递",
                tracking_no=code, items=[ProductItem(name=product,quantity=1,specification="白色")],
                shop_platform="示例平台",shop_name="示例店",label_wave="上午",parcel_ref=code))
        db.record_received_batch(recs)
        w.table_model.set_records(recs)
    def order():
        return [r.tracking_no for r in w.records]
    w.switch_page(0)
    if (out/"order.json").exists():
        assert order()==json.loads((out/"order.json").read_text("utf8"))
        take("重开保序")
        return
    assert order()==initial
    take("原序")
    priority.export(out/"全部排单明细.xlsx", w.records)
    priority.export(out/"单号模板.xlsx")
    trace = {}
    goods = {r.page_id:repr(r.items) for r in w.records}
    for f in sorted([p for p in source.iterdir() if p.suffix in (".csv",".xlsx")]):
        assert order()==initial
        name = f.name
        w.edt_search.setText(initial[0])
        for i,r in enumerate(w.records):
            w.table_model.set_record_selected(r.page_id,i in (1,4,7))
        checked = [r.page_id for r in w.records if r.selected]
        def grab():
            d = app.activeModalWidget()
            if d:
                take(name+"-结果",d)
                d.accept()
        def submit():
            old = QFileDialog.getOpenFileName
            try:
                QFileDialog.getOpenFileName = lambda *a:(str(f),"")
                QTimer.singleShot(100,grab)
                return ui.import_order(w)
            finally:
                QFileDialog.getOpenFileName = old
        result = submit()
        assert sorted(checked)==sorted(r.page_id for r in w.records if r.selected)
        w.edt_search.clear()
        w.flush_pending_search()
        after = order()
        assert goods == {r.page_id:repr(r.items) for r in w.records}
        take(name+"-队列")
        selected = w.shipping.print_order(w.proxy_model.visible_records())
        pages,issues = review(db, selected, "合成设备", w._get_current_print_settings("合成设备"))
        assert not issues,issues
        preview = [r.tracking_no for r in selected if r.page_id in pages]
        assert preview==after and len(pages)==8
        output = build_reordered_xps_bytes([PageSpec(r.source_path,1,expected_sha=r.file_sha256) for r in selected])
        rendered = get_default_preview_worker().render_standard_xps(output, use_cache=False)
        assert rendered.ok, rendered.error
        (out/(name+"-预览.png")).write_bytes(rendered.png_bytes)
        priority.export(out/(name+"-导出.xlsx"),selected)
        assert not priority.apply(w,f,priority.arrange.stamp(w.records)).moved
        if result.moved:
            priority.undo(w)
        assert order()==initial
        trace[name]=dict(report=vars(result),before=initial,after=after,preview=preview,undo=order())
        (out/"trace.json").write_text(json.dumps(trace,ensure_ascii=False,indent=2),"utf8")
    last = sorted(source.glob("*.csv"))[0]
    report = priority.apply(w,last,priority.arrange.stamp(w.records))
    assert report.matched == 8 and report.moved,report
    (out/"order.json").write_text(json.dumps(order()),"utf8")
