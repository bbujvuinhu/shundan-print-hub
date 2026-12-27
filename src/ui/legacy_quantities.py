"""Local-only, single-page legacy checks yield to new arrivals and active edits."""
from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QApplication
from .. import quantity_audit as audit


class LegacyQuantities(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.w=window
        self.job=""
        self.ticket=None
        self.timer=QTimer(self,singleShot=True)
        self.timer.timeout.connect(self.next)
        window.async_jobs.job_finished.connect(self.done)
        window.async_jobs.job_failed.connect(self.failed)
        self.wake()

    def wake(self):
        if not self.job and not self.timer.isActive():
            self.timer.start(450)

    def stop(self):
        self.timer.stop()
        self.job=""
        self.ticket=None

    def next(self):
        w=self.w
        if self.job or not w.print_settings_store.ocr_enabled:
            return
        if (w.async_jobs.recognition_depth() or w.table_model.mutations_paused or w.reader.job
                or getattr(w,"_detail_job",None) or QApplication.activeModalWidget()):
            self.timer.start(550)
            return
        try:
            item=audit.next_ticket(w.history_db)
            if item:
                self.ticket=item
                self.job=w.async_jobs.submit_dispatch(lambda: audit.assess(item))
        except Exception:
            self.stop()
            w.toast.warning("旧单核对未完成，已保留待核，请重开后重试")

    def failed(self,jid,kind,why):
        if self.job and jid==self.job:
            self.stop()
            self.w.toast.warning("旧单核对未完成，已保留原件")

    def done(self,jid,kind,result):
        if not self.job or jid!=self.job:
            return
        item=self.ticket
        w=self.w
        self.job=""
        self.ticket=None
        try:
            if audit.finish(w.history_db,item,result):
                if item.active:
                    w.refresh_links({item.pid})
                elif w.book.isVisible():
                    w.book.refresh()
            self.timer.start(110)
        except Exception:
            w.toast.warning("旧单核对未完成，请核对原件，重开后可继续")


def correct_book(side):
    from PySide6.QtWidgets import QDialog, QPlainTextEdit, QVBoxLayout, QHBoxLayout, QLabel, QPushButton
    from .. import book, book_local, quantities
    from .queue_side import confirm_action

    entry=side.entry
    version=side.entry_version
    registered=bool(entry["sent"])
    dlg=QDialog(side)
    dlg.setWindowTitle("核对旧单商品")
    area=dlg.screen().availableGeometry()
    dlg.resize(min(650,area.width()-40),min(365,area.height()-60))
    layout=QVBoxLayout(dlg)
    header=QLabel("请按原件逐行核正，增删商品后一起保存。合计可单独放在末行。")
    header.setWordWrap(True)
    layout.addWidget(header)
    editor=QPlainTextEdit(audit.editable(audit.from_book(entry["held_goods"])))
    editor.setAccessibleName("旧单整单商品")
    layout.addWidget(editor,1)
    hint="仅改原发货日明细，发货时间不变。" if registered else "保留打印凭据，不会重新打印。"
    error=QLabel(hint)
    editor.textChanged.connect(lambda: error.setText(hint))
    error.setWordWrap(True)
    layout.addWidget(error)
    buttons=QHBoxLayout()
    buttons.addStretch(1)
    cancel=QPushButton("取消")
    cancel.setDefault(True)
    cancel.clicked.connect(dlg.reject)
    save=QPushButton("核对整单")
    save.setAutoDefault(False)
    buttons.addWidget(cancel)
    buttons.addWidget(save)
    layout.addLayout(buttons)
    def commit():
        text=editor.toPlainText()
        try:
            goods=book_local.checked_goods(side.source,text)
            heading="更正已发明细" if registered else "更正旧单明细"
            prior=quantities.text(quantities.goods(entry["held_goods"]))
            actual=quantities.text(quantities.goods(goods))
            prompt=(f"原记录（待核）为 {prior}。本次核正 {len(goods)} 行，合计 {actual}。\n"
                    +("将更新原发货日汇总并留痕，不改变登记时间，不打印。" if registered
                      else "保留原打印记录，不会重打或登记发货。"))
            renamed=book_local.renamed_rows(entry,goods)
            if renamed:
                lines="、".join(map(str,renamed))
                prompt+=f"\n第 {lines} 行改了品名，仍用原货号。请对照原件核对货号。"
            action="确认货号并更正" if renamed else "确认更正"
            if not confirm_action(dlg,heading,prompt,action):
                return
            if side.entry is not entry:
                raise ValueError("原件已切换，请返回发货簿重新核对")
            book_local.correct_all(side.db,entry,version,text,registered=registered,sku_confirmed=bool(renamed))
        except ValueError as exc:
            error.setText(str(exc))
            return
        dlg.accept()
    save.clicked.connect(commit)
    try:
        if dlg.exec()!=QDialog.Accepted:
            return
        if side.history:
            side.entry=next(r for r in book.snapshot(side.db) if r["aid"]==entry["aid"])
            side.book_notice="已按原件核正整单，印时记录不变"
            side.message.setText(side.book_notice)
        else:
            side.dismiss()
            side.w.switch_page(2)
            side.w.book.refresh()
            side.w.lbl_status_left.setText("旧单商品已核正，原打印和登记时间不变")
    finally:
        dlg.deleteLater()
