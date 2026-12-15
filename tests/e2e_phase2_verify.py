"""二期 dist\\聚合单打印助手.exe 全流程端到端实测与验收脚本。

测试项：
1. 虚拟打印机连续两次提交同一作业 → 触发重复单号告警横幅、标红取消勾选、打印前拦截；
2. 顶部多关键词搜索 + 扫码枪回车精确定位与预览截图；
3. 图片版 XPS 条码在打包后 exe 内识别验证（验证 zxingcpp 打包有效）；
4. 加载 rules\\01_carrier_priority_zone.json 排序并打印到临时测试打印机（文件端口），回读校验页序与 PrintTicket 纸张；
5. GDI 兼容通道打印到临时测试打印机（文件端口），校验生成有效作业文件；
6. RAW (TSPL 3张) 在 exe 中按 JSON 规则重排后转发到临时测试打印机（文件端口），逐字节校验与预期拼接完全一致；
7. 打印设置弹窗截图 & 外部规则下拉截图；
8. 自动清理所有临时测试打印机和文件端口，确认不残留。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.mdparse import parse_file
from src.print_settings import PrinterPrintSettings, PrintSettingsStore
from src.printer_manager import VIRTUAL_DRIVER_NAME, VIRTUAL_PRINTER_NAME
from src.raw_parser import split_tspl_labels
from src.xps_print import print_xps_file

EXE_PATH = PROJECT_ROOT / "dist" / "聚合单打印助手.exe"
SAMPLES_DIR = PROJECT_ROOT / "samples"
OUT_DIR = PROJECT_ROOT / "test-out"

TEST_XPS_PRINTER = "聚合单二期XPS测试机"
TEST_GDI_PRINTER = "聚合单二期GDI测试机"
TEST_RAW_PRINTER = "聚合单二期RAW测试机"


def _run_ps(script: str) -> str:
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"PowerShell 失败 (exit={proc.returncode}): {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def add_file_port_printer(printer_name: str, file_port: Path) -> None:
    file_port.parent.mkdir(parents=True, exist_ok=True)
    if file_port.exists():
        file_port.unlink()
    ep = str(file_port.resolve()).replace("'", "''")
    en = printer_name.replace("'", "''")
    ed = VIRTUAL_DRIVER_NAME.replace("'", "''")
    _run_ps(f"""
$ErrorActionPreference = 'Stop'
if (Get-Printer -Name '{en}' -ErrorAction SilentlyContinue) {{
    Get-PrintJob -PrinterName '{en}' -ErrorAction SilentlyContinue | Remove-PrintJob -ErrorAction SilentlyContinue
    Remove-Printer -Name '{en}'
}}
if (-not (Get-PrinterPort -Name '{ep}' -ErrorAction SilentlyContinue)) {{
    Add-PrinterPort -Name '{ep}'
}}
Add-Printer -Name '{en}' -DriverName '{ed}' -PortName '{ep}'
""")


def remove_file_port_printer(printer_name: str, file_port: Path) -> None:
    ep = str(file_port.resolve()).replace("'", "''")
    en = printer_name.replace("'", "''")
    subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            f"""
