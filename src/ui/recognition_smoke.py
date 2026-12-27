"""Isolated synthetic test only. In-memory HTTP boundary. No socket or device."""
from contextlib import contextmanager
from email.parser import BytesParser
from email.policy import default
from io import BytesIO
from pathlib import Path
import base64
import json
import secrets
import threading
import zipfile

from PIL import Image, ImageDraw, ImageFont
from ..recognition_cloud import OCR_URL, CHAT_URL

LINE="商品名称：毛巾（蓝色）购2件"


def reply_ocr(text=LINE):
    return dict(id="ocr-"+secrets.token_hex(8),object="ocr.result",created=1762790000,
                purpose="text_recognition",page_count=1,
                pages=[dict(index=0,text=f"<｜ref｜>{text}<｜/ref｜><｜box｜>[[0, 0, 999, 999]]<｜/box｜>",finish_reason="stop")],
                usage=dict(input_tokens=20,output_tokens=16,total_tokens=36))


def reply_flash():
    fields=dict(line=LINE,name="毛巾",spec="蓝色",qty=2)
    return dict(id=secrets.token_hex(8),object="chat.completion",model="deepseek-flash",
                choices=[dict(index=0,finish_reason="stop",message=dict(role="assistant",content=json.dumps(fields)))],
                usage=dict(prompt_tokens=550,completion_tokens=58,total_tokens=608))


class LocalOnly:
    def __init__(self):
        self.calls=[]
        self.answers=[]
        self.credential=secrets.token_hex(24)

    def open(self,req,timeout):
        from urllib.error import HTTPError
        assert req.full_url in (OCR_URL,CHAT_URL)
        assert req.get_header("Authorization")=="Bearer "+self.credential
        data=req.data
        if req.full_url==OCR_URL:
            path="/ocr"
            msg=BytesParser(policy=default).parsebytes(("Content-Type: "+req.get_header("Content-type")+"\r\n\r\n").encode()+data)
            purpose,file=msg.iter_parts()
            assert msg.get_content_type()=="multipart/form-data"
            assert purpose.get_param("name",header="content-disposition")=="purpose"
            assert purpose.get_payload(decode=True)==b"text_recognition"
            assert file.get_filename()=="goods.png" and file.get_content_type()=="image/png"
            assert file.get_param("name",header="content-disposition")=="file"
            png=file.get_payload(decode=True)
            doc=reply_ocr()
        else:
            path="/flash"
            body=json.loads(data)
            assert body["model"]=="deepseek-flash" and not body["stream"]
            assert body["thinking"]=={"type":"enabled"} and body["reasoning_effort"]=="low"
            assert body["response_format"]=={"type":"json_object"} and "tools" not in body
            instruction,image=body["messages"][1]["content"]
            assert image["type"]=="image_url" and instruction["type"]=="text"
            png=base64.b64decode(image["image_url"]["url"].removeprefix("data:image/png;base64,"),validate=True)
            doc=reply_flash()
        with Image.open(BytesIO(png)) as im:
            assert im.format=="PNG" and not im.info and im.width*im.height<200000
        self.calls.append((path,png))
        status,doc=self.answers.pop(0) if self.answers else (200,doc)
        response=BytesIO(doc if isinstance(doc,bytes) else json.dumps(doc).encode())
        response.status=status
        if status!=200: raise HTTPError(req.full_url,status,"test",{},response)
        return response


@contextmanager
def stub():
    yield LocalOnly()


