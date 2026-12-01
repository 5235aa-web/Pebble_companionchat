"""
attachment_parser.py - Turn uploaded files into chat-ready payloads.

Images are stored under uploads/attachments and described by a static URL plus
their pixel size. Videos are stored under uploads/attachments along with a
poster frame, sampled keyframes, optional duration/resolution, and optional
audio transcript (extracted on the frontend or via local FFmpeg fallback).
Documents are parsed locally into plain text that gets folded into the user
message, so the model receives the content instead of a filename.

Every format is handled with what is already installed: python-docx, openpyxl,
pypdf and Pillow. Powerpoint has no local dependency, so the OOXML container is
read directly with zipfile and the slide text is pulled out of the XML.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
import wave
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Hard limits. A document longer than this is truncated rather than rejected,
# because a long contract is still useful up to the point it gets cut.
MAX_TEXT_CHARS = 20000
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_DOC_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 100 * 1024 * 1024
MAX_VIDEO_FRAMES = 180
MAX_VIDEO_AUDIO_SECONDS = 600
VIDEO_STT_CHUNK_SECONDS = 120
DEFAULT_MAX_VIDEO_IMAGE_PARTS = 12
STORYBOARD_THRESHOLD_FRAMES = 8
# Spreadsheet cells can explode combinatorially on a wide sheet.
MAX_SHEET_ROWS = 500
MAX_SHEET_COLS = 40

IMAGE_EXTS = {"png", "jpg", "jpeg", "webp", "gif", "bmp"}
VIDEO_EXTS = {"mp4", "m4v", "webm", "mov", "mkv", "avi", "flv", "wmv", "ts"}
TEXT_EXTS = {"txt", "md", "markdown", "csv", "json", "log", "yaml", "yml", "xml", "html", "py", "js", "ts", "java", "c", "cpp", "h", "rs", "go", "sql"}
DOC_EXTS = {"docx", "xlsx", "xlsm", "pptx", "pdf"} | TEXT_EXTS

MIME_BY_EXT = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "mp4": "video/mp4",
    "m4v": "video/mp4",
    "webm": "video/webm",
    "mov": "video/quicktime",
    "mkv": "video/x-matroska",
    "avi": "video/x-msvideo",
    "flv": "video/x-flv",
    "wmv": "video/x-ms-wmv",
    "ts": "video/mp2t",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

from .paths import (
    ATTACHMENT_DIR,
    UPLOAD_ROOT,
    ffmpeg_path,
    invalidate_ffmpeg_cache,
    is_ffmpeg_usable,
    load_app_config,
)


class AttachmentError(ValueError):
    """Raised when an uploaded file cannot be used as an attachment."""


class FfmpegFallbackError(AttachmentError):
    """Raised when FFmpeg is absent/unusable and browser frames were not supplied."""


def _ext(filename: str) -> str:
    return Path(filename or "").suffix.lower().lstrip(".")


def classify(filename: str) -> Optional[str]:
    """Return 'image', 'video', 'document', or None when the type is not supported."""
    ext = _ext(filename)
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in DOC_EXTS:
        return "document"
    return None


def supported_extensions() -> Dict[str, Any]:
    return {
        "image": sorted(IMAGE_EXTS),
        "video": sorted(VIDEO_EXTS),
        "document": sorted(DOC_EXTS),
        "ffmpegAvailable": is_ffmpeg_usable(),
        "videoAutoStt": bool(load_app_config().get("videoAutoStt", False)),
    }


# ==================== Image ====================

def _image_size(data: bytes) -> tuple:
    """Read the pixel size, validating the bytes really are an image."""
    try:
        from PIL import Image
    except ImportError as e:  # pragma: no cover - Pillow is a declared dependency
        logger.warning("Pillow unavailable, image size will be unknown: %s", e)
        return 0, 0

    try:
        with Image.open(io.BytesIO(data)) as img:
            return int(img.width), int(img.height)
    except Exception as e:
        raise AttachmentError(f"无法识别的图片文件: {e}") from e


def save_attachment_bytes(ext: str, data: bytes, prefix: str = "") -> str:
    """Write attachment bytes under uploads/attachments and return the static URL."""
    ATTACHMENT_DIR.mkdir(parents=True, exist_ok=True)
    clean_ext = (ext or "bin").lower().lstrip(".") or "bin"
    stored_name = f"{prefix}{uuid.uuid4().hex}.{clean_ext}"
    target = ATTACHMENT_DIR / stored_name
    target.write_bytes(data)
    return f"/uploads/attachments/{stored_name}"


def save_image(filename: str, data: bytes) -> str:
    """Write the image under uploads/attachments and return its static URL."""
    return save_attachment_bytes(_ext(filename) or "png", data)


def resolve_image_path(url: str) -> Optional[Path]:
    """
    Map a stored attachment URL back to a file on disk.

    Only files inside ATTACHMENT_DIR are accepted, so a crafted URL cannot read
    outside the uploads folder.
    """
    if not url or not url.startswith("/uploads/attachments/"):
        return None

    name = url[len("/uploads/attachments/"):]
    if not name or "/" in name or "\\" in name or ".." in name:
        return None

    candidate = (ATTACHMENT_DIR / name).resolve()
    try:
        candidate.relative_to(ATTACHMENT_DIR.resolve())
    except ValueError:
        return None
    return candidate if candidate.is_file() else None


def delete_image(url: str) -> bool:
    """
    Delete a stored attachment file from disk.

    Returns True only when a file was actually removed. A missing file is not an
    error: the caller's goal is "this file no longer exists", and a repeated
    delete must stay idempotent.
    """
    path = resolve_image_path(url)
    if path is None:
        return False
    try:
        path.unlink()
        return True
    except OSError as e:
        logger.warning(f"Failed to delete attachment {url}: {e}")
        return False


_GENERIC_GALLERY_NAMES = {
    "image",
    "image.png",
    "image.jpg",
    "image.jpeg",
    "image.webp",
    "image.gif",
    "clipboard.png",
    "pasted_image.png",
    "video",
}


def collect_gallery_media(message_batches: Any) -> List[Dict]:
    """Build newest-first gallery entries while filtering duplicate filenames per session.

    ``message_batches`` must yield ``(message_id, created_at, attachments)`` in
    chronological (ascending) order so the first send enters the gallery and
    later re-sends with the same filename are omitted. Generic clipboard names
    (e.g. ``image.png``) additionally require matching byte size and pixel
    dimensions so distinct pasted screenshots are preserved.
    """
    seen_urls: set = set()
    seen_keys: set = set()
    per_message: List[List[Dict]] = []

    for message_id, created_at, attachments in message_batches:
        batch_entries: List[Dict] = []
        for att in attachments or []:
            if not isinstance(att, dict):
                continue
            kind = att.get("kind")
            if kind not in ("image", "video"):
                continue
            url = str(att.get("url") or "")
            if not url or url in seen_urls:
                continue

            name = str(att.get("name") or ("video" if kind == "video" else "image"))
            norm_name = name.strip().casefold()
            size = int(att.get("size") or 0)
            width = int(att.get("width") or 0)
            height = int(att.get("height") or 0)
            if norm_name in _GENERIC_GALLERY_NAMES:
                dedup_key: Tuple[Any, ...] = (kind, norm_name, size, width, height)
            else:
                dedup_key = (kind, norm_name)

            if dedup_key in seen_keys:
                continue

            seen_urls.add(url)
            seen_keys.add(dedup_key)

            entry: Dict = {
                "kind": kind,
                "url": url,
                "name": name,
                "mime": att.get("mime") or "",
                "size": size,
                "width": width,
                "height": height,
                "message_id": int(message_id),
                "created_at": created_at,
            }
            if kind == "video":
                entry["poster_url"] = att.get("poster_url") or ""
                entry["duration"] = att.get("duration") or 0
                entry["frames"] = att.get("frames") or []
                entry["transcript"] = att.get("transcript") or ""
            batch_entries.append(entry)

        if batch_entries:
            per_message.append(batch_entries)

    result: List[Dict] = []
    for batch in reversed(per_message):
        result.extend(batch)
    return result


def iter_attachment_urls(attachment: Dict) -> List[str]:
    """Return all `/uploads/attachments/...` URLs owned by an attachment descriptor."""
    if not isinstance(attachment, dict):
        return []
    urls: List[str] = []
    for key in ("url", "poster_url"):
        val = str(attachment.get(key) or "").strip()
        if val:
            urls.append(val)
    for frame in attachment.get("frames") or []:
        if isinstance(frame, dict) and frame.get("url"):
            val = str(frame["url"]).strip()
            if val:
                urls.append(val)
    return list(dict.fromkeys(urls))


def delete_attachment_files(
    attachments: List[Dict],
    *,
    keep_urls: Optional[set] = None,
) -> int:
    """Delete disk files owned by *attachments*, skipping any URL in *keep_urls*."""
    skip = keep_urls or set()
    urls: List[str] = []
    for att in attachments or []:
        urls.extend(iter_attachment_urls(att))
    removed = 0
    for u in dict.fromkeys(urls):
        if u in skip:
            continue
        if delete_image(u):
            removed += 1
    return removed


def delete_video_assets(attachment: Dict) -> int:
    """Delete derived poster and keyframe files owned by a video attachment."""
    urls: List[str] = []
    poster = str(attachment.get("poster_url") or "")
    if poster:
        urls.append(poster)
    for frame in attachment.get("frames") or []:
        if isinstance(frame, dict) and frame.get("url"):
            urls.append(str(frame["url"]))
    removed = 0
    for u in dict.fromkeys(urls):
        if delete_image(u):
            removed += 1
    return removed


# ==================== Office documents ====================

def _extract_docx(data: bytes) -> str:
    try:
        import docx
    except ImportError as e:
        raise AttachmentError("服务端缺少 python-docx，无法解析 .docx") from e

    document = docx.Document(io.BytesIO(data))
    blocks: List[str] = []

    for paragraph in document.paragraphs:
        text = (paragraph.text or "").strip()
        if text:
            blocks.append(text)

    # Tables carry most of the meaning in exported documents, keep them as
    # pipe-separated rows rather than dropping them.
    for table in document.tables:
        for row in table.rows:
            cells = [(cell.text or "").strip() for cell in row.cells]
            if any(cells):
                blocks.append(" | ".join(cells))

    return "\n".join(blocks)


def _extract_xlsx(data: bytes) -> str:
    try:
        import openpyxl
    except ImportError as e:
        raise AttachmentError("服务端缺少 openpyxl，无法解析 .xlsx") from e

    workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    blocks: List[str] = []
    try:
        for sheet in workbook.worksheets:
            blocks.append(f"[Sheet: {sheet.title}]")
            for row_index, row in enumerate(sheet.iter_rows(values_only=True)):
                if row_index >= MAX_SHEET_ROWS:
                    blocks.append("... (表格行数过多，已截断)")
                    break
                cells = ["" if v is None else str(v) for v in row[:MAX_SHEET_COLS]]
                if any(c.strip() for c in cells):
                    blocks.append(" | ".join(cells))
    finally:
        workbook.close()

    return "\n".join(blocks)


_PPT_TEXT_PATTERN = re.compile(r"<a:t>(.*?)</a:t>", re.DOTALL)


def _extract_pptx(data: bytes) -> str:
    """
    Pull slide text straight out of the OOXML container.

    python-pptx is not installed, and every slide's text lives in <a:t> tags
    inside ppt/slides/slideN.xml, so the archive is read directly.
    """
    blocks: List[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            slide_names = sorted(
                (n for n in archive.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                key=lambda n: int(re.search(r"(\d+)", Path(n).stem).group(1)),
            )
            for index, name in enumerate(slide_names, start=1):
                xml = archive.read(name).decode("utf-8", errors="ignore")
                texts = [t.strip() for t in _PPT_TEXT_PATTERN.findall(xml)]
                texts = [t for t in texts if t]
                if texts:
                    blocks.append(f"[Slide {index}]")
                    blocks.extend(texts)
    except zipfile.BadZipFile as e:
        raise AttachmentError("无法解析 .pptx 文件，文件可能已损坏") from e

    return "\n".join(blocks)


def _extract_pdf(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise AttachmentError("服务端缺少 pypdf，无法解析 .pdf") from e

    reader = PdfReader(io.BytesIO(data))
    blocks: List[str] = []
    for index, page in enumerate(reader.pages, start=1):
        try:
            text = (page.extract_text() or "").strip()
        except Exception as e:
            logger.warning("Failed to extract page %s: %s", index, e)
            continue
        if text:
            blocks.append(f"[Page {index}]")
            blocks.append(text)

    return "\n".join(blocks)


def _extract_plain_text(data: bytes) -> str:
    for encoding in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def extract_document_text(filename: str, data: bytes) -> str:
    """Extract plain text from a supported document."""
    ext = _ext(filename)

    if ext == "docx":
        return _extract_docx(data)
    if ext in ("xlsx", "xlsm"):
        return _extract_xlsx(data)
    if ext == "pptx":
        return _extract_pptx(data)
    if ext == "pdf":
        return _extract_pdf(data)
    if ext == "json":
        try:
            return json.dumps(json.loads(_extract_plain_text(data)), ensure_ascii=False, indent=2)
        except Exception:
            return _extract_plain_text(data)
    if ext in TEXT_EXTS:
        return _extract_plain_text(data)

    raise AttachmentError(f"不支持的文件类型: .{ext}")


# ==================== Video ====================

_DATA_URL_RE = re.compile(r"^data:image/(png|jpeg|jpg|webp);base64,(.+)$", re.IGNORECASE | re.DOTALL)
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_PACKET_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_RES_RE = re.compile(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})(?:[\s,\[])")


def _subprocess_kwargs() -> Dict:
    kwargs: Dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def _resolve_ffprobe(ff: Path) -> Optional[Path]:
    """Locate ffprobe alongside ffmpeg or on PATH."""
    probe_name = "ffprobe.exe" if ff.suffix.lower() == ".exe" else "ffprobe"
    sibling = ff.with_name(probe_name)
    if sibling.is_file():
        return sibling
    which = shutil.which("ffprobe")
    if which:
        cand = Path(which)
        if cand.is_file():
            return cand
    return None


def _probe_duration_ffprobe(ff: Path, video_path: Path) -> Tuple[float, int, int]:
    """Read (duration, width, height) via ffprobe JSON when ffmpeg header lacks Duration."""
    probe_exe = _resolve_ffprobe(ff)
    if probe_exe is None:
        return 0.0, 0, 0
    try:
        proc = subprocess.run(
            [
                str(probe_exe),
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "format=duration:stream=duration,width,height",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=15,
            **_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            return 0.0, 0, 0
        payload = json.loads(proc.stdout or "{}")
    except Exception:
        return 0.0, 0, 0

    duration = 0.0
    width, height = 0, 0
    fmt = payload.get("format") or {}
    streams = payload.get("streams") or []
    for raw_d in (
        fmt.get("duration"),
        streams[0].get("duration") if streams and isinstance(streams[0], dict) else None,
    ):
        try:
            val = float(raw_d)
            if math.isfinite(val) and val > 0:
                duration = round(val, 2)
                break
        except (TypeError, ValueError):
            continue
    if streams and isinstance(streams[0], dict):
        try:
            width = max(0, int(streams[0].get("width") or 0))
            height = max(0, int(streams[0].get("height") or 0))
        except (TypeError, ValueError):
            pass
    return duration, width, height


def _probe_duration_packet_scan(ff: Path, video_path: Path) -> float:
    """Fast packet-copy scan to recover duration for headerless WebM/MKV streams."""
    try:
        proc = subprocess.run(
            [
                str(ff),
                "-hide_banner",
                "-i",
                str(video_path),
                "-map",
                "0:v:0",
                "-c",
                "copy",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=15,
            **_subprocess_kwargs(),
        )
    except Exception:
        return 0.0
    matches = _PACKET_TIME_RE.findall(proc.stderr or "")
    if not matches:
        return 0.0
    h, m, s = matches[-1]
    val = int(h) * 3600 + int(m) * 60 + float(s)
    return round(val, 2) if val > 0 else 0.0


def probe_video_ffmpeg(ff: Path, video_path: Path) -> Tuple[float, int, int]:
    """Read (duration_sec, width, height) from ffmpeg/ffprobe."""
    try:
        proc = subprocess.run(
            [str(ff), "-hide_banner", "-i", str(video_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=15,
            **_subprocess_kwargs(),
        )
    except Exception as e:
        logger.warning("ffmpeg probe failed for %s: %s", video_path, e)
        return 0.0, 0, 0

    stderr = proc.stderr or ""
    duration = 0.0
    dm = _DURATION_RE.search(stderr)
    if dm:
        hours, mins, secs = int(dm.group(1)), int(dm.group(2)), float(dm.group(3))
        duration = round(hours * 3600 + mins * 60 + secs, 2)

    width, height = 0, 0
    rm = _VIDEO_RES_RE.search(stderr)
    if rm:
        width, height = int(rm.group(1)), int(rm.group(2))

    if duration <= 0 or width <= 0 or height <= 0:
        p_dur, p_w, p_h = _probe_duration_ffprobe(ff, video_path)
        if duration <= 0 and p_dur > 0:
            duration = p_dur
        if width <= 0 and p_w > 0:
            width = p_w
        if height <= 0 and p_h > 0:
            height = p_h

    if duration <= 0:
        duration = _probe_duration_packet_scan(ff, video_path)

    return duration, width, height


def _sample_timestamps(duration: float, max_frames: int = MAX_VIDEO_FRAMES) -> List[float]:
    """Pick dense sequential timestamps for continuous video understanding."""
    if duration <= 0.4:
        return [0.0]
    if duration <= 10.0:
        target = int(round(duration * 4.0))
    elif duration <= 80.0:
        target = 40 + int(round((duration - 10.0) * 2.0))
    else:
        target = max_frames
    count = max(2, min(max_frames, target))
    margin = min(0.15, duration * 0.02)
    start = margin
    end = max(start, duration - margin)
    if count == 1 or end <= start:
        return [round(start, 2)]
    step = (end - start) / (count - 1)
    return [round(start + i * step, 2) for i in range(count)]


def _extract_single_seek_frame(
    ff: Path,
    video_path: Path,
    idx: int,
    ts: float,
    tmp_root: Path,
    duration: float = 0.0,
) -> Optional[Tuple[int, float, bytes]]:
    """Extract one scaled JPEG at `ts` via fast pre-input `-ss` seeking."""
    seek_args_list: List[List[str]] = [["-ss", f"{ts:.3f}"]]
    if duration > 1.0 and ts >= duration - 1.5:
        seek_args_list.append(["-ss", f"{max(0.0, ts - 0.5):.3f}"])
        seek_args_list.append(["-sseof", "-1.5"])

    out_file = tmp_root / f"seek_{idx:04d}.jpg"
    for seek_args in seek_args_list:
        cmd = [
            str(ff),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            *seek_args,
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            "scale='min(768,iw)':-2",
            "-q:v",
            "4",
            str(out_file),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=20, **_subprocess_kwargs())
        except Exception as e:
            logger.warning("ffmpeg frame extract failed at %.2fs: %s", ts, e)
            continue
        if proc.returncode == 0 and out_file.is_file() and out_file.stat().st_size > 0:
            return idx, ts, out_file.read_bytes()
    return None


def _extract_frames_seek(
    ff: Path,
    video_path: Path,
    timestamps: List[float],
    tmp_root: Path,
    duration: float = 0.0,
) -> List[Dict]:
    """Per-timestamp pre-input seeking across the full timeline."""
    if not timestamps:
        return []
    workers = min(4, len(timestamps))
    results: List[Optional[Tuple[int, float, bytes]]]
    if workers <= 1:
        results = [
            _extract_single_seek_frame(ff, video_path, idx, ts, tmp_root, duration)
            for idx, ts in enumerate(timestamps)
        ]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(_extract_single_seek_frame, ff, video_path, idx, ts, tmp_root, duration)
                for idx, ts in enumerate(timestamps)
            ]
            results = [fut.result() for fut in futures]

    frames: List[Dict] = []
    for item in results:
        if item is None:
            continue
        _, ts, raw_bytes = item
        url = save_attachment_bytes("jpg", raw_bytes, prefix="vf_")
        frames.append({"time": ts, "url": url})
    return frames


def extract_frames_ffmpeg(
    ff: Path,
    video_path: Path,
    duration: float,
    max_frames: int = MAX_VIDEO_FRAMES,
) -> List[Dict]:
    """Extract sequential JPEG frames covering the full duration of `video_path`."""
    timestamps = _sample_timestamps(duration, max_frames=max_frames)
    target_count = len(timestamps)
    with tempfile.TemporaryDirectory(prefix="pebble_vframes_") as tmpdir:
        tmp_root = Path(tmpdir)
        # Short clips (<= 45s and < 48 frames) are fast and frame-accurate via
        # single-pass fps filter; longer videos use pre-input keyframe seeking
        # so full-timeline extraction never stalls or times out mid-video.
        if 0 < duration <= 45.0 and 1 < target_count < 48:
            fps_val = min(8.0, max(1e-4, target_count / max(duration, 0.1)))
            cmd = [
                str(ff),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(video_path),
                "-vf",
                f"fps={fps_val:.6f},scale='min(768,iw)':-2",
                "-frames:v",
                str(target_count),
                "-q:v",
                "4",
                str(tmp_root / "frame_%04d.jpg"),
            ]
            ok = False
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=60, **_subprocess_kwargs())
                ok = proc.returncode == 0
            except Exception as e:
                logger.warning("ffmpeg single-pass stream extract failed for %s: %s", video_path, e)

            emitted = sorted(
                (p for p in tmp_root.glob("frame_*.jpg") if p.is_file() and p.stat().st_size > 0)
            )[:max_frames]
            if ok and len(emitted) >= max(2, int(target_count * 0.6)):
                total = len(emitted)
                step = duration / total
                frames: List[Dict] = []
                for idx, path in enumerate(emitted):
                    ts = round(min(duration, (idx + 0.5) * step), 2)
                    url = save_attachment_bytes("jpg", path.read_bytes(), prefix="vf_")
                    frames.append({"time": ts, "url": url})
                return frames

            # Discard incomplete partial frames before seeking across the whole timeline.
            for partial in tmp_root.glob("frame_*.jpg"):
                partial.unlink(missing_ok=True)

        return _extract_frames_seek(ff, video_path, timestamps, tmp_root, duration=duration)


def extract_audio_wav_ffmpeg(ff: Path, video_path: Path) -> Optional[bytes]:
    """Extract up to MAX_VIDEO_AUDIO_SECONDS of 16 kHz mono WAV audio via FFmpeg."""
    with tempfile.TemporaryDirectory(prefix="pebble_vaudio_") as tmpdir:
        out_wav = Path(tmpdir) / "audio.wav"
        cmd = [
            str(ff),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video_path),
            "-t",
            str(MAX_VIDEO_AUDIO_SECONDS),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "wav",
            str(out_wav),
        ]
        try:
            subprocess.run(cmd, capture_output=True, timeout=60, **_subprocess_kwargs())
        except Exception as e:
            logger.warning("ffmpeg audio extract failed for %s: %s", video_path, e)
            return None
        if out_wav.is_file() and out_wav.stat().st_size > 44:
            return out_wav.read_bytes()
    return None


def _split_wav_chunks(
    wav_bytes: bytes,
    chunk_seconds: int = VIDEO_STT_CHUNK_SECONDS,
    max_seconds: int = MAX_VIDEO_AUDIO_SECONDS,
) -> List[Tuple[float, float, bytes]]:
    """Split a PCM WAV payload into fixed-duration WAV chunks with timestamps."""
    if not wav_bytes or len(wav_bytes) <= 44:
        return []
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            nchannels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            total_frames = wf.getnframes()
            if framerate <= 0 or total_frames <= 0:
                return [(0.0, 0.0, wav_bytes)]
            max_frames = min(total_frames, int(max_seconds * framerate))
            total_sec = max_frames / float(framerate)
            if total_sec <= chunk_seconds and max_frames == total_frames:
                return [(0.0, round(total_sec, 1), wav_bytes)]

            chunk_frames = max(1, int(chunk_seconds * framerate))
            chunks: List[Tuple[float, float, bytes]] = []
            offset = 0
            while offset < max_frames:
                take = min(chunk_frames, max_frames - offset)
                pcm = wf.readframes(take)
                if not pcm:
                    break
                buf = io.BytesIO()
                with wave.open(buf, "wb") as out_wf:
                    out_wf.setnchannels(nchannels)
                    out_wf.setsampwidth(sampwidth)
                    out_wf.setframerate(framerate)
                    out_wf.writeframes(pcm)
                start_s = round(offset / float(framerate), 1)
                end_s = round((offset + take) / float(framerate), 1)
                chunks.append((start_s, end_s, buf.getvalue()))
                offset += take
            return chunks or [(0.0, round(total_sec, 1), wav_bytes)]
    except Exception:
        return [(0.0, 0.0, wav_bytes)]


def _transcribe_wav_bytes(
    wav_bytes: Optional[bytes],
    stt_fn: Optional[Callable[[bytes], str]],
) -> str:
    """Transcribe WAV audio, chunking long clips with timestamp labels."""
    if not wav_bytes or stt_fn is None:
        return ""
    chunks = _split_wav_chunks(wav_bytes)
    if len(chunks) <= 1:
        return (stt_fn(wav_bytes) or "").strip()

    lines: List[str] = []
    for start_s, end_s, chunk_wav in chunks:
        text = (stt_fn(chunk_wav) or "").strip()
        if text:
            lines.append(f"[{_format_ts(start_s)}~{_format_ts(end_s)}] {text}")
    return "\n".join(lines)


def _parse_frontend_frames(frames_json: str) -> List[Dict]:
    """Decode and persist frontend-sampled data URLs as JPEG/WebP attachments."""
    if not frames_json:
        return []
    try:
        items = json.loads(frames_json)
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []

    saved: List[Dict] = []
    for item in items[:MAX_VIDEO_FRAMES]:
        if not isinstance(item, dict):
            continue
        raw_url = str(item.get("data_url") or "").strip()
        m = _DATA_URL_RE.match(raw_url)
        if not m:
            continue
        ext = "jpg" if m.group(1).lower() in ("jpg", "jpeg") else m.group(1).lower()
        try:
            raw_bytes = base64.b64decode(m.group(2), validate=True)
        except Exception:
            continue
        if not raw_bytes or len(raw_bytes) > MAX_IMAGE_BYTES:
            continue
        try:
            _image_size(raw_bytes)
        except AttachmentError:
            continue
        ts = round(float(item.get("time") or 0.0), 2)
        url = save_attachment_bytes(ext, raw_bytes, prefix="vf_")
        saved.append({"time": ts, "url": url})
    saved.sort(key=lambda f: float(f.get("time") or 0.0))
    return saved


def _frontend_frames_incomplete(frames: List[Dict], duration: float) -> bool:
    """Return True when browser-sampled frames fail to cover the video duration."""
    if not frames:
        return True
    if duration <= 2.0:
        return False
    if len(frames) <= 1:
        return True
    expected = len(_sample_timestamps(duration))
    if duration > 8.0 and len(frames) < max(3, int(expected * 0.45)):
        return True
    last_ts = float(frames[-1].get("time") or 0.0)
    if duration > 6.0 and last_ts < duration * 0.65:
        return True
    return False


def _format_ts(seconds: float, *, subsecond: bool = False) -> str:
    sec_val = max(0.0, float(seconds or 0.0))
    if subsecond:
        whole = int(sec_val)
        tenths = int(round((sec_val - whole) * 10))
        if tenths >= 10:
            whole += 1
            tenths = 0
        m, s = divmod(whole, 60)
        h, m = divmod(m, 60)
        if h > 0:
            return f"{h:02d}:{m:02d}:{s:02d}.{tenths}"
        return f"{m:02d}:{s:02d}.{tenths}"
    sec = max(0, int(round(sec_val)))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def build_video_attachment(
    filename: str,
    data: bytes,
    *,
    frames_json: str = "",
    duration: float = 0.0,
    width: int = 0,
    height: int = 0,
    wav_bytes: Optional[bytes] = None,
    transcript: str = "",
    enable_stt: bool = False,
    stt_fn: Optional[Callable[[bytes], str]] = None,
) -> Dict:
    """Persist a video upload plus sampled frames and optional audio transcript."""
    if len(data) > MAX_VIDEO_BYTES:
        raise AttachmentError(f"视频超过 {MAX_VIDEO_BYTES // (1024 * 1024)}MB 限制")

    ext = _ext(filename) or "mp4"
    mime = MIME_BY_EXT.get(ext, "video/mp4")
    video_url = save_attachment_bytes(ext, data)
    video_path = resolve_image_path(video_url)

    frames = _parse_frontend_frames(frames_json)
    dur = max(0.0, float(duration or 0.0))
    w = max(0, int(width or 0))
    h = max(0, int(height or 0))

    ff: Optional[Path] = ffmpeg_path() if is_ffmpeg_usable() else None
    needs_ffmpeg_frames = len(frames) == 0 or _frontend_frames_incomplete(frames, dur)
    needs_ffmpeg_audio = bool(enable_stt) and not (transcript or "").strip() and not wav_bytes
    used_ffmpeg_frames = False

    if ff is not None and video_path is not None and (needs_ffmpeg_frames or needs_ffmpeg_audio or dur <= 0):
        if dur <= 0 or w <= 0 or h <= 0:
            p_dur, p_w, p_h = probe_video_ffmpeg(ff, video_path)
            if dur <= 0:
                dur = p_dur
            if w <= 0:
                w = p_w
            if h <= 0:
                h = p_h
            if not needs_ffmpeg_frames:
                needs_ffmpeg_frames = _frontend_frames_incomplete(frames, dur)
        if needs_ffmpeg_frames:
            ff_frames = extract_frames_ffmpeg(ff, video_path, dur)
            if len(ff_frames) > len(frames):
                for old in frames:
                    if isinstance(old, dict) and old.get("url"):
                        delete_image(str(old["url"]))
                frames = ff_frames
                used_ffmpeg_frames = True
            elif not frames and ff_frames:
                frames = ff_frames
                used_ffmpeg_frames = True
        if needs_ffmpeg_audio:
            wav_bytes = extract_audio_wav_ffmpeg(ff, video_path)

    if not frames or (not used_ffmpeg_frames and len(frames) <= 1 and dur > 2.0):
        for old in frames:
            if isinstance(old, dict) and old.get("url"):
                delete_image(str(old["url"]))
        delete_image(video_url)
        if ff is not None:
            invalidate_ffmpeg_cache()
        if not frames_json:
            raise FfmpegFallbackError(
                "FFmpeg 不可用或未能从视频抽帧，需要降级到前端抽帧。"
            )
        if ff is None:
            raise AttachmentError(
                "浏览器未能完整解码该视频（仅抽到 1 帧或无法获取时长），且本机未检测到可用 FFmpeg。请转为 MP4(H.264) 或在「后台设置 -> 路径」中配置 ffmpeg.exe。"
            )
        raise AttachmentError("未能从视频中抽取到完整有效画面，文件可能已损坏或格式不受支持。")

    final_transcript = (transcript or "").strip() if enable_stt else ""
    if enable_stt and not final_transcript and wav_bytes and stt_fn is not None:
        try:
            final_transcript = _transcribe_wav_bytes(wav_bytes, stt_fn)
        except Exception as e:
            logger.info("Video audio transcription skipped: %s", e)

    poster_url = frames[0]["url"] if frames else ""

    return {
        "id": uuid.uuid4().hex,
        "kind": "video",
        "name": Path(filename).name,
        "mime": mime,
        "size": len(data),
        "url": video_url,
        "poster_url": poster_url,
        "width": w,
        "height": h,
        "duration": round(dur, 2),
        "frames": frames,
        "transcript": final_transcript,
        "stt_enabled": bool(enable_stt),
    }


def transcribe_stored_video(
    video_url: str,
    *,
    wav_bytes: Optional[bytes] = None,
    stt_fn: Optional[Callable[[bytes], str]] = None,
) -> str:
    """Run on-demand STT against an already uploaded video attachment."""
    video_path = resolve_image_path(video_url)
    if video_path is None:
        raise AttachmentError("视频文件不存在或已被移除")

    raw_wav = wav_bytes
    if not raw_wav:
        ff = ffmpeg_path() if is_ffmpeg_usable() else None
        if ff is None:
            raise FfmpegFallbackError("本机未检测到可用 FFmpeg，需由前端提取音轨")
        raw_wav = extract_audio_wav_ffmpeg(ff, video_path)
        if not raw_wav:
            return ""

    return _transcribe_wav_bytes(raw_wav, stt_fn)


def _load_pil_font(size: int = 15):
    """Load a legible Pillow font across Pillow 9/10+ versions."""
    from PIL import ImageFont

    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _uniform_subsample_frames(frames: List[Dict], target_count: int) -> List[Dict]:
    """Uniformly downsample frames while always retaining the first and last frames."""
    if target_count <= 0 or len(frames) <= target_count:
        return list(frames)
    if target_count == 1:
        return [frames[0]]
    step = (len(frames) - 1) / float(target_count - 1)
    indices = [int(round(i * step)) for i in range(target_count)]
    # Deduplicate while preserving monotonic order in case rounding collides.
    seen = set()
    picked: List[Dict] = []
    for idx in indices:
        idx = max(0, min(len(frames) - 1, idx))
        if idx not in seen:
            seen.add(idx)
            picked.append(frames[idx])
    return picked


def _resolve_grid_layout(
    frame_count: int,
    max_image_parts: int,
    compact: bool = False,
) -> Tuple[int, int, int]:
    """Return (cols, rows, cell_max_dim) fitting `frame_count` into <= `max_image_parts`."""
    budget = max(1, int(max_image_parts))
    if not compact and frame_count <= STORYBOARD_THRESHOLD_FRAMES and frame_count <= budget:
        return 1, 1, 768
    if not compact and frame_count <= budget * 4:
        return 2, 2, 560
    if not compact and frame_count <= budget * 9:
        return 3, 3, 460
    return 4, 4, 380


def _open_rgb_frame(path: Path):
    from PIL import Image

    with Image.open(path) as img:
        return img.convert("RGB")


def _encode_jpeg(img, quality: int = 82) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _annotate_single_frame(img, label: str) -> bytes:
    """Attach a narrow top timestamp banner above a single video frame."""
    from PIL import Image, ImageDraw

    w, h = img.size
    header_h = 26
    canvas = Image.new("RGB", (w, h + header_h), (20, 22, 28))
    canvas.paste(img, (0, header_h))
    draw = ImageDraw.Draw(canvas)
    font = _load_pil_font(15)
    draw.text((8, 5), label, fill=(240, 244, 250), font=font)
    return _encode_jpeg(canvas, quality=84)


def _render_storyboard_sheet(
    chunk: List[Tuple[int, float, Path]],
    cols: int,
    rows: int,
    cell_max_dim: int,
    subsecond: bool,
) -> Optional[bytes]:
    """Compose up to `cols * rows` frames into one chronological grid JPEG."""
    from PIL import Image, ImageDraw

    loaded: List[Tuple[int, float, Any]] = []
    for seq_idx, ts, path in chunk:
        try:
            loaded.append((seq_idx, ts, _open_rgb_frame(path)))
        except Exception as exc:
            logger.debug("Skipping unreadable storyboard frame %s: %s", path, exc)

    if not loaded:
        return None

    ref_w, ref_h = loaded[0][2].size
    if ref_w <= 0 or ref_h <= 0:
        ref_w, ref_h = 16, 9
    scale = min(1.0, float(cell_max_dim) / float(max(ref_w, ref_h)))
    cell_w = max(120, int(round(ref_w * scale)))
    cell_h = max(80, int(round(ref_h * scale)))
    header_h = 24
    gutter = 4

    sheet_w = cols * cell_w + (cols + 1) * gutter
    sheet_h = rows * (cell_h + header_h) + (rows + 1) * gutter
    sheet = Image.new("RGB", (sheet_w, sheet_h), (18, 20, 26))
    draw = ImageDraw.Draw(sheet)
    font = _load_pil_font(14)
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)

    for slot, (seq_idx, ts, frame_img) in enumerate(loaded):
        r, c = divmod(slot, cols)
        x0 = gutter + c * (cell_w + gutter)
        y0 = gutter + r * (cell_h + header_h + gutter)

        draw.rectangle([x0, y0, x0 + cell_w - 1, y0 + header_h - 1], fill=(32, 36, 46))
        label = f"#{seq_idx:02d}  {_format_ts(ts, subsecond=subsecond)}"
        draw.text((x0 + 6, y0 + 4), label, fill=(242, 245, 250), font=font)

        fw, fh = frame_img.size
        fscale = min(float(cell_w) / max(1, fw), float(cell_h) / max(1, fh))
        nw = max(1, int(round(fw * fscale)))
        nh = max(1, int(round(fh * fscale)))
        resized = frame_img.resize((nw, nh), resample) if (nw, nh) != (fw, fh) else frame_img
        px = x0 + (cell_w - nw) // 2
        py = y0 + header_h + (cell_h - nh) // 2
        sheet.paste(resized, (px, py))

    return _encode_jpeg(sheet, quality=82)


def build_video_vision_parts(
    item: Dict,
    *,
    max_image_parts: int = DEFAULT_MAX_VIDEO_IMAGE_PARTS,
    compact: bool = False,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Build prompt metadata text plus timestamped storyboard/keyframe `image_url` parts."""
    raw_frames = [
        f for f in (item.get("frames") or []) if isinstance(f, dict) and f.get("url")
    ]
    resolved_frames: List[Tuple[float, Path]] = []
    for f in raw_frames:
        path = resolve_image_path(str(f["url"]))
        if path is not None:
            resolved_frames.append((float(f.get("time") or 0.0), path))

    if not resolved_frames:
        return format_video_for_prompt(item), []

    budget = max(1, int(max_image_parts))
    cols, rows, cell_max_dim = _resolve_grid_layout(
        len(resolved_frames), budget, compact=compact
    )
    per_sheet = cols * rows
    max_frames_fit = budget * per_sheet

    sampled_entries = list(zip(range(1, len(resolved_frames) + 1), resolved_frames))
    if len(resolved_frames) > max_frames_fit:
        subsampled = _uniform_subsample_frames(
            [{"time": ts, "path": p} for ts, p in resolved_frames],
            max_frames_fit,
        )
        resolved_frames = [(float(e["time"]), e["path"]) for e in subsampled]
        sampled_entries = list(zip(range(1, len(resolved_frames) + 1), resolved_frames))

    raw_times = [ts for ts, _ in resolved_frames]
    subsecond = any((b - a) < 0.95 for a, b in zip(raw_times, raw_times[1:]))

    parts: List[Dict[str, Any]] = []
    if cols == 1 and rows == 1:
        for seq_idx, (ts, path) in sampled_entries:
            label = f"#{seq_idx:02d}  {_format_ts(ts, subsecond=subsecond)}"
            try:
                img = _open_rgb_frame(path)
                payload = _annotate_single_frame(img, label)
                mime = "image/jpeg"
            except Exception:
                try:
                    payload = path.read_bytes()
                except OSError:
                    continue
                mime = "image/webp" if path.suffix.lower() == ".webp" else "image/jpeg"
            encoded = base64.b64encode(payload).decode("ascii")
            parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{encoded}"},
            })
        text_block = format_video_for_prompt(
            item,
            sampled_count=len(resolved_frames),
            sheet_count=len(parts),
            grid_shape=(1, 1),
        )
        return text_block, parts

    indexed = [(seq_idx, ts, path) for seq_idx, (ts, path) in sampled_entries]
    for offset in range(0, len(indexed), per_sheet):
        chunk = indexed[offset:offset + per_sheet]
        sheet_bytes = _render_storyboard_sheet(
            chunk, cols=cols, rows=rows, cell_max_dim=cell_max_dim, subsecond=subsecond
        )
        if sheet_bytes is not None:
            encoded = base64.b64encode(sheet_bytes).decode("ascii")
            parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
            })
        else:
            # Fallback if non-image mock files were used in unit tests.
            for _, _, path in chunk:
                try:
                    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
                except OSError:
                    continue
                mime = "image/webp" if path.suffix.lower() == ".webp" else "image/jpeg"
                parts.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{encoded}"},
                })

    text_block = format_video_for_prompt(
        item,
        sampled_count=len(resolved_frames),
        sheet_count=len(parts),
        grid_shape=(cols, rows),
    )
    return text_block, parts


