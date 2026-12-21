"""User-initiated local rule management. Only normalized match columns are persisted."""
from PySide6.QtWidgets import QDialog,QComboBox,QLineEdit,QPlainTextEdit,QVBoxLayout
from ..ai_sort import compile_rule
from ..ai_tasks import TaskError
from ..dispatch import dump
from .ai_panel import button, label, row, AMBER


class RuleEditor(QDialog):
    def __init__(self,driver,rule=None,arg="",proposal=None):
        super().__init__(driver.host)
        self.driver=driver
        self.desk=driver.host.shipping
        self.setWindowTitle("我的排序规则")
        self.resize(696,476)
        self.setStyleSheet("QDialog{background:white} QPlainTextEdit{font:14px 'Microsoft YaHei UI';color:#173555;padding:8px;border:1px solid #d1deed;}")
        layout=QVBoxLayout(self)
        layout.setContentsMargins(22,18,22,18)
        layout.setSpacing(10)
        layout.addWidget(label("按表排序规则",19,weight=600))
        self.rules=self.desk.settings("ai_sort")
        top=row(layout)
        self.pick=QComboBox()
        self.pick.addItem("本次草稿")
        self.pick.addItems(sorted(self.rules))
        self.pick.currentTextChanged.connect(self.select)
        top.addWidget(self.pick)
        self.name=QLineEdit()
        self.name.setPlaceholderText("为这条规则命名")
        top.addWidget(self.name,1)
        self.order=QLineEdit()
        self.order.setPlaceholderText("优先级升序、表中顺序、店铺规格升序…")
        layout.addWidget(self.order)
        layout.addWidget(label("匹配列按行填写，用英文逗号分隔。空列不参与匹配，同优先级保持原序，未匹配排在末尾。"))
        self.text=QPlainTextEdit()
        layout.addWidget(self.text,1)
        self.status=label("",13,AMBER)
        layout.addWidget(self.status)
        bar=row(layout)
        bar.addWidget(button("另存规则",self.save))
        self.stop=button("停用",self.disable)
        bar.addWidget(self.stop)
        self.restore=button("撤销停用",self.undo)
        bar.addWidget(self.restore)
        bar.addStretch()
        bar.addWidget(button("关闭",self.reject))
        bar.addWidget(button("按此规则试排",self.preview,True))
        self.draft=(rule.csv,rule.title) if rule else ("平台,店铺,商品,货号,规格,优先级\n","优先级 升序")
        self.select("本次草稿")
        if proposal:
            self.status.setText(proposal.summary+"　尚未移动")
        elif self.rules and rule is None:
            self.pick.setCurrentIndex(1)
        self.restore.setEnabled(bool(self.desk.settings("ai_disabled")))

    def select(self,name):
        self.stop.setEnabled(name in self.rules)
        value=self.rules.get(name,self.draft)
        self.name.setText(name if name in self.rules else "")
        self.text.setPlainText(value[0])
        self.order.setText(value[1])
        self.status.setText("只应用于当前可调整批次。要修改已存规则，请另存后停用旧规则。")

    def current(self):
        value=self.order.text().replace(" → ","").replace(" ","").replace("·","")
        import re
        if not re.fullmatch("(?:优先级|表中顺序|店铺|货号|规格|平台|商品)+(?:升序|降序)?(?:同款聚合)?",value):
            raise TaskError("请填写排序字段和方向，例如「店铺规格升序」。")
        return compile_rule(self.text.toPlainText(),value)

    def save(self):
        name=self.name.text().strip()
        try:
            rule=self.current()
            if not 1<=len(name)<=32 or not name.isprintable() or name=="本次草稿":
                raise TaskError("请填写 1–32 字的规则名。")
            if name in self.rules or name in self.desk.settings("ai_disabled"):
                raise TaskError("已有同名规则，请换一个名称。")
            with self.desk.db.batch_transaction() as c:
                c.execute("INSERT INTO dispatch_setting VALUES('ai_sort',?,?)",(name,dump((rule.csv,rule.title))))
            self.rules[name]=(rule.csv,rule.title)
            self.pick.addItem(name)
            self.pick.setCurrentText(name)
            self.status.setText("已保存到本机。下次在「我的排序规则」可直接复用。")
        except TaskError as exc:
            self.status.setText(str(exc))

    def disable(self):
        name=self.pick.currentText()
        if name in self.rules:
            with self.desk.db.batch_transaction() as c:
                c.execute("UPDATE dispatch_setting SET kind='ai_disabled' WHERE kind='ai_sort' AND name=?",(name,))
            self.rules.pop(name)
            self.pick.removeItem(self.pick.currentIndex())
            self.restore.setEnabled(True)
            self.status.setText("已停用 "+name)

    def undo(self):
        with self.desk.db.batch_transaction() as c:
            r=c.execute("SELECT name FROM dispatch_setting WHERE kind='ai_disabled' ORDER BY rowid DESC LIMIT 1").fetchone()
            if not r:
                return
            c.execute("UPDATE dispatch_setting SET kind='ai_sort' WHERE kind='ai_disabled' AND name=?",(r[0],))
        self.rules=self.desk.settings("ai_sort")
        self.pick.addItem(r[0])
        self.pick.setCurrentText(r[0])
        self.restore.setEnabled(bool(self.desk.settings("ai_disabled")))

    def preview(self):
        try:
            rule=self.current()
        except TaskError as exc:
            self.status.setText(str(exc))
            return
        self.accept()
        self.driver.sort("试排",False,saved=rule)
