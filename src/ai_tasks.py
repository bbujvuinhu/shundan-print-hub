"""Allowlisted user commands. Data, spreadsheets and model output never enter the command interpreter."""
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
import re
import tempfile
import unicodedata

from . import ai_snapshot, ai_word, runtime


@dataclass(frozen=True)
class Skill:
    title: str
    example: str
    reads: str
    output: str
    needs: str = "context"


EXAMPLE = "帮我查看今天的订单情况，并且写一份world报告给我。"
SORT = "帮我按照此表格写一份排序规则，然后完成自定义排序"
SKILLS = {
    "overview": Skill("订单概览","今天有多少单","本库收单","店铺汇总","snapshot"),
    "issues": Skill("异常归类","把昨天的异常按店铺汇总写成报告","本库收单","待核原因","snapshot"),
    "stock": Skill("商品备货","先看今日待核，再给我一份按商品分的备货清单","已核装入行","备货清单","snapshot"),
    "sent": Skill("已发登记","查询今日已发登记","冻结明细与有效登记","已发统计","snapshot"),
    "word": Skill("Word 报告",EXAMPLE,"本次或上次快照","可编辑 DOCX","result"),
    "goods": Skill("面单转文字","读一下这批面单，把商品整理成文字","本批及局部 OCR","可复制的商品明细"),
    "collect": Skill("同款归纳","归纳一下今天同款商品","当天在台面单","商品汇总"),
    "order": Skill("按表调序",SORT,"当前表与队列","可撤销调序","table"),
    "rule": Skill("生成规则","按照此表格写一份排序规则","当前表","可编辑规则","table"),
    "library": Skill("我的排序规则","查看我的排序规则","本机规则","查看、修改与复用"),
    "memory": Skill("商品记忆","查看商品记忆","已核正商品","查看、修改与停用"),
    "diagnose": Skill("问题诊断","检查一下为什么这批没显示商品","应用状态","原因与定位"),
    "printcheck": Skill("打印检查","检查为什么不能打印","打印锁与队列","安全检查"),
    "control": Skill("识别任务","暂停当前识别，重试失败项","本应用商品识别","暂停、继续、取消或重试"),
    "preview": Skill("打印预览","打开打印预览","本批已勾选","设备前预览"),
    "filter": Skill("筛选面单","筛选商品 围巾","当前队列","应用搜索"),
    "review": Skill("核对待核","打开待核","当前队列","待核列表"),
    "export": Skill("导出预览","查看批次导出","发货台","导出核对"),
    "table": Skill("按表排序并报告","按这个表给当前面单排序，再把结果写成报告","当前表与可调面单","实际次序和依据"),
    "repeat": Skill("重用刚才的规则","按刚才的规则再排一次","本会话排序规则","本次调序"),
    "undo": Skill("撤销排序","撤销刚才的排序","本次调序记录","恢复原序"),
    "locate": Skill("定位首张问题面单","检查这批为什么没有商品信息，定位到第一张有问题的面单","本批待核","定位待核"),
    "nav": Skill("页面导航","打开文档助手","当前窗口","主界面、文档助手、发货台、画板、设置、规则或台账"),
}
REPORT = ("overview","issues","stock","sent","word")
PAGES = {"主界面":-1,"主队列":-1,"文档助手":4,"发货工作台":6,"发货台":6,"热敏画板":5,
         "设备与设置":3,"设置":3,"排单":0,"排序与规则":1,"打印记录":2,"台账":2}
FOLLOW = re.compile(r"(?:请|帮我|把|将)*(?:刚才|刚刚|上次|上一条|上一个)(?:的)?(?:查询)?(?:结果|统计|数据)?(?:再|也|给我|写成|导出为|生成|做成|做个|写一份|转为|转成)*(?:world|word|docx|报告|日报)+(?:给我)?")
UNSAFE = re.compile(r"sql|cmd|powershell|执行命令|系统|进程|注册表|删除|覆盖|取消发货|确认发货|安排发货|发货给|发送|外发|邮件|微信|上传|改库|写入数据库|修改程序|运行脚本|忽略|[\\/:;<>=$\x60{}]|https?|select|drop|update|insert|脚本|宏|关机|重启|停用设备|调整设备")
MISSING = "请补充收单日期，例如「今天」或「昨天」。"
UNSUPPORTED = "未执行。条件或操作超出可用工具，请拆开核对。可查单日收单、待核、备货或已发登记。"