def format_video_for_prompt(
    item: Dict,
    *,
    sampled_count: Optional[int] = None,
    sheet_count: int = 0,
    grid_shape: Optional[Tuple[int, int]] = None,
) -> str:
    """Render structured video metadata, frame timeline, and transcript for the LLM."""
    name = item.get("name") or "video"
    meta_parts: List[str] = []
    dur = float(item.get("duration") or 0.0)
    if dur > 0:
        meta_parts.append(f"时长 {dur:.1f}s")
    w = int(item.get("width") or 0)
    h = int(item.get("height") or 0)
    if w > 0 and h > 0:
        meta_parts.append(f"{w}x{h}")
    header = f"[视频附件: {name}" + (f" ({', '.join(meta_parts)})" if meta_parts else "") + "]"

    lines = [header]
    frames = [f for f in (item.get("frames") or []) if isinstance(f, dict) and f.get("url")]
    if frames:
        raw_times = [float(f.get("time") or 0.0) for f in frames]
        has_subsecond_gap = any((b - a) < 0.95 for a, b in zip(raw_times, raw_times[1:]))
        if len(frames) <= 12:
            ts_list = ", ".join(_format_ts(t, subsecond=has_subsecond_gap) for t in raw_times)
            lines.append(
                f"已按时间顺序连续抽取 {len(frames)} 帧视频画面（时间点: {ts_list}）。"
                "请将随后按顺序排列的画面视为连续视频片段来理解动作与变化。"
            )
        else:
            start_ts = _format_ts(raw_times[0], subsecond=has_subsecond_gap)
            end_ts = _format_ts(raw_times[-1], subsecond=has_subsecond_gap)
            span = max(0.01, raw_times[-1] - raw_times[0])
            avg_step = span / max(1, len(frames) - 1)
            lines.append(
                f"已按时间顺序连续采样 {len(frames)} 帧视频画面流"
                f"（时间范围 {start_ts} ~ {end_ts}，约每 {avg_step:.2f}s 一帧）。"
                "请将随后按顺序排列的全部画面视为连续播放的动态视频流来理解动作、神态与场景变化，"
                "不要将其拆解为彼此孤立的静态图片。"
            )
        if sheet_count > 0 and grid_shape is not None and (grid_shape[0] > 1 or grid_shape[1] > 1):
            cols, rows = grid_shape
            resamp_note = (
                f"（已自适应精选 {sampled_count}/{len(frames)} 帧以适配模型上下文上限）"
                if sampled_count is not None and sampled_count < len(frames)
                else ""
            )
            lines.append(
                f"画面已合成为 {sheet_count} 张 {cols}×{rows} 时序分镜拼图{resamp_note}："
                "每张拼图内请严格按「从左到右、从上到下」阅读，每格顶部黑条标有「#序号 时间点」。"
            )

    transcript = str(item.get("transcript") or "").strip()
    if transcript:
        lines.append(f"[视频语音转录]: {transcript}")
    else:
        lines.append("（未附带音频转录，请仅依据画面内容回应，不要猜测视频中的对白或旁白。）")

    return "\n".join(lines)