def synthetic(path):
    import os
    from PIL.PngImagePlugin import PngInfo
    im=Image.new("RGB",(600,146),"white")
    font=ImageFont.truetype(str(Path(os.environ["SystemRoot"])/"Fonts/msyh.ttc"),38)
    ImageDraw.Draw(im).text((22,30),LINE,"black",font)
    meta=PngInfo()
    meta.add_text("Comment","LOCAL-ONLY")
    buf=BytesIO()
    im.save(buf,"PNG",pnginfo=meta)
    ns="http://schemas.microsoft.com/xps/2005/06"
    lines=[("圆通速递",20),("YT0000000000301",65),("收",155),("浙江省杭州市",190),("寄",245)]
    glyphs="".join(f'<Glyphs OriginX="10" OriginY="{y}" FontRenderingEmSize="11" UnicodeString="{s}"/>' for s,y in lines)
    with zipfile.ZipFile(path,"x",zipfile.ZIP_DEFLATED) as z:
        z.writestr("FixedDocumentSequence.fdseq",f'<FixedDocumentSequence xmlns="{ns}"><DocumentReference Source="/Documents/1/FixedDocument.fdoc"/></FixedDocumentSequence>')
        z.writestr("Documents/1/FixedDocument.fdoc",f'<FixedDocument xmlns="{ns}"><PageContent Source="Pages/1.fpage"/></FixedDocument>')
        z.writestr("Documents/1/Pages/1.fpage",f'<FixedPage Width="287" Height="491" xmlns="{ns}">{glyphs}'
                   '<Path Data="M 0,305 L 260,305 L 260,373 L 0,373 Z"><Path.Fill>'
                   '<ImageBrush ImageSource="/Documents/1/Resources/goods.png" Viewport="0,305,260,68" ViewportUnits="Absolute" '
                   'Viewbox="0,0,600,146" ViewboxUnits="Absolute"/></Path.Fill></Path></FixedPage>')
        z.writestr("Documents/1/Resources/goods.png",buf.getvalue())


def exercise(win,dest):
    from ..paths import is_isolated_smoke_test
    from ..dispatch import export_label_preview
    from .recognition import RecognitionDialog
    from .label_demo import snap
    from .thermal_smoke import wait_for
    from openpyxl import load_workbook
    from PySide6.QtWidgets import QApplication

    if not is_isolated_smoke_test() or win.records or dest.drive.upper()!="D:" or dest.exists():
        raise ValueError("需要 D 盘隔离空目录")
    dest.mkdir(parents=True)
    source=dest/"cloud-demo.xps"
    synthetic(source)
    api=win.recognition
    api.set_key(secrets.token_hex(24))
    win.load_xps_files_async([source])
    wait_for(lambda:len(win.records)==1 and not win.async_jobs.recognition_depth()
             and win.records[0].product_issue!="待补识别",45)
    assert not win.records[0].items and getattr(win.records[0],"_crop_available",False)
    assert not api.meter.status()[1]
    api.set_key("")
    dlg=RecognitionDialog(win)
    dlg.show()
    QApplication.processEvents()
    snap(dlg,dest,"12-识别设置")
    prev=api._opener
    try:
        with stub() as fake:
            api._opener=fake
            dlg.key.setText(fake.credential)
            dlg.save.click()
            assert not dlg.key.text() and not fake.calls
            dlg.single.click()
            if not dlg.busy and not dlg.item:
                dlg.inspect.click()
            wait_for(lambda:not dlg.busy,20)
            assert dlg.item and not fake.calls,dlg.message.text()
            assert not dlg.submit.isEnabled() and not dlg.consent.isChecked()
            dlg.consent.click()
            dlg.flash.click()
            snap(dlg,dest,"13-裁片授权")
            dlg.submit.click()
            wait_for(lambda:not dlg.busy,20)
            assert dlg.product and not win.records[0].items,dlg.message.text()
            snap(dlg,dest,"14-商品核对")
            assert [p for p,b in fake.calls]==["/ocr","/flash"]
            assert fake.calls[0][1]==fake.calls[1][1]==dlg.item.png
            assert b"LOCAL-ONLY" not in dlg.item.png
            dlg.accept_item.click()
            wait_for(lambda:not dlg.busy,10)
            assert win.records[0].manual_verified and not win.records[0].selected,dlg.message.text()
            dlg.remove.click()
            assert not api.key()
            assert fake.credential.encode() not in api.meter.path.read_bytes()
    finally:
        api._opener=prev
        api.set_key("")
        dlg.reject()
    file=dest/"云端替身核对.xlsx"
    rows=win.shipping.label_preview(win.history_db.load_active_pages())
    assert len(rows)==1 and not rows[0]["issue"]
    export_label_preview(rows,file)
    book=load_workbook(file,read_only=True)
    try:
        row=list(book["商品明细"].values)[1]
        assert row[4:7]==("毛巾","蓝色",2)
    finally:
        book.close()
    assert not win.history_db.list_print_batches()
    return dict(stub=True,ocr=1,flash=1,accepted=1,units=2,export_ok=True,printed=0)
