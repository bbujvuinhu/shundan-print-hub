"""Narrow, revocable network boundary shared by manual and automatic readers."""
from uuid import uuid4

from .goods_review import match_line, validate
from .recognition_cloud import CloudError


def authorize(api,enabled):
    api.reading_token=(api.generation,uuid4().hex) if enabled and api.key() and api.meter.status()[0].mode else None
    return api.reading_token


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
    text=word.text
    method="Flash"
    box=""
    if not local["qty"].isdigit():
        # Never fill a missing quantity from a remote model alone.
        text,coords=api.located_ocr(page.crop,cancel=check,generation=token[0])
        validate(text,page.visible)
        box=str(coords)
        method="专用 OCR＋Flash"
    elif word.score>=.95:
        return None,"",""
    if check.is_set():raise CloudError("授权失效")
    answer=api.verify(page.crop,cancel=check,generation=token[0],fast=True)
    item=validate(text,page.visible,answer)
    if check.is_set():raise CloudError("授权失效")
    if not local["qty"].isdigit():
        item.quantity=None
        item.text=page.visible
    return item,method,box