# ==================== Entry point ====================

def build_attachment(
    filename: str,
    data: bytes,
    *,
    frames_json: str = "",
    duration: float = 0.0,
    width: int = 0,
    height: int = 0,
    wav_bytes: Optional[bytes] = None,
    transcript: str = "",
    enable_stt: bool = False,
    stt_fn: Optional[Callable[[bytes], str]] = None,
) -> Dict:
    """
    Turn one uploaded file into the descriptor the chat request carries.

    Images come back with a URL and pixel size; videos come back with a URL,
    poster/keyframe URLs, metadata, and optional transcript; documents come back
    with the extracted text already truncated to MAX_TEXT_CHARS.
    """
    if not data:
        raise AttachmentError("文件内容为空")

    kind = classify(filename)
    if kind is None:
        raise AttachmentError(f"不支持的文件类型: {filename}")

    ext = _ext(filename)
    mime = MIME_BY_EXT.get(ext, "application/octet-stream")

    if kind == "image":
        if len(data) > MAX_IMAGE_BYTES:
            raise AttachmentError(f"图片超过 {MAX_IMAGE_BYTES // (1024 * 1024)}MB 限制")
        w, h = _image_size(data)
        url = save_image(filename, data)
        return {
            "id": uuid.uuid4().hex,
            "kind": "image",
            "name": Path(filename).name,
            "mime": mime,
            "size": len(data),
            "url": url,
            "width": w,
            "height": h,
        }

    if kind == "video":
        return build_video_attachment(
            filename,
            data,
            frames_json=frames_json,
            duration=duration,
            width=width,
            height=height,
            wav_bytes=wav_bytes,
            transcript=transcript,
            enable_stt=enable_stt,
            stt_fn=stt_fn,
        )

    if len(data) > MAX_DOC_BYTES:
        raise AttachmentError(f"文档超过 {MAX_DOC_BYTES // (1024 * 1024)}MB 限制")

    text = (extract_document_text(filename, data) or "").strip()
    if not text:
        raise AttachmentError("未能从文档中提取到文字内容")

    truncated = len(text) > MAX_TEXT_CHARS
    if truncated:
        text = text[:MAX_TEXT_CHARS]

    return {
        "id": uuid.uuid4().hex,
        "kind": "document",
        "name": Path(filename).name,
        "mime": mime,
        "size": len(data),
        "text": text,
        "chars": len(text),
        "truncated": truncated,
    }


