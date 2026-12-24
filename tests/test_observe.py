"""Read UI and database symptoms on identical synthetic inputs in an isolated test root."""
import json
from tests.test_live091 import win, deliver, idle,pick_current
from tests.test_read012 import settle,select
from src import __version__, isolated_guard
from src.ui.dialogs import BatchPrintConfirmDialog
from src.print_settings import PrinterPrintSettings
from copy import deepcopy
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

def test_observe(win):
    assert isolated_guard.active()
    h=win.home
    deliver(win,7,[("0000000003067","0000000000005")])
    settle(win)
    a=win.records[1]
    x=select(h,a.page_id)
    x.respond("尾号 0005 商品改为帆布拎袋")
    x.save.click()
    settle(win)
    assert win.records[1].items[0].name=="帆布拎袋"
    key=x.page.shape
    x.teach.click()
    obs=dict(version=__version__,alias_training=len(x.store.samples(key)),train_message=x.msg.text(),
             window=[x.width(),x.height()],rule_names=[r.name for r in win.external_rules])
    x.finish()
    deliver(win,5,[("0000000003078","0000000010005"),("栖川店","云集店")])
    settle(win)
    x=select(h,win.records[-1].page_id)
    x.respond("尾号 0005 数量 3")
    obs.update(ambiguous_enabled=x.save.isEnabled(),ambiguous_value=x.value.text(),hint=x.msg.text())
    x.respond("尾号 0005 改成 3 件")
    obs.update(natural_enabled=x.save.isEnabled(),natural_hint=x.msg.text())
    x.finish()
    h.sort()
    settle(win)
    x=select(h,win.records[-1].page_id)
    x.respond("尾号 0005 改成 3 件")
    assert not x.save.isEnabled() and x.list.currentRow()<0
    x.finish()
    pick_current(h)
    items=[deepcopy(win.table_model.get_record(r.pid)) for r in h.selected()]
    for r,line in zip(items,h.selected()):r._preview_line=line
    dlg=BatchPrintConfirmDialog(items,"QR-368BT",PrinterPrintSettings(),shipping_review={items[0].page_id},live="混合授权测试",parent=win)
    obs.update(preview_total=len(items),label=dlg.chk_authorize_risk.text(),before=len(dlg.get_confirmed_records()),allowed_before=dlg.btn_confirm.isEnabled())
    dlg.chk_authorize_risk.click()
    obs.update(after=len(dlg.get_confirmed_records()),allowed_after=dlg.btn_confirm.isEnabled())
    dlg.reject()
    print("OBS",json.dumps(obs,ensure_ascii=False))
    assert not obs["alias_training"]
    assert not obs["ambiguous_enabled"] and not obs["ambiguous_value"] and not obs["natural_enabled"]
    assert "其中 1 张" in obs["label"] and not obs["allowed_before"] and obs["allowed_after"]
    assert obs["after"]==5 and obs["before"]==4 and obs["window"][1]<=508


def test_purge_default_no(win,monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from unittest.mock import Mock
    deliver(win,7)
    settle(win)
    x=select(win.home,win.records[0].page_id)
    purge=Mock()
    question=Mock(return_value=QMessageBox.StandardButton.No)
    monkeypatch.setattr(x.store,"clear",purge)
    monkeypatch.setattr(QMessageBox,"question",question)
    x.purge()
    assert question.call_args.args[-1]==QMessageBox.StandardButton.No
    assert not purge.called
    x.finish()
