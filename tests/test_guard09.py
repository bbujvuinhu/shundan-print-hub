import sys
assert sys._shundan_guard
import os,socket,winreg
from unittest.mock import Mock,patch
from pathlib import Path
import pytest
from src import isolated_guard,printer_manager as pm,runtime
from src.dispatch_ai import DeepSeek
from src.document_cloud import DocumentCloudError
from src.work_tasks import interpret
from src.dispatch import translate_rule
from src.ad_footer import patch as tile,marketing
from src.ui.desk_actions import choices


def test_memory_only():
    assert not runtime.formal() and isolated_guard.active()
    assert not os.getenv("DEEPSEEK_API_KEY")
    assert all(Path(os.environ[n]).resolve().is_relative_to(Path(os.environ["TMP"]).resolve()) for n in ("TEMP","TMP","APPDATA","JUHE_BASE_DIR"))
    assert winreg.OpenKey.__module__=="<run_path>" or winreg.OpenKey.__name__=="read"
    assert winreg.SetValueEx is socket.socket.bind is socket.socket.connect is socket.getaddrinfo is sys._shundan_blocker
    assert pm.LocalTcpPrintReceiver.start.__name__==pm.SpoolHarvester.poll_once.__name__=="forbidden"
    with pytest.raises(PermissionError):
        runtime.require_formal()


def test_model_is_advisory():
    stub=Mock()
    api=DeepSeek(gateway=stub)
    stub.flash.return_value={"fields":["urgent","product"]}
    rule="加急优先，再按商品名"
    assert api.rule(rule,confirmed=True)==translate_rule(rule)
    assert stub.flash.call_args.args[1]==rule
    for bad in ({"fields":["urgent","product"],"op":"print"},{"fields":["ship"]},{}):
        stub.flash.return_value=bad
        with pytest.raises(DocumentCloudError):
            api.rule(rule,confirmed=True)
    stub.flash.side_effect=TimeoutError()
    with pytest.raises(TimeoutError):api.rule(rule,confirmed=True)
    assert translate_rule(rule)==["urgent","product"] and interpret("只看缺商品的").value=="缺少品名"
    with pytest.raises(ValueError):api.rule("同店，打印运单 99999999",confirmed=True)
    assert stub.flash.call_count==5


def test_local_scope():
    parts=[dict(items=[dict(product="包",spec=x,sku=str(i))],key=i) for i,x in enumerate(("黑色大号","黑色小号","蓝色大号"))]
    assert choices(parts,"黑色大号")[1]=={0}
    assert not choices(parts,"黑色")[1] and len(choices(parts,"黑色")[2])>=2
    assert interpret("把黑色大号排在前面").op=="priority"
    assert interpret("打印全部并发货").op=="choose"


def test_text_safety():
    for text in ["商品优惠券","签收后扫码领券","运单号123456限时抢购","备注扫码领券","扫码领券 ×3"]:
        assert not marketing(text)
    with pytest.raises(ValueError):tile((30,25),"过长文字",12,"居中")
    with patch("src.ad_footer.FONT",Path(os.environ["TMP"])/"no-font-99999999.fake"):
        with pytest.raises(ValueError,match="字体"):tile((300,60),"中文",8,"居中")