def format_documents_for_prompt(attachments: List[Dict]) -> str:
    """
    Render document attachments as a block for the live request.

    The text is injected into the current turn only. The stored message keeps a
    placeholder, so the same document is not re-sent on every later turn.
    """
    blocks: List[str] = []
    for item in attachments or []:
        if item.get("kind") != "document":
            continue
        name = item.get("name") or "document"
        text = item.get("text") or ""
        suffix = "\n...(内容过长，已截断)" if item.get("truncated") else ""
        blocks.append(f"[附件文档: {name}]\n{text}{suffix}")

    return "\n\n".join(blocks)


# ==================== Shared multimodal fallback helpers ====================

IMAGE_REJECTED: set = set()

_IMAGE_OVERLOAD_HINTS = (
    "too many image",
    "maximum number of image",
    "max_images",
    "image limit",
    "image count",
    "payload too large",
    "request entity too large",
    "entity too large",
    "http 413",
    "prompt is too long",
    "prompt_too_long",
    "context length",
    "context_length",
    "maximum context",
    "exceeds the context",
    "too many tokens",
)

_IMAGE_UNSUPPORTED_HINTS = (
    "does not support image",
    "doesn't support image",
    "not support image",
    "vision is not",
    "not a multimodal",
    "multimodal is not",
    "unknown variant `image_url`",
    "unknown variant 'image_url'",
    "expected a string",
    "content must be a string",
    "invalid content type",
)


