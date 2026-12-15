"""顺单聚合打印台 — 独立额外 OCR 增强包常驻子进程入口（ocr_pack\\shundan_ocr_worker.exe）。

设计要点：
1. 独立打包在 ocr_pack\\（--onedir，零 _MEI* 解压、零 C 盘写入、即插即用）；
2. 通过 stdin/stdout 单行 UTF-8 JSON-RPC 循环常驻内存，PP-OCRv4 mobile 模型仅首次热加载一次，
   后续 ROI 局部裁剪识别毫秒级返回；
3. 支持空闲超时自动优雅退出 + stdin 断开即刻退出 + quit 指令退出，杜绝僵尸进程；
4. 严格零 PII 落盘：仅在内存中处理输入图像并返回结构化文本框，不写任何日志或临时文件。
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import sys
import threading
import time
from typing import Any


def _write_json(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


class _LazyRapidOcrRunner:
    def __init__(self, *, threads: int | None = None) -> None:
        cpu = os.cpu_count() or 4
        self._threads = int(threads) if threads and threads > 0 else max(2, min(4, cpu // 2))
        self._engine: Any = None
        self._init_ms: float = 0.0

    def ensure_loaded(self) -> Any:
        if self._engine is not None:
            return self._engine
        t0 = time.perf_counter()
        from rapidocr_onnxruntime import RapidOCR

        # 优先使用轻量高速参数：关闭不必要方向分类（由调用方按需开启）、限定最优 CPU 线程数
        try:
            self._engine = RapidOCR(
                intra_op_num_threads=self._threads,
                inter_op_num_threads=1,
                use_angle_cls=False,
            )
        except TypeError:
            self._engine = RapidOCR()
        self._init_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return self._engine

    def run_ocr(
        self,
        img_bytes: bytes,
        *,
        use_cls: bool = False,
        max_side_len: int = 960,
    ) -> dict[str, Any]:
        import numpy as np
        from PIL import Image

        t0 = time.perf_counter()
        engine = self.ensure_loaded()

        im = Image.open(io.BytesIO(img_bytes))
        im.load()
        if im.mode != "RGB":
            im = im.convert("RGB")
        orig_w, orig_h = im.size
        scale = 1.0
        if max_side_len > 0 and max(orig_w, orig_h) > max_side_len:
            scale = float(max_side_len) / float(max(orig_w, orig_h))
            im = im.resize(
                (max(1, int(round(orig_w * scale))), max(1, int(round(orig_h * scale)))),
                Image.Resampling.BILINEAR,
            )

        arr = np.array(im)
        # RapidOCR 接受 RGB/BGR numpy 数组（OpenCV 通道顺序 BGR）
        bgr = arr[:, :, ::-1].copy()
        try:
            result, _elapse = engine(bgr, use_det=True, use_cls=bool(use_cls), use_rec=True)
        except TypeError:
            result, _elapse = engine(bgr)

        items: list[dict[str, Any]] = []
        inv_scale = (1.0 / scale) if scale > 0 else 1.0
        if result:
            for entry in result:
                if not entry or len(entry) < 3:
                    continue
                box, text, score = entry[0], entry[1], entry[2]
                txt = str(text or "").strip()
                if not txt:
                    continue
                try:
                    sc = float(score)
                except (TypeError, ValueError):
                    sc = 0.0
                norm_box = [[round(float(pt[0]) * inv_scale, 1), round(float(pt[1]) * inv_scale, 1)] for pt in box]
                items.append({"text": txt, "box": norm_box, "score": round(sc, 4)})

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "items": items,
            "width": orig_w,
            "height": orig_h,
            "elapsed_ms": elapsed_ms,
            "init_ms": self._init_ms,
            "pid": os.getpid(),
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ShunDan Persistent RapidOCR Worker")
    parser.add_argument("--idle-timeout", type=float, default=300.0, help="Idle timeout in seconds (0=disable)")
    parser.add_argument("--threads", type=int, default=0, help="ONNX intra-op thread count")
    parser.add_argument("--probe", action="store_true", help="Print engine probe info and exit")
    args = parser.parse_args(argv)

    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="ignore")
        sys.stdout.reconfigure(encoding="utf-8", errors="ignore")
    except Exception:
        pass

    runner = _LazyRapidOcrRunner(threads=args.threads)

    if args.probe:
        try:
            runner.ensure_loaded()
            _write_json({"ok": True, "engine": "rapidocr_pack", "ready": True, "init_ms": runner._init_ms, "pid": os.getpid()})
            return 0
        except Exception as exc:
            _write_json({"ok": False, "engine": "rapidocr_pack", "ready": False, "error": str(exc), "pid": os.getpid()})
            return 1

    last_active = [time.monotonic()]
    stop_flag = [False]

    if args.idle_timeout and args.idle_timeout > 0:
        def _watchdog() -> None:
            while not stop_flag[0]:
                time.sleep(min(5.0, max(0.5, args.idle_timeout / 4.0)))
                if not stop_flag[0] and (time.monotonic() - last_active[0]) >= args.idle_timeout:
                    os._exit(0)

        t = threading.Thread(target=_watchdog, daemon=True)
        t.start()

    try:
        while True:
            raw_line = sys.stdin.readline()
            if not raw_line:
                break
            last_active[0] = time.monotonic()
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError as exc:
                _write_json({"ok": False, "error": f"invalid json: {exc}", "pid": os.getpid()})
                continue

            cmd = str(req.get("cmd") or "").strip().lower()
            if cmd == "quit":
                _write_json({"ok": True, "bye": True, "pid": os.getpid()})
                break
            if cmd == "ping":
                if req.get("warmup"):
                    try:
                        runner.ensure_loaded()
                    except Exception as exc:
                        _write_json({"ok": False, "pong": False, "error": str(exc), "pid": os.getpid()})
                        continue
                _write_json(
                    {
                        "ok": True,
                        "pong": True,
                        "engine": "rapidocr_pack",
                        "loaded": runner._engine is not None,
                        "init_ms": runner._init_ms,
                        "pid": os.getpid(),
                    }
                )
                continue
            if cmd != "ocr":
                _write_json({"ok": False, "error": f"unknown cmd: {cmd}", "pid": os.getpid()})
                continue

            try:
                b64 = req.get("image_b64")
                img_path = req.get("image_path")
                if b64:
                    img_bytes = base64.b64decode(b64)
                elif img_path and os.path.isfile(img_path):
                    with open(img_path, "rb") as f:
                        img_bytes = f.read()
                else:
                    _write_json({"ok": False, "error": "missing image_b64 or image_path", "pid": os.getpid()})
                    continue

                resp = runner.run_ocr(
                    img_bytes,
                    use_cls=bool(req.get("use_cls", False)),
                    max_side_len=int(req.get("max_side_len", 960) or 960),
                )
                _write_json(resp)
            except Exception as exc:
                _write_json({"ok": False, "error": f"{type(exc).__name__}: {exc}", "pid": os.getpid()})
    finally:
        stop_flag[0] = True
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
