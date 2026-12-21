"""只供 D 盘受保护的独立成品验收。"""
from pathlib import Path
from unittest.mock import patch
from PySide6.QtCore import Qt,QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog,QDialogButtonBox,QFileDialog
from .. import runtime,isolated_guard
from ..label_output import output_spec
from ..ad_footer import render
from ..dispatch import summarize
from .ad_editor import AdEditor
from .goods_fix import GoodsFix
from .dispatch import MappingDialog
from .supplement_dialog import SupplementDialog
from .workbench_demo import wait
from .label_demo import click,snap
from .thermal_smoke import wait_for


def exercise(win,material,folder,order_first):
    if not isolated_guard.active() or runtime.formal() or any(p.resolve().drive.upper()!="D:" for p in (material,folder)):
        raise ValueError("只允许 D 盘隔离验收")
    if any((p/"data/history.sqlite").exists() and p!=runtime.root() for p in folder.resolve().parents):
        raise ValueError("不在其他库内验收")
    folder.mkdir(parents=True,exist_ok=False)
    again=bool(win.records)
    w=win.start_dispatch()
    w.resize(win.size())
    w.activateWindow()
    snap(w,folder,"重启" if again else "启动")
    left=Qt.MouseButton.LeftButton
    def accept(d):
        QTimer.singleShot(20,d.accept)
        return QDialog.exec(d)
    def files(*paths):
        with patch.object(MappingDialog,"exec",accept),patch.object(SupplementDialog,"exec",accept),patch.object(
                QFileDialog,"getOpenFileNames",return_value=([str(p) for p in paths],"")):
            click(w,"导入文件")
            wait(w)
    def editor(i):
        records=[r for r in win.records if Path(r.source_path).name=="广告混合.xps"]
        records.sort(key=lambda r:r.page_index)
        d=AdEditor(win,records,i-1,w)
        d.show()
        wait_for(lambda:not d.job,25)
        return d
    def commit(d):
        QTest.qWait(160)
        QTest.mouseClick(d.ok,left)
        wait_for(lambda:not d.job,20)
        assert d.message,d.status.text()
        d.deleteLater()
        w.refresh()
    if not again:
        assert not w.parcels and not w.logs
        files(material/"01-首批八包.xps",material/"01-首批八包.csv")
        assert len(w.parcels)==8
        click(w,"核对异常")
        assert w.proof.fast.isVisible()
        snap(w,folder,"同类待核")
        d=GoodsFix(w,w.preview[0])
        d.show()
        d.fields["location"].setText("A01")
        click(d,"选中同类")
        QTest.mouseClick(d.remember,left)
        snap(d,folder,"同类预览")
        QTest.mouseClick(d.ok,left)
        assert summarize(w.parcels)[1]==8 and w.desk.settings("memory"),d.notice.text()
        w.filter.setCurrentIndex(0)
        w.confirm_named("演练首批")
        files(material/"广告混合.xps")
        d=editor(6)
        assert d.finding and "营销二维码" in d.finding.reason,d.status.text()
        d.text.setPlainText("欢迎再来")
        QTest.qWait(150)
        snap(d,folder,"修改营销区")
        commit(d)
        d=editor(1)
        d.keep.setChecked(True)
        d.all.setChecked(True)
        commit(d)
        assert len(w.desk.settings("ad_template"))==1
    else:
        assert len(w.logs)==1 and len(w.desk.settings("memory"))==1
        files(material/"02-次批九包.csv")
        files(material/"02-次批九包.xps")
        w.tabs.setCurrentIndex(0)
        w.wave.setCurrentText("晚班")
        assert len(w.preview)==9 and summarize(w.preview)[1]==9
        assert sum(bool(p["items"][0].get("_memory")) for p in w.preview)==8
        snap(w,folder,"跨批复用")
    ads=[r for r in win.records if Path(r.source_path).name=="广告混合.xps"]
    plans={r.page_index:output_spec(w.desk.db,r) for r in ads if output_spec(w.desk.db,r).layout}
    assert set(plans)=={1,6,9} and plans[6].layout["text"]=="欢迎再来"
    assert render(plans[6]).save(folder/"替换结果.png") is None
    assert not win.history_db.list_print_batches()
    w.open_page(0)
    return dict(restart=again,pages=len(win.records),layouts=sorted(plans),
                remembered=8 if again else 0,printed=0)
