"""Exercise the real single-page reader and commit against a disposable synthetic XPS."""
from io import BytesIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from PIL import Image, ImageDraw, ImageFont

from . import desk_queue, reader, runtime
from .history_db import HistoryDB
from .mdparse import parse_file
from .recognition_cloud import CloudError

LINE="商品名称：毛巾（蓝色）购2件"


def _fixture(path):
    im=Image.new("RGB",(600,146),"white")
    font=ImageFont.truetype(str(Path(os.environ["SystemRoot"])/"Fonts/msyh.ttc"),32)
    ImageDraw.Draw(im).text((22,30),LINE,"black",font=font)
    buf=BytesIO()
    im.save(buf,"PNG")
    ns="http://schemas.microsoft.com/xps/2005/06"
    labels=[("圆通速递",20),("YT0000000000301",65),("收",155),("寄",245)]
    glyphs="".join(f'<Glyphs OriginX="10" OriginY="{y}" FontRenderingEmSize="11" UnicodeString="{s}"/>' for s,y in labels)
    with ZipFile(path,"x",ZIP_DEFLATED) as z:
        z.writestr("seq.fdseq",f'<FixedDocumentSequence xmlns="{ns}"><DocumentReference Source="/d.fdoc"/></FixedDocumentSequence>')
        z.writestr("d.fdoc",f'<FixedDocument xmlns="{ns}"><PageContent Source="page.fpage"/></FixedDocument>')
        z.writestr("page.fpage",f'<FixedPage Width="287" Height="491" xmlns="{ns}">{glyphs}'
                   '<Path Data="M 0,305 L 260,305 L 260,373 L 0,373 Z"><Path.Fill>'
                   '<ImageBrush ImageSource="/goods.png" Viewport="0,305,260,68" ViewportUnits="Absolute" '
                   'Viewbox="0,0,600,146" ViewboxUnits="Absolute"/></Path.Fill></Path></FixedPage>')
        z.writestr("goods.png",buf.getvalue())


def run(api,token,cancel):
    if (not runtime.formal() or not token or api.reading_token!=token or
            api.meter.status()[0].mode!=2 or cancel.is_set()):
        raise CloudError("未调用，请先应用云端优先及 AI 读写授权")
    temp=runtime.local(api.meter.path.parent.parent/"tmp")
    temp.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=temp,prefix="goods-check-") as folder:
        path=Path(folder)/"check.xps"
        _fixture(path)
        with HistoryDB(path.with_suffix(".sqlite")) as db:
            desk_queue.install(db)
            reader.install(db)
            rec,=parse_file(path,enable_ocr=False)
            db.record_received_batch([rec])
            ver=db.pending_document_page(rec.page_id)
            # Only the approved one-call fixture can pass. Never escalate to paid OCR.
            sheet=reader.inspect(rec)
            if not ver or rec.items or sheet.visible!=LINE or not sheet.crop or sheet.note:
                return "右键自检失败 · 请求 0 次 · 本机未完整识别并裁出合成商品，请先运行本机自测"
            result=reader.read(rec,ver,reader.Query(),None,True,cancel,api=api,token=token,db=db)
            detail=result.trace()+" · "+result.cloud_status
            if result.reason or not result.proposed or result.cloud_token!=token:
                return "右键自检失败 · "+detail
            if cancel.is_set() or api.reading_token!=token:
                return "右键自检失败 · 授权已撤销 · "+detail
            try:
                with db.batch_transaction() as c:
                    reader.write(db,c,uuid4().hex,result,rec)
                saved,=db.load_active_pages()
                if [(i.name,i.specification,i.quantity,i.sku) for i in saved.items]!=[("毛巾","蓝色",2,"")]:
                    return "右键自检失败 · 临时表商品与标准答案不同 · "+detail
            except Exception:
                return "右键自检失败 · 临时写入或回读失败，请检查数据目录 · "+detail
            label="右键自检通过" if result.attempts else "缓存复核，本次未联网"
            return label+" · "+detail+" · 临时表已核实蓝色毛巾 2 件，未改订单"
