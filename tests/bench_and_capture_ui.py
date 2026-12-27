"""Milestone 4：原生 Windows Qt 真窗口 9 场景高清截图采集 + 500/1000 单真实性能压测脚本。

安全红线：
- 全程仅使用隔离临时目录（tempfile.TemporaryDirectory）并退出时自动清理；
- 全程 mock 所有 Windows 打印机 / Spooler 探测、安装、卸载与打印下发接口，严禁触碰本机真实打印队列；
- 全程使用 100% 合成脱敏演示数据，绝不使用任何真实客户姓名/手机/地址。

用法：
    .venv\\Scripts\\python.exe tests\\bench_and_capture_ui.py
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import shutil
import statistics
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

# 强制静音重复提醒蜂鸣，避免压测期间发出系统提示音
os.environ["JUHE_MUTE_BEEP"] = "1"
# 确保使用原生 Windows Qt 渲染，而非 offscreen
if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
    os.environ.pop("QT_QPA_PLATFORM", None)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtCore import Qt, qVersion
from PySide6.QtWidgets import QApplication

from src import gdi_print, main_window as compat_main_window, printer_manager, xps_print
from src.models import (
    BATCH_STATE_CONFIRMED,
    BATCH_STATE_PENDING,
    BATCH_STATE_SUBMITTED,
    BATCH_STATE_UNKNOWN,
    DUPLICATE_KIND_NONE,
    DUPLICATE_KIND_SESSION,
    ProductItem,
    WaybillRecord,
    apply_safety_review_policy,
)
from src.print_settings import PrinterPrintSettings
from src.printer_manager import VirtualPrinterStatus
from src.ui import main_window as ui_main_window
from src.ui.dialogs import BatchPrintConfirmDialog, DeploymentWizardDialog
from src.ui.main_window import MainWindow
from src.ui.theme import apply_app_theme

SCREENSHOT_DIR = PROJECT_ROOT / "docs" / "screenshots_m4"
PERF_OUTPUT_PATH = PROJECT_ROOT / "docs" / "perf_m4.json"

MOCK_PRINTERS = [
    "Gprinter GP-1324D 热敏面单机",
    "HPRT N41 热敏标签机",
    "TSC TTP-244 Pro",
]


def _percentile(values: Sequence[float], p: float) -> float:
    """计算百分位（线性插值，返回保留 2 位小数的毫秒值）。"""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    k = (len(ordered) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(ordered[int(k)], 2)
    val = ordered[f] * (c - k) + ordered[c] * (k - f)
    return round(val, 2)


def _flush_ui(app: QApplication, rounds: int = 8, sleep_s: float = 0.025) -> None:
    for _ in range(rounds):
        app.processEvents()
        time.sleep(sleep_s)
    app.processEvents()


def _wait_async(win: MainWindow, app: QApplication, timeout_ms: int = 8000) -> None:
    win.async_jobs.wait_for_done(timeout_ms)
    for _ in range(6):
        app.processEvents()


def _mock_virtual_status(
    *,
    installed: bool = True,
    spool_dir: Path | None = None,
    detail: str | None = None,
) -> VirtualPrinterStatus:
    return VirtualPrinterStatus(
        installed=installed,
        driver_ok=installed,
        keep_printed_jobs=installed,
        port_name="NUL" if installed else "",
        spool_dir=spool_dir,
        detail=(
            detail
            if detail is not None
            else ("已安装 · 收单中（端口 NUL）" if installed else "未检测到虚拟打印队列「顺单聚合打印台」")
        ),
    )


def _make_record(
    idx: int,
    *,
    carrier: str,
    tracking_no: str,
    three_seg: str = "",
    province: str = "浙江省",
    city: str = "杭州市",
    recipient: str = "测试收件甲",
    phone: str = "13800001001",
    address: str = "浙江省杭州市余杭区模拟测试路101号A栋",
    items: list[ProductItem] | None = None,
    order_remark: str = "",
    source_job: str = "ERP_早班批次_01",
    source_file: str = "erp_batch_morning.xps",
    source_format: str = "XPS",
    is_duplicate: bool = False,
    duplicate_count: int = 1,
    batch_state: str = BATCH_STATE_PENDING,
    extra_review_reasons: list[str] | None = None,
    selected: bool | None = None,
) -> WaybillRecord:
    item_list = list(items or [])
    rec = WaybillRecord(
        seq=idx,
        orig_order=idx,
        page=idx,
        page_index=idx,
        page_id=f"pg_m4demo20261214_{idx:04d}",
        file_sha256="m4demo2026121400000000000000000000000000000000000000000000000000",
        source_file=source_file,
        source_path=f"synthetic://{source_file}",
        source_job=source_job,
        source_format=source_format,
        carrier=carrier,
        tracking_no=tracking_no,
        three_seg_code=three_seg,
        province=province,
        city=city,
        recipient=recipient,
        privacy_phone=phone,
        address=address,
        items=item_list,
        product_info="; ".join(it.text or it.name for it in item_list),
        sku=item_list[0].sku if item_list else "",
        order_remark=order_remark,
        is_duplicate=is_duplicate,
        duplicate_count=max(2, duplicate_count) if is_duplicate else 1,
        duplicate_kind=DUPLICATE_KIND_SESSION if is_duplicate else DUPLICATE_KIND_NONE,
        duplicate_info=f"重复（第 {max(2, duplicate_count)} 次，首次 2026-12-14 09:15）" if is_duplicate else "",
        batch_state=batch_state,
        review_reasons=list(extra_review_reasons or []),
    )
    apply_safety_review_policy(rec, preserve_manual_selection=False)
    if selected is not None:
        rec.selected = selected
    return rec


def build_demo_records() -> list[WaybillRecord]:
    """构造 18 条涵盖 8 家快递、一单多款、前导零 18 位单号、重复/待核/未知态的纯合成演示数据。"""
    records = [
        # 1. 顺丰 · 一单三款（默认选中，在抽屉中展示完整 3 款卡片 + 脱敏收件信息 + 备注脱敏）
        _make_record(
            1,
            carrier="顺丰",
            tracking_no="SF1408927100384",
            three_seg="755-A02-14",
            province="广东省",
            city="深圳市",
            recipient="测试收件甲",
            phone="13800001001",
            address="广东省深圳市南山区高新测试园区A栋101室",
            items=[
                ProductItem(
                    name="重磅纯棉圆领T恤",
                    sku="001208",
                    specification="极地白 / L",
                    quantity=2,
                    unit="件",
                    text="重磅纯棉圆领T恤 极地白/L ×2件",
                ),
                ProductItem(
                    name="高弹速干运动短裤",
                    sku="003419",
                    specification="曜石黑 / XL",
                    quantity=1,
                    unit="条",
                    text="高弹速干运动短裤 曜石黑/XL ×1条",
                ),
                ProductItem(
                    name="防臭精梳棉船袜礼盒",
                    sku="000095",
                    specification="浅灰5双装 / 均码",
                    quantity=3,
                    unit="盒",
                    text="防臭精梳棉船袜礼盒 浅灰5双装 ×3盒",
                ),
            ],
            order_remark="优先发顺丰标快，勿放驿站（测试联系 13800001001）",
            source_job="ERP_早班批次_01",
            selected=True,
        ),
        # 2. 圆通 · 含前导零 18 位纯数字运单号 + 一单两款
        _make_record(
            2,
            carrier="圆通",
            tracking_no="001288394051627384",
            three_seg="571-B08-03",
            province="浙江省",
            city="杭州市",
            recipient="测试收件乙",
            phone="13900001002",
            address="浙江省杭州市余杭区模拟大道202号B座",
            items=[
                ProductItem(
                    name="冰丝凉感防晒袖套",
                    sku="002104",
                    specification="雾霾蓝 / 均码",
                    quantity=2,
                    unit="双",
                    text="冰丝凉感防晒袖套 雾霾蓝 ×2双",
                ),
                ProductItem(
                    name="超轻五折晴雨伞",
                    sku="005501",
                    specification="奶油米",
                    quantity=1,
                    unit="把",
                    text="超轻五折晴雨伞 奶油米 ×1把",
                ),
            ],
            order_remark="随箱附带发货清单",
            source_job="ERP_早班批次_01",
            selected=True,
        ),
        # 3. 中通
        _make_record(
            3,
            carrier="中通",
            tracking_no="75890123456781",
            three_seg="021-C14-07",
            province="上海市",
            city="上海市",
            recipient="测试收件丙",
            phone="13700001003",
            address="上海市浦东新区示范测试路303号",
            items=[
                ProductItem(
                    name="316不锈钢大容量保温杯",
                    sku="004512",
                    specification="曜石黑 / 750ml",
                    quantity=1,
                    unit="只",
                    text="316不锈钢大容量保温杯 750ml ×1只",
                ),
            ],
            order_remark="防震气泡膜加固",
            source_job="ERP_早班批次_01",
            selected=True,
        ),
        # 4. 极兔 · 一单两款
        _make_record(
            4,
            carrier="极兔",
            tracking_no="JT5192837465012",
            three_seg="025-D05-19",
            province="江苏省",
            city="南京市",
            recipient="测试收件丁",
            phone="13600001004",
            address="江苏省南京市江宁区测试产业园4号楼",
            items=[
                ProductItem(
                    name="北欧釉下彩陶瓷马克杯",
                    sku="006102",
                    specification="海盐蓝 / 420ml",
                    quantity=2,
                    unit="个",
                    text="北欧釉下彩陶瓷马克杯 海盐蓝 ×2个",
                ),
                ProductItem(
                    name="加厚硅胶防烫杯垫",
                    sku="006199",
                    specification="浅灰圆形",
                    quantity=2,
                    unit="片",
                    text="加厚硅胶防烫杯垫 浅灰 ×2片",
                ),
            ],
            order_remark="易碎品贴警示标",
            source_job="ERP_早班批次_01",
            selected=True,
        ),
        # 5. 韵达
        _make_record(
            5,
            carrier="韵达",
            tracking_no="432918475610293",
            three_seg="028-E11-02",
            province="四川省",
            city="成都市",
            recipient="测试收件戊",
            phone="13500001005",
            address="四川省成都市高新区演示大道505号",
            items=[
                ProductItem(
                    name="双模静音无线鼠标",
                    sku="007821",
                    specification="深空灰 / 充电版",
                    quantity=1,
                    unit="个",
                    text="双模静音无线鼠标 深空灰 ×1个",
                ),
            ],
            order_remark="",
            source_job="ERP_早班批次_01",
            selected=True,
        ),
        # 6. 申通 · 一单两款
        _make_record(
            6,
            carrier="申通",
            tracking_no="773201948571234",
            three_seg="027-F03-11",
            province="湖北省",
            city="武汉市",
            recipient="测试收件己",
            phone="13300001006",
            address="湖北省武汉市洪山区样例街606号",
            items=[
                ProductItem(
                    name="加厚珊瑚绒大浴巾",
                    sku="008310",
                    specification="燕麦色 / 70×140cm",
                    quantity=2,
                    unit="条",
                    text="加厚珊瑚绒大浴巾 燕麦色 ×2条",
                ),
                ProductItem(
                    name="速干强吸水干发帽",
                    sku="008315",
                    specification="浅粉",
                    quantity=1,
                    unit="顶",
                    text="速干强吸水干发帽 浅粉 ×1顶",
                ),
            ],
            order_remark="礼盒装勿压折",
            source_job="ERP_早班批次_02",
            selected=True,
        ),
        # 7. 邮政 · 已提交状态
        _make_record(
            7,
            carrier="邮政",
            tracking_no="9876543210987",
            three_seg="010-G07-05",
            province="北京市",
            city="北京市",
            recipient="测试收件庚",
            phone="13200001007",
            address="北京市海淀区模拟软件园707号",
            items=[
                ProductItem(
                    name="A5点阵精装手账笔记本",
                    sku="000312",
                    specification="墨绿 / 120g道林纸",
                    quantity=3,
                    unit="本",
                    text="A5点阵精装手账笔记本 墨绿 ×3本",
                ),
            ],
            order_remark="工作日派送",
            source_job="ERP_早班批次_02",
            batch_state=BATCH_STATE_SUBMITTED,
            selected=False,
        ),
        # 8. 圆通 · 重复单（默认取消勾选拦截）
        _make_record(
            8,
            carrier="圆通",
            tracking_no="001288394051627384",
            three_seg="571-B08-03",
            province="浙江省",
            city="杭州市",
            recipient="测试收件乙",
            phone="13900001002",
            address="浙江省杭州市余杭区模拟大道202号B座",
            items=[
                ProductItem(
                    name="冰丝凉感防晒袖套",
                    sku="002104",
                    specification="雾霾蓝 / 均码",
                    quantity=2,
                    unit="双",
                    text="冰丝凉感防晒袖套 雾霾蓝 ×2双",
                ),
            ],
            order_remark="疑似重复推单，已拦截",
            source_job="ERP_补推批次_03",
            is_duplicate=True,
            duplicate_count=2,
        ),
        # 9. 缺单号待核单（默认取消勾选拦截）
        _make_record(
            9,
            carrier="待确认",
            tracking_no="",
            three_seg="",
            province="江苏省",
            city="苏州市",
            recipient="测试收件辛",
            phone="13100001008",
            address="江苏省苏州市工业园区样例路808号",
            items=[
                ProductItem(
                    name="无文字层图片面单待核件",
                    sku="009901",
                    specification="标准件",
                    quantity=1,
                    unit="件",
                    text="无文字层图片面单待核件 ×1件",
                ),
            ],
            order_remark="原单无文字层，请重识别或人工核正",
            source_job="扫描件补单_01",
            extra_review_reasons=["缺少有效运单号", "未能识别快递公司"],
        ),
        # 10. 中通 · 中断未知态（默认取消勾选拦截）
        _make_record(
            10,
            carrier="中通",
            tracking_no="75890123456799",
            three_seg="020-A09-12",
            province="广东省",
            city="广州市",
            recipient="测试收件壬",
            phone="13000001009",
            address="广东省广州市天河区测试大道909号",
            items=[
                ProductItem(
                    name="折叠便携笔记本散热支架",
                    sku="004880",
                    specification="银色铝合金",
                    quantity=1,
                    unit="套",
                    text="折叠便携笔记本散热支架 银色 ×1套",
                ),
            ],
            order_remark="上次打印中断待核对纸卷",
            source_job="ERP_早班批次_02",
            batch_state=BATCH_STATE_UNKNOWN,
            extra_review_reasons=["上次打印中断状态未知"],
        ),
        # 11. 京东 · 已确认出纸
        _make_record(
            11,
            carrier="京东",
            tracking_no="JD0129384756120",
            three_seg="512-H04-08",
            province="江苏省",
            city="苏州市",
            recipient="测试收件癸",
            phone="15800001010",
            address="江苏省苏州市昆山市模拟路1010号",
            items=[
                ProductItem(
                    name="65W氮化镓三口快充头",
                    sku="001165",
                    specification="象牙白 + 1.5m线",
                    quantity=1,
                    unit="套",
                    text="65W氮化镓三口快充头 象牙白 ×1套",
                ),
            ],
            order_remark="已核对出纸",
            source_job="ERP_早班批次_01",
            batch_state=BATCH_STATE_CONFIRMED,
            selected=False,
        ),
        # 12. 顺丰 · 第二条顺丰单（含前导零 18 位单号示例用于邮政/圆通等对照）
        _make_record(
            12,
            carrier="顺丰",
            tracking_no="SF1408927100519",
            three_seg="571-A01-09",
            province="浙江省",
            city="宁波市",
            recipient="测试收件子",
            phone="15900001011",
            address="浙江省宁波市鄞州区测试港路11号",
            items=[
                ProductItem(
                    name="全自动折叠晴雨两用伞",
                    sku="005509",
                    specification="星夜黑 / 加大号",
                    quantity=2,
                    unit="把",
                    text="全自动折叠晴雨两用伞 星夜黑 ×2把",
                ),
            ],
            order_remark="急件当日发",
            source_job="ERP_午班批次_04",
            selected=True,
        ),
        # 13. 圆通 · 含前导零 18 位单号
        _make_record(
            13,
            carrier="圆通",
            tracking_no="000948172635401928",
            three_seg="574-B03-16",
            province="浙江省",
            city="温州市",
            recipient="测试收件丑",
            phone="15700001012",
            address="浙江省温州市鹿城区样例东路12号",
            items=[
                ProductItem(
                    name="纯棉透气运动中筒袜",
                    sku="000088",
                    specification="黑白混装 / 6双",
                    quantity=2,
                    unit="组",
                    text="纯棉透气运动中筒袜 黑白混装 ×2组",
                ),
            ],
            order_remark="",
            source_job="ERP_午班批次_04",
            selected=True,
        ),
        # 14. 极兔
        _make_record(
            14,
            carrier="极兔",
            tracking_no="JT5192837465099",
            three_seg="755-D12-04",
            province="广东省",
            city="东莞市",
            recipient="测试收件寅",
            phone="15600001013",
            address="广东省东莞市松山湖测试路13号",
            items=[
                ProductItem(
                    name="桌面抽屉式收纳盒三件套",
                    sku="003910",
                    specification="奶白色 / 大号",
                    quantity=1,
                    unit="套",
                    text="桌面抽屉式收纳盒三件套 奶白色 ×1套",
                ),
            ],
            order_remark="",
            source_job="ERP_午班批次_04",
            selected=True,
        ),
        # 15. 韵达 · 一单两款
        _make_record(
            15,
            carrier="韵达",
            tracking_no="432918475610884",
            three_seg="592-E06-15",
            province="福建省",
            city="厦门市",
            recipient="测试收件卯",
            phone="15500001014",
            address="福建省厦门市思明区演示街14号",
            items=[
                ProductItem(
                    name="静音机械键盘手托",
                    sku="007901",
                    specification="胡桃木 / 87键",
                    quantity=1,
                    unit="个",
                    text="静音机械键盘手托 胡桃木 ×1个",
                ),
                ProductItem(
                    name="编织防滑大号桌垫",
                    sku="007912",
                    specification="浅灰 / 80×40cm",
                    quantity=1,
                    unit="张",
                    text="编织防滑大号桌垫 浅灰 ×1张",
                ),
            ],
            order_remark="核对87键尺寸",
            source_job="ERP_午班批次_04",
            selected=True,
        ),
        # 16. 申通
        _make_record(
            16,
            carrier="申通",
            tracking_no="773201948571902",
            three_seg="531-F08-22",
            province="山东省",
            city="济南市",
            recipient="测试收件辰",
            phone="15200001015",
            address="山东省济南市历下区模拟大街15号",
            items=[
                ProductItem(
                    name="便携折叠电热水壶",
                    sku="004210",
                    specification="月光白 / 600ml",
                    quantity=1,
                    unit="台",
                    text="便携折叠电热水壶 月光白 ×1台",
                ),
            ],
            order_remark="",
            source_job="ERP_午班批次_04",
            selected=True,
        ),
        # 17. 邮政 · 已提交
        _make_record(
            17,
            carrier="邮政",
            tracking_no="9876543211042",
            three_seg="029-G11-06",
            province="陕西省",
            city="西安市",
            recipient="测试收件巳",
            phone="15100001016",
            address="陕西省西安市雁塔区测试园区16号",
            items=[
                ProductItem(
                    name="中性速干签字笔礼盒",
                    sku="000380",
                    specification="0.5mm黑色 / 12支装",
                    quantity=2,
                    unit="盒",
                    text="中性速干签字笔礼盒 黑色 ×2盒",
                ),
            ],
            order_remark="",
            source_job="ERP_午班批次_04",
            batch_state=BATCH_STATE_SUBMITTED,
            selected=False,
        ),
        # 18. 中通 · 待打印
        _make_record(
            18,
            carrier="中通",
            tracking_no="75890123456812",
            three_seg="510-C02-18",
            province="广东省",
            city="佛山市",
            recipient="测试收件午",
            phone="15000001017",
            address="广东省佛山市顺德区样例大道17号",
            items=[
                ProductItem(
                    name="磁吸车载手机支架",
                    sku="002908",
                    specification="钛灰色 / 出风口款",
                    quantity=1,
                    unit="个",
                    text="磁吸车载手机支架 钛灰色 ×1个",
                ),
            ],
            order_remark="",
            source_job="ERP_午班批次_04",
            selected=True,
        ),
    ]
    return records


def build_benchmark_records(count: int, *, prefix: str = "bench") -> list[WaybillRecord]:
    """高效生成 count 条多快递、一单多款、含前导零 18 位单号的纯合成压测记录。"""
    carriers = ["顺丰", "圆通", "中通", "极兔", "韵达", "申通", "邮政", "京东"]
    regions = [
        ("浙江省", "杭州市", "571"),
        ("广东省", "深圳市", "755"),
        ("上海市", "上海市", "021"),
        ("江苏省", "苏州市", "512"),
        ("四川省", "成都市", "028"),
        ("湖北省", "武汉市", "027"),
        ("北京市", "北京市", "010"),
        ("福建省", "厦门市", "592"),
    ]
    products = [
        ("纯棉圆领T恤", "白色/L"),
        ("速干运动短裤", "黑色/XL"),
        ("大容量保温杯", "750ml"),
        ("陶瓷马克杯", "海盐蓝"),
        ("静音无线鼠标", "深空灰"),
        ("珊瑚绒大浴巾", "燕麦色"),
        ("精装点阵手账本", "墨绿A5"),
        ("氮化镓快充头", "65W白色"),
    ]

    records: list[WaybillRecord] = []
    for i in range(1, count + 1):
        c = carriers[(i - 1) % len(carriers)]
        prov, city, area = regions[(i - 1) % len(regions)]
        pname, spec = products[(i - 1) % len(products)]
        if c == "顺丰":
            tn = f"SF14089271{i:06d}"
        elif c == "圆通":
            tn = f"001288394051{i:06d}"
        elif c == "中通":
            tn = f"75890123{i:06d}"
        elif c == "极兔":
            tn = f"JT5192837{i:06d}"
        elif c == "韵达":
            tn = f"432918475{i:06d}"
        elif c == "申通":
            tn = f"773201948{i:06d}"
        elif c == "邮政":
            tn = f"9876543{i:06d}"
        else:
            tn = f"JD0129384{i:06d}"

        items = [
            ProductItem(
                name=pname,
                sku=f"00{i:04d}",
                specification=spec,
                quantity=(i % 3) + 1,
                unit="件",
                text=f"{pname} {spec} ×{(i % 3) + 1}件",
            )
        ]
        if i % 4 == 0:
            pname2, spec2 = products[i % len(products)]
            items.append(
                ProductItem(
                    name=pname2,
                    sku=f"01{i:04d}",
                    specification=spec2,
                    quantity=1,
                    unit="件",
                    text=f"{pname2} {spec2} ×1件",
                )
            )

        rec = WaybillRecord(
            seq=i,
            orig_order=i,
            page=i,
            page_index=i,
            page_id=f"pg_{prefix}_{i:05d}",
            file_sha256=f"{prefix}_sha256_00000000000000000000000000000000000000000000",
            source_file=f"{prefix}_batch.xps",
            source_path=f"synthetic://{prefix}_batch.xps",
            source_job=f"ERP_压测批次_{(i - 1) // 100 + 1:02d}",
            carrier=c,
            tracking_no=tn,
            three_seg_code=f"{area}-{chr(65 + (i % 8))}{(i % 20) + 1:02d}-{(i % 30) + 1:02d}",
            province=prov,
            city=city,
            recipient=f"测试用户{i:04d}",
            privacy_phone=f"138{i:08d}"[:11],
            address=f"{prov}{city}模拟测试区园区{i}号",
            items=items,
            product_info="; ".join(it.text for it in items),
            sku=items[0].sku,
            order_remark="加急发出" if i % 10 == 0 else "",
            selected=True,
            batch_state=BATCH_STATE_PENDING,
        )
        records.append(rec)
    return records


def _seed_ledger_batches(win: MainWindow, records: Sequence[WaybillRecord]) -> str:
    """在隔离 SQLite 中写入 confirmed / submitted / unknown 多状态台账数据，返回 submitted 批次 ID。"""
    db = win.history_db
    db.record_received_batch(list(records))

    # 1. confirmed 批次（已确认出纸，4 页，GDI）
    b_conf = db.begin_print_batch(
        "idem_m4_confirmed_01",
        [records[10].page_id, records[1].page_id, records[2].page_id, records[3].page_id],
        "Gprinter GP-1324D 热敏面单机",
        channel="gdi",
        is_reprint=False,
    )
    db.update_batch_attempts(
        b_conf["batch_id"],
        [
            {"page_id": records[10].page_id, "status": BATCH_STATE_CONFIRMED, "spool_job_id": "SPOOL-1801"},
            {"page_id": records[1].page_id, "status": BATCH_STATE_CONFIRMED, "spool_job_id": "SPOOL-1801"},
            {"page_id": records[2].page_id, "status": BATCH_STATE_CONFIRMED, "spool_job_id": "SPOOL-1801"},
            {"page_id": records[3].page_id, "status": BATCH_STATE_CONFIRMED, "spool_job_id": "SPOOL-1801"},
        ],
        batch_status=BATCH_STATE_CONFIRMED,
    )

    # 2. confirmed 补打批次（RAW 透传通道，2 页）
    b_raw = db.begin_print_batch(
        "idem_m4_raw_reprint_02",
        [records[4].page_id, records[5].page_id],
        "TSC TTP-244 Pro",
        channel="raw",
        is_reprint=True,
    )
    db.update_batch_attempts(
        b_raw["batch_id"],
        [
            {"page_id": records[4].page_id, "status": BATCH_STATE_CONFIRMED, "spool_job_id": "RAW-1904"},
            {"page_id": records[5].page_id, "status": BATCH_STATE_CONFIRMED, "spool_job_id": "RAW-1904"},
        ],
        batch_status=BATCH_STATE_CONFIRMED,
    )

    # 3. submitted 批次（已提交待确认出纸，3 页，XPS）
    b_sub = db.begin_print_batch(
        "idem_m4_submitted_03",
        [records[6].page_id, records[16].page_id, records[11].page_id],
        "Gprinter GP-1324D 热敏面单机",
        channel="xps",
        is_reprint=False,
    )
    db.update_batch_attempts(
        b_sub["batch_id"],
        [
            {"page_id": records[6].page_id, "status": BATCH_STATE_SUBMITTED, "spool_job_id": "SPOOL-2041"},
            {"page_id": records[16].page_id, "status": BATCH_STATE_SUBMITTED, "spool_job_id": "SPOOL-2041"},
            {"page_id": records[11].page_id, "status": BATCH_STATE_SUBMITTED, "spool_job_id": "SPOOL-2041"},
        ],
        batch_status=BATCH_STATE_SUBMITTED,
    )

    # 4. unknown 批次（模拟上次进程中断遗留待核对，2 页，GDI）
    b_unk = db.begin_print_batch(
        "idem_m4_unknown_04",
        [records[9].page_id, records[14].page_id],
        "HPRT N41 热敏标签机",
        channel="gdi",
        is_reprint=False,
    )
    db.update_batch_attempts(
        b_unk["batch_id"],
        [
            {
                "page_id": records[9].page_id,
                "status": BATCH_STATE_UNKNOWN,
                "spool_job_id": "SPOOL-2099",
                "error_message": "进程异常中断，出纸结果未知，需核对热敏纸卷",
            },
            {
                "page_id": records[14].page_id,
                "status": BATCH_STATE_UNKNOWN,
                "spool_job_id": "SPOOL-2099",
                "error_message": "进程异常中断，出纸结果未知，需核对热敏纸卷",
            },
        ],
        batch_status=BATCH_STATE_UNKNOWN,
        error_message="进程异常中断，出纸结果未知，需人工核对",
    )

    # 同步 unknown 批次状态到主窗口（不触发自动模态弹窗）
    win.pending_unknown_batches = [
        b for b in db.list_print_batches(limit=200) if b.get("status") == BATCH_STATE_UNKNOWN
    ]
    return str(b_sub["batch_id"])


def capture_all_screenshots(app: QApplication, base_dir: Path) -> list[dict[str, Any]]:
    """真实渲染并抓取 9 张高清窗口截图到 docs/screenshots_m4/。"""
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    saved_info: list[dict[str, Any]] = []

    win = MainWindow(
        base_dir=base_dir,
        enable_tray=False,
        enable_harvester=False,
        auto_check_devices=True,
    )
    _wait_async(win, app)

    try:
        # 预设真实热敏打印机配置（独立隔离临时目录，不触碰系统）
        demo_cfg = PrinterPrintSettings(
            paper_preset="76x130",
            width_mm=76.0,
            height_mm=130.0,
            orientation="portrait",
            scale_mode="actual",
            offset_x_mm=1.5,
            offset_y_mm=-1.0,
            copies=1,
            compat_gdi=True,
            dpi=203,
        )
        win.print_settings_store.set(MOCK_PRINTERS[0], demo_cfg)
        win.print_settings_store.ocr_enabled = True
        win.print_settings_store.save()

        # 载入 18 条合成脱敏记录并写入历史台账
        records = build_demo_records()
        submitted_batch_id = _seed_ledger_batches(win, records)
        win.table_model.set_records(records)
        win._sync_ledger_page()
        win._update_counters_and_badges()

        def _save_widget(widget, filename: str, label: str) -> None:
            _flush_ui(app, rounds=8, sleep_s=0.025)
            pix = widget.grab()
            out_path = SCREENSHOT_DIR / filename
            ok = pix.save(str(out_path), "PNG")
            if not ok or pix.isNull() or not out_path.is_file() or out_path.stat().st_size < 1024:
                raise RuntimeError(f"截图失败或为空白：{out_path}")
            saved_info.append(
                {
                    "file": str(out_path),
                    "name": filename,
                    "label": label,
                    "logical_size": f"{widget.width()}x{widget.height()}",
                    "pixel_size": f"{pix.width()}x{pix.height()}",
                    "bytes": out_path.stat().st_size,
                }
            )

        # 1. 主工作台大屏 (1440x900)：选中含一单三款的顺丰面单，右侧核验抽屉展开
        win.switch_page(0)
        win.move(40, 24)
        win.resize(1440, 900)
        win.set_drawer_visible(True, user_action=True)
        win.show()
        win.raise_()
        _flush_ui(app)
        win.table_view.select_page_id(records[0].page_id)
        _save_widget(win, "01_workbench_1440x900.png", "主工作台大屏 1440×900")

        # 2. 紧凑高 DPI 屏 (1024x640，模拟 1280x800 @ 125% DPI)：自动收起抽屉，验证零挤压/零裁剪
        win._user_pinned_drawer = False
        win.resize(1024, 640)
        _flush_ui(app)
        _save_widget(win, "02_workbench_compact_1024x640.png", "紧凑高 DPI 屏 1024×640")

        # 3. 按快递分组模式 (1440x900)
        win.resize(1440, 900)
        win.set_drawer_visible(True, user_action=True)
        win.btn_group_carrier.setChecked(True)
        win.toast.dismiss()
        win.table_view.select_page_id(records[0].page_id)
        _save_widget(win, "03_workbench_grouped_carrier.png", "按快递分组工作台 1440×900")
        win.btn_group_carrier.setChecked(False)
        win.toast.dismiss()
        _flush_ui(app, rounds=4, sleep_s=0.015)

        # 4. 搜索过滤激活 + 重复/未知告警条 + 非阻塞 Toast 轻提示可见态 (1440x900)
        win.edt_search.setText("圆通")
        _flush_ui(app, rounds=4, sleep_s=0.02)
        win.table_view.select_page_id(records[1].page_id)
        win.toast.warning(
            "已筛出 3 张圆通面单：其中 1 张重复运单已自动取消勾选拦截，可直接安全放行其余 2 张",
            duration_ms=15000,
        )
        _save_widget(win, "04_workbench_filter_alert.png", "筛选激活 + 告警条 + Toast 浮层")
        win.toast.dismiss()
        win.edt_search.setText("")
        _flush_ui(app, rounds=4, sleep_s=0.015)

        # 5. BatchPrintConfirmDialog 批次打印安全确认弹窗
        dialog_records = [
            records[0],   # 顺丰安全
            records[1],   # 圆通前导零18位安全
            records[2],   # 中通安全
            records[3],   # 极兔安全
            records[4],   # 韵达安全
            records[5],   # 申通安全
            records[7],   # 圆通重复单（默认跳过拦截）
            records[8],   # 缺单号待核单（默认跳过拦截）
            records[9],   # 中通中断未知态（默认跳过拦截）
        ]
        confirm_dlg = BatchPrintConfirmDialog(
            dialog_records,
            MOCK_PRINTERS[0],
            demo_cfg,
            hidden_selected_count=4,
            parent=win,
        )
        confirm_dlg.move(180, 110)
        confirm_dlg.show()
        confirm_dlg.raise_()
        try:
            _save_widget(confirm_dlg, "05_batch_print_confirm_dialog.png", "批次打印安全确认弹窗")
        finally:
            confirm_dlg.close()

        # 6. DeploymentWizardDialog 首次 3 步部署引导向导
        wizard_dlg = DeploymentWizardDialog(
            win.dirs["spool"],
            initial_status=_mock_virtual_status(
                installed=False,
                spool_dir=None,
                detail="尚未创建虚拟打印队列，可在下一步通过管理员授权一键部署",
            ),
            parent=win,
        )
        wizard_dlg.move(220, 140)
        wizard_dlg.show()
        wizard_dlg.raise_()
        try:
            _save_widget(wizard_dlg, "06_deployment_wizard.png", "首次 3 步部署引导向导")
        finally:
            wizard_dlg.close()

        # 7. 排序与规则中心页 (1440x900)
        win.switch_page(1)
        win.reload_external_rules(show_errors=False)
        _save_widget(win, "07_rules_and_sort_page.png", "排序与规则中心页 1440×900")

        # 8. 打印台账与出库核对页 (1440x900)：选中 submitted 批次使确认出纸按钮高亮可用
        win.switch_page(2)
        _flush_ui(app, rounds=4, sleep_s=0.02)
        for row_i, b in enumerate(win.page_ledger._batches):
            if str(b.get("batch_id")) == submitted_batch_id:
                win.page_ledger.tbl_batches.selectRow(row_i)
                win.page_ledger._load_attempts_for_row(row_i)
                break
        _save_widget(win, "08_print_ledger_page.png", "打印台账与出库核对页 1440×900")

        # 9. 设备与设置页 (1440x900)
        win.switch_page(3)
        win._sync_settings_printer_form()
        _save_widget(win, "09_settings_device_page.png", "设备与设置页 1440×900")

    finally:
        win.force_quit()
        _flush_ui(app, rounds=5, sleep_s=0.015)

    return saved_info


def run_real_window_benchmarks(app: QApplication, base_dir: Path) -> dict[str, Any]:
    """在真实可见 Windows Qt 窗口下执行 500 单与 1000 单性能压测。"""
    win = MainWindow(
        base_dir=base_dir,
        enable_tray=False,
        enable_harvester=False,
        auto_check_devices=True,
    )
    _wait_async(win, app)

    qt_source_resets = 0
    qt_proxy_resets = 0

    def _inc_source_reset() -> None:
        nonlocal qt_source_resets
        qt_source_resets += 1

    def _inc_proxy_reset() -> None:
        nonlocal qt_proxy_resets
        qt_proxy_resets += 1

    win.table_model.modelAboutToBeReset.connect(_inc_source_reset)
    win.proxy_model.modelAboutToBeReset.connect(_inc_proxy_reset)

    def _paint_first_frame() -> None:
        app.processEvents()
        win.table_view.viewport().repaint()
        app.processEvents()

    multi_term_queries = [
        "顺丰 浙江",
        "圆通 杭州",
        "中通 上海",
        "极兔 苏州",
        "韵达 成都",
        "申通 武汉",
        "邮政 北京",
        "京东 厦门",
        "T恤 白色",
        "短裤 XL",
        "保温杯 750",
        "001288",
        "SF1408",
        "755-A",
        "加急 顺丰",
        "圆通 0012",
        "鼠标 深空灰",
        "浴巾 燕麦",
        "快充头 65W",
        "",
    ]

    try:
        win.switch_page(0)
        win.move(40, 24)
        win.resize(1440, 900)
        win.set_drawer_visible(True, user_action=True)
        win.show()
        _flush_ui(app, rounds=6, sleep_s=0.02)

        # ==================== 500 单规模压测 ====================
        recs_500 = build_benchmark_records(500, prefix="b500")
        load_500_ms: list[float] = []
        for _ in range(7):
            win.table_model.clear()
            _paint_first_frame()
            t0 = time.perf_counter()
            win.table_model.set_records(recs_500)
            _paint_first_frame()
            load_500_ms.append((time.perf_counter() - t0) * 1000.0)

        # 实时多词过滤耗时（500 单）
        filter_500_ms: list[float] = []
        for q in multi_term_queries:
            t0 = time.perf_counter()
            win.proxy_model.set_search_query(q)
            _paint_first_frame()
            filter_500_ms.append((time.perf_counter() - t0) * 1000.0)
        win.proxy_model.set_search_query("")
        _paint_first_frame()

        # 后台 50 页原地增量更新耗时（500 单，跑 7 轮每轮原地更新 50 页）
        inplace_50_ms: list[float] = []
        for trial in range(7):
            t0 = time.perf_counter()
            for offset in range(50):
                idx = (trial * 50 + offset) % 500
                orig = recs_500[idx]
                updated = dataclasses.replace(
                    orig,
                    order_remark=f"原地补识别刷新 #{trial + 1}-{offset + 1}",
                    three_seg_code=f"755-U{trial:02d}-{offset + 1:02d}",
                )
                ok = win.table_model.update_record_in_place(updated)
                if not ok:
                    raise RuntimeError(f"500单原地更新失败: {orig.page_id}")
            _paint_first_frame()
            inplace_50_ms.append((time.perf_counter() - t0) * 1000.0)

        reset_count_500 = win.table_model.model_reset_count

        # ==================== 1000 单规模压测 ====================
        recs_1000 = build_benchmark_records(1000, prefix="b1000")
        load_1000_ms: list[float] = []
        for _ in range(7):
            win.table_model.clear()
            _paint_first_frame()
            t0 = time.perf_counter()
            win.table_model.set_records(recs_1000)
            _paint_first_frame()
            load_1000_ms.append((time.perf_counter() - t0) * 1000.0)

        # 实时多词过滤耗时（1000 单）
        filter_1000_ms: list[float] = []
        for q in multi_term_queries:
            t0 = time.perf_counter()
            win.proxy_model.set_search_query(q)
            _paint_first_frame()
            filter_1000_ms.append((time.perf_counter() - t0) * 1000.0)
        win.proxy_model.set_search_query("")
        _paint_first_frame()

        # 连续 20 次后台突发增量追加 / 原地更新（验证滚动条与选区保持不重置）
        anchor_pid = recs_1000[304].page_id
        win.table_view.select_page_id(anchor_pid, scroll=True)
        _paint_first_frame()
        vbar = win.table_view.verticalScrollBar()
        scroll_before = vbar.value()
        selected_before = win.table_view.current_page_id()

        burst_ms: list[float] = []
        next_extra_seq = 1001
        total_appended = 0
        total_updated = 0

        t_burst_all_start = time.perf_counter()
        for burst_i in range(20):
            t0 = time.perf_counter()
            if burst_i % 2 == 0:
                # 偶数突发：追加 5 张新单
                new_batch = build_benchmark_records(5, prefix=f"b1000_burst{burst_i:02d}")
                for offset, nr in enumerate(new_batch):
                    nr.seq = next_extra_seq + offset
                    nr.orig_order = nr.seq
                    nr.page = nr.seq
                    nr.page_index = nr.seq
                next_extra_seq += len(new_batch)
                win.table_model.append_records(new_batch)
                total_appended += len(new_batch)
            else:
                # 奇数突发：原地刷新 5 条已有记录（避开锚点前后行删除，纯原地 dataChanged）
                for offset in range(5):
                    target_idx = (burst_i * 17 + offset) % 1000
                    orig = win.table_model.get_record(recs_1000[target_idx].page_id)
                    if orig is not None:
                        upd = dataclasses.replace(
                            orig,
                            order_remark=f"突发原地补识别 B{burst_i:02d}-{offset + 1}",
                        )
                        win.table_model.update_record_in_place(upd)
                        total_updated += 1
            _paint_first_frame()
            burst_ms.append((time.perf_counter() - t0) * 1000.0)
        burst_total_ms = (time.perf_counter() - t_burst_all_start) * 1000.0

        scroll_after = vbar.value()
        selected_after = win.table_view.current_page_id()
        reset_count_1000 = win.table_model.model_reset_count

        result = {
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "environment": {
                "qt_platform": app.platformName(),
                "qt_version": qVersion(),
                "device_pixel_ratio": round(float(win.devicePixelRatioF()), 2),
                "window_logical_size": f"{win.width()}x{win.height()}",
            },
            "scale_500": {
                "record_count": 500,
                "load_first_frame_ms": {
                    "samples": len(load_500_ms),
                    "p50": _percentile(load_500_ms, 50),
                    "p95": _percentile(load_500_ms, 95),
                    "mean": round(statistics.fmean(load_500_ms), 2),
                },
                "multi_term_filter_ms": {
                    "samples": len(filter_500_ms),
                    "p50": _percentile(filter_500_ms, 50),
                    "p95": _percentile(filter_500_ms, 95),
                    "mean": round(statistics.fmean(filter_500_ms), 2),
                },
                "inplace_update_50_pages_ms": {
                    "trials": len(inplace_50_ms),
                    "pages_per_trial": 50,
                    "p50": _percentile(inplace_50_ms, 50),
                    "p95": _percentile(inplace_50_ms, 95),
                    "mean": round(statistics.fmean(inplace_50_ms), 2),
                    "per_page_mean_ms": round(statistics.fmean(inplace_50_ms) / 50.0, 3),
                },
                "model_reset_count": reset_count_500,
            },
            "scale_1000": {
                "initial_record_count": 1000,
                "final_record_count": win.table_model.record_count(),
                "load_first_frame_ms": {
                    "samples": len(load_1000_ms),
                    "p50": _percentile(load_1000_ms, 50),
                    "p95": _percentile(load_1000_ms, 95),
                    "mean": round(statistics.fmean(load_1000_ms), 2),
                },
                "multi_term_filter_ms": {
                    "samples": len(filter_1000_ms),
                    "p50": _percentile(filter_1000_ms, 50),
                    "p95": _percentile(filter_1000_ms, 95),
                    "mean": round(statistics.fmean(filter_1000_ms), 2),
                },
                "burst_20_incremental_mutations": {
                    "burst_count": 20,
                    "appended_records": total_appended,
                    "updated_records": total_updated,
                    "total_ms": round(burst_total_ms, 2),
                    "mean_per_burst_ms": round(statistics.fmean(burst_ms), 2),
                    "p50_per_burst_ms": _percentile(burst_ms, 50),
                    "p95_per_burst_ms": _percentile(burst_ms, 95),
                },
                "model_reset_count": reset_count_1000,
                "qt_source_model_resets": qt_source_resets,
                "qt_proxy_model_resets": qt_proxy_resets,
                "scroll_preserved": {
                    "before": scroll_before,
                    "after": scroll_after,
                    "preserved": scroll_before > 0 and scroll_after == scroll_before,
                },
                "selection_preserved": {
                    "before": selected_before,
                    "after": selected_after,
                    "preserved": bool(selected_before) and selected_after == selected_before,
                },
            },
            "assertions": {
                "model_reset_count_zero": reset_count_500 == 0 and reset_count_1000 == 0,
                "qt_reset_signals_zero": qt_source_resets == 0 and qt_proxy_resets == 0,
                "scroll_preserved": scroll_before > 0 and scroll_after == scroll_before,
                "selection_preserved": bool(selected_before) and selected_after == selected_before,
            },
        }
        return result
    finally:
        win.force_quit()
        _flush_ui(app, rounds=5, sleep_s=0.015)


def _prepare_isolated_base_dir(tmp_root: Path, name: str) -> Path:
    base_dir = tmp_root / name
    base_dir.mkdir(parents=True, exist_ok=True)
    # 只读复制项目 rules/ 与 config/sort_presets.json 供规则中心真实展示
    src_rules = PROJECT_ROOT / "rules"
    if src_rules.is_dir():
        shutil.copytree(src_rules, base_dir / "rules", dirs_exist_ok=True)
    src_presets = PROJECT_ROOT / "config" / "sort_presets.json"
    if src_presets.is_file():
        (base_dir / "config").mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_presets, base_dir / "config" / "sort_presets.json")
    return base_dir


def main() -> int:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    apply_app_theme(app)

    if app.platformName().lower() == "offscreen":
        raise RuntimeError("请勿在 offscreen 平台运行本脚本，需使用原生 Windows Qt 渲染抓图")

    def _forbid_system_call(*_args, **_kwargs):
        raise RuntimeError("安全拦截：脚本严禁触碰真实 Windows 打印机或 Spooler！")

    with tempfile.TemporaryDirectory(prefix="shundan_m4_") as tmp_str:
        tmp_root = Path(tmp_str)
        cap_base = _prepare_isolated_base_dir(tmp_root, "capture_appdata")
        bench_base = _prepare_isolated_base_dir(tmp_root, "bench_appdata")

        spool_holder = {"dir": cap_base / "spool"}

        def _fake_virtual_status(_printer_name: str = "", **_options) -> VirtualPrinterStatus:
            return _mock_virtual_status(installed=True, spool_dir=spool_holder["dir"])

        patches = [
            mock.patch.object(compat_main_window, "get_virtual_printer_status", side_effect=_fake_virtual_status),
            mock.patch.object(ui_main_window, "get_virtual_printer_status", side_effect=_fake_virtual_status),
            mock.patch.object(printer_manager, "get_virtual_printer_status", side_effect=_fake_virtual_status),
            mock.patch.object(compat_main_window, "list_printers", return_value=list(MOCK_PRINTERS)),
            mock.patch.object(ui_main_window, "list_printers", return_value=list(MOCK_PRINTERS)),
            mock.patch.object(xps_print, "list_printers", return_value=list(MOCK_PRINTERS)),
            mock.patch.object(compat_main_window.SpoolHarvester, "poll_once", return_value=[]),
            mock.patch.object(printer_manager.SpoolHarvester, "poll_once", return_value=[]),
            mock.patch.object(printer_manager, "install_or_repair_virtual_printer", side_effect=_forbid_system_call),
            mock.patch.object(printer_manager, "uninstall_virtual_printer", side_effect=_forbid_system_call),
            mock.patch.object(xps_print, "print_xps_bytes", side_effect=_forbid_system_call),
            mock.patch.object(gdi_print, "print_xps_via_gdi", side_effect=_forbid_system_call),
        ]
        for p in patches:
            p.start()

        try:
            screenshots = capture_all_screenshots(app, cap_base)
            spool_holder["dir"] = bench_base / "spool"
            perf_report = run_real_window_benchmarks(app, bench_base)
        finally:
            for p in reversed(patches):
                p.stop()

    PERF_OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    perf_report["screenshots"] = screenshots
    PERF_OUTPUT_PATH.write_text(json.dumps(perf_report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"=== Milestone 4 截图完成：{len(screenshots)} 张 ===")
    for item in screenshots:
        print(f"  [OK] {item['name']} ({item['logical_size']} -> {item['pixel_size']}, {item['bytes']} B)")

    s500 = perf_report["scale_500"]
    s1000 = perf_report["scale_1000"]
    print("\n=== Milestone 4 性能压测摘要 ===")
    print(
        f"  500 单: 首帧 p50={s500['load_first_frame_ms']['p50']}ms p95={s500['load_first_frame_ms']['p95']}ms | "
        f"多词过滤 p50={s500['multi_term_filter_ms']['p50']}ms p95={s500['multi_term_filter_ms']['p95']}ms | "
        f"50页原地更新 p50={s500['inplace_update_50_pages_ms']['p50']}ms p95={s500['inplace_update_50_pages_ms']['p95']}ms | "
        f"reset={s500['model_reset_count']}"
    )
    print(
        f" 1000 单: 首帧 p50={s1000['load_first_frame_ms']['p50']}ms p95={s1000['load_first_frame_ms']['p95']}ms | "
        f"多词过滤 p50={s1000['multi_term_filter_ms']['p50']}ms p95={s1000['multi_term_filter_ms']['p95']}ms | "
        f"20次突发 total={s1000['burst_20_incremental_mutations']['total_ms']}ms "
        f"mean={s1000['burst_20_incremental_mutations']['mean_per_burst_ms']}ms | "
        f"reset={s1000['model_reset_count']} | "
        f"scroll_preserved={s1000['scroll_preserved']['preserved']} | "
        f"selection_preserved={s1000['selection_preserved']['preserved']}"
    )
    print(f"\n性能报告已写入：{PERF_OUTPUT_PATH}")

    assert all(perf_report["assertions"].values()), f"性能断言未全部通过：{perf_report['assertions']}"
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
