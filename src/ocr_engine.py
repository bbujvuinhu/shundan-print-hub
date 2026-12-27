"""高速分层离线 OCR 调度引擎（独立 ocr_pack RapidOCR 常驻子进程 + Windows.Media.Ocr 零包体兜底）。

核心架构：
1. Tier 1（首选高速高精度）：自动探测并按需启动独立额外 OCR 增强包 `ocr_pack\\shundan_ocr_worker.exe`
   （或本机 Python 环境已安装的 `rapidocr-onnxruntime`），通过常驻 JSON-RPC 子进程保持模型热在内存，
   单次 ROI 裁剪识别毫秒级返回；空闲超时或软件退出时优雅关闭，保证 0 僵尸进程！
2. Tier 2（零包体兜底）：未安装 `ocr_pack` 时，自动复用常驻 `Windows.Media.Ocr`（zh-Hans-CN），
   自动清洗 CJK 字间多余空格，在 Win10/Win11 无增强包环境下也能免费兜底；
3. 轻量化结果缓存：按 `(file_sha256, page_index, roi_kind)` 缓存结构化结果（其中 `region` 类缓存仅存安全的 `(province, city)`，
   严禁缓存原始收件人/门牌文本），重复加载 0 ms 直接命中！
4. 主程序零重型依赖：仅依赖 Python 标准库 + Pillow，绝不向主 `.exe` 引入 onnxruntime / numpy / cv2。
"""

from __future__ import annotations

import atexit
import base64
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from .paths import get_app_dir, get_base_dir, get_exe_dir

# ---------------------------------------------------------------------------
# 数据结构与引擎状态
# ---------------------------------------------------------------------------
@dataclass
class OcrTextItem:
    text: str
    x: float
    y: float
    width: float
    height: float
    score: float = 1.0


@dataclass
class OcrRunResult:
    ok: bool
    items: list[OcrTextItem]
    width: int = 0
    height: int = 0
    elapsed_ms: float = 0.0
    engine_id: str = "none"
    from_cache: bool = False
    error: str = ""

    @property
    def avg_score(self) -> float:
        if not self.items:
            return 0.0
        return sum(it.score for it in self.items) / float(len(self.items))


@dataclass
class OcrEngineStatus:
    available: bool
    engine_id: str  # "rapidocr_pack" | "rapidocr_local" | "windows_ocr" | "none"
    engine_label: str
    pack_dir: str = ""
    worker_exe: str = ""
    worker_running: bool = False
    worker_pid: int | None = None
    call_count: int = 0
    avg_ms: float = 0.0
    cache_hits: int = 0
    blank_skips: int = 0
    detail: str = ""


# ---------------------------------------------------------------------------
# CJK 空格清洗（主要服务 Windows.Media.Ocr 中文输出）
# ---------------------------------------------------------------------------
_CJK_INTER_SPACE_RE = re.compile(
    r"(?<=[\u4e00-\u9fff，。、；：！？（）【】《》“”])\s+(?=[\u4e00-\u9fff，。、；：！？（）【】《》“”])"
)
_CJK_LEFT_BRACKET_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[【（(])")
_CJK_RIGHT_BRACKET_SPACE_RE = re.compile(r"(?<=[】）)])\s+(?=[\u4e00-\u9fff])")
_DIGIT_UNIT_SPACE_RE = re.compile(r"(?<=\d)\s+(?=(?:件|双|盒|套|个|只|条|支|袋|包|瓶|罐|箱|组|台|把|本|张|副|对|根|片|卷|份|码|g|kg|ml|cm|mm)\b)", re.IGNORECASE)


