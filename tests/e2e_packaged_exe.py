"""Milestone 5：脱离源码目录的独立打包 `顺单聚合打印台.exe` 全链路端到端验收脚本。

严守安全铁律：
- 全程在全新干净的临时空白目录中运行复制过去的独立 `顺单聚合打印台.exe`（不设 JUHE_BASE_DIR、脱离源码与 .venv）；
- 绝不触碰任何真实 Windows 打印队列、驱动、端口、注册表或 Print Spooler；
- 验收完毕验证 0 残留子进程（含 0 残留 powershell.exe）并彻底删除临时目录。

验证项：
1. 单文件首次运行自愈：在空白目录自动释放 carriers.json、config/sort_presets.json、rules/* 且二次启动绝不覆盖用户自定义内容；
2. 打包资源与 Qt SVG 插件验证：窗口图标有效 + 4 个 SVG 图标在 _MEIPASS 存在且 QPixmap 真实渲染非空；
3. 核心业务闭环（全部在独立 .exe 进程内真实执行）：
   - 导入多快递合成面单（含 18 位前导零运单号 001234567890123456 + 一单多款 3 款商品含前导零 SKU 001234/005678/009012）；
   - 导入重复单 + 缺单号待核单 + 纯图片无文字层 Code128 条码单（验证打包内 zxing-cpp 真解码）+ 共享 SIZE/GAP 头 TSPL RAW；
   - 验证默认隐私脱敏生效（抽屉零明文姓名/手机号/详址）、重复与待核默认取消勾选拦截、告警横幅显示；
   - 验证 JSON 规则重排 + 跨作业无损 XPS 重写（带 Metadata/Job_PT.xml）+ GDI 几何无双倍叠加校验 + TSPL 重排共享头自动注入；
   - 验证按当前筛选与屏序导出 .xlsx，用 openpyxl 回读校验屏序、一单多款连续保原序、18 位前导零运单号与 001234 SKU 100% str + '@' 文本格式、零明文手机号/详址；
   - 验证写入 submitting 模拟崩溃批次后二次启动 .exe 自动转为 unknown 并正确检出，同时验证搜索过滤态仅锁定可见页；
4. 真 .exe 实窗口截图输出到 docs/screenshots_m4/10_packaged_exe_verify.png；
5. 退出后 0 残留进程 + 清理全部临时文件。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import openpyxl

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.history_db import HistoryDB
from src.mdparse import parse_file
from src.models import BATCH_STATE_UNKNOWN
from src.paths import DEFAULT_EXTERNAL_FILES
from src.xps_rewriter import (
    CONTENT_TYPE_BY_EXT,
    MSXPS_NS,
    REL_FIXED_REP,
    _build_content_types_xml,
    _build_rels_xml,
)
from tests.gen_synthetic_samples import generate_image_only_barcode_xps

DIST_EXE = PROJECT_ROOT / "dist" / "顺单聚合打印台.exe"
SCREENSHOT_OUT = PROJECT_ROOT / "docs" / "screenshots_m4" / "10_packaged_exe_verify.png"


def _make_text_xps(output_path: Path, pages_lines: list[list[tuple[float, float, float, str]]]) -> Path:
    """生成标准 MS XPS 多页文本面单（所有内容均为脱敏合成测试数据）。"""
    width_dip = "287.24"
    height_dip = "491.34"
    parts: dict[str, bytes] = {}
    ct: dict[str, str] = {}
    fdoc_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<FixedDocument xmlns="{MSXPS_NS}">',
    ]

    for idx, lines in enumerate(pages_lines, start=1):
        glyphs = []
        for x, y, fs, text in lines:
            glyphs.append(
                f'  <Glyphs FontUri="/Documents/1/Resources/Fonts/sim.odttf" '
                f'FontRenderingEmSize="{fs}" OriginX="{x}" OriginY="{y}" '
                f'UnicodeString="{xml_escape(text)}" />'
            )
        fpage = (
            f'<FixedPage Width="{width_dip}" Height="{height_dip}" xmlns="{MSXPS_NS}" xml:lang="zh-CN">\n'
            + "\n".join(glyphs)
            + "\n</FixedPage>"
        ).encode("utf-8")
        p_key = f"Documents/1/Pages/{idx}.fpage"
        parts[p_key] = fpage
        ct[p_key] = CONTENT_TYPE_BY_EXT[".fpage"]
        fdoc_lines.append(f'  <PageContent Source="/{p_key}" Width="{width_dip}" Height="{height_dip}" />')

    fdoc_lines.append("</FixedDocument>")
    parts["Documents/1/FixedDocument.fdoc"] = "\n".join(fdoc_lines).encode("utf-8")
    ct["Documents/1/FixedDocument.fdoc"] = CONTENT_TYPE_BY_EXT[".fdoc"]

    fdseq = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<FixedDocumentSequence xmlns="{MSXPS_NS}">\n'
        '  <DocumentReference Source="/Documents/1/FixedDocument.fdoc" />\n'
        "</FixedDocumentSequence>"
    ).encode("utf-8")
    parts["FixedDocumentSequence.fdseq"] = fdseq
    ct["FixedDocumentSequence.fdseq"] = CONTENT_TYPE_BY_EXT[".fdseq"]
    parts["_rels/.rels"] = _build_rels_xml([("/FixedDocumentSequence.fdseq", REL_FIXED_REP)])
    ct["_rels/.rels"] = CONTENT_TYPE_BY_EXT[".rels"]
    parts["[Content_Types].xml"] = _build_content_types_xml(ct)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for k, v in parts.items():
            zf.writestr(k, v)
    return output_path


def _make_shared_header_tspl(output_path: Path) -> Path:
    """生成仅在文件顶部出现一次 SIZE/GAP 共享头的 3 张 TSPL 热敏面单（原序：极兔→顺丰→中通）。"""
    payload = (
        "SIZE 76 mm,130 mm\r\n"
        "GAP 2 mm,0 mm\r\n"
        "DIRECTION 1\r\n"
        "CLS\r\n"
        'TEXT 20,20,"TSS24.BF2",0,1,1,"极兔速递 956025"\r\n'
        'BARCODE 40,60,"128",80,1,0,2,2,"JT5201314000001"\r\n'
        'TEXT 20,160,"TSS24.BF2",0,3,3,"210-B15-08"\r\n'
        'TEXT 20,250,"TSS24.BF2",0,1,1,"收: 周测试 13433334444"\r\n'
        'TEXT 20,290,"TSS24.BF2",0,1,1,"浙江省杭州市余杭区文一西路66号"\r\n'
        'TEXT 20,420,"TSS24.BF2",0,1,1,"品名: 运动鞋 白色 42"\r\n'
        "PRINT 1,1\r\n"
        "CLS\r\n"
        'TEXT 20,20,"TSS24.BF2",0,1,1,"顺丰速运 95338"\r\n'
        'BARCODE 40,60,"128",80,1,0,2,2,"SF9988776655443"\r\n'
        'TEXT 20,160,"TSS24.BF2",0,3,3,"755-A02-01"\r\n'
        'TEXT 20,250,"TSS24.BF2",0,1,1,"收: 孙测试 13522223333"\r\n'
        'TEXT 20,290,"TSS24.BF2",0,1,1,"广东省深圳市南山区深南大道88号"\r\n'
        'TEXT 20,420,"TSS24.BF2",0,1,1,"品名: 纯棉卫衣 藏青 L"\r\n'
        "PRINT 1,1\r\n"
        "CLS\r\n"
        'TEXT 20,20,"TSS24.BF2",0,1,1,"中通快递 www.zto.com 95311"\r\n'
        'BARCODE 40,60,"128",80,1,0,2,2,"78123456789012"\r\n'
        'TEXT 20,160,"TSS24.BF2",0,3,3,"100-C09-03"\r\n'
        'TEXT 20,250,"TSS24.BF2",0,1,1,"收: 赵测试 13611112222"\r\n'
        'TEXT 20,290,"TSS24.BF2",0,1,1,"北京市海淀区中关村西路10号"\r\n'
        'TEXT 20,420,"TSS24.BF2",0,1,1,"品名: 帆布包 黑色 M"\r\n'
        "PRINT 1,1\r\n"
    ).encode("utf-8")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(payload)
    return output_path


def _snapshot_pids(image_names: tuple[str, ...]) -> dict[str, set[int]]:
    """通过 tasklist 查询指定进程名的当前 PID 集合（零 PowerShell 依赖）。"""
    out: dict[str, set[int]] = {name.lower(): set() for name in image_names}
    proc = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        encoding="gbk",
        errors="replace",
    )
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 2:
            img = parts[0].lower()
            if img in out:
                try:
                    out[img].add(int(parts[1]))
                except ValueError:
                    pass
    return out


def _pick_e2e_tcp_port(preferred: int = 19000) -> int:
    """优先使用 19000；若宿主机已有运行中实例占着 19000，则自动分配隔离空闲端口避免干扰现网。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind(("127.0.0.1", preferred))
        return preferred
    except OSError:
        pass
    finally:
        probe.close()

    ephem = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        ephem.bind(("127.0.0.1", 0))
        return int(ephem.getsockname()[1])
    finally:
        ephem.close()


