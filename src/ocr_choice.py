"""On-demand, synthetic-only OCR comparison. No candidate code is installed."""
from __future__ import annotations
import base64
import ctypes as c
from dataclasses import dataclass
import hashlib
from io import BytesIO
import os
from pathlib import Path
import shutil
import statistics
import sys
import tempfile
import threading
import time
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener
import zipfile

from . import runtime
from .paths import get_base_dir

# PyPI rapidocr-onnxruntime 1.2.9, Apache-2.0. Use only this ONNX data file.
URL=("https://files.pythonhosted.org/packages/9c/96/c95e7541fc5f8d2abb996b55e59dd7ba2d80482fed9938c3d72b70183dd8/"
     "rapidocr_onnxruntime-1.2.9-py3-none-any.whl")
WHEEL="2c5031d4f25658625f0234bba77a3f8d4d9378b1c07a4193f29cc4999d42adac"
MODEL="3439588c030faea393a54515f51e983d8e155b19a2e8aba7891934c1cf0de526"
NAME="ch_PP-OCRv3_det_infer.onnx"
OLD="ch_PP-OCRv4_det_infer.onnx"
ARCHIVE_SIZE=12326257
MODEL_SIZE=2432880
BASE="随包 PP-OCRv4"
ALT="轻量检测 v3 + 识别 v4"
MiB=1024**2
_gate=threading.Lock()
_last="尚未优选。仅使用通过校验的模型及内置合成图。"

class Unavailable(Exception):
    pass

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args):
        raise Unavailable("下载地址改变，已停止")

def checked(data,digest):
    return hashlib.sha256(data).hexdigest()==digest

def fetch(cancel):
    # No redirects, proxy credentials or user data. Keep unverified bytes in memory.
    begun=time.monotonic()
    buf=bytearray()
    with build_opener(ProxyHandler({}),NoRedirect()).open(URL,timeout=10) as resp:
        if resp.status!=200 or resp.geturl()!=URL:
            raise Unavailable("模型源未返回指定文件")
        while len(buf)<=ARCHIVE_SIZE:
            if cancel.is_set() or time.monotonic()-begun>45:
                raise Unavailable("下载已取消或超时")
            part=resp.read(min(65536,ARCHIVE_SIZE+1-len(buf)))
            if not part:break
            buf.extend(part)
    if len(buf)!=ARCHIVE_SIZE or not checked(buf,WHEEL):
        raise Unavailable("安装包长度或 SHA-256 校验失败")
    with zipfile.ZipFile(BytesIO(buf)) as z:
        member=z.getinfo("rapidocr_onnxruntime/models/"+NAME)
        if member.file_size!=MODEL_SIZE:
            raise Unavailable("模型长度异常")
        return z.read(member)

def model(folder,cancel):
    cache=runtime.local(folder/NAME)
    if cache.is_file() and cache.stat().st_size==MODEL_SIZE:
        data=cache.read_bytes()
        if checked(data,MODEL):
            return data,"缓存校验通过"
    from .ocr_engine import find_ocr_pack_worker
    src,_=find_ocr_pack_worker()
    if src and (src/NAME).is_file() and (src/NAME).stat().st_size==MODEL_SIZE:
        data=(src/NAME).read_bytes()
        if checked(data,MODEL):
            return data,"随包轻量模型校验通过"
    if getattr(sys,"frozen",False):
        raise Unavailable("随包轻量模型缺失或损坏，请恢复完整程序")
    try:
        data=fetch(cancel)
    except OSError:
        raise Unavailable("模型下载失败，请检查网络或稍后重测") from None
    if len(data)!=MODEL_SIZE or not checked(data,MODEL):
        raise Unavailable("模型 SHA-256 校验失败")
    temp=None
    try:
        with tempfile.NamedTemporaryFile(dir=folder,delete=False) as f:
            temp=Path(f.name)
            f.write(data)
        os.replace(temp,cache)
    finally:
        if temp:temp.unlink(missing_ok=True)
    return data,"下载及双重 SHA-256 校验通过"

