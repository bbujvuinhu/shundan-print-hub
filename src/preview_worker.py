"""常驻后台单进程 Windows WPF 面单预览渲染器。

特性：
1. 启动并复用唯一一个无窗口常驻 powershell.exe -NoProfile -NonInteractive -STA 子进程，
   启动时仅加载一次 ReachFramework / PresentationCore / PresentationFramework，
   通过 stdin/stdout 单行 JSON 协议循环响应 render / ping / quit 指令；
2. 进程意外退出或管道断开时自动透明重启；
3. 内置 64 页 OrderedDict LRU 缓存（key 为 (page_id_or_path_page, dpi)）；
4. 最新请求优先防抖/抛弃陈旧请求（submit_latest）：快速连切 10 页时仅渲染最新停住的那页；
5. 通过 atexit 注册表与显式 shutdown() 确保 0 僵尸 powershell.exe 进程残留。
"""

from __future__ import annotations

import atexit
import base64
import io
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
import weakref
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .xps_rewriter import PageSpec, build_reordered_xps_file

# 常驻 WPF 渲染循环 PowerShell 脚本（启动时一次性加载 WPF/XPS 程序集，随后逐行读取 JSON 指令）
_PERSISTENT_WPF_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'
$InformationPreference = 'SilentlyContinue'

