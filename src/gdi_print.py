"""GDI 兜底打印通道：用 WPF 按目标 DPI（默认 203/300）把 XPS 逐页渲染为位图，再用 Win32 GDI 打印。"""

from __future__ import annotations

from . import runtime

import base64
import ctypes
import io
import json
import os
import shutil
import subprocess
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageChops

from .print_settings import PrinterPrintSettings

_WPF_BATCH_RENDER_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$req = ConvertFrom-Json -InputObject ([Console]::In.ReadToEnd())
Add-Type -AssemblyName PresentationCore, PresentationFramework, WindowsBase, ReachFramework
$dpi = [double]$req.dpi
if ($dpi -lt 72.0) { $dpi = 203.0 }
$scale = $dpi / 96.0
$msIn = [IO.MemoryStream]::new([Convert]::FromBase64String($req.bytes))
$pkg = [IO.Packaging.Package]::Open($msIn, [IO.FileMode]::Open, [IO.FileAccess]::Read)
$uri = [uri]("memorystream://shundan/" + [Guid]::NewGuid().ToString() + ".xps")
[IO.Packaging.PackageStore]::AddPackage($uri, $pkg)
$doc = [Windows.Xps.Packaging.XpsDocument]::new($pkg, [IO.Packaging.CompressionOption]::NotCompressed, $uri.AbsoluteUri)
try {
    $paginator = $doc.GetFixedDocumentSequence().DocumentPaginator
    $paginator.ComputePageCount()
    $count = $paginator.PageCount
    $files = @()
    for ($i = 0; $i -lt $count; $i++) {
        $page = $paginator.GetPage($i)
        $w = [double]$page.Size.Width
        $h = [double]$page.Size.Height
        if ($w -le 0) { $w = 287.24 }
        if ($h -le 0) { $h = 491.34 }
        $pw = [int][Math]::Max(1, [Math]::Ceiling($w * $scale))
        $ph = [int][Math]::Max(1, [Math]::Ceiling($h * $scale))

        $view = [Windows.Rect]::new(0, 0, $w, $h)
        $brush = [Windows.Media.VisualBrush]::new($page.Visual)
        $brush.ViewboxUnits = [Windows.Media.BrushMappingMode]::Absolute
        $brush.Viewbox = $view
        $brush.Stretch = [Windows.Media.Stretch]::Fill

        $visual = [Windows.Media.DrawingVisual]::new()
        $ctx = $visual.RenderOpen()
        try {
            $ctx.DrawRectangle([Windows.Media.Brushes]::White, $null, $view)
            $ctx.DrawRectangle($brush, $null, $view)
        } finally {
            $ctx.Close()
        }

        $bmp = [Windows.Media.Imaging.RenderTargetBitmap]::new(
            $pw, $ph, $dpi, $dpi, [Windows.Media.PixelFormats]::Pbgra32
        )
        $bmp.Render($visual)
        $enc = [Windows.Media.Imaging.PngBitmapEncoder]::new()
        $enc.Frames.Add([Windows.Media.Imaging.BitmapFrame]::Create($bmp))
        $fs = [IO.MemoryStream]::new()
        $enc.Save($fs)
        $files += [Convert]::ToBase64String($fs.ToArray())
        $fs.Dispose()
    }
    @{ ok = $true; count = $count; files = $files } | ConvertTo-Json -Compress
} finally {
    $doc.Close()
}
"""

_ENCODED_BATCH_CMD = base64.b64encode(_WPF_BATCH_RENDER_SCRIPT.encode("utf-16-le")).decode("ascii")

# Win32 GDI 常量与结构体
DM_ORIENTATION = 0x00000001
DM_PAPERSIZE = 0x00000002
DM_PAPERLENGTH = 0x00000004
DM_PAPERWIDTH = 0x00000008
DM_COPIES = 0x00000100
DMORIENT_PORTRAIT = 1
DMORIENT_LANDSCAPE = 2
DMPAPER_USER = 256
DM_OUT_BUFFER = 2
DM_IN_BUFFER = 8

HORZRES = 8
VERTRES = 10
LOGPIXELSX = 88
LOGPIXELSY = 90
PHYSICALWIDTH = 110
PHYSICALHEIGHT = 111
PHYSICALOFFSETX = 112
PHYSICALOFFSETY = 113
DIB_RGB_COLORS = 0
SRCCOPY = 0x00CC0020
BI_RGB = 0
COLORONCOLOR = 3
HALFTONE = 4
ERROR_DISK_FULL = 112

_WIN32_ERROR_HINTS: dict[int, str] = {
    5: "拒绝访问(ERROR_ACCESS_DENIED)",
    6: "无效句柄(ERROR_INVALID_HANDLE)",
    8: "内存不足(ERROR_NOT_ENOUGH_MEMORY)",
    63: "打印作业已取消(ERROR_PRINT_CANCELLED)",
    87: "参数无效(ERROR_INVALID_PARAMETER)",
    112: "系统假脱机盘空间不足(ERROR_DISK_FULL)",
}


def _format_win32_error(err: int) -> str:
    code = int(err or 0)
    hint = _WIN32_ERROR_HINTS.get(code, "")
    return f"Win32={code} {hint}".strip() if code else "Win32=0"


class DOCINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_int),
        ("lpszDocName", wintypes.LPCWSTR),
        ("lpszOutput", wintypes.LPCWSTR),
        ("lpszDatatype", wintypes.LPCWSTR),
        ("fwType", wintypes.DWORD),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class RGBQUAD(ctypes.Structure):
    _fields_ = [
        ("rgbBlue", ctypes.c_ubyte),
        ("rgbGreen", ctypes.c_ubyte),
        ("rgbRed", ctypes.c_ubyte),
        ("rgbReserved", ctypes.c_ubyte),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", RGBQUAD * 1),
    ]

    @property
    def biSize(self) -> int:
        return int(self.bmiHeader.biSize)

    @property
    def biWidth(self) -> int:
        return int(self.bmiHeader.biWidth)

    @property
    def biHeight(self) -> int:
        return int(self.bmiHeader.biHeight)

    @property
    def biPlanes(self) -> int:
        return int(self.bmiHeader.biPlanes)

    @property
    def biBitCount(self) -> int:
        return int(self.bmiHeader.biBitCount)

    @property
    def biCompression(self) -> int:
        return int(self.bmiHeader.biCompression)

    @property
    def biSizeImage(self) -> int:
        return int(self.bmiHeader.biSizeImage)


class BITMAPINFO_GRAY256(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", RGBQUAD * 256),
    ]

    @property
    def biWidth(self) -> int:
        return int(self.bmiHeader.biWidth)

    @property
    def biHeight(self) -> int:
        return int(self.bmiHeader.biHeight)

    @property
    def biBitCount(self) -> int:
        return int(self.bmiHeader.biBitCount)


class DEVMODEW_PARTIAL(ctypes.Structure):
    """用于修改 dmFields/dmOrientation/dmPaperSize/dmPaperLength/dmPaperWidth/dmCopies 的头部结构。"""

    _fields_ = [
        ("dmDeviceName", ctypes.c_wchar * 32),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("dmOrientation", ctypes.c_short),
        ("dmPaperSize", ctypes.c_short),
        ("dmPaperLength", ctypes.c_short),
        ("dmPaperWidth", ctypes.c_short),
        ("dmScale", ctypes.c_short),
        ("dmCopies", ctypes.c_short),
    ]


def render_xps_pages_to_bitmaps(
    xps_bytes: bytes,
    out_dir: Path,
    *,
    dpi: int = 203,
    timeout_sec: int = 60,
) -> list[Path]:
    """调用 Windows WPF 将 XPS 的所有页面按指定 DPI 渲染为 PNG 文件列表。"""
    from io import BytesIO
    ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / r"System32\WindowsPowerShell\v1.0\powershell.exe"
    payload = json.dumps(
        {"bytes": base64.b64encode(xps_bytes).decode(), "dpi": int(dpi)},
        ensure_ascii=False,
    ).encode("utf-8")

    completed = subprocess.run(
        [str(ps), "-NoProfile", "-NonInteractive", "-STA", "-EncodedCommand", _ENCODED_BATCH_CMD],
        input=payload,
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=timeout_sec,
    )
    for line in completed.stdout.splitlines():
        try:
            obj = json.loads(line.decode("utf-8", errors="ignore"))
            if obj.get("ok"):
                files = obj.get("files") or []
                if isinstance(files, str):
                    files = [files]
                return [BytesIO(base64.b64decode(p, validate=True)) for p in files]
        except Exception:
            continue
    stderr = completed.stderr.decode("utf-8", errors="ignore").strip()
    raise RuntimeError(f"WPF 位图渲染失败: {stderr or '未返回有效页面'}")


def _pil_to_dib_24bpp(img: Image.Image) -> tuple[BITMAPINFO, bytes]:
    """将 PIL 图像转为 Win32 StretchDIBits/CreateDIBSection 所需的 24-bit BGR bottom-up 4 字节对齐 DIB。"""
    rgb = img.convert("RGB")
    w, h = rgb.size
    # 转为 BGR 并逐行 4 字节对齐，bottom-up（biHeight > 0）存储，确保方向绝不上下倒置
    r, g, b = rgb.split()
    bgr = Image.merge("RGB", (b, g, r))
    raw = bgr.tobytes()
    stride = w * 3
    pad = (4 - (stride % 4)) % 4
    pad_bytes = b"\x00" * pad

    rows: list[bytes] = []
    for y in range(h - 1, -1, -1):
        start = y * stride
        rows.append(raw[start : start + stride] + pad_bytes)
    dib_bytes = b"".join(rows)

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = h  # 正数表示 bottom-up
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 24
    bmi.bmiHeader.biCompression = BI_RGB
    bmi.bmiHeader.biSizeImage = len(dib_bytes)
    return bmi, dib_bytes


def _is_pure_grayscale(rgb: Image.Image) -> bool:
    """判断 RGB 图像是否严格满足 R==G==B（无彩色像素），可无损采用 8-bit 灰度调色板 DIB 节省 3 倍假脱机体积。"""
    if rgb.mode == "L":
        return True
    if rgb.mode != "RGB":
        rgb = rgb.convert("RGB")
    r, g, b = rgb.split()
    return (
        ImageChops.difference(r, g).getbbox() is None
        and ImageChops.difference(r, b).getbbox() is None
    )


def _pil_to_dib_8bpp_gray(img: Image.Image) -> tuple[BITMAPINFO_GRAY256, bytes]:
    """将纯灰度图像无损转为 8-bit 256 级灰度调色板 bottom-up 4 字节对齐 DIB。"""
    gray = img.convert("L")
    w, h = gray.size
    raw = gray.tobytes()
    pad = (4 - (w % 4)) % 4
    pad_bytes = b"\x00" * pad

    rows: list[bytes] = []
    for y in range(h - 1, -1, -1):
        start = y * w
        rows.append(raw[start : start + w] + pad_bytes)
    dib_bytes = b"".join(rows)

    bmi = BITMAPINFO_GRAY256()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = h  # 正数表示 bottom-up
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 8
    bmi.bmiHeader.biCompression = BI_RGB
    bmi.bmiHeader.biSizeImage = len(dib_bytes)
    bmi.bmiHeader.biClrUsed = 256
    bmi.bmiHeader.biClrImportant = 256
    for i in range(256):
        bmi.bmiColors[i].rgbBlue = i
        bmi.bmiColors[i].rgbGreen = i
        bmi.bmiColors[i].rgbRed = i
        bmi.bmiColors[i].rgbReserved = 0
    return bmi, dib_bytes


def clip_and_align_gdi_bitmap(
    img: Image.Image,
    dst_x: int,
    dst_y: int,
    dst_w: int,
    dst_h: int,
    *,
    dev_w: int,
    dev_h: int,
    trim_white_margins: bool = True,
) -> tuple[Image.Image, int, int, int, int]:
    """按打印机物理可打印视口 [0, 0, dev_w, dev_h] 精确裁剪并 1:1 对齐设备像素，剔除画布外空白区。

    解决拼多多/MXDC 生成 816×1056 DIP (Letter) 大画布但热敏纸仅 76×130mm (607×1039px) 时，
    未裁剪 1726×2233 位图导致单页 EMF 假脱机体积膨胀至 11.57MB（7页即达 81MB 触发 C: 盘 Win32=112 磁盘满）的问题，
    同时 1:1 对齐目标热敏 DPI 避免驱动拉伸模糊，且严格保持 X/Y 毫米偏移校准完全一致。
    """
    rgb = img.convert("RGB")
    src_w, src_h = rgb.size
    safe_dst_w = max(1, int(dst_w))
    safe_dst_h = max(1, int(dst_h))
    safe_dev_w = max(1, int(dev_w))
    safe_dev_h = max(1, int(dev_h))

    vis_x0 = max(0, int(dst_x))
    vis_y0 = max(0, int(dst_y))
    vis_x1 = min(safe_dev_w, int(dst_x) + safe_dst_w)
    vis_y1 = min(safe_dev_h, int(dst_y) + safe_dst_h)

    if vis_x1 <= vis_x0 or vis_y1 <= vis_y0:
        # 整页偏移在可打印区域外：返回 1×1 白点防止零尺寸参数报错
        return Image.new("RGB", (1, 1), (255, 255, 255)), 0, 0, 1, 1

    vis_w = vis_x1 - vis_x0
    vis_h = vis_y1 - vis_y0

    # 将设备可见矩形映射回源图坐标
    if vis_x0 == dst_x and vis_y0 == dst_y and vis_w == safe_dst_w and vis_h == safe_dst_h:
        sub = rgb
    else:
        sx0 = int(round((vis_x0 - dst_x) * (src_w / float(safe_dst_w))))
        sy0 = int(round((vis_y0 - dst_y) * (src_h / float(safe_dst_h))))
        sx1 = int(round((vis_x1 - dst_x) * (src_w / float(safe_dst_w))))
        sy1 = int(round((vis_y1 - dst_y) * (src_h / float(safe_dst_h))))
        sx0 = max(0, min(src_w - 1, sx0))
        sy0 = max(0, min(src_h - 1, sy0))
        sx1 = max(sx0 + 1, min(src_w, sx1))
        sy1 = max(sy0 + 1, min(src_h, sy1))
        sub = rgb.crop((sx0, sy0, sx1, sy1))

    # 若源裁剪尺寸与目标设备像素尺寸不一致，预先用 LANCZOS 重采样至 1:1 设备像素
    if sub.size != (vis_w, vis_h):
        sub = sub.resize((vis_w, vis_h), Image.Resampling.LANCZOS)

    draw_x, draw_y = vis_x0, vis_y0
    draw_w, draw_h = vis_w, vis_h

    if trim_white_margins and (draw_w > 1 or draw_h > 1):
        white_bg = Image.new("RGB", sub.size, (255, 255, 255))
        bbox = ImageChops.difference(sub, white_bg).getbbox()
        if bbox is None:
            # 纯白页：保持原锚点坐标 (draw_x, draw_y)，仅发送 1×1 白像素避免浪费假脱机空间
            return Image.new("RGB", (1, 1), (255, 255, 255)), draw_x, draw_y, 1, 1
        bx0, by0, bx1, by1 = bbox
        # 仅当裁剪可明显减小面积时才裁切，保留精确像素偏移
        if (bx1 - bx0) < draw_w or (by1 - by0) < draw_h:
            sub = sub.crop((bx0, by0, bx1, by1))
            draw_x += bx0
            draw_y += by0
            draw_w, draw_h = sub.size

    return sub, draw_x, draw_y, draw_w, draw_h


def _prepare_devmode(printer_name: str, settings: PrinterPrintSettings):
    ws = ctypes.WinDLL("winspool.drv", use_last_error=True)
    ws.OpenPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p]
    ws.OpenPrinterW.restype = wintypes.BOOL
    ws.ClosePrinter.argtypes = [wintypes.HANDLE]
    ws.ClosePrinter.restype = wintypes.BOOL
    ws.DocumentPropertiesW.argtypes = [
        wintypes.HWND,
        wintypes.HANDLE,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    ws.DocumentPropertiesW.restype = ctypes.c_long

    h = wintypes.HANDLE()
    if not ws.OpenPrinterW(printer_name, ctypes.byref(h), None):
        return None
    try:
        size = ws.DocumentPropertiesW(None, h, printer_name, None, None, 0)
        if size <= 0:
            return None
        buf = ctypes.create_string_buffer(size)
        if ws.DocumentPropertiesW(None, h, printer_name, buf, None, DM_OUT_BUFFER) < 0:
            return None

        dm = DEVMODEW_PARTIAL.from_buffer(buf)
        dm.dmFields |= DM_ORIENTATION
        dm.dmOrientation = DMORIENT_LANDSCAPE if settings.orientation == "landscape" else DMORIENT_PORTRAIT

        eff = settings.effective_paper_mm()
        if eff is not None:
            w_mm, h_mm = eff
            dm.dmFields |= DM_PAPERSIZE | DM_PAPERWIDTH | DM_PAPERLENGTH
            dm.dmPaperSize = DMPAPER_USER
            # DEVMODE 单位为 0.1 mm
            dm.dmPaperWidth = int(round(w_mm * 10.0))
            dm.dmPaperLength = int(round(h_mm * 10.0))

        # 合并驱动校验
        ws.DocumentPropertiesW(None, h, printer_name, buf, buf, DM_IN_BUFFER | DM_OUT_BUFFER)
        return buf
    finally:
        ws.ClosePrinter(h)


def compute_gdi_page_placement(
    src_w: int,
    src_h: int,
    *,
    dev_w: int,
    dev_h: int,
    dev_dpi_x: int,
    dev_dpi_y: int,
    phys_off_x: int,
    phys_off_y: int,
    settings: PrinterPrintSettings,
) -> tuple[int, int, int, int]:
    """计算 GDI StretchDIBits 目标区域 (dst_x, dst_y, dst_w, dst_h)。

    偏移、缩放与硬件不可打印边距补偿严格仅在此应用一次（上游 XPS 不再烘焙偏移与缩放）。
    """
    src_dpi = float(max(72, settings.dpi))
    user_off_x = int(round(settings.offset_x_mm * dev_dpi_x / 25.4))
    user_off_y = int(round(settings.offset_y_mm * dev_dpi_y / 25.4))
    safe_src_w = max(1, int(src_w))
    safe_src_h = max(1, int(src_h))
    safe_dev_w = max(1, int(dev_w))
    safe_dev_h = max(1, int(dev_h))

    if settings.scale_mode == "fit":
        scale = min(safe_dev_w / float(safe_src_w), safe_dev_h / float(safe_src_h))
        dst_w = max(1, int(round(safe_src_w * scale)))
        dst_h = max(1, int(round(safe_src_h * scale)))
        # 在可打印区域 HORZRES x VERTRES 内居中并叠加用户偏移
        dst_x = int(round((safe_dev_w - dst_w) / 2.0)) + user_off_x
        dst_y = int(round((safe_dev_h - dst_h) / 2.0)) + user_off_y
    else:
        # 原尺寸：将渲染 DPI 换算到设备 DPI，并扣除物理不可打印起始边距避免额外偏移
        dst_w = max(1, int(round(safe_src_w * (dev_dpi_x / src_dpi))))
        dst_h = max(1, int(round(safe_src_h * (dev_dpi_y / src_dpi))))
        dst_x = user_off_x - max(0, int(phys_off_x))
        dst_y = user_off_y - max(0, int(phys_off_y))

    return dst_x, dst_y, dst_w, dst_h


def _get_gdi32():
    """加载 gdi32.dll 并补全全部 64 位安全的 Win32 GDI ctypes 函数签名。"""
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    gdi32.CreateDCW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p]
    gdi32.CreateDCW.restype = wintypes.HDC
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.GetDeviceCaps.restype = ctypes.c_int
    gdi32.StartDocW.argtypes = [wintypes.HDC, ctypes.POINTER(DOCINFOW)]
    gdi32.StartDocW.restype = ctypes.c_int
    gdi32.EndDoc.argtypes = [wintypes.HDC]
    gdi32.EndDoc.restype = ctypes.c_int
    gdi32.AbortDoc.argtypes = [wintypes.HDC]
    gdi32.AbortDoc.restype = ctypes.c_int
    gdi32.StartPage.argtypes = [wintypes.HDC]
    gdi32.StartPage.restype = ctypes.c_int
    gdi32.EndPage.argtypes = [wintypes.HDC]
    gdi32.EndPage.restype = ctypes.c_int
    gdi32.SetStretchBltMode.argtypes = [wintypes.HDC, ctypes.c_int]
    gdi32.SetStretchBltMode.restype = ctypes.c_int
    gdi32.SetBrushOrgEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    gdi32.SetBrushOrgEx.restype = wintypes.BOOL
    gdi32.StretchDIBits.argtypes = [
        wintypes.HDC,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
        wintypes.DWORD,
    ]
    gdi32.StretchDIBits.restype = ctypes.c_int
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.c_void_p,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.BitBlt.argtypes = [
        wintypes.HDC,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HDC,
        ctypes.c_int, ctypes.c_int,
        wintypes.DWORD,
    ]
    gdi32.BitBlt.restype = wintypes.BOOL
    gdi32.StretchBlt.argtypes = [
        wintypes.HDC,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HDC,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.DWORD,
    ]
    gdi32.StretchBlt.restype = wintypes.BOOL
    return gdi32


def _blit_via_dib_section(
    gdi32,
    hdc,
    draw_x: int,
    draw_y: int,
    draw_w: int,
    draw_h: int,
    src_w: int,
    src_h: int,
    bmi,
    dib_bytes: bytes,
) -> tuple[bool, int, str]:
    """兼容兜底：用 CreateCompatibleDC + CreateDIBSection + BitBlt/StretchBlt 绘制，兼容禁用 StretchDIBits 的热敏驱动。"""
    memdc = None
    hbmp = None
    old_obj = None
    try:
        ctypes.set_last_error(0)
        memdc = gdi32.CreateCompatibleDC(hdc)
        if not memdc or not isinstance(memdc, int):
            return False, ctypes.get_last_error(), "CreateCompatibleDC 失败"
        ppv = ctypes.c_void_p(0)
        ctypes.set_last_error(0)
        hbmp = gdi32.CreateDIBSection(memdc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(ppv), None, 0)
        if not hbmp or not isinstance(hbmp, int) or not ppv.value:
            return False, ctypes.get_last_error(), "CreateDIBSection 失败"
        ctypes.memmove(ppv.value, dib_bytes, len(dib_bytes))
        old_obj = gdi32.SelectObject(memdc, hbmp)
        ctypes.set_last_error(0)
        if draw_w == src_w and draw_h == src_h:
            ok = gdi32.BitBlt(hdc, draw_x, draw_y, draw_w, draw_h, memdc, 0, 0, SRCCOPY)
            api_name = "BitBlt"
        else:
            ok = gdi32.StretchBlt(hdc, draw_x, draw_y, draw_w, draw_h, memdc, 0, 0, src_w, src_h, SRCCOPY)
            api_name = "StretchBlt"
        if not ok:
            return False, ctypes.get_last_error(), f"{api_name} 失败"
        return True, 0, api_name
    except Exception as exc:  # noqa: BLE001
        return False, ctypes.get_last_error(), f"DIBSection 兜底异常: {exc}"
    finally:
        if memdc and isinstance(memdc, int):
            if old_obj:
                try:
                    gdi32.SelectObject(memdc, old_obj)
                except Exception:
                    pass
            if hbmp and isinstance(hbmp, int):
                try:
                    gdi32.DeleteObject(hbmp)
                except Exception:
                    pass
            try:
                gdi32.DeleteDC(memdc)
            except Exception:
                pass


def print_bitmaps_via_qt_painter(
    image_paths: list[Path],
    printer_name: str,
    *,
    settings: PrinterPrintSettings | None = None,
    job_name: str = "顺单聚合打印台_QtGDI",
    output_file: str | None = None,
) -> dict:
    """第三级兜底通道：使用 Qt 原生 QPrinter + QPainter 将位图直接绘制到 Windows 打印机。"""
    start = time.monotonic()
    cfg = settings or PrinterPrintSettings()
    if not image_paths:
        return {"ok": False, "status": "失败", "job_id": None, "error": "没有可打印的位图页"}

    try:
        from PySide6.QtCore import QMarginsF, QRect, QSizeF
        from PySide6.QtGui import QGuiApplication, QImage, QPageLayout, QPageSize, QPainter
        from PySide6.QtPrintSupport import QPrinter
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "失败", "job_id": None, "error": f"Qt 打印模块不可用: {exc}"}

    if QGuiApplication.instance() is None:
        return {"ok": False, "status": "失败", "job_id": None, "error": "Qt GUI 上下文未初始化，无法使用 QPrinter 兜底"}

    try:
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setPrinterName(printer_name)
        printer.setDocName(job_name)
        if output_file:
            printer.setOutputFileName(output_file)
        printer.setResolution(max(72, int(cfg.dpi or 203)))
        printer.setFullPage(True)

        eff = cfg.effective_paper_mm()
        if eff is not None:
            w_mm, h_mm = eff
            page_size = QPageSize(QSizeF(float(w_mm), float(h_mm)), QPageSize.Unit.Millimeter)
            ori = (
                QPageLayout.Orientation.Landscape
                if cfg.orientation == "landscape"
                else QPageLayout.Orientation.Portrait
            )
            printer.setPageLayout(QPageLayout(page_size, ori, QMarginsF(0, 0, 0, 0), QPageLayout.Unit.Millimeter))
        elif cfg.orientation == "landscape":
            printer.setPageOrientation(QPageLayout.Orientation.Landscape)
        else:
            printer.setPageOrientation(QPageLayout.Orientation.Portrait)

        painter = QPainter()
        if not painter.begin(printer):
            return {"ok": False, "status": "失败", "job_id": None, "error": f"Qt QPainter.begin 失败（打印机：{printer_name}）"}

        printed_pages = 0
        try:
            dev_rect = printer.pageRect(QPrinter.Unit.DevicePixel)
            dev_w = max(1, int(round(dev_rect.width())))
            dev_h = max(1, int(round(dev_rect.height())))
            dev_dpi = max(72, int(printer.resolution() or cfg.dpi or 203))
            n_copies = max(1, int(cfg.copies or 1))
            first_page = True
            for _ in range(n_copies):
                for img_path in image_paths:
                    if not first_page:
                        if not printer.newPage():
                            return {
                                "ok": False,
                                "status": "失败",
                                "job_id": None, "unknown": True,
                                "error": f"Qt QPrinter.newPage 在第 {printed_pages + 1} 页失败",
                            }
                    first_page = False
                    with Image.open(img_path) as im:
                        src_w, src_h = im.size
                        dst_x, dst_y, dst_w, dst_h = compute_gdi_page_placement(
                            src_w,
                            src_h,
                            dev_w=dev_w,
                            dev_h=dev_h,
                            dev_dpi_x=dev_dpi,
                            dev_dpi_y=dev_dpi,
                            phys_off_x=0,
                            phys_off_y=0,
                            settings=cfg,
                        )
                        clipped, draw_x, draw_y, draw_w, draw_h = clip_and_align_gdi_bitmap(
                            im,
                            dst_x,
                            dst_y,
                            dst_w,
                            dst_h,
                            dev_w=dev_w,
                            dev_h=dev_h,
                        )
                        rgb = clipped.convert("RGB")
                        raw_bytes = rgb.tobytes("raw", "RGB")
                        qimg = QImage(
                            raw_bytes,
                            rgb.width,
                            rgb.height,
                            rgb.width * 3,
                            QImage.Format.Format_RGB888,
                        ).copy()
                    painter.drawImage(QRect(draw_x, draw_y, draw_w, draw_h), qimg)
                    printed_pages += 1
        finally:
            painter.end()

        elapsed_ms = round((time.monotonic() - start) * 1000.0, 1)
        return {
            "ok": True,
            "status": "已打印",
            "job_id": None,
            "channel": "GDI(Qt)",
            "render_backend": "QtQPainter",
            "pages_printed": printed_pages,
            "error": "",
            "elapsed_ms": elapsed_ms,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "unknown": True, "status": "失败", "job_id": None, "error": f"Qt QPrinter 兜底异常: {exc}"}


def _get_spool_free_mb() -> float | None:
    try:
        sys_root = os.environ.get("SystemRoot", r"C:\Windows")
        return shutil.disk_usage(sys_root).free / (1024.0 * 1024.0)
    except OSError:
        return None


def print_bitmaps_via_gdi(
    image_paths: list[Path],
    printer_name: str,
    *,
    settings: PrinterPrintSettings | None = None,
    job_name: str = "顺单聚合打印台_GDI",
    output_file: str | None = None,
    gdi32_lib=None,
    allow_qt_fallback: bool | None = None,
    qt_fallback_fn=None,
) -> dict:
    """用 Win32 GDI 按序打印位图列表（自动裁剪至设备视口、24-bit/无损8-bit bottom-up DIB、三级兼容兜底）。

    渲染策略：
    1. 按设备 HORZRES×VERTRES 精确裁剪并 1:1 重采样对齐设备像素、去除纯白外边距（将 Letter 大画布 11.57MB/页压降至 ~1.6MB/页）；
    2. 优先使用 SetStretchBltMode + StretchDIBits（64 位精确 ctypes 签名、标准 BITMAPINFO 4 字节行对齐 bottom-up DIB）；
    3. 若目标驱动对 StretchDIBits 返回 0（且非磁盘满），无缝降级至 CreateCompatibleDC + CreateDIBSection + BitBlt/StretchBlt；
    4. 若 Win32 GDI 仍被驱动拒绝，自动降级至 Qt 原生 QPrinter + QPainter 通道；
    5. 中途任何页失败或异常均调用 AbortDoc(hdc) 取消作业，绝不调用 EndDoc 吐出半张残缺面单，并完整记录 GetLastError()。
    """
    start = time.monotonic()
    cfg = settings or PrinterPrintSettings()
    if not image_paths:
        return {"ok": False, "status": "失败", "job_id": None, "error": "没有可打印的位图页"}

    use_qt_fallback = (gdi32_lib is None) if allow_qt_fallback is None else bool(allow_qt_fallback)
    gdi32 = gdi32_lib if gdi32_lib is not None else _get_gdi32()

    devmode_buf = _prepare_devmode(printer_name, cfg)
    ctypes.set_last_error(0)
    hdc = gdi32.CreateDCW("WINSPOOL", printer_name, None, devmode_buf)
    if not hdc:
        err = ctypes.get_last_error()
        err_msg = f"CreateDCW 失败 ({_format_win32_error(err)})"
        if use_qt_fallback:
            fb = qt_fallback_fn or print_bitmaps_via_qt_painter
            qt_res = fb(image_paths, printer_name, settings=cfg, job_name=job_name, output_file=output_file)
            if qt_res.get("ok"):
                return qt_res
            err_msg = f"{err_msg}; Qt兜底失败({qt_res.get('error', '')})"
        return {"ok": False, "status": "失败", "job_id": None, "error": err_msg}

    doc_started = False
    succeeded = False
    should_try_qt = False
    failure_result: dict | None = None
    render_backends_used: list[str] = []

    try:
        dev_w = max(1, gdi32.GetDeviceCaps(hdc, HORZRES))
        dev_h = max(1, gdi32.GetDeviceCaps(hdc, VERTRES))
        dev_dpi_x = max(72, gdi32.GetDeviceCaps(hdc, LOGPIXELSX))
        dev_dpi_y = max(72, gdi32.GetDeviceCaps(hdc, LOGPIXELSY))
        phys_off_x = max(0, gdi32.GetDeviceCaps(hdc, PHYSICALOFFSETX))
        phys_off_y = max(0, gdi32.GetDeviceCaps(hdc, PHYSICALOFFSETY))

        di = DOCINFOW()
        di.cbSize = ctypes.sizeof(DOCINFOW)
        di.lpszDocName = job_name
        di.lpszOutput = output_file
        di.lpszDatatype = None
        di.fwType = 0

        ctypes.set_last_error(0)
        job_id = gdi32.StartDocW(hdc, ctypes.byref(di))
        if job_id <= 0:
            err = ctypes.get_last_error()
            should_try_qt = err != ERROR_DISK_FULL
            failure_result = {
                "ok": False,
                "status": "失败",
                "job_id": None,
                "win32_error": int(err),
                "error": f"GDI StartDocW 失败 ({_format_win32_error(err)})",
            }
            return failure_result
        doc_started = True

        n_copies = max(1, int(cfg.copies or 1))
        total_pages = len(image_paths) * n_copies
        printed_pages = 0

        for _ in range(n_copies):
            for img_path in image_paths:
                page_no = printed_pages + 1
                with Image.open(img_path) as im:
                    src_w, src_h = im.size
                    dst_x, dst_y, dst_w, dst_h = compute_gdi_page_placement(
                        src_w,
                        src_h,
                        dev_w=dev_w,
                        dev_h=dev_h,
                        dev_dpi_x=dev_dpi_x,
                        dev_dpi_y=dev_dpi_y,
                        phys_off_x=phys_off_x,
                        phys_off_y=phys_off_y,
                        settings=cfg,
                    )
                    clipped_im, draw_x, draw_y, draw_w, draw_h = clip_and_align_gdi_bitmap(
                        im,
                        dst_x,
                        dst_y,
                        dst_w,
                        dst_h,
                        dev_w=dev_w,
                        dev_h=dev_h,
                    )
                    dib_w, dib_h = clipped_im.size
                    if _is_pure_grayscale(clipped_im):
                        bmi, dib = _pil_to_dib_8bpp_gray(clipped_im)
                    else:
                        bmi, dib = _pil_to_dib_24bpp(clipped_im)

                ctypes.set_last_error(0)
                if gdi32.StartPage(hdc) <= 0:
                    err = ctypes.get_last_error()
                    should_try_qt = err != ERROR_DISK_FULL
                    failure_result = {
                        "ok": False,
                        "status": "失败",
                        "job_id": job_id,
                        "win32_error": int(err),
                        "error": f"GDI StartPage 在第 {page_no}/{total_pages} 页失败 ({_format_win32_error(err)})",
                    }
                    return failure_result

                # 显式设置高质量缩放模式（HALFTONE 失败则降级 COLORONCOLOR）
                try:
                    if gdi32.SetStretchBltMode(hdc, HALFTONE):
                        gdi32.SetBrushOrgEx(hdc, 0, 0, None)
                    else:
                        gdi32.SetStretchBltMode(hdc, COLORONCOLOR)
                except Exception:
                    pass

                dib_buf = ctypes.create_string_buffer(dib, len(dib))
                ctypes.set_last_error(0)
                ret = gdi32.StretchDIBits(
                    hdc,
                    draw_x,
                    draw_y,
                    draw_w,
                    draw_h,
                    0,
                    0,
                    dib_w,
                    dib_h,
                    dib_buf,
                    ctypes.byref(bmi),
                    DIB_RGB_COLORS,
                    SRCCOPY,
                )
                if ret > 0:
                    render_backends_used.append("StretchDIBits")
                else:
                    err = ctypes.get_last_error()
                    if err == ERROR_DISK_FULL:
                        free_mb = _get_spool_free_mb()
                        disk_note = f"（当前系统盘可用约 {free_mb:.1f} MB）" if free_mb is not None else ""
                        failure_result = {
                            "ok": False,
                            "status": "失败",
                            "job_id": job_id,
                            "win32_error": ERROR_DISK_FULL,
                            "error": (
                                f"GDI StretchDIBits 在第 {page_no}/{total_pages} 页失败 "
                                f"({_format_win32_error(err)}){disk_note}，请清理系统盘空间后重试"
                            ),
                        }
                        return failure_result

                    # 非磁盘满场景：无缝降级至 CreateDIBSection + BitBlt/StretchBlt
                    fb_ok, fb_err, fb_note = _blit_via_dib_section(
                        gdi32, hdc, draw_x, draw_y, draw_w, draw_h, dib_w, dib_h, bmi, dib
                    )
                    if fb_ok:
                        render_backends_used.append(f"DIBSection+{fb_note}")
                    else:
                        should_try_qt = fb_err != ERROR_DISK_FULL
                        failure_result = {
                            "ok": False,
                            "status": "失败",
                            "job_id": job_id,
                            "win32_error": int(err or fb_err),
                            "error": (
                                f"GDI StretchDIBits 在第 {page_no}/{total_pages} 页失败 "
                                f"({_format_win32_error(err)})，DIBSection 回退亦失败 "
                                f"({fb_note} {_format_win32_error(fb_err)})"
                            ),
                        }
                        return failure_result

                ctypes.set_last_error(0)
                if gdi32.EndPage(hdc) <= 0:
                    err = ctypes.get_last_error()
                    should_try_qt = err != ERROR_DISK_FULL
                    failure_result = {
                        "ok": False,
                        "status": "失败",
                        "job_id": job_id,
                        "win32_error": int(err),
                        "error": f"GDI EndPage 在第 {page_no}/{total_pages} 页失败 ({_format_win32_error(err)})",
                    }
                    return failure_result
                printed_pages += 1

        ctypes.set_last_error(0)
        if gdi32.EndDoc(hdc) <= 0:
            err = ctypes.get_last_error()
            should_try_qt = err != ERROR_DISK_FULL
            failure_result = {
                "ok": False,
                "status": "失败",
                "job_id": job_id,
                "win32_error": int(err),
                "error": f"GDI EndDoc 失败 ({_format_win32_error(err)})",
            }
            return failure_result
        succeeded = True
        doc_started = False
        elapsed_ms = round((time.monotonic() - start) * 1000.0, 1)
        backend_label = ",".join(dict.fromkeys(render_backends_used)) or "StretchDIBits"
        return {
            "ok": True,
            "status": "已打印",
            "job_id": int(job_id),
            "channel": "GDI",
            "render_backend": backend_label,
            "pages_printed": printed_pages,
            "error": "",
            "elapsed_ms": elapsed_ms,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
    except Exception as exc:  # noqa: BLE001
        should_try_qt = True
        failure_result = {"ok": False, "unknown": doc_started, "status": "失败", "job_id": None, "error": f"GDI 打印异常: {exc}"}
        return failure_result
    finally:
        if doc_started and not succeeded:
            # AbortDoc 不能保证驱动没出纸。保留作业号，阻止自动切换通道再次出纸。
            if failure_result is not None:
                failure_result.update(unknown=True, job_id=job_id)
            try:
                gdi32.AbortDoc(hdc)
            except Exception:
                pass
        try:
            gdi32.DeleteDC(hdc)
        except Exception:
            pass
        if not doc_started and (not succeeded) and should_try_qt and use_qt_fallback and failure_result is not None:
            fb = qt_fallback_fn or print_bitmaps_via_qt_painter
            qt_res = fb(image_paths, printer_name, settings=cfg, job_name=job_name, output_file=output_file)
            if qt_res.get("ok"):
                failure_result.clear()
                failure_result.update(qt_res)
            else:
                failure_result.update(unknown=bool(qt_res.get("unknown") or qt_res.get("job_id")))
                failure_result["error"] = f"{failure_result.get('error', '')}; Qt兜底失败({qt_res.get('error', '')})"


def print_xps_via_gdi(
    xps_bytes: bytes,
    printer_name: str,
    *,
    settings: PrinterPrintSettings | None = None,
    job_name: str = "聚合单打印助手_GDI",
) -> dict:
    """将 XPS 字节流通过 WPF 光栅化后经 Win32 GDI 通道打印。"""
    runtime.require_formal()
    cfg = settings or PrinterPrintSettings()
    try:
        with TemporaryDirectory(prefix="juhe-gdi-") as tmp:
            img_paths = render_xps_pages_to_bitmaps(xps_bytes, Path(tmp), dpi=cfg.dpi)
            return print_bitmaps_via_gdi(img_paths, printer_name, settings=cfg, job_name=job_name)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "失败", "job_id": None, "error": f"GDI 通道失败: {exc}"}
