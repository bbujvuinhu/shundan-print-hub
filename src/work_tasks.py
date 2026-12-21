"""本地意图只产生筛选、定位、检查或预览。没有提交与外发操作。"""
from dataclasses import dataclass
import re

from .dispatch import translate_rule


@dataclass(frozen=True)
class Task:
    op: str = "choose"
    value: str = ""
    rule: tuple = ()


ISSUES = {
    "同号跨店": ("跨店", "同运单跨", "共同来源", "店铺、平台"),
    "重复明细": ("重复明细", "完全重复"),
    "拆包缺分摊": ("拆单", "子件及分摊"),
    "合包缺分摊": ("合包缺",),
    "缺少品名": ("缺品名", "商品名或数量", "无商品", "未印商品"),
    "件数不明": ("正整数件数", "缺件数", "件数缺失"),
    "规格冲突": ("商品规格",),
    "待关联": ("待关联", "未唯一关联"),
    "其他待核": (),
}
GUIDE = {
    "同号跨店": "同号不能决定归属。核实平台原单与发货店铺，排除错误关联后再核对。",
    "重复明细": "相同明细不能累加。查原订单的明细号，确认重复后才可排除该行。",
    "拆包缺分摊": "购买量不能当作每包装入数。请补同一订单每个包裹的实装量。",
    "合包缺分摊": "需要各订单在本包内的实装量。补装箱表，不按订单总量推算。",
    "缺少品名": "缺商品名或编码。按同店原单补商品明细，空白处不猜填。",
    "件数不明": "缺本包件数。核实装箱记录或局部重读，不默认填 1。",
    "规格冲突": "核对实物及原订单的商品、编码和规格。件数相同也不能替选。",
    "待关联": "先核对来源、运单与包裹号，补对应面单或装箱表。",
    "其他待核": "对照原件核正。没有依据时保留待核。",
}


def reason(p):
    if not p["issue"]:
        return "可入批"
    if p.get("orphan"):
        return "待关联"
    for title, keys in ISSUES.items():
        if any(k in p["issue"] for k in keys):
            return title
    return "其他待核"


def interpret(message, waves=(), current=""):
    text = re.sub(r"\s+", "", message).strip("！。?？!")
    text = re.sub(r"^(?:请|帮我|麻烦|能否|给我)+", "", text)
    text = re.sub(r"(?:吧|一下|好吗|可以吗)$", "", text)
    match = re.fullmatch(r"(?:把|将)?([一-鿿a-zA-Z0-9\-、/]{1,35}?)(?:排在前面|排到前面|放在最前面|排最前)",text)
    if match and not re.search(r"打印|导出|删除|发货|取消|执行",match[1]):
        return Task("priority", match[1])
    if text in ("备货","备货明细","商品备货","要备多少货","这批备多少件"):
        return Task("stock")
    if text in ("待打印","查看待打印","哪些还没打印","还有多少包待打印"):
        return Task("waiting")
    if re.fullmatch(r"(?:查一下|查查|看看|查看|统计|查询|汇总)?(?:今天|今日)(?:的|一共)?"
                    r"(?:(?:已发|发出|发货|发)(?:了)?多少(?:货|单|件|包|订单|包裹)?|发货量|发货汇总|已发明细|已发货量|已发汇总)"
                    r"(?:[？?，,]?根据实际台账汇总订单、商品及件数)?",text):
        return Task("today")
    if re.fullmatch(r"(?:这批|这批单|本批|当前批次|这批包裹)?(?:还)?(?:有|查|看|查看|看看|检查|只看|核对)?"
                    r"(?:哪些|什么|多少|全部|所有)?(?:订单|包裹|单|包)?(?:问题|异常|待核|被拦截|没法发|不能发|没核对)"
                    r"(?:的|包|包裹|订单|单子|单|吗)*|为什么(?:这|有)?\d*(?:个)?(?:包|包裹|订单|单)(?:还)?不能发", text):
        return Task("issues")
    labels = ("同号跨店|跨店冲突|跨店|跨店铺|同运单跨店|多店同号", "重复明细|重复行|明细重复|重复",
              "拆包缺分摊|拆单|拆包|缺分摊", "合包缺分摊|合包", "缺少品名|缺品名|无品名|缺商品",
              "件数不明|缺件数|无件数|缺数量", "规格冲突|规格不符|规格不同", "待关联|未匹配")
    for title, aliases in zip(ISSUES, labels):
        if re.fullmatch(r"(?:筛选|只看|找出|看下|查看|看看|查|只要|看|核对|只显示)?(?:" + aliases +
                        r")(?:的|问题|异常|包裹|单子|订单|单)*", text):
            return Task("issues", title)
    if re.fullmatch(r"(?:这张表|这个表|这份表|装箱表|新表|补表|新装箱表|这份装箱表)(?:格)?(?:能|可以)?(?:补齐|补充|补|预览|差异|看)?"
                    r"(?:哪些|什么|哪几|多少)?(?:单|包|订单|包裹|字段|明细)?|预览补表|补装箱表", text):
        return Task("supplement")
    if re.fullmatch(r"(?:这批|本批|当前|这个|这次|检查|查看|核对)?(?:批次)?(?:的)?(?:是否)?"
                    r"导出(?:状态|结果|完整|全|齐|完|好|成功|失败|缺失|完成|清单)(?:了)?(?:吗|没有|没)?"
                    r"|(?:还)?(?:有哪些|哪些|哪里)(?:漏导|没导出|导出失败|批次没导出|批次导出失败)", text):
        return Task("status")
    if text in ("撤销排序", "撤销预览", "恢复原序"):
        return Task("undo")
    if text in ("下一包", "下一组", "保留待核"):
        return Task("next")
    wave = next((w for w in sorted(waves, key=len, reverse=True) if w and text.startswith(w)), "")
    body = text[len(wave):].lstrip("，,、")
    body = re.sub(r"^(?:当前批次|这批|试排|预览|优先把|把)", "", body)
    body = re.sub(r"(?:排序|排列|排一下|排)$", "", body).replace("急件", "加急").replace("加急在前", "加急优先")
    try:
        rule = tuple(translate_rule(body))
    except ValueError:
        return Task()
    if not wave and not current:
        return Task("choose", rule=rule)
    return Task("sort", wave or current, rule)
