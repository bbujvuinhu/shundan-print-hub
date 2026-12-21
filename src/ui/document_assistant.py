"""PySide6 document assistant page, including the local outbound preview."""

from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path
from typing import Callable, Sequence

from PIL import Image
from PySide6.QtCore import QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPixmap, QTextBlockFormat, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit,
    QPushButton, QSizePolicy, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget,
)

from .document_workspace import DocumentWorkspace, TaskStatus, QTreeWidgetItem
from ..document_assistant import DocumentAssistant, DocumentResult
from ..document_cloud import (
    KEY_SOURCES, MODELS, ApprovedEvidence, Box, DocumentCloudError, DocumentSettings, approve_tracking_crop,
    approve_tracking_text, load_document_settings, masked_tracking_png, save_document_settings,
)
from ..document_dialog import ConversationTurn, DocumentConversation, load_conversations, plan_document_request, save_conversations
from ..document_source import DOCUMENT_TYPES
from ..history_db import HistoryDB
from ..paths import get_resource_path


SKILL_RESOURCE = Path("skills/shundan-document/SKILL.md")
GREETING = "读取和总结在本机完成。查异常、补表与试排会打开对应业务范围。"


class _ConnectionDialog(QDialog):
    def __init__(self, settings: DocumentSettings, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("模型与连接")
        self.resize(540, 360)
        form = QFormLayout(self)
        self.model = QComboBox()
        self.model.addItem("本地解析与 OCR", "local")
        self.model.addItem("qwen3.5-ocr · 已审查图像", "qwen3.5-ocr")
        self.model.addItem("qwen3.8-flash · 已审查原文", "qwen3.8-flash")
        self.model.setCurrentIndex(self.model.findData(settings.model))
        self.endpoint = QLineEdit(settings.endpoint)
        self.key = QComboBox()
        for name in KEY_SOURCES:
            present = "已配置" if os.environ.get(name, "").strip() else "未配置"
            self.key.addItem(f"{name} · {present}", name)
        self.key.setCurrentIndex(self.key.findData(settings.key_source))
        self.timeout = self._spin(1, 45, settings.timeout, " 秒")
        self.retries = self._spin(0, 2, settings.retries)
        self.call_budget = self._spin(0, 100, settings.budget)
        self.deadline = self._spin(5, 3600, settings.batch_seconds, " 秒")
        self.field_label = QLineEdit(settings.field_label)
        self.field_label.setMaxLength(20)
        self.review_label = QLineEdit(settings.review_label)
        self.review_label.setMaxLength(20)
        form.addRow("模型", self.model)
        form.addRow("HTTPS 端点", self.endpoint)
        form.addRow("凭据环境变量", self.key)
        form.addRow("单次请求超时", self.timeout)
        form.addRow("每请求重试上限", self.retries)
        form.addRow("每批最多调用（含重试）", self.call_budget)
        form.addRow("任务总时限", self.deadline)
        form.addRow("单号列标题", self.field_label)
        form.addRow("待核展示字样", self.review_label)
        self.hint = QLabel()
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        self.hint.setWordWrap(True)
        form.addRow(self.hint)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self._validate)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.settings = settings
        self.model.currentIndexChanged.connect(self._mode_changed)
        self._mode_changed()

    @staticmethod
    def _spin(minimum: int, maximum: int, value: int, suffix: str = "") -> QSpinBox:
        control = QSpinBox()
        control.setRange(minimum, maximum)
        control.setValue(value)
        control.setSuffix(suffix)
        return control

    def _mode_changed(self) -> None:
        cloud = self.model.currentData() != "local"
        for control in (self.endpoint, self.key, self.timeout, self.retries, self.call_budget):
            control.setEnabled(cloud)
        self.hint.setText("从应用进程的环境变量读取凭据。发送前逐项审查安全区域。" if cloud else "在本机读取原件。")

    def _validate(self) -> None:
        settings = DocumentSettings(self.model.currentData(), self.endpoint.text().strip(), self.key.currentData(),
                                    self.timeout.value(), self.retries.value(), self.call_budget.value(),
                                    self.deadline.value(), self.field_label.text().strip(), self.review_label.text().strip())
        try:
            settings.validate()
        except DocumentCloudError as error:
            self.hint.setText(str(error))
            return
        self.settings = settings
        self.accept()


