"""Only a complete allowed request can reach a picking preview."""
from dataclasses import dataclass
import re

from .ai_tasks import TaskError, UNSAFE, normalize, _consume, _LINKS, _OUTPUT, _SORT_WORDS

MULTI = r"合并|合到一起|合在一起|多批|跨批|几批|各批|[两二三四五六七八九十\d]批|批次|拣货顺序"
LEXICON = (_LINKS + " " + _OUTPUT + " " + _SORT_WORDS +
           " 打开 想要 麻烦你 几 这几个 以上 之后 接着 两次 一并 归并 结合 合并成 集中 相同的商品 优先顺序 进行合并 分拣 明细 多个 这一批 那一批 你 能 吗 升序 优先表 帮忙 我 这些 这 那 几个 两个 三个 四个 两 二 三 四 五 六 七 八 九 十 多 各 所有 "
           "批 批次 跨批 跨 早班 晚班 选择 选择好 选 选定 范围 核对 先看 看 看看 显示 合并 合到一起 "
           "合在一起 合起来 合成 统一 一起 汇总 统计 数量 总共 多少 包 包裹 件 件数 汇总表 "
           "生成一份 排 出一份 出 拣货 配货 备货 清单 单 路线 预览 打印预览 预览打印 只看 不调序 不改队列 "
           "同一个款 同样 同 同一 款 合并同款 放一块儿 优先表 优先级表 路径 常用 确认 确认过 已确认 "
           "表格里 再按 然后按 自然顺序 原顺序 上次 刚才 上一步 继续 沿用 复用 规则 试试 "
           "对 根据 以及 并把 返回 生成后 排完 后 先按 按照 还能 能不能 给出 帮 比如 接下来 合拢 可编辑")


@dataclass(frozen=True)
class Intent:
    action: str
    table: bool | None = None
    word: bool = False
    preview: bool = False
    count: int = 0
    all_waves: bool = False
    names: tuple = ()
    clarify: bool = False
    only: bool = False


def is_multi(text):
    return bool(re.search(MULTI, normalize(text))) and not re.fullmatch(r"查看批次导出|预览导出|查批次导出|这个批次导出齐了吗", normalize(text))


def parse(text):
    t = normalize(text)
    if not t or len(text) > 256 or UNSAFE.search(t):
        raise TaskError("指令未执行。只支持本地拣货、预览、报告和撤销。")
    for key, pattern in (
        ("undo", r"(?:请|帮我)?(?:撤销|撤回|取消|还原)(?:上次|刚才|本次)?的?(?:合并|排序|调序|队列|原序)*"),
        ("issues", r"(?:帮我|检查|查看|请|核对|打开|定位|跳到|找到|第一个|第一张|首张|所有|一下|缺|没|为什么|有|的|商品|信息|异常|待核|问题|面单|这批|原因|隔离|单)+"),
        ("preview", r"(?:请|帮我|看|查看|打开|刚才的|的|再)*(?:打印预览|预览打印)"),
        ("word", r"(?:请|帮我|把|将|刚才|上次|刚刚|上一步|结果|的|再|也|给我|一份|写成|做成|生成|出|输出|导出|为|仅|重试|拣货单|队列|一张|可编辑)*(?:word|world|docx|报告)+(?:给我)?"),
        ("apply", r"(?:确认|继续|按刚才的预览)(?:应用|执行|调整|合并|排序|调序|队列|这个顺序)*(?:再生成word报告)?"),
    ):
        if re.fullmatch(pattern, t) and (key != "issues" or re.search("异常|待核|问题|缺|没有|隔离", t)):
            return Intent(key, word="word" in t)
    if re.search("打印(?!预览)", t.replace("预览打印", "").replace("未打印", "")):
        raise TaskError("只能打开打印预览，不会实打或发货。")
    if re.search("今天|本日|今日|昨天|未打印以外|当前页|原顺序|按行序|表中顺序|先店铺|先平台|先货号", t):
        raise TaskError("多批范围按左侧选择确定。单日与其他规则请使用原队列。")
    if re.search("降序|从大到小|表中顺序|表格顺序|行序|店铺排序|按货号|按规格|按商品", t):
        raise TaskError("合并拣货按货号优先表、同款聚合。其他规则请用单批队列。")
    if not re.search(r"合并|合到一起|合在一起|合起来|拣货|汇总|统计|排|调序|聚合|同款|沿用|刚才|预览", t):
        raise TaskError("请说「合并所选批次，同款聚合」或使用下方示例。")
    if re.search(r"(?:报告|word|docx).*(?:再|然后).*(排序|调序)", t):
        raise TaskError("请先预览排序，再按结果生成报告。")
    counts = re.findall(r"([两二三四五六七八九十]|\d+)个?批", t)
    if len(set(counts)) > 1:
        raise TaskError("请核对批次数量，按勾选范围试排。")
    lookup = dict(zip("两二三四五六七八九十", (2, 2, 3, 4, 5, 6, 7, 8, 9, 10)))
    n = (lookup.get(counts[0]) or int(counts[0])) if counts else 0
    if counts and n < 1:
        raise TaskError("批次至少选一批。")
    _consume(re.sub(r"\d+(?=个?批)", "多", t), LEXICON)
    names = tuple(x for x in ("早班", "晚班") if x in t)
    table = bool(re.search("优先|表格|这张表|按表|此表", t))
    natural = "自然顺序" in t
    return Intent("plan", True if table else False if natural else None,
                  bool(re.search("word|world|报告|docx", t)),
                  "打印预览" in t or "预览打印" in t, n, bool(re.search("所有|全部", t)), names,
                  table and natural, bool(re.search("只看|只预览|仅预览|不执行|不改队列|不调序|不移动|试排", t)))