$ErrorActionPreference = 'SilentlyContinue'
if (Get-Printer -Name '{en}') {{
    Get-PrintJob -PrinterName '{en}' | Remove-PrintJob
    Remove-Printer -Name '{en}'
}}
Start-Sleep -Milliseconds 900
for ($i = 0; $i -lt 4; $i++) {{
    if (Get-PrinterPort -Name '{ep}') {{
        Remove-PrinterPort -Name '{ep}'
        Start-Sleep -Milliseconds 600
    }} else {{
        break
    }}
}}
exit 0
""",
        ],
        capture_output=True,
        text=True,
    )


def _prepare_work_dir(name: str) -> Path:
    wd = OUT_DIR / f"work_{name}"
    if wd.exists():
        shutil.rmtree(wd, ignore_errors=True)
    wd.mkdir(parents=True, exist_ok=True)
    shutil.copytree(PROJECT_ROOT / "rules", wd / "rules")
    shutil.copy2(PROJECT_ROOT / "carriers.json", wd / "carriers.json")
    return wd


def _run_exe(args: list[str], *, base_dir: Path, timeout: int = 45) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["JUHE_BASE_DIR"] = str(base_dir)
    env["JUHE_MUTE_BEEP"] = "1"
    return subprocess.run(
        [str(EXE_PATH), *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _wait_file_stable(path: Path, timeout: float = 15.0, min_bytes: int = 10) -> int:
    deadline = time.monotonic() + timeout
    last_size = -1
    stable_ticks = 0
    while time.monotonic() < deadline:
        if path.is_file():
            sz = path.stat().st_size
            if sz >= min_bytes:
                if sz == last_size:
                    stable_ticks += 1
                    if stable_ticks >= 3:
                        return sz
                else:
                    stable_ticks = 0
                    last_size = sz
        time.sleep(0.25)
    return path.stat().st_size if path.is_file() else 0


def main() -> None:
    assert EXE_PATH.is_file(), f"未找到 exe: {EXE_PATH}"
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    xps_port = OUT_DIR / "p2-xps-target.xps"
    gdi_port = OUT_DIR / "p2-gdi-target.xps"
    raw_port = OUT_DIR / "p2-raw-target.raw"

    report: dict = {}

    try:
        # 清理虚拟打印机队列残留
        _run_ps(
            f"Get-PrintJob -PrinterName '{VIRTUAL_PRINTER_NAME}' -ErrorAction SilentlyContinue | Remove-PrintJob -ErrorAction SilentlyContinue"
        )

        # ------------------------------------------------------------------
        # 1. 同一作业打两次进虚拟打印机 → 重复告警横幅 + 标红取消勾选 + 打印拦截
        # ------------------------------------------------------------------
        print("[1/7] 测试：同一作业打两次进虚拟打印机 → 重复报错与拦截...")
        wd_dup = _prepare_work_dir("dup")
        dup_json = OUT_DIR / "p2-dup-result.json"
        dup_png = OUT_DIR / "p2-duplicate-banner.png"
        env_dup = os.environ.copy()
        env_dup["JUHE_BASE_DIR"] = str(wd_dup)
        env_dup["JUHE_MUTE_BEEP"] = "1"

        proc = subprocess.Popen(
            [
                str(EXE_PATH),
                "--wait-jobs", "2",
                "--wait-timeout", "25",
                "--check-all-before-print",
                "--duplicate-policy", "block",
                "--print-to", "Microsoft Print to PDF",
                "--screenshot", str(dup_png),
                "--result-json", str(dup_json),
                "--auto-exit",
            ],
            env=env_dup,
        )
        time.sleep(2.5)
        r_job1 = print_xps_file(SAMPLES_DIR / "sample-24.xps", VIRTUAL_PRINTER_NAME, job_name="DupTest_Job1")
        time.sleep(0.8)
        r_job2 = print_xps_file(SAMPLES_DIR / "sample-24.xps", VIRTUAL_PRINTER_NAME, job_name="DupTest_Job2")
        assert r_job1["ok"] and r_job2["ok"], f"提交到虚拟打印机失败: {r_job1}, {r_job2}"
        proc.wait(timeout=35)
        assert proc.returncode == 0, f"exe 异常退出 code={proc.returncode}"

        dup_data = json.loads(dup_json.read_text(encoding="utf-8"))
        assert dup_data["received_jobs"] == 2, dup_data
        assert dup_data["total_rows"] == 48, dup_data
        assert dup_data["duplicate_rows"] == 24, dup_data
        assert dup_data["alert_visible"] is True, dup_data
        assert dup_data["print_result"]["blocked"] is True, dup_data["print_result"]
        assert (wd_dup / "data" / "history.sqlite").is_file()
        report["duplicate_test"] = {
            "received_jobs": dup_data["received_jobs"],
            "total_rows": dup_data["total_rows"],
            "duplicate_rows": dup_data["duplicate_rows"],
            "alert_visible": dup_data["alert_visible"],
            "alert_text": dup_data["alert_text"],
            "blocked": dup_data["print_result"]["blocked"],
            "blocked_error": dup_data["print_result"]["error"],
            "screenshot": str(dup_png),
        }
        print("  OK:", report["duplicate_test"]["blocked_error"])

        # ------------------------------------------------------------------
        # 2. 搜索过滤 + 扫码枪定位截图
        # ------------------------------------------------------------------
        print("[2/7] 测试：搜索过滤与扫码枪精确定位...")
        wd_search = _prepare_work_dir("search")
        search_json = OUT_DIR / "p2-search-result.json"
        search_png = OUT_DIR / "p2-search-result.png"
        cp = _run_exe(
            [
                "--import-file", str(SAMPLES_DIR / "sample-24.xps"),
                "--search", "圆通 广东省",
                "--screenshot", str(search_png),
                "--result-json", str(search_json),
                "--auto-exit",
            ],
            base_dir=wd_search,
        )
        assert cp.returncode == 0, cp.stderr
        s_data = json.loads(search_json.read_text(encoding="utf-8"))
        assert s_data["visible_rows"] == 5, f"预期圆通+广东省 5 条，实际 {s_data['visible_rows']}"

        wd_scan = _prepare_work_dir("scan")
        scan_json = OUT_DIR / "p2-scan-result.json"
        scan_png = OUT_DIR / "p2-scan-locate.png"
        cp2 = _run_exe(
            [
                "--import-file", str(SAMPLES_DIR / "sample-24.xps"),
                "--scan", "78000000000202",
                "--screenshot", str(scan_png),
                "--result-json", str(scan_json),
                "--auto-exit",
            ],
            base_dir=wd_scan,
        )
        assert cp2.returncode == 0, cp2.stderr
        sc_data = json.loads(scan_json.read_text(encoding="utf-8"))
        assert sc_data["scan_found"] is True and sc_data["selected_row"] == 23, sc_data
        report["search_and_scan"] = {
            "search_query": "圆通 广东省",
            "search_visible_rows": s_data["visible_rows"],
            "search_screenshot": str(search_png),
            "scan_tracking": "78000000000202",
            "scan_found": sc_data["scan_found"],
            "scan_selected_row_1based": sc_data["selected_row"] + 1,
            "scan_screenshot": str(scan_png),
        }
        print("  OK: 搜索命中 5 条，扫码定位第 24 行")

        # ------------------------------------------------------------------
        # 3. 打包 exe 内验证图片 XPS 条码解码 (zxing-cpp)
        # ------------------------------------------------------------------
        print("[3/7] 测试：exe 内图片版 XPS 条码识别...")
        wd_img = _prepare_work_dir("imgxps")
        img_json = OUT_DIR / "p2-img-barcode-result.json"
        cp_img = _run_exe(
            [
                "--import-file", str(SAMPLES_DIR / "synth-image-barcode.xps"),
                "--result-json", str(img_json),
                "--auto-exit",
            ],
            base_dir=wd_img,
        )
        assert cp_img.returncode == 0, cp_img.stderr
        img_data = json.loads(img_json.read_text(encoding="utf-8"))
        assert img_data["total_rows"] == 1
        assert img_data["sorted_order"][0]["tracking_no"] == "SF1234567890123", img_data
        assert img_data["sorted_order"][0]["carrier"] == "顺丰", img_data
        report["exe_image_xps_barcode"] = img_data["sorted_order"][0]
        print("  OK: exe 内识别出 SF1234567890123 (顺丰)")

        # ------------------------------------------------------------------
        # 4. 建立临时测试打印机：JSON 规则排序 + PrintTicket XPS 打印回读校验
        # ------------------------------------------------------------------
        print("[4/7] 测试：JSON 规则排序 + XPS 打印到测试打印机并回读校验...")
        add_file_port_printer(TEST_XPS_PRINTER, xps_port)
        wd_xps = _prepare_work_dir("xps_rule")
        store = PrintSettingsStore(wd_xps / "config" / "print_settings.json")
        store.set(
            TEST_XPS_PRINTER,
            PrinterPrintSettings(
                paper_preset="100x150",
                width_mm=100.0,
                height_mm=150.0,
                orientation="portrait",
                scale_mode="actual",
                copies=1,
            ),
        )
        xps_json = OUT_DIR / "p2-rule-xps-result.json"
        exported_pt_xps = OUT_DIR / "p2-exported-pt.xps"
        cp_xps = _run_exe(
            [
                "--import-file", str(SAMPLES_DIR / "sample-24.xps"),
                "--sort-rule", "01_carrier_priority_zone",
                "--export-xps", str(exported_pt_xps),
                "--print-to", TEST_XPS_PRINTER,
                "--result-json", str(xps_json),
                "--auto-exit",
            ],
            base_dir=wd_xps,
        )
        assert cp_xps.returncode == 0, cp_xps.stderr
        xps_data = json.loads(xps_json.read_text(encoding="utf-8"))
        assert xps_data["print_result"]["ok"] is True, xps_data["print_result"]

        recv_size = _wait_file_stable(xps_port, timeout=15.0, min_bytes=50000)
        assert recv_size > 50000, f"XPS 目标文件大小异常: {recv_size}"
        reparsed = parse_file(xps_port)
        expected_order = [r["tracking_no"] for r in xps_data["sorted_order"]]
        actual_order = [r.tracking_no for r in reparsed]
        assert actual_order == expected_order, f"页序不一致:\nexpected={expected_order}\nactual={actual_order}"
        # 校验中通在圆通前且 155 在 165 前
        assert reparsed[0].carrier == "中通" and reparsed[0].three_seg_code.startswith("155-")
        assert reparsed[3].carrier == "中通" and reparsed[3].three_seg_code.startswith("600-")
        assert reparsed[4].carrier == "圆通"

        # 校验 PrintTicket 纸张写入
        with zipfile.ZipFile(exported_pt_xps, "r") as zf:
            pt_xml = zf.read("Metadata/Job_PT.xml").decode("utf-8")
            assert "psk:PageMediaSize" in pt_xml and ">100000<" in pt_xml and ">150000<" in pt_xml
        report["json_rule_xps_print"] = {
            "rule": "01_carrier_priority_zone",
            "target_bytes": recv_size,
            "pages_verified": len(reparsed),
            "order_exact_match": True,
            "first_5_tracking": actual_order[:5],
            "print_ticket_verified": "100000x150000 um (100x150mm)",
        }
        print(f"  OK: 回读 {len(reparsed)} 页 100% 顺序一致，文件 {recv_size} 字节，PrintTicket 已验证")

        # ------------------------------------------------------------------
        # 5. GDI 兼容模式通道测试
        # ------------------------------------------------------------------
        print("[5/7] 测试：GDI 兜底通道打印到测试打印机...")
        add_file_port_printer(TEST_GDI_PRINTER, gdi_port)
        wd_gdi = _prepare_work_dir("gdi")
        store_gdi = PrintSettingsStore(wd_gdi / "config" / "print_settings.json")
        store_gdi.set(
            TEST_GDI_PRINTER,
            PrinterPrintSettings(
                paper_preset="76x130",
                width_mm=76.0,
                height_mm=130.0,
                compat_gdi=True,
                dpi=203,
            ),
        )
        gdi_json = OUT_DIR / "p2-gdi-result.json"
        cp_gdi = _run_exe(
            [
                "--import-file", str(SAMPLES_DIR / "synth-image-barcode.xps"),
                "--print-to", TEST_GDI_PRINTER,
                "--result-json", str(gdi_json),
                "--auto-exit",
            ],
            base_dir=wd_gdi,
        )
        assert cp_gdi.returncode == 0, cp_gdi.stderr
        gdi_data = json.loads(gdi_json.read_text(encoding="utf-8"))
        assert gdi_data["print_result"]["ok"] is True, gdi_data["print_result"]
        gdi_size = _wait_file_stable(gdi_port, timeout=15.0, min_bytes=5000)
        assert gdi_size > 5000, f"GDI 输出文件过小: {gdi_size}"
        report["gdi_channel_test"] = {
            "ok": gdi_data["print_result"]["ok"],
            "channel": gdi_data["print_result"]["segments"][0]["channel"],
            "job_id": gdi_data["print_result"]["job_id"],
            "output_bytes": gdi_size,
        }
        print(f"  OK: GDI 通道生成有效打印作业 ({gdi_size} 字节)")

        # ------------------------------------------------------------------
        # 6. RAW (TSPL 3张) 在 exe 中按 JSON 规则重排并原样转发到测试打印机
        # ------------------------------------------------------------------
        print("[6/7] 测试：RAW (TSPL) 按新顺序转发并逐字节校验...")
        add_file_port_printer(TEST_RAW_PRINTER, raw_port)
        wd_raw = _prepare_work_dir("raw")
        raw_json = OUT_DIR / "p2-raw-result.json"
        cp_raw = _run_exe(
            [
                "--import-file", str(SAMPLES_DIR / "synth-tspl-3.raw"),
                "--sort-rule", "01_carrier_priority_zone",
                "--print-to", TEST_RAW_PRINTER,
                "--result-json", str(raw_json),
                "--auto-exit",
            ],
            base_dir=wd_raw,
        )
        assert cp_raw.returncode == 0, cp_raw.stderr
        raw_data = json.loads(raw_json.read_text(encoding="utf-8"))
        assert raw_data["print_result"]["ok"] is True, raw_data["print_result"]

        raw_size = _wait_file_stable(raw_port, timeout=15.0, min_bytes=100)
        received_raw = raw_port.read_bytes()
        orig_slices = split_tspl_labels((SAMPLES_DIR / "synth-tspl-3.raw").read_bytes())
        # 原顺序：0=顺丰, 1=极兔, 2=中通
        # 规则 1 优先级：中通 → 圆通 → 顺丰 → 极兔 => 重排后顺序为 [2, 0, 1]
        expected_raw = orig_slices[2] + orig_slices[0] + orig_slices[1]
        assert received_raw == expected_raw, (
            f"RAW 字节不一致! received={len(received_raw)}B, expected={len(expected_raw)}B"
        )
        report["raw_channel_test"] = {
            "ok": True,
            "sorted_carriers": [r["carrier"] for r in raw_data["sorted_order"]],
            "sorted_tracking": [r["tracking_no"] for r in raw_data["sorted_order"]],
            "received_bytes": raw_size,
            "byte_exact_match": True,
        }
        print(f"  OK: RAW 接收 {raw_size} 字节，按 [中通, 顺丰, 极兔] 重排后与原片逐字节完全一致")

        # 先清理测试打印机再截 UI 弹窗，确保打印机列表干净
        remove_file_port_printer(TEST_XPS_PRINTER, xps_port)
        remove_file_port_printer(TEST_GDI_PRINTER, gdi_port)
        remove_file_port_printer(TEST_RAW_PRINTER, raw_port)

        # ------------------------------------------------------------------
        # 7. 打印设置弹窗截图 & 外部规则下拉截图
        # ------------------------------------------------------------------
        print("[7/7] 生成打印设置弹窗与规则下拉截图...")
        wd_ui = _prepare_work_dir("ui_shots")
        ps_png = OUT_DIR / "p2-print-settings.png"
        rules_png = OUT_DIR / "p2-rules-dropdown.png"
        cp_ps = _run_exe(
            [
                "--import-file", str(SAMPLES_DIR / "sample-24.xps"),
                "--open-print-settings",
                "--screenshot", str(ps_png),
                "--auto-exit",
            ],
            base_dir=wd_ui,
        )
        assert cp_ps.returncode == 0 and ps_png.is_file()

        wd_ui2 = _prepare_work_dir("ui_shots2")
        cp_rl = _run_exe(
            [
                "--import-file", str(SAMPLES_DIR / "sample-24.xps"),
                "--open-rules-dropdown",
                "--screenshot", str(rules_png),
                "--auto-exit",
            ],
            base_dir=wd_ui2,
        )
        assert cp_rl.returncode == 0 and rules_png.is_file()
        report["ui_screenshots"] = {
            "print_settings": str(ps_png),
            "rules_dropdown": str(rules_png),
        }
        print("  OK: 全部 5 张验收截图已生成")

    finally:
        print("清理临时测试打印机与本地文件端口...")
        remove_file_port_printer(TEST_XPS_PRINTER, xps_port)
        remove_file_port_printer(TEST_GDI_PRINTER, gdi_port)
        remove_file_port_printer(TEST_RAW_PRINTER, raw_port)
        # 确认当前打印机列表
        printers_after = _run_ps("(Get-Printer | Select-Object -ExpandProperty Name) -join ', '")
        report["printers_after_cleanup"] = printers_after
        print("清理后本机打印机：", printers_after)

    summary_path = OUT_DIR / "e2e-phase2-summary.json"
    summary_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n全部二期端到端验收通过！摘要已保存到 {summary_path}")


if __name__ == "__main__":
    main()
