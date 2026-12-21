"""Storage, explicit recovery and offline upgrade in one modal window."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QPushButton, QLabel,
                               QPlainTextEdit, QMessageBox, QFileDialog)
from .. import continuity, protection, vault


class Protection(QDialog):
    def __init__(self, w):
        super().__init__(w)
        self.w = w
        self.setWindowTitle("目录保护与升级")
        self.resize(680, 446)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22,20,22,18)
        lay.setSpacing(12)
        title = QLabel("xps专用目录   ·   请勿误删")
        title.setStyleSheet("font-size:19px;font-weight:600;color:#12685E")
        lay.addWidget(title)
        location = QLabel(str(vault.active.root))
        location.setTextFormat(Qt.PlainText)
        location.setTextInteractionFlags(Qt.TextSelectableByMouse)
        location.setWordWrap(True)
        lay.addWidget(location)
        text = QLabel("加密原件与业务库绑定本机 Windows 用户。退出程序后，请完整备份上方目录和下方定位目录。"
                      "移动、重建目录或更换账户后不能直接复用。请先导出并单独保管。")
        text.setWordWrap(True)
        lay.addWidget(text)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        lay.addWidget(self.log,1)
        for line in ((("检测与保护",self.check),("预览清理",lambda:self.clean(False)),("恢复副本",lambda:self.clean(True)),("永久清除冗余副本",lambda:self.clean(True,True))),
                     (("从旧库升级…",self.upgrade),("切回上一个库…",self.previous),("关闭",self.accept))):
            bar = QHBoxLayout()
            lay.addLayout(bar)
            for name, fn in line:
                b = QPushButton(name)
                b.setMinimumHeight(34)
                bar.addWidget(b)
                b.clicked.connect(fn)
                if name=="切回上一个库…":
                    b.setEnabled((vault.profile()/"previous.dat").is_file())
        self.check()

    def check(self):
        try:
            result = protection.health(self.w.history_db)
            sources = continuity.discover()
            self.log.setPlainText(result + "\n定位目录　" + str(vault.profile()) +
                "\n仅清理有完整留存原件且无在台任务的冗余收件，先移入恢复区，再手动永久清除才释放空间。\n" +
                ("可核查的旧目录　" + "\n".join(map(str,sources)) if sources else
                 "升级时请先退出旧版，再选包含 data 文件夹的正式数据目录。"))
        except Exception as e:
            self.log.setPlainText("检测未通过，请停止收单并核对备份。\n" + str(e))

    def busy(self):
        w = self.w
        if (w.intake.busy or w.side.print_flow.locked or w.reader.job or
                getattr(w._tcp_receiver,"has_active_transfer",False) or
                getattr(getattr(w,"home",None),"print_job","") or
                w.history_db.unresolved()):
            raise ValueError("正在收单、处理或存在未核对的打印任务，请稍后再试。")

    def confirm(self, text):
        return QMessageBox.question(self,"核对影响",text,QMessageBox.Yes|QMessageBox.No,
                                     QMessageBox.No)==QMessageBox.Yes

    def clean(self, restore, purge=False):
        try:
            self.busy()
            pending = protection.preview(self.w.history_db, restore, purge)
            if not pending:
                self.log.setPlainText("恢复区没有可永久清除的冗余副本。" if purge else "恢复区没有可恢复的副本。" if restore else
                                      "没有可清理的冗余副本。待打印、关联历史和唯一原件均保留。")
                return
            action = "永久清除恢复区内冗余副本（不可撤销）" if purge else "恢复到收件箱" if restore else "移入恢复区"
            summary = f"{len(pending)} 份冗余副本，合计 {sum(r[1] for r in pending)/1024:.1f} KB"
            self.log.setPlainText(summary+"\n"+"\n".join(row[0] for row in pending))
            if self.confirm(f"{summary}\n仅{action}，保留所有历史与主原件。确认继续？"):
                self.busy()
                done = protection.move(self.w.history_db,pending,restore,purge)
                self.log.setPlainText(f"已{action} {len(done)} 份，台账保留。")
        except Exception as e:
            self.log.setPlainText("已停止，请重新检测和核对恢复区。\n"+str(e))

    def upgrade(self):
        roots = continuity.discover()
        selected = QFileDialog.getExistingDirectory(self,"选择旧正式库 · 包含 data 文件夹",
                                                     str(roots[0]) if roots else "")
        if not selected:
            return
        try:
            self.busy()
            if not self.confirm("原库保持不变。在独立目录生成加密副本并核对，不合并当前库。\n"
                                "请确认旧版已退出且没有正在发送的作业。继续？"):
                return
            self.busy()
            continuity.verify_owner()
            store, counts, originals = continuity.migrate(Path(selected))
            summary = (f"在库 {counts['pages']} 页 · 历史 {counts['waybill_history']} 条\n"
                       f"打印批次 {counts['print_batches']} · 已核对 {originals} 份原件")
            missing = counts.get("missing_originals", 0)
            if missing:
                summary += f"\n缺少 {missing} 份已完成的旧原件，历史保留，这些原件不能补打。"
            self.activate(store, summary)
        except Exception as e:
            self.log.setPlainText("升级未完成，当前库保留。请检查接收状态，重开恢复接收。\n"+str(e))

    def previous(self):
        try:
            self.busy()
            store = vault.Store.load(vault.profile()/"previous.dat")
            self.activate(store,"将使用上次切换前的独立数据。")
        except Exception as e:
            self.log.setPlainText(str(e))

    def activate(self,store,summary):
        if not self.confirm(summary+"\n"+str(store.root)+"\n两库独立保留，切换后请勿重复打印。确认退出并在下次启动使用此库？"):
            self.log.setPlainText("未切换，继续使用当前库。")
            return
        self.busy()
        if not switch_after_close(self.w, store):
            self.log.setPlainText("未切换。请处理完手头作业，并确认是否保留画板草稿。")
            return
        self.accept()


def switch_after_close(window, store):
    """Keep the current pointer until the normal guarded shutdown has succeeded."""
    from .update_dialog import busy
    if (getattr(window, "_version_change", False) or busy(window)
            or window.page_assistant.tasks.job or window.page_assistant.jobs.busy
            or window.page_thermal.preview is not None):
        return False
    window._version_change = True
    window._force_quit = True
    accepted = False
    try:
        # closeEvent asks about drafts, rechecks work and calls prepare_update_shutdown.
        accepted = window.close()
        if not accepted:
            return False
        continuity.switch(store)
        return True
    finally:
        if not accepted:
            window._version_change = False
            window._force_quit = False
