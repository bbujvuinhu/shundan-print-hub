"""Mixed receipt progress must leave a readable, clickable first page."""
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from src.incoming import Arrival
from src.ui.accept091 import until, wait
from src.ui.main_window import MainWindow
from src.ui.table_model import COL_SELECT, COL_TRACKING
from src.ui.theme import apply_app_theme
from tests.test_live091 import data


def test_mixed_receipts_leave_a_complete_first_row(tmp_path, formal_session):
    app = QApplication.instance() or QApplication([])
    apply_app_theme(app)
    w = MainWindow(tmp_path, enable_harvester=False, enable_tray=False, auto_check_devices=False,
                   read_autostart=False, auto_prompt_unknown=False)
    try:
        w.print_settings_store.ocr_enabled = False
        w.resize(776, 356)
        w.show()
        for i in range(5):
            path = w.dirs["inbox"] / f"mix{i}.xps"
            path.write_bytes(data(5, [("3078", str(3120 + i))]))
            w._harvester_bridge.job_arrived.emit(str(path), "合成原件", "TCP")
        until(lambda: len(w.records) == 5 and not w.intake.busy)
        batch = w.intake.batch
        batch.reset()
        old = deepcopy(w.records[0])
        old.product_issue = "待补识别"
        batch.resume([old])
        for rec in w.records[1:]:
            event = Arrival(Path(rec.source_path), "合成原件", "启动补收" if rec is w.records[1] else "TCP")
            batch.push(event)
            batch.finish([event], {"receipt_pages": {event.path: [rec.page_id]}})
        batch.isolated = 1
        w.intake.changed.emit()
        wait(160)
        assert all(t in w.receipt.text() for t in ("旧页续识", "仅补商品", "补收", "新收", "隔离待核"))
        toggle = next(b for b in w.findChildren(QPushButton) if b.text() == "收件明细" and b.isVisible())
        view = w.table_view
        vp = view.viewport()
        for expanded in (False, True, False):
            if toggle.isChecked() != expanded:
                QTest.mouseClick(toggle, Qt.LeftButton)
                wait(120)
            assert w.receipt_list.isVisible() == expanded
            assert w.width() <= 776 and w.height() <= 356
            view.scrollToTop()
            wait(30)
            box = view.visualRect(w.proxy_model.index(0, COL_SELECT))
            number = view.visualRect(w.proxy_model.index(0, COL_TRACKING))
            assert vp.rect().contains(box) and vp.rect().contains(number), (vp.rect(), box, number)
            p = view._delegate.checkbox_rect(box).center()
            assert w.childAt(vp.mapTo(w, p)) is vp
            rec = w.proxy_model.visible_records()[0]
            before = rec.selected
            QTest.mouseClick(vp, Qt.LeftButton, pos=p)
            wait(80)
            assert rec.selected != before
        # The last recovery warning must not leave the next short summary scrolled out of view.
        from src.ui.receiving import ReceiptArea
        w.intake.paused = True
        w.intake.changed.emit()
        wait(160)
        area = w.findChild(ReceiptArea)
        assert area.widget() is w.receipt
        bar = area.verticalScrollBar()
        assert bar.maximum() > 0
        bar.setValue(bar.maximum())
        w.intake.paused = False
        batch.isolated = 0
        batch.reset()
        batch.startup = {r.page_id for r in w.records}
        w.intake.changed.emit()
        wait(150)
        assert "工作台原有 5 页" in w.receipt.text()
        assert bar.maximum() == 0
        assert not w.history_db.list_print_batches()
    finally:
        w.force_quit()
        app.processEvents()
