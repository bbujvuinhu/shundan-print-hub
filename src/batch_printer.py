"""混合批次（XPS + RAW）分段提交、单次几何变换契约与三态打印批次调度模块。"""

from __future__ import annotations

from . import runtime

import time
from copy import deepcopy
import hashlib
from . import print_plan, print_receipts
from .history_db import _now_str
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .gdi_print import print_xps_via_gdi
from .history_db import HistoryDB, IdempotencyConflictError
from .models import (
    BATCH_STATE_FAILED,
    BATCH_STATE_UNKNOWN,
    BATCH_STATE_SUBMITTED,
    WaybillRecord,
    ensure_record_page_id,
)
from .print_logger import append_print_log
from .print_settings import PrinterPrintSettings, PrintSettingsStore
from .printer_manager import (
    SpoolVerificationResult,
    verify_spool_jobs_completion,
)
from .raw_parser import concat_raw_records
from .raw_print import print_raw_bytes
from .xps_print import print_xps_bytes
from .xps_rewriter import PageSpec, build_reordered_xps_bytes


@dataclass
class PrintSegment:
    """混合批次中的一个连续同类分段。"""

    index: int  # 1-based
    kind: str  # "XPS" | "RAW"
    records: list[WaybillRecord]


def split_into_segments(records: Sequence[WaybillRecord]) -> list[PrintSegment]:
    """将按顺序排列的记录切成连续的同类段（XPS 段 / RAW 段），严格保持原顺序。"""
    segments: list[PrintSegment] = []
    for rec in records:
        kind = "RAW" if (rec.source_format or "XPS").upper() == "RAW" else "XPS"
        if segments and segments[-1].kind == kind:
            segments[-1].records.append(rec)
        else:
            segments.append(PrintSegment(index=len(segments) + 1, kind=kind, records=[rec]))
    return segments


def build_raw_concat_bytes(records: Sequence[WaybillRecord]) -> bytes:
    """将连续 RAW 标签按当前顺序拼接，并在 TSPL 重排后自动注入保留的全局 SIZE/GAP 初始化头。"""
    return concat_raw_records(records)


def _infer_batch_channel(segments: Sequence[PrintSegment], cfg: PrinterPrintSettings) -> str:
    kinds = {s.kind for s in segments}
    if len(kinds) > 1:
        return "mixed"
    only = next(iter(kinds), "XPS")
    if only == "RAW":
        return "raw"
    return "gdi" if cfg.compat_gdi else "xps"


def _uncertain(reply):
    return (reply.get("unknown") or reply.get("job_id") or reply.get("submitted")
            or reply.get("accepted") or reply.get("timeout") or
            any(str(reply.get(k,"")).lower() in ("unknown","timeout","submitted","accepted","pending","超时","未知")
                for k in ("state","status")))


def _device(send, *args, **kwargs):
    try:
        reply = send(*args, **kwargs)
        if not isinstance(reply,dict) or type(reply.get("ok")) is not bool:
            raise ValueError("未获得明确设备回执")
        if reply.get("unknown") or reply.get("timeout") or any(
                str(reply.get(k,"")).lower() in ("unknown","timeout","超时","未知") for k in ("state","status")):
            return dict(reply,ok=False,unknown=True)
        return reply
    except Exception as exc:
        return dict(ok=False,unknown=True,error=str(exc))


def execute_batch_print(
    records: Sequence[WaybillRecord],
    printer_name: str,
    *,
    print_settings: PrinterPrintSettings | None = None,
    print_settings_store: PrintSettingsStore | None = None,
    log_path: Path | None = None,
    history_db: HistoryDB | None = None,
    is_reprint: bool = False,
    idempotency_key: str | None = None,
    reprint_of_batch_id: str = "",
    verify_spooler: bool = False,
    verify_timeout_sec: float = 4.0,
    verify_fn=None,
    approval=None,
) -> dict:
    """按顺序分段提交 XPS / GDI / RAW 作业，确保几何变换仅应用一次，并持久化三态批次。"""
    runtime.require_formal()
    if print_settings is not None:
        cfg = print_settings
    elif print_settings_store is not None:
        cfg = print_settings_store.get(printer_name)
    else:
        cfg = PrinterPrintSettings()
    cfg = deepcopy(cfg)
    original = records
    records = deepcopy(list(records))
    segments = split_into_segments(records)
    if not segments:
        return {"ok": False, "status": "失败", "error": "没有可打印的面单", "segments": []}

    locked_page_ids = [ensure_record_page_id(r) for r in records]
    if len(set(locked_page_ids)) != len(locked_page_ids):
        raise ValueError("同页重复，未提交")
    batch_channel = _infer_batch_channel(segments, cfg)

    try:
        batch_info = print_plan.reserve(history_db,records,printer_name,cfg,approval,batch_channel,idempotency_key)
    except (ValueError, OSError, IdempotencyConflictError) as exc:
        return dict(ok=False, blocked=True, duplicate_submission=isinstance(exc, IdempotencyConflictError),
                    status="已拦截",error=str(exc),segments=[])
    attempt_by_page_id = {a["page_id"]:a["attempt_id"] for a in batch_info["attempts"]}
    try:
        result = _submit(history_db, batch_info, records, original, segments, cfg, printer_name, batch_channel,
                         attempt_by_page_id, print_settings_store, log_path, verify_spooler, verify_timeout_sec, verify_fn)
    except Exception:
        print_receipts.recover(history_db,_now_str(),only=batch_info["batch_id"])
        raise
    if not result["verification"]["ok"]:
        print_receipts.recover(history_db,_now_str(),only=batch_info["batch_id"])
        final = history_db.get_print_batch(batch_info["batch_id"])
        if any(a["status"]=="unknown" for a in final["attempts"]):
            result["status"]="结果未明，须人工核实"
            result["verification"].update(state="unknown",detail="结果未明，请先逐页核实出纸")
            for rec in original:
                state=history_db.get_page(rec.page_id)
                if state and state["last_batch_id"]==final["batch_id"] and state["batch_state"]=="unknown":
                    rec.batch_state="unknown"
                    rec.print_status=print_receipts.status_text("unknown")
    return result


