import json
import base64
from io import BytesIO
import pytest
from PIL import Image
from src.dispatch_ai import DeepSeek, DocumentCloudError
from src.document_cloud import approve_tracking_crop, approve_tracking_text

class Fake:
    def __init__(self,*answers):
        self.answers=iter(answers)
        self.calls=[]

    def open(self,request,timeout):
        assert request.full_url=="https://api.deepseek.com/chat/completions" and 0<timeout<=12
        self.calls.append(json.loads(request.data))
        answer=next(self.answers)
        if isinstance(answer,Exception):
            raise answer
        return BytesIO(json.dumps({"choices":[{"finish_reason":"stop","message":{"content":json.dumps(answer)}}]}).encode())

def test_offline_and_whitelist(monkeypatch):
    client=DeepSeek(limit=2)
    client._opener=Fake({"fields":["urgent","product"]},{"fields":["product"],"print":True})
    monkeypatch.delenv("DEEPSEEK_API_KEY",raising=False)
    with pytest.raises(DocumentCloudError):
        client.rule("加急优先，再按商品名",confirmed=True)
    monkeypatch.setenv("DEEPSEEK_API_KEY","example")
    with pytest.raises(DocumentCloudError):
        client.rule("加急优先，再按商品名",confirmed=False)
    with pytest.raises(ValueError):
        client.rule("发货并取消订单",confirmed=True)
    assert not client._opener.calls
    assert client.rule("加急优先，再按商品名",confirmed=True)==["urgent","product"]
    with pytest.raises(DocumentCloudError):
        client.rule("商品名",confirmed=True)
    with pytest.raises(DocumentCloudError,match="预算"):
        client.rule("商品名",confirmed=True)
    assert len(client._opener.calls)==2

def test_crop_only_and_fail_closed(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY","example")
    reader=DeepSeek()
    reader._opener=Fake({"text":"帆布袋 ×2"},{"text":"扫码领券 ×3"},TimeoutError())
    src=Image.new("RGB",(600,400),"black")
    src.info["comment"]="never-send"
    crop=approve_tracking_crop(src,(20,20,180,50),((20,20,30,50),),confirmed=True)
    assert reader.read_goods(crop,confirmed=True)=="帆布袋 ×2"
    request=reader._opener.calls[0]
    assert request["model"]=="deepseek-flash" and "tools" not in request
    part=request["messages"][1]["content"][0]
    blob=base64.b64decode(part["image_url"]["url"].split(",")[1])
    im=Image.open(BytesIO(blob))
    assert im.size==(160,30) and im.getpixel((2,1))==(255,255,255) and b"never-send" not in blob
    for _ in range(2):
        with pytest.raises(DocumentCloudError):
            reader.read_goods(crop,confirmed=True)
    with pytest.raises(DocumentCloudError):
        reader.read_goods(None,confirmed=True)
    assert len(reader._opener.calls)==3
