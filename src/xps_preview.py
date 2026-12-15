"""面单预览渲染模块：对接常驻后台单进程 WPF 渲染器（PersistentWpfPreviewWorker）。

先利用 xps_rewriter 把选中的单页抽取为干净的 1 页 MS XPS（兼容分片 XPS 与 OpenXPS），
再通过唯一常驻 PowerShell -STA + WPF RenderTargetBitmap 进程渲染出裁切后的清晰 PNG 字节流；
复用常驻进程与 64 页 LRU 缓存，大幅降低翻页延迟；失败时返回 None 由界面回退显示文字版面单信息。
"""

from __future__ import annotations

import os
from pathlib import Path

from .preview_worker import (
    PersistentWpfPreviewWorker,
    PreviewRenderResult,
    get_default_preview_worker,
    shutdown_default_preview_worker,
    trim_white_margins,
)


def _trim_white_margins(png_bytes: bytes, pad: int = 16) -> bytes:
    """向后兼容别名：裁掉多余纯白留白。"""
    return trim_white_margins(png_bytes, pad=pad)


def render_xps_file_page_png(
    xps_path: str | Path,
    page_index_1based: int = 1,
    *,
    max_dim: int = 900,
    dpi: int = 150,
    max_width: int = 720,
    page_id: str = "",
    timeout_sec: int = 20,
    worker: PersistentWpfPreviewWorker | None = None,
) -> bytes | None:
    """将任意 XPS/PRN 文件的指定页渲染为 PNG 字节；失败返回 None。"""
    if os.name != "nt":
        return None
    src = Path(xps_path).resolve()
    if not src.is_file():
        return None
    active_worker = worker or get_default_preview_worker()
    res = active_worker.render_file_page(
        src,
        page_index_1based=int(page_index_1based),
        page_id=page_id,
        dpi=int(dpi),
        max_width=int(max_width),
        max_dim=int(max_dim),
        trim_margins=True,
        timeout_sec=float(timeout_sec),
    )
    return res.png_bytes if res.ok else None


def render_standard_xps_page_to_file(
    xps_path: str | Path,
    output_png: str | Path,
    page_index_1based: int = 1,
    *,
    max_dim: int = 1200,
    dpi: int = 150,
    worker: PersistentWpfPreviewWorker | None = None,
) -> bool:
    """直接用常驻 WPF XpsDocument 打开目标标准 XPS 并渲染指定页到 PNG 文件。"""
    if os.name != "nt":
        return False
    src = Path(xps_path).resolve()
    if not src.is_file():
        return False
    active_worker = worker or get_default_preview_worker()
    res = active_worker.render_standard_xps(
        src,
        page_index_0based=max(0, int(page_index_1based) - 1),
        dpi=int(dpi),
        max_width=0,
        max_dim=int(max_dim),
        trim_margins=True,
        use_cache=False,
        timeout_sec=25.0,
    )
    if not res.ok or not res.png_bytes:
        return False
    out = Path(output_png)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(res.png_bytes)
    return True


def shutdown_preview_worker() -> None:
    """关闭默认常驻预览子进程，供主窗口退出时调用。"""
    shutdown_default_preview_worker()


__all__ = [
    "PersistentWpfPreviewWorker",
    "PreviewRenderResult",
    "get_default_preview_worker",
    "render_standard_xps_page_to_file",
    "render_xps_file_page_png",
    "shutdown_preview_worker",
    "_trim_white_margins",
]