def clean_winrt_ocr_text(text: str) -> str:
    """清理 Windows.Media.Ocr 在中文字符间插入的多余空格，同时保留英文/规格空格。"""
    s = (text or "").strip()
    if not s:
        return ""
    s = _CJK_INTER_SPACE_RE.sub("", s)
    s = _CJK_LEFT_BRACKET_SPACE_RE.sub("", s)
    s = _CJK_RIGHT_BRACKET_SPACE_RE.sub("", s)
    s = _DIGIT_UNIT_SPACE_RE.sub("", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s


# ---------------------------------------------------------------------------
# 独立 ocr_pack 目录发现
# ---------------------------------------------------------------------------
OCR_PACK_DIR_NAME = "ocr_pack"
OCR_WORKER_EXE_NAME = "shundan_ocr_worker.exe"


def missing_media():
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    return os.name == "nt" and any(not (system / dll).is_file() for dll in
                                     ("mf.dll","mfplat.dll","mfreadwrite.dll"))


def _pack_override() -> str:
    # Only a source checkout may opt into a test pack. The release launcher
    # verifies all files beside this executable, never an inherited path.
    if getattr(sys, "frozen", False):
        return ""
    return os.environ.get("SHUNDAN_OCR_PACK_DIR", "").strip()


def find_ocr_pack_worker() -> tuple[Path | None, Path | None]:
    """正式版仅用同目录随包组件。源码测试可显式选择隔离目录。"""
    if missing_media():
        return None, None
    candidates: list[Path] = []
    env_dir = _pack_override()
    if env_dir:
        p = Path(env_dir)
        candidates.append(p)
        if p.name.lower() != OCR_PACK_DIR_NAME:
            candidates.append(p / OCR_PACK_DIR_NAME)

    roots = (get_exe_dir(),) if getattr(sys, "frozen", False) else (get_exe_dir(), get_app_dir())
    for root in roots:
        cand = root / OCR_PACK_DIR_NAME
        if cand not in candidates:
            candidates.append(cand)

    for d in candidates:
        exe = d / OCR_WORKER_EXE_NAME
        if exe.is_file():
            return d.resolve(), exe.resolve()
    return None, None


def is_local_rapidocr_installed() -> bool:
    try:
        return importlib.util.find_spec("rapidocr_onnxruntime") is not None
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Tier 1: 常驻独立 ocr_pack 子进程客户端（零僵尸进程）
# ---------------------------------------------------------------------------
class PersistentRapidOcrPackWorker:
    """管理单个无窗口常驻 `ocr_pack\\shundan_ocr_worker.exe` JSON-RPC 子进程。"""

    def __init__(
        self,
        worker_exe: Path,
        *,
        idle_timeout_sec: float = 60.0,
        request_timeout_sec: float = 25.0,
    ) -> None:
        self.worker_exe = Path(worker_exe).resolve()
        self.benchmark = False
        self.lane = None
        self.idle_timeout_sec = float(idle_timeout_sec)
        self.request_timeout_sec = float(request_timeout_sec)
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._closed = False
        self._last_used = 0.0

    @property
    def pid(self) -> int | None:
        # UI status must never wait for an in-flight OCR pipe read.
        proc = self._proc
        return proc.pid if proc is not None and proc.poll() is None else None

    def _spawn_locked(self) -> subprocess.Popen[bytes]:
        # The desktop never spawns a second workbench. Each pipe runs the bundled CPU executable.
        from .ocr_choice import cores
        threads = self.lane.threads if self.lane else min(3, max(1, cores() // 3))
        cmd = [str(self.worker_exe), "--idle-timeout", str(int(max(60, self.idle_timeout_sec))), "--threads", str(threads)]
        env = os.environ.copy()
        env.pop("DEEPSEEK_API_KEY", None)
        env.pop("DASHSCOPE_API_KEY", None)
        env.update(CUDA_VISIBLE_DEVICES="-1", OPENCV_OPENCL_RUNTIME="disabled",
                   OPENCV_FOR_THREADS_NUM="1", OMP_NUM_THREADS="1",
                   OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1")
        # 确保子进程临时目录不落 C 盘
        from . import runtime
        tmp_dir = str(runtime.local(get_base_dir() / "tmp"))
        try:
            Path(tmp_dir).mkdir(parents=True, exist_ok=True)
            env["TEMP"] = tmp_dir
            env["TMP"] = tmp_dir
        except OSError:
            pass
        proc = subprocess.Popen(
            cmd,
            cwd=str(self.worker_exe.parent),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0)
                           | (getattr(subprocess,"BELOW_NORMAL_PRIORITY_CLASS",0) if self.benchmark else 0)),
        )
        if self.lane and self.lane.mask and os.name == "nt":
            import ctypes as c
            if not c.windll.kernel32.SetProcessAffinityMask(c.c_void_p(int(proc._handle)), c.c_size_t(self.lane.mask)):
                self.lane.pool.fault()
        self._proc = proc
        self._last_used = time.monotonic()
        return proc

    def _terminate_locked(self, proc: subprocess.Popen[bytes] | None, *, graceful: bool = True) -> None:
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
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            if self._proc is proc:
                self._proc = None

    def _readline_timeout(self, proc: subprocess.Popen[bytes], timeout: float) -> bytes | None:
        box: list[bytes | None] = [None]
        err: list[BaseException | None] = [None]

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                box[0] = proc.stdout.readline()
            except BaseException as exc:  # noqa: BLE001
                err[0] = exc

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            return None
        if err[0] is not None:
            raise err[0]
        return box[0]

    def send_command(self, payload: dict[str, Any], *, timeout_sec: float | None = None) -> dict[str, Any]:
        timeout = float(timeout_sec if timeout_sec is not None else self.request_timeout_sec)
        data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

        with self._lock:
            if self._closed:
                return {"ok": False, "error": "ocr worker shut down"}
            if not self.worker_exe.is_file():
                return {"ok": False, "error": f"worker not found: {self.worker_exe}"}

            last_err = ""
            for attempt in range(2):
                if self._proc is None or self._proc.poll() is not None:
                    if self._proc is not None:
                        self._terminate_locked(self._proc, graceful=False)
                    self._spawn_locked()

                proc = self._proc
                assert proc is not None and proc.stdin is not None and proc.stdout is not None
                try:
                    proc.stdin.write(data)
                    proc.stdin.flush()
                    raw = self._readline_timeout(proc, timeout)
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)
                    self._terminate_locked(proc, graceful=False)
                    if attempt == 0:
                        continue
                    return {"ok": False, "error": last_err}

                if raw is None:
                    last_err = f"ocr worker timeout after {timeout}s"
                    self._terminate_locked(proc, graceful=False)
                    # Scheduled reads already retry via the independent standard
                    # engine. Avoid a second cold start in the timed-out lane.
                    if self.lane is None and attempt == 0:
                        continue
                    return {"ok": False, "error": last_err}

                if raw == b"":
                    last_err = "ocr worker exited unexpectedly"
                    self._terminate_locked(proc, graceful=False)
                    if attempt == 0:
                        continue
                    return {"ok": False, "error": last_err}

                self._last_used = time.monotonic()
                text = raw.decode("utf-8", errors="ignore").strip()
                try:
                    return json.loads(text)
                except ValueError as exc:
                    last_err = f"invalid json from ocr worker: {exc}"
                    self._terminate_locked(proc, graceful=False)
                    if attempt == 0:
                        continue
                    return {"ok": False, "error": last_err}

            return {"ok": False, "error": last_err or "ocr command failed"}

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._terminate_locked(self._proc, graceful=True)


# ---------------------------------------------------------------------------
# Tier 2: 常驻 Windows.Media.Ocr (zh-Hans-CN) 零包体兜底子进程
# ---------------------------------------------------------------------------
_PERSISTENT_WINRT_OCR_PS = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'
$InformationPreference = 'SilentlyContinue'

[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

Add-Type -AssemblyName System.Runtime.WindowsRuntime

$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.Streams.DataWriter, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRT($winRtOp, $resultType) {
    $method = $asTaskGeneric.MakeGenericMethod($resultType)
    $task = $method.Invoke($null, @($winRtOp))
    $task.Wait()
    return $task.Result
}

$lang = $null
foreach ($l in [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages) {
    if ($l.LanguageTag -like 'zh-Hans*' -or $l.LanguageTag -eq 'zh-CN') {
        $lang = $l
        break
    }
}
if ($null -eq $lang) {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
} else {
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
}

function Write-JsonLine([hashtable]$obj) {
    $json = $obj | ConvertTo-Json -Compress -Depth 6
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
}

while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $trimmed = $line.Trim()
    if ($trimmed.Length -eq 0) { continue }
    try {
        $req = ConvertFrom-Json -InputObject $trimmed
        $cmd = [string]$req.cmd
        if ($cmd -eq 'quit') {
            Write-JsonLine @{ ok = $true; bye = $true; pid = $PID }
            break
        }
        if ($cmd -eq 'ping') {
            Write-JsonLine @{
                ok = ($null -ne $engine)
                pong = $true
                lang = $(if ($null -ne $lang) { $lang.LanguageTag } else { '' })
                pid = $PID
            }
            continue
        }
        if ($cmd -ne 'ocr') {
            Write-JsonLine @{ ok = $false; error = "unknown cmd: $cmd"; pid = $PID }
            continue
        }
        if ($null -eq $engine) {
            Write-JsonLine @{ ok = $false; error = "Windows.Media.Ocr unavailable"; pid = $PID }
            continue
        }
        $sw = [Diagnostics.Stopwatch]::StartNew()
        $bytes = [Convert]::FromBase64String([string]$req.image_b64)
        $stream = [Windows.Storage.Streams.InMemoryRandomAccessStream]::new()
        try {
            $writer = [Windows.Storage.Streams.DataWriter]::new($stream.GetOutputStreamAt(0))
            $writer.WriteBytes($bytes)
            $null = Await-WinRT ($writer.StoreAsync()) ([UInt32])
            $null = Await-WinRT ($writer.FlushAsync()) ([Boolean])
            $writer.DetachStream() | Out-Null
            $writer.Dispose()
            $stream.Seek(0)
            $decoder = Await-WinRT ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $w = [int]$decoder.PixelWidth
            $h = [int]$decoder.PixelHeight
            $bmp = Await-WinRT ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            try {
                $ocrRes = Await-WinRT ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
                $items = @()
                foreach ($ln in $ocrRes.Lines) {
                    $minX = 1e9; $minY = 1e9; $maxX = 0.0; $maxY = 0.0
                    foreach ($wd in $ln.Words) {
                        $r = $wd.BoundingRect
                        if ($r.X -lt $minX) { $minX = $r.X }
                        if ($r.Y -lt $minY) { $minY = $r.Y }
                        if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
                        if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
                    }
                    if ($minX -gt 1e8) { $minX = 0; $minY = 0; $maxX = $w; $maxY = 20 }
                    $items += @{
                        text = [string]$ln.Text
                        x = [Math]::Round($minX, 1)
                        y = [Math]::Round($minY, 1)
                        w = [Math]::Round([Math]::Max(1.0, $maxX - $minX), 1)
                        h = [Math]::Round([Math]::Max(8.0, $maxY - $minY), 1)
                    }
                }
                $sw.Stop()
                Write-JsonLine @{
                    ok = $true
                    items = $items
                    width = $w
                    height = $h
                    elapsed_ms = [Math]::Round($sw.Elapsed.TotalMilliseconds, 2)
                    pid = $PID
                }
            } finally {
                if ($bmp -is [IDisposable]) { $bmp.Dispose() }
            }
        } finally {
            if ($stream -is [IDisposable]) { $stream.Dispose() }
        }
    } catch {
        $msg = $_.Exception.Message
        if ([string]::IsNullOrWhiteSpace($msg)) { $msg = "$_" }
        Write-JsonLine @{ ok = $false; error = $msg; pid = $PID }
    }
}
"""

_ENCODED_WINRT_OCR_CMD = base64.b64encode(_PERSISTENT_WINRT_OCR_PS.encode("utf-16-le")).decode("ascii")


class PersistentWindowsOcrWorker:
    """常驻无窗口 Windows.Media.Ocr (zh-Hans-CN) 子进程兜底器。"""

    def __init__(self, *, request_timeout_sec: float = 20.0) -> None:
        self.request_timeout_sec = float(request_timeout_sec)
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._closed = False

    @property
    def pid(self) -> int | None:
        # UI status must never wait for an in-flight OCR pipe read.
        proc = self._proc
        return proc.pid if proc is not None and proc.poll() is None else None

    def _spawn_locked(self) -> subprocess.Popen[bytes]:
        ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / r"System32\WindowsPowerShell\v1.0\powershell.exe"
        proc = subprocess.Popen(
            [str(ps), "-NoProfile", "-NonInteractive", "-EncodedCommand", _ENCODED_WINRT_OCR_CMD],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self._proc = proc
        return proc

    def _terminate_locked(self, proc: subprocess.Popen[bytes] | None, *, graceful: bool = True) -> None:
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
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            if self._proc is proc:
                self._proc = None

    def _readline_timeout(self, proc: subprocess.Popen[bytes], timeout: float) -> bytes | None:
        box: list[bytes | None] = [None]
        err: list[BaseException | None] = [None]

        def _reader() -> None:
            try:
                assert proc.stdout is not None
                box[0] = proc.stdout.readline()
            except BaseException as exc:  # noqa: BLE001
                err[0] = exc

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            return None
        if err[0] is not None:
            raise err[0]
        return box[0]

    def send_command(self, payload: dict[str, Any], *, timeout_sec: float | None = None) -> dict[str, Any]:
        if os.name != "nt":
            return {"ok": False, "error": "Windows only"}
        timeout = float(timeout_sec if timeout_sec is not None else self.request_timeout_sec)
        data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

        with self._lock:
            if self._closed:
                return {"ok": False, "error": "winrt ocr shut down"}
            for attempt in range(2):
                if self._proc is None or self._proc.poll() is not None:
                    if self._proc is not None:
                        self._terminate_locked(self._proc, graceful=False)
                    self._spawn_locked()

                proc = self._proc
                assert proc is not None and proc.stdin is not None and proc.stdout is not None
                try:
                    proc.stdin.write(data)
                    proc.stdin.flush()
                    raw = self._readline_timeout(proc, timeout)
                except Exception as exc:  # noqa: BLE001
                    self._terminate_locked(proc, graceful=False)
                    if attempt == 0:
                        continue
                    return {"ok": False, "error": str(exc)}

                if not raw:
                    self._terminate_locked(proc, graceful=False)
                    if attempt == 0:
                        continue
                    return {"ok": False, "error": "winrt ocr no response"}

                try:
                    return json.loads(raw.decode("utf-8", errors="ignore").strip())
                except ValueError as exc:
                    self._terminate_locked(proc, graceful=False)
                    if attempt == 0:
                        continue
                    return {"ok": False, "error": f"invalid json: {exc}"}
            return {"ok": False, "error": "winrt ocr failed"}

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            self._terminate_locked(self._proc, graceful=True)


# ---------------------------------------------------------------------------
# 统一 OCR 引擎管理器（Tier 1 RapidOCR 包 -> Tier 1b 本机 RapidOCR -> Tier 2 Windows.Media.Ocr）
# ---------------------------------------------------------------------------
_LIVE_MANAGERS: list[weakref.ReferenceType["OcrEngineManager"]] = []
_LIVE_MANAGERS_LOCK = threading.Lock()


def _atexit_shutdown_ocr() -> None:
    with _LIVE_MANAGERS_LOCK:
        refs = list(_LIVE_MANAGERS)
        _LIVE_MANAGERS.clear()
    for ref in refs:
        mgr = ref()
        if mgr is not None:
            try:
                mgr.shutdown()
            except Exception:
                pass


atexit.register(_atexit_shutdown_ocr)


def _encode_pil_fast_png(pil_img: Image.Image) -> bytes:
    buf = io.BytesIO()
    im = pil_img.convert("RGB") if pil_img.mode not in ("L", "RGB") else pil_img
    # compress_level=1 极快（<1ms），通过管道本地内存传输无需高压缩
    im.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


class FullPageRead:
    """One decode's local hand-off from the page map to the detail classifier.

    Both previously read the same full RGB image with the same parameters.
    Neither is a second vote. Never expose the raw reply to the sheet cache.
    """
    def __init__(self, rec, token):
        self.owner = rec
        self.token = token
        self.thread = threading.current_thread()
        self.saved = None
        self.reused = False

    def _key(self, mgr, rec):
        from .ocr_schedule import CONTEXT
        lane = getattr(CONTEXT, "lane", None)
        if (rec is not self.owner or self.token.is_cancelled or self.thread is not threading.current_thread()
                or not lane or not lane.worker or lane.pool.failed_until > time.monotonic()
                or not rec.file_sha256 or not rec.page_id or not rec.tracking_no):
            return None
        revision = mgr.cache_identity()
        worker = lane.worker
        pid = worker.pid
        if pid and worker.worker_exe == mgr._pack_exe:
            return (rec.file_sha256, rec.page_id, rec.page_index, rec.tracking_no,
                    mgr, revision, id(worker), pid)

    @staticmethod
    def _valid(result, size, number):
        return (result.ok and not result.error and not result.from_cache
                and result.engine_id == "rapidocr_pack" and (result.width, result.height) == size
                and 0 < len(result.items) <= 64
                and all(b.text.strip() and .98 <= b.score <= 1 and b.width > 0 and b.height > 0
                        and 0 <= b.x < b.x + b.width <= size[0]
                        and 0 <= b.y < b.y + b.height <= size[1] for b in result.items)
                and [b.text.strip() for b in result.items if re.fullmatch(
                    r"[A-Za-z]{0,4}\d{9,22}", b.text.strip())] == [number])

    def read(self, rec, im, *, capture):
        from hashlib import sha256
        mgr = get_default_ocr_manager()
        prior, self.saved = self.saved, None
        self.reused = False
        raw = _encode_pil_fast_png(im)
        args = dict(use_cls=False, max_side_len=1600, allow_winrt_fallback=False, verbatim=True)
        key = self._key(mgr, rec) if im.mode == "RGB" else None
        # Hash the exact encoded input already needed by the worker. No pixel copy.
        signature = (key, im.size, im.mode, sha256(raw).digest(), args) if key else None
        if (not capture and prior and signature and signature == prior[0]
                and self._valid(prior[1], im.size, rec.tracking_no)
                and self._key(mgr, rec) == key):
            self.reused = True
            return prior[1]
        result = mgr.recognize_image_bytes(raw, **args)
        if (capture and key and self._valid(result, im.size, rec.tracking_no)
                and self._key(mgr, rec) == key):
            self.saved = signature, result
        return result


class OcrEngineManager:
    """全局单例高速 OCR 管理器：分层探测、常驻复用、LRU 缓存、性能埋点与 0 僵尸回收。"""

    def __init__(self, *, max_cache_size: int = 256) -> None:
        self._lock = threading.RLock()
        self._pack_worker: PersistentRapidOcrPackWorker | None = None
        self._pack_dir: Path | None = None
        self._pack_exe: Path | None = None
        self.candidate = None
        self._local_rapid_engine: Any = None
        self._local_rapid_checked = False
        self._winrt_worker: PersistentWindowsOcrWorker | None = None
        self._winrt_available: bool | None = None

        self._max_cache_size = max(16, int(max_cache_size))
        self._cache: OrderedDict[tuple[str, int, str], Any] = OrderedDict()
        self._proofs = OrderedDict()
        self._revision = None
        self._epoch = 0
        self._model_index = None

        self.pack_failures = 0
        self._call_count: int = 0
        self._total_ms: float = 0.0
        self._cache_hits: int = 0
        self._blank_skips: int = 0

        with _LIVE_MANAGERS_LOCK:
            _LIVE_MANAGERS.append(weakref.ref(self))

    def switch_candidate(self, choice):
        with self._lock:
            previous = self.candidate
            if previous is choice:
                return
            self.candidate = choice
            self.detect_engine(refresh=True)
        if previous:
            previous[0].cleanup()

    def _probe_winrt_available(self, *, force: bool = False) -> bool:
        if os.name != "nt":
            return False
        if self._winrt_available is not None and not force:
            return self._winrt_available
        # 环境变量禁用（用于测试降级路径）
        if os.environ.get("SHUNDAN_DISABLE_WINRT_OCR", "").strip() == "1":
            self._winrt_available = False
            return False
        try:
            ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / r"System32\WindowsPowerShell\v1.0\powershell.exe"
            out = subprocess.run(
                [
                    str(ps),
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null; "
                    "$langs = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages; "
                    "if ($langs | Where-Object { $_.LanguageTag -like 'zh-Hans*' -or $_.LanguageTag -eq 'zh-CN' }) { 'ZH_OK' } "
                    "elseif ($langs.Count -gt 0) { 'ANY_OK' } else { 'NONE' }",
                ],
                capture_output=True,
                text=True,
                timeout=6.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            txt = (out.stdout or "").strip()
            self._winrt_available = txt in ("ZH_OK", "ANY_OK")
        except Exception:
            self._winrt_available = False
        return bool(self._winrt_available)

    def detect_engine(self, *, refresh: bool = False, check_winrt: bool = False) -> OcrEngineStatus:
        """快速检测当前可用 OCR 引擎与统计指标（默认不拉起 PowerShell，0 阻塞）。"""
        with self._lock:
            pack_dir, pack_exe = find_ocr_pack_worker()
            if self.candidate:
                selected = self.candidate[1]
                if selected.is_file():
                    pack_dir, pack_exe = selected.parent, selected
                else:
                    old,self.candidate=self.candidate,None
                    if self._pack_worker:
                        self._pack_worker.shutdown()
                        self._pack_worker=None
                    old[0].cleanup()
            if refresh or pack_exe != self._pack_exe:
                self._revision = None
                self._epoch += 1
                self._cache.clear()
                self._proofs.clear()
            if pack_exe is not None and (refresh or self._pack_exe != pack_exe):
                if self._pack_worker is not None and (refresh or self._pack_exe != pack_exe):
                    self._pack_worker.shutdown()
                    self._pack_worker = None
                self._pack_dir = pack_dir
                self._pack_exe = pack_exe
            elif pack_exe is None:
                if self._pack_worker is not None:
                    self._pack_worker.shutdown()
                    self._pack_worker = None
                self._pack_dir = None
                self._pack_exe = None

            avg_ms = round(self._total_ms / self._call_count, 1) if self._call_count > 0 else 0.0

            if self._pack_exe is not None:
                wpid = self._pack_worker.pid if self._pack_worker is not None else None
                return OcrEngineStatus(
                    available=True,
                    engine_id="rapidocr_pack",
                    engine_label="RapidOCR 增强包 · 运行失败" if self.pack_failures else "RapidOCR 高速增强包",
                    pack_dir=str(self._pack_dir or ""),
                    worker_exe=str(self._pack_exe),
                    worker_running=wpid is not None,
                    worker_pid=wpid,
                    call_count=self._call_count,
                    avg_ms=avg_ms,
                    cache_hits=self._cache_hits,
                    blank_skips=self._blank_skips,
                    detail=(f"离线包已安装，最近连续 {self.pack_failures} 次执行失败或超时，请到识别设置做本机自测"
                            if self.pack_failures else "离线包已安装 · 运行状态请用本机自测"),
                )

            if is_local_rapidocr_installed():
                return OcrEngineStatus(
                    available=True,
                    engine_id="rapidocr_local",
                    engine_label="RapidOCR 内置模块",
                    call_count=self._call_count,
                    avg_ms=avg_ms,
                    cache_hits=self._cache_hits,
                    blank_skips=self._blank_skips,
                    detail="Python 环境已安装 rapidocr-onnxruntime",
                )

            winrt_ok = self._probe_winrt_available(force=refresh) if (check_winrt or self._winrt_available is not None) else False
            if winrt_ok:
                wpid = self._winrt_worker.pid if self._winrt_worker is not None else None
                return OcrEngineStatus(
                    available=True,
                    engine_id="windows_ocr",
                    engine_label="Windows 原生 OCR",
                    worker_running=wpid is not None,
                    worker_pid=wpid,
                    call_count=self._call_count,
                    avg_ms=avg_ms,
                    cache_hits=self._cache_hits,
                    blank_skips=self._blank_skips,
                    detail="零包体兜底（Windows.Media.Ocr zh-Hans-CN）；放入 ocr_pack 可升级高速增强包",
                )

            return OcrEngineStatus(
                available=False,
                engine_id="none",
                engine_label="未安装",
                call_count=self._call_count,
                avg_ms=avg_ms,
                cache_hits=self._cache_hits,
                blank_skips=self._blank_skips,
                detail="未检测到 ocr_pack 增强包（将自动走矢量文字层 + 条码识别）",
            )

    def probe_live(self) -> OcrEngineStatus:
        """实测探测并验证当前最佳 OCR 引擎（供设置页「一键检测 OCR」使用）。"""
        status = self.detect_engine(refresh=True, check_winrt=True)
        with self._lock:
            if status.engine_id == "rapidocr_pack" and self._pack_exe is not None:
                if self._pack_worker is None:
                    self._pack_worker = PersistentRapidOcrPackWorker(self._pack_exe)
                t0 = time.perf_counter()
                resp = self._pack_worker.send_command({"cmd": "ping", "warmup": True}, timeout_sec=25.0)
                dt = round((time.perf_counter() - t0) * 1000.0, 1)
                self.pack_failures=0 if resp.get("ok") else self.pack_failures+1
                if resp.get("ok"):
                    status.engine_label="RapidOCR 高速增强包"
                    status.worker_running = True
                    status.worker_pid = resp.get("pid")
                    status.detail = f"RapidOCR 独立增强包自检通过（预热耗时 {dt} ms，PID {resp.get('pid')}）"
                else:
                    status.available = False
                    status.detail = f"增强包启动失败：{resp.get('error', 'unknown')}"
            elif status.engine_id == "windows_ocr":
                if self._winrt_worker is None:
                    self._winrt_worker = PersistentWindowsOcrWorker()
                resp = self._winrt_worker.send_command({"cmd": "ping"}, timeout_sec=12.0)
                if resp.get("ok"):
                    status.worker_running = True
                    status.worker_pid = resp.get("pid")
                    status.detail = f"Windows 原生 OCR 就绪（语言 {resp.get('lang') or '默认'}）"
                else:
                    status.available = False
                    status.engine_id = "none"
                    status.engine_label = "未安装"
                    status.detail = f"Windows 原生 OCR 不可用：{resp.get('error', '')}"
        return status

    def cache_identity(self):
        # File metadata is cheap to recheck. A replacement, refresh, model
        # set or path change retires the old session and all derived evidence.
        with self._lock:
            root = _pack_override()
            if self._revision is None or self._revision[0] != root or not self._pack_exe or not self._pack_exe.is_file():
                status = self.detect_engine()
                self._engine_name = status.engine_id
            rev = [root,self._engine_name,self._pack_exe]
            if self._pack_exe:
                base = self._pack_exe.parent/"_internal"/"rapidocr_onnxruntime"
                models = base/"models"
                try:
                    directory_stamp = (models, os.stat(models).st_mtime_ns)
                except FileNotFoundError:
                    directory_stamp = (models, None)
                if not self._model_index or self._model_index[0]!=directory_stamp:
                    self._model_index = (directory_stamp, tuple(sorted(models.glob("*.onnx"))))
                for path in (self._pack_exe, base/"config.yaml", *self._model_index[1]):
                    try:
                        info = path.stat()
                        rev.append((path.name, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
                    except FileNotFoundError:
                        rev.append((path.name,None))
            identity = tuple(rev)
            if self._revision is not None and self._revision != identity:
                self._epoch += 1
                self._cache.clear()
                self._proofs.clear()
                if self._pack_worker:
                    self._pack_worker.shutdown()
                    self._pack_worker = None
            self._revision = identity
            return identity,self._epoch

    def record_blank_skip(self) -> None:
        with self._lock:
            self._blank_skips += 1

    def cache_get(self, key: tuple[str, int, str]) -> Any | None:
        with self._lock:
            val = self._cache.get(key)
            if val is not None:
                self._cache.move_to_end(key)
                self._cache_hits += 1
            return val

    def cache_put(self, key: tuple[str, int, str], value: Any) -> None:
        with self._lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_cache_size:
                self._cache.popitem(last=False)

    def remember_evidence(self, digest, page, policy, proof):
        key=(digest,page,policy)
        with self._lock:
            self._proofs[key]=(time.monotonic(),proof)
            self._proofs.move_to_end(key)
            while len(self._proofs)>16:
                self._proofs.popitem(last=False)

    def evidence(self, digest, page):
        self.cache_identity()
        with self._lock:
            for key in reversed(self._proofs):
                stamp,value=self._proofs[key]
                if key[:2]==(digest,page) and time.monotonic()-stamp<300:
                    return value
        return None

    def release_pages(self, pages):
        with self._lock:
            for store in (self._cache, self._proofs):
                for key in list(store):
                    if key[:2] in pages:
                        del store[key]

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
            self._proofs.clear()
            self._epoch += 1

    def recognize_pil(
        self,
        pil_img: Image.Image,
        *,
        use_cls: bool = False,
        max_side_len: int = 960,
        allow_winrt_fallback: bool = True,
        verbatim: bool = False,
    ) -> OcrRunResult:
        """对单个裁剪 ROI 图像执行高速 OCR（自动选择 Tier 1 RapidOCR 包 -> 本地 RapidOCR -> Tier 2 Windows OCR）。"""
        png_bytes = _encode_pil_fast_png(pil_img)
        return self.recognize_image_bytes(
            png_bytes,
            use_cls=use_cls,
            max_side_len=max_side_len,
            allow_winrt_fallback=allow_winrt_fallback,
            verbatim=verbatim,
        )

    def recognize_image_bytes(
        self,
        img_bytes: bytes,
        *,
        use_cls: bool = False,
        max_side_len: int = 960,
        allow_winrt_fallback: bool = True,
        verbatim: bool = False,
    ) -> OcrRunResult:
        t0 = time.perf_counter()
        # 1. 优先独立 ocr_pack RapidOCR 常驻子进程
        with self._lock:
            if self._pack_exe is None:
                self._pack_dir, self._pack_exe = find_ocr_pack_worker()
            pack_exe = self._pack_exe
            from .ocr_schedule import CONTEXT
            lane = getattr(CONTEXT, "lane", None)
            if pack_exe is not None and lane:
                worker = lane.open(pack_exe)
            elif pack_exe is not None:
                if self._pack_worker is None or self._pack_worker.worker_exe != pack_exe:
                    if self._pack_worker is not None:
                        self._pack_worker.shutdown()
                    self._pack_worker = PersistentRapidOcrPackWorker(pack_exe)
                worker = self._pack_worker

        if pack_exe is not None:
            try:
                if self.candidate and self.candidate[1]==pack_exe and worker.pid is None:
                    from .ocr_choice import NAME, MODEL, MODEL_SIZE, checked
                    model = pack_exe.parent/"_internal"/"rapidocr_onnxruntime"/"models"/NAME
                    if model.stat().st_size!=MODEL_SIZE or not checked(model.read_bytes(),MODEL):
                        raise ValueError("检测模型损坏")
                resp = worker.send_command({
                    "cmd": "ocr",
                    "image_b64": base64.b64encode(img_bytes).decode("ascii"),
                    "use_cls": bool(use_cls),
                    "max_side_len": int(max_side_len),
                })
            except (OSError, ValueError, TimeoutError):
                # Missing DLLs, blocked execution or an unavailable temp directory.
                resp = {"ok": False}
            dt = round((time.perf_counter() - t0) * 1000.0, 2)
            with self._lock:
                successful=resp.get("ok") and (not lane or resp.get("pid")==worker.pid)
                self.pack_failures=0 if successful else self.pack_failures+1
            if lane:
                if resp.get("ok") and resp.get("pid") == worker.pid:
                    lane.pool.started.add(lane.index)
                else:
                    lane.pool.fault()
                    lane.close()
                    # Retry through the independent standard engine only once.
                    CONTEXT.lane = None
                    try:
                        return self.recognize_image_bytes(img_bytes, use_cls=use_cls, max_side_len=max_side_len,
                                                          allow_winrt_fallback=allow_winrt_fallback, verbatim=verbatim)
                    finally:
                        CONTEXT.lane = lane
            if resp.get("ok"):
                items: list[OcrTextItem] = []
                for raw in resp.get("items") or []:
                    txt = str(raw.get("text") or "")
                    if not verbatim:
                        txt = txt.strip()
                    if not txt.strip():
                        continue
                    box = raw.get("box") or []
                    xs = [float(pt[0]) for pt in box] if box else [0.0]
                    ys = [float(pt[1]) for pt in box] if box else [0.0]
                    ox = min(xs)
                    oy = min(ys)
                    w = max(1.0, max(xs) - ox)
                    h = max(8.0, max(ys) - oy)
                    items.append(OcrTextItem(text=txt, x=ox, y=oy, width=w, height=h, score=float(raw.get("score", 1.0))))
                elapsed = float(resp.get("elapsed_ms") or dt)
                with self._lock:
                    self._call_count += 1
                    self._total_ms += elapsed
                return OcrRunResult(
                    ok=True,
                    items=items,
                    width=int(resp.get("width") or 0),
                    height=int(resp.get("height") or 0),
                    elapsed_ms=elapsed,
                    engine_id="rapidocr_pack",
                )

            with self._lock:
                if self.candidate and self.candidate[1] == pack_exe:
                    self.switch_candidate(None)
                switched = self._pack_exe != pack_exe
            if switched:
                return self.recognize_image_bytes(img_bytes, use_cls=use_cls, max_side_len=max_side_len,
                                                  allow_winrt_fallback=allow_winrt_fallback, verbatim=verbatim)

        # 2. 本机 Python rapidocr-onnxruntime 兜底
        if is_local_rapidocr_installed():
            with self._lock:
                if not self._local_rapid_checked:
                    self._local_rapid_checked = True
                    try:
                        from rapidocr_onnxruntime import RapidOCR

                        self._local_rapid_engine = RapidOCR(intra_op_num_threads=1, inter_op_num_threads=1, det_limit_type="max")
                    except Exception:
                        self._local_rapid_engine = None
                eng = self._local_rapid_engine
            if eng is not None:
                try:
                    im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
                    w, h = im.size
                    res, _ = eng(im)
                    dt = round((time.perf_counter() - t0) * 1000.0, 2)
                    items = []
                    for entry in res or []:
                        box, txt, sc = entry[0], str(entry[1] or ""), float(entry[2])
                        if not verbatim:
                            txt = txt.strip()
                        if not txt.strip():
                            continue
                        xs = [float(pt[0]) for pt in box]
                        ys = [float(pt[1]) for pt in box]
                        items.append(
                            OcrTextItem(
                                text=txt,
                                x=min(xs),
                                y=min(ys),
                                width=max(1.0, max(xs) - min(xs)),
                                height=max(8.0, max(ys) - min(ys)),
                                score=sc,
                            )
                        )
                    with self._lock:
                        self._call_count += 1
                        self._total_ms += dt
                    return OcrRunResult(ok=True, items=items, width=w, height=h, elapsed_ms=dt, engine_id="rapidocr_local")
                except Exception:
                    pass

        # 3. Tier 2 零包体 Windows.Media.Ocr (zh-Hans-CN) 兜底
        if allow_winrt_fallback and self._probe_winrt_available():
            with self._lock:
                if self._winrt_worker is None:
                    self._winrt_worker = PersistentWindowsOcrWorker()
                w_worker = self._winrt_worker
            resp = w_worker.send_command(
                {
                    "cmd": "ocr",
                    "image_b64": base64.b64encode(img_bytes).decode("ascii"),
                }
            )
            dt = round((time.perf_counter() - t0) * 1000.0, 2)
            if resp.get("ok"):
                items = []
                for raw in resp.get("items") or []:
                    txt = str(raw.get("text") or "")
                    if not verbatim:
                        txt = clean_winrt_ocr_text(txt)
                    if not txt.strip():
                        continue
                    items.append(
                        OcrTextItem(
                            text=txt,
                            x=float(raw.get("x", 0.0)),
                            y=float(raw.get("y", 0.0)),
                            width=float(raw.get("w", 20.0)),
                            height=float(raw.get("h", 12.0)),
                            score=0.85,
                        )
                    )
                elapsed = float(resp.get("elapsed_ms") or dt)
                with self._lock:
                    self._call_count += 1
                    self._total_ms += elapsed
                return OcrRunResult(
                    ok=True,
                    items=items,
                    width=int(resp.get("width") or 0),
                    height=int(resp.get("height") or 0),
                    elapsed_ms=elapsed,
                    engine_id="windows_ocr",
                )

        return OcrRunResult(ok=False, items=[], elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2), engine_id="none", error="no ocr engine available")

    def shutdown(self) -> None:
        with self._lock:
            if self._pack_worker is not None:
                self._pack_worker.shutdown()
                self._pack_worker = None
            if self._winrt_worker is not None:
                self._winrt_worker.shutdown()
                self._winrt_worker = None
            if self.candidate:
                self.candidate[0].cleanup()
                self.candidate = self._pack_exe = self._pack_dir = None


_DEFAULT_OCR_LOCK = threading.Lock()
_DEFAULT_OCR_MGR: OcrEngineManager | None = None


def get_default_ocr_manager() -> OcrEngineManager:
    global _DEFAULT_OCR_MGR
    with _DEFAULT_OCR_LOCK:
        if _DEFAULT_OCR_MGR is None:
            _DEFAULT_OCR_MGR = OcrEngineManager()
        return _DEFAULT_OCR_MGR


def get_ocr_status(*, refresh: bool = False, check_winrt: bool = False) -> OcrEngineStatus:
    return get_default_ocr_manager().detect_engine(refresh=refresh, check_winrt=check_winrt)


def probe_ocr_engine() -> OcrEngineStatus:
    return get_default_ocr_manager().probe_live()


def shutdown_default_ocr_manager() -> None:
    global _DEFAULT_OCR_MGR
    with _DEFAULT_OCR_LOCK:
        mgr = _DEFAULT_OCR_MGR
        _DEFAULT_OCR_MGR = None
    if mgr is not None:
        mgr.shutdown()
