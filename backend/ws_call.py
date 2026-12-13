"""Realtime call bridge: browser PCM in, transcripts out.

Two execution paths share the same WebSocket protocol (``start`` / ``stop`` /
``close`` in, ``ready`` / ``partial`` / ``final`` / ``error`` out):

1. **Native streaming** (``Voxtral-Mini-4B-Realtime``, ``Confucius4-R2T2``,
   ``Nemotron-ASR``, ``Kroko-ASR``, and ``openai_stt`` servers supporting
   ``/audio/transcriptions/live``): opens a full-duplex HTTP/1.1 chunked PCM
   stream to ``POST .../audio/transcriptions/live`` and forwards SSE
   ``transcript.text.partial`` / ``transcript.text.delta`` updates to the
   caller as they arrive.
2. **Accumulated polling fallback** (``Qwen3-ASR`` whose ``/live`` buffers 30s,
   external HTTP STT endpoints returning 404/405/501 on ``/live``, or offline
   engines): keeps the utterance's PCM and re-transcribes it every
   ``CHUNK_SECONDS``.
"""
import array
import asyncio
import io
import json
import logging
import ssl
import time
import wave
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from .stt_registry import get_registry

logger = logging.getLogger(__name__)
# The root logger defaults to WARNING, so every logger.info in this module was
# silently dropped: the partial trace never reached the console during dev runs.
logger.setLevel(logging.INFO)

SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2

# How often the accumulated utterance is re-transcribed.
#
# 2 s keeps keyword latency near 2 s while the utterance is short. The cost grows
# linearly with the audio, so a 30 s utterance costs ~1.5 s per pass - still
# inside the interval, which is what keeps the loop from falling behind.
CHUNK_SECONDS = 2.0

# Commit the stabilized prefix once active PCM exceeds this duration, splitting
# at the quietest pause between COMMIT_MIN_S and COMMIT_MAX_S so long turns keep
# bounded transcription cost without truncating earlier words.
SEGMENT_THRESHOLD_SECONDS = 20.0
COMMIT_MIN_SECONDS = 14.0
COMMIT_MAX_SECONDS = 18.0
MAX_UTTERANCE_SECONDS = 180.0

# A single utterance is capped so a stuck client cannot hold a socket forever.
# The wait is only for the tail of one sentence, so it stays well under the
# frontend's own patience: a longer hold would block the next `start`.
SESSION_TIMEOUT_S = 30.0
READY_TIMEOUT_S = 240.0