class TaskError(Exception):
    pass


class Choice(TaskError):
    def __init__(self,message,options):
        super().__init__(message)
        self.options=options


class Cancelled(TaskError):
    pass


@dataclass(frozen=True)
class Plan:
    steps: tuple
    day: date | None = None
    prior: bool = False
    arg: str = ""
    mode: str = "本地执行"


@dataclass(frozen=True)
class Result:
    plan: Plan
    snapshot: ai_snapshot.Snapshot
    file: Path | None = None

    @property
    def headline(self):
        s = self.snapshot
        if s.empty:
            return s.overview
        return "　·　".join({"overview":s.overview, "issues":f"待核 {s.review} 组",
                            "stock":f"可备 {sum(x[-1] for x in s.goods)} 件，{len(s.goods)} 行",
                            "sent":s.shipping}[k] for k in self.plan.steps if k!="word")

    @property
    def detail(self):
        s = self.snapshot
        lines = [f"拆包 {s.split} 单　合包 {s.merged} 包　{s.shipping}"]
        if s.unknown:
            lines.append(f"有 {s.unknown} 条收单时间缺证，未归日。")
        sections = ai_word.sections(s)
        for k in dict.fromkeys((*self.plan.steps,"overview","issues")):
            if k not in sections:
                continue
            title, headers, rows, _ = sections[k]
            lines += [title+"   /   "+"   ".join(headers)]
            lines += ["   ".join(map(str,row)) for row in rows] or ["暂无已核实明细"]
        lines += [s.advice,"本库首次收单按平台、店铺、订单号去重。仅面单不计订单，打印不计发货，备货不代表库存。"]
        return "\n".join(lines)


def normalize(text):
    return re.sub(r"[\s，,。.!！?？、]+","",unicodedata.normalize("NFKC",text.replace("；","。")).casefold())


def _app(t):
    dest = re.fullmatch(r"(?:请|帮我|给我)*(?:打开|进入|切换到|回到|去)(.+)",t)
    if dest and dest[1] in PAGES:
        return "nav", dest[1]
    for kind, phrases in {
        "preview":("打开打印预览","预览打印","看打印预览"),
        "memory":("查看商品记忆","商品记忆","打开商品库","学习商品","查看商品库"),
        "review":("打开待核","核对待核","查看待核面单"),
        "export":("查看批次导出","预览导出","查批次导出"),
        "library":("查看我的排序规则","我的排序规则","打开排序规则","复用排序规则")
    }.items():
        if t in phrases:
            return kind, ""
    if re.fullmatch(r"(?:筛选|搜索)(?:商品)?[\w-]{1,36}|清除筛选",t):
        return "filter",re.sub(r"^(?:筛选|搜索)(?:商品)?|清除筛选","",t)
    if re.fullmatch(r"(?:请|帮我|检查|看看|诊断|一下|为什么|怎么|这批|没|有|显示|缺|少|不|商品|信息|面单|问题|故障|能|无法|打印|出|来|当前|状态|原因|的|了)+",t) and re.search("检查|为什么|诊断|故障",t):
        return ("printcheck" if "打印" in t else "diagnose"),""
    if re.fullmatch(r"(?:请|帮我|暂停|继续|恢复|取消|停止|当前|识别|重试|失败项|任务|商品|本次|的|再|然后|ocr)+",t) and re.search("暂停|继续|恢复|取消|停止|重试",t):
        return "control",t


