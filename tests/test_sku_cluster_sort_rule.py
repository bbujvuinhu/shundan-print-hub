"""第一默认排序规则「同款SKU邻近优先（默认）」专项自动化测试。

覆盖边界：
1. 字符串完全相同的订单严格排在一起（绝不被快递/省市/三段码/单件vs多件打散）；
2. 相同前缀文字严格先短后长（含单品紧接同首款多款组合）；
3. 含不同内嵌数字的相同字符串按文字骨架归簇并按自然数字升序（34/75B < 36/80B < 38/85B < 100/85B；商品A < 商品A1 < 商品A2 < 商品A10；A款 2号 < A款 10号）；
4. 相同商品不同个/件数留在同一商品等级内按数值从小到大排（1件 < 2件 < 3件 < 10件，1个 < 2个 < 12个，绝不把 2件 拆到其他商品 1件 后面），且绝不误伤 36码/80B/34/75B/500ml/160cm/70×140cm/5双装；
5. 真实拼多多面单结构模拟（3 单清场聚拢紧挨在一起，空/— 无商品单沉底）；
6. 声明式规则文件 rules/00_sku_cluster_default.json 位列第 1 项、MainWindow 规则下拉第 1 项默认激活、旧配置平滑升级及与「按快递分组」开关协同。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["JUHE_MUTE_BEEP"] = "1"

from PySide6.QtWidgets import QApplication

from src import main_window as compat_main_window
from src.config import DEFAULT_SORT_RULE_ID, load_default_sort_rule
from src.models import ProductItem, WaybillRecord
from src.printer_manager import VirtualPrinterStatus
from src.rule_engine import load_rules_from_dir
from src.sorting import (
    DEFAULT_SKU_CLUSTER_RULE_ID,
    DEFAULT_SKU_CLUSTER_RULE_NAME,
    DEFAULT_SKU_CLUSTER_STRATEGY,
    extract_and_strip_quantity,
    sort_records_sku_cluster,
)
from src.ui.main_window import MainWindow
from src.ui.theme import apply_app_theme

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RULES_DIR = PROJECT_ROOT / "rules"


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        apply_app_theme(app)
    return app


def _rec(
    orig: int,
    product_info: str = "",
    *,
    carrier: str = "圆通",
    province: str = "浙江省",
    three_seg: str = "571-A01",
    tracking_no: str = "",
    sku: str = "",
    items: list[ProductItem] | None = None,
) -> WaybillRecord:
    return WaybillRecord(
        orig_order=orig,
        seq=orig,
        page_index=orig,
        page_id=f"pg_skusort000000_{orig:04d}",
        carrier=carrier,
        province=province,
        city="杭州市",
        three_seg_code=three_seg,
        tracking_no=tracking_no or f"YT90000000{orig:04d}",
        product_info=product_info,
        sku=sku,
        items=items or [],
    )


class TestSkuClusterSortAlgorithm(unittest.TestCase):
    def test_01_quantity_extraction_protects_sizes_and_dimensions(self) -> None:
        # 正常件/个数剥离
        text1, q1 = extract_and_strip_quantity("清场聚拢内衣 黑色 36/80B 【10件】")
        self.assertEqual(text1, "清场聚拢内衣 黑色 36/80B")
        self.assertEqual(q1, [10.0])

        text2, q2 = extract_and_strip_quantity("纯棉浴巾 70×140cm ×2条")
        self.assertEqual(text2, "纯棉浴巾 70×140cm")
        self.assertEqual(q2, [2.0])

        text3, q3 = extract_and_strip_quantity("防臭船袜 浅灰5双装 ３盒")
        self.assertEqual(text3, "防臭船袜 浅灰5双装")
        self.assertEqual(q3, [3.0])

        # 尺码/容量/规格数字绝对不被误拆为数量
        for sample in (
            "运动鞋 白色 36码",
            "聚拢文胸 80B",
            "聚拢文胸 34/75B",
            "保温杯 500ml",
            "长袖卫衣 160cm",
        ):
            cleaned, qtys = extract_and_strip_quantity(sample)
            self.assertEqual(cleaned, sample)
            self.assertEqual(qtys, [])

    def test_02_identical_strings_grouped_regardless_of_carrier_province_or_qty(self) -> None:
        recs = [
            _rec(1, "纯棉短袖T恤 白色 L 【1件】", carrier="顺丰", province="广东省", three_seg="755-A01"),
            _rec(2, "防晒冰丝袖套 黑色 【1件】", carrier="中通", province="上海市", three_seg="021-B02"),
            _rec(3, "纯棉短袖T恤 白色 L 【3件】", carrier="圆通", province="北京市", three_seg="010-C03"),
            _rec(4, "纯棉短袖T恤 白色 L 【2件】", carrier="极兔", province="四川省", three_seg="028-D04"),
            _rec(5, "纯棉短袖T恤 白色 L 【10件】", carrier="申通", province="福建省", three_seg="592-E05"),
        ]
        out = sort_records_sku_cluster(recs)
        # 4 单纯棉短袖T恤严格排在一起（按 1 < 2 < 3 < 10 件递增），绝不被防晒冰丝袖套插队或按单/多件拆散！
        self.assertEqual([r.orig_order for r in out], [1, 4, 3, 5, 2])

    def test_03_same_prefix_short_before_long_and_multi_item_combo(self) -> None:
        recs = [
            _rec(1, "清场聚拢内衣 黑色 【1件】"),
            _rec(2, "清场聚拢内衣 肤色 加厚款 【1件】"),
            _rec(
                3,
                "清场聚拢内衣 肤色 ×1件; 配套内裤 ×1条",
                items=[
                    ProductItem(name="清场聚拢内衣 肤色", quantity=1, unit="件"),
                    ProductItem(name="配套内裤", quantity=1, unit="条"),
                ],
            ),
            _rec(4, "清场聚拢内衣 【1件】"),
            _rec(5, "清场聚拢内衣 肤色 【1件】"),
        ]
        out = sort_records_sku_cluster(recs)
        # 严格先短后长：清场聚拢内衣 < 清场聚拢内衣 肤色 < 清场聚拢内衣 肤色 + 配套内裤 < 清场聚拢内衣 肤色 加厚款 < 清场聚拢内衣 黑色
        self.assertEqual([r.orig_order for r in out], [4, 5, 3, 2, 1])

    def test_04_embedded_digits_clustered_and_naturally_sorted(self) -> None:
        recs = [
            _rec(1, "清场聚拢内衣 黑色 100/85B 【1件】"),
            _rec(2, "清场聚拢内衣 黑色 36/80B 【1件】"),
            _rec(3, "其他无关商品 【1件】"),
            _rec(4, "清场聚拢内衣 黑色 34/75B 【1件】"),
            _rec(5, "清场聚拢内衣 黑色 38/85B 【1件】"),
            _rec(6, "商品A10 【1件】"),
            _rec(7, "商品A2 【1件】"),
            _rec(8, "商品A 【1件】"),
            _rec(9, "商品A1 【1件】"),
            _rec(10, "A款 10号 【1件】"),
            _rec(11, "A款 2号 【1件】"),
        ]
        out = sort_records_sku_cluster(recs)
        ids = [r.orig_order for r in out]

        # 1. A款 2号 < A款 10号 且紧邻
        idx_a2, idx_a10 = ids.index(11), ids.index(10)
        self.assertEqual(idx_a10 - idx_a2, 1)

        # 2. 商品A < 商品A1 < 商品A2 < 商品A10 且 4 个严格连续
        pos_s = [ids.index(i) for i in (8, 9, 7, 6)]
        self.assertEqual(pos_s, list(range(pos_s[0], pos_s[0] + 4)))

        # 3. 34/75B < 36/80B < 38/85B < 100/85B 且 4 个严格连续不被其他商品插队
        pos_b = [ids.index(i) for i in (4, 2, 5, 1)]
        self.assertEqual(pos_b, list(range(pos_b[0], pos_b[0] + 4)))

    def test_05_quantity_numeric_ascending_across_ge_and_jian(self) -> None:
        recs = [
            _rec(1, "数据线 Type-C 12个"),
            _rec(2, "数据线 Type-C 2个"),
            _rec(3, "数据线 Type-C 1个"),
            _rec(4, "数据线 Type-C (5个)"),
            _rec(5, "纯棉袜 10件"),
            _rec(6, "纯棉袜 2件"),
            _rec(7, "纯棉袜 1件"),
            _rec(8, "纯棉袜 3件"),
        ]
        out = sort_records_sku_cluster(recs)
        ids = [r.orig_order for r in out]
        # 同款数据线按 1 < 2 < 5 < 12 紧邻
        pos_cable = [ids.index(i) for i in (3, 2, 4, 1)]
        self.assertEqual(pos_cable, list(range(pos_cable[0], pos_cable[0] + 4)))
        # 同款纯棉袜按 1 < 2 < 3 < 10 紧邻
        pos_sock = [ids.index(i) for i in (7, 6, 8, 5)]
        self.assertEqual(pos_sock, list(range(pos_sock[0], pos_sock[0] + 4)))

    def test_06_pdd_real_structure_simulation_and_empty_products_sink_to_bottom(self) -> None:
        recs = [
            _rec(1, "—", carrier="中通", province="广东省"),
            _rec(
                2,
                items=[ProductItem(name="清场聚拢无痕内衣 黑色 36/80B", quantity=2, unit="件")],
                carrier="圆通",
                province="浙江省",
            ),
            _rec(3, "", carrier="顺丰", province="上海市"),
            _rec(
                4,
                items=[ProductItem(name="清场聚拢无痕内衣 黑色 34/75B", quantity=1, unit="件")],
                carrier="中通",
                province="四川省",
            ),
            _rec(
                5,
                items=[ProductItem(name="高弹运动短裤 灰色 XL", quantity=1, unit="条")],
                carrier="圆通",
                province="江苏省",
            ),
            _rec(
                6,
                items=[ProductItem(name="清场聚拢无痕内衣 黑色 36/80B", quantity=1, unit="件")],
                carrier="韵达",
                province="北京市",
            ),
        ]
        out = sort_records_sku_cluster(recs)
        ids = [r.orig_order for r in out]

        # 3 单清场聚拢紧挨在一起：34/75B(1件) -> 36/80B(1件) -> 36/80B(2件)
        pos_bra = [ids.index(i) for i in (4, 6, 2)]
        self.assertEqual(pos_bra, list(range(pos_bra[0], pos_bra[0] + 3)))

        # 空商品与「—」全部沉底排在最后 2 位
        self.assertEqual(set(ids[-2:]), {1, 3})


class TestDefaultSortRuleRegistrationAndUI(unittest.TestCase):
    def setUp(self) -> None:
        self.app = _get_qapp()
        self._tmp = tempfile.TemporaryDirectory(prefix="shundan_sort_ui_")
        self.base_dir = Path(self._tmp.name) / "appdata"
        (self.base_dir / "rules").mkdir(parents=True, exist_ok=True)
        for p in RULES_DIR.glob("*.json"):
            shutil.copy2(p, self.base_dir / "rules" / p.name)
        mock_st = VirtualPrinterStatus(
            installed=True,
            driver_ok=True,
            keep_printed_jobs=False,
            port_name="ShunDan_TCP_19000",
            spool_dir=self.base_dir / "spool",
            state="tcp_ready",
            tcp_host="127.0.0.1",
            tcp_port=19000,
            detail="就绪",
        )
        self._patches = [
            mock.patch.object(compat_main_window, "get_virtual_printer_status", return_value=mock_st),
            mock.patch.object(compat_main_window, "list_printers", return_value=["Thermal_Mock"]),
            mock.patch.object(compat_main_window.SpoolHarvester, "poll_once", return_value=[]),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_01_declarative_rule_is_first_in_rules_dir(self) -> None:
        rules, errors = load_rules_from_dir(RULES_DIR, allow_python_plugins=False)
        self.assertEqual(errors, [])
        self.assertGreaterEqual(len(rules), 4)
        self.assertEqual(rules[0].source_path.name, "00_sku_cluster_default.json")
        self.assertEqual(rules[0].name, DEFAULT_SKU_CLUSTER_RULE_NAME)
        self.assertEqual(rules[0].strategy, DEFAULT_SKU_CLUSTER_STRATEGY)

        recs = [_rec(1, "商品A 【10件】"), _rec(2, "商品A 【2件】"), _rec(3, "商品A 【1件】")]
        sorted_recs = rules[0].apply(recs)
        self.assertEqual([r.orig_order for r in sorted_recs], [3, 2, 1])

    def test_02_mainwindow_first_default_rule_smooth_upgrade_and_carrier_grouping(self) -> None:
        # 模拟老版本 settings.json（不含 default_sort_rule 字段）-> 自动平滑升级为第一默认规则
        settings_path = self.base_dir / "config" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text('{"tcp_host": "127.0.0.1", "tcp_port": 19000}\n', encoding="utf-8")
        self.assertEqual(load_default_sort_rule(settings_path), DEFAULT_SORT_RULE_ID)

        win = MainWindow(
            base_dir=self.base_dir,
            enable_tray=False,
            enable_harvester=False,
            auto_check_devices=False,
        )
        try:
            # 规则下拉框第 1 项即「同款SKU邻近优先（默认）」，且默认处于选中状态
            self.assertEqual(win.cb_rules.itemText(0), DEFAULT_SKU_CLUSTER_RULE_NAME)
            self.assertEqual(win.cb_rules.currentIndex(), 0)
            self.assertEqual(win.default_sort_rule, DEFAULT_SKU_CLUSTER_RULE_ID)
            # 规则下拉框无重复条目
            names = [win.cb_rules.itemText(i) for i in range(win.cb_rules.count())]
            self.assertEqual(sum(1 for n in names if DEFAULT_SKU_CLUSTER_RULE_NAME in n), 1)

            recs = [
                _rec(1, "清场聚拢内衣 黑色 36/80B 【2件】", carrier="顺丰"),
                _rec(2, "纯棉T恤 白色 【1件】", carrier="圆通"),
                _rec(3, "清场聚拢内衣 黑色 34/75B 【1件】", carrier="圆通"),
                _rec(4, "清场聚拢内衣 黑色 36/80B 【1件】", carrier="顺丰"),
                _rec(5, "", carrier="圆通"),
            ]
            win.table_model.set_records(recs)
            self.app.processEvents()

            # 1. 关闭「按快递分组」：全表直接按第一默认规则排序（快递不打散同款商品，空商品沉底）
            win.apply_default_sort_rule(show_toast=False)
            self.app.processEvents()
            vis_free = [win.table_model.get_record(pid).orig_order for pid in win.proxy_model.visible_page_ids()]
            self.assertEqual(vis_free, [3, 4, 1, 2, 5])

            # 2. 开启「按快递分组」：按快递分组，且每组内部严格保持第一默认规则顺序
            win.btn_group_carrier.setChecked(True)
            self.app.processEvents()
            vis_grouped = [win.table_model.get_record(pid).orig_order for pid in win.proxy_model.visible_page_ids()]
            # 圆通组内：[3(清场34/75B), 2(纯棉T恤), 5(空沉底)]；顺丰组内：[4(清场36/80B 1件), 1(清场36/80B 2件)]
            self.assertEqual(vis_grouped, [3, 2, 5, 4, 1])

            # 3. 通过下拉框切换其他规则并持久化 -> 重启恢复，再切回第 1 项默认规则
            win._on_quick_sort_activated(1)
            self.app.processEvents()
            saved = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertNotEqual(saved["default_sort_rule"], DEFAULT_SKU_CLUSTER_RULE_ID)

            win._on_quick_sort_activated(0)
            self.app.processEvents()
            saved2 = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(saved2["default_sort_rule"], DEFAULT_SKU_CLUSTER_RULE_ID)
        finally:
            win.force_quit()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
