"""混合批次（XPS + RAW）分段提交、单次几何变换契约与三态打印批次调度模块。"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .gdi_print import print_xps_via_gdi
from .history_db import HistoryDB, IdempotencyConflictError
from .models import (
    BATCH_STATE_FAILED,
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
) -> dict:
    """按顺序分段提交 XPS / GDI / RAW 作业，确保几何变换仅应用一次，并持久化三态批次。"""
    if print_settings is not None:
        cfg = print_settings
    elif print_settings_store is not None:
        cfg = print_settings_store.get(printer_name)
    else:
        cfg = PrinterPrintSettings()
    segments = split_into_segments(records)
    if not segments:
        return {"ok": False, "status": "失败", "error": "没有可打印的面单", "segments": []}

    locked_page_ids = [ensure_record_page_id(r) for r in records]
    batch_channel = _infer_batch_channel(segments, cfg)

    batch_info: dict | None = None
    attempt_by_page_id: dict[str, str] = {}
    if history_db is not None:
        idem = (idempotency_key or "").strip() or f"auto_{uuid.uuid4().hex}"
        try:
            batch_info = history_db.begin_print_batch(
                idem,
                locked_page_ids,
                printer_name,
                channel=batch_channel,
                is_reprint=is_reprint,
                reprint_of_batch_id=reprint_of_batch_id,
            )
        except IdempotencyConflictError as exc:
            return {
                "ok": False,
                "blocked": True,
                "duplicate_submission": True,
                "status": "已拦截",
                "error": str(exc),
                "existing_batch_id": exc.existing_batch.get("batch_id"),
                "segments": [],
            }
        for att in batch_info.get("attempts", []):
            attempt_by_page_id[str(att["page_id"])] = str(att["attempt_id"])
            # 若同一页重复出现在批次中，也记录映射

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

        if seg.kind == "RAW":
            payload = build_raw_concat_bytes(seg.records)
            res = print_raw_bytes(payload, printer_name, job_name=seg_title, copies=cfg.copies)
            channel_used = "RAW"
        else:
            specs = [PageSpec(r.source_path, r.page_index) for r in seg.records]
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
                    res = print_xps_via_gdi(xps_bytes, printer_name, settings=cfg, job_name=seg_title)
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
                    res = print_xps_bytes(xps_bytes, printer_name, job_name=seg_title)
                    if not res.get("ok"):
                        # XPS 通道失败自动回退 GDI：必须重新生成无几何变换的干净 XPS，严禁双重偏移/缩放/份数！
                        xps_err = str(res.get("error", "") or "")
                        try:
                            gdi_clean_xps = build_reordered_xps_bytes(
                                specs, print_settings=None, apply_geometry=False
                            )
                            gdi_res = print_xps_via_gdi(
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
                            res["error"] = f"XPS失败({xps_err}); GDI回退也失败({gdi_res.get('error', '')})"

        seg_ok = bool(res.get("ok"))
        if seg_ok:
            any_ok = True
        else:
            all_ok = False

        status_label = "已打印(补打)" if (seg_ok and is_reprint) else ("已打印" if seg_ok else "失败")
        page_batch_state = BATCH_STATE_SUBMITTED if seg_ok else BATCH_STATE_FAILED
        job_id_str = "" if res.get("job_id") is None else str(res.get("job_id"))

        for r in seg.records:
            pid = ensure_record_page_id(r)
            r.print_status = status_label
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
        if is_reprint:
            note_parts.append("补打")
        if fallback_note:
            note_parts.append(fallback_note)
        if res.get("job_id"):
            note_parts.append(f"JobId={res.get('job_id')}")
        if res.get("error"):
            note_parts.append(str(res.get("error")))
        note_str = " | ".join(note_parts)

        if log_path is not None:
            append_print_log(log_path, printer_name, seg.records, status_label, note_str)

        if seg_ok and history_db is not None:
            history_db.record_printed_batch(seg.records, printer_name)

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

    if history_db is not None and batch_id:
        final_batch_status = (
            BATCH_STATE_SUBMITTED if all_ok else ("partial_failed" if any_ok else BATCH_STATE_FAILED)
        )
        history_db.update_batch_attempts(
            batch_id,
            attempt_updates,
            batch_status=final_batch_status,
            error_message=summary_err,
        )
        # 在操作日志记录提交/重打事件
        if is_reprint:
            ref_txt = f"（原批次：{reprint_of_batch_id}）" if reprint_of_batch_id else ""
            history_db.add_operation_log(
                "print_reprint" if all_ok else "print_error",
                item_count=len(records),
                batch_id=batch_id,
                printer_name=printer_name,
                status=final_batch_status,
                summary=f"重新打印本批次 {len(records)} 单至「{printer_name}」[{batch_channel.upper()}]{ref_txt}"
                + (f" · 失败：{summary_err}" if summary_err else ""),
                meta={
                    "channel": batch_channel.upper(),
                    "spool_job_ids": spool_job_ids,
                    "reprint_of_batch_id": reprint_of_batch_id,
                },
            )
        else:
            history_db.add_operation_log(
                "print_submit" if all_ok else "print_error",
                item_count=len(records),
                batch_id=batch_id,
                printer_name=printer_name,
                status=final_batch_status,
                summary=f"提交打印 {len(records)} 单至「{printer_name}」[{batch_channel.upper()}]"
                + (f" · JobId={','.join(str(x) for x in spool_job_ids)}" if spool_job_ids else "")
                + (f" · 失败：{summary_err}" if summary_err else ""),
                meta={"channel": batch_channel.upper(), "spool_job_ids": spool_job_ids},
            )

    # 渲染与打印核验（仅在后台线程执行，绝不阻塞 UI）
    verification_dict: dict | None = None
    if all_ok:
        if verify_spooler:
            verifier = verify_fn or verify_spool_jobs_completion
            try:
                vres = verifier(
                    printer_name,
                    spool_job_ids,
                    timeout_sec=verify_timeout_sec,
                )
            except TypeError:
                vres = verifier(printer_name, spool_job_ids)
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
        history_db.update_batch_verification(
            batch_id,
            verify_status="verified" if v_ok else v_state,
            verify_detail=v_detail,
            spool_job_ids=spool_job_ids,
            log_event=bool(verify_spooler or (not v_ok)),
        )

    return {
        "ok": all_ok,
        "partial_ok": any_ok and not all_ok,
        "batch_id": batch_id,
        "printer_name": printer_name,
        "page_count": len(records),
        "page_ids": locked_page_ids,
        "status": "已打印" if all_ok else ("部分失败" if any_ok else "失败"),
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
