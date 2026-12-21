"""Manual, modeless update panel. Keep network I/O out of the intake and print pools."""
import queue
import threading

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
                               QPlainTextEdit, QProgressBar, QPushButton, QVBoxLayout)

from .. import __version__, updates


def busy(w):
    flow = getattr(w.dispatch_window, "flow", None)
    return bool(w.intake.busy or w.intake.link or w.side.print_flow.locked or w.reader.job
                or getattr(w._tcp_receiver, "has_active_transfer", False)
                or getattr(getattr(w, "home", None), "print_job", "")
                or flow and flow.job or w.async_jobs.busy or w.history_db.unresolved())


def transfer(client, url, release, cancel, messages):
    try:
        if release:
            def progress(done, total):
                messages.put(("progress", (done, total)))
            client.download(release, cancel, progress)
            messages.put(("ready", release))
        else:
            messages.put(("release", client.check(url, cancel)))
    except updates.Cancelled:
        messages.put(("error", "已取消，保留下载进度，可继续下载。" if release else "已取消检查。"))
    except updates.Failure as exc:
        messages.put(("error", str(exc)))
    except Exception:
        messages.put(("error", "更新未完成，请核对网络、磁盘空间和用户目录权限。"))


def open_updates(w):
    dialog = getattr(w, "_updates", None)
    if dialog is None:
        dialog = w._updates = UpdateDialog(w)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    if not dialog.running and dialog.phase == "check" and dialog.url.text():
        dialog.check()


