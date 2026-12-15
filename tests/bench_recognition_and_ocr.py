"""识别规则与高速 OCR「严格不减速」性能基准实测脚本（零 PII 输出）。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.mdparse import parse_file, read_file_shared
from src.ocr_engine import get_default_ocr_manager, get_ocr_status, shutdown_default_ocr_manager
from src.waybill_layout import is_roi_blank_fast
from tests.test_recognition_and_ocr import (
    _make_xps_with_pages,
    _render_synthetic_win10_bitmap_waybill,
)
from PIL import Image, ImageDraw


def run_benchmarks() -> dict:
    results: dict = {}
    mgr = get_default_ocr_manager()
    mgr.clear_cache()

    # ------------------------------------------------------------------
    # 1. 现网 inbox\ 真实 16 页矢量面单（只读，零 PII 输出）
    # ------------------------------------------------------------------
    inbox_files = sorted((ROOT / "inbox").glob("*.xps"))
    inbox_pages = 0
    if inbox_files:
        # 预热文件系统缓存后跑 3 轮取均值
        for _ in range(1):
            for f in inbox_files:
                parse_file(f, enable_ocr=False)

        t0 = time.perf_counter()
        runs = 5
        for _ in range(runs):
            cnt = 0
            for f in inbox_files:
                cnt += len(parse_file(f, enable_ocr=False))
            inbox_pages = cnt
        vec_off_ms = ((time.perf_counter() - t0) * 1000.0) / runs

        calls_before = get_ocr_status().call_count
        t1 = time.perf_counter()
        for _ in range(runs):
            for f in inbox_files:
                parse_file(f, enable_ocr=True)
        vec_on_ms = ((time.perf_counter() - t1) * 1000.0) / runs
        ocr_calls_on_inbox = get_ocr_status().call_count - calls_before

        results["inbox_16_pages"] = {
            "pages": inbox_pages,
            "enable_ocr_false_total_ms": round(vec_off_ms, 2),
            "enable_ocr_false_per_page_ms": round(vec_off_ms / max(1, inbox_pages), 2),
            "enable_ocr_true_total_ms": round(vec_on_ms, 2),
            "enable_ocr_true_per_page_ms": round(vec_on_ms / max(1, inbox_pages), 2),
            "ocr_calls_triggered": ocr_calls_on_inbox,
        }

    # ------------------------------------------------------------------
    # 2. 合成 100 页矢量面单（enable_ocr=False vs True 对比）
    # ------------------------------------------------------------------
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        fpages_100 = []
        for i in range(1, 101):
            fpages_100.append(
                '<?xml version="1.0" encoding="utf-8"?>'
                '<FixedPage Width="287" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06">'
                '<Glyphs OriginX="10" OriginY="20" FontRenderingEmSize="10" UnicodeString="圆通速递 95554" />'
                f'<Glyphs OriginX="40" OriginY="70" FontRenderingEmSize="14" UnicodeString="YT{2000000000000 + i}" />'
                '<Glyphs OriginX="30" OriginY="115" FontRenderingEmSize="24" UnicodeString="646-T06-00" />'
                '<Glyphs OriginX="10" OriginY="180" FontRenderingEmSize="10" UnicodeString="收" />'
                '<Glyphs OriginX="35" OriginY="180" FontRenderingEmSize="10" UnicodeString="张测试 13800138000" />'
                '<Glyphs OriginX="35" OriginY="196" FontRenderingEmSize="10" UnicodeString="广东省东莞市松山湖大道1号" />'
                '<Glyphs OriginX="10" OriginY="250" FontRenderingEmSize="10" UnicodeString="寄" />'
                '<Glyphs OriginX="35" OriginY="250" FontRenderingEmSize="9" UnicodeString="测试仓" />'
                f'<Glyphs OriginX="10" OriginY="330" FontRenderingEmSize="11" UnicodeString="新疆长绒棉四件套大号 【{(i % 3) + 1}套】" />'
                "</FixedPage>"
            )
        xps_100 = _make_xps_with_pages(tmp_dir / "synth_100.xps", fpages_100)

        t0 = time.perf_counter()
        recs_off = parse_file(xps_100, enable_ocr=False)
        ms_100_off = (time.perf_counter() - t0) * 1000.0

        calls_before = get_ocr_status().call_count
        t1 = time.perf_counter()
        recs_on = parse_file(xps_100, enable_ocr=True)
        ms_100_on = (time.perf_counter() - t1) * 1000.0
        ocr_calls_100 = get_ocr_status().call_count - calls_before

        results["synthetic_100_vector"] = {
            "pages": len(recs_on),
            "enable_ocr_false_total_ms": round(ms_100_off, 2),
            "enable_ocr_false_per_page_ms": round(ms_100_off / 100.0, 2),
            "enable_ocr_true_total_ms": round(ms_100_on, 2),
            "enable_ocr_true_per_page_ms": round(ms_100_on / 100.0, 2),
            "ocr_calls_triggered": ocr_calls_100,
        }

        # ------------------------------------------------------------------
        # 3. 空白自定义区极速跳过耗时（< 2ms）
        # ------------------------------------------------------------------
        white_crop = Image.new("RGB", (600, 320), (255, 255, 255))
        draw = ImageDraw.Draw(white_crop)
        draw.rectangle((4, 4, 595, 315), outline=(0, 0, 0), width=2)
        tb = time.perf_counter()
        for _ in range(100):
            assert is_roi_blank_fast(white_crop)
        blank_skip_ms = ((time.perf_counter() - tb) * 1000.0) / 100.0
        results["blank_custom_roi_skip_ms"] = round(blank_skip_ms, 3)

        # ------------------------------------------------------------------
        # 4. 合成 10 页 Win10 纯位图面单（热识别耗时 + 商品/省市识别率 + 零 PII）
        # ------------------------------------------------------------------
        samples = [
            ("圆通速递 95554", "YT3000000000001", "广东 深圳", "广东省", "深圳市", "新疆长绒棉四件套大号 【1套】"),
            ("中通快递 95311", "78300000000002", "浙江 义乌", "浙江省", "义乌市", "法式轻盈内衣 肤色 XL 【2件】"),
            ("申通快递 95543", "773000000000003", "江苏 苏州", "江苏省", "苏州市", "重庆老街火锅底料500g 【3袋】"),
            ("韵达快递 95546", "43300000000004", "四川 成都", "四川省", "成都市", "云南白药牙膏 【2支】"),
            ("极兔速递 956025", "JT3000000000005", "福建 泉州", "福建省", "泉州市", "手机壳 透明防摔 【1件】"),
            ("顺丰速运 95338", "SF3000000000006", "广东 东莞", "广东省", "东莞市", "电话手表 儿童4G 【1台】"),
            ("圆通速递 95554", "YT3000000000007", "云南 曲靖", "云南省", "曲靖市", "广东风味腊肠礼盒小号 【2盒】"),
            ("中通快递 95311", "78300000000008", "广西 南宁", "广西壮族自治区", "南宁市", "地址牌 金属定制 【2个】"),
            ("极兔速递 956025", "JT3000000000009", "内蒙古 包头", "内蒙古自治区", "包头市", "纯棉短袖T恤 黑色 L 【1件】"),
            ("顺丰速运 95338", "SF3000000000010", "上海 ***", "上海市", "上海市", "加厚保暖卫衣 深灰 XL 【2件】"),
        ]
        xps_files_10: list[Path] = []
        for idx, (brand, tn, reg_txt, _ep, _ec, prod_txt) in enumerate(samples, start=1):
            img_b = _render_synthetic_win10_bitmap_waybill(
                header_lines=[(brand, 24), (tn, 30), (reg_txt, 34)],
                address_lines=[("收: 测小名 13911112222", 22), ("测试区示范路999号5栋202室", 20)],
                product_lines=[(prod_txt, 26)],
            )
            fp = (
                '<?xml version="1.0" encoding="utf-8"?>'
                '<FixedPage Width="287" Height="491" xmlns="http://schemas.microsoft.com/xps/2005/06">'
                '<Path Data="M 0,0 L 287,0 L 287,491 L 0,491 Z">'
                '<Path.Fill><ImageBrush ImageSource="/Documents/1/Resources/Images/1.PNG" '
                'Viewport="0,0,287,491" ViewportUnits="Absolute" Viewbox="0,0,600,1020" ViewboxUnits="Absolute" />'
                "</Path.Fill></Path></FixedPage>"
            )
            xp = _make_xps_with_pages(tmp_dir / f"win10_bmp_{idx:02d}.xps", [fp], {"Documents/1/Resources/Images/1.PNG": img_b})
            xps_files_10.append(xp)

        # 冷启动页（第 1 页含模型首次加载）
        t_cold0 = time.perf_counter()
        first_rec = parse_file(xps_files_10[0], enable_ocr=True)[0]
        cold_ms = (time.perf_counter() - t_cold0) * 1000.0

        # 热识别页（第 2~10 页，模型已常驻内存）
        warm_times: list[float] = []
        all_recs = [first_rec]
        for xp in xps_files_10[1:]:
            tw0 = time.perf_counter()
            all_recs.append(parse_file(xp, enable_ocr=True)[0])
            warm_times.append((time.perf_counter() - tw0) * 1000.0)

        # 缓存二次命中耗时（全部 10 页）
        tc0 = time.perf_counter()
        for xp in xps_files_10:
            parse_file(xp, enable_ocr=True)
        cache_hit_per_page_ms = ((time.perf_counter() - tc0) * 1000.0) / len(xps_files_10)

        region_ok = 0
        product_ok = 0
        tracking_ok = 0
        pii_leaked = 0
        for rec, (_brand, exp_tn, _reg, exp_p, exp_c, exp_prod) in zip(all_recs, samples):
            if rec.province == exp_p and rec.city == exp_c:
                region_ok += 1
            norm_exp = exp_prod.replace(" ", "")[:5]
            norm_got = (rec.product_info or "").replace(" ", "")
            if rec.items and norm_exp in norm_got:
                product_ok += 1
            if rec.tracking_no == exp_tn:
                tracking_ok += 1
            dump = f"{rec.address}|{rec.recipient}|{rec.privacy_phone}|{rec.product_info}|{rec.remark}"
            if any(tok in dump for tok in ("测小名", "13911112222", "示范路999")):
                pii_leaked += 1

        st = get_ocr_status()
        results["synthetic_10_win10_bitmap"] = {
            "engine_id": st.engine_id,
            "engine_label": st.engine_label,
            "cold_first_page_ms": round(cold_ms, 1),
            "warm_avg_per_page_ms": round(sum(warm_times) / max(1, len(warm_times)), 1),
            "warm_min_ms": round(min(warm_times), 1) if warm_times else 0.0,
            "warm_max_ms": round(max(warm_times), 1) if warm_times else 0.0,
            "cache_hit_per_page_ms": round(cache_hit_per_page_ms, 2),
            "tracking_accuracy": f"{tracking_ok}/10",
            "region_accuracy": f"{region_ok}/10",
            "product_accuracy": f"{product_ok}/10",
            "pii_leaked_count": pii_leaked,
        }

    shutdown_default_ocr_manager()
    return results


if __name__ == "__main__":
    out = run_benchmarks()
    print(json.dumps(out, ensure_ascii=False, indent=2))