[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

Add-Type -AssemblyName PresentationCore, PresentationFramework, WindowsBase, ReachFramework

function Write-JsonLine([hashtable]$obj) {
    $json = $obj | ConvertTo-Json -Compress
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
}

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) {
        break
    }
    $trimmed = $line.Trim()
    if ($trimmed.Length -eq 0) {
        continue
    }

    try {
        $req = ConvertFrom-Json -InputObject $trimmed
        $cmd = [string]$req.cmd
        if ($cmd -eq 'quit') {
            Write-JsonLine @{ ok = $true; bye = $true; pid = $PID }
            break
        }
        if ($cmd -eq 'ping') {
            Write-JsonLine @{ ok = $true; pong = $true; pid = $PID }
            continue
        }
        if ($cmd -ne 'render') {
            Write-JsonLine @{ ok = $false; error = "unknown cmd: $cmd"; pid = $PID }
            continue
        }

        $sw = [Diagnostics.Stopwatch]::StartNew()
        $xpsPath = [string]$req.xps_path
        if (-not $req.bytes -and -not (Test-Path -LiteralPath $xpsPath)) {
            Write-JsonLine @{ ok = $false; error = "xps file not found: $xpsPath"; pid = $PID }
            continue
        }
        $pageIdx = 0
        if ($null -ne $req.page_index) { $pageIdx = [int]$req.page_index }
        $dpi = 150.0
        if ($null -ne $req.dpi -and [double]$req.dpi -gt 0) { $dpi = [double]$req.dpi }
        $maxWidth = 720.0
        if ($null -ne $req.max_width) { $maxWidth = [double]$req.max_width }
        $maxDim = 0.0
        if ($null -ne $req.max_dim) { $maxDim = [double]$req.max_dim }

        $pkg = $null
        if ($req.bytes) {
            $msIn = [IO.MemoryStream]::new([Convert]::FromBase64String($req.bytes))
            $pkg = [IO.Packaging.Package]::Open($msIn, [IO.FileMode]::Open, [IO.FileAccess]::Read)
            $uri = [uri]("memorystream://shundan/" + [Guid]::NewGuid().ToString() + ".xps")
            [IO.Packaging.PackageStore]::AddPackage($uri, $pkg)
            $doc = [Windows.Xps.Packaging.XpsDocument]::new($pkg, [IO.Packaging.CompressionOption]::NotCompressed, $uri.AbsoluteUri)
        } else {
            $doc = [Windows.Xps.Packaging.XpsDocument]::new($xpsPath, [IO.FileAccess]::Read)
        }
        try {
            $paginator = $doc.GetFixedDocumentSequence().DocumentPaginator
            $page = $paginator.GetPage($pageIdx)
            try {
                $rect = [Windows.Rect]::new(0, 0, $page.Size.Width, $page.Size.Height)
                $bounds = [Windows.Media.VisualTreeHelper]::GetDescendantBounds($page.Visual)
                if (-not $req.full_page -and -not $bounds.IsEmpty -and $bounds.Width -gt 20 -and $bounds.Height -gt 20) {
                    $bounds.Inflate(10, 10)
                    $rect.Intersect($bounds)
                }
                if ($rect.IsEmpty -or $rect.Width -le 0 -or $rect.Height -le 0) {
                    $rect = [Windows.Rect]::new(0, 0, $page.Size.Width, $page.Size.Height)
                }

                $scale = $dpi / 96.0
                if ($maxWidth -gt 0 -and ($rect.Width * $scale) -gt $maxWidth) {
                    $scale = $maxWidth / $rect.Width
                }
                if ($maxDim -gt 0 -and ([Math]::Max($rect.Width, $rect.Height) * $scale) -gt $maxDim) {
                    $scale = $maxDim / [Math]::Max($rect.Width, $rect.Height)
                }
                if ($req.display_width -gt 0) {
                    # Interactive verification only. Never change the print/OCR path.
                    $scale = [Math]::Min(8.0, [double]$req.display_width / $rect.Width)
                    $scale = [Math]::Min($scale, 3072.0 / [Math]::Max($rect.Width, $rect.Height))
                    $scale = [Math]::Min($scale, [Math]::Sqrt(4800000.0 / ($rect.Width * $rect.Height)))
                    $ctxMode = [Windows.Media.BitmapScalingMode]::HighQuality
                    [Windows.Media.RenderOptions]::SetBitmapScalingMode($page.Visual, $ctxMode)
                } else {
                    if ($scale -lt 0.5) { $scale = 0.5 }
                    if ($scale -gt 3.0) { $scale = 3.0 }
                }

                $view = [Windows.Rect]::new(0, 0, $rect.Width, $rect.Height)
                $brush = [Windows.Media.VisualBrush]::new($page.Visual)
                $brush.ViewboxUnits = [Windows.Media.BrushMappingMode]::Absolute
                $brush.Viewbox = $rect
                $brush.Stretch = [Windows.Media.Stretch]::Fill

                $visual = [Windows.Media.DrawingVisual]::new()
                $ctx = $visual.RenderOpen()
                try {
                    $ctx.DrawRectangle([Windows.Media.Brushes]::White, $null, $view)
                    $ctx.DrawRectangle($brush, $null, $view)
                } finally {
                    $ctx.Close()
                }

                $pw = [Math]::Max(1, [int][Math]::Ceiling($rect.Width * $scale))
                $ph = [Math]::Max(1, [int][Math]::Ceiling($rect.Height * $scale))
                $bmp = [Windows.Media.Imaging.RenderTargetBitmap]::new(
                    $pw, $ph, 96.0 * $scale, 96.0 * $scale, [Windows.Media.PixelFormats]::Pbgra32
                )
                $bmp.Render($visual)
                $enc = [Windows.Media.Imaging.PngBitmapEncoder]::new()
                $enc.Frames.Add([Windows.Media.Imaging.BitmapFrame]::Create($bmp))
                $ms = [IO.MemoryStream]::new()
                try {
                    $enc.Save($ms)
                    $b64 = [Convert]::ToBase64String($ms.ToArray())
                } finally {
                    $ms.Dispose()
                }
                $sw.Stop()
                $reply = @{
                    ok = $true
                    png_b64 = $b64
                    width = $pw
                    height = $ph
                    elapsed_ms = [Math]::Round($sw.Elapsed.TotalMilliseconds, 2)
                    pid = $PID
                }
            } finally {
                if ($page -is [IDisposable]) { $page.Dispose() }
            }
        } finally {
            $doc.Close()
            if ($pkg) {
                [IO.Packaging.PackageStore]::RemovePackage($uri)
                $pkg.Close()
                $msIn.Dispose()
            }
        }
        Write-JsonLine $reply
    } catch {
        $msg = $_.Exception.Message
        if ([string]::IsNullOrWhiteSpace($msg)) { $msg = "$_" }
        Write-JsonLine @{ ok = $false; error = $msg; pid = $PID }
    }
}
"""

_ENCODED_PERSISTENT_CMD = base64.b64encode(_PERSISTENT_WPF_PS_SCRIPT.encode("utf-16-le")).decode("ascii")

_LIVE_WORKERS: list[weakref.ReferenceType["PersistentWpfPreviewWorker"]] = []
_LIVE_WORKERS_LOCK = threading.Lock()


def _atexit_shutdown_all() -> None:
    with _LIVE_WORKERS_LOCK:
        refs = list(_LIVE_WORKERS)
        _LIVE_WORKERS.clear()
    for ref in refs:
        worker = ref()
        if worker is not None:
            try:
                worker.shutdown()
            except Exception:
                pass


atexit.register(_atexit_shutdown_all)


def trim_white_margins(png_bytes: bytes, pad: int = 16) -> bytes:
    """裁掉热敏面单在画布上的多余纯白留白，便于在预览区清晰展示。"""
    try:
        from PIL import Image, ImageChops

        im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        diff = ImageChops.difference(im, bg)
        bbox = diff.point(lambda p: 255 if p > 8 else 0).getbbox()
        if not bbox:
            return png_bytes
        left = max(0, bbox[0] - pad)
        top = max(0, bbox[1] - pad)
        right = min(im.width, bbox[2] + pad)
        bottom = min(im.height, bbox[3] + pad)
        cropped = im.crop((left, top, right, bottom))
        out = io.BytesIO()
        cropped.save(out, format="PNG")
        return out.getvalue()
    except Exception:
        return png_bytes


@dataclass
class PreviewRenderResult:
    """常驻 WPF 渲染器的单页渲染结果。"""

    ok: bool
    png_bytes: bytes | None = None
    width: int = 0
    height: int = 0
    elapsed_ms: float = 0.0
    pid: int | None = None
    from_cache: bool = False
    dropped: bool = False
    generation: int = 0
    cache_key: str = ""
    error: str = ""


@dataclass
class _PendingPreviewRequest:
    generation: int
    xps_path: Path
    page_index_1based: int
    page_id: str
    dpi: int
    max_width: int
    max_dim: int
    trim_margins: bool
    direct_standard_xps: bool
    submitted_at: float
    future: Future[PreviewRenderResult]
    on_done: Callable[[PreviewRenderResult], None] | None = None


def _content_id(path):
    from .history_db import compute_file_sha256
    return compute_file_sha256(path)


class PersistentWpfPreviewWorker:
    """唯一无窗口常驻 PowerShell STA + WPF 渲染器，带 64 页 LRU 缓存与最新请求优先防抖队列。"""

    def __init__(
        self,
        *,
        max_cache_size: int = 64,
        debounce_ms: int = 25,
        request_timeout_sec: float = 20.0,
    ) -> None:
        self.max_cache_size = max(1, int(max_cache_size))
        self.debounce_ms = max(0, int(debounce_ms))
        self.request_timeout_sec = float(request_timeout_sec)

        self._proc_lock = threading.RLock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._closed = False

        # 64 页 OrderedDict LRU 缓存，key 为 (page_id_or_path_page, dpi)
        self._cache_lock = threading.RLock()
        self._cache: OrderedDict[tuple[tuple, int], PreviewRenderResult] = OrderedDict()

        # 最新请求优先调度状态
        self._queue_cond = threading.Condition()
        self._pending_req: _PendingPreviewRequest | None = None
        self._latest_generation: int = 0
        self._dispatcher_thread: threading.Thread | None = None
        self._stop_dispatcher = False

        # 统计指标（便于观测与验收测试）
        self.render_count: int = 0
        self.dropped_count: int = 0
        self.restart_count: int = 0

        with _LIVE_WORKERS_LOCK:
            _LIVE_WORKERS.append(weakref.ref(self))

    @property
    def pid(self) -> int | None:
        with self._proc_lock:
            if self._proc is not None and self._proc.poll() is None:
                return int(self._proc.pid)
            return None

    @property
    def cache_size(self) -> int:
        with self._cache_lock:
            return len(self._cache)

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    def _spawn_process_locked(self) -> subprocess.Popen[bytes]:
        if os.name != "nt":
            raise RuntimeError("PersistentWpfPreviewWorker 仅支持 Windows")
        ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / r"System32\WindowsPowerShell\v1.0\powershell.exe"
        proc = subprocess.Popen(
            [str(ps), "-NoProfile", "-NonInteractive", "-STA", "-EncodedCommand", _ENCODED_PERSISTENT_CMD],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._proc = proc
        return proc

    def _terminate_process_locked(self, proc: subprocess.Popen[bytes] | None, *, graceful: bool = True) -> None:
        if proc is None:
            return
        try:
            if graceful and proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write(b'{"cmd":"quit"}\n')
                    proc.stdin.flush()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
        except Exception:
            try:
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            if self._proc is proc:
                self._proc = None

    def _readline_with_timeout(self, proc: subprocess.Popen[bytes], timeout_sec: float) -> bytes | None:
        result_box: list[bytes | None] = [None]
        err_box: list[BaseException | None] = [None]

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                result_box[0] = proc.stdout.readline()
            except BaseException as exc:  # noqa: BLE001
                err_box[0] = exc

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=timeout_sec)
        if t.is_alive():
            return None
        if err_box[0] is not None:
            raise err_box[0]
        return result_box[0]

    def _send_command(self, payload: dict, *, timeout_sec: float | None = None) -> dict:
        timeout = float(timeout_sec if timeout_sec is not None else self.request_timeout_sec)
        line_bytes = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

        with self._proc_lock:
            if self._closed:
                return {"ok": False, "error": "preview worker is shut down"}

            last_err = ""
            for attempt in range(2):
                if self._proc is None or self._proc.poll() is not None:
                    if self._proc is not None:
                        self._terminate_process_locked(self._proc, graceful=False)
                        self.restart_count += 1
                    self._spawn_process_locked()

                proc = self._proc
                assert proc is not None and proc.stdin is not None and proc.stdout is not None
                try:
                    proc.stdin.write(line_bytes)
                    proc.stdin.flush()
                    raw = self._readline_with_timeout(proc, timeout)
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)
                    self._terminate_process_locked(proc, graceful=False)
                    if attempt == 0:
                        self.restart_count += 1
                        continue
                    return {"ok": False, "error": last_err}

                if raw is None:
                    last_err = f"render timeout after {timeout}s"
                    self._terminate_process_locked(proc, graceful=False)
                    if attempt == 0:
                        self.restart_count += 1
                        continue
                    return {"ok": False, "error": last_err}

                if raw == b"":
                    # 子进程意外退出，透明重启并重试一次
                    last_err = "persistent powershell exited unexpectedly"
                    self._terminate_process_locked(proc, graceful=False)
                    if attempt == 0:
                        self.restart_count += 1
                        continue
                    return {"ok": False, "error": last_err}

                text = raw.decode("utf-8", errors="ignore").strip()
                if not text:
                    last_err = "empty response from preview worker"
                    continue
                try:
                    return json.loads(text)
                except ValueError as exc:
                    last_err = f"invalid json response: {exc} ({text[:120]})"
                    self._terminate_process_locked(proc, graceful=False)
                    if attempt == 0:
                        self.restart_count += 1
                        continue
                    return {"ok": False, "error": last_err}

            return {"ok": False, "error": last_err or "preview command failed"}

    def ping(self, *, timeout_sec: float = 15.0) -> dict:
        """发送心跳并确保常驻 PowerShell 子进程处于健康可用状态。"""
        return self._send_command({"cmd": "ping"}, timeout_sec=timeout_sec)

    def _cache_get(self, key: tuple[tuple, int]) -> PreviewRenderResult | None:
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit is None:
                return None
            self._cache.move_to_end(key)
            return PreviewRenderResult(
                ok=hit.ok,
                png_bytes=hit.png_bytes,
                width=hit.width,
                height=hit.height,
                elapsed_ms=0.0,
                pid=hit.pid,
                from_cache=True,
                dropped=False,
                generation=hit.generation,
                cache_key=hit.cache_key,
                error=hit.error,
            )

    def _cache_put(self, key: tuple[tuple, int], value: PreviewRenderResult) -> None:
        with self._cache_lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            while (len(self._cache) > self.max_cache_size or
                   sum(len(v.png_bytes or b"") for v in self._cache.values()) > 16*1024*1024):
                self._cache.popitem(last=False)

    def render_standard_xps(
        self,
        xps_path: str | Path,
        *,
        page_index_0based: int = 0,
        dpi: int = 150,
        max_width: int = 720,
        max_dim: int = 0,
        page_id: str = "",
        trim_margins: bool = True,
        full_page: bool = False,
        display_width: int = 0,
        use_cache: bool = True,
        timeout_sec: float | None = None,
    ) -> PreviewRenderResult:
        """直接渲染标准 MS XPS 文件的指定页（0-based）。"""
        if os.name != "nt":
            return PreviewRenderResult(ok=False, error="仅支持 Windows 平台")

        from . import vault
        src = Path("memory.xps") if isinstance(xps_path, bytes) else Path(xps_path).resolve()
        payload = xps_path if isinstance(xps_path, bytes) else vault.read(src) if vault.managed(src) else None
        if payload is None and not src.is_file():
            return PreviewRenderResult(ok=False, error=f"文件不存在: {src}")

        id_key = (page_id or "").strip() or f"{src}#p{int(page_index_0based) + 1}"
        digest = hashlib.sha256(payload).hexdigest() if payload else _content_id(src) if use_cache else ""
        cache_key = ((id_key, digest, page_index_0based, max_width, max_dim, trim_margins, full_page, display_width), int(dpi))
        if use_cache:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached

        t0 = time.perf_counter()
        resp = self._send_command(
            {
                "cmd": "render",
                "full_page": full_page,
                "display_width": display_width,
                "xps_path": str(src),
                "bytes": base64.b64encode(payload).decode() if payload else "",
                "page_index": int(page_index_0based),
                "dpi": int(dpi),
                "max_width": int(max_width),
                "max_dim": int(max_dim),
            },
            timeout_sec=timeout_sec,
        )
        total_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        if not resp.get("ok") or not resp.get("png_b64"):
            return PreviewRenderResult(
                ok=False,
                elapsed_ms=total_ms,
                pid=resp.get("pid"),
                cache_key=id_key,
                error=str(resp.get("error") or "render failed"),
            )

        try:
            raw_png = base64.b64decode(resp["png_b64"], validate=True)
            final_png = trim_white_margins(raw_png) if trim_margins else raw_png
        except Exception as exc:  # noqa: BLE001
            return PreviewRenderResult(
                ok=False,
                elapsed_ms=total_ms,
                pid=resp.get("pid"),
                cache_key=id_key,
                error=f"decode png failed: {exc}",
            )

        self.render_count += 1
        res = PreviewRenderResult(
            ok=True,
            png_bytes=final_png,
            width=int(resp.get("width") or 0),
            height=int(resp.get("height") or 0),
            elapsed_ms=float(resp.get("elapsed_ms") or total_ms),
            pid=int(resp["pid"]) if resp.get("pid") is not None else self.pid,
            from_cache=False,
            dropped=False,
            cache_key=id_key,
        )
        if use_cache:
            if not isinstance(xps_path, bytes) and _content_id(src) != digest:
                return PreviewRenderResult(ok=False, cache_key=id_key, error="渲染期间原件已变")
            self._cache_put(cache_key, res)
        return res

    def render_file_page(
        self,
        xps_path: str | Path,
        page_index_1based: int = 1,
        *,
        page_id: str = "",
        dpi: int = 150,
        max_width: int = 720,
        max_dim: int = 0,
        trim_margins: bool = True,
        display_width: int = 0,
        use_cache: bool = True,
        timeout_sec: float | None = None,
    ) -> PreviewRenderResult:
        """将任意 XPS/OXPS/分片 PRN 的单页抽取为干净 1 页 MS XPS 并通过常驻 WPF 渲染为 PNG。"""
        if os.name != "nt":
            return PreviewRenderResult(ok=False, error="仅支持 Windows 平台")

        src = Path(xps_path).resolve()
        if not src.is_file():
            return PreviewRenderResult(ok=False, error=f"文件不存在: {src}")

        id_key = (page_id or "").strip() or f"{src}#p{int(page_index_1based)}"
        digest = _content_id(src)
        cache_key = ((id_key, digest, page_index_1based, max_width, max_dim, trim_margins, "single", display_width), int(dpi))
        if use_cache:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached

        from .xps_rewriter import build_reordered_xps_bytes
        from contextlib import nullcontext
        with nullcontext():
            try:
                single_xps = build_reordered_xps_bytes([PageSpec(src, int(page_index_1based), expected_sha=digest)])
            except Exception as exc:  # noqa: BLE001
                return PreviewRenderResult(ok=False, cache_key=id_key, error=f"抽取单页 XPS 失败: {exc}")

            res = self.render_standard_xps(
                single_xps,
                page_index_0based=0,
                dpi=dpi,
                max_width=max_width,
                max_dim=max_dim,
                page_id=id_key,
                trim_margins=trim_margins,
                full_page=display_width > 0,
                display_width=display_width,
                use_cache=False,
                timeout_sec=timeout_sec,
            )
            res.cache_key = id_key
            if res.ok and _content_id(src) != digest:
                return PreviewRenderResult(ok=False, cache_key=id_key, error="渲染期间原件已变")
            if res.ok and use_cache:
                self._cache_put(cache_key, res)
            return res

    # ------------------------------------------------------------------
    # 最新请求优先防抖队列（快速连切页面仅渲染最后停住的一页）
    # ------------------------------------------------------------------
    def _ensure_dispatcher_started_locked(self) -> None:
        if self._dispatcher_thread is not None and self._dispatcher_thread.is_alive():
            return
        self._stop_dispatcher = False
        t = threading.Thread(target=self._dispatcher_loop, name="PersistentWpfPreviewDispatcher", daemon=True)
        self._dispatcher_thread = t
        t.start()

    def _dispatcher_loop(self) -> None:
        while True:
            with self._queue_cond:
                while self._pending_req is None and not self._stop_dispatcher:
                    self._queue_cond.wait(timeout=0.5)
                if self._stop_dispatcher:
                    if self._pending_req is not None:
                        stale = self._pending_req
                        self._pending_req = None
                        self._resolve_dropped(stale)
                    return

                # 防抖窗口：等待 debounce_ms，若期间有更新请求到来则继续推迟
                while self._pending_req is not None and not self._stop_dispatcher:
                    remain = (self.debounce_ms / 1000.0) - (time.monotonic() - self._pending_req.submitted_at)
                    if remain <= 0:
                        break
                    self._queue_cond.wait(timeout=remain)

                if self._stop_dispatcher:
                    if self._pending_req is not None:
                        stale = self._pending_req
                        self._pending_req = None
                        self._resolve_dropped(stale)
                    return

                req = self._pending_req
                self._pending_req = None

            if req is None:
                continue

            # 渲染前再次确认未被更新的请求超越
            with self._queue_cond:
                if req.generation < self._latest_generation or self._stop_dispatcher:
                    self._resolve_dropped(req)
                    continue

            if req.direct_standard_xps:
                res = self.render_standard_xps(
                    req.xps_path,
                    page_index_0based=max(0, req.page_index_1based - 1),
                    dpi=req.dpi,
                    max_width=req.max_width,
                    max_dim=req.max_dim,
                    page_id=req.page_id,
                    trim_margins=req.trim_margins,
                )
            else:
                res = self.render_file_page(
                    req.xps_path,
                    req.page_index_1based,
                    page_id=req.page_id,
                    dpi=req.dpi,
                    max_width=req.max_width,
                    max_dim=req.max_dim,
                    trim_margins=req.trim_margins,
                )
            res.generation = req.generation

            # 渲染完成后再次检查是否已过时，过时则静默丢弃不再触发回调
            with self._queue_cond:
                is_stale = req.generation < self._latest_generation or self._stop_dispatcher

            if is_stale:
                self._resolve_dropped(req)
            else:
                if not req.future.done():
                    req.future.set_result(res)
                if req.on_done is not None:
                    try:
                        req.on_done(res)
                    except Exception:
                        pass

    def _resolve_dropped(self, req: _PendingPreviewRequest) -> None:
        self.dropped_count += 1
        if not req.future.done():
            req.future.set_result(
                PreviewRenderResult(
                    ok=False,
                    dropped=True,
                    generation=req.generation,
                    cache_key=req.page_id or f"{req.xps_path}#p{req.page_index_1based}",
                    error="superseded by newer preview request",
                )
            )

    def submit_latest(
        self,
        xps_path: str | Path,
        page_index_1based: int = 1,
        *,
        page_id: str = "",
        dpi: int = 150,
        max_width: int = 720,
        max_dim: int = 0,
        trim_margins: bool = True,
        direct_standard_xps: bool = False,
        on_done: Callable[[PreviewRenderResult], None] | None = None,
    ) -> Future[PreviewRenderResult]:
        """提交最新优先预览请求：若队列中仍有未执行的旧请求则立即抛弃旧请求，避免快速翻页风暴。"""
        fut: Future[PreviewRenderResult] = Future()
        with self._queue_cond:
            if self._closed:
                fut.set_result(PreviewRenderResult(ok=False, error="preview worker is shut down"))
                return fut

            self._ensure_dispatcher_started_locked()
            self._latest_generation += 1
            gen = self._latest_generation

            if self._pending_req is not None:
                old = self._pending_req
                self._pending_req = None
                self._resolve_dropped(old)

            self._pending_req = _PendingPreviewRequest(
                generation=gen,
                xps_path=Path(xps_path).resolve(),
                page_index_1based=int(page_index_1based),
                page_id=(page_id or "").strip(),
                dpi=int(dpi),
                max_width=int(max_width),
                max_dim=int(max_dim),
                trim_margins=trim_margins,
                direct_standard_xps=direct_standard_xps,
                submitted_at=time.monotonic(),
                future=fut,
                on_done=on_done,
            )
            self._queue_cond.notify_all()
        return fut

    def shutdown(self) -> None:
        """优雅退出常驻 PowerShell 子进程并停止防抖线程，确保 0 僵尸进程残留。"""
        with self._queue_cond:
            self._closed = True
            self._stop_dispatcher = True
            if self._pending_req is not None:
                old = self._pending_req
                self._pending_req = None
                self._resolve_dropped(old)
            self._queue_cond.notify_all()
            disp = self._dispatcher_thread
            self._dispatcher_thread = None

        if disp is not None and disp.is_alive() and disp is not threading.current_thread():
            disp.join(timeout=3.0)

        with self._proc_lock:
            self._terminate_process_locked(self._proc, graceful=True)

    def __enter__(self) -> "PersistentWpfPreviewWorker":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.shutdown()

    def __del__(self) -> None:
        try:
            self.shutdown()
        except Exception:
            pass


_DEFAULT_WORKER_LOCK = threading.Lock()
_DEFAULT_WORKER: PersistentWpfPreviewWorker | None = None


def get_default_preview_worker() -> PersistentWpfPreviewWorker:
    """获取进程级默认共享常驻 WPF 预览渲染器（懒启动）。"""
    global _DEFAULT_WORKER
    with _DEFAULT_WORKER_LOCK:
        if _DEFAULT_WORKER is None or _DEFAULT_WORKER._closed:
            _DEFAULT_WORKER = PersistentWpfPreviewWorker()
        return _DEFAULT_WORKER


def release_pages(records):
    with _DEFAULT_WORKER_LOCK:
        worker = _DEFAULT_WORKER
    if not worker:
        return
    ids = {r.page_id for r in records}
    ids.update(f"{Path(r.source_path).resolve()}#p{r.page_index}" for r in records)
    with worker._cache_lock:
        for key in list(worker._cache):
            if key[0][0] in ids:
                del worker._cache[key]


def shutdown_default_preview_worker() -> None:
    """关闭进程级默认共享常驻 WPF 预览渲染器。"""
    global _DEFAULT_WORKER
    with _DEFAULT_WORKER_LOCK:
        worker = _DEFAULT_WORKER
        _DEFAULT_WORKER = None
    if worker is not None:
        worker.shutdown()