class UpdateDialog(QDialog):
    def __init__(self, parent, client=None):
        super().__init__(parent)
        self.client = client or updates.Client()
        self.setWindowTitle("顺单打印工作台 · 检查更新")
        self.setMinimumWidth(470)
        self.running = False
        self.phase = "check"
        self.release = None
        self.cancel = threading.Event()
        self.messages = queue.SimpleQueue()
        self.poll = QTimer(self, interval=60)
        self.poll.timeout.connect(self.receive)
        box = QVBoxLayout(self)
        box.setContentsMargins(22, 19, 22, 18)
        box.setSpacing(12)
        self.status = QLabel("检查是否有新版本")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setMinimumWidth(422)
        self.status.setStyleSheet("font-weight:600;font-size:17px;color:#162B42")
        box.addWidget(self.status)
        self.version = QLabel(f"当前版本  v{__version__}    ·    Windows x64")
        self.version.setProperty("role", "secondary")
        box.addWidget(self.version)
        self.notes = QPlainTextEdit()
        self.notes.setReadOnly(True)
        self.notes.setFixedHeight(96)
        self.notes.hide()
        box.addWidget(self.notes)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setFixedHeight(20)
        self.bar.hide()
        box.addWidget(self.bar)
        self.url = QLineEdit()
        self.url.setPlaceholderText("HTTPS 更新目录或 stable.json 完整地址")
        self.url.setAccessibleName("更新地址")
        self.url.setMaxLength(1024)
        box.addWidget(self.url)
        self.hint = QLabel("只在手动检查时联网，下载后由你决定切换时间。")
        self.hint.setProperty("role", "secondary")
        self.hint.setWordWrap(True)
        box.addWidget(self.hint)

        row = QHBoxLayout()
        box.addLayout(row)
        self.address = QPushButton("更新地址")
        row.addWidget(self.address)
        self.back = QPushButton("回退…")
        row.addWidget(self.back)
        row.addStretch()
        self.close_button = QPushButton("关闭")
        row.addWidget(self.close_button)
        self.action = QPushButton("检查更新")
        self.action.setProperty("variant", "primary")
        row.addWidget(self.action)
        for b in (self.address, self.back, self.close_button, self.action):
            b.setMinimumHeight(34)
            b.setAutoDefault(False)
        self.address.clicked.connect(self.edit)
        self.action.clicked.connect(self.proceed)
        self.close_button.clicked.connect(self.reject)
        self.back.clicked.connect(self.rollback)
        self.back.hide()
        try:
            self.url.setText(self.client.address())
            self.url.setVisible(not self.url.text())
            self.back.setVisible(bool(self.client.previous()))
            selected = self.client.next_release()
            if selected:
                self.show_selected(selected)
        except Exception:
            self.status.setText("更新设置无法读取，请检查本机用户目录。")
        self.resize(480, self.sizeHint().height())

    def edit(self):
        self.clear()
        self.url.show()
        self.url.setFocus()
        self.url.selectAll()
        self.status.setText("设置更新地址")
        self.hint.setText("请输入发布方的 HTTPS 目录。清单签名通过后保存地址。")
        self.adjustSize()

    def clear(self):
        self.phase = "check"
        self.release = None
        self.version.setText(f"当前版本  v{__version__}    ·    Windows x64")
        self.action.setText("检查更新")
        self.notes.hide()
        self.bar.hide()

    def proceed(self):
        if self.running:
            self.cancel.set()
            self.action.setEnabled(False)
            self.status.setText("正在取消…")
        elif self.phase == "check":
            self.check()
        elif self.phase == "download":
            self.start(self.release)
        elif self.phase == "ready":
            self.select_release()

    def check(self):
        if self.running:
            return
        self.clear()
        try:
            self.url.setText(updates.source(self.url.text()))
        except updates.Failure as error:
            self.status.setText(str(error))
            self.url.show()
            return
        self.start(None)

    def start(self, release):
        self.running = True
        self.cancel.clear()
        self.status.setText("正在下载并校验…" if release else "正在检查更新…")
        self.action.setText("取消下载" if release else "取消检查")
        self.address.setEnabled(False)
        self.back.setEnabled(False)
        self.url.hide()
        self.close_button.setText("后台运行")
        self.hint.setText("可关闭此窗口继续工作，稍后从「更多」查看进度。")
        self.bar.setRange(0, 100 if release else 0)
        self.bar.setValue(0)
        self.bar.show()
        self.poll.start()
        threading.Thread(target=transfer, daemon=True, name="ShunDan-update",
                         args=(self.client, self.url.text(), release, self.cancel, self.messages)).start()

    def receive(self):
        while not self.messages.empty():
            kind, data = self.messages.get()
            if kind == "progress":
                n, size = data
                self.bar.setValue(100*n//size)
                if n == size:
                    self.status.setText("文件已收齐，正在校验…")
                continue
            self.poll.stop()
            self.running = False
            self.action.setEnabled(True)
            self.address.setEnabled(True)
            self.back.setEnabled(True)
            self.close_button.setText("关闭")
            self.bar.hide()
            if kind == "error":
                self.status.setText(data)
                self.hint.setText("当前版本和工作队列保持不变。")
                self.action.setText("继续下载" if self.release else "重新检查")
                if not self.release and not self.cancel.is_set():
                    try:
                        saved = self.client.cached()
                    except Exception:
                        saved = None
                    if saved:
                        self.describe(saved)
                        self.status.setText(data)
                        self.version.setText(self.version.text().replace("最新", "已缓存"))
                        self.hint.setText("可以重新验证本机已下载的版本。")
                        self.action.setText("复核本机包")
            elif kind == "release":
                self.describe(data)
            else:
                self.phase = "ready"
                self.status.setText("安装包已通过校验")
                self.hint.setText("可继续工作。确认切换后，下次正常启动时使用新版。")
                self.action.setText("下次启动新版")
            self.adjustSize()

    def describe(self, release):
        self.version.setText(f"当前  v{__version__}     最新  v{release.version}     {release.size/(1<<20):.1f} MiB")
        self.notes.setPlainText(release.doc["notes"])
        self.notes.show()
        if updates.parts(release.version) == updates.parts(__version__):
            self.status.setText("已是最新版本")
            self.hint.setText("已验证发布签名，无需下载。")
            self.action.setText("重新检查")
        else:
            self.status.setText("发现新版本")
            self.phase = "download"
            self.release = release
            self.hint.setText("已验证发布签名。下载期间可以继续收单和打印。")
            self.action.setText("下载新版")

    def confirm(self, text):
        if busy(self.parent()):
            self.status.setText("工作台正忙，请等收单、打印完成并核对回执后重试。")
            return False
        return QMessageBox.question(self, "确认版本切换", text,
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes

    def select_release(self):
        try:
            if self.confirm(f"下次启动时切换到 v{self.release.version}？\n"
                            "本次不退出。请在作业完成后从托盘彻底退出，再双击原入口。"):
                self.client.activate(self.release, busy=lambda: busy(self.parent()))
                self.show_selected(self.release)
        except updates.Failure as exc:
            self.status.setText(str(exc))
            if "忙" not in str(exc):
                self.phase = "download"
                self.action.setText("重新下载")
        except Exception:
            self.status.setText("无法切换，请核对更新目录与作业状态。")

    def show_selected(self, release):
        self.phase = "selected"
        self.status.setText(f"下次启动使用 v{release.version}")
        self.hint.setText("作业完成后从托盘彻底退出，再双击顺单启动文件。")
        self.back.setText("取消切换")
        self.back.show()
        self.action.hide()
        self.address.hide()
        self.parent()._version_change = True

    def rollback(self):
        try:
            prior = self.client.previous()
            cancel = self.phase == "selected"
            text = "取消下次切换，继续使用当前版本？" if cancel else (
                f"允许回退到 v{prior}？\n本次不退出，保留同一份加密库和队列。\n"
                f"作业完成后从托盘退出，手动打开保留的 v{prior} 程序。")
            if not self.confirm(text):
                return
            if busy(self.parent()):
                self.status.setText("工作台正忙，未切换。")
                return
            self.client.rollback()
            self.parent()._version_change = not cancel
            self.clear()
            self.back.setText("回退…")
            self.back.setVisible(cancel and bool(self.client.previous()))
            self.status.setText("已取消切换" if cancel else f"已允许打开 v{prior}")
            self.hint.setText("当前工作台继续运行。" if cancel else
                              f"作业完成后从托盘彻底退出，手动打开保留的 v{prior}。")
            self.address.setVisible(cancel)
            self.action.setVisible(cancel)
            self.adjustSize()
        except Exception:
            self.status.setText("无法回退，请检查旧版文件和本机目录。")