def _find_quiet_split(pcm: bytes, min_byte: int, max_byte: int) -> int:
    """Return a 2-byte-aligned split offset near the lowest-energy 200ms window."""
    min_b = max(0, min_byte & ~1)
    max_b = min(len(pcm), max_byte & ~1)
    win = (SAMPLE_RATE // 5) * 2  # 200ms in bytes
    if max_b - min_b <= win:
        return max_b
    samples = array.array("h")
    samples.frombytes(pcm[min_b:max_b])
    win_samples = win // 2
    step_samples = max(1, win_samples // 4)
    best_idx = len(samples) - win_samples
    best_energy = None
    for idx in range(0, len(samples) - win_samples + 1, step_samples):
        # Stride by 4 samples for fast energy estimation (< 0.1 ms over 4s).
        energy = sum(abs(samples[j]) for j in range(idx, idx + win_samples, 4))
        if best_energy is None or energy < best_energy:
            best_energy = energy
            best_idx = idx
    center = min_b + (best_idx + win_samples // 2) * 2
    return center & ~1


def _to_wav(pcm: bytes) -> bytes:
    """Wrap s16le mono PCM in a WAV header. The offline endpoint wants a file."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buf.getvalue()


class CallSession:
    """One utterance: streams PCM natively when supported, else polls every 2s."""

    def __init__(self, ws: WebSocket, engine: Any) -> None:
        self.ws = ws
        self.engine = engine
        self.pcm = bytearray()
        self.committed_parts: List[str] = []
        self.committed_bytes = 0
        self.accum = ""
        self.failed = ""
        self._send_lock = asyncio.Lock()
        self._loop_task: Optional[asyncio.Task] = None
        self._stopped = False
        self._busy = False
        # Native live streaming state
        self._live_active = False
        self._live_confirmed = False
        self._live_fallback = False
        self._live_done = asyncio.Event()
        self._pcm_queue: asyncio.Queue[Optional[bytes]] = asyncio.Queue()
        self._live_writer: Optional[asyncio.StreamWriter] = None
        self._live_writer_task: Optional[asyncio.Task] = None
        self._live_reader_task: Optional[asyncio.Task] = None
        self._delta_buf = ""
        # Clock origin for the partial trace: tells us how long after the
        # utterance opened text started arriving.
        self.t0 = time.time()

    # ---------- outbound ----------
    async def _send(self, payload: Dict[str, Any]) -> None:
        async with self._send_lock:
            try:
                await self.ws.send_json(payload)
            except Exception:  # noqa: BLE001 - socket already gone
                pass

    # ---------- native live streaming ----------
    def _resolve_live_url(self) -> Optional[str]:
        if not getattr(self.engine, "supports_native_streaming", False):
            return None
        fn = getattr(self.engine, "live_transcribe_url", None)
        if callable(fn):
            url = (fn() or "").strip()
            return url or None
        return None

    async def _start_live_stream(self, url: str) -> bool:
        parsed = urlsplit(url)
        host = parsed.hostname
        if not host:
            return False
        use_ssl = parsed.scheme == "https"
        port = parsed.port or (443 if use_ssl else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        ssl_ctx = ssl.create_default_context() if use_ssl else None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port, ssl=ssl_ctx),
                timeout=5.0,
            )
        except Exception as exc:
            logger.warning("call: native live connect failed (%s), falling back to polling", exc)
            return False

        host_hdr = f"{host}:{port}" if parsed.port else host
        lines = [
            f"POST {path} HTTP/1.1",
            f"Host: {host_hdr}",
            "Content-Type: application/octet-stream",
            "Transfer-Encoding: chunked",
            "Accept: text/event-stream",
            "Connection: close",
        ]
        api_key = getattr(self.engine, "api_key", "")
        if api_key:
            lines.append(f"Authorization: Bearer {api_key}")
        header_bytes = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8")

        try:
            writer.write(header_bytes)
            await writer.drain()
        except Exception as exc:
            logger.warning("call: native live header send failed (%s)", exc)
            writer.close()
            return False

        self._live_writer = writer
        self._live_active = True
        self._live_writer_task = asyncio.create_task(self._live_writer_loop(writer))
        self._live_reader_task = asyncio.create_task(self._live_reader_loop(reader))
        logger.info("[call] native live stream opened -> %s", url)
        return True

    async def _live_writer_loop(self, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                item = await self._pcm_queue.get()
                if item is None:
                    writer.write(b"0\r\n\r\n")
                    await writer.drain()
                    return
                buf = bytearray(item)
                while not self._pcm_queue.empty():
                    nxt = self._pcm_queue.get_nowait()
                    if nxt is None:
                        if buf:
                            writer.write(f"{len(buf):x}\r\n".encode("ascii") + bytes(buf) + b"\r\n")
                        writer.write(b"0\r\n\r\n")
                        await writer.drain()
                        return
                    buf.extend(nxt)
                if buf:
                    writer.write(f"{len(buf):x}\r\n".encode("ascii") + bytes(buf) + b"\r\n")
                    await writer.drain()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("call: live writer ended: %s", exc)

    async def _iter_http_body(self, reader: asyncio.StreamReader, chunked: bool):
        if not chunked:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                yield data
            return
        while True:
            size_line = await reader.readline()
            if not size_line:
                break
            text = size_line.decode("ascii", "replace").strip()
            if not text:
                continue
            try:
                size = int(text.split(";", 1)[0], 16)
            except ValueError:
                break
            if size == 0:
                await reader.readline()
                break
            data = await reader.readexactly(size)
            await reader.readexactly(2)  # trailing CRLF
            yield data

    async def _handle_sse_event(self, payload_str: str) -> bool:
        """Process one SSE ``data:`` payload. Returns True if stream finished."""
        if payload_str == "[DONE]":
            return True
        try:
            ev = json.loads(payload_str)
        except json.JSONDecodeError:
            return False
        etype = ev.get("type")
        if etype == "transcript.text.partial":
            text = (ev.get("text") or "").strip()
            if text != self.accum:
                self.accum = text
                if text:
                    await self._send({"type": "partial", "text": text})
                    logger.info("[call] live partial +%.2fs len=%d %r", time.time() - self.t0, len(text), text[-24:])
        elif etype == "transcript.text.delta":
            delta = ev.get("delta") or ""
            if delta:
                self._delta_buf += delta
                text = self._delta_buf.strip()
                if text and text != self.accum:
                    self.accum = text
                    await self._send({"type": "partial", "text": text})
                    logger.info("[call] live delta +%.2fs len=%d %r", time.time() - self.t0, len(text), text[-24:])
        elif etype == "transcript.text.done":
            text = (ev.get("text") or "").strip()
            if text:
                self.accum = text
            return True
        elif etype == "error":
            err = ev.get("error")
            msg = err.get("message") if isinstance(err, dict) else str(err or "live transcription error")
            self.failed = msg
            logger.warning("call: live stream error event: %s", msg)
            return True
        return False

    async def _live_reader_loop(self, reader: asyncio.StreamReader) -> None:
        try:
            status_line = await reader.readline()
            if not status_line:
                self._switch_to_polling("empty HTTP response")
                return
            status_parts = status_line.decode("iso-8859-1", "replace").strip().split(" ", 2)
            status_code = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 0
            headers: Dict[str, str] = {}
            while True:
                line = await reader.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
                k, _, v = line.decode("iso-8859-1", "replace").partition(":")
                headers[k.strip().lower()] = v.strip()

            if status_code != 200:
                self._switch_to_polling(f"HTTP {status_code}")
                return

            self._live_confirmed = True
            self.pcm.clear()
            chunked = "chunked" in headers.get("transfer-encoding", "").lower()
            sse_buf = ""
            async for raw_chunk in self._iter_http_body(reader, chunked):
                sse_buf += raw_chunk.decode("utf-8", "replace").replace("\r\n", "\n")
                while "\n\n" in sse_buf:
                    block, sse_buf = sse_buf.split("\n\n", 1)
                    data_lines = [
                        ln[5:].strip()
                        for ln in block.splitlines()
                        if ln.startswith("data:")
                    ]
                    if not data_lines:
                        continue
                    done = await self._handle_sse_event("\n".join(data_lines))
                    if done:
                        self._live_done.set()
                        return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._live_confirmed and not self._stopped:
                self._switch_to_polling(str(exc))
            else:
                logger.warning("call: live reader failed: %s", exc)
        finally:
            self._live_done.set()

    def _switch_to_polling(self, reason: str) -> None:
        if self._live_fallback:
            return
        logger.info("call: switching from /live to polling fallback (%s)", reason)
        self._live_fallback = True
        self._live_active = False
        self._live_done.set()
        if not self._stopped and self._loop_task is None:
            self._loop_task = asyncio.create_task(self._transcribe_loop())

    async def _close_live_transport(self) -> None:
        for task in (self._live_writer_task, self._live_reader_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        self._live_writer_task = None
        self._live_reader_task = None
        writer = self._live_writer
        self._live_writer = None
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    # ---------- lifecycle ----------
    async def open(self) -> None:
        live_url = self._resolve_live_url()
        if live_url and await self._start_live_stream(live_url):
            return
        self._loop_task = asyncio.create_task(self._transcribe_loop())

    async def feed(self, pcm: bytes) -> None:
        """Queue one PCM frame."""
        if not pcm:
            return
        if self._live_active and not self._live_fallback:
            self._pcm_queue.put_nowait(pcm)
            if self._live_confirmed:
                return
        max_total = int(MAX_UTTERANCE_SECONDS * BYTES_PER_SECOND)
        if self.committed_bytes + len(self.pcm) >= max_total:
            return
        self.pcm.extend(pcm)

    async def _maybe_commit_prefix(self) -> None:
        """Freeze the stabilized front segment when active PCM exceeds the rolling threshold."""
        threshold = int(SEGMENT_THRESHOLD_SECONDS * BYTES_PER_SECOND)
        if len(self.pcm) < threshold:
            return
        split = _find_quiet_split(
            bytes(self.pcm),
            int(COMMIT_MIN_SECONDS * BYTES_PER_SECOND),
            int(COMMIT_MAX_SECONDS * BYTES_PER_SECOND),
        )
        if split <= 0:
            return
        prefix_wav = _to_wav(bytes(self.pcm[:split]))
        prefix_text = await asyncio.to_thread(
            self.engine.transcribe_bytes, prefix_wav, SAMPLE_RATE
        )
        prefix_text = (prefix_text or "").strip()
        if prefix_text:
            self.committed_parts.append(prefix_text)
        del self.pcm[:split]
        self.committed_bytes += split

    async def _transcribe_once(self) -> None:
        """Transcribe active audio, commit oversized prefixes cleanly, and push partial."""
        if (not self.pcm and not self.committed_parts) or self._busy:
            return
        self._busy = True
        try:
            await self._maybe_commit_prefix()
            tail_text = ""
            if self.pcm:
                wav = _to_wav(bytes(self.pcm))
                tail_text = await asyncio.to_thread(
                    self.engine.transcribe_bytes, wav, SAMPLE_RATE
                )
                tail_text = (tail_text or "").strip()
            parts = [*self.committed_parts]
            if tail_text:
                parts.append(tail_text)
            text = " ".join(parts).strip()
            if text and text != self.accum:
                self.accum = text
                await self._send({"type": "partial", "text": text})
                logger.info(
                    "[call] partial +%.2fs audio=%.1fs len=%d %r",
                    time.time() - self.t0,
                    (self.committed_bytes + len(self.pcm)) / BYTES_PER_SECOND,
                    len(text),
                    text[-24:],
                )
        finally:
            self._busy = False

    async def _transcribe_loop(self) -> None:
        while not self._stopped:
            await asyncio.sleep(CHUNK_SECONDS)
            if self._stopped:
                break
            try:
                await self._transcribe_once()
            except Exception as exc:  # noqa: BLE001 - never kill the call over it
                logger.warning("call: transcribe pass failed: %s", exc)

    async def finish(self) -> str:
        """Stop the stream/timer, flush the tail once, emit the final transcript."""
        self._stopped = True
        task = self._loop_task
        self._loop_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

        if self._live_active or self._live_writer is not None:
            self._pcm_queue.put_nowait(None)
            if not self._live_fallback:
                try:
                    await asyncio.wait_for(self._live_done.wait(), timeout=SESSION_TIMEOUT_S)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("call: live final wait failed: %s", exc)
            await self._close_live_transport()

        if (not self._live_confirmed or self._live_fallback) and (self.pcm or self.committed_parts):
            try:
                await asyncio.wait_for(self._transcribe_once(), timeout=SESSION_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001
                logger.warning("call: final transcribe failed: %s", exc)

        text = self.accum
        if text:
            await self._send({"type": "final", "text": text})
        return text

    async def close(self) -> None:
        self._stopped = True
        task = self._loop_task
        self._loop_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self._live_active or self._live_writer is not None:
            self._pcm_queue.put_nowait(None)
            await self._close_live_transport()


async def _prepare_engine() -> Any:
    """Start audio.cpp and return the engine that can transcribe."""
    engine = get_registry().get_engine()
    if engine is None:
        raise RuntimeError("语音识别引擎不可用")
    await asyncio.to_thread(engine.ensure_ready)
    return engine


def install(app: FastAPI) -> None:
    """Mount the call bridge on /ws/call."""

    @app.websocket("/ws/call")
    async def _call(ws: WebSocket) -> None:
        await ws.accept()
        session: Optional[CallSession] = None

        async def stop_session() -> None:
            nonlocal session
            if session is None:
                return
            await session.finish()
            await session.close()
            session = None

        try:
            while True:
                message = await ws.receive()
                if message.get("type") == "websocket.disconnect":
                    break

                chunk = message.get("bytes")
                if chunk is not None:
                    if session is not None:
                        await session.feed(chunk)
                    continue

                raw = message.get("text")
                if not raw:
                    continue
                try:
                    frame = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                kind = frame.get("type")
                if kind == "start":
                    await stop_session()
                    try:
                        engine = await _prepare_engine()
                    except Exception as exc:  # noqa: BLE001
                        await ws.send_json({"type": "error", "message": str(exc)})
                        continue
                    session = CallSession(ws, engine)
                    await session.open()
                    await ws.send_json({"type": "ready"})
                elif kind == "stop":
                    await stop_session()
                elif kind == "close":
                    await stop_session()
                    break
        except WebSocketDisconnect:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("call bridge failed: %s", exc)
        finally:
            await stop_session()
            try:
                await ws.close()
            except Exception:  # noqa: BLE001
                pass
