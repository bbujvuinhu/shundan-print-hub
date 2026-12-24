"""Offline, fixed-answer measurements. The exported schema contains no job or device identifiers."""
from __future__ import annotations
import base64
import ctypes as c
from io import BytesIO
from pathlib import Path
import time

from . import __version__, ocr_choice as choice
from .ocr_schedule import CONTEXT, Pool, available, cores
from .ocr_engine import find_ocr_pack_worker, get_default_ocr_manager

_last = {}


def backend(worker):
    """A CPU-only config alone is insufficient. Verify the loaded ONNX module in the replying process."""
    cfg = (worker.worker_exe.parent/"_internal/rapidocr_onnxruntime/config.yaml").read_text("utf8")
    if cfg.count("use_cuda: false") != 3 or cfg.count("use_dml: false") != 3:
        return False
    modules = (c.c_void_p*512)()
    needed = c.c_ulong()
    proc = c.c_void_p(int(worker._proc._handle))
    ps = c.windll.psapi
    if not ps.EnumProcessModules(proc, modules, c.sizeof(modules), c.byref(needed)):
        return False
    for m in modules[:needed.value//c.sizeof(c.c_void_p)]:
        buf = c.create_unicode_buffer(512)
        if ps.GetModuleFileNameExW(proc, c.c_void_p(m), buf, len(buf)):
            if Path(buf.value).name.lower()=="onnxruntime_pybind11_state.pyd":
                return True
    return False


def cases():
    from PIL import Image,ImageDraw,ImageFont
    import os
    yield from choice.samples()
    for index in range(2):
        code = f"YT{3000000000431+index:013d}"
        im=Image.new("RGB",(480,166),"white")
        font=ImageFont.truetype(str(Path(os.environ["SystemRoot"])/"Fonts/msyh.ttc"),30)
        draw=ImageDraw.Draw(im)
        draw.text((25,14),"圆通速递",font=font,fill="black")
        draw.text((25,80),code,font=font,fill="black")
        buf=BytesIO()
        im.save(buf,"PNG")
        yield dict(cmd="ocr",image_b64=base64.b64encode(buf.getvalue()).decode("ascii"),
                   max_side_len=760,use_cls=True),code


def measure(exe, tests, fast, guard):
    from .carriers import identify_carrier_and_tracking
    pool=Pool()
    pool.fast=fast
    plan=pool.plan()
    checked=set()
    times=[]
    results=[]
    def run(item):
        guard()
        task,expected=item
        lane=CONTEXT.lane
        worker=lane.open(exe)
        reply=worker.send_command(task)
        if not reply.get("ok") or not worker.pid or reply.get("pid")!=worker.pid:
            raise choice.Unavailable("CPU 子进程未正常响应")
        if worker.pid not in checked:
            if not backend(worker):
                raise choice.Unavailable("无法确认 ONNX CPU 已加载")
            checked.add(worker.pid)
        return [word["text"] for word in reply["items"]],expected
    try:
        for repeat in range(3):
            guard()
            started=time.monotonic()
            rows=list(pool.ordered(run,tests,lambda:False,fixed=plan))
            times.append(round(1000*(time.monotonic()-started)))
            score=choice.grade(rows[:10])
            numbers=[(identify_carrier_and_tracking("\n".join(text))[1],truth) for text,truth in rows[10:]]
            results.append((score.exact+sum(a==b for a,b in numbers),
                            score.wrong+sum(bool(a) and a!=b for a,b in numbers)))
        return dict(mode="高效" if fast else "均衡", plan=pool.actual.reason, workers=pool.peak, threads=pool.actual.threads,
                    cold_ms=times[0], warm_ms=round(sum(times[1:])/2), rounds_ms=times[1:],
                    correct=min(row[0] for row in results), wrong=max(row[1] for row in results),
                    memory_mib=round(sum(choice.peak(lane.worker._proc) for lane in pool.lanes if lane.worker)),
                    cpu=bool(checked and len(checked)==pool.peak))
    finally:
        pool.close()


def recommend(rows):
    if not rows:
        return "本机没有完整测量结果"
    if len(rows)<2:
        return "未完成两种模式，保留原设置"
    a,b=rows[:2]
    if b["correct"]<12 or b["wrong"] or not b["cpu"]:
        return "高效模式未全对或后端未确认，保留均衡并核对原件"
    if b["workers"]*b["threads"]<=a["workers"]*a["threads"]:
        return "本机负载或可用核心限制了并行度，建议均衡"
    if b["cold_ms"]>a["cold_ms"] or any(x>=y*.92 for x,y in zip(b["rounds_ms"],a["rounds_ms"])):
        return "高效未稳定提速或冷批偏慢，建议均衡"
    return "高效三轮全对，两轮热批均快逾 8%。仅供小图参考，整单先用均衡"


def report():
    return _last.copy()


def detail():
    rows=_last.get("tests",[])
    if not rows:
        return _last.get("reason","尚未在本机测速")
    text=[f"本机离线实测   可用逻辑核 {_last['cores']}   可用内存 {_last['available_mib']} MiB",
          "每组 12 张合成图，含 2 张运单号、2 张应留空。三轮取最低正确数，热批为后两轮均值。"]
    for row in rows:
        text.append(("{engine} · {mode}  {workers} 进程 × {threads} 线程   正确 {correct}/12   误填 {wrong}\n"
                     "冷批 {cold_ms} ms   热批 {warm_ms} ms   进程峰值合计 {memory_mib} MiB").format(**row))
    text.append(_last["reason"])
    return "\n".join(text)


def compare(cancel, depth):
    global _last
    if not choice._gate.acquire(blocking=False):
        return "已有检测任务，请稍后再试"
    rows=[]
    reason=""
    temp=None
    def guard():
        if cancel.is_set() or depth():
            raise choice.Unavailable("已停止测速，优先处理收单")
        if available()<768:
            raise choice.Unavailable("可用内存过低，已停止测速")
    state=dict(cores=cores(),available_mib=available(),tests=rows)
    try:
        guard()
        src,exe=find_ocr_pack_worker()
        if not exe:
            raise choice.Unavailable("未找到完整的随包 CPU 引擎")
        tests=list(cases())
        engines=[(choice.BASE,exe)]
        alternate=src/choice.NAME
        if alternate.is_file():
            folder=choice.runtime.local(choice.get_base_dir()/"tmp"/"ocr-model")
            folder.mkdir(parents=True,exist_ok=True)
            temp,other=choice.stage(src,folder,alternate.read_bytes())
            engines.append((choice.ALT,other))
        current=choice.current()
        engines.sort(key=lambda pair:pair[0]!=current)
        for label,engine in engines:
            for fast in (False,True):
                guard()
                result=measure(engine,tests,fast,guard)
                rows.append(dict(result,engine=label))
        if not all(row["cpu"] for row in rows):
            raise choice.Unavailable("引擎进程变化，无法核实 CPU，请复测")
        reason=recommend(rows)
        if len(rows)>2:
            other=rows[2]
            if (other["correct"]==12 and not other["wrong"] and other["cold_ms"]<=rows[0]["cold_ms"]
                    and all(x<y*.92 for x,y in zip(other["rounds_ms"], rows[0]["rounds_ms"]))):
                reason+=f"。{other['engine']} 均衡热批更快，可点优选复核"
            else:
                reason+="。对比引擎未显示稳定优势"
        reason="ONNX CPU 已实测 · "+reason
    except choice.Unavailable as exc:
        reason=str(exc)
    except Exception:
        reason="离线检测未完成，请检查本机字体、运行库和可用空间"
    finally:
        if temp:
            temp.cleanup()
        choice._gate.release()
        _last=dict(state,reason=reason)
    return reason+"。未改设置，详见测速结果。"


def diagnostic(host):
    batch,_=host.intake.batch.measure()
    from .ocr_engine import get_default_ocr_manager
    return dict(version=__version__,high_efficiency=host.async_jobs.scanner.fast,
                engine_consecutive_failures=get_default_ocr_manager().pack_failures,
                current_engine=choice.current(),batch=batch,offline_test=report())