def _run_isolated_exe(
    exe_path: Path,
    args: list[str],
    *,
    timeout: int = 90,
    tcp_port: int | None = None,
) -> subprocess.CompletedProcess:
    """脱离源码目录与 .venv 运行独立单文件 .exe（清除 JUHE_BASE_DIR）。"""
    env = os.environ.copy()
    env.pop("JUHE_BASE_DIR", None)
    env.pop("PYTHONPATH", None)
    env.pop("QT_QPA_PLATFORM", None)
    if tcp_port is not None and int(tcp_port) != 19000:
        env["JUHE_TCP_PORT"] = str(int(tcp_port))
    else:
        env.pop("JUHE_TCP_PORT", None)
    return subprocess.run(
        [str(exe_path), *args],
        cwd=str(exe_path.parent),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot_c_temp_artifacts() -> dict[str, list[str]]:
    """快照 C 盘默认用户 Temp 目录中的 _MEI* 与 *shundan*/*juhe* 条目（用于验证零 C 盘写入）。"""
    candidates: list[Path] = []
    for p in (
        Path.home() / "AppData" / "Local" / "Temp",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Temp" if os.environ.get("LOCALAPPDATA") else None,
    ):
        if p is not None and p.is_dir():
            rp = p.resolve()
            if rp not in candidates:
                candidates.append(rp)

    mei_entries: list[str] = []
    shundan_entries: list[str] = []
    for td in candidates:
        try:
            for item in td.iterdir():
                nm_low = item.name.lower()
                if item.name.upper().startswith("_MEI"):
                    mei_entries.append(str(item.resolve()))
                if "shundan" in nm_low or "juhe" in nm_low:
                    shundan_entries.append(str(item.resolve()))
        except OSError:
            pass
    return {
        "mei": sorted(set(mei_entries)),
        "shundan": sorted(set(shundan_entries)),
    }


def run_e2e(exe_path: Path | None = None) -> dict:
    target_exe = Path(exe_path).resolve() if exe_path else DIST_EXE
    if not target_exe.is_file():
        raise FileNotFoundError(f"未找到打包产物: {target_exe}，请先运行 build_exe.ps1")

    e2e_port = _pick_e2e_tcp_port(19000)
    before_pids = _snapshot_pids(("顺单聚合打印台.exe", "powershell.exe", "shundan_ocr_worker.exe"))
    before_c_temp = _snapshot_c_temp_artifacts()

    # 严格在 D: 盘（项目所在非 C 盘）下建立空白隔离测试目录，测试本身绝不写 C 盘
    e2e_parent = PROJECT_ROOT / ".e2e_tmp"
    e2e_parent.mkdir(parents=True, exist_ok=True)
    tmp_root = Path(tempfile.mkdtemp(prefix="shundan_m5_e2e_", dir=str(e2e_parent))).resolve()
    assert tmp_root.drive.upper() != "C:", f"E2E 隔离目录不得位于 C 盘: {tmp_root}"
    iso_dir = tmp_root / "isolated_app"
    samples_dir = tmp_root / "samples"
    out_dir = tmp_root / "outputs"
    iso_dir.mkdir(parents=True, exist_ok=True)
    samples_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    summary: dict = {
        "exe_path": str(target_exe),
        "exe_bytes": target_exe.stat().st_size,
        "exe_sha256": _sha256_file(target_exe),
        "e2e_tcp_port": e2e_port,
        "isolated_dir": str(iso_dir),
        "checks": {},
    }

    try:
        # 复制唯一 .exe 到彻底空白目录
        iso_exe = iso_dir / "顺单聚合打印台.exe"
        shutil.copy2(target_exe, iso_exe)
        assert list(iso_dir.iterdir()) == [iso_exe], "隔离目录初始状态不干净"

        # ===================================================================
        # Stage 1: 首次空白目录启动自愈 + SVG 插件与图标验证
        # ===================================================================
        stage1_json = out_dir / "stage1.json"
        cp1 = _run_isolated_exe(
            iso_exe,
            ["--auto-exit", "--skip-wizard", "--result-json", str(stage1_json)],
            tcp_port=e2e_port,
        )
        assert cp1.returncode == 0, f"Stage 1 失败: exit={cp1.returncode}, stderr={cp1.stderr}"
        s1 = json.loads(stage1_json.read_text(encoding="utf-8"))
        assert s1["frozen"] is True, "未处于 PyInstaller frozen 模式"
        assert bool(s1["meipass"]), "sys._MEIPASS 为空"
        meipass_p = Path(s1["meipass"]).resolve()
        assert meipass_p.drive.upper() == iso_dir.drive.upper() and meipass_p.drive.upper() != "C:", (
            f"PyInstaller _MEIPASS 必须落在非 C 盘 (.exe 所在盘): {meipass_p}"
        )
        assert meipass_p.parent == (iso_dir / "runtime_tmp").resolve(), (
            f"PyInstaller _MEIPASS 未解压至 <exe_dir>\\runtime_tmp: {meipass_p}"
        )
        assert Path(s1["base_dir"]).resolve() == iso_dir, f"base_dir 异常: {s1['base_dir']} != {iso_dir}"
        expected_tmp = (iso_dir / "tmp").resolve()
        expected_exp = (iso_dir / "exports").resolve()
        assert Path(s1["temp_dir"]).resolve() == expected_tmp, f"temp_dir 异常: {s1['temp_dir']}"
        assert Path(s1["env_temp"]).resolve() == expected_tmp, f"TEMP 未重定向至数据盘: {s1['env_temp']}"
        assert Path(s1["env_tmp"]).resolve() == expected_tmp, f"TMP 未重定向至数据盘: {s1['env_tmp']}"
        assert Path(s1["tempfile_gettempdir"]).resolve() == expected_tmp, (
            f"tempfile.gettempdir() 未重定向至数据盘: {s1['tempfile_gettempdir']}"
        )
        assert Path(s1["exports_dir"]).resolve() == expected_exp, f"exports_dir 异常: {s1['exports_dir']}"
        assert s1["window_icon_valid"] is True, "打包 .exe 窗口图标加载失败"
        assert s1.get("tcp_receiver_listening") is True, f"独立 .exe 未拉起本地 TCP 拦截接收器: {s1}"
        assert s1.get("tcp_endpoint") == f"127.0.0.1:{e2e_port}", f"TCP 监听端点异常: {s1.get('tcp_endpoint')}"

        # 预置一个陈旧残留 _MEI* 目录，验证 Stage 2 启动时自动安全清理
        stale_mei = iso_dir / "runtime_tmp" / "_MEI0000stale99"
        stale_mei.mkdir(parents=True, exist_ok=True)
        (stale_mei / "orphan.tmp").write_text("stale", encoding="utf-8")

        for svg_name, info in s1["svg_icons"].items():
            assert info["exists"] is True, f"内嵌 SVG 缺失: {svg_name}"
            assert info["pixmap_valid"] is True, f"QtSvg 插件未能渲染 SVG: {svg_name} ({info})"

        for rel in DEFAULT_EXTERNAL_FILES:
            p = iso_dir / rel
            assert p.is_file() and p.stat().st_size > 0, f"首次运行未释放默认外部文件: {rel}"

        # 写入用户自定义标记，验证后续启动绝不覆盖已有外部文件
        custom_marker = "\n<!-- SHUNDAN_USER_CUSTOM_KEEP -->\n"
        readme_path = iso_dir / "rules" / "README.md"
        readme_path.write_text(readme_path.read_text(encoding="utf-8") + custom_marker, encoding="utf-8")

        summary["checks"]["stage1_self_heal_and_svg"] = {
            "passed": True,
            "frozen": s1["frozen"],
            "meipass": s1["meipass"],
            "env_temp": s1["env_temp"],
            "exports_dir": s1["exports_dir"],
            "tcp_receiver_listening": s1.get("tcp_receiver_listening"),
            "tcp_endpoint": s1.get("tcp_endpoint"),
            "window_icon_valid": s1["window_icon_valid"],
            "svg_icons_valid": all(v["pixmap_valid"] for v in s1["svg_icons"].values()),
            "released_files": list(DEFAULT_EXTERNAL_FILES),
            "external_rules_loaded": s1["external_rules_loaded"],
        }

        # ===================================================================
        # 构造全脱敏合成测试面单（4 份）
        # ===================================================================
        job1_xps = _make_text_xps(
            samples_dir / "job1_multi_carriers.xps",
            [
                # Page 1: 中通 + 18 位前导零运单号 + 一单多款 3 款商品（含前导零 SKU 001234/005678/009012）
                [
                    (15, 22, 10, "中通快递 www.zto.com 95311"),
                    (15, 52, 12, "001234567890123456"),
                    (15, 115, 26, "646-P06-00-229"),
                    (15, 205, 10, "收"),
                    (36, 205, 10, "陈小明 13812345678"),
                    (36, 225, 10, "广东省深圳市南山区高新南九道88号科技大厦1203室"),
                    (15, 305, 10, "寄"),
                    (36, 305, 9, "测试示范仓 13900001111"),
                    (15, 365, 10, "1. [001234] 纯棉短袖T恤 黑色/XL ×2件"),
                    (15, 385, 10, "2) SKU:005678 休闲长裤 (白色 M码) *3"),
                    (15, 405, 10, "③ 货号:009012 运动船袜 5双"),
                    (15, 430, 9, "买家备注: 加急打包请勿挤压"),
                ],
                # Page 2: 圆通
                [
                    (15, 22, 10, "圆通速递 95554"),
                    (15, 52, 12, "YT9876543210123"),
                    (15, 115, 26, "210-B15-08"),
                    (15, 205, 10, "收"),
                    (36, 205, 10, "李小红 13987654321"),
                    (36, 225, 10, "浙江省杭州市西湖区文三路99号2栋501室"),
                    (15, 305, 10, "寄"),
                    (36, 305, 9, "测试示范仓 13900001111"),
                    (15, 385, 10, "1. [YT-001] 冰丝防晒衣 浅灰/M ×1件"),
                ],
                # Page 3: 顺丰
                [
                    (15, 22, 10, "顺丰速运 95338"),
                    (15, 52, 12, "SF1002003004005"),
                    (15, 115, 26, "755-A02-01"),
                    (15, 205, 10, "收"),
                    (36, 205, 10, "王小强 13766668888"),
                    (36, 225, 10, "北京市海淀区中关村大街18号A座302室"),
                    (15, 305, 10, "寄"),
                    (36, 305, 9, "测试示范仓 13900001111"),
                    (15, 385, 10, "1. [SF-008] 轻量双肩包 炭黑 ×1个"),
                ],
                # Page 4: 缺单号待核单
                [
                    (15, 22, 10, "未知物流模板"),
                    (15, 205, 10, "收"),
                    (36, 205, 10, "林待核 13512340000"),
                    (36, 225, 10, "江苏省苏州市工业园区星湖街66号"),
                    (15, 385, 10, "1. [NR-001] 缺单号异常测试件 ×1件"),
                ],
            ],
        )

        # File 2: 重复单（与 Job1 Page 2 相同运单号 YT9876543210123，不同文件哈希）
        job2_dup_xps = _make_text_xps(
            samples_dir / "job2_duplicate.xps",
            [
                [
                    (15, 22, 10, "圆通速递 95554 (补打重复测试)"),
                    (15, 52, 12, "YT9876543210123"),
                    (15, 115, 26, "210-B15-08"),
                    (15, 205, 10, "收"),
                    (36, 205, 10, "李小红 13987654321"),
                    (36, 225, 10, "浙江省杭州市西湖区文三路99号2栋501室"),
                    (15, 385, 10, "1. [YT-001] 冰丝防晒衣 浅灰/M ×1件"),
                ],
            ],
        )

        # File 3: 纯图片无文字层条码 XPS（验证独立 .exe 内 zxing-cpp 真解码）
        job3_img_xps = generate_image_only_barcode_xps(
            samples_dir / "job3_image_barcode.xps",
            tracking_no="SF1234567890123",
        )

        # File 4: 共享 SIZE/GAP 头 TSPL RAW（3 张：中通、顺丰、极兔）
        job4_tspl = _make_shared_header_tspl(samples_dir / "job4_shared_header.tspl")

        # ===================================================================
        # Stage 2: 独立 .exe 全业务闭环 + 实窗口截图 + XPS/RAW/XLSX 导出校验
        # ===================================================================
        out_xps = out_dir / "reordered_with_pt.xps"
        out_raw = out_dir / "reordered_shared_header.tspl"
        out_xlsx = out_dir / "screen_order_export.xlsx"
        stage2_json = out_dir / "stage2.json"

        cp2 = _run_isolated_exe(
            iso_exe,
            [
                "--import-file", str(job1_xps),
                "--import-file", str(job2_dup_xps),
                "--import-file", str(job3_img_xps),
                "--import-file", str(job4_tspl),
                "--sort-rule", "01_carrier_priority_zone.json",
                "--group-by-carrier",
                "--select-tracking", "001234567890123456",
                "--window-size", "1440x900",
                "--export-xps", str(out_xps),
                "--export-xps-with-pt",
                "--export-raw-tspl", str(out_raw),
                "--verify-gdi-geometry",
                "--export-xlsx", str(out_xlsx),
                "--screenshot", str(SCREENSHOT_OUT),
                "--result-json", str(stage2_json),
                "--auto-exit",
                "--skip-wizard",
            ],
            tcp_port=e2e_port,
        )
        assert cp2.returncode == 0, f"Stage 2 失败: exit={cp2.returncode}, stderr={cp2.stderr}"
        s2 = json.loads(stage2_json.read_text(encoding="utf-8"))

        # 验证用户修改的外部文件未被二次启动覆盖，且陈旧 _MEI* 已被启动清理
        assert custom_marker in readme_path.read_text(encoding="utf-8"), "用户自定义外部文件被意外覆盖！"
        assert not stale_mei.exists(), f"启动阶段未清理陈旧 _MEI* 残留目录: {stale_mei}"

        # 2.1 解析覆盖校验：9 页全入列、zxing-cpp 条码解出、一单多款 3 SKU、18 位前导零单号
        assert s2["total_rows"] == 9, f"预期 9 页，实际 {s2['total_rows']}"
        by_tn = {r["tracking_no"]: r for r in s2["all_records"] if r["tracking_no"]}
        assert "SF1234567890123" in by_tn, "独立 .exe 内 zxing-cpp 未解出图片条码 SF1234567890123"
        assert by_tn["SF1234567890123"]["carrier"] == "顺丰"
        assert "001234567890123456" in by_tn, "18 位前导零运单号 001234567890123456 丢失或被截断"
        multi_rec = by_tn["001234567890123456"]
        assert [it["sku"] for it in multi_rec["items"]] == ["001234", "005678", "009012"], (
            f"一单多款前导零 SKU 保序失败: {multi_rec['items']}"
        )

        # 2.2 隐私脱敏 & 异常单默认拦截
        assert s2["privacy_redacted"] is True, "默认隐私脱敏未开启"
        drawer_joined = " ".join(str(v) for v in s2["drawer_snapshot"].values())
        for forbidden in ("陈小明", "13812345678", "高新南九道", "科技大厦1203室"):
            assert forbidden not in drawer_joined, f"抽屉暴露明文 PII: {forbidden} in {s2['drawer_snapshot']}"
        assert s2["duplicate_rows"] >= 1, "未检出重复单"
        assert s2["needs_review_rows"] >= 1, "未检出待核单"
        assert s2["anomaly_all_unchecked"] is True, "重复单或待核单未默认取消勾选"
        assert s2["alert_visible"] is True, "异常/重复告警横幅未显示"

        # 2.3 JSON 规则重排校验（01_carrier_priority_zone.json：中通→圆通→顺丰→极兔→待确认）
        carriers_order = [row["carrier"] for row in s2["sorted_order"]]
        expected_carrier_rank = ["中通", "中通", "圆通", "圆通", "顺丰", "顺丰", "顺丰", "极兔", "待确认"]
        assert carriers_order == expected_carrier_rank, (
            f"JSON 规则重排快递顺序不符: {carriers_order} != {expected_carrier_rank}"
        )

        # 2.4 跨作业无损 XPS 重写（带 Job_PT.xml）校验
        assert out_xps.is_file() and s2["export_count"] == 4, (
            f"预期导出 4 页选中 XPS（job1 3页正常 + job3 1页图片条码），实际 {s2['export_count']}"
        )
        with zipfile.ZipFile(out_xps, "r") as zf:
            assert zf.testzip() is None, "重写 XPS 压缩包损坏"
            xps_names = zf.namelist()
            assert any("job_pt.xml" in n.lower() for n in xps_names), f"重写 XPS 缺少 Job_PT.xml: {xps_names}"
            fpages = [n for n in xps_names if n.lower().endswith(".fpage")]
            assert len(fpages) == 4, f"重写 XPS 页数不符: {len(fpages)}"
        re_parsed_xps = parse_file(out_xps)
        expected_xps_tns = [
            row["tracking_no"]
            for row in s2["sorted_order"]
            if row["selected"] and (row["source_format"] or "XPS").upper() == "XPS"
        ]
        assert [r.tracking_no for r in re_parsed_xps] == expected_xps_tns, (
            f"重写 XPS 页序与屏序不一致: {[r.tracking_no for r in re_parsed_xps]} != {expected_xps_tns}"
        )

        # 2.5 GDI 几何无双倍叠加校验
        gdi_chk = s2["gdi_geometry_check"]
        assert gdi_chk and gdi_chk["no_double_geometry"] is True, f"GDI 几何防双倍校验失败: {gdi_chk}"

        # 2.6 TSPL 共享头 RAW 重排注入校验（原序 极兔→顺丰→中通，重排后 中通→顺丰→极兔，且顶部自动补全共享 SIZE/GAP 头）
        assert out_raw.is_file() and s2["export_raw_bytes"] > 0
        raw_text = out_raw.read_bytes().decode("utf-8", errors="ignore")
        assert raw_text.startswith("SIZE 76 mm,130 mm"), f"重排后 TSPL 缺少顶部共享 SIZE 头: {raw_text[:80]!r}"
        assert "GAP 2 mm,0 mm" in raw_text[:80], "重排后 TSPL 缺少顶部共享 GAP 头"
        pos_zto = raw_text.find("78123456789012")
        pos_sf = raw_text.find("SF9988776655443")
        pos_jt = raw_text.find("JT5201314000001")
        assert 0 < pos_zto < pos_sf < pos_jt, (
            f"TSPL 重排顺序未按规则生效（应为 中通→顺丰→极兔）: zto={pos_zto}, sf={pos_sf}, jt={pos_jt}"
        )

        # 2.7 openpyxl 回读屏序 Excel 严格校验
        assert out_xlsx.is_file(), "未生成导出 .xlsx"
        wb = openpyxl.load_workbook(out_xlsx, data_only=False)
        try:
            ws = wb["面单明细"]
            headers = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
            col_seq = headers.index("屏序") + 1
            col_tn = headers.index("运单号") + 1
            col_sku = headers.index("SKU") + 1
            col_item_idx = headers.index("款序") + 1

            # 校验屏序与多款连续保原序、前导零与 str + '@' 文本格式
            seen_seq_tns: list[str] = []
            multi_rows_skus: list[str] = []
            for r_idx in range(2, ws.max_row + 1):
                c_tn = ws.cell(r_idx, col_tn)
                c_sku = ws.cell(r_idx, col_sku)
                tn_val = c_tn.value or ""
                sku_val = c_sku.value or ""
                if tn_val:
                    assert type(c_tn.value) is str and c_tn.data_type == "s" and c_tn.number_format == "@", (
                        f"运单号单元格非严格文本格式: val={c_tn.value!r}, type={type(c_tn.value)}, fmt={c_tn.number_format!r}"
                    )
                if sku_val:
                    assert type(c_sku.value) is str and c_sku.data_type == "s" and c_sku.number_format == "@", (
                        f"SKU 单元格非严格文本格式: val={c_sku.value!r}, type={type(c_sku.value)}, fmt={c_sku.number_format!r}"
                    )
                if not seen_seq_tns or seen_seq_tns[-1] != tn_val:
                    seen_seq_tns.append(tn_val)
                if tn_val == "001234567890123456":
                    multi_rows_skus.append((int(ws.cell(r_idx, col_seq).value), int(ws.cell(r_idx, col_item_idx).value), sku_val))

            assert len(multi_rows_skus) == 3, f"一单多款未展开为 3 行: {multi_rows_skus}"
            assert len({x[0] for x in multi_rows_skus}) == 1, "一单多款 3 行屏序未保持连续一致"
            assert [x[1] for x in multi_rows_skus] == [1, 2, 3], "一单多款单内项序错误"
            assert [x[2] for x in multi_rows_skus] == ["001234", "005678", "009012"], (
                f"Excel 回读前导零 SKU 错误: {multi_rows_skus}"
            )

            # 校验所有工作表零明文手机号/详址泄露
            forbidden_pii = (
                "13812345678",
                "13987654321",
                "13766668888",
                "13611112222",
                "13522223333",
                "13433334444",
                "高新南九道",
                "科技大厦1203室",
                "文三路99号",
                "中关村大街18号",
                "深南大道88号",
            )
            for sname in wb.sheetnames:
                sheet = wb[sname]
                for row in sheet.iter_rows(values_only=True):
                    row_txt = " ".join(str(v) for v in row if v is not None)
                    for secret in forbidden_pii:
                        assert secret not in row_txt, f"Excel 工作表 {sname} 泄露明文 PII: {secret}"
        finally:
            wb.close()

        # 2.8 真 .exe 实窗口截图验证
        assert SCREENSHOT_OUT.is_file() and SCREENSHOT_OUT.stat().st_size > 50_000, (
            f"打包 .exe 实窗口截图异常: {SCREENSHOT_OUT}"
        )

        summary["checks"]["stage2_core_pipeline_and_screenshot"] = {
            "passed": True,
            "total_rows": s2["total_rows"],
            "duplicate_rows": s2["duplicate_rows"],
            "needs_review_rows": s2["needs_review_rows"],
            "anomaly_all_unchecked": s2["anomaly_all_unchecked"],
            "zxing_barcode_decoded": "SF1234567890123",
            "leading_zero_tracking_18": "001234567890123456",
            "multi_item_skus": ["001234", "005678", "009012"],
            "xps_export_pages": s2["export_count"],
            "xps_has_job_pt": True,
            "gdi_geometry_check": gdi_chk,
            "tspl_shared_header_injected": True,
            "xlsx_verified": True,
            "screenshot": str(SCREENSHOT_OUT),
            "screenshot_bytes": SCREENSHOT_OUT.stat().st_size,
            "non_overwrite_verified": True,
        }

        # ===================================================================
        # Stage 3: 模拟 submitting 崩溃批次 + 二次启动恢复 unknown + 搜索仅锁定可见页
        # ===================================================================
        db = HistoryDB(iso_dir / "data" / "history.sqlite")
        try:
            target_pids = [
                r["page_id"]
                for r in s2["all_records"]
                if r["tracking_no"] in ("SF1002003004005", "001234567890123456")
            ]
            assert len(target_pids) == 2
            crashed = db.begin_print_batch(
                "idem_m5_crash_sim_001",
                target_pids,
                "模拟热敏机_不触碰Spooler",
                channel="xps",
                is_reprint=False,
            )
            crashed_batch_id = crashed["batch_id"]
        finally:
            db.close()

        stage3_json = out_dir / "stage3.json"
        filtered_xlsx = out_dir / "filtered_sf_only.xlsx"
        cp3 = _run_isolated_exe(
            iso_exe,
            [
                "--search", "顺丰",
                "--export-xlsx", str(filtered_xlsx),
                "--result-json", str(stage3_json),
                "--auto-exit",
                "--skip-wizard",
            ],
            tcp_port=e2e_port,
        )
        assert cp3.returncode == 0, f"Stage 3 失败: exit={cp3.returncode}, stderr={cp3.stderr}"
        s3 = json.loads(stage3_json.read_text(encoding="utf-8"))

        unk_ids = [b["batch_id"] for b in s3["pending_unknown_batches"]]
        assert crashed_batch_id in unk_ids, (
            f"二次启动未将 submitting 崩溃批次 {crashed_batch_id} 转为 unknown: {s3['pending_unknown_batches']}"
        )
        db_chk = HistoryDB(iso_dir / "data" / "history.sqlite")
        try:
            rec_batch = next(
                (b for b in db_chk.list_print_batches(limit=50) if b["batch_id"] == crashed_batch_id),
                None,
            )
            assert rec_batch is not None and rec_batch["status"] == BATCH_STATE_UNKNOWN
        finally:
            db_chk.close()

        # 验证搜索过滤态仅锁定可见页（顺丰）
        assert 0 < s3["visible_rows"] < s3["total_rows"], (
            f"搜索过滤未生效: visible={s3['visible_rows']}, total={s3['total_rows']}"
        )
        assert s3["hidden_selected_count"] > 0, "隐藏选中页计数应 > 0"
        all_by_pid = {r["page_id"]: r for r in s3["all_records"]}
        assert len(s3["visible_printable_page_ids"]) > 0
        for pid in s3["visible_printable_page_ids"]:
            assert all_by_pid[pid]["carrier"] == "顺丰", (
                f"搜索过滤态泄露了非可见快递页: {pid} -> {all_by_pid[pid]['carrier']}"
            )

        # 验证筛选导出 Excel 仅包含可见顺丰行
        wb_f = openpyxl.load_workbook(filtered_xlsx, data_only=False)
        try:
            ws_f = wb_f["面单明细"]
            hdr_f = [ws_f.cell(1, c).value for c in range(1, ws_f.max_column + 1)]
            col_car = hdr_f.index("快递公司") + 1
            exported_carriers = {ws_f.cell(r, col_car).value for r in range(2, ws_f.max_row + 1)}
            assert exported_carriers == {"顺丰"}, f"筛选导出包含非顺丰行: {exported_carriers}"
        finally:
            wb_f.close()

        summary["checks"]["stage3_crash_recovery_and_filtered_scope"] = {
            "passed": True,
            "crashed_batch_id": crashed_batch_id,
            "recovered_status": BATCH_STATE_UNKNOWN,
            "search_keyword": "顺丰",
            "visible_rows": s3["visible_rows"],
            "total_rows": s3["total_rows"],
            "visible_printable_count": len(s3["visible_printable_page_ids"]),
            "hidden_selected_count": s3["hidden_selected_count"],
        }

        # ===================================================================
        # Stage 3.5: 独立 .exe --minimized 静默托盘启动 + 二次双击单实例唤醒无端口冲突
        # ===================================================================
        stage_wake_json = out_dir / "stage_wake.json"
        env_clean = os.environ.copy()
        env_clean.pop("JUHE_BASE_DIR", None)
        env_clean.pop("PYTHONPATH", None)
        env_clean.pop("QT_QPA_PLATFORM", None)
        if e2e_port != 19000:
            env_clean["JUHE_TCP_PORT"] = str(e2e_port)
        else:
            env_clean.pop("JUHE_TCP_PORT", None)
        primary_proc = subprocess.Popen(
            [
                str(iso_exe),
                "--minimized",
                "--skip-wizard",
                "--wait-wake-timeout",
                "15",
                "--result-json",
                str(stage_wake_json),
                "--auto-exit",
            ],
            cwd=str(iso_exe.parent),
            env=env_clean,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            # 等待主实例监听端口就绪（最多 15 秒，适应单文件首次解压或热启）
            ready_deadline = time.monotonic() + 15.0
            tcp_ready = False
            while time.monotonic() < ready_deadline:
                if primary_proc.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1", e2e_port), timeout=0.3):
                        tcp_ready = True
                        break
                except OSError:
                    time.sleep(0.2)
            assert tcp_ready, f"Stage 3.5 --minimized 主实例未在 15s 内就绪监听 {e2e_port} 端口"

            # 模拟用户再次双击同目录 .exe：应通过命名管道唤醒主窗口并以 exit=0 优雅退出
            cp_second = _run_isolated_exe(iso_exe, ["--skip-wizard"], timeout=20, tcp_port=e2e_port)
            assert cp_second.returncode == 0, (
                f"二次双击唤醒未返回 0: exit={cp_second.returncode}, stderr={cp_second.stderr}"
            )

            p_out, p_err = primary_proc.communicate(timeout=20)
            assert primary_proc.returncode == 0, (
                f"--minimized 主实例退出异常: exit={primary_proc.returncode}, stderr={p_err}, stdout={p_out}"
            )
        finally:
            if primary_proc.poll() is None:
                primary_proc.kill()
                primary_proc.communicate(timeout=5)

        sw = json.loads(stage_wake_json.read_text(encoding="utf-8"))
        assert sw["minimized_start"] is True, "未记录 --minimized 启动标记"
        assert sw["window_visible_initial"] is False, "--minimized 启动时主窗口不应初始可见"
        assert sw["external_wake_received"] is True, "主实例未收到二次双击命名管道唤醒信号"
        assert sw["window_visible"] is True, "收到二次双击唤醒后主窗口未还原显现"
        assert sw["tcp_receiver_listening"] is True, "--minimized 模式下未启动本地 TCP 监听"

        summary["checks"]["stage3_5_minimized_and_single_instance_wakeup"] = {
            "passed": True,
            "minimized_start": sw["minimized_start"],
            "window_visible_initial": sw["window_visible_initial"],
            "external_wake_received": sw["external_wake_received"],
            "window_visible_after_wake": sw["window_visible"],
            "second_instance_exit_code": cp_second.returncode,
            "tcp_receiver_listening": sw["tcp_receiver_listening"],
        }

        # ===================================================================
        # Stage 3.8: 独立额外 OCR 增强包 (ocr_pack) 即插即用端到端实测（零 Python、零 PII、零僵尸）
        # ===================================================================
        src_ocr_pack = PROJECT_ROOT / "ocr_pack"
        if (src_ocr_pack / "shundan_ocr_worker.exe").is_file():
            from tests.test_recognition_and_ocr import (
                _make_xps_with_pages,
                _render_synthetic_win10_bitmap_waybill,
            )

            iso_ocr_pack = iso_dir / "ocr_pack"
            shutil.copytree(src_ocr_pack, iso_ocr_pack)

            win10_img = _render_synthetic_win10_bitmap_waybill(
                header_lines=[
                    ("圆通速递 95554", 24),
                    ("YT9988112233445", 30),
                    ("755-A08-19", 44),
                    ("广东 深圳", 36),
                ],
                address_lines=[
                    ("收: 王小测 13912345678", 24),
                    ("广东省深圳市南山区科技园南路888号6栋901室", 22),
                    ("寄: 测试发货仓", 20),
                ],
                product_lines=[
                    ("新疆长绒棉四件套大号 【1套】", 26),
                    ("法式轻盈内衣 肤色 XL 【2件】", 26),
                ],
            )
            fpage_bmp = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<FixedPage Width="287" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06">'
                '<Path Data="M 0,0 L 287,0 L 287,491 L 0,491 Z">'
                '<Path.Fill><ImageBrush ImageSource="/Documents/1/Resources/Images/1.PNG" '
                'Viewport="0,0,287,491" ViewportUnits="Absolute" Viewbox="0,0,600,1020" ViewboxUnits="Absolute" />'
                "</Path.Fill></Path></FixedPage>"
            )
            win10_bmp_xps = _make_xps_with_pages(
                samples_dir / "job5_win10_bitmap_ocr.xps",
                [fpage_bmp],
                {"Documents/1/Resources/Images/1.PNG": win10_img},
            )
            stage_ocr_json = out_dir / "stage3_8_ocr.json"
            cp_ocr = _run_isolated_exe(
                iso_exe,
                [
                    "--import-file",
                    str(win10_bmp_xps),
                    "--result-json",
                    str(stage_ocr_json),
                    "--auto-exit",
                    "--skip-wizard",
                ],
                timeout=120,
                tcp_port=e2e_port,
            )
            assert cp_ocr.returncode == 0, f"Stage 3.8 OCR 失败: exit={cp_ocr.returncode}, stderr={cp_ocr.stderr}"
            so = json.loads(stage_ocr_json.read_text(encoding="utf-8"))
            ocr_rec = next((r for r in so["all_records"] if r.get("tracking_no") == "YT9988112233445"), None)
            ocr_sorted = next((r for r in so["sorted_order"] if r.get("tracking_no") == "YT9988112233445"), None)
            assert ocr_rec is not None and ocr_sorted is not None, (
                f"独立 .exe + ocr_pack 未识别出纯图面单 YT9988112233445: {so['all_records']}"
            )
            assert ocr_rec["carrier"] == "圆通", f"快递识别错误: {ocr_rec}"
            assert ocr_sorted["province"] == "广东省" and ocr_sorted["city"] == "深圳市", (
                f"省市识别错误: {ocr_sorted}"
            )
            ocr_prod_joined = " ".join(
                f"{it.get('name', '')} {it.get('specification', '')}" for it in (ocr_rec.get("items") or [])
            )
            assert "新疆长绒棉" in ocr_prod_joined and "法式轻盈内衣" in ocr_prod_joined, (
                f"纯图面单商品识别不完整: {ocr_rec}"
            )
            # 同时检查 JSON 与 SQLite 持久化记录均严格零 PII
            ocr_dump = json.dumps({"rec": ocr_rec, "sorted": ocr_sorted}, ensure_ascii=False)
            db_ocr = HistoryDB(iso_dir / "data" / "history.sqlite")
            try:
                page_row = db_ocr.get_page(ocr_rec["page_id"])
                if page_row:
                    ocr_dump += " " + json.dumps(page_row, ensure_ascii=False, default=str)
            finally:
                db_ocr.close()
            for forbidden_pii in ("王小测", "13912345678", "科技园南路888", "901室"):
                assert forbidden_pii not in ocr_dump, f"独立 .exe OCR 泄露明文 PII: {forbidden_pii}"

            summary["checks"]["stage3_8_standalone_ocr_pack_e2e"] = {
                "passed": True,
                "tracking_no": ocr_rec["tracking_no"],
                "carrier": ocr_rec["carrier"],
                "province": ocr_sorted["province"],
                "city": ocr_sorted["city"],
                "items_count": len(ocr_rec.get("items") or []),
                "zero_pii_verified": True,
            }

    finally:
        # 稍微等待操作系统释放句柄后检查进程并彻底清理临时目录
        time.sleep(0.5)
        after_pids = _snapshot_pids(("顺单聚合打印台.exe", "powershell.exe", "shundan_ocr_worker.exe"))
        new_exe_pids = sorted(after_pids["顺单聚合打印台.exe"] - before_pids["顺单聚合打印台.exe"])
        new_ps_pids = sorted(after_pids["powershell.exe"] - before_pids["powershell.exe"])
        new_ocr_pids = sorted(after_pids["shundan_ocr_worker.exe"] - before_pids["shundan_ocr_worker.exe"])

        after_c_temp = _snapshot_c_temp_artifacts()
        new_c_mei = sorted(set(after_c_temp["mei"]) - set(before_c_temp["mei"]))
        new_c_shundan = sorted(set(after_c_temp["shundan"]) - set(before_c_temp["shundan"]))

        shutil.rmtree(tmp_root, ignore_errors=False)
        cleaned = not tmp_root.exists()
        try:
            if e2e_parent.is_dir() and not any(e2e_parent.iterdir()):
                e2e_parent.rmdir()
        except OSError:
            pass

        # 校验退出后本地 TCP 端口彻底释放（0 残留监听）
        port_released = False
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", e2e_port))
            port_released = True
        except OSError:
            port_released = False
        finally:
            probe.close()

        summary["checks"]["stage4_cleanup_and_zero_zombies"] = {
            "passed": (
                len(new_exe_pids) == 0
                and len(new_ps_pids) == 0
                and len(new_ocr_pids) == 0
                and len(new_c_mei) == 0
                and len(new_c_shundan) == 0
                and cleaned
                and port_released
            ),
            "lingering_exe_pids": new_exe_pids,
            "lingering_powershell_pids": new_ps_pids,
            "lingering_ocr_worker_pids": new_ocr_pids,
            "c_temp_new_mei_entries": new_c_mei,
            "c_temp_new_shundan_entries": new_c_shundan,
            "e2e_tcp_port": e2e_port,
            "port_released": port_released,
            "temp_dir_removed": cleaned,
        }

    assert summary["checks"]["stage4_cleanup_and_zero_zombies"]["passed"], (
        f"退出清理或零残留进程校验失败: {summary['checks']['stage4_cleanup_and_zero_zombies']}"
    )
    summary["all_passed"] = True
    return summary


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="独立打包 顺单聚合打印台.exe 全链路端到端验收")
    ap.add_argument("--exe", default="", help="可选：指定待验收的打包 .exe 路径（默认 dist\\顺单聚合打印台.exe）")
    cli_args = ap.parse_args()
    res = run_e2e(Path(cli_args.exe) if cli_args.exe else None)
    print(json.dumps(res, ensure_ascii=False, indent=2))
