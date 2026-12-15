"""Milestone 5 单元测试：单文件资源路径解析与首次运行外部配置自愈（绝不覆盖用户已有文件）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.paths import (
    DEFAULT_EXTERNAL_FILES,
    ensure_default_external_files,
    get_resource_path,
)


class TestMilestone5ResourceSelfHealing(unittest.TestCase):
    def test_ensure_default_external_files_populates_blank_dir_and_never_overwrites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "fresh_isolated"
            root.mkdir(parents=True, exist_ok=True)

            copied_first = ensure_default_external_files(root)
            self.assertEqual(len(copied_first), len(DEFAULT_EXTERNAL_FILES))
            for rel in DEFAULT_EXTERNAL_FILES:
                target = root / rel
                self.assertTrue(target.is_file(), f"缺少自愈释放文件: {rel}")
                self.assertGreater(target.stat().st_size, 0)

            # 模拟用户自定义修改，再次调用必须绝不覆盖
            custom_readme = root / "rules" / "README.md"
            custom_carriers = root / "carriers.json"
            sentinel = "\n# USER_CUSTOM_SENTINEL_DO_NOT_OVERWRITE\n"
            custom_readme.write_text(
                custom_readme.read_text(encoding="utf-8") + sentinel,
                encoding="utf-8",
            )
            custom_carriers.write_text('{"version": 99, "carriers": []}', encoding="utf-8")

            copied_second = ensure_default_external_files(root)
            self.assertEqual(copied_second, [])
            self.assertIn(sentinel, custom_readme.read_text(encoding="utf-8"))
            self.assertEqual(
                custom_carriers.read_text(encoding="utf-8"),
                '{"version": 99, "carriers": []}',
            )

    def test_bundled_assets_and_svg_icons_resolvable(self) -> None:
        for rel in (
            "assets/shundan_icon.png",
            "assets/shundan_icon.ico",
            "assets/icons/check_white.svg",
            "assets/icons/chevron_down.svg",
            "assets/icons/spin_up.svg",
            "assets/icons/spin_down.svg",
        ):
            p = get_resource_path(rel)
            self.assertTrue(p.is_file(), f"资源路径未解析到实体文件: {rel} -> {p}")


if __name__ == "__main__":
    unittest.main()
