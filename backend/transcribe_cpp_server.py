# -*- coding: utf-8 -*-
"""Local OpenAI-compatible + native-streaming STT server for ``transcribe.cpp``.

Loads a GGUF checkpoint supported by ``handy-computer/transcribe.cpp`` (such as
``Voxtral-Mini-4B-Realtime-2602-Q6_K.gguf``) on Vulkan/CPU and serves:

- ``GET  /health``
- ``GET  /v1/models``
- ``POST /v1/models/unload`` / ``POST /v1/tasks/unload_all_models``
- ``POST /v1/audio/transcriptions`` (OpenAI multipart WAV/audio, optional ``stream=true``)
- ``POST /v1/audio/transcriptions/live`` (full-duplex HTTP chunked 16 kHz s16le PCM
  in, real-time SSE ``transcript.text.partial`` / ``transcript.text.done`` out)

Using raw ASGI for ``/live`` avoids Starlette's ``StreamingResponse`` disconnect
watcher consuming ``receive()`` frames before the streaming handler reads them.
"""
from __future__ import annotations

import argparse
import array
import asyncio
import json
import logging
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
import uvicorn

from .paths import DATA_ROOT, ffmpeg_path, models_root, resolve_user_path

logger = logging.getLogger("transcribe_cpp_server")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18251
DEFAULT_MODEL_REL = Path("Voxtral-Mini") / "Voxtral-Mini-4B-Realtime-2602-Q6_K.gguf"
DEFAULT_MODEL_ID = "voxtral-mini-4b-realtime-2602-q6_k"
DEFAULT_IDLE_UNLOAD_MS = 120000
TARGET_SAMPLE_RATE = 16000


