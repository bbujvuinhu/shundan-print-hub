"""Manual edits keep the multiline field and both actions on a short desktop."""
import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QScreen
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from src.models import WaybillRecord
from src.ui.dialogs import ManualOverrideDialog
from src.ui.theme import apply_app_theme


@pytest.mark.parametrize("height", [400, 500])
def test_manual_edit_fits_and_enter_cancels(monkeypatch, height):
    app = QApplication.instance() or QApplication([])
    apply_app_theme(app)
    monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(60, 45, 800, height))
    record = WaybillRecord(page_index=1, file_sha256="a"*64, source_file="a"*64+".xps")
    dialog = ManualOverrideDialog(record)
    try:
        dialog.show()
        app.processEvents()
        assert dialog.frameGeometry().height() <= height
        if height == 500:
            assert dialog.height() == 420
        field = dialog.edt_product
        assert field.viewport().height() >= field.fontMetrics().lineSpacing() * 3
        for button in dialog.findChildren(QPushButton):
            assert button.isVisible() and button.visibleRegion().contains(button.rect())
            assert button.width() >= button.fontMetrics().horizontalAdvance(button.text())
        QTest.keyClick(dialog, Qt.Key_Return)
        assert not dialog.isVisible() and dialog.updated_record is None
    finally:
        dialog.close()