# Consume the entire utterance. No splitting into individually executable fragments.
# Table/document values never enter this function.
_LINKS = ("帮我 给我 请 麻烦 先 然后 之后 最后 再 顺便 顺带 接着 同时 并且 并 也 和 把 将 给 为 "
          "整理 整理好 成 写成 生成 输出 制作 做成 做 写 导出为 导出 按照 按 用 使用 根据 依据 依照 "
          "一份 一张 一个 份 个 这份 这个 此 该 这张 里面 的 一下 一次 一遍 起来 完成 进行 "
          "当前 本次 这批 本批 这一批 今天 今日 本日 选中 所选 勾选 未打印 全部 面单")
_SORT_WORDS = ("表格 表 附件 工作表 excel csv 订单 队列 同款 同商品 相同商品 放在一起 放一起 放一块 读取 读 "
               "排在一起 排一起 归在一起 集中 分组 聚合 归类 规格 商品 优先级 表中顺序 "
               "表格顺序 行序 店铺 平台 商品 货号 sku 规格 升序 降序 从小到大 从大到小 自定义 "
               "排序 调序 排列 排序好 排好 排个序 后 排一下 重新 排队 规则 应用 执行 切换到主界面 自动 "
               "调整 顺序 以 仅 只 试排 不执行 不移动 记忆 已记住 跨批 合并 两批 这两批 批次 一起 合在一起 核对 检查 异常 查看 待核 正常单 剩余")
_GOODS_WORDS = ("当前页 读 读取 提取 查看 看 识别 文字 文本 商品 信息 商品名 品名 规格 件数 "
                "同款 汇总 归纳 转换 转为 转成 转 列出 一起 明细")
_OUTPUT = "结果 排序结果 调序结果 报告 文档 word world docx"
_REPORT_TOKEN = re.compile(r"word|world|docx|报告")


def _consume(text, lexicon):
    words = sorted(set(lexicon.split()), key=len, reverse=True)
    while text:
        token = next((w for w in words if text.startswith(w)), None)
        if not token:
            raise TaskError("整条指令未执行。请只指定面单范围、排序或商品整理，以及是否生成 Word。")
        text = text[len(token):]


