"""Orchestrator for See-through 2D puppet decomposition and per-companion configs."""
from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import pose_manager
from .. import audio_cpp_job, companion_db
from ..paths import (
    DATA_ROOT,
    UPLOAD_ROOT,
    assert_safe_data_path,
    inochi2d_dir,
    load_app_config,
    models_root,
)

logger = logging.getLogger(__name__)

INOCHI_UPLOAD_DIR = UPLOAD_ROOT / "inochi2d"


def _runtime_dir() -> Path:
    return inochi2d_dir()


def _persistent_requirements_path(pkg_dir: Path) -> Path:
    bundled_req = pkg_dir / "requirements.txt"
    if getattr(sys, "frozen", False) and bundled_req.is_file():
        dst = DATA_ROOT / "inochi2d-requirements.txt"
        try:
            src_text = bundled_req.read_text(encoding="utf-8")
            if not dst.is_file() or dst.read_text(encoding="utf-8") != src_text:
                dst.write_text(src_text, encoding="utf-8")
            return dst
        except OSError:
            pass
    return bundled_req

_JOB_LOCK = asyncio.Lock()
_JOBS: Dict[str, Dict[str, Any]] = {}
_PROCS: Dict[str, subprocess.Popen[bytes]] = {}
_PROBE_CACHE: Dict[Tuple[str, float, int], Dict[str, Any]] = {}


def _kill_proc_tree(proc: Optional[subprocess.Popen[bytes]]) -> None:
    """Immediately terminate *proc* and any child processes so VRAM/ports are freed at once."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except OSError:
        return

    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=3,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            pass
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=1.5)
    except Exception:
        pass


def shutdown_workers() -> int:
    """Synchronously kill every running Live2D decomposition worker. Safe to call repeatedly."""
    stopped = 0
    for cid, proc in list(_PROCS.items()):
        _PROCS.pop(cid, None)
        try:
            was_alive = proc is not None and proc.poll() is None
        except OSError:
            was_alive = False
        _kill_proc_tree(proc)
        if was_alive:
            stopped += 1
        job = _JOBS.get(cid)
        if job and job.get("status") == "running":
            job["status"] = "idle"
            job["stage"] = "cancelled"
            job["progress"] = 0
            job["error"] = ""
    return stopped


atexit.register(shutdown_workers)

DEFAULT_PUPPET_CONFIG: Dict[str, Any] = {
    "motionEnabled": True,
    "breathAmp": 1.0,
    "breathSpeed": 1.0,
    "swayAmp": 0.9,
    "headParallax": 1.0,
    "depthRelief": 1.0,
    "limbMotion": 1.0,
    "eyeTrack": True,
    "blinkRate": 1.0,
    "mouthSens": 1.2,
    "physicsStrength": 1.0,
    "physicsDamping": 0.85,
    "autoChatSync": True,
    "emotion": "neutral",
    "outfit": "",
    "testMouth": 0.0,
    "hiddenLayers": [],
}

_REQUIRED_PROBE_MODULES = [
    "torch",
    "torchvision",
    "diffusers",
    "transformers",
    "accelerate",
    "huggingface_hub",
    "safetensors",
    "timm",
    "einops",
    "kornia",
    "omegaconf",
    "cv2",
    "PIL",
    "numpy",
    "scipy",
    "skimage",
    "psd_tools",
    "pycocotools",
    "yaml",
]

_PROBE_SCRIPT = """
import importlib.util, json
mods = %s
missing = [m for m in mods if importlib.util.find_spec(m) is None]
rt = {"backend": "unknown", "gpuName": "", "vramGb": 0.0, "dtype": "fp32", "torchVersion": "", "offloadDefault": True}
if "torch" not in missing:
    import torch
    rt["torchVersion"] = str(getattr(torch, "__version__", ""))
    cuda_ok = bool(torch.cuda.is_available())
    mps_ok = bool(getattr(torch.backends, "mps", None) and torch.backends.mps.is_available())
    if cuda_ok:
        is_rocm = bool(getattr(torch.version, "hip", None))
        rt["backend"] = "rocm" if is_rocm else "cuda"
        major = 0
        try:
            props = torch.cuda.get_device_properties(0)
            rt["gpuName"] = str(getattr(props, "name", "") or "")
            rt["vramGb"] = round(float(props.total_memory) / (1024.0 ** 3), 1)
            major = int(getattr(props, "major", 0))
        except Exception:
            pass
        bf16 = bool(torch.cuda.is_bf16_supported()) if hasattr(torch.cuda, "is_bf16_supported") else False
        rt["dtype"] = "bf16" if ((is_rocm and bf16) or (not is_rocm and major >= 8 and bf16)) else "fp16"
        rt["offloadDefault"] = rt["vramGb"] <= 0.0 or rt["vramGb"] < 7.5
    elif mps_ok:
        rt["backend"] = "mps"
        rt["gpuName"] = "Apple Silicon (MPS)"
        rt["dtype"] = "fp16"
        rt["offloadDefault"] = False
    else:
        rt["backend"] = "cpu"
        rt["dtype"] = "fp32"
        rt["offloadDefault"] = False