class _CropCanvas(QWidget):
    selected = Signal(object)

    def __init__(self, image: Image.Image) -> None:
        super().__init__()
        self.setMinimumSize(320, 380)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.pixmap = QPixmap()
        with BytesIO() as output:
            image.save(output, "PNG")
            self.pixmap.loadFromData(output.getvalue(), "PNG")
        self.area = QRect()
        self.crop: Box | None = None
        self.masks: list[Box] = []
        self.mask_mode = False
        self.anchor: QPoint | None = None
        self.cursor_point: QPoint | None = None

    def _visual_box(self, box: Box) -> QRect:
        x0, y0, x1, y1 = box
        sx = self.area.width() / self.pixmap.width()
        sy = self.area.height() / self.pixmap.height()
        return QRect(self.area.x() + round(x0 * sx), self.area.y() + round(y0 * sy),
                     round((x1 - x0) * sx), round((y1 - y0) * sy))

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#e8edf4"))
        target = self.pixmap.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        self.area = QRect(QPoint((self.width() - target.width()) // 2,
                                 (self.height() - target.height()) // 2), target)
        painter.drawPixmap(self.area, self.pixmap)
        for mask in self.masks:
            painter.fillRect(self._visual_box(mask), Qt.GlobalColor.white)
        painter.setPen(QPen(QColor("#1859b8"), 2))
        if self.crop:
            painter.drawRect(self._visual_box(self.crop))
        if self.anchor is not None and self.cursor_point is not None:
            painter.drawRect(QRect(self.anchor, self.cursor_point).normalized())

    def mousePressEvent(self, event) -> None:
        point = event.position().toPoint()
        if event.button() == Qt.MouseButton.LeftButton and self.area.contains(point):
            self.anchor = self.cursor_point = point

    def mouseMoveEvent(self, event) -> None:
        if self.anchor is not None:
            self.cursor_point = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event) -> None:
        if self.anchor is None or event.button() != Qt.MouseButton.LeftButton:
            return
        area = QRect(self.anchor, event.position().toPoint()).normalized().intersected(self.area)
        self.anchor = self.cursor_point = None
        if area.width() > 2 and area.height() > 2:
            sx = self.pixmap.width() / self.area.width()
            sy = self.pixmap.height() / self.area.height()
            x, y = area.x() - self.area.x(), area.y() - self.area.y()
            box = (round(x * sx), round(y * sy), round((x + area.width()) * sx), round((y + area.height()) * sy))
            self.selected.emit(box)
        self.update()


class _CropDialog(QDialog):
    def __init__(self, image: Image.Image, parent: QWidget, *, goods=False, offline=False) -> None:
        super().__init__(parent)
        self.setWindowTitle("本地商品识别" if offline else "审查图像外发区域")
        self.resize(900, 640)
        self.image = image
        self.evidence: ApprovedEvidence | None = None
        layout = QVBoxLayout(self)
        scope = "仅框选一行商品，遮盖人名、电话、地址、运单号、条码和二维码。" if goods else "框选清晰的运单号一行。用不透明遮盖去除姓名、电话、地址、隐私码及其他字样。"
        layout.addWidget(QLabel(scope))
        toolbar = QHBoxLayout()
        self.mode = QComboBox()
        self.mode.addItems(["框选保留", "添加遮盖"])
        self.mode.currentIndexChanged.connect(self._set_mode)
        toolbar.addWidget(self.mode)
        clear = QPushButton("清除遮盖")
        clear.clicked.connect(self._clear_masks)
        toolbar.addWidget(clear)
        toolbar.addStretch(1)
        layout.addLayout(toolbar)
        views = QSplitter(Qt.Orientation.Horizontal)
        self.canvas = _CropCanvas(image)
        self.canvas.selected.connect(self._box_selected)
        views.addWidget(self.canvas)
        preview = QWidget()
        right = QVBoxLayout(preview)
        right.addWidget(QLabel("本地识别的裁片" if offline else "实际发送的裁片"))
        self.crop_preview = QLabel("等待框选")
        self.crop_preview.setWordWrap(True)
        self.crop_preview.setMinimumWidth(200)
        self.crop_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        right.addWidget(self.crop_preview, stretch=1)
        views.addWidget(preview)
        layout.addWidget(views, stretch=1)
        self.confirm = QCheckBox("我已确认裁片仅包含一行商品" if goods else "我确认裁片里只有清晰的运单号及其标题")
        layout.addWidget(self.confirm)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText("读取商品" if offline else "加入审查项")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.buttons.accepted.connect(self._approve)
        self.buttons.rejected.connect(self.reject)
        self.confirm.toggled.connect(self._enable_confirm)
        layout.addWidget(self.buttons)
        self.valid_crop = False
        self._enable_confirm()

    def _set_mode(self, value: int) -> None:
        self.canvas.mask_mode = value == 1

    def _clear_masks(self) -> None:
        self.canvas.masks.clear()
        self._refresh_preview()

    def _box_selected(self, box: Box) -> None:
        if self.canvas.mask_mode:
            self.canvas.masks.append(box)
        else:
            self.canvas.crop = box
        self._refresh_preview()

    def _enable_confirm(self) -> None:
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(self.valid_crop and self.confirm.isChecked())

    def _refresh_preview(self) -> None:
        self.confirm.setChecked(False)
        self.valid_crop = False
        self.canvas.update()
        try:
            if self.canvas.crop is None:
                raise DocumentCloudError("等待框选")
            png = masked_tracking_png(self.image, self.canvas.crop, tuple(self.canvas.masks))
            pixmap = QPixmap()
            pixmap.loadFromData(png, "PNG")
            self.crop_preview.setPixmap(pixmap.scaled(330, 200, Qt.AspectRatioMode.KeepAspectRatio,
                                                      Qt.TransformationMode.SmoothTransformation))
            self.valid_crop = True
        except DocumentCloudError as error:
            self.crop_preview.setText(str(error))
        self._enable_confirm()

    def _approve(self) -> None:
        if self.valid_crop and self.canvas.crop is not None:
            self.evidence = approve_tracking_crop(self.image, self.canvas.crop, tuple(self.canvas.masks),
                                                  confirmed=self.confirm.isChecked())
            self.accept()


class DocumentAssistantPage(DocumentWorkspace, QWidget):
    tracking_committed = Signal(str, str)

    def __init__(self, db: HistoryDB, settings_path: Path,
                 scope_ids: Callable[[str], Sequence[str]], sort_scope: Callable[[str, bool], int],
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("documentAssistant")
        self.setAcceptDrops(True)
        self.db = db
        self.host = parent
        self.pasted = []
        self.settings_path = settings_path
        self.scope_ids = scope_ids
        self.sort_scope = sort_scope
        self.settings = load_document_settings(settings_path)
        self.jobs = DocumentAssistant(db, self)
        self.conversation_path = settings_path.parent.parent / "data" / "document_conversations.json"
        self.conversations, self.current_id = load_conversations(self.conversation_path)
        self.sort_owner = ""
        self.rows: dict[str, int] = {}
        self._build()
        for conversation in self.conversations.values():
            self._add_conversation_item(conversation)
        if not self.current_id:
            self.new_conversation()
        else:
            self._select_conversation(self.current_id)
        self.jobs.result_batch.connect(self._receive)
        self.jobs.preview_ready.connect(self._approve_image)
        self.jobs.progress.connect(self._progress)
        self.jobs.finished.connect(self._finished)
        self._refresh_configuration()

    @property
    def conversation(self) -> DocumentConversation:
        return self.conversations[self.current_id]

    @property
    def results(self) -> dict[str, DocumentResult]:
        return self.conversation.results

    @property
    def approved(self) -> dict[str, tuple[DocumentResult, ApprovedEvidence]]:
        return self.conversation.approved

    @property
    def latest(self) -> dict[str, dict]:
        return self.conversation.latest

    @property
    def sorted_count(self) -> int:
        return self.conversation.sorted_count

    def _build(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        navigation = QWidget()
        navigation.setObjectName("conversationNavigation")
        navigation.setFixedWidth(148)
        nav = QVBoxLayout(navigation)
        nav.setContentsMargins(10, 14, 10, 10)
        nav.setSpacing(12)
        new = self._button("＋  新对话", self.new_conversation, "documentNewConversation")
        new.setMinimumHeight(34)
        nav.addWidget(new)
        nav.addWidget(QLabel("最近会话"))
        self.conversation_list = QListWidget()
        self.conversation_list.setObjectName("documentConversations")
        self.conversation_list.setStyleSheet(
            "QListWidget {background: transparent; border: 0;}"
            "QListWidget::item {padding: 7px 8px; border-radius: 5px;}"
            "QListWidget::item:selected {background: #e5eeff; color: #1859b8;}"
        )
        self.conversation_list.currentItemChanged.connect(self._conversation_changed)
        nav.addWidget(self.conversation_list, stretch=1)
        root.addWidget(navigation)

        canvas = QWidget()
        canvas.setObjectName("documentChatCanvas")
        canvas.setStyleSheet("QWidget#documentChatCanvas {background: #ffffff;}")
        chat = QVBoxLayout(canvas)
        chat.setContentsMargins(18, 13, 18, 14)
        chat.setSpacing(8)
        heading = QHBoxLayout()
        self.conversation_title = QLabel()
        self.conversation_title.setTextFormat(Qt.TextFormat.PlainText)
        name = QLabel("文档助手")
        name.setProperty("role", "workspace-title")
        heading.addWidget(name)
        self.conversation_title.setProperty("role", "secondary")
        heading.addWidget(self.conversation_title)
        heading.addStretch()
        self.model_label = QLabel()
        self.model_label.setTextFormat(Qt.TextFormat.PlainText)
        heading.addWidget(self.model_label)
        menu_button = QPushButton("设置")
        menu_button.setAccessibleName("对话选项")
        menu_button.setFixedWidth(72)
        menu = QMenu(menu_button)
        menu.addAction("查看本对话结果", self.show_results)
        menu.addAction("模型与连接", self.open_settings)
        menu.addAction("工作准则", self.show_skill)
        menu_button.setMenu(menu)
        heading.addWidget(menu_button)
        chat.addLayout(heading)
        self.workspace(chat)

        self.chat_history = QTextBrowser()
        self.chat_history.setObjectName("documentChatHistory")
        self.chat_history.setOpenLinks(False)
        self.chat_history.setAcceptDrops(False)
        self.chat_history.viewport().setAcceptDrops(False)
        self.chat_history.anchorClicked.connect(self._chat_action)
        self.chat_history.document().setMaximumBlockCount(80)
        self.chat_history.document().setDocumentMargin(4)
        self.chat_history.setFixedHeight(62)
        self.chat_history.setStyleSheet("QTextBrowser {border: 0; background: #ffffff; font-size: 13px;}")
        chat.addWidget(self.chat_history)
        from .ai_driver import Driver
        from .ai_panel import Composer
        self.tasks=Driver(self)
        self.ai=Composer(self.tasks)
        self.chat_input=self.ai.edit
        self.chat_send=self.ai.send
        chat.addWidget(self.ai)
        root.addWidget(canvas, stretch=1)

        self._build_result_dialog()
        self.scope.currentIndexChanged.connect(self.business_scope.setCurrentIndex)

    def _build_result_dialog(self) -> None:
        self.result_dialog = QDialog(self)
        self.result_dialog.setWindowTitle("本对话的文档结果")
        self.result_dialog.resize(940,550)
        root = QVBoxLayout(self.result_dialog)
        actions = QHBoxLayout()
        self.scope = QComboBox()
        self.scope.addItem("工作台已勾选", "checked")
        self.scope.addItem("所有待处理未打印", "pending")
        self.scope.addItem("工作台当前页", "current")
        actions.addWidget(self.scope)
        self.scan_button = self._button("识别面单", self.scan_scope, "docScan")
        actions.addWidget(self.scan_button)
        actions.addWidget(self._button("单张快补", self.quick_scan, "docQuick"))
        actions.addStretch()
        self.sort_button = self._button("应用当前排序", self.sort, "docSort")
        actions.addWidget(self.sort_button)
        self.undo = self._button("撤销排序", lambda: self.sort(undo=True), "docUndoSort")
        self.undo.setEnabled(False)
        actions.addWidget(self.undo)
        self.cancel = self._button("停止任务", self.stop, "docCancel")
        self.cancel.setEnabled(False)
        actions.addWidget(self.cancel)
        root.addLayout(actions)

        status = QHBoxLayout()
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        status.addWidget(self.summary, stretch=1)
        self.review = self._button("审查选中页…", self.review_selected, "docReview")
        self.send = self._button("读取审查项", self.send_approved, "docReadApproved")
        status.addWidget(self.review)
        status.addWidget(self.send)
        root.addLayout(status)

        splitter = QSplitter(Qt.Orientation.Vertical)
        self.table = QTableWidget(0, 6)
        self.table.setObjectName("documentResults")
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        for col in range(5):
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        for col, width in enumerate((170, 145, 145, 97, 77)):
            self.table.setColumnWidth(col, width)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._show_selected)
        splitter.addWidget(self.table)
        self.text = QPlainTextEdit()
        self.text.setObjectName("documentOriginalText")
        self.text.setReadOnly(True)
        self.text.setPlaceholderText("选中结果查看本地原文。")
        splitter.addWidget(self.text)
        splitter.setSizes([350, 230])
        root.addWidget(splitter, stretch=1)
        self.status = TaskStatus(self.progress_note)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self.status)

    def _add_conversation_item(self, conversation: DocumentConversation) -> None:
        item = QListWidgetItem(conversation.title)
        item.setData(Qt.ItemDataRole.UserRole, conversation.key)
        self.conversation_list.addItem(item)

    def new_conversation(self) -> None:
        conversation = DocumentConversation()
        self.conversations[conversation.key] = conversation
        self._add_conversation_item(conversation)
        self._select_conversation(conversation.key)
        (self.issues if self._pending_count else self.import_button).setFocus()

    def _select_conversation(self, key: str) -> None:
        for index in range(self.conversation_list.count()):
            item = self.conversation_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == key:
                if self.conversation_list.currentItem() is item:
                    self._conversation_changed(item)
                else:
                    self.conversation_list.setCurrentItem(item)
                return

    def _conversation_changed(self, current, _previous=None) -> None:
        if current is None:
            return
        if self.current_id in self.conversations:
            self.conversation.scope = self.scope.currentData()
            result = self.selected_result()
            self.conversation.selected_key = result.key if result else ""
        self.current_id = current.data(Qt.ItemDataRole.UserRole)
        chat = self.conversation
        self.conversation_title.setText(chat.title)
        self.scope.setCurrentIndex(self.scope.findData(chat.scope))
        self.refresh_context()
        self.undo.setEnabled(self.sort_owner == chat.key)
        self.chat_input.clear()
        self.status.clear()
        self.chat_history.clear()
        self.tasks.refresh()
        if chat.turns:
            for turn in chat.turns:
                self._paint_turn(turn)
        else:
            self._paint_turn(ConversationTurn(GREETING))
        self.overview.clear()
        self.text.clear()
        self.table.setRowCount(0)
        self.rows.clear()
        previous_key = chat.selected_key
        self._paint_results(tuple(chat.results.values()))
        if previous_key in self.rows:
            self.table.selectRow(self.rows[previous_key])
            self.overview.setCurrentItem(self.overview.topLevelItem(self.rows[previous_key]))
        self._save_conversations()
        if chat.steps and not chat.waiting:
            self._advance_agent()

    def _save_conversations(self) -> None:
        try:
            save_conversations(self.conversation_path, self.conversations, self.current_id)
        except OSError:
            self.status.setText("未能保存对话记录。")

    def show_results(self) -> None:
        self.result_dialog.resize(min(960,self.window().width()),max(440,min(620,self.window().height()-40)))
        self.result_dialog.open()

    @staticmethod
    def _button(text: str, action: Callable, name: str = "") -> QPushButton:
        button = QPushButton(text)
        if name:
            button.setObjectName(name)
        button.clicked.connect(action)
        return button

    @staticmethod
    def dropped_paths(event) -> list[Path]:
        return [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]

    def dragEnterEvent(self, event) -> None:
        if self.dropped_paths(event) or event.mimeData().hasText():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        paths = self.dropped_paths(event)
        if paths:
            self.import_documents(paths)
            event.acceptProposedAction()
        elif event.mimeData().hasText():
            self.read_text(event.mimeData().text())
            event.acceptProposedAction()
        else:
            event.ignore()

    def choose_files(self) -> bool:
        patterns = " ".join(f"*{suffix}" for suffix in sorted(DOCUMENT_TYPES))
        patterns += " *.xlsx"
        paths, _ = QFileDialog.getOpenFileNames(self, "在本地导入文档", "", f"支持的文档 ({patterns});;所有文件 (*.*)")
        return self.import_documents([Path(path) for path in paths]) if paths else False

    def import_documents(self, paths: Sequence[Path]) -> bool:
        tables=[p for p in paths if Path(p).suffix.lower() in (".xlsx",".csv")]
        if tables:
            self.tasks.attach(tables)
            paths=[p for p in paths if Path(p).suffix.lower()!=".xlsx"]
            if not paths:
                return True
        accepted = self.jobs.import_files(paths, self.settings, owner=self.current_id)
        self._started(accepted, "正在本地读取文档…")
        return accepted

    def scan_scope(self) -> bool:
        pages = self.db.pending_document_pages(self.scope_ids(self.scope.currentData()))
        if not pages:
            self.status.setText("当前范围没有可识别的未打印面单。")
            return False
        accepted = self.jobs.scan(pages, self.settings, owner=self.current_id)
        self._started(accepted, "已安排本地面单识别…")
        return accepted

    def quick_scan(self) -> bool:
        result = self.selected_result()
        ids = [result.page.page_id] if result and result.page else self.scope_ids("current")
        pages = self.db.pending_document_pages(ids)
        if not pages:
            self.status.setText("请在工作台或结果表选中一张未打印面单。")
            return False
        accepted = self.jobs.scan(pages, self.settings, quick=True, owner=self.current_id)
        self._started(accepted, "已安排单张快补…")
        return accepted

    def sort(self, *, undo: bool = False) -> int:
        if undo and self.sort_owner != self.current_id:
            self.status.setText("本对话没有可撤销的排序。")
            return -1
        count = self.sort_scope(self.scope.currentData(), undo)
        if count < 0:
            self.status.setText("排序范围或顺序已变化，请重新选择。")
            return count
        self.conversation.sorted_count = count
        if undo or count > 0:
            self.sort_owner = "" if undo else self.current_id
        self.undo.setEnabled(self.sort_owner == self.current_id)
        self._show_summary()
        self.status.setText(f"已{'恢复' if undo else '调整'} {count} 张未打印面单的顺序。")
        return count

    def stop(self, *, all_conversations: bool = False) -> None:
        if all_conversations:
            for conversation in self.conversations.values():
                conversation.steps.clear()
        else:
            self.conversation.steps.clear()
        self.jobs.cancel(None if all_conversations else self.current_id)
        self.status.setText("已请求停止。")

    def open_settings(self) -> None:
        dialog = _ConnectionDialog(self.settings, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            save_document_settings(self.settings_path, dialog.settings)
        except (OSError, DocumentCloudError):
            self.status.setText("无法保存文档助手设置。")
            return
        if self.settings != dialog.settings:
            for conversation in self.conversations.values():
                conversation.approved.clear()
        self.settings = dialog.settings
        self._refresh_configuration()
        self.status.setText("已保存模型与连接设置。")

    def _refresh_configuration(self) -> None:
        model = self.settings.model
        key_configured = bool(os.environ.get(self.settings.key_source, "").strip())
        self.model_label.setText("本地读取　离线可用" if model == "local" else f"{model} · {'已配置凭据' if key_configured else '缺少凭据'}")
        self.table.setHorizontalHeaderLabels([
            "来源／页", f"原文{self.settings.field_label}", f"核定{self.settings.field_label}", "依据", "状态", "说明",
        ])
        for key, result in self.results.items():
            self.table.item(self.rows[key], 4).setText(self._state_label(result.state))
        self._show_selected()

    def show_skill(self) -> None:
        try:
            skill = get_resource_path(SKILL_RESOURCE).read_text(encoding="utf-8")
        except OSError:
            self.status.setText("无法读取随包的工作准则。")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("文档助手工作准则")
        dialog.resize(680, 420)
        lay = QVBoxLayout(dialog)
        body = QPlainTextEdit()
        body.setReadOnly(True)
        body.setPlainText(skill.split("---", 2)[-1].strip())
        lay.addWidget(body)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        lay.addWidget(buttons)
        dialog.exec()

    def selected_result(self) -> DocumentResult | None:
        row = self.table.currentRow()
        item = self.table.item(row, 0) if row >= 0 else None
        return self.results.get(item.data(Qt.ItemDataRole.UserRole)) if item else None

    def _show_selected(self) -> None:
        result = self.selected_result()
        text = result.local.text if result else ""
        if text != self.text.toPlainText():
            self.text.setPlainText(text)
        self.review.setEnabled(bool(result and result.original and self.settings.model in MODELS
                                    and result.state not in ("stale", "error")))
        self.send.setEnabled(bool(self.approved and self.settings.model in MODELS))
        self.send.setText(f"读取审查项（{len(self.approved)}）" if self.approved else "读取审查项")

    def review_selected(self) -> None:
        result = self.selected_result()
        spec = MODELS.get(self.settings.model)
        if not result or not result.original or spec is None or result.state in ("stale", "error"):
            self.status.setText("请选中有可审查证据的结果。")
            return
        if spec.evidence == "image":
            self._started(self.jobs.preview(result, self.settings), "正在本机生成预览…")
            return
        self.text.setFocus()
        selected = self.text.textCursor().selectedText()
        if not selected or not any(selected == line or selected == line.strip() for line in result.local.text.splitlines()):
            self.status.setText("请在本地原文中选中只含一个单号的整行。")
            return
        try:
            evidence = approve_tracking_text(selected, confirmed=True)
        except DocumentCloudError as error:
            self.status.setText(str(error))
            return
        confirm = QMessageBox(self)
        confirm.setIcon(QMessageBox.Icon.Question)
        confirm.setWindowTitle("审查原文外发区域")
        confirm.setTextFormat(Qt.TextFormat.PlainText)
        confirm.setText("确认所选原文只含运单号或其标题，且没有姓名、电话、地址或隐私码。")
        confirm.setInformativeText(selected)
        confirm.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        confirm.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if confirm.exec() == QMessageBox.StandardButton.Ok:
            self._stage(result, evidence)

    def _approve_image(self, result: DocumentResult, image: Image.Image | None, error: str) -> None:
        if result.conversation_id and result.conversation_id != self.current_id:
            self._chat_message("预览已更新。返回本对话并打开结果，可重新审查。", owner=result.conversation_id)
            return
        if image is None:
            self.status.setText(error)
            return
        dialog = _CropDialog(image, self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.evidence is not None:
            self._stage(result, dialog.evidence)

    def _stage(self, result: DocumentResult, evidence: ApprovedEvidence) -> None:
        spec = MODELS.get(self.settings.model)
        if (self.results.get(result.key) != result or spec is None or spec.evidence != evidence.kind
                or result.page and not self.db.document_page_matches(result.page)):
            self.status.setText("该页结果已变化，请重新审查。")
            return
        self.approved[result.key] = (result, evidence)
        self._show_selected()
        self.status.setText("已加入审查项。点击读取后才会发送所选区域。")

    def send_approved(self) -> bool:
        if not self.approved:
            self.status.setText("请先审查选中页的证据区域。")
            return False
        if not os.environ.get(self.settings.key_source, "").strip():
            self.status.setText("未配置模型凭据，审查项保留在本机。")
            return False
        requests = tuple(self.approved.values())
        accepted = self.jobs.read_approved(requests, self.settings, quick=len(requests) == 1, owner=self.current_id)
        self._started(accepted, "正在读取已审查区域…")
        if accepted:
            self.approved.clear()
            self._show_selected()
        return accepted

    def _chat_message(self, message: str, *, operator: bool = False, owner: str = "",
                      action: str = "", retain: bool = True) -> None:
        owner = owner or self.current_id
        conversation = self.conversations[owner]
        turn = ConversationTurn(message, operator, action, retain)
        conversation.turns.append(turn)
        del conversation.turns[:-80]
        if owner == self.current_id:
            self.chat_history.show()
            self._paint_turn(turn)
        self._save_conversations()

    def _paint_turn(self, turn: ConversationTurn) -> None:
        cursor = self.chat_history.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        block = QTextBlockFormat()
        block.setAlignment(Qt.AlignmentFlag.AlignRight if turn.operator else Qt.AlignmentFlag.AlignLeft)
        block.setBottomMargin(11)
        if not self.chat_history.document().isEmpty():
            cursor.insertBlock(block)
        else:
            cursor.setBlockFormat(block)
        text_format = QTextCharFormat()
        text_format.setForeground(QColor("#1859b8" if turn.operator else "#1d2d44"))
        if turn.operator:
            text_format.setBackground(QColor("#edf3ff"))
        cursor.insertText(turn.text, text_format)
        if turn.action == "results":
            link = QTextCharFormat()
            link.setAnchor(True)
            link.setAnchorHref("results")
            link.setForeground(QColor("#1859b8"))
            cursor.insertText("  查看结果", link)
        self.chat_history.setTextCursor(cursor)
        self.chat_history.ensureCursorVisible()

    def _chat_action(self, action) -> None:
        if action.toString() == "results":
            self.show_results()

    def _submit_chat(self) -> None:
        message = self.chat_input.text().strip()
        if not message:
            return
        self.chat_input.clear()
        steps = plan_document_request(message)
        if not steps:
            if not self.business_task(message):
                if "发货" in message or "发了" in message or "销量" in message:
                    self._chat_message("未执行。仅能核实本机当前库今日已发登记，其他日期、外部仓库及销售额无法核实。")
                else:
                    self._chat_message("未执行。可查今日发货、核对异常、补表预览或按批试排。")
            return
        chat = self.conversation
        if chat.title == "新对话" and steps[0].operation not in ("help", "summary", "results"):
            chat.title = steps[0].label
            self.conversation_title.setText(chat.title)
            self.conversation_list.currentItem().setText(chat.title)
        self._chat_message("，然后".join(step.label for step in steps), operator=True)
        if chat.waiting:
            if len(steps) == 1 and steps[0].operation == "cancel":
                self.stop()
                self._chat_message(self.status.text())
            elif len(steps) == 1 and steps[0].operation == "quick":
                self.quick_scan()
                self._chat_message(self.status.text())
            else:
                self._chat_message("本对话仍有任务进行中。")
            return
        chat.steps = list(steps)
        self._advance_agent()

    def _advance_agent(self) -> None:
        chat = self.conversation
        while chat.steps and not chat.waiting:
            step = chat.steps.pop(0)
            self.status.clear()
            if step.scope:
                self.scope.setCurrentIndex(self.scope.findData(step.scope))
            operation = step.operation
            if operation == "help":
                self._chat_message("可导入文档、识别勾选或待打印面单、核对已审查区域、调整顺序和查看摘要。")
            elif operation == "summary":
                self._chat_message(self.short_summary())
            elif operation == "results":
                self._chat_message("本对话的原文、单号和审查入口。", action="results")
                self.show_results()
            elif operation == "reviewed_result":
                result = self.selected_result()
                if result and result.admitted_read and (result.page is None or self.db.document_page_matches(result.page)):
                    self._chat_message(f"{self.settings.field_label}读数 {result.reading or '留空'} · {self._state_label(result.state)}",
                                       retain=False)
                else:
                    self._chat_message("选中页还没有可用的审查读数。", action="results")
            elif operation == "review":
                self.show_results()
                self._chat_message("在本对话的结果中选择证据并确认裁片或单号原文。", action="results")
                chat.steps.clear()
            elif operation in ("import", "scan", "quick", "read_approved"):
                name, start = {
                    "import": ("导入文档", self.choose_files), "scan": ("识别未打印面单", self.scan_scope),
                    "quick": ("单张快补", self.quick_scan), "read_approved": ("读取已审查区域", self.send_approved),
                }[operation]
                if start():
                    chat.waiting = name
                else:
                    chat.steps.clear()
            elif operation in ("sort", "undo"):
                if self.sort(undo=operation == "undo") < 0:
                    chat.steps.clear()
            elif operation == "cancel":
                self.stop()
            if self.status.text():
                self._chat_message(self.status.text())

    def _started(self, accepted: bool, hint: str) -> None:
        self.stop_button.setVisible(self.jobs.busy)
        self.status.setText(hint if accepted else "该任务通道正在处理，请稍后重试。")
        self.cancel.setEnabled(self.jobs.busy)

    def _state_label(self, state: str) -> str:
        return {"match": "相符", "read": "已读", "empty": "留空", "conflict": "冲突",
                "stale": "已过期", "error": "失败", "review": self.settings.review_label}.get(state, state)

    def _paint_results(self, outcomes: Sequence[DocumentResult]) -> None:
        self.table.setUpdatesEnabled(False)
        try:
            for result in outcomes:
                row = self.rows.get(result.key)
                if row is None:
                    row = self.table.rowCount()
                    self.table.insertRow(row)
                    self.rows[result.key] = row
                    self.overview.addTopLevelItem(QTreeWidgetItem())
                overview = self.overview.topLevelItem(row)
                for j, value in enumerate(("排单面单" if result.page else "独立文件", result.source_label, result.reading or "—", result.method, self._state_label(result.state))):
                    overview.setText(j, value)
                    overview.setToolTip(j, value + ("　"+result.note if j==4 else ""))
                fields = (result.source_label, result.reading, result.checked, result.method,
                          self._state_label(result.state), result.note)
                for column, value in enumerate(fields):
                    item = QTableWidgetItem(value)
                    if column == 0:
                        item.setData(Qt.ItemDataRole.UserRole, result.key)
                        item.setToolTip(value)
                    self.table.setItem(row, column, item)
        finally:
            self.table.setUpdatesEnabled(True)
        if self.table.currentRow() < 0 and self.table.rowCount():
            self.table.selectRow(0)
        self._show_summary()
        self._show_selected()

    def _receive(self, outcomes: Sequence[DocumentResult]) -> None:
        visible = []
        for result in outcomes:
            owner = result.conversation_id or self.current_id
            chat = self.conversations.get(owner)
            if chat is not None:
                chat.results[result.key] = result
                chat.approved.pop(result.key, None)
                if owner == self.current_id:
                    visible.append(result)
            if result.page and result.version_applied:
                self.tracking_committed.emit(result.page.page_id, result.version_applied)
        if visible:
            self._paint_results(visible)

    def _progress(self, operation: str, done: int, total: int, owner: str) -> None:
        if operation != "本地预览" and total and owner in ("", self.current_id):
            self.status.setText(f"{operation} · {done}/{total}")

    def _show_summary(self) -> None:
        read = sum(result.read for result in self.results.values())
        conflicts = sum(result.state == "conflict" for result in self.results.values())
        review = sum(result.state in {"empty", "review", "conflict", "stale", "error"} for result in self.results.values())
        self.update_work(read, review)
        self.summary.setText(f"已读 {read}    留空 {len(self.results) - read}    "
                             f"冲突 {conflicts}    待核 {review}    排序 {self.sorted_count}")

    def _finished(self, operation: str, counts: dict) -> None:
        self.cancel.setEnabled(self.jobs.busy)
        self.stop_button.setVisible(self.jobs.busy)
        if operation == "本地预览":
            return
        owner = counts.get("conversation") or self.current_id
        chat = self.conversations.get(owner)
        if chat is None:
            return
        chat.latest[operation] = counts
        status = "已取消" if counts.get("cancelled") else "已到任务时限" if counts.get("timed_out") else "已完成"
        message = f"{operation} · {status} · {counts.get('done', 0)}/{counts['total']}"
        if counts.get("done"):
            message += f" · 已读 {counts.get('read', 0)} · 待核 {counts.get('review', 0)}"
        self._chat_message(message, owner=owner, action="results" if chat.results else "")
        if chat.waiting == operation:
            chat.waiting = ""
            if counts.get("cancelled") or counts.get("timed_out"):
                chat.steps.clear()
        if owner == self.current_id:
            self._show_summary()
            self.status.setText(message)
            self._advance_agent()