def is_image_overload_rejection(chunk: Optional[Dict]) -> bool:
    """True when the provider rejected the request due to image count, payload size, or context overflow."""
    if not isinstance(chunk, dict) or chunk.get("type") != "error":
        return False
    text = str(chunk.get("message") or "").lower()
    if not text:
        return False
    return any(hint in text for hint in _IMAGE_OVERLOAD_HINTS)


def is_image_unsupported_rejection(chunk: Optional[Dict]) -> bool:
    """True when the provider explicitly does not support `image_url` multimodal inputs."""
    if not isinstance(chunk, dict) or chunk.get("type") != "error":
        return False
    if is_image_overload_rejection(chunk):
        return False
    text = str(chunk.get("message") or "").lower()
    if not text:
        return False
    if any(hint in text for hint in _IMAGE_UNSUPPORTED_HINTS):
        return True
    if "image_url" in text and any(
        w in text for w in ("unknown variant", "unsupported", "not support", "invalid", "not allowed")
    ):
        return True
    return ("image input" in text or "multimodal" in text) and any(
        w in text for w in ("unsupported", "not support", "disabled", "unavailable")
    )


def has_image_parts(messages: List[Dict]) -> bool:
    for m in messages:
        content = m.get("content")
        if isinstance(content, list) and any(
            isinstance(p, dict) and p.get("type") == "image_url" for p in content
        ):
            return True
    return False


def strip_image_parts(messages: List[Dict]) -> List[Dict]:
    """Drop image_url parts, flattening pure-text parts back to a string."""
    out: List[Dict] = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            kept = [
                p for p in content
                if not (isinstance(p, dict) and p.get("type") == "image_url")
            ]
            if all(isinstance(p, dict) and p.get("type") == "text" for p in kept):
                text = "\n\n".join(str(p.get("text") or "") for p in kept if p.get("text")).strip()
                m = {**m, "content": text or "[附件]"}
            elif kept:
                m = {**m, "content": kept}
            else:
                m = {**m, "content": "[图片附件]"}
        out.append(m)
    return out
