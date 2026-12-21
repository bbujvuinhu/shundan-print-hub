"""Two source tabs, one bounded command flow and a persistent local picking queue."""
from dataclasses import replace
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QVBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QHBoxLayout, QWidget, QComboBox
from .. import __version__, picking as pick, ai_queue, ai_word, picking_command as command
from .ai_panel import label, row, fade, BLUE, GREEN, AMBER, MUTED
from .ai_tables import Tabs
from .picking_forms import FileSheet, Preview, action, CSS


class PickingDesk(QDialog):
    def __init__(self, host, mode):
        super().__init__(host)
        self.host = host
        self.setWindowTitle(f"顺单 v{__version__}   /   合并拣货")
        self.setStyleSheet(CSS)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(host.size())
        self.setMinimumSize(935, 500)
        self.book = None
        self.finished.connect(lambda *_: self.book.db.close())
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 14, 22, 14)
        root.setSpacing(9)
        top = row(root)
        top.addWidget(label("合并拣货", 22, weight=700))
        top.addSpacing(12)
        self.source = QComboBox()
        self.source.addItems([pick.DEMO, pick.COPY])
        self.source.setCurrentText(mode)
        top.addWidget(self.source)
        self.add = action(top, "选本地副本", self.choose_copy)
        self.table = action(top, "选优先表", self.choose_table)
        top.addStretch()
        self.reset = action(top, "重置演练", self.reset_request)
        self.back = action(top, "返回首页", self.reject)
        self.context = label("", 13, MUTED)
        root.addWidget(self.context)
        compose = row(root)
        self.edit = QLineEdit()
        self.edit.setMaxLength(256)
        self.edit.setPlaceholderText("直接输入，例如「合并所选批次，同款放一起，再出 Word」")
        self.edit.setMinimumHeight(24)
        self.edit.returnPressed.connect(self.enter)
        compose.addWidget(self.edit, 1)
        self.example = action(compose, "填入示例", self.fill)
        self.run = action(compose, "执行", self.enter, True)
        self.choice = QWidget()
        self.options = QHBoxLayout(self.choice)
        self.options.setContentsMargins(0, 0, 0, 0)
        self.question = label("", 14, AMBER, 600)
        self.options.addWidget(self.question, 1)
        self.opt1 = action(self.options, "", lambda:self.answer(0), True)
        self.opt2 = action(self.options, "", lambda:self.answer(1))
        root.addWidget(self.choice)
        self.choice.hide()
        status = row(root)
        self.title = label("", 15, BLUE, 600)
        status.addWidget(self.title, 1)
        self.locate = action(status, "定位异常", self.issues)
        self.queue = action(status, "看当前队列", self.current)
        body = row(root)
        root.setStretchFactor(body, 1)
        left = QVBoxLayout()
        left.setSpacing(6)
        left.addWidget(label("参与批次", 13, weight=600))
        self.waves = QListWidget()
        self.waves.setFixedWidth(153)
        self.waves.setMinimumHeight(68)
        left.addWidget(self.waves, 1)
        self.all = action(left, "全选", self.select_all)
        body.addLayout(left)
        body.addSpacing(6)
        self.tabs = Tabs(False)
        self.tabs.show()
        body.addWidget(self.tabs, 1)
        self.blank = label("选择一份本地装箱表或面单副本开始。不会读取其他版本的库。", 16, MUTED)
        self.blank.setAlignment(Qt.AlignmentFlag.AlignCenter)
        body.addWidget(self.blank, 1)
        self.message = label("", 13, MUTED)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.message)
        bottom = row(root)
        self.undo = action(bottom, "撤销调序", self.restore)
        self.proof = action(bottom, "打印预览", self.preview)
        self.word = action(bottom, "生成 Word", self.publish)
        self.open_file = action(bottom, "打开报告", self.open_word)
        bottom.addStretch()
        self.tryout = action(bottom, "合并预览", lambda: self.submit("合并所选批次，同款聚合"))
        self.commit = action(bottom, "确认调序", self.apply, True)
        self.load_mode(mode)
        self.source.currentTextChanged.connect(self.load_mode)
        self.waves.itemChanged.connect(self.scope_changed)

    def safe(self, fn):
        try:
            fn()
        except pick.TaskError as exc:
            self.tell(str(exc), AMBER)
        except Exception:
            self.tell("未完成，请检查拣货库、D 盘空间或表格格式。", AMBER)

    def tell(self, text, color=MUTED):
        self.message.setText(text)
        self.message.setToolTip(text)
        self.message.setStyleSheet(f"font:14px 'Microsoft YaHei UI';color:{color};")

    def load_mode(self, mode):
        if self.book:
            self.book.db.close()
        self.book = pick.Ledger(self.host.base_dir, mode)
        self.reset.setVisible(mode == pick.DEMO)
        self.last_table = None
        self.relist()
        if mode == pick.DEMO:
            self.tell("练习提示　核对 4104 的缺失商品和 4205 的重复明细。")
        else:
            self.tell("只用你明确选入的本地副本。换批前先核对店铺、规格、件数。")

    def relist(self):
        self.waves.blockSignals(True)
        self.waves.clear()
        for wave in self.book.waves:
            item = QListWidgetItem(wave)
            item.setToolTip(wave)
            item.setCheckState(Qt.CheckState.Checked)
            self.waves.addItem(item)
        self.waves.blockSignals(False)
        self.current()

    def selected(self):
        return tuple(self.waves.item(i).text() for i in range(self.waves.count())
                     if self.waves.item(i).checkState() == Qt.CheckState.Checked)

    def set_scope(self, names):
        self.waves.blockSignals(True)
        for i in range(self.waves.count()):
            item = self.waves.item(i)
            item.setCheckState(Qt.CheckState.Checked if item.text() in names else Qt.CheckState.Unchecked)
        self.waves.blockSignals(False)

    def select_all(self):
        self.set_scope(self.book.waves)
        self.scope_changed()

    def scope_changed(self):
        callback = self.wait_scope
        self.current()
        if callback:
            self.wait_scope = callback
            self.ask("范围已变，继续原指令？", ("按勾选继续", callback), ("取消", self.current))

    def invalidate(self):
        self.wait_scope = None
        self.intent = self.result = self.snapshot = self.file = None
        self.applied = False
        self.choice.hide()
        self.proof.setEnabled(False)
        self.word.setEnabled(False)
        self.word.setText("生成 Word")
        self.open_file.hide()
        self.commit.setEnabled(False)
        self.commit.setText("确认调序")
        self.undo.setEnabled(bool(self.book.state.get("undo")))
        self.mapping = []

    def load_tables(self, tables):
        show = any(t[2] for t in tables)
        self.tabs.setVisible(show)
        self.blank.setVisible(not show)
        self.tabs.load(tables)
        self.tabs.setCurrentIndex(0)
        self.locate.setEnabled(bool(self.problems))
        priorities = self.book.state.get("priority", {})
        rank = " → ".join(f"{k}({v})" for k,v in sorted(priorities.items(), key=lambda p:p[1]))
        self.context.setText(self.book.mode + "　·　仅调整此拣货队列，单批队列不变　·　" +
                             ("优先表  " + rank[:52] if rank else "无优先表，按同款聚合"))
        self.context.setToolTip(rank)
        self.tryout.setEnabled(bool(self.selected()))

    def current(self):
        self.invalidate()
        scope = set(self.selected())
        rows = []
        self.problems = []
        for r, why, src in self.book.check():
            if (r.wave or "未分批") not in scope:
                continue
            if why:
                self.problems.append((r, why))
            else:
                self.mapping.append(r)
                rows.append((len(rows)+1, r.wave, r.shop, r.tail, r.sku, r.label, r.qty, src))
        self.title.setText(f"拣货副本 · 无打印授权　{pick.tally(rows, self.problems)}")
        self.load_tables((ai_queue.table("当前顺序", ("序号","原批","店铺","尾号","货号","商品与规格","件数","来源"),
                                         rows,(750,1000,1200,1000,970,2300,800,1480)),
                          ai_queue.table("隔离明细", ("原批","尾号","来源","原因"),
                                         [(pick.clean(r.wave),r.tail,r.origin,why) for r,why in self.problems],
                                         (1300,1200,2800,4200))))
        self.tell("勾选批次后输入指令，或点「合并预览」。只有点击确认才会改变拣货顺序。")

    def fill(self):
        self.edit.setText(pick.EXAMPLE if len(self.selected()) == 2 and self.book.state.get("priority")
                          else "合并选中批次，同款放一起，再生成 Word 报告")
        self.edit.setFocus()
        self.edit.selectAll()

    def enter(self):
        text = self.edit.text().strip()
        if text:
            self.submit(text)

    def submit(self, text):
        self.safe(lambda: self.execute(text))

    def execute(self, text):
        if self.choice.isVisible() and text.strip() in ("按勾选继续", "按优先表继续", "按自然顺序", "选表并继续", "取消"):
            for index, widget in enumerate((self.opt1, self.opt2)):
                if widget.text() == text.strip():
                    self.edit.clear()
                    self.answer(index)
                    return
        intent = command.parse(text)
        self.edit.clear()
        self.choice.hide()
        self.wait_scope = None
        if intent.action == "plan":
            self.current()
            self.prepare(intent)
        elif intent.action == "apply":
            if intent.word and self.intent:
                self.intent = replace(self.intent, word=True)
                self.commit.setText("确认调序并生成 Word")
            self.tell("请核对下方预览，点击「确认调序」继续。" if self.commit.isEnabled() else "请先按当前范围生成合并预览。", AMBER)
        else:
            {"word":self.publish, "preview":self.preview, "undo":self.restore,
             "issues":self.issues}[intent.action]()

    def ask(self, question, first, second):
        self.callbacks = (first[1], second[1])
        self.question.setText(question)
        self.opt1.setText(first[0])
        self.opt2.setText(second[0])
        self.choice.show()

    def answer(self, index):
        self.choice.hide()
        self.wait_scope = None
        self.safe(self.callbacks[index])

    def prepare(self, intent):
        if intent.all_waves:
            self.set_scope(self.book.waves)
        if intent.names:
            if not set(intent.names) <= set(self.book.waves):
                raise pick.TaskError("未找到指定班次，请核对勾选范围。")
            self.set_scope(intent.names)
        if not self.selected() or intent.count and len(self.selected()) != intent.count:
            self.wait_scope = lambda: self.prepare(replace(intent, count=0))
            self.ask(f"当前勾选 {len(self.selected())} 批。请调整勾选或确认范围。", ("按勾选继续", self.wait_scope),
                     ("取消", self.current))
            return
        if intent.clarify or intent.table and not self.book.state.get("priority"):
            natural = lambda:self.prepare(replace(intent, table=False, clarify=False))
            if intent.clarify and self.book.state.get("priority"):
                self.ask("优先级与自然顺序可能不同，请选一种。", ("按优先表继续", lambda:self.prepare(replace(intent, clarify=False))),
                         ("按自然顺序", natural))
            else:
                self.ask("本库还没有优先表。", ("选表并继续", lambda:self.choose_table(replace(intent, clarify=False))),
                         ("按自然顺序", natural))
            return
        by_table = intent.table if intent.table is not None else (
            self.last_table if self.last_table is not None else bool(self.book.state.get("priority")))
        self.invalidate()
        self.result = plan = self.book.plan(self.selected(), by_table)
        self.last_table = by_table
        self.intent = intent
        self.render_result()
        if not plan.before:
            self.tell("此范围没有可拣货的包裹，请检查隔离明细。", AMBER)
        elif intent.only:
            if intent.word:
                self.publish()
            if intent.preview:
                self.preview()

    def render_result(self):
        plan = self.result
        self.snapshot = s = self.book.report(plan, self.applied)
        self.mapping = list(plan.after)
        self.problems = list(plan.issues)
        self.load_tables(s.tables)
        self.title.setText(s.tables[0][0]+"　·　"+s.headline)
        self.commit.setEnabled(not self.applied and bool(plan.before))
        self.commit.setText("确认调序并生成 Word" if self.intent.word and not self.intent.only else "确认调序")
        self.proof.setEnabled(bool(plan.before))
        self.word.setEnabled(bool(plan.before))
        self.undo.setEnabled(bool(self.book.state.get("undo")))
        self.word.setText("生成 Word" if self.applied else "导出预览 Word")
        if self.applied:
            self.tell(f"已核对持久顺序，移动 {plan.changes} 包。原批次保留，可撤销。", GREEN)
        else:
            self.tell(f"预计移动 {plan.changes} 包。"+s.notes[1]+" 确认前不会改动队列。")

    def apply(self):
        self.safe(self._apply)

    def _apply(self):
        if not self.result or self.applied or self.result.waves != self.selected():
            raise pick.TaskError("请按当前范围重新预览。")
        self.book.commit(self.result)
        self.applied = True
        self.file = None
        self.open_file.hide()
        self.render_result()
        fade(self.tabs, self.host._prefs.get("reduce_motion") or len(self.mapping)>250)
        if self.intent.word and not self.intent.only:
            self.publish()
        if self.intent.preview:
            self.preview()

    def restore(self):
        def undo():
            self.book.undo()
            self.current()
            self.tell("已撤销上次调序，后到包裹保留。旧报告仍记录当时的顺序。", GREEN)
        self.safe(undo)

    def publish(self):
        if not self.snapshot or not self.mapping:
            self.tell("请先生成合并预览，再按同一范围输出 Word。", AMBER)
            return
        if not self.file:
            try:
                self.file = ai_word.publish(self.book.base, self.snapshot, (), lambda:None, lambda _:None)
            except Exception:
                self.word.setText("仅重试报告")
                self.tell(("已调序，" if self.applied else "未调序，")+"Word 未生成。检查目录权限和空间后仅重试报告。", AMBER)
                return
        self.open_file.show()
        self.word.setText("查看保存位置")
        self.tell(("已调序" if self.applied else "预览未调序")+" · Word 已回读核对　"+str(self.file), GREEN)

    def open_word(self):
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtCore import QUrl
        if self.file and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.file))):
            self.tell("请用兼容 DOCX 的应用打开　"+str(self.file), AMBER)

    def preview(self):
        if not self.snapshot or not self.mapping:
            self.tell("先合并预览，再打开对应范围的打印预览。", AMBER)
            return
        self.popup = Preview(self, self.snapshot)
        self.popup.open()

    def issues(self):
        if not self.problems:
            self.tell("当前范围没有隔离记录。")
            return
        self.tabs.setCurrentIndex(self.tabs.count()-1)
        view = self.tabs.currentWidget()
        view.selectRow(0)
        view.scrollToTop()
        r, why = self.problems[0]
        self.tell(f"已定位首个异常　{pick.clean(r.wave)} · 尾号 {r.tail} · {r.origin} · {why}。隔离行不计入拣货。", AMBER)

    def changed(self, info):
        self.current()
        self.tell(info+"，请按最新证据预览。", GREEN)

    def choose_copy(self):
        self.source.setCurrentText(pick.COPY)
        self.popup = dialog = FileSheet(self)
        def done():
            self.relist()
            self.tell(dialog.info, GREEN)
        dialog.accepted.connect(done)
        dialog.open()

    def choose_table(self, intent=None):
        self.popup = dialog = FileSheet(self, True)
        def done():
            self.last_table = True
            self.changed(dialog.info)
            if intent:
                self.safe(lambda:self.prepare(intent))
        dialog.accepted.connect(done)
        dialog.open()

    def reset_request(self):
        def reset():
            self.book.reset_demo()
            self.last_table = None
            self.relist()
            self.tell("已重置合成演练。自选副本、单批队列与旧报告保留。", GREEN)
        self.ask("重置合成演练的队列和优先表？", ("确认重置", reset), ("保留", lambda:None))