def _submit(history_db, batch_info, records, original, segments, cfg, printer_name, batch_channel,
            attempt_by_page_id, print_settings_store, log_path, verify_spooler, verify_timeout_sec, verify_fn):
    locked_page_ids = batch_info["locked_page_ids"]
    is_reprint = batch_info["is_reprint"]
    reprint_of_batch_id = batch_info["reprint_of_batch_id"]
    seg_results: list[dict] = []
    attempt_updates: list[dict] = []
    all_ok = True
    any_ok = False
    auto_prefer_gdi = False
    auto_prefer_gdi_reason = ""
    ts_tag = time.strftime("%H%M%S")
    total_segs = len(segments)
    batch_id = str(batch_info["batch_id"]) if batch_info else ""

    for seg in segments:
        seg_title = f"顺单聚合打印台_段{seg.index}of{total_segs}_{seg.kind}_{len(seg.records)}单_{ts_tag}"
        channel_used = seg.kind
        fallback_note = ""

        payload_hash = ""
        if all_ok:
            with history_db.batch_transaction(read_only=True) as con:
                for rec in seg.records:
                    owned=con.execute("""SELECT 1 FROM print_attempts a LEFT JOIN pages p USING(page_id)
                        WHERE a.attempt_id=? AND a.status='submitting' AND (p.page_id IS NULL OR
                        p.last_attempt_id=a.attempt_id)""",(attempt_by_page_id[rec.page_id],)).fetchone()
                    if not owned:
                        raise ValueError("尝试已撤销或已有新任务，停止余段")
        if not all_ok:
            res = dict(ok=False, error="前段未确认，本段未提交", job_id=None)
        elif seg.kind == "RAW":
            try:
                payload = build_raw_concat_bytes(list(print_plan.raw_pages(seg.records)))
            except Exception as exc:
                res = dict(ok=False,error=str(exc))
            else:
                payload_hash = hashlib.sha256(payload).hexdigest()
                res = _device(print_raw_bytes,payload,printer_name,job_name=seg_title,copies=cfg.copies)
            channel_used = "RAW"
        else:
            from .label_output import output_spec
            specs = [output_spec(history_db,r) for r in seg.records]
            if cfg.compat_gdi or auto_prefer_gdi:
                # GDI 兼容通道：XPS 重写器仅做无损页面合并保序，绝不提前烘焙偏移/缩放/多份
                channel_used = "GDI"
                try:
                    xps_bytes = build_reordered_xps_bytes(
                        specs, print_settings=None, apply_geometry=False
                    )
                except Exception as exc:  # noqa: BLE001
                    res = {"ok": False, "status": "失败", "job_id": None, "error": f"重写 XPS 失败: {exc}"}
                else:
                    payload_hash = hashlib.sha256(xps_bytes).hexdigest()
                    res = _device(print_xps_via_gdi,xps_bytes,printer_name,settings=cfg,job_name=seg_title)
            else:
                # XPS 原生通道：由 XPS 重写器统一写入 PrintTicket 与几何变换
                channel_used = "XPS"
                try:
                    xps_bytes = build_reordered_xps_bytes(
                        specs, print_settings=cfg, apply_geometry=True
                    )
                except Exception as exc:  # noqa: BLE001
                    res = {"ok": False, "status": "失败", "job_id": None, "error": f"重写 XPS 失败: {exc}"}
                else:
                    payload_hash = hashlib.sha256(xps_bytes).hexdigest()
                    res = _device(print_xps_bytes,xps_bytes,printer_name,job_name=seg_title)
                    if res.get("ok") is False and not _uncertain(res):
                        # XPS 通道失败自动回退 GDI：必须重新生成无几何变换的干净 XPS，严禁双重偏移/缩放/份数！
                        xps_err = str(res.get("error", "") or "")
                        try:
                            gdi_clean_xps = build_reordered_xps_bytes(
                                specs, print_settings=None, apply_geometry=False
                            )
                            channel_used = "GDI(回退)"
                            payload_hash = hashlib.sha256(gdi_clean_xps).hexdigest()
                            gdi_res = _device(print_xps_via_gdi,
                                gdi_clean_xps, printer_name, settings=cfg, job_name=seg_title
                            )
                        except Exception as exc:  # noqa: BLE001
                            gdi_res = {"ok": False, "error": str(exc)}
                        if gdi_res.get("ok"):
                            channel_used = "GDI(回退)"
                            fallback_note = f"XPS失败({xps_err})已回退GDI"
                            auto_prefer_gdi = True
                            auto_prefer_gdi_reason = xps_err or "XPS 通道不兼容"
                            if print_settings_store is not None:
                                try:
                                    print_settings_store.remember_gdi_preferred(
                                        printer_name, reason=auto_prefer_gdi_reason
                                    )
                                except Exception:
                                    pass
                            res = gdi_res
                        else:
                            res = dict(gdi_res)
                            res["error"] = f"XPS失败({xps_err}); GDI回退也失败({gdi_res.get('error', '')})"

        seg_ok = bool(res.get("ok"))
        if seg_ok:
            any_ok = True
        else:
            all_ok = False

        page_batch_state = BATCH_STATE_SUBMITTED if seg_ok else (
            BATCH_STATE_UNKNOWN if _uncertain(res) else BATCH_STATE_FAILED)
        job_id_str = "" if res.get("job_id") is None else str(res.get("job_id"))

        for r in seg.records:
            pid = ensure_record_page_id(r)
            r.print_status = print_receipts.status_text(page_batch_state,r._action!="first")
            r.selected = False
            r.batch_state = page_batch_state
            if batch_id:
                r.last_batch_id = batch_id
            aid = attempt_by_page_id.get(pid, "")
            if aid:
                r.last_attempt_id = aid
            attempt_updates.append(
                {
                    "attempt_id": aid,
                    "page_id": pid,
                    "status": page_batch_state,
                    "spool_job_id": job_id_str,
                    "error_message": str(res.get("error", "") or ""),
                }
            )

        note_parts = [f"分段{seg.index}/{total_segs}[{channel_used}]"]
        if fallback_note:
            note_parts.append(fallback_note)
        if res.get("job_id"):
            note_parts.append(f"JobId={res['job_id']}")
        if res.get("error"):
            note_parts.append(str(res["error"]))
        note_str = " | ".join(note_parts)
        current = attempt_updates[-len(seg.records):]
        print_receipts.update(history_db,batch_id,current,_now_str(),res.get("error",""),
                              seg.records,printer_name,channel_used,payload_hash)
        if log_path is not None:
            for position,r in enumerate(seg.records,len(attempt_updates)-len(seg.records)+1):
                label = {"first":"首打","duplicate":"授权重复","reprint":"补打"}[r._action]
                try:
                    append_print_log(log_path, printer_name, [r], r.print_status, note_str+" | "+label,first=position)
                except OSError:
                    pass

        seg_results.append(
            {
                "segment": seg.index,
                "kind": seg.kind,
                "channel": channel_used,
                "count": len(seg.records),
                "ok": seg_ok,
                "job_id": res.get("job_id"),
                "error": res.get("error", ""),
                "note": note_str,
            }
        )

    summary_err = "; ".join(s["error"] for s in seg_results if s["error"])
    spool_job_ids: list[int] = []
    for s in seg_results:
        jid = s.get("job_id")
        if jid is not None and not isinstance(jid, bool):
            try:
                ival = int(str(jid).strip())
                if ival > 0 and ival not in spool_job_ids:
                    spool_job_ids.append(ival)
            except (TypeError, ValueError):
                pass

    final_batch_status = history_db.get_print_batch(batch_id)["status"]
    for action,title in (("first","首打"),("duplicate","授权重复"),("reprint","补打")):
        part=[r for r in records if r._action==action]
        if part:
            history_db.add_operation_log(
                ("print_submit" if action=="first" else "print_reprint") if all_ok else "print_error",
                item_count=len(part),batch_id=batch_id,printer_name=printer_name,status=final_batch_status,
                summary=f"{title} {len(part)} 页 · {printer_name} · {final_batch_status}",
                meta={"page_ids":[r.page_id for r in part],"channel":batch_channel,
                      "reprint_of_batch_id":reprint_of_batch_id,"spool_job_ids":spool_job_ids})

    # 渲染与打印核验（仅在后台线程执行，绝不阻塞 UI）
    verification_dict: dict | None = None
    # A later failure does not tell us whether earlier jobs left the queue.
    # Query only jobs whose submission succeeded. Do not accept missing IDs.
    accepted = [s for s in seg_results if s["ok"]]
    received = {str(s.get("job_id")) for s in accepted}
    accepted_ids = [jid for jid in spool_job_ids if str(jid) in received]
    if any_ok:
        if verify_spooler:
            verifier = verify_fn or verify_spool_jobs_completion
            try:
                vres = verifier(
                    printer_name,
                    accepted_ids,
                    timeout_sec=verify_timeout_sec,
                )
            except Exception as exc:
                vres = dict(ok=False,state="unknown",detail=str(exc))
            if isinstance(vres, SpoolVerificationResult):
                verification_dict = vres.to_dict()
            elif isinstance(vres, dict):
                verification_dict = dict(vres)
            else:
                verification_dict = {
                    "ok": bool(vres),
                    "state": "verified" if vres else "verify_failed",
                    "detail": "渲染与打印核验完成" if vres else "打印核验未通过",
                    "spool_job_ids": spool_job_ids,
                }
        else:
            verification_dict = {
                "ok": True,
                "state": "verified_by_submit",
                "detail": "渲染完成且打印提交成功",
                "spool_job_ids": spool_job_ids,
            }
    else:
        verification_dict = {
            "ok": False,
            "state": "render_failed",
            "detail": summary_err or "渲染或提交打印失败",
            "spool_job_ids": spool_job_ids,
        }

    if history_db is not None and batch_id and verification_dict is not None:
        v_ok = bool(verification_dict.get("ok"))
        v_state = str(verification_dict.get("state") or ("verified" if v_ok else "verify_failed"))
        v_detail = str(verification_dict.get("detail") or "")
        if verify_spooler and v_ok and (v_state != "verified" or len(accepted_ids) != len(accepted)):
            if len(accepted_ids) != len(accepted):
                v_state = "missing_or_reused_job_id"
            v_state = "unresolved_" + v_state
            v_detail = "仅提交或仍在队列，须逐页核实。" + v_detail
            v_ok = False
            verification_dict.update(ok=False, state=v_state, detail=v_detail)
        if not all_ok and v_ok:
            # Retain the existing partial-result contract only after checking the accepted jobs.
            v_detail = "前段已提交，须核对出纸。" + summary_err
            verification_dict.update(ok=False, state="render_failed", detail=v_detail)
        if any_ok and not v_ok:
            for rec, item in zip(records,attempt_updates):
                if item["status"] != "submitted":
                    continue
                rec.selected=False
                rec.batch_state=item["status"]=BATCH_STATE_UNKNOWN
                rec.print_status="出纸结果未知，待人工核对"
            history_db.update_batch_attempts(batch_id,attempt_updates,batch_status=BATCH_STATE_UNKNOWN,
                                             error_message=v_detail)
        history_db.update_batch_verification(
            batch_id,
            verify_status=("verified" if all_ok else "render_failed") if v_ok else v_state,
            verify_detail=v_detail,
            spool_job_ids=spool_job_ids,
            log_event=bool(verify_spooler or (not v_ok)),
        )

    latest=history_db.get_print_batch(batch_id)
    if latest["status"]!="submitted" or latest["verify_status"]!="verified":
        verification_dict["ok"]=False
    for source, dest in zip(records,original):
        page=history_db.get_page(source.page_id)
        if page and page["last_attempt_id"]==source.last_attempt_id:
            dest.batch_state=page["batch_state"]
            dest.print_status=print_receipts.status_text(dest.batch_state,source._action!="first")
            dest.selected=False
            dest.last_batch_id=batch_id
            dest.last_attempt_id=source.last_attempt_id
    return {
        "ok": all_ok,
        "partial_ok": any_ok and not all_ok,
        "batch_id": batch_id,
        "printer_name": printer_name,
        "page_count": len(records),
        "page_ids": locked_page_ids,
        "status": "已提交" if all_ok else ("部分失败" if any_ok else "失败"),
        "job_id": seg_results[0].get("job_id") if len(seg_results) == 1 else [s.get("job_id") for s in seg_results],
        "spool_job_ids": spool_job_ids,
        "verification": verification_dict,
        "segment_count": total_segs,
        "segments": seg_results,
        "error": summary_err,
        "is_reprint": is_reprint,
        "reprint_of_batch_id": reprint_of_batch_id,
        "auto_prefer_gdi": auto_prefer_gdi,
        "auto_prefer_gdi_reason": auto_prefer_gdi_reason,
    }