def stage(src,folder,data):
    """Copy the bundled runtime to an ephemeral local directory. No wheel code."""
    if not checked(data,MODEL):
        raise Unavailable("模型已损坏")
    from .ocr_engine import OCR_WORKER_EXE_NAME
    tmp=tempfile.TemporaryDirectory(prefix="run-",dir=folder,ignore_cleanup_errors=True)
    try:
        target=Path(tmp.name)/"ocr_pack"
        shutil.copytree(src,target,copy_function=shutil.copyfile)
        base=target/"_internal"/"rapidocr_onnxruntime"
        config=base/"config.yaml"
        txt=config.read_text("utf8")
        if txt.count(OLD)!=1 or "use_cuda: true" in txt or "use_dml: true" in txt:
            raise Unavailable("引擎版本不匹配")
        (base/"models"/OLD).unlink()
        (base/"models"/NAME).write_bytes(data)
        config.write_text(txt.replace(OLD,NAME),"utf8")
        exe=target/OCR_WORKER_EXE_NAME
        if not checked(exe.read_bytes(),"e8e0cb01c5513b3f43b259872ef99273fe1657c79cb1ac1a29692babd6e1978f"):
            raise Unavailable("随包引擎版本不匹配")
        return tmp,exe
    except BaseException:
        tmp.cleanup()
        raise

def cores():
    if os.name=="nt":
        a,b=c.c_size_t(),c.c_size_t()
        if c.windll.kernel32.GetProcessAffinityMask(c.c_void_p(-1),c.byref(a),c.byref(b)) and a.value:
            return a.value.bit_count()
    return os.cpu_count() or 1

def snapshot(src,folder):
    from . import ocr_engine as oe
    kernel=c.windll.kernel32
    memory=(c.c_ulonglong*8)()
    memory[0]=c.sizeof(memory)
    avail=memory[2]//MiB if kernel.GlobalMemoryStatusEx(c.byref(memory)) else 0
    free=shutil.disk_usage(folder).free//MiB
    win=sys.getwindowsversion()
    native=c.c_ushort()
    process=c.c_ushort()
    if hasattr(kernel,"IsWow64Process2"):
        kernel.IsWow64Process2(c.c_void_p(-1),c.byref(process),c.byref(native))
    arch={0x8664:"x64",0xaa64:"ARM64",0x14c:"x86"}.get(native.value,"系统架构未知")
    features=" ".join(n for n,i in [("SSE2",10),("AVX",39),("AVX2",40)] if kernel.IsProcessorFeaturePresent(i))
    internal=src/"_internal" if src else None
    vc=bool(internal and all((internal/name).is_file() for name in ("msvcp140.dll","vcruntime140.dll","vcruntime140_1.dll")))
    ort=bool(internal and (internal/"onnxruntime/capi/onnxruntime_pybind11_state.pyd").is_file())
    winrt=oe.OcrEngineManager()._probe_winrt_available()
    env=(f"Windows {win.major}.{win.minor}.{win.build} {arch} · 进程 {8*c.sizeof(c.c_void_p)} 位 · 可用逻辑核 {cores()} · {features or '指令集未知'}\n"
         f"可用内存 {avail} MiB · {folder.drive} 可用 {free} MiB · VC++ {'有' if vc else '缺'} · ONNX {'有' if ort else '缺'} · 媒体组件{'缺' if oe.missing_media() else '有'}\n"
         f"Windows OCR {'有语言包' if winrt else '未检出或已禁用'}，不用于商品回填 · 随包仅用 CPU，未启用 CUDA / DirectML。")
    if not (vc and ort and not oe.missing_media()):reason="需要完整随包引擎与 Windows 媒体组件"
    elif not kernel.IsProcessorFeaturePresent(10):reason="未确认 SSE2"
    elif avail<768:reason="可用内存低于 768 MiB"
    elif free<640:reason="数据盘空间低于 640 MiB"
    else:reason=""
    return env,reason

