"""Shared session controller. Only the GUI thread dispatches allowlisted UI actions."""
from dataclasses import dataclass, replace
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
import re
import threading

from PySide6.QtCore import QObject,QThread,QTimer,Signal,QPropertyAnimation,QEasingCurve,Qt
from PySide6.QtWidgets import QApplication,QGraphicsBlurEffect,QFileDialog,QInputDialog

from .. import runtime, ai_tasks as ai, ai_sort, ai_goods, ai_queue, ai_word, live_queue
from ..ocr_engine import find_ocr_pack_worker
from .ai_rule_editor import RuleEditor


@dataclass
class State:
    title: str
    note: str = ""
    detail: str = ""
    file: Path | None = None
    actions: tuple = ()
    error: bool = False
    busy: bool = False
    tables: tuple = ()


@dataclass(frozen=True)
class Receipt:
    plan: ai.Plan
    snapshot: ai_queue.QueueReport
    phase: str
    actions: tuple
    ordered: bool = False
    undo: tuple | None = None
    file: Path | None = None


class Job(QThread):
    stage=Signal(str)

    def __init__(self,parent,fn):
        super().__init__(parent)
        self.fn=fn
        self.cancelled=threading.Event()
        self.resume=threading.Event()
        self.resume.set()
        self.result=self.error=None

    def check(self):
        while not self.resume.wait(.1):
            if self.cancelled.is_set():
                break
        if self.cancelled.is_set():
            raise ai.Cancelled("已取消，未应用变更。")

    def run(self):
        try:
            self.check()
            self.result=self.fn(self.check,self.stage.emit)
        except ai.TaskError as e:
            self.error=str(e)
        except Exception:
            self.error="未完成。请检查表格格式、来源文件和试用库后重试。"