def transcribe_cpp_dir() -> Path:
    """Locate the extracted ``transcribe.cpp`` runtime (DLLs + Python bindings)."""
    env = os.getenv("TRANSCRIBE_CPP_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return DATA_ROOT / "transcribe-cpp"


def find_native_lib_dir(base: Optional[Path] = None) -> Optional[Path]:
    """Return the directory holding ``transcribe.dll`` / ``libtranscribe.so``."""
    root = base or transcribe_cpp_dir()
    lib_name = "transcribe.dll" if os.name == "nt" else (
        "libtranscribe.dylib" if sys.platform == "darwin" else "libtranscribe.so"
    )
    lib_root = root / "lib"
    if not lib_root.is_dir():
        return None
    for hit in sorted(lib_root.rglob(lib_name)):
        if hit.is_file():
            return hit.parent
    return None


def is_runtime_available() -> bool:
    """True when ``transcribe.cpp`` native library or preinstalled module is usable."""
    if find_native_lib_dir() is not None:
        return True
    try:
        import transcribe_cpp  # noqa: F401
        return True
    except Exception:
        return False


def default_model_path() -> Optional[Path]:
    """Resolve the default local GGUF checkpoint for ``transcribe.cpp``."""
    env = os.getenv("TRANSCRIBE_MODEL_PATH", "").strip()
    if env:
        p = resolve_user_path(env)
        if p and p.is_file():
            return p
    cand = models_root() / DEFAULT_MODEL_REL
    if cand.is_file():
        return cand
    folder = models_root() / "Voxtral-Mini"
    if folder.is_dir():
        ggufs = sorted(folder.glob("*.gguf"))
        if ggufs:
            return ggufs[0]
    return cand


def _load_transcribe_cpp():
    """Configure DLL paths and import ``transcribe_cpp``."""
    base = transcribe_cpp_dir()
    lib_dir = find_native_lib_dir(base)
    if lib_dir is not None:
        lib_name = "transcribe.dll" if os.name == "nt" else (
            "libtranscribe.dylib" if sys.platform == "darwin" else "libtranscribe.so"
        )
        os.environ.setdefault("TRANSCRIBE_LIBRARY", str(lib_dir / lib_name))
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(str(lib_dir))
    py_dir = base / "py"
    if py_dir.is_dir() and str(py_dir) not in sys.path:
        sys.path.insert(0, str(py_dir))
    import transcribe_cpp  # type: ignore
    return transcribe_cpp


def s16le_bytes_to_f32(pcm_bytes: bytes, remainder: bytes = b"") -> Tuple[array.array, bytes]:
    """Convert raw s16le mono bytes into normalized float32 ``array('f')`` samples."""
    buf = remainder + pcm_bytes
    usable = len(buf) & ~1
    if usable <= 0:
        return array.array("f"), buf
    s16 = array.array("h")
    s16.frombytes(buf[:usable])
    if sys.byteorder == "big":
        s16.byteswap()
    out = array.array("f", (s / 32768.0 for s in s16))
    return out, buf[usable:]


def _resample_linear(samples: List[float], src_rate: int, dst_rate: int) -> array.array:
    """Lightweight linear resampler fallback when FFmpeg is not installed."""
    if not samples or src_rate <= 0 or src_rate == dst_rate:
        return array.array("f", samples)
    ratio = src_rate / float(dst_rate)
    n_out = max(1, int(len(samples) / ratio))
    out = array.array("f")
    last = len(samples) - 1
    for i in range(n_out):
        pos = i * ratio
        idx = int(pos)
        if idx >= last:
            out.append(samples[last])
        else:
            frac = pos - idx
            out.append(samples[idx] * (1.0 - frac) + samples[idx + 1] * frac)
    return out


def _decode_with_ffmpeg(raw_bytes: bytes, suffix: str) -> array.array:
    ff = ffmpeg_path()
    if ff is None:
        raise RuntimeError("需要 ffmpeg 将音频转码为 16 kHz mono PCM")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    with tempfile.NamedTemporaryFile(suffix=suffix or ".bin", delete=False) as tf:
        tf.write(raw_bytes)
        tmp_path = tf.name
    try:
        proc = subprocess.run(
            [
                str(ff), "-nostdin", "-hide_banner", "-loglevel", "error",
                "-i", tmp_path,
                "-ar", str(TARGET_SAMPLE_RATE), "-ac", "1", "-f", "s16le", "pipe:1",
            ],
            capture_output=True,
            timeout=60,
            creationflags=flags,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip()
            raise RuntimeError(f"ffmpeg 解码失败: {err[:200]}")
        samples, _ = s16le_bytes_to_f32(proc.stdout)
        return samples
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def decode_audio_to_f32_16k(raw_bytes: bytes, filename: str = "audio.wav") -> array.array:
    """Decode WAV or general audio bytes into 16 kHz mono float32 PCM."""
    if not raw_bytes:
        return array.array("f")
    if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        try:
            import io
            with wave.open(io.BytesIO(raw_bytes), "rb") as w:
                ch = w.getnchannels()
                sw = w.getsampwidth()
                sr = w.getframerate()
                frames = w.readframes(w.getnframes())
            if sw == 2 and ch >= 1:
                s16 = array.array("h")
                s16.frombytes(frames[: len(frames) & ~1])
                if sys.byteorder == "big":
                    s16.byteswap()
                if ch == 1 and sr == TARGET_SAMPLE_RATE:
                    return array.array("f", (s / 32768.0 for s in s16))
                if ch == 1:
                    mono = [s / 32768.0 for s in s16]
                else:
                    inv = 1.0 / (32768.0 * ch)
                    mono = [
                        sum(s16[i + c] for c in range(ch)) * inv
                        for i in range(0, len(s16) - ch + 1, ch)
                    ]
                if sr == TARGET_SAMPLE_RATE:
                    return array.array("f", mono)
                if ffmpeg_path() is not None:
                    return _decode_with_ffmpeg(raw_bytes, ".wav")
                return _resample_linear(mono, sr, TARGET_SAMPLE_RATE)
        except wave.Error:
            pass
    ext = Path(filename or "audio.wav").suffix or ".wav"
    return _decode_with_ffmpeg(raw_bytes, ext)


class TranscribeModelManager:
    """Thread-safe lazy loader, compute serializer, and idle unloader."""

    def __init__(
        self,
        model_path: Path,
        *,
        model_id: str = DEFAULT_MODEL_ID,
        backend: str = "vulkan",
        default_language: str = "",
        idle_unload_ms: int = DEFAULT_IDLE_UNLOAD_MS,
        lazy_load: bool = True,
    ) -> None:
        self.model_path = model_path
        self.model_id = model_id
        self.backend = backend
        self.default_language = default_language.strip()
        self.idle_unload_ms = max(0, int(idle_unload_ms))
        self._lock = threading.RLock()
        self._compute_lock = threading.Lock()
        self._tc = None
        self._model = None
        self._arch = ""
        self._variant = ""
        self._supports_streaming = False
        self._last_used = 0.0
        self._stop_event = threading.Event()
        self._watchdog: Optional[threading.Thread] = None

        if not self.model_path.is_file():
            raise FileNotFoundError(f"模型文件不存在: {self.model_path}")
        if not lazy_load:
            self.ensure_loaded()
        if self.idle_unload_ms > 0:
            self._watchdog = threading.Thread(
                target=self._idle_loop, name="transcribe-idle-watchdog", daemon=True,
            )
            self._watchdog.start()

    def _idle_loop(self) -> None:
        while not self._stop_event.wait(5.0):
            if self._model is None:
                continue
            elapsed_ms = (time.monotonic() - self._last_used) * 1000.0
            if elapsed_ms >= self.idle_unload_ms:
                if self._compute_lock.acquire(blocking=False):
                    try:
                        if (time.monotonic() - self._last_used) * 1000.0 >= self.idle_unload_ms:
                            self.unload()
                    finally:
                        self._compute_lock.release()

    def ensure_loaded(self):
        with self._lock:
            if self._model is not None:
                self._last_used = time.monotonic()
                return self._tc, self._model
            tc = _load_transcribe_cpp()
            t0 = time.monotonic()
            backend = self.backend
            if backend not in ("auto", "cpu", "metal", "vulkan", "cpu_accel", "cuda", "rocm"):
                backend = "auto"
            if backend != "auto" and not tc.backend_available(backend):
                logger.warning("backend %s unavailable, falling back to auto", backend)
                backend = "auto"
            model = tc.Model(str(self.model_path), backend=backend)
            self._tc = tc
            self._model = model
            self._arch = getattr(model, "arch", "")
            self._variant = getattr(model, "variant", "")
            self._supports_streaming = bool(getattr(model.capabilities, "supports_streaming", False))
            self._last_used = time.monotonic()
            logger.info(
                "loaded %s in %.2fs (arch=%s variant=%s backend=%s streaming=%s)",
                self.model_path.name,
                time.monotonic() - t0,
                self._arch,
                self._variant,
                getattr(model, "backend", backend),
                self._supports_streaming,
            )
            return tc, model

    def unload(self) -> bool:
        with self._lock:
            model = self._model
            if model is None:
                return False
            self._model = None
            try:
                model.close()
            except Exception as exc:
                logger.warning("unload model error: %s", exc)
            logger.info("unloaded model %s", self.model_path.name)
            return True

    def close(self) -> None:
        self._stop_event.set()
        with self._compute_lock:
            self.unload()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "status": "ok",
                "loaded": self._model is not None,
                "model": self.model_id,
                "path": str(self.model_path),
                "arch": self._arch,
                "variant": self._variant,
                "streaming": self._supports_streaming,
            }

    def _effective_language(self, language: str = "") -> Optional[str]:
        lang = (language or self.default_language or "").strip()
        if not lang or lang.lower() == "auto":
            return None
        return lang

    def _family_ext(self, tc, delay_ms: Optional[int] = None, min_decode_interval_ms: Optional[int] = None):
        if self._arch != "voxtral_realtime":
            return None
        if delay_ms is None and min_decode_interval_ms is None:
            return None
        num_delay_tokens = None if delay_ms is None else max(1, int(round(delay_ms / 80.0)))
        return tc.VoxtralRealtimeStreamOptions(
            num_delay_tokens=num_delay_tokens,
            min_decode_interval_ms=min_decode_interval_ms,
        )

    def run_offline(self, pcm: array.array, *, language: str = "", prompt: str = "") -> str:
        if not len(pcm):
            return ""
        with self._compute_lock:
            tc, model = self.ensure_loaded()
            lang = self._effective_language(language)
            kwargs: Dict[str, Any] = {"timestamps": "none"}
            if lang:
                kwargs["language"] = lang
            if prompt and model.supports("context_prompt"):
                kwargs["prompt"] = prompt
            with model.session() as sess:
                res = sess.run(pcm, **kwargs)
            self._last_used = time.monotonic()
            return (res.text or "").strip()

    def run_stream_over_pcm(
        self,
        pcm: array.array,
        *,
        language: str = "",
        chunk_samples: int = 3200,
    ):
        """Yield incremental ``(event_type, payload)`` tuples for a full PCM array."""
        if not len(pcm):
            yield ("done", "")
            return
        with self._compute_lock:
            tc, model = self.ensure_loaded()
            lang = self._effective_language(language)
            if not model.capabilities.supports_streaming:
                with model.session() as sess:
                    text = (sess.run(pcm, language=lang, timestamps="none").text or "").strip()
                self._last_used = time.monotonic()
                if text:
                    yield ("delta", text)
                yield ("done", text)
                return

            prev = ""
            with model.session() as sess:
                with sess.stream(language=lang) as st:
                    for off in range(0, len(pcm), chunk_samples):
                        upd = st.feed(pcm[off : off + chunk_samples])
                        if upd.committed_changed or upd.tentative_changed:
                            cur = st.text().display
                            if cur and cur != prev:
                                if cur.startswith(prev):
                                    yield ("delta", cur[len(prev) :])
                                else:
                                    yield ("partial", cur)
                                prev = cur
                    st.finalize()
                    final = st.text().committed.strip()
                    if final and final.startswith(prev):
                        tail = final[len(prev) :]
                        if tail:
                            yield ("delta", tail)
                    self._last_used = time.monotonic()
                    yield ("done", final)


def _sse_line(payload: Any) -> bytes:
    if isinstance(payload, str):
        return f"data: {payload}\n\n".encode("utf-8")
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def create_app(manager: TranscribeModelManager):
    """Build the FastAPI + raw-ASGI app for ``transcribe.cpp``."""
    app = FastAPI(title="transcribe.cpp OpenAI-Compatible STT")

    @app.get("/health")
    async def health():
        return manager.status()

    @app.get("/v1/models")
    async def list_models():
        return {
            "object": "list",
            "data": [{
                "id": manager.model_id,
                "object": "model",
                "owned_by": "transcribe.cpp",
            }],
        }

    @app.post("/v1/models/unload")
    @app.post("/v1/tasks/unload_all_models")
    async def unload_models():
        unloaded = await asyncio.to_thread(lambda: manager.unload())
        return {"unloaded": unloaded}

    @app.post("/v1/audio/transcriptions")
    @app.post("/audio/transcriptions")
    async def transcriptions(
        file: UploadFile = File(...),
        model: str = Form(""),
        language: str = Form(""),
        prompt: str = Form(""),
        stream: str = Form(""),
        response_format: str = Form("json"),
    ):
        raw = await file.read()
        if not raw:
            raise HTTPException(status_code=400, detail="empty audio upload")
        try:
            pcm = await asyncio.to_thread(decode_audio_to_f32_16k, raw, file.filename or "audio.wav")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        want_stream = str(stream).strip().lower() in ("1", "true", "yes", "on")
        if want_stream:
            async def sse_gen():
                q: asyncio.Queue = asyncio.Queue()
                loop = asyncio.get_running_loop()

                def worker():
                    try:
                        for kind, val in manager.run_stream_over_pcm(pcm, language=language):
                            loop.call_soon_threadsafe(q.put_nowait, (kind, val))
                    except Exception as exc:
                        loop.call_soon_threadsafe(q.put_nowait, ("error", str(exc)))
                    finally:
                        loop.call_soon_threadsafe(q.put_nowait, ("eof", ""))

                threading.Thread(target=worker, daemon=True).start()
                while True:
                    kind, val = await q.get()
                    if kind == "eof":
                        yield _sse_line("[DONE]")
                        break
                    if kind == "delta":
                        yield _sse_line({"type": "transcript.text.delta", "delta": val})
                    elif kind == "partial":
                        yield _sse_line({"type": "transcript.text.partial", "text": val})
                    elif kind == "done":
                        yield _sse_line({"type": "transcript.text.done", "text": val})
                    elif kind == "error":
                        yield _sse_line({"type": "error", "error": {"message": val}})

            return StreamingResponse(sse_gen(), media_type="text/event-stream")

        try:
            text = await asyncio.to_thread(manager.run_offline, pcm, language=language, prompt=prompt)
        except Exception as exc:
            logger.exception("transcription failed")
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        if response_format.strip().lower() == "text":
            return PlainTextResponse(text)
        return JSONResponse({"text": text})

    async def handle_live(scope, receive, send):
        qs = parse_qs((scope.get("query_string") or b"").decode("utf-8", "replace"))
        language = (qs.get("language") or [""])[0]
        delay_raw = (qs.get("delay_ms") or [""])[0]
        delay_ms = int(delay_raw) if delay_raw.isdigit() else None

        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"text/event-stream; charset=utf-8"),
                (b"cache-control", b"no-cache"),
                (b"x-accel-buffering", b"no"),
            ],
        })

        audio_q: queue.Queue[Optional[bytes]] = queue.Queue()
        out_q: asyncio.Queue[Tuple[str, str]] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        cancel_flag = threading.Event()
        active_session_holder: List[Any] = []

        def worker():
            try:
                with manager._compute_lock:
                    tc, model = manager.ensure_loaded()
                    lang = manager._effective_language(language)
                    ext = manager._family_ext(tc, delay_ms=delay_ms)
                    if not model.capabilities.supports_streaming:
                        raise RuntimeError(f"{manager.model_id} does not support streaming")

                    rem = b""
                    prev_display = ""
                    with model.session() as sess:
                        active_session_holder.append(sess)
                        with sess.stream(language=lang, family=ext) as st:
                            while not cancel_flag.is_set():
                                item = audio_q.get()
                                if item is None:
                                    break
                                buf = bytearray(item)
                                while True:
                                    try:
                                        nxt = audio_q.get_nowait()
                                    except queue.Empty:
                                        break
                                    if nxt is None:
                                        audio_q.put(None)
                                        break
                                    buf.extend(nxt)
                                samples, rem = s16le_bytes_to_f32(bytes(buf), rem)
                                if not len(samples):
                                    continue
                                upd = st.feed(samples)
                                if upd.committed_changed or upd.tentative_changed:
                                    display = st.text().display
                                    if display != prev_display:
                                        prev_display = display
                                        loop.call_soon_threadsafe(out_q.put_nowait, ("partial", display))
                            if not cancel_flag.is_set():
                                st.finalize()
                                final = st.text().committed.strip()
                                if final and final != prev_display:
                                    loop.call_soon_threadsafe(out_q.put_nowait, ("partial", final))
                                loop.call_soon_threadsafe(out_q.put_nowait, ("done", final))
                    manager._last_used = time.monotonic()
            except Exception as exc:
                logger.warning("live stream error: %s", exc)
                loop.call_soon_threadsafe(out_q.put_nowait, ("error", str(exc)))
            finally:
                loop.call_soon_threadsafe(out_q.put_nowait, ("eof", ""))

        worker_thread = threading.Thread(target=worker, name="transcribe-live-worker", daemon=True)
        worker_thread.start()

        async def recv_loop():
            try:
                while True:
                    msg = await receive()
                    mtype = msg.get("type")
                    if mtype == "http.request":
                        body = msg.get("body") or b""
                        if body:
                            audio_q.put(body)
                        if not msg.get("more_body", False):
                            audio_q.put(None)
                            return
                    elif mtype == "http.disconnect":
                        cancel_flag.set()
                        audio_q.put(None)
                        for s in active_session_holder:
                            try:
                                s.cancel()
                            except Exception:
                                pass
                        return
            except Exception:
                cancel_flag.set()
                audio_q.put(None)

        recv_task = asyncio.create_task(recv_loop())
        try:
            while True:
                kind, val = await out_q.get()
                if kind == "eof":
                    await send({"type": "http.response.body", "body": _sse_line("[DONE]"), "more_body": False})
                    break
                if kind == "partial":
                    body = _sse_line({"type": "transcript.text.partial", "text": val})
                elif kind == "done":
                    body = _sse_line({"type": "transcript.text.done", "text": val})
                else:
                    body = _sse_line({"type": "error", "error": {"message": val}})
                await send({"type": "http.response.body", "body": body, "more_body": True})
        finally:
            cancel_flag.set()
            audio_q.put(None)
            if not recv_task.done():
                recv_task.cancel()
                try:
                    await recv_task
                except (asyncio.CancelledError, Exception):
                    pass

    async def asgi_root(scope, receive, send):
        if scope["type"] == "http" and scope.get("path") in (
            "/v1/audio/transcriptions/live",
            "/audio/transcriptions/live",
        ) and scope.get("method") == "POST":
            await handle_live(scope, receive, send)
            return
        await app(scope, receive, send)

    return asgi_root


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="transcribe.cpp OpenAI-compatible + live STT server")
    parser.add_argument("--host", default=os.getenv("TRANSCRIBE_HOST", DEFAULT_HOST))
    parser.add_argument("--port", type=int, default=int(os.getenv("TRANSCRIBE_PORT", DEFAULT_PORT)))
    parser.add_argument("--model", default="", help="Path to GGUF checkpoint")
    parser.add_argument("--model-id", default=os.getenv("TRANSCRIBE_MODEL_ID", DEFAULT_MODEL_ID))
    parser.add_argument("--backend", default=os.getenv("TRANSCRIBE_BACKEND", "vulkan"))
    parser.add_argument("--language", default=os.getenv("TRANSCRIBE_LANGUAGE", ""))
    parser.add_argument("--idle-unload-ms", type=int, default=DEFAULT_IDLE_UNLOAD_MS)
    parser.add_argument("--eager", action="store_true", help="Load model weights immediately at startup")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    resolved = resolve_user_path(args.model) if args.model else default_model_path()
    if resolved is None or not resolved.is_file():
        raise FileNotFoundError(f"未找到模型文件: {resolved or args.model}")

    manager = TranscribeModelManager(
        resolved,
        model_id=args.model_id,
        backend=args.backend,
        default_language=args.language,
        idle_unload_ms=args.idle_unload_ms,
        lazy_load=not args.eager,
    )
    asgi_app = create_app(manager)
    try:
        uvicorn.run(asgi_app, host=args.host, port=args.port, log_level="info")
    finally:
        manager.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
