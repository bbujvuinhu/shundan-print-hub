from PySide6.QtWidgets import QHBoxLayout,QWidget,QLineEdit,QPushButton,QLabel,QSizePolicy
from PySide6.QtCore import Qt
from ..reading import Rounds,totals
from ..ai_tasks import normalize


EXIT={"就到这里没时间","没时间","就到这里","稍后","稍后结束","退出","停止","算了","结束","先这样","不问了"}


class Feedback(QWidget):
    def __init__(self,home):
        super().__init__()
        self.home=home
        self.rounds=Rounds(home.host.history_db)
        self.auto=home.host.arrival_ai
        self.sim=""
        self.local={}
        self.home.host.async_jobs.job_progress.connect(self.progress_event)
        self.record=QPushButton("本批记录")
        self.record.clicked.connect(lambda:self.home.center(self.rounds.active))
        self.prompt=QLabel("还有读错的单吗？")
        self.yes=QPushButton("满意")
        self.yes.clicked.connect(self.finish)
        self.no=QPushButton("否")
        self.no.clicked.connect(self.review)
        self.later=QPushButton("就到这里，没时间")
        self.later.clicked.connect(self.finish)
        self.text=QLineEdit()
        self.text.setPlaceholderText("输入回答")
        self.text.setMaximumWidth(112)
        self.text.returnPressed.connect(self.respond)
        self.options=[self.prompt,self.yes,self.no,self.text,self.later]
        # The optional correction dialogue is opened through the batch record.
        # Keep its entry points for keyboard commands and older guided tours.
        for control in self.options:
            control.hide()
        self.progress=QLabel()
        self.progress.setSizePolicy(QSizePolicy.Ignored,QSizePolicy.Preferred)
        layout=QHBoxLayout(self)
        layout.setContentsMargins(0,0,0,0)
        layout.setSpacing(3)
        layout.addWidget(self.progress,1)
        for name in [self.record,*self.options]:
            layout.addWidget(name)
        self.setStyleSheet("QPushButton{padding:3px 6px;font-size:13px;} QLabel{color:#174654;}")
        self.refresh()

    def progress_event(self,job,current,total,text):
        if job in self.rounds.pending:
            self.local[job]=(current,total)
            if self.rounds.pending[job]==self.rounds.active:
                self.progress.setText(f"本地识别中    第 {current} / {total} 页    按运单合并")

    def receive(self,records,job):
        demo=all((r.source_job or "").startswith("合成演练") for r in records)
        if demo and self.sim in self.rounds.dismissed: self.sim=""
        self.sim=self.rounds.start(records,job,self.sim if demo else "") if demo else self.new_batch(records,job)
        self.text.clear()
        self.refresh()

    def auto_candidate(self, cid, pid, snapshots):
        """Wait for the independent local result, then offer unchanged gaps only."""
        if cid in self.rounds.dismissed:
            return False
        if cid in self.rounds.pending.values():
            return None
        if cid not in snapshots:
            snapshots[cid] = self.rounds.rows(cid)
        if pid not in snapshots[cid]:
            return None
        _, first, latest = snapshots[cid][pid]
        return first == latest and first["status"] != "已读"

    def auto_finished(self, cohorts):
        self.rounds.scopes.update(cohorts - {""})
        self.home.schedule()

    def new_batch(self,records,job):
        self.rounds.start(records,job)
        return ""

    def refresh(self):
        book=self.rounds
        self.setVisible(bool(book.active) and not self.home.ai_open)
        rows=book.rows()
        waiting=book.active in book.pending.values() or self.home.host.intake.drilling
        self.local={j:n for j,n in self.local.items() if j in book.pending}
        self.auto.offer()
        n=totals(rows)
        self.record.setEnabled(bool(rows))
        reader=getattr(self.home,"reader",None)
        if reader and reader.isVisible() and reader.cid==book.active and set(reader.rows)!=set(rows) and not reader.busy:
            reader.refresh(reader.pid)
        text=f"最近收单 {n['total']} 单   已读 {n['ok']} 单"
        if n["resolved"]:
            text+=f"（含自动补齐 {n['cloud']} 单）" if n["cloud"] else f"（含补齐 {n['resolved']} 单）"
        if n["review"]:
            text+=f"   未齐 {n['review']} 单"
        if self.auto.active(book.active):
            text=f"自动识别中    本地已读 {n['ok']} 单    其余 {n['review']} 单"
        elif waiting or not rows:
            jobs=self.home.host.async_jobs.recognition_depth()
            text=f"本地识别中    在途 {jobs} 页    已完成 {n['total']} 单"
            for job,(current,total) in self.local.items():
                if book.pending.get(job)==book.active:
                    text=f"本地识别中    第 {current} / {total} 页    已完成 {n['total']} 单"
        self.progress.setText(text)
        self.progress.setToolTip(f"{book.active}\n{text}\n无字 {n['blank']}，冲突 {n['conflict']}。首次未齐 {n['before']} 单。")
        self.record.setToolTip("查看本批原读数、所有正常页、补读与修改记录")

    def review(self):
        self.home.center(self.rounds.active,True)

    def respond(self):
        text=self.text.text()
        self.text.clear()
        if not self.answer(text):
            self.home.message("可输入满意、否或没时间。尾号纠错可写「尾号 3076 数量 2」。")

    def answer(self,text):
        value=normalize(text)
        if not self.rounds.active:
            return False
        if value in EXIT|{"满意","是","很满意","可以"}:
            self.finish()
        elif value in ("否","不满意","不","有误","错了","不对"):
            self.review()
        elif value.startswith("尾号"):
            self.home.center(self.rounds.active,True,text)
        else:
            return False
        return True

    def finish(self):
        if self.home.quick and self.home.quick.isVisible(): self.home.quick.finish()
        if self.home.reader and self.home.reader.isVisible(): self.home.reader.finish()
        self.auto.stop(self.rounds.active)
        self.rounds.dismissed.add(self.rounds.active)
        self.text.clear()
        self.refresh()
        self.home.message("已保留核对进度。可继续调序或预览。")