def peak(proc):
    # PROCESS_MEMORY_COUNTERS on Windows x64
    counter=(c.c_size_t*9)()
    counter[0]=c.sizeof(counter)
    if proc and c.windll.psapi.GetProcessMemoryInfo(c.c_void_p(int(proc._handle)),c.byref(counter),c.sizeof(counter)):
        return round(counter[1]/MiB,1)
    return 0


def samples():
    """Fixed public fixtures, never use a document, screen grab or user setting."""
    from PIL import Image,ImageDraw,ImageFont
    cases=[
        (["商品名称：茶杯（白）计2件"],[("","茶杯","白",2)]),
        (["商品名称：蓝色雨衣【3件】"],[("","蓝色雨衣","",3)]),
        (["SKU:AX-01-22-7 内衣 肤色,M(1)","共1件"],[("AX-01-22-7","内衣","肤色 M",1)]),
        (["SKU:AX-03-12-7 内衣 黑色,L(1);","AX-03-12-7 内衣 黑色,M(1)","合计2件"],
         [("AX-03-12-7","内衣","黑色 L",1),("AX-03-12-7","内衣","黑色 M",1)]),
        (["测试路一号楼三单元"],[]),(["件"],[]),
        (["商品名称：毛巾（蓝）购5件"],[("","毛巾","蓝",5)]),
        (["SKU:AX-19-71-1 薄款内衣","肤色,M(1);AX-19-71-1 薄款内衣","肤色,L(1) 共2件"],
         [("AX-19-71-1","薄款内衣","肤色 M",1),("AX-19-71-1","薄款内衣","肤色 L",1)]),
        (["商品名称：杯子（黄）计1件"],[("","杯子","黄",1)]),
        (["品目：手套（红）共4件"],[("","手套","红",4)])]
    for n,(lines,expected) in enumerate(cases):
        font=ImageFont.truetype(str(Path(os.environ.get("SystemRoot",r"C:\Windows"))/"Fonts/msyh.ttc"),26+n%4)
        image=Image.new("RGB",(660,40*len(lines)+34),"white")
        for j,line in enumerate(lines):
            ImageDraw.Draw(image).text((22,8+40*j),line,fill="black",font=font)
        buf=BytesIO()
        image.save(buf,"PNG",compress_level=1)
        yield dict(cmd="ocr",image_b64=base64.b64encode(buf.getvalue()).decode("ascii"),
                   max_side_len=960,use_cls=True),expected

@dataclass
class Score:
    first:int=0
    batch:int=0
    warm:int=0
    memory:float=0
    exact:int=0
    wrong:int=0
    sku:int=0
    spec:int=0
    qty:int=0
    stable:bool=True

    def line(self):
        return (f"正确 {self.exact}/10 · 误填 {self.wrong} · SKU {self.sku}/3 · 规格 {self.spec}/7 · 件数 {self.qty}/8\n"
                f"首张 {self.first} ms · 整批 {self.batch} ms · 热批均值 {self.warm} ms · 峰值 {self.memory} MiB")

def grade(results):
    from .image_xps import product_lines
    from .models import WaybillRecord
    from .reading_source import caption
    score=Score()
    for text,expected in results:
        items=product_lines(text,WaybillRecord())[0]
        # Test the manual reader path for indirect captions. Automatic fill stays off.
        if not items and len(text)==1 and text[0].startswith("品目"):
            item=caption(text[0])
            if item:items=[item]
        actual=[(v.sku,v.name,v.specification,v.quantity) for v in items]
        score.exact+=actual==expected
        score.wrong+=bool(actual and actual!=expected)
        for attr,col in (("sku",0),("spec",2),("qty",3)):
            if expected and expected[0][col] and [v[col] for v in expected]==[v[col] for v in actual]:
                setattr(score,attr,getattr(score,attr)+1)
    return score