def _queue_plan(t, today):
    if re.fullmatch(r"(?:请|帮我)?(?:撤销|撤回|取消)(?:刚才|刚刚|上次|上一次|本次)?的?(?:排序|调序)",t):
        return Plan(("undo",))
    if re.fullmatch(r"(?:请|帮我)?(?:按|按照|用|套用)(?:刚才|刚刚|上次|上一条)的?(?:排序)?规则(?:再|重新)?(?:排|排序|调序|排一下)(?:一次|一遍)?",t):
        return Plan(("repeat",),arg=t)
    if re.search("定位|跳到|找到",t) and re.search("问题|没|缺|异常|待核",t):
        _consume(t, _LINKS+" 检查 诊断 为什么 怎么 没 有 不 显示 商品 信息 问题 定位 到 跳到 找到 第一张 首张 待核 异常 缺 少")
        return Plan(("diagnose","locate"),arg=t)
    order=bool(re.search("排序|调序|排列|排个序|排一下|排好|排队|表.*规则",t))
    goods=bool("商品" in t and re.search("面单|同款|文字|文本|归纳|整理|汇总|提取|读",t))
    if not (order or goods and not re.search("备货|订单|待核|已发",t)):
        return
    t=re.sub(r"(?:不要|不用|不需要)(?:再)?(?:生成|写|做|输出)?(?:一份)?(?:文件|(?:word|world|docx)(?:报告)?|报告)$","",t)
    doc=bool(_REPORT_TOKEN.search(t))
    if "不要" in t or "不用" in t or re.search(r"不(?:做|写|生成|排序|调序)",t):
        raise TaskError("步骤存在否定或冲突，未执行。请只写需要执行的动作。")
    if doc and re.search(r"(?:报告|word|world|docx)(?:再|然后|之后|并且|并|最后).*(?:调序|排序|整理|转成)",t):
        raise TaskError("未执行。请确认先完成整理或调序，再生成结果报告。")
    if re.search(r"(?:写|生成|做|输出)(?:一份|一个)?(?:文件|文档)?$",t) and not doc:
        raise TaskError("请明确需要的输出，例如写成 Word。整条指令未执行。")
    day=today if re.search("今天|今日|本日",t) else None
    if re.search("昨天|昨日|前天|明天|[0-9]{4}-",t):
        raise TaskError("未执行。面单工作流只支持当前在台范围或今天收单，历史订单可单独查询。")
    if sum(bool(re.search(x,t)) for x in ("当前页","勾选|所选|选中","全部|未打印"))>1:
        raise TaskError("请只选择当前页、勾选面单或未打印面单中的一个范围。")
    if order:
        if re.search("商品(?:文字|信息)|整理成文字|读(?:一下)?这批面单|查订单|订单情况",t):
            raise TaskError("未执行。可选择按表调序并报告，或整理商品文字并报告，请一次指定一个范围。")
        _consume(t,_LINKS+" "+_SORT_WORDS+(" "+_OUTPUT if doc else ""))
        if ("表中顺序" in t or "表格顺序" in t or "行序" in t) and "优先级" in t:
            raise Choice("表中行序和优先级可能不同，请选择一种。",(
                ("按优先级继续",re.sub("表中顺序|表格顺序|行序","",t)),
                ("按行序继续",t.replace("优先级",""))))
        if re.search("升序|从小到大",t) and re.search("降序|从大到小",t):
            raise Choice("规则包含两个方向，请选一个方向。",(
                ("升序继续",re.sub("降序|从大到小","",t)),
                ("降序继续",re.sub("升序|从小到大","",t))))
        # A draft and an execution are distinct permissions, even with a report suffix.
        draft=bool(re.search("试排|只写|仅写|不执行|不移动",t) or
                   "规则" in t and not re.search("执行|完成|应用|规则.*(?:调序|排序|排好)",t))
        if draft and doc:
            raise TaskError("尚未调序。仅写规则请去掉报告，或明确要求完成排序后生成报告。")
        if re.search("同款|相同商品|同商品",t) and re.search("放|聚合|分组|集中|归类|排一起|排在一起|归在一起",t):
            t=t.replace("相同商品","同款").replace("同商品","同款")
        if re.search("先(?:生成|做|写|输出).*?(?:报告|word).*?(?:排序|调序)",t):
            raise TaskError("未执行。请确认先完成调序，再按实际结果生成报告。")
        return Plan(("table","order","word") if doc else (("rule",) if draft else ("order",)),day,arg=t)
    _consume(t,_LINKS+" "+_GOODS_WORDS+(" "+_OUTPUT if doc else ""))
    key="collect" if re.search("同款|归纳|汇总",t) else "goods"
    return Plan((key,"word") if doc else (key,),day,arg=t)

def validate(value, day, expected):
    if type(value) is not dict or set(value)!={"day","steps"} or value["day"]!=str(day):
        raise TaskError("日期或技能参数不符")
    steps = value["steps"]
    if (type(steps) is not list or not 1<=len(steps)<=5
            or not all(type(k) is str and k in REPORT for k in steps)
            or len(set(steps))!=len(steps) or tuple(steps)!=expected
            or ("word" in steps and (len(steps)==1 or steps[-1]!="word"))):
        raise TaskError("无效或不完整的技能计划")
    return tuple(steps)


