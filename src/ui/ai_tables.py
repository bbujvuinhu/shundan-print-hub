"""Read-only views of the exact cells used by the Word verifier."""
from PySide6.QtCore import QAbstractTableModel, Qt
from PySide6.QtGui import QColor, QKeySequence
from PySide6.QtWidgets import (QTableView, QTabWidget, QHeaderView, QApplication,
    QWidget, QVBoxLayout, QScrollArea, QLabel, QFrame)


class Grid(QAbstractTableModel):
    def __init__(self,table,parent):
        super().__init__(parent)
        _,self.labels,self.rows,self.widths=table

    def rowCount(self,parent=None):
        return len(self.rows)

    def columnCount(self,parent=None):
        return len(self.labels)

    def headerData(self,index,orientation,role):
        if orientation==Qt.Orientation.Horizontal:
            if role==Qt.ItemDataRole.DisplayRole:
                return self.labels[index]
            if role==Qt.ItemDataRole.TextAlignmentRole:
                return Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignCenter if self.labels[index] in
                        ("序号","尾号","页","件数","组数","单数","包数") else Qt.AlignmentFlag.AlignLeft)

    def data(self,index,role):
        if not index.isValid():
            return
        v=self.rows[index.row()][index.column()]
        if role in (Qt.ItemDataRole.DisplayRole,Qt.ItemDataRole.ToolTipRole):
            return v
        if role==Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignVCenter | (Qt.AlignmentFlag.AlignCenter if self.labels[index.column()] in
                    ("序号","尾号","页","件数","组数","单数","包数") else Qt.AlignmentFlag.AlignLeft)
        if role==Qt.ItemDataRole.ForegroundRole and any(word in v for word in ("待核","未匹配","锁批","缺证")):
            return QColor("#974900")


class View(QTableView):
    def keyPressEvent(self,e):
        if e.matches(QKeySequence.StandardKey.Copy):
            cells=sorted(self.selectedIndexes(),key=lambda i:(i.row(),i.column()))
            if cells:
                rows={}
                for cell in cells:
                    rows.setdefault(cell.row(),[]).append(cell.data())
                QApplication.clipboard().setText("\n".join("\t".join(v) for v in rows.values()))
            return
        super().keyPressEvent(e)

    def resizeEvent(self,e):
        super().resizeEvent(e)
        if self.model():
            widths=self.model().widths
            span=self.viewport().width()-2
            total=sum(v for i,v in enumerate(widths) if not self.isColumnHidden(i))
            for i,value in enumerate(widths):
                if not self.isColumnHidden(i):
                    self.setColumnWidth(i,max(47,int(span*value/total)))


class Tabs(QTabWidget):
    def __init__(self,home):
        super().__init__()
        self.setStyleSheet("""
        QTabWidget::pane {background:white;border:1px solid #d8e3f5;border-radius:6px;}
        QTabBar::tab {font:600 12px 'Microsoft YaHei UI';color:#526985;background:transparent;padding:6px 11px;}
        QTabBar::tab:selected {background:white;color:#224db8;border-bottom:2px solid #2853c1;}
        QTableView {background:white;alternate-background-color:#f6f9fe;color:#1c385c;border:0;
                    selection-background-color:#d6e5ff;selection-color:#173555;font:13px 'Microsoft YaHei UI';}
        QTableView::item {padding:2px 4px;border-bottom:1px solid #edf2fa;}
        QHeaderView::section {border:0;background:#e8effa;color:#425d84;font:600 12px 'Microsoft YaHei UI';padding:6px 2px;}
        """)
        if home:
            self.setMinimumHeight(100)
            self.setMaximumHeight(330)
        else:
            self.setMinimumHeight(116)
        self.hide()

    def load(self,tables):
        while self.count():
            old=self.widget(0)
            self.removeTab(0)
            old.deleteLater()
        for table in tables:
            title,heads,rows,widths=table
            if not rows:
                continue
            view=make_view(table)
            self.addTab(view,f"{title}  {len(rows)}")


def make_view(table):
    view=View()
    view.setModel(Grid(table,view))
    view.verticalHeader().hide()
    view.verticalHeader().setDefaultSectionSize(30)
    view.horizontalHeader().setMinimumSectionSize(36)
    view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    view.horizontalHeader().setStretchLastSection(False)
    view.setShowGrid(False)
    view.setAlternatingRowColors(True)
    view.setWordWrap(False)
    view.setToolTip("按 Ctrl+C 复制选中单元格。长内容可悬停查看或拖动列边界。")
    if table[0]=="同款汇总":
        for col,name in enumerate(table[1]):
            if name in ("店铺","平台","货号") and not any(row[col] for row in table[2]):
                view.setColumnHidden(col,True)
    return view


class Groups(QScrollArea):
    """On the assistant page keep small summaries and evidence in one reading order."""
    def __init__(self):
        super().__init__()
        self.views=[]
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setMinimumHeight(115)
        self.setStyleSheet("""
          QScrollArea, QWidget#aiGroups {background:white;border:none;}
          QLabel {background:#eef4fd;color:#214991;font:600 13px 'Microsoft YaHei UI';padding:4px 6px;}
          QTableView {background:white;alternate-background-color:#f6f9fe;color:#1c385c;border:0;
                      selection-background-color:#d6e5ff;selection-color:#173555;font:13px 'Microsoft YaHei UI';}
          QTableView::item {padding:1px 4px;border-bottom:1px solid #edf2fa;}
          QHeaderView::section {border:none;background:#f5f8fe;color:#48607d;font:600 12px 'Microsoft YaHei UI';padding:3px 2px;}
        """)
        self.hide()

    def load(self,tables):
        holder=QWidget()
        holder.setObjectName("aiGroups")
        layout=QVBoxLayout(holder)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(1)
        self.views=[]
        for data in tables:
            title,heads,rows,_=data
            if not rows:
                continue
            label=QLabel(f"{title}　{len(rows)}")
            if "待核" in title:
                label.setStyleSheet("color:#9d4904;background:#fff3df;")
            layout.addWidget(label)
            view=make_view(data)
            view.verticalHeader().setMinimumSectionSize(22)
            view.verticalHeader().setDefaultSectionSize(25)
            view.horizontalHeader().setFixedHeight(25)
            view.setFixedHeight(27+min(len(rows),10)*25)
            layout.addWidget(view)
            self.views.append(view)
        layout.addStretch()
        self.setWidget(holder)
        self.verticalScrollBar().setValue(0)

    def count(self):
        return len(self.views)

    def widget(self,index=None):
        return super().widget() if index is None else self.views[index]

    def setCurrentIndex(self,index):
        self.verticalScrollBar().setValue(max(0,self.views[index].y()-30))


def Tables(home):
    return Tabs(home) if home else Groups()
