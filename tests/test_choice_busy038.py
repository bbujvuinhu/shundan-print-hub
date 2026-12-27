"""A slow benchmark must not switch models after cancellation or prevent receipt."""
from threading import Event

from PySide6.QtCore import QTimer
from src import book, ocr_choice, ocr_engine
from src.ui.accept091 import until
from src.ui.recognition import RecognitionDialog
from tests.test_book016 import remove_dup
from tests.test_live091 import data
from tests.test_queue015 import click, desk, select, settle


def test_slow_picker_preserves_choice_receives_and_can_close_before_print(desk, monkeypatch):
    w = desk
    remove_dup(w)
    select(w, 0)
    original = w.records[0].page_id
    entered, release, done = Event(), Event(), Event()
    switches = []
    original_manager = ocr_engine.get_default_ocr_manager()
    prior = original_manager.candidate
    def delayed(exe, samples, guard):
        entered.set()
        try:
            assert release.wait(10)
            guard()
            raise AssertionError("已取消，不能继续比选")
        finally:
            done.set()
    monkeypatch.setattr(ocr_choice, "bench", delayed)
    monkeypatch.setattr(original_manager, "switch_candidate", switches.append)
    monkeypatch.setattr(ocr_choice, "snapshot", lambda *a: ("模拟慢速", ""))
    panel = RecognitionDialog(w)
    panel.setModal(True)
    panel.show()
    ticks = []
    timer = QTimer(panel)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start(25)
    before = len(w.records)
    try:
        click(panel.pick)
        until(entered.is_set, 4)
        assert not panel.pick.isEnabled() and panel.close_btn.isEnabled()
        incoming = w.dirs["inbox"] / "tcp_20261216_010102_099.xps"
        incoming.write_bytes(data(5, [("3078", "9804")]))
        w._harvester_bridge.job_arrived.emit(str(incoming), "测试", "隔离收单")
        until(lambda: len(w.records)==before+1 and not w.intake.busy and len(ticks)>2, 5)
        assert panel.busy and not w.sent and not w.records[-1].selected
        assert w.records[-1].tracking_no.endswith("9804")
        assert [r.page_id for r in w.records if r.selected] == [original]
        click(panel.close_btn)
        assert panel.cancel.is_set() and not panel.isVisible()
        click(w.btn_direct)
        settle(w)
        assert len(w.sent)==1 and w.book.isVisible()
        assert [r["pid"] for r in book.snapshot(w.history_db)]==[original]
        assert book.mark(w.shipping, w.book.rows)==1
    finally:
        release.set()
        timer.stop()
    until(lambda: done.is_set() and not ocr_choice._gate.locked(), 3)
    assert original_manager.candidate is prior and not switches
    assert "已取消" in ocr_choice.detail()
    def fail(*args):
        raise ocr_choice.Unavailable("引擎无法加载或推理超时")
    monkeypatch.setattr(ocr_choice, "bench", fail)
    retry = RecognitionDialog(w)
    retry.show()
    try:
        click(retry.pick)
        until(lambda: not retry.busy, 4)
        assert retry.pick.isEnabled() and "超时" in retry.message.text() and "未切换" in retry.message.text()
        assert original_manager.candidate is prior and not switches
    finally:
        retry.reject()