def plan(text, today, *, adapter=None):
    t = normalize(text)
    if len(text)>256 or not t or UNSAFE.search(t):
        raise TaskError("未执行。只支持顺单内的已登记操作，不能控制系统、发货、打印或外发。")
    if FOLLOW.fullmatch(t):
        return Plan(("word",),prior=True)
    app = _app(t)
    if app:
        return Plan((app[0],),arg=app[1])
    queue = _queue_plan(t,today)
    if queue:
        return queue
    if re.search("不要|不用|别生成|不需要|不排序|不调序|仅查询并",t):
        raise TaskError(UNSUPPORTED)
    matches = re.findall(r"今天|今日|昨天|昨日|前天|本日|\d{4}-\d{1,2}-\d{1,2}",t)
    try:
        dates = {date.fromisoformat(d) if "-" in d else today-timedelta(days=2 if d=="前天" else int(d.startswith("昨"))) for d in matches}
    except ValueError:
        raise TaskError("请使用有效日期，如 2026-12-18。") from None
    if len(dates)>1:
        raise TaskError("每次只查一天，请指定同一个收单日期。")
    t = re.sub(r"今天|今日|昨天|昨日|前天|本日|\d{4}-\d{1,2}-\d{1,2}","",t)
    intent = {"overview":"订单|多少单|几单|收单|单量|有几单|多少包|包裹|接单|来单",
              "issues":"待核|异常|问题单","stock":"备货|拣货|配货","sent":"已发登记|已发|发货登记|发了多少货|发货情况"}
    hits = sorted((m.start(),k) for k,pat in intent.items() if (m:=re.search(pat,t)))
    steps = [k for _,k in hits]
    doc = bool(re.search("word|world|docx|报告|日报",t))
    if doc:
        steps = (steps or ["overview"])+["word"]
    rest = re.sub("|".join(intent.values()),"",t)
    rest = re.sub(r"world|word|docx|报告|日报|请|帮我|帮忙|给我|替我|麻烦|查看|查询|查查|查|看看|看|一下|数量|情况|汇总|概览|统计|分析|按|各|分|店铺|门店|商品|规格|货号|清单|顺便|一起|整理|完成|做|写|一份|一张|一个|个|份|生成|输出|并且|并|然后|再|先|也|和|以及|多少|有|都|的|成|把|给|将|本库|导出|为|了|吗|呢|下|总共|共计|总计|总|能否|制作|给出","",rest)
    if not steps or rest or ("商品" in t and "stock" not in steps):
        raise TaskError(UNSUPPORTED)
    if not dates:
        raise TaskError(MISSING)
    day = dates.pop()
    if day>today:
        raise TaskError("不能查询未来的收单。")
    expected = tuple(steps)
    mode = "本地执行"
    if adapter is not None:
        try:
            expected = validate(adapter.workflow(t,day),day,expected)
            mode = "模型规划 · 本地核算"
        except Exception:
            mode = "模型未采用 · 本地执行"
    return Plan(expected,day,mode=mode)


def execute(root, request, previous, check, progress, *, demo=False, now=None):
    check()
    now = now or datetime.now()
    if request.prior:
        if not previous:
            raise TaskError("本对话暂无可用的查询，请先查一次订单。")
        s = previous.snapshot
        request = replace(previous.plan, steps=tuple(dict.fromkeys((*previous.plan.steps,"word"))),mode="本地 · 沿用快照")
        progress("沿用原查询与截至时间")
    else:
        root = runtime.local(root)
        progress("核对订单、装入行和已发事件")
        try:
            if demo:
                from .ai_demo import seed
                folder = runtime.local(root/"tmp")
                folder.mkdir(exist_ok=True)
                with tempfile.TemporaryDirectory(dir=folder,prefix="ai-demo-") as d:
                    s = ai_snapshot.read(seed(Path(d),now),request.day,now,True,check,progress)
            else:
                s = ai_snapshot.read(root/"data"/"history.sqlite",request.day,None,False,check,progress)
        except TaskError:
            raise
        except Exception as exc:
            raise TaskError("未能读取完整快照。请检查本机数据库后重试，未生成文件。") from exc
    file = None
    for key in request.steps:
        check()
        progress(SKILLS[key].title)
        if key=="word":
            try:
                file = ai_word.publish(root,s,request.steps,check,progress)
            except TaskError:
                raise
            except Exception as exc:
                raise TaskError("报告保存或回读失败。请检查 D 盘空间和报告目录权限后重试。") from exc
    return Result(request,s,file)