def bench(exe,tests,guard):
    from .ocr_engine import PersistentRapidOcrPackWorker
    worker=PersistentRapidOcrPackWorker(exe,request_timeout_sec=12)
    worker.benchmark=True
    times=[]
    first=0
    try:
        for run in range(3):
            results=[]
            start=time.perf_counter()
            for payload,expected in tests:
                guard()
                reply=worker.send_command(payload)
                if not reply.get("ok"):raise Unavailable("引擎无法加载或推理超时，请空闲时重试")
                if not first:first=max(1,round((time.perf_counter()-start)*1000))
                results.append(([k["text"] for k in reply["items"]],expected))
            times.append(round((time.perf_counter()-start)*1000))
            if not run:
                original=results
                result=grade(results)
            elif original!=results:
                result.stable=False
        result.memory=peak(worker._proc)
        result.first,result.batch,result.warm=first,times[0],round(statistics.mean(times[1:]))
        return result
    finally:
        worker.shutdown()

def verdict(a,b):
    if not b.stable or b.exact!=10 or b.wrong:
        return False,"轻量模型未稳定全对"
    if not b.memory or b.memory>max(a.memory*1.2,a.memory+20):
        return False,"轻量模型内存未达标"
    if b.first>a.first*1.3 or b.batch>a.batch:
        return False,"轻量模型首张或整批偏慢"
    if b.warm>a.warm*.92:
        return False,"热批提速不足 8%"
    return True,"三轮全对且热批提速至少 8%"

def current():
    from .ocr_engine import get_default_ocr_manager,find_ocr_pack_worker
    if get_default_ocr_manager().candidate:
        return ALT
    return BASE if find_ocr_pack_worker()[1] else "随包不可用，按本机回退"

def detail():
    return ("当前配置  "+current()+"\n"+_last+
            "\n10 张合成图，含两张应留空，品目按手动核对路径计。内存为识别进程峰值。")

def choose(cancel,depth,*,restore=False):
    from . import ocr_engine as oe
    global _last
    if not _gate.acquire(blocking=False):return "已有优选任务，请稍后重试"
    tmp=None
    report=[]
    def guard():
        if cancel.is_set():raise Unavailable("已取消")
        if depth():raise Unavailable("本地队列正忙，请空闲时复测")
    try:
        guard()
        manager=oe.get_default_ocr_manager()
        if restore:
            manager.switch_candidate(None)
            return "已恢复随包设置 · "+current()
        src,exe=oe.find_ocr_pack_worker()
        folder=runtime.local(get_base_dir()/"tmp"/"ocr-model")
        folder.mkdir(parents=True,exist_ok=True)
        info,why=snapshot(src,folder)
        report.append(info)
        if why:raise Unavailable(why)
        tests=list(samples())
        a=bench(exe,tests,guard)
        report.append(BASE+" · "+a.line())
        guard()
        data,status=model(folder,cancel)
        report.append(status)
        guard()
        tmp,alternate=stage(src,folder,data)
        b=bench(alternate,tests,guard)
        report.append(ALT+" · "+b.line())
        guard()
        enable,reason=verdict(a,b)
        if enable:
            manager.switch_candidate((tmp,alternate))
            tmp=None
        elif a.stable and a.exact>=b.exact and not a.wrong:
            manager.switch_candidate(None)
        else:
            reason+="，保持原配置"
    except Unavailable as e:
        reason=str(e)+" · 未切换"
    except Exception:
        reason="无法完成优选，请检查完整程序、字体或本机可用空间 · 未切换"
    finally:
        if tmp:tmp.cleanup()
        _gate.release()
    report.append(reason+"。只对本次会话生效。")
    _last="\n".join(report)
    return current()+" · "+reason+" · 点“检测详情”查看实测数据"
