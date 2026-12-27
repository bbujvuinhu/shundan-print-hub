"""Narrow, revocable network boundary shared by manual and automatic readers."""
from uuid import uuid4

from .goods_review import match_line, validate
from .recognition_cloud import CloudError


def authorize(api,enabled):
    api.reading_token=(api.generation,uuid4().hex) if enabled and api.key() and api.meter.status()[0].mode else None
    return api.reading_token


def unavailable(api):
    if not api:
        return "请在识别设置应用密钥、在线模式和 AI 读写授权"
    try:
        if not api.meter.status()[0].mode:
            return "纯离线。需联网时在识别设置选择在线模式并授权"
        if not api.key():
            return "本次无密钥。重开后请在识别设置重新填入密钥并授权"
    except Exception:
        return "识别设置不可读，请检查数据目录"
    return "未授权商品。请在识别设置勾选 AI 读写并应用。专用 OCR 授权不含右键或批量 Flash"


def skip_reason(page,api):
    if getattr(page,"size_block",None):
        return "跨行规格只在本机核对，请核对分项和合计"
    if page.note:
        return "本机 OCR 或图片位置待核，请查看原件并运行本机自测"
    goods=page.goods()
    if len(goods)!=1:
        return "多处商品行，无法单独裁切，请本机核对" if goods else "没有可靠商品行，请查看原件或本机自测"
    word=goods[0]
    if not page.crop:
        return "未分离出安全单行图片，文字层或遮盖不确定时请本机核对"
    if len(page.crop)>250000:
        return "裁片超过 250000 字节，请本机核对"
    if not match_line(page.visible) or word.text!=page.visible or not .90<=word.score<=1 or not 180<=word.box[1]<865:
        return "商品格式、位置或置信度不满足发送条件，请核对原件"
    if word.score>=.95 and api.meter.status()[0].mode==1 and match_line(page.visible)["qty"].isdigit():
        return "智能混合优先用清晰原文，需联网核对时请应用云端优先"
    return "授权或页面状态已变，请重新核对"


class Permission:
    def __init__(self,api,token,stop,current):
        self.current=current
        self.api,self.token,self.stop=api,token,stop

    def is_set(self):
        return self.stop.is_set() or self.api.reading_token!=self.token or self.api.generation!=self.token[0] or not self.current()

    def wait(self,seconds):
        return self.stop.wait(seconds) or self.is_set()


def corroborate(page,api,token,stop,*,current=lambda:True):
    if (not token or not page.crop or page.note or len(page.goods())!=1 or
            len(page.crop)>250000 or not api.key() or not api.meter.status()[0].mode):
        return None,"",""
    check=Permission(api,token,stop,current)
    word=page.goods()[0]
    local=match_line(page.visible)
    if (not local or word.text!=page.visible or not .90<=word.score<=1 or check.is_set()
            or not 180<=word.box[1]<865):
        return None,"",""
    missing_count=not local["qty"].isdigit()
    if not missing_count and word.score>=.95 and api.meter.status()[0].mode!=2:
        return None,"",""
    # One ordinary authorization permits one Flash verification. Located OCR
    # stays behind the separate, explicit preview and consent action.
    if check.is_set():raise CloudError("授权失效")
    answer=api.verify(page.crop,cancel=check,generation=token[0],fast=True)
    if check.is_set():raise CloudError("授权失效")
    return approved_item(page,answer),"Flash",""


def approved_item(page,answer):
    word=page.goods()[0]
    missing_count=not match_line(page.visible)["qty"].isdigit()
    item=validate(answer["line"] if missing_count else word.text,page.visible,answer)
    if missing_count:
        # A model alone cannot establish how many units were printed.
        item.quantity=None
        item.unit=""
        item.text=page.visible
    return item