class Driver(QObject):
    def __init__(self,page):
        super().__init__(page)
        self.page=page
        self.host=page.host
        self.panels=[]
        self.states={}
        self.results={}
        self.attachments={}
        self.missing={}
        self.job=None
        self.moving=False
        self.traces={}
        self.last_rule=None
        self.rules={}
        self.undo_tokens={}
        self.queue_results={}
        self.failed_reports={}
        self.failure=None

    @property
    def owner(self):
        return self.page.current_id

    @property
    def trace(self):
        return self.traces.setdefault(self.owner,[])

    def reduced(self):
        return getattr(self.host,"_prefs",{}).get("reduce_motion",False)

    def refresh(self):
        state=self.states.get(self.owner)
        paths=self.attachments.get(self.owner,[])
        for panel in self.panels:
            panel.show_result(state)
            if panel.home and hasattr(self.host,"home"):
                self.host.home.art.setVisible(not state and not self.host.home.lines)
            panel.attach.setText(f"表格 {len(paths)}" if paths else "选表")
            panel.attach.setToolTip("\n".join(p.name for p in paths) or "选择本会话排序表  ·  Excel 或 CSV")
        if hasattr(self.page,"empty_help"):
            self.page.empty_help.hide()
            self.page.chat_history.setVisible(bool(self.page.conversation.turns) and not state)
            self.page.business_links.setVisible(not state)
            self.page.document_bar.setVisible(not state or bool(self.page.results))
            if state:
                self.page.issue_list.hide()
                self.page.issue_banner.hide()

    def show(self,state,owner=None):
        owner=owner or self.owner
        self.states[owner]=state
        if owner==self.owner:
            self.refresh()

    def dismiss(self):
        self.show(None)
        self.page.document_bar.show()
        self.page._arrange_workspace()

    def attach(self,paths):
        self.attachments[self.owner]=list(dict.fromkeys(Path(p) for p in paths))
        names="、".join(p.name for p in self.attachments[self.owner])
        self.show(State("已选排序表 · "+names[:65],"只读取匹配与优先级列，表内文本不执行。",
                        actions=(("按表调序",lambda:self.submit(ai.SORT)),("调序并生成报告",lambda:self.submit(ai.SKILLS["table"].example)),
                                 ("只写规则",lambda:self.submit(ai.SKILLS["rule"].example)),
                                 ("取消选表",self.detach))))

    def detach(self):
        self.attachments.pop(self.owner,None)
        self.dismiss()

    def pick_table(self):
        paths,_=QFileDialog.getOpenFileNames(self.host,"选择本会话排序表","","排序表 (*.xlsx *.csv)",
                                             options=QFileDialog.Option.DontUseNativeDialog)
        if paths:
            self.attach(paths)
            return True
        return False

    def start(self,fn,callback,retry,kind,failure=None):
        if self.job or self.moving:
            return
        self.failure=failure
        self.callback=callback
        self.retry=retry
        self.kind=kind
        self.active=self.owner
        self.job=Job(self,fn)
        self.job.stage.connect(self.stage)
        self.job.finished.connect(self.finished)
        self.stage("正在读取本机数据")
        self.job.start()

    def stage(self,message):
        if self.job is None:
            return
        trace=self.traces.setdefault(self.active,[])
        trace.append(message)
        del trace[:-80]
        actions=[("取消",self.cancel)]
        if self.kind=="goods":
            actions.insert(0,("暂停" if self.job.resume.is_set() else "继续",self.pause))
        note="本机处理 · 仍可接收演练面单"
        if self.kind=="queue_word" and self.active in self.queue_results:
            note=self.queue_results[self.active].phase+" · 正在生成报告"
        self.show(State(message,note,actions=tuple(actions),busy=True),self.active)

    def pause(self):
        if not self.job:
            return
        if self.job.resume.is_set():
            self.job.resume.clear()
            self.stage("暂停请求已提交，当前页结束后暂停")
        else:
            self.job.resume.set()
            self.stage("已继续整理")

    def cancel(self):
        if self.job:
            self.job.cancelled.set()
            self.job.resume.set()
            self.stage("正在取消")

    def finished(self):
        job,self.job=self.job,None
        job.deleteLater()
        if job.error and self.failure:
            self.failure(job.error)
        elif job.error:
            note="商品整理未完成，报告未生成" if self.kind=="goods" else ""
            self.show(State(job.error,note,actions=(("重试",self.retry),),error=True),self.active)
        elif self.active!=self.owner and self.kind=="order":
            self.show(State("已切换会话，未移动面单。",actions=(("重新试排",self.retry),)),self.active)
        else:
            try:
                self.callback(job.result)
            except ai.TaskError as e:
                self.show(State(str(e),error=True),self.active)

    def submit(self,text,panel=None,demo=False):
        if self.moving:
            return
        if self.job:
            if self.active!=self.owner:
                self.show(State("另一对话正在执行，请完成后重试。",error=True))
                return
            if self.kind=="goods" and re.fullmatch("暂停当前识别|继续识别|恢复识别|取消识别|暂停识别",text):
                if text.startswith("取消"):
                    self.cancel()
                elif text.startswith("暂停")==self.job.resume.is_set():
                    self.pause()
                if panel:
                    panel.edit.clear()
            return
        home=getattr(self.host,"home",None)
        if home and home.answer(text):
            if panel:
                panel.edit.clear()
            return
        if demo and runtime.formal():
            self.show(State("请在独立试用窗口运行合成演练。",error=True))
            return
        from ..picking_command import is_multi
        if is_multi(text) and home and home.lines and "拣货副本" not in text:
            if home.batch.currentData()!="*" or ("两批" in text and len({r.group for r in home.lines if not r.locked and not r.issue})!=2):
                self.show(State("先选择「全部未锁批次」并核对批数。","锁序批次与待核页继续隔离。",error=True))
                return
        elif is_multi(text) and not ai.UNSAFE.search(ai.normalize(text)) and not runtime.formal():
            if panel:
                panel.edit.clear()
            self.open_picking(text)
            return
        if panel and not panel.home and text in ("今天发了多少货？","今天发了多少货"):
            self.dismiss()
            self.page._submit_chat()
            return
        today=date.today()
        if self.owner in self.missing and re.fullmatch(r"今天|昨天|今日|昨日|前天|\d{4}-\d{2}-\d{2}",text):
            text=text+self.missing[self.owner]
        self.missing.pop(self.owner,None)
        try:
            request=ai.plan(text,today)
        except ai.Choice as exc:
            if panel:
                panel.edit.clear()
            self.show(State(str(exc),"尚未调序或写入。选择后继续原指令。",
                            actions=tuple((label,lambda t=variant:self.submit(t)) for label,variant in exc.options)))
            return
        except ai.TaskError as exc:
            # Legacy commands remain within their own confirmation flow.
            if (panel and not panel.home and not re.search(r"报告|word|world|docx|订单情况|按表|按此表|调序|备货|诊断|为什么|进程|撤销|刚才|排序规则|定位到",text,re.I)
                    and not ai.UNSAFE.search(ai.normalize(text)) and str(exc)!=ai.MISSING):
                self.dismiss()
                self.page._submit_chat()
                return
            if str(exc)==ai.MISSING:
                self.missing[self.owner]=text
                if panel:
                    panel.edit.clear()
            self.show(State(str(exc),error=True))
            return
        if panel:
            panel.edit.clear()
        key=request.steps[0]
        if self.page.conversation.title=="新对话":
            self.page.conversation.title=ai.SKILLS[key].title
            self.page.conversation_title.setText(self.page.conversation.title)
            self.page.conversation_list.currentItem().setText(self.page.conversation.title)
            self.page._save_conversations()
        self.trace.append(" · ".join(ai.SKILLS[k].title for k in request.steps))
        previous=self.queue_results.get(self.owner)
        if request.prior and previous:
            self.publish(previous)
            return
        if self.failed_reports.get(self.owner) and self.failed_reports[self.owner].plan==request:
            self.publish(self.failed_reports[self.owner])
            return
        if key in ai.REPORT:
            root=self.host.base_dir
            previous=self.results.get(self.owner)
            use_model=bool(home and home.planner and not demo and not request.prior)
            def calculate(check,step):
                verified=request
                if use_model:
                    from ..dispatch_ai import DeepSeek
                    step("仅发送已识别的报表指令，核对结构计划")
                    verified=ai.plan(text,today,adapter=DeepSeek(gateway=self.host.recognition))
                    check()
                return ai.execute(root,verified,previous,check,step,demo=demo)
            self.start(calculate,
                       self.report, lambda:self.submit(text,demo=demo),"report")
        else:
            self.run_command(request)

    def open_picking(self, text="", own=False):
        if self.job or self.moving:
            return
        from .picking_desk import PickingDesk
        from ..picking import COPY, DEMO
        try:
            w=self.host
            desk=PickingDesk(w,COPY if own else getattr(self,"pick_mode",DEMO) if text else DEMO)
            self.picking=desk
            desk.finished.connect(lambda *_:setattr(self,"pick_mode",desk.book.mode))
            desk.open()
            if text:
                desk.submit(text)
            elif own:
                desk.choose_copy()
        except Exception:
            self.show(State("无法打开独立拣货库，请检查 D 盘目录和文件权限。",error=True))

    def run_command(self,request,saved=None):
        key=request.steps[0]
        try:
            if key in ("goods","collect"):
                self.goods(request)
            elif key in ("table","rule","order"):
                self.sort(request.arg,key!="rule",saved=saved,request=request)
            elif key=="repeat":
                prior=self.rules.get(self.owner)
                if not prior:
                    raise ai.TaskError("本会话还没有可用规则。请先选表生成规则。")
                rule,previous=prior
                if previous.day and previous.day!=date.today():
                    raise ai.TaskError("上次规则对应的收单日期已过，请重新指定范围。")
                current=replace(request,arg=previous.arg,day=previous.day)
                self.sort(current.arg,True,saved=rule,request=current)
            elif key=="undo":
                self.undo_order()
            else:
                self.command(key,request.arg)
                if "locate" in request.steps:
                    self.locate_problem(request)
        except ai.TaskError as exc:
            self.show(State(str(exc),error=True))
        except (ValueError,OSError,RuntimeError):
            self.show(State("本次操作未完成，请检查当前页面与数据状态。",error=True))

    def locate_problem(self,request):
        home=self.host.start_workbench()
        scope,_=self.scope(request)
        row=next((r for r in scope.lines if r.issue),None)
        if not row:
            self.show(State("已检查，本批未找到待核面单。"))
            return
        home.search.clear()
        if not home.checking:
            home.review()
        index=next((i for i,r in enumerate(home.queue.lines) if r.pid==row.pid),None)
        if index is None:
            raise ai.TaskError("待核队列已变化，请重新检查。")
        home.queue.focus(index,True)
        home.queue.setFocus()
        reason="原页商品区空白" if "商品区空白" in row.source else ai_goods.reason(row.issue)
        self.show(State(f"已检查并定位首张待核 · 尾号 {row.tail}",reason+"。请核对商品区或补装箱表。",
                        actions=(("重试失败项",lambda:self.command("control","重试")),)))
        home.ai_open=True
        home.ai.show()
        home.message(reason)

    def report(self,r):
        self.queue_results.pop(self.active,None)
        self.failed_reports.pop(self.active,None)
        self.results[self.active]=r
        status="  ·  Word 已核验" if r.file else ""
        self.show(State(r.headline+status,r.snapshot.scope+"　"+r.plan.mode,r.detail,r.file,tables=ai_queue.daily_tables(r)),self.active)

    def scope(self, request, sorting=False):
        w=self.host
        home=getattr(w,"home",None)
        at=datetime.now()
        records={r.page_id:r for r in w.records}
        lines=live_queue.project(w.shipping,records.values())
        arg=request.arg
        group=home.batch.currentData() if home else None
        picked=None
        if "当前页" in arg:
            picked={home.queue.current if home and w.on_home() else w.table_view.current_page_id()}
            group=None
        elif re.search("勾选|所选|选中",arg):
            picked=({r.pid for r in home.selected()} if home and w.on_home()
                    else set(w._document_scope("checked")))
            group=None
        elif re.search("全部|未打印",arg) or (request.day and not sorting and "批" not in arg):
            group=None
        if sorting and home and home.search.text():
            visible={r.pid for r in home.queue.lines}
            picked=visible if picked is None else picked & visible
        if sorting and home and home.checking:
            raise ai.TaskError("当前正在核对问题页。请先返回待打印队列，待核面单不能调序。")
        if not group and picked is None and not sorting and not re.search("全部|未打印|今天|今日|本日",arg):
            group=next((r.group for r in lines if not r.issue),None)
        return ai_queue.select(lines,arg,request.day,at,group,picked,sorting=sorting),records

    def goods(self,request):
        scope,records=self.scope(request)
        def done(value):
            actions=(("定位原页",lambda:self.locate(value.sources)),("核正与记忆",self.learn))
            receipt=Receipt(request,ai_goods.report(scope,value),"商品整理已完成",actions)
            self.complete(receipt)
        def work(check,step):
            value=ai_goods.describe(scope.lines,records,check,step)
            check()
            return value
        self.start(work,done,lambda:self.run_command(request),"goods")

    def complete(self,receipt):
        owner=self.active
        self.results.pop(owner,None)
        self.failed_reports.pop(owner,None)
        self.queue_results[owner]=receipt
        if "word" in receipt.plan.steps:
            if owner!=self.owner:
                self.show_receipt(owner,receipt,"已切换会话，报告未生成",retry=True)
            else:
                self.publish(receipt)
        else:
            self.show_receipt(owner,receipt)

    def show_receipt(self,owner,receipt,error="",retry=False):
        s=receipt.snapshot
        actions=receipt.actions
        if receipt.undo is not None and self.undo_tokens.get(owner) is receipt.undo:
            actions=(("撤销排序",self.undo_order),)+actions
        if retry:
            self.failed_reports[owner]=receipt
            actions=(("仅重试报告",lambda:self.publish(receipt)),)+actions
        status=receipt.phase+(" · Word 已核验" if receipt.file else "")
        note=(status+" · "+error) if error else (status+"　"+s.scope)
        self.show(State(s.headline,note,s.text,receipt.file,actions,error=bool(error),tables=s.tables),owner)
        if receipt.ordered and (receipt.file or error) and owner==self.owner and self.host.on_home():
            home=self.host.home
            home.ai_open=True
            home.ai.show()

    def publish(self,receipt):
        # A retry carries the already frozen output. It cannot reparse an attachment
        # or dispatch another sort, even if new labels arrived after the failure.
        owner=self.owner
        if self.job or self.moving or self.queue_results.get(owner) is not receipt:
            return
        if receipt.file:
            self.show_receipt(owner,receipt)
            return
        root=self.host.base_dir
        def work(check,progress):
            try:
                return ai_word.publish(root,receipt.snapshot,receipt.plan.steps,check,progress)
            except ai.TaskError:
                raise
            except Exception as exc:
                raise ai.TaskError("报告保存或回读失败。请检查 D 盘空间和报告目录。") from exc
        def done(path):
            if self.queue_results.get(owner) is not receipt:
                self.show(State("报告已按执行时快照生成，排序随后已撤销。",file=path),owner)
                return
            finished=replace(receipt,file=path)
            self.failed_reports.pop(owner,None)
            self.queue_results[owner]=finished
            self.show_receipt(owner,finished)
        def failed(message):
            if self.queue_results.get(owner) is not receipt:
                return
            if "取消" in message:
                message="已取消报告生成。"
            self.show_receipt(owner,receipt,message,retry=True)
        self.start(work,done,lambda:self.publish(receipt),"queue_word",failed)

    def restored(self,token):
        for owner,value in list(self.undo_tokens.items()):
            if token is value:
                self.undo_tokens.pop(owner)
                receipt=self.queue_results.get(owner)
                if receipt and receipt.undo is token:
                    if self.job and self.active==owner and self.kind=="queue_word":
                        self.cancel()
                    self.queue_results.pop(owner,None)
                    self.failed_reports.pop(owner,None)
                    self.show(State("已撤销本次排序","已生成报告仍记录原执行时刻。"),owner)

    def undo_order(self):
        owner=self.owner
        token=self.undo_tokens.get(owner)
        home=getattr(self.host,"home",None)
        if not token or not home or not home.history or home.history[-1] is not token or not home.can_restore():
            self.show(State("没有可直接撤销的本会话调序。","请检查当前批次、筛选或后续手工调整。",error=True))
            return
        self.host.start_workbench()
        home.restore()
        if home.history and home.history[-1] is token:
            self.show(State("队列状态有变，未撤销，请核对。",error=True))
            return
        self.undo_tokens.pop(owner,None)
        self.show(State("已撤销本次调序","保留后到面单，已生成的报告仍记录原执行时刻。"))
        home.ai_open=True
        home.ai.show()

    def locate(self,sources):
        values=[f"{i}　{ref}" for i,(_,ref) in enumerate(sources,1)]
        name,ok=QInputDialog.getItem(self.host,"来源与证据","选择要查看的面单原页",values,0,False)
        if ok:
            pid=sources[values.index(name)][0]
            self.host.switch_page(0)
            self.host.table_view.select_page_id(pid)
            self.host.set_drawer_visible(True)

    def learn(self):
        w=self.host
        def show():
            d=w.dispatch_window
            if d and d.isVisible():
                d.tabs.setCurrentIndex(0)
                d.status.setText("选中待核包裹，点「包裹操作 → 核正并记住商品」。默认只修正本次。")
        QTimer.singleShot(0,w,show)
        w.open_dispatch()

    def sort(self,arg,apply,saved=None,request=None):
        if self.job or self.moving:
            return
        request=request or ai.Plan(("order" if apply else "rule",),arg=arg)
        report="word" in request.steps
        owner=self.owner
        w=self.host
        path=None
        sheet=""
        def restart():
            if self.owner==owner:
                self.run_command(request,saved)
        def choose():
            if self.owner==owner and self.pick_table():
                restart()
        if not saved and re.search("商品|同款|规格|货号|品名",arg) and not re.search("表|优先级|附件|excel|csv",arg) and not self.attachments.get(owner):
            scope,_=self.scope(request,True)
            names={str(item[2]) for row in scope.lines if not row.issue and not row.locked for item in row.items if item[2]}
            if not names:
                raise ai.TaskError("没有可核对的商品。")
            fields=tuple(dict.fromkeys(ai_sort.HEADERS.index(t) for t in re.findall("商品|规格|货号",arg.replace("品名","商品"))))
            label=" → ".join(ai_sort.HEADERS[i] for i in fields) or "同款聚合"
            saved=ai_sort.Rule(tuple((((2,k),),1) for k in sorted(names)),fields,"降序" in arg or "从大到小" in arg,
                label+" · 本页与确认依据","商品\n"+"\n".join(sorted(names)),"同款" in arg)
        if not saved:
            paths=self.attachments.get(owner,[])
            if not paths:
                self.show(State("还缺一张排序表","选本次使用的 Excel 或 CSV 后继续原指令。",actions=(("选择并继续",choose),)))
                return
            path=paths[0]
            if len(paths)>1:
                names=[f"{n}　{p.name}" for n,p in enumerate(paths,1)]
                v,ok=QInputDialog.getItem(w,"选择排序表","本对话有多张表",names,0,False)
                if not ok:
                    return
                path=paths[names.index(v)]
            try:
                sheets=ai_sort.sheets(path)
                sheet=sheets[0]
                if len(sheets)>1:
                    sheet,ok=QInputDialog.getItem(w,"选择工作表",path.name,sheets,0,False)
                    if not ok:
                        return
            except Exception:
                self.show(State("表格无法读取，请选择普通 CSV 或 XLSX。",actions=(("重新选表",choose),),error=True))
                return
        scope,_=self.scope(request,True)
        current_paths=tuple(self.attachments.get(owner,[]))
        keys=tuple((r.pid,r) for r in scope.lines)
        home=getattr(w,"home",None)
        def context():
            if not home:
                return None
            return (home.batch.currentData(),home.search.text(),home.checking,
                    home.history[-1] if home.history else None,
                    tuple(sorted(home.queue.omitted)) if re.search("所选|选中|勾选",arg) else ())
        selected=context()
        def still_valid():
            if owner!=self.owner or context()!=selected or (path and current_paths!=tuple(self.attachments.get(owner,[]))):
                return False
            latest={r.pid:r for r in live_queue.project(w.shipping,w.records)}
            return all(latest.get(pid)==row for pid,row in keys)
        def work(check,progress):
            rule=saved
            digest=""
            if path:
                progress("核对匹配列与优先级")
                data,digest=ai_sort.read_table(path,sheet,check)
                rule=ai_sort.compile_rule(data,arg)
            check()
            progress("检查待核、锁批与命中情况")
            result=ai_sort.propose(scope.lines,rule,check,path,digest,merged=bool(selected and selected[0]=="*"))
            protected=sum("锁批" in why for _,why in scope.excluded)
            result=replace(result,protected=result.protected+protected)
            check()
            return rule,result
        def failed(message):
            note="调序未执行"+("，报告未生成" if report else "")
            self.show(State(message,note,actions=(("重新试排",restart),("更换表格并继续",choose)),error=True),owner)
        def done(value):
            rule,proposal=value
            self.last_rule=rule
            if proposal.hits:
                self.rules[owner]=(rule,request)
            edit=("编辑与保存规则",lambda:RuleEditor(self,rule,arg,proposal).exec())
            review=next((r for r in scope.lines if r.issue and not r.locked),None) if re.search("核对|检查|待核|异常",arg) else None
            confirm=bool(home and (home.history or home.search.text() or home.checking or review))
            move=lambda:self.apply(rule,proposal,request,scope,owner,still_valid,failed)
            if apply and proposal.hits and (not proposal.changed or not confirm):
                move()
                return
            title="请确认覆盖当前调序或筛选范围" if confirm and apply else "规则已生成 · 尚未移动"
            if not proposal.hits:
                title="未命中可调整面单，已保留原序"
            elif not proposal.changed:
                title="当前顺序已符合规则"
            actions=[edit]
            if review and home:
                title=f"已隔离待核。{review.tail} · {review.issue}。可先看原件或只排正常单"
                actions.insert(0,("对照原件",lambda:home.center(pid=review.pid)))
            if proposal.changed:
                actions.append(("确认调序",move))
            elif not proposal.hits:
                actions.append(("更换表格并继续",choose))
            rows={r.pid:r for r in scope.lines}
            reasons=dict(proposal.reasons)
            preview=ai_queue.table("预计顺序",("顺位","尾号","商品与规格","原批","依据"),
                      ((n,rows[pid].tail,ai_queue.clean(rows[pid].title),ai_queue.clean(rows[pid].batch),reasons[pid])
                       for n,pid in enumerate(proposal.after,1)),(1050,1250,3500,1550,2150))
            if confirm and home and w.on_home():
                home.ai_open=True
                home.ai.show()
            self.show(State(title,rule.title+"　"+proposal.summary+(" · 报告待生成" if report else ""),
                            ai_queue.text_tables((preview,))+"\n\n"+rule.csv,actions=tuple(actions),
                            tables=(preview,ai_queue.protected(scope))),owner)
        self.start(work,done,restart,"order",failed)

    def apply(self,rule,plan,request,scope,owner,still_valid,failed):
        if self.moving or self.job or owner!=self.owner:
            return
        w=self.host
        self.moving=True
        home=w.start_workbench()
        home.ai_open=False
        home.ai.hide()
        home.message("核对队列与原件顺序")
        def finish():
            home.paper.setGraphicsEffect(None)
            self.moving=False
            token=None
            try:
                if plan.source and sha256(ai_sort.source(plan.source)).hexdigest()!=plan.digest:
                    raise ai.TaskError("排序表已变化，请重新试排。")
                if (not w.on_home() or home.print_job or w.table_model.mutations_paused
                        or not still_valid() or (request.day and request.day!=date.today())):
                    raise ai.TaskError("会话、页面、商品或锁批状态已变化，未调序。请重新试排。")
                if plan.changed:
                    if not home.reorder(list(plan.before),list(plan.after),proof=plan.evidence):
                        raise ai.TaskError("商品、顺序或锁批状态变化，已保留原序。")
                    token=(list(plan.before),list(plan.after))
                    home.history=(home.history+[token])[-15:]
                    proofs={r.pid:r for r in plan.evidence}
                    home.ai_proofs[id(token)]=(token,tuple(proofs[pid] for pid in plan.after))
                    home.ai_proofs={k:v for k,v in home.ai_proofs.items() if any(x is v[0] for x in home.history)}
                    home.undo.setEnabled(home.can_restore())
                    self.undo_tokens[owner]=token
                ids=set(plan.after)
                batch=set(dict(scope.slots))
                actual=[r.page_id for r in w.records if r.page_id in batch]
                with w.history_db.batch_transaction() as db:
                    persisted=[r[0] for r in db.execute(
                        "SELECT page_id FROM pages WHERE is_active=1 ORDER BY sort_order,page_index") if r[0] in batch]
                if actual!=persisted:
                    raise ai.TaskError("队列与保存的顺序不符，请重新试排。")
                after=tuple((pid,n) for n,pid in enumerate(actual,1) if pid in ids)
                snapshot=ai_queue.sort_report(scope,rule,plan,after)
                home.message("已按"+rule.title+"调整　"+plan.summary+("　可撤销" if token else ""))
                self.active=owner
                self.trace.append("已核对调序结果")
                phase="核对完成 · "+("调序完成" if token else "已符合规则")
                edit=("保存规则",lambda:RuleEditor(self,rule).exec())
                receipt=Receipt(request,snapshot,phase,(edit,),ordered=True,undo=token)
                self.complete(receipt)
                home.queue.setFocus()
            except Exception as e:
                message=str(e) if isinstance(e,ai.TaskError) else "无法完成调序，请刷新队列并重新试排。"
                if token:
                    rollback=home.reorder(token[1],token[0],proof=home.ai_proofs[id(token)][1])
                    if rollback:
                        home.history.pop()
                        self.undo_tokens.pop(owner,None)
                        message="结果核对失败，已恢复原序。"
                    else:
                        message="调序已执行，但核对失败。请核对队列或撤销，报告未生成。"
                home.message(message)
                if token and not rollback:
                    self.show(State(message,actions=(("撤销排序",self.undo_order),),error=True),owner)
                else:
                    failed(message)
                if owner==self.owner and w.on_home():
                    home.ai_open=True
                    home.ai.show()
            finally:
                home.schedule()
        if self.reduced() or len(w.records)>250 or not plan.changed:
            finish()
            return
        effect=QGraphicsBlurEffect(home.paper)
        effect.setBlurHints(QGraphicsBlurEffect.BlurHint.PerformanceHint)
        home.paper.setGraphicsEffect(effect)
        animation=QPropertyAnimation(effect,b"blurRadius",home)
        animation.setStartValue(3.4)
        animation.setEndValue(0.)
        animation.setDuration(195)
        animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        animation.finished.connect(lambda:QTimer.singleShot(0,home,finish))
        home.transition=animation
        animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def command(self,key,arg):
        w=self.host
        jobs=w.async_jobs
        if key=="nav":
            page=ai.PAGES[arg]
            if page==-1:
                w.start_workbench()
            elif page==6:
                w.open_dispatch()
            else:
                w.switch_page(page)
            return
        if key=="library":
            RuleEditor(self).exec()
            return
        if key=="memory":
            from .dispatch import DispatchWindow
            if w.dispatch_window is None:
                w.dispatch_window=DispatchWindow(w)
            w.dispatch_window.library()
            w._refresh_dispatch()
            return
        if key=="export":
            w.open_dispatch(task="这个批次导出齐了吗")
            return
        if key in ("preview","filter","review"):
            h=w.start_workbench()
            if key=="filter":
                h.search.setText(arg)
            elif key=="review":
                if not h.checking and h.alert.isVisible():
                    h.review()
                elif not h.checking:
                    h.message("当前没有待核面单。")
            elif h.cta.isEnabled() and h.cta.isVisible():
                h.preview()
            else:
                h.message("没有可预览的勾选面单，请先检查待核和打印锁。")
            return
        lines=live_queue.project(w.shipping,w.records)
        issues=[r for r in lines if r.issue]
        locked=[r for r in lines if r.locked or r.version[1]!="pending"]
        retry_ids={r.pid for r in issues if r.alone and not r.locked and r.version[1]=="pending"}
        candidates=[r for r in w.records if r.page_id in retry_ids and not r.manual_verified
                    and not r.erp_product and r.goods_review and not r.is_duplicate and r.tracking_no]
        if key=="control":
            notes=[]
            if "暂停" in arg:
                w.book.set_pause(True)
                notes.append("本页结束后暂停" if jobs.pause_recognition(True) else "没有在途识别")
            if "继续" in arg or "恢复" in arg:
                w.book.set_pause(False)
                notes.append("已恢复识别" if jobs.pause_recognition(False) else "没有在途识别")
            if "取消" in arg or "停止" in arg:
                w.book.set_pause(True)
                jobs.cancel_recognition()
                notes.append("已请求停止本地识别")
            if "重试" in arg:
                if candidates:
                    jobs.submit_ocr_backfill(candidates,history_db=w.history_db,existing_records=w.records)
                    notes.append(f"已提交 {len(candidates)} 张待补页，自动跳过在途与受保护页")
                else:
                    notes.append("无可重试的商品页")
            self.trace.extend(notes)
            self.show(State("，".join(notes),"仅管理顺单本地识别队列。暂停时新重试项需继续才处理。",
                       "\n".join(["识别操作",*notes,f"当前识别队列 {jobs.recognition_depth()} 张。","仅重试可调整的待补页，不会重发打印任务。"]),actions=(("继续识别",lambda:self.command("control","继续")),
                        ("取消识别",lambda:self.command("control","取消")),("查看状态",lambda:self.command("diagnose","")))))
            return
        from .intake import source_status
        context=[source_status(w)[0],f"在台 {len(lines)} 张，待核 {len(issues)} 张，打印受保护 {len(locked)} 张。",
                 f"本地 OCR 包{'可用' if find_ocr_pack_worker()[0] else '缺失'}，在途 {jobs.recognition_depth()} 张。"]
        if jobs.recognition_paused():
            context.append("已请求暂停，单页处理结束后生效。")
        if w.intake.error:
            context.append("导入出错，请在主队列检查原件状态。")
        if getattr(getattr(w,"home",None),"print_job",""):
            context.append("有一批正在核验出纸，禁止重发。")
        context.extend(f"尾号 {r.tail}　{ai_goods.reason(r.issue)}" for r in issues[:60])
        context.extend(["请先检查原页商品区或补装箱表。结果未知时请核对出纸，禁止自动补打。",
                        "本次操作记录",*self.trace[-10:]])
        title=("请在主队列预览并人工确认，助手不能发起打印" if key=="printcheck" else
               f"{len(issues)} 张待核，{len(candidates)} 张可尝试局部重读" if issues else
               "未发现已知商品异常" if lines else "当前队列为空，无法核实商品缺失原因")
        self.show(State(title,context[1]+" "+context[2],"\n".join(context),
                  actions=(("定位待核",lambda:self.command("review","")),("重试失败项",lambda:self.command("control","重试")))))