print(json.dumps({"missingDeps": missing, "runtime": rt}))
""" % json.dumps(_REQUIRED_PROBE_MODULES)


def invalidate_env_cache() -> None:
    _PROBE_CACHE.clear()


def _safe_companion_dir(companion_id: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(companion_id or "").strip())
    return clean or "default"


def companion_puppet_dir(companion_id: str) -> Path:
    return INOCHI_UPLOAD_DIR / _safe_companion_dir(companion_id)


def _resolve_python_from_path(raw: str) -> Optional[Path]:
    text = (raw or "").strip()
    if not text:
        return None
    p = Path(text).expanduser()
    if p.is_file():
        return p
    if p.is_dir():
        for sub in (
            p / "Scripts" / "python.exe",
            p / ".venv" / "Scripts" / "python.exe",
            p / "venv" / "Scripts" / "python.exe",
            p / "bin" / "python",
            p / ".venv" / "bin" / "python",
            p / "venv" / "bin" / "python",
            p / "python.exe",
            p / "python",
        ):
            if sub.is_file():
                return sub
    return None


def _find_python() -> Optional[Path]:
    configured = str(load_app_config().get("inochiPythonPath") or "").strip()
    if configured:
        hit = _resolve_python_from_path(configured)
        if hit is not None:
            return hit

    from_env = os.getenv("PEBBLE_INOCHI_PYTHON", "").strip()
    if from_env:
        hit = _resolve_python_from_path(from_env)
        if hit is not None:
            return hit

    pkg_dir = _runtime_dir()
    for candidate in (
        pkg_dir / ".venv" / "Scripts" / "python.exe",
        pkg_dir / "venv" / "Scripts" / "python.exe",
        pkg_dir / ".venv" / "bin" / "python",
        pkg_dir / "venv" / "bin" / "python",
        DATA_ROOT / "inochi2d-venv" / "Scripts" / "python.exe",
        DATA_ROOT / "inochi2d-venv" / "bin" / "python",
    ):
        if candidate.is_file():
            return candidate
    return None


def _has_model_weights(model_dir: Path) -> bool:
    if not (model_dir / "model_index.json").is_file():
        return False
    return any(model_dir.rglob("*.safetensors")) or any(model_dir.rglob("*.bin"))


def _find_model_dir(names: List[str]) -> Optional[Path]:
    mroot = models_root()
    pkg_dir = _runtime_dir()
    bases: List[Path] = []
    for base in (
        mroot,
        mroot / "see-through",
        mroot / "inochi2d",
        mroot / "live2d",
        pkg_dir / "models",
        DATA_ROOT / "models",
    ):
        if base is not None and base not in bases:
            bases.append(base)

    for base in bases:
        if not base.exists():
            continue
        for name in names:
            p = base / name
            if p.is_dir() and _has_model_weights(p):
                return p
    return None


def _probe_python_env(py: Path) -> Dict[str, Any]:
    try:
        st = py.stat()
        key = (str(py), st.st_mtime, st.st_size)
    except OSError:
        return {"missingDeps": list(_REQUIRED_PROBE_MODULES), "runtime": {}}

    cached = _PROBE_CACHE.get(key)
    if cached is not None:
        return cached

    result: Dict[str, Any] = {"missingDeps": [], "runtime": {}}
    try:
        proc = subprocess.run(
            [str(py), "-c", _PROBE_SCRIPT],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = json.loads(proc.stdout.strip().splitlines()[-1])
            if isinstance(parsed, dict):
                result = parsed
        else:
            result = {"missingDeps": ["probe_failed"], "runtime": {}}
    except Exception as exc:
        logger.debug("Inochi2D python probe failed: %s", exc)
        result = {"missingDeps": ["probe_failed"], "runtime": {}}

    _PROBE_CACHE[key] = result
    return result


def get_environment_status(refresh: bool = False) -> Dict[str, Any]:
    if refresh:
        invalidate_env_cache()

    py = _find_python()
    mroot = models_root()
    pkg_dir = _runtime_dir()
    seethrough_dir = pkg_dir / "see-through"
    layerdiff_dir = _find_model_dir(["seethroughv0.0.2_layerdiff3d"])
    marigold_dir = _find_model_dir(["seethroughv0.0.1_marigold", "seethroughv0.0.1_marigol"])

    probe = _probe_python_env(py) if py is not None else {"missingDeps": [], "runtime": {}}
    missing_deps: List[str] = list(probe.get("missingDeps") or [])
    runtime: Dict[str, Any] = dict(probe.get("runtime") or {})

    missing: List[str] = []
    expected_venv = DATA_ROOT / "inochi2d-venv"
    if py is None:
        missing.append(str(expected_venv))
    elif missing_deps:
        missing.append(f"pip deps ({', '.join(missing_deps[:5])}{'...' if len(missing_deps) > 5 else ''})")
    if not seethrough_dir.is_dir():
        missing.append("Inochi2D/see-through")
    if layerdiff_dir is None:
        missing.append("seethroughv0.0.2_layerdiff3d")
    if marigold_dir is None:
        missing.append("seethroughv0.0.1_marigold")

    req_file = _persistent_requirements_path(pkg_dir)

    return {
        "ready": len(missing) == 0,
        "pythonPath": str(py) if py else "",
        "configuredPythonPath": str(load_app_config().get("inochiPythonPath") or ""),
        "expectedVenvDir": str(expected_venv),
        "seethroughPath": str(seethrough_dir) if seethrough_dir.is_dir() else "",
        "modelsRoot": str(mroot),
        "layerdiffPath": str(layerdiff_dir) if layerdiff_dir else "",
        "marigoldPath": str(marigold_dir) if marigold_dir else "",
        "expectedLayerdiffDir": str(mroot / "seethroughv0.0.2_layerdiff3d"),
        "expectedMarigoldDir": str(mroot / "seethroughv0.0.1_marigold"),
        "requirementsPath": str(req_file),
        "missingDeps": missing_deps,
        "runtime": runtime,
        "missing": missing,
    }


def load_puppet_manifest(companion_id: str, pose_id: str = "") -> Optional[Dict[str, Any]]:
    root = companion_puppet_dir(companion_id)
    target_pose = pose_id.strip() or pose_manager.get_active_pose_id(root)
    manifest_path = pose_manager.pose_dir_for(root, target_pose) / "puppet.json"
    if not manifest_path.is_file() and target_pose != "default":
        manifest_path = root / "puppet.json"
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        logger.warning("failed to read puppet manifest: %s", manifest_path, exc_info=True)
        return None


def list_poses(companion_id: str) -> Dict[str, Any]:
    return pose_manager.list_poses(companion_puppet_dir(companion_id))


def select_pose(companion_id: str, pose_id: str) -> Dict[str, Any]:
    root = companion_puppet_dir(companion_id)
    idx = pose_manager.select_pose(root, pose_id)
    return {
        "posesIndex": idx,
        "puppet": load_puppet_manifest(companion_id, idx["activePoseId"]),
    }


def update_pose_meta(
    companion_id: str,
    pose_id: str,
    label: Optional[str] = None,
    trigger_moods: Optional[List[str]] = None,
    trigger_keywords: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return pose_manager.update_pose_meta(
        companion_puppet_dir(companion_id),
        pose_id=pose_id,
        label=label,
        trigger_moods=trigger_moods,
        trigger_keywords=trigger_keywords,
    )


def delete_pose(companion_id: str, pose_id: str) -> Dict[str, Any]:
    root = companion_puppet_dir(companion_id)
    idx = pose_manager.delete_pose(root, pose_id)
    return {
        "posesIndex": idx,
        "puppet": load_puppet_manifest(companion_id, idx["activePoseId"]),
    }


def match_pose_for_cue(
    companion_id: str,
    text: str = "",
    mood: str = "",
    expr_hint: str = "",
) -> Dict[str, Any]:
    root = companion_puppet_dir(companion_id)
    matched = pose_manager.match_pose_for_cue(root, text=text, mood=mood, expr_hint=expr_hint)
    if matched:
        idx = pose_manager.select_pose(root, matched)
        return {
            "matchedPoseId": matched,
            "posesIndex": idx,
            "puppet": load_puppet_manifest(companion_id, matched),
        }
    return {
        "matchedPoseId": None,
        "posesIndex": pose_manager.list_poses(root),
        "puppet": None,
    }


def save_puppet_rig(
    companion_id: str,
    pose_id: str = "",
    anchors_patch: Optional[Dict[str, Any]] = None,
    subjects_patch: Optional[List[Dict[str, Any]]] = None,
    layer_patches: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    root = companion_puppet_dir(companion_id)
    target_pose = pose_id.strip() or pose_manager.get_active_pose_id(root)
    return pose_manager.update_puppet_rig(
        root,
        pose_id=target_pose,
        anchors_patch=anchors_patch,
        subjects_patch=subjects_patch,
        layer_patches=layer_patches,
    )


def _can_run_v1_inproc() -> bool:
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
        return True
    except ImportError:
        return False


def extract_same_pose_v1_expressions(
    companion_id: str,
    source_dir: Path,
    *,
    base_name: str = "",
    pose_id: str = "",
    replace_existing: bool = False,
) -> Dict[str, Any]:
    """Incrementally extract crisp 1:1 V1 same-pose expression overlays without wiping outfits or existing presets."""
    root = companion_puppet_dir(companion_id)
    assert_safe_data_path(root)
    idx = pose_manager.list_poses(root)
    active_pid = str(idx.get("activePoseId") or "default")
    target_pid = pose_id.strip() or active_pid
    pdir = pose_manager.pose_dir_for(root, target_pid)
    if not (pdir / "puppet.json").is_file():
        raise ValueError("当前姿态尚未生成模型，请先生成或一键构建模型后再进行同姿势表情差分")
    comp_dir_name = _safe_companion_dir(companion_id)
    rel_prefix = pose_manager.pose_rel_prefix_for(comp_dir_name, target_pid)

    if _can_run_v1_inproc():
        from . import expression_extractor

        manifest = expression_extractor.extract_same_pose_expressions(
            puppet_dir=pdir,
            source_dir=source_dir,
            base_name=base_name,
            rel_prefix=rel_prefix,
            replace_existing=replace_existing,
        )
    else:
        py = _find_python()
        if py is None:
            raise RuntimeError("当前环境缺少 OpenCV / NumPy，请先在 Live2D 虚拟环境中安装依赖")
        script = (
            "import sys; from pathlib import Path; "
            f"sys.path.insert(0, {str(_runtime_dir())!r}); "
            "import expression_extractor as v1; "
            f"v1.extract_same_pose_expressions(Path({str(pdir)!r}), Path({str(source_dir)!r}), "
            f"base_name={base_name!r}, rel_prefix={rel_prefix!r}, replace_existing={bool(replace_existing)!r})"
        )
        proc = subprocess.run(
            [str(py), "-c", script],
            capture_output=True,
            text=True,
            timeout=180,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "同姿势表情差分失败")[-500:])
        manifest = load_puppet_manifest(companion_id, target_pid)

    return {"puppet": manifest}


def import_psd_puppet(
    companion_id: str,
    psd_path: Path,
    pose_id: str = "",
    pose_label: str = "",
    source_name: str = "",
) -> Dict[str, Any]:
    root = companion_puppet_dir(companion_id)
    assert_safe_data_path(root)
    pid = "default" if (not pose_id.strip() or pose_id.strip() == "default") else pose_id.strip()
    out_dir = pose_manager.pose_dir_for(root, pid)
    assert_safe_data_path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rel_prefix = pose_manager.pose_rel_prefix_for(_safe_companion_dir(companion_id), pid)

    try:
        import numpy  # noqa: F401
        import psd_tools  # noqa: F401
        from . import psd_importer
        has_psd_deps = True
    except ImportError:
        has_psd_deps = False

    if has_psd_deps:
        manifest = psd_importer.import_layered_psd(psd_path, out_dir, rel_prefix, source_name)
    else:
        py = _find_python()
        if py is None:
            raise RuntimeError("当前环境缺少 psd_tools 或 numpy，请先在 Live2D 虚拟环境中安装依赖")
        proc = subprocess.run(
            [
                str(py),
                str(_runtime_dir() / "psd_importer.py"),
                "--psd", str(psd_path),
                "--out", str(out_dir),
                "--rel-prefix", rel_prefix,
                "--source-name", source_name or psd_path.name,
            ],
            capture_output=True,
            text=True,
            timeout=120,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "PSD 解析失败")[-500:])
        manifest = json.loads((out_dir / "puppet.json").read_text(encoding="utf-8"))

    idx = pose_manager.register_pose(root, pid, label=pose_label or Path(source_name or psd_path.name).stem, activate=True)
    return {"puppet": manifest, "posesIndex": idx}


def import_inx_puppet(
    companion_id: str,
    inx_path: Path,
    pose_id: str = "",
    pose_label: str = "",
    source_name: str = "",
) -> Dict[str, Any]:
    root = companion_puppet_dir(companion_id)
    assert_safe_data_path(root)
    pid = "default" if (not pose_id.strip() or pose_id.strip() == "default") else pose_id.strip()
    out_dir = pose_manager.pose_dir_for(root, pid)
    assert_safe_data_path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    rel_prefix = pose_manager.pose_rel_prefix_for(_safe_companion_dir(companion_id), pid)

    try:
        from . import inx_importer
        has_inx_deps = True
    except ImportError:
        has_inx_deps = False

    if has_inx_deps:
        manifest = inx_importer.import_inx_file(inx_path, out_dir, rel_prefix, source_name)
    else:
        py = _find_python()
        if py is None:
            raise RuntimeError("当前环境缺少 numpy，请先在 Live2D 虚拟环境中安装依赖")
        proc = subprocess.run(
            [
                str(py),
                str(_runtime_dir() / "inx_importer.py"),
                "--inx", str(inx_path),
                "--out", str(out_dir),
                "--rel-prefix", rel_prefix,
                "--source-name", source_name or inx_path.name,
            ],
            capture_output=True,
            text=True,
            timeout=120,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "INX 解析失败")[-500:])
        manifest = json.loads((out_dir / "puppet.json").read_text(encoding="utf-8"))

    idx = pose_manager.register_pose(root, pid, label=pose_label or Path(source_name or inx_path.name).stem, activate=True)
    return {"puppet": manifest, "posesIndex": idx}


def load_puppet_config(companion_id: str) -> Dict[str, Any]:
    cfg = dict(DEFAULT_PUPPET_CONFIG)
    cfg_path = companion_puppet_dir(companion_id) / "puppet_config.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            logger.warning("failed to read puppet config: %s", cfg_path, exc_info=True)
    if not isinstance(cfg.get("hiddenLayers"), list):
        cfg["hiddenLayers"] = []
    return cfg


def save_puppet_config(companion_id: str, incoming: Dict[str, Any]) -> Dict[str, Any]:
    pdir = companion_puppet_dir(companion_id)
    assert_safe_data_path(pdir)
    pdir.mkdir(parents=True, exist_ok=True)
    merged = load_puppet_config(companion_id)
    for k in DEFAULT_PUPPET_CONFIG:
        if k in incoming:
            merged[k] = incoming[k]
    if not isinstance(merged.get("hiddenLayers"), list):
        merged["hiddenLayers"] = []
    merged["hiddenLayers"] = [str(x) for x in merged["hiddenLayers"]]

    cfg_path = pdir / "puppet_config.json"
    tmp = cfg_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, cfg_path)
    return merged


def delete_puppet_outfit(companion_id: str, outfit_id: str, pose_id: str = "") -> Dict[str, Any]:
    root = companion_puppet_dir(companion_id)
    target_pose = pose_id.strip() or pose_manager.get_active_pose_id(root)
    pdir = pose_manager.pose_dir_for(root, target_pose)
    assert_safe_data_path(pdir)
    manifest_path = pdir / "puppet.json"
    if not manifest_path.is_file():
        raise FileNotFoundError("未找到 Live2D 模型配置")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    outfits: List[Dict[str, Any]] = list(manifest.get("outfits") or [])
    if len(outfits) <= 1 or not any(o.get("id") == outfit_id for o in outfits):
        raise ValueError("至少需要保留一套基础服装，或该服装不存在")

    manifest["outfits"] = [o for o in outfits if o.get("id") != outfit_id]
    manifest["layers"] = [l for l in manifest.get("layers", []) if l.get("outfit") != outfit_id]

    outfit_dir = pdir / "outfits" / re.sub(r"[^A-Za-z0-9_-]+", "_", outfit_id)
    if outfit_dir.is_dir():
        shutil.rmtree(outfit_dir, ignore_errors=True)

    tmp = manifest_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, manifest_path)

    cfg = load_puppet_config(companion_id)
    if cfg.get("outfit") == outfit_id:
        next_oid = manifest["outfits"][0]["id"] if manifest["outfits"] else ""
        save_puppet_config(companion_id, {"outfit": next_oid})

    return manifest


def get_job_state(companion_id: str) -> Dict[str, Any]:
    return dict(
        _JOBS.get(
            companion_id,
            {"status": "idle", "stage": "", "progress": 0, "error": ""},
        )
    )


def resolve_source_image(companion_id: str, source_rel_path: Optional[str] = None) -> Path:
    candidates: List[str] = []
    if source_rel_path and source_rel_path.strip():
        candidates.append(source_rel_path.strip())

    comp = companion_db.get_companion(companion_id)
    if comp and comp.get("avatar_path"):
        candidates.append(str(comp["avatar_path"]).strip())

    data_root_resolved = DATA_ROOT.resolve()
    uploads_resolved = UPLOAD_ROOT.resolve()
    for rel in candidates:
        cleaned = rel.lstrip("/\\")
        if cleaned.startswith("uploads/"):
            target = (data_root_resolved / cleaned).resolve()
        else:
            target = (uploads_resolved / cleaned).resolve()
        if target.is_relative_to(uploads_resolved) and target.is_file():
            return target

    raise FileNotFoundError("找不到可用于拆层的角色立绘图片")


def resolve_asset_image(companion_id: str, asset_id: int) -> Tuple[Path, str]:
    asset = companion_db.get_companion_asset(companion_id, asset_id)
    if not asset:
        raise FileNotFoundError(f"Asset {asset_id} not found")
    rel = str(asset.get("rel_path") or "").strip().lstrip("/\\")
    data_root_resolved = DATA_ROOT.resolve()
    uploads_resolved = UPLOAD_ROOT.resolve()
    target = (data_root_resolved / rel if rel.startswith("uploads/") else uploads_resolved / rel).resolve()
    if not target.is_relative_to(uploads_resolved) or not target.is_file():
        raise FileNotFoundError(f"Asset file missing: {rel}")
    return target, str(asset.get("name") or target.stem)


async def start_build_job(
    companion_id: str,
    source_path: Path,
    resolution: int = 768,
    steps: int = 20,
    seed: int = 42,
    expr_dir: Optional[Path] = None,
    base_name: str = "",
    outfit_id: str = "",
    outfit_label: str = "",
    no_complete_eye: bool = False,
    pose_id: str = "",
    pose_label: str = "",
) -> Dict[str, Any]:
    env = get_environment_status()
    if not env["ready"]:
        raise RuntimeError(f"2D 拆层环境未就绪，缺少: {', '.join(env['missing'])}")

    existing = _JOBS.get(companion_id)
    if existing and existing.get("status") == "running":
        return dict(existing)

    root = companion_puppet_dir(companion_id)
    target_pose = "default" if (not pose_id.strip() or pose_id.strip() == "default") else pose_id.strip()
    out_dir = pose_manager.pose_dir_for(root, target_pose)
    assert_safe_data_path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Copy source image only for base builds so adding an outfit does not overwrite source portrait
    if outfit_id and (out_dir / "puppet.json").is_file():
        src_copy = source_path
    else:
        src_copy = out_dir / f"source{source_path.suffix.lower() or '.png'}"
        if source_path.resolve() != src_copy.resolve():
            shutil.copy2(source_path, src_copy)

    job = {
        "status": "running",
        "stage": "queued",
        "progress": 5,
        "error": "",
        "startedAt": time.time(),
    }
    _JOBS[companion_id] = job

    asyncio.create_task(
        _run_worker(
            companion_id=companion_id,
            src_copy=src_copy,
            out_dir=out_dir,
            env=env,
            resolution=max(512, min(1280, int(resolution))),
            steps=max(10, min(40, int(steps))),
            seed=int(seed),
            expr_dir=expr_dir,
            base_name=base_name,
            outfit_id=outfit_id,
            outfit_label=outfit_label,
            no_complete_eye=no_complete_eye,
            pose_id=target_pose,
            pose_label=pose_label,
        )
    )
    return dict(job)


async def _run_worker(
    companion_id: str,
    src_copy: Path,
    out_dir: Path,
    env: Dict[str, Any],
    resolution: int,
    steps: int,
    seed: int,
    expr_dir: Optional[Path] = None,
    base_name: str = "",
    outfit_id: str = "",
    outfit_label: str = "",
    no_complete_eye: bool = False,
    pose_id: str = "default",
    pose_label: str = "",
) -> None:
    async with _JOB_LOCK:
        job = _JOBS.get(companion_id)
        if not job or job.get("status") != "running":
            return

        work_dir = out_dir / "_work"
        work_dir.mkdir(parents=True, exist_ok=True)
        # Preserve staged pack_src if expr_dir lives inside work_dir, clean older run artifacts
        for item in work_dir.iterdir():
            if expr_dir and item.resolve() == expr_dir.resolve():
                continue
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)

        rel_prefix = pose_manager.pose_rel_prefix_for(_safe_companion_dir(companion_id), pose_id)
        cmd = [
            env["pythonPath"],
            str(_runtime_dir() / "run_decompose.py"),
            "--srcp",
            str(src_copy),
            "--save_dir",
            str(work_dir),
            "--layerdiff_model",
            env["layerdiffPath"],
            "--marigold_model",
            env["marigoldPath"],
            "--resolution",
            str(resolution),
            "--inference_steps",
            str(steps),
            "--seed",
            str(seed),
            "--offload",
            "auto",
            "--puppet_out",
            str(out_dir),
            "--rel_prefix",
            rel_prefix,
        ]
        if expr_dir is not None:
            cmd.extend(["--expr_dir", str(expr_dir)])
        if base_name:
            cmd.extend(["--base_name", base_name])
        if outfit_id and (out_dir / "puppet.json").is_file():
            cmd.extend(["--outfit_id", outfit_id])
            if outfit_label:
                cmd.extend(["--outfit_label", outfit_label])
        if no_complete_eye:
            cmd.append("--no_complete_eye")

        job["stage"] = "loading"
        job["progress"] = 10

        proc: Optional[subprocess.Popen[bytes]] = None
        try:
            # Use subprocess.Popen + asyncio.to_thread instead of asyncio.create_subprocess_exec
            # because `uvicorn --reload` on Windows runs under SelectorEventLoop, which does not
            # implement _make_subprocess_transport and raises NotImplementedError.
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            audio_cpp_job.adopt(proc)
            _PROCS[companion_id] = proc
            tail_lines: List[str] = []
            assert proc.stdout is not None
            while True:
                raw = await asyncio.to_thread(proc.stdout.readline)
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    tail_lines.append(line)
                    if len(tail_lines) > 30:
                        tail_lines.pop(0)
                    if "Running LayerDiff3D" in line:
                        job["stage"] = "layerdiff"
                        job["progress"] = 25
                    elif "Running Marigold depth" in line:
                        job["stage"] = "depth"
                        job["progress"] = 65
                    elif "Extracting layered output" in line:
                        job["stage"] = "extract"
                        job["progress"] = 80
                    elif "Building puppet manifest" in line:
                        job["stage"] = "puppet"
                        job["progress"] = 90
                    elif "Extracting blink" in line or "Merging outfit layers" in line:
                        job["stage"] = "postprocess"
                        job["progress"] = 95

            rc = await asyncio.to_thread(proc.wait)
            _PROCS.pop(companion_id, None)
            if rc != 0:
                err_msg = "\n".join(tail_lines[-8:]) or f"拆层进程退出码 {rc}"
                job["status"] = "error"
                job["stage"] = "failed"
                job["error"] = err_msg[-600:]
                return

            if outfit_id:
                save_puppet_config(companion_id, {"outfit": outfit_id})

            # Remove temporary PSD / inference artifacts once puppet files are written
            shutil.rmtree(work_dir, ignore_errors=True)

            if (out_dir / "puppet.json").is_file():
                pose_manager.register_pose(
                    companion_puppet_dir(companion_id),
                    pose_id=pose_id,
                    label=pose_label,
                    activate=True,
                )

            job["status"] = "done"
            job["stage"] = "done"
            job["progress"] = 100
            job["error"] = ""
        except asyncio.CancelledError:
            _PROCS.pop(companion_id, None)
            _kill_proc_tree(proc)
            raise
        except Exception as exc:
            _PROCS.pop(companion_id, None)
            _kill_proc_tree(proc)
            logger.exception("inochi2d worker failed")
            job["status"] = "error"
            job["stage"] = "failed"
            job["error"] = str(exc)


async def cancel_build_job(companion_id: str) -> Dict[str, Any]:
    proc = _PROCS.pop(companion_id, None)
    _kill_proc_tree(proc)
    job = _JOBS.get(companion_id)
    if job and job.get("status") == "running":
        job["status"] = "idle"
        job["stage"] = "cancelled"
        job["progress"] = 0
        job["error"] = ""
    return get_job_state(companion_id)
