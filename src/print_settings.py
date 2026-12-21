"""按打印机保存的打印设置（纸张、方向、缩放、偏移、份数、GDI 兼容模式、DPI）与全局 OCR 开关。"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

MM_PER_INCH = 25.4
DIPS_PER_INCH = 96.0


def mm_to_dips(mm: float) -> float:
    return float(mm) * DIPS_PER_INCH / MM_PER_INCH


def mm_to_microns(mm: float) -> int:
    return int(round(float(mm) * 1000.0))


PAPER_PRESETS: list[tuple[str, str, float, float]] = [
    ("original", "按原页尺寸", 0.0, 0.0),
    ("76x130", "76 × 130 mm", 76.0, 130.0),
    ("100x150", "100 × 150 mm", 100.0, 150.0),
    ("100x180", "100 × 180 mm", 100.0, 180.0),
    ("custom", "自定义 (mm)", 76.0, 130.0),
]

PAPER_PRESET_MAP = {key: (label, w, h) for key, label, w, h in PAPER_PRESETS}


@dataclass
class PrinterPrintSettings:
    """单台目标打印机的打印参数。"""

    paper_preset: str = "original"  # original | 76x130 | 100x150 | 100x180 | custom
    width_mm: float = 76.0
    height_mm: float = 130.0
    orientation: str = "portrait"  # portrait | landscape
    scale_mode: str = "actual"  # actual | fit
    offset_x_mm: float = 0.0
    offset_y_mm: float = 0.0
    copies: int = 1
    compat_gdi: bool = False  # 兼容模式：WPF 渲染位图 + GDI 通道打印
    dpi: int = 203  # GDI 渲染 DPI（默认 203，可选 300）
    gdi_auto_enabled_reason: str = ""  # 若因 XPS 0x80520205 等兼容问题自动记住 GDI 通道，记录原因

    def effective_paper_mm(self) -> tuple[float, float] | None:
        """返回生效纸张尺寸 (width_mm, height_mm)；按原页尺寸时返回 None。"""
        if self.paper_preset == "original":
            return None
        if self.paper_preset in PAPER_PRESET_MAP and self.paper_preset != "custom":
            _, w, h = PAPER_PRESET_MAP[self.paper_preset]
            return (w, h)
        if self.width_mm > 10.0 and self.height_mm > 10.0:
            return (float(self.width_mm), float(self.height_mm))
        return None

    def calibration_paper_mm(self) -> tuple[float, float]:
        eff = self.effective_paper_mm()
        if eff is not None:
            return eff
        if self.width_mm > 10.0 and self.height_mm > 10.0:
            return (float(self.width_mm), float(self.height_mm))
        return (76.0, 130.0)

    def summary_text(self) -> str:
        eff = self.effective_paper_mm()
        paper = f"{eff[0]:g}×{eff[1]:g}mm" if eff else "原尺寸"
        ori = "横向" if self.orientation == "landscape" else "纵向"
        sc = "适应纸张" if self.scale_mode == "fit" else "原尺寸"
        if self.compat_gdi:
            mode = f"GDI自动({self.dpi}DPI)" if self.gdi_auto_enabled_reason else f"GDI({self.dpi}DPI)"
        else:
            mode = "XPS"
        parts = [paper, ori, sc, f"{self.copies}份", mode]
        if abs(self.offset_x_mm) > 0.01 or abs(self.offset_y_mm) > 0.01:
            parts.append(f"偏移({self.offset_x_mm:+g},{self.offset_y_mm:+g}mm)")
        return " · ".join(parts)

    @classmethod
    def from_dict(cls, data: dict) -> "PrinterPrintSettings":
        return cls(
            paper_preset=str(data.get("paper_preset", "original") or "original"),
            width_mm=float(data.get("width_mm", 76.0) or 76.0),
            height_mm=float(data.get("height_mm", 130.0) or 130.0),
            orientation="landscape" if data.get("orientation") == "landscape" else "portrait",
            scale_mode="fit" if data.get("scale_mode") == "fit" else "actual",
            offset_x_mm=float(data.get("offset_x_mm", 0.0) or 0.0),
            offset_y_mm=float(data.get("offset_y_mm", 0.0) or 0.0),
            copies=max(1, min(99, int(data.get("copies", 1) or 1))),
            compat_gdi=bool(data.get("compat_gdi", False)),
            dpi=max(72, min(1200, int(data.get("dpi", 203) or 203))),
            gdi_auto_enabled_reason=str(data.get("gdi_auto_enabled_reason", "") or ""),
        )


class PrintSettingsStore:
    """持久化每台打印机的打印设置及全局应用选项（如图片页 OCR 开关）。"""

    def __init__(self, config_path: str | Path):
        self.config_path = Path(config_path)
        self._printers: dict[str, PrinterPrintSettings] = {}
        self.ocr_enabled: bool = True  # 默认仅在无文字层时启用（若安装了 rapidocr）
        self.load()

    def load(self) -> None:
        if not self.config_path.is_file():
            return
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.ocr_enabled = bool(raw.get("ocr_enabled", True))
                printers_map = raw.get("printers", {})
                if isinstance(printers_map, dict):
                    for pname, cfg in printers_map.items():
                        if isinstance(cfg, dict):
                            self._printers[str(pname)] = PrinterPrintSettings.from_dict(cfg)
        except (OSError, ValueError, TypeError):
            pass

    def save(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "ocr_enabled": bool(self.ocr_enabled),
            "printers": {k: asdict(v) for k, v in self._printers.items()},
        }
        self.config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def get(self, printer_name: str) -> PrinterPrintSettings:
        key = (printer_name or "").strip()
        if key in self._printers:
            return PrinterPrintSettings.from_dict(asdict(self._printers[key]))
        if "QR-368BT" in key.upper() or key == "安全试用 · 仅预览":
            return PrinterPrintSettings(paper_preset="76x130")
        return PrinterPrintSettings()

    def set(self, printer_name: str, settings: PrinterPrintSettings) -> None:
        key = (printer_name or "").strip()
        if key:
            self._printers[key] = PrinterPrintSettings.from_dict(asdict(settings))
            self.save()

    def remember_gdi_preferred(self, printer_name: str, *, reason: str = "") -> PrinterPrintSettings:
        """为指定打印机记住自动优先走 GDI 兼容通道（如遇 XPS 0x80520205 后回退成功），避免每次白撞 XPS 失败。"""
        key = (printer_name or "").strip()
        cfg = self.get(key)
        cfg.compat_gdi = True
        cfg.gdi_auto_enabled_reason = (reason or "XPS 失败自动回退 GDI").strip()[:160]
        if key:
            self.set(key, cfg)
        return cfg
