"""Web service: expose AeroTrackHUD runs + pipeline over HTTP (LAN trust model, no auth).

Run list with metadata, per-run detail (aligned track log, field geometry, the stitched full footage
played under the LIVE web HUD, highlight clips once burned), media streaming WITH Range requests so
browsers can seek without local file access.
The user's footage library is shown by the library picker GROUPED BY FOLDER — one folder per analysis:
selecting a folder's clips stitches them in filename order and copies that folder's track*.csv logs
into the run dir automatically; chunked/resumable upload covers ~GB files. A single serialized job queue
runs the pipeline in the background with stage-level progress.

Run with:  python serve.py   # binds host + port from aerotrackhud.json (see aerotrackhud.example.json)
"""

import dataclasses
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import uuid

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import RunConfig, load_run_config, save_run_config
from .field import load_field
from .gps import load_gps
from .jobs import manager as job_manager
from .jsonio import write_json
from .pipeline import write_sources
from .settings import load_settings

# Project root = repo layout: <root>/aerotrackhud/server.py -> data/runs lives at <root>/data.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS = load_settings()  # machine-local config (gitignored); defaults = upload-only + 0.0.0.0:8000
RUNS_DIR = os.path.join(ROOT, "data", "runs")
UPLOADS_DIR = os.path.join(ROOT, "data", "uploads")

# The footage library shown by the library picker — ONE FOLDER PER ANALYSIS: each subfolder holds one
# flight's mp4 clips (stitched in filename order) plus its ForeFlight track*.csv logs, which get copied
# into the run dir automatically. Root-level loose clips are offered too. Imports may only reference
# files inside this root (or an upload), never arbitrary paths. None = no library configured -> the
# picker honestly shows nothing and runs come from uploads only.
MEDIA_DIR = SETTINGS["media_dir"]

app = FastAPI(title="AeroTrackHUD — GPS-track HUD overlay + clock alignment")


@app.on_event("startup")
def _start_worker():
    job_manager.start()  # single serialized analysis worker


# ---------------------------------------------------------------- helpers ----

def _run_dir(name: str) -> str:
    """Resolve a run name to its directory, refusing anything outside RUNS_DIR."""
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name or ""):
        raise HTTPException(status_code=404, detail="No such run")
    path = os.path.realpath(os.path.join(RUNS_DIR, name))
    if os.path.realpath(RUNS_DIR) not in path or not os.path.isdir(path):
        raise HTTPException(status_code=404, detail="No such run")
    return path


def _load_json(path: str, default=None):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _run_meta(name: str) -> dict:
    """Summary metadata for one run (tolerant of partially-analyzed runs)."""
    run_dir = os.path.join(RUNS_DIR, name)
    manifest = _load_json(os.path.join(run_dir, "manifest.json"), {}) or {}
    gdoc = load_gps(run_dir)
    hl = _load_json(os.path.join(run_dir, "highlights.json")) or {}
    return {
        "name": name,
        "source_count": len(manifest.get("sources", [])),
        "duration_s": manifest.get("stitched_duration"),
        "fix_count": len(gdoc["points"]) if gdoc else None,
        "has_gps": gdoc is not None,
        "has_full": os.path.exists(os.path.join(run_dir, "full.mp4")),
        "highlight_count": len(hl.get("items", [])),
        "burned_count": sum(1 for it in hl.get("items", []) if it.get("clip")),
        "analyzed_at": os.path.getmtime(os.path.join(run_dir, "manifest.json")) if os.path.exists(os.path.join(run_dir, "manifest.json")) else None,
        "job": _load_json(os.path.join(run_dir, "job.json")),
    }


# ------------------------------------------------------------ run data ----

@app.get("/api/runs")
def api_runs():
    """List all runs with metadata (newest-analyzed first)."""
    if not os.path.isdir(RUNS_DIR):
        return {"runs": []}
    names = sorted(
        n for n in os.listdir(RUNS_DIR) if os.path.isdir(os.path.join(RUNS_DIR, n)) and not n.startswith(".")
    )
    metas = [_run_meta(n) for n in names]
    metas.sort(key=lambda m: (m["analyzed_at"] or 0, m["name"]), reverse=True)
    return {"runs": metas}


@app.get("/api/runs/{name}")
def api_run_detail(name: str):
    """Everything the UI needs to render one run."""
    run_dir = _run_dir(name)
    manifest = _load_json(os.path.join(run_dir, "manifest.json"), {}) or {}
    hl = _load_json(os.path.join(run_dir, "highlights.json")) or {}

    return {
        "name": name,
        "meta": _run_meta(name),
        "config": dataclasses.asdict(load_run_config(run_dir)) if os.path.exists(os.path.join(run_dir, "config.json")) else None,
        "sources": manifest.get("sources", []),
        "stitched_duration": manifest.get("stitched_duration"),
        "gps": load_gps(run_dir),  # aligned track log (points + clock) for both HUDs
        "field": load_field(run_dir),  # real airport + runway geometry (TRUE bearings) drawn by both HUDs
        "full": "full.mp4" if os.path.exists(os.path.join(run_dir, "full.mp4")) else None,  # played with the LIVE web HUD
        "highlights": hl.get("items", []),  # each item carries its clip path only once burned
    }


# ------------------------------------------------ media library (picker) ----

def _media_root() -> str:
    return os.path.realpath(MEDIA_DIR) if MEDIA_DIR else ""


def _in_media_dir(path: str) -> bool:
    """True iff media_dir is configured AND realpath(path) is a file inside the footage folder."""
    if not MEDIA_DIR:
        return False  # no library configured -> nothing can be "inside" it (upload-only mode)
    real = os.path.realpath(path)
    return real.startswith(_media_root() + os.sep) and os.path.isfile(real)


def _probe_duration(path: str):
    """Clip duration in seconds via ffprobe (None when unreadable)."""
    ffprobe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
            capture_output=True, text=True, timeout=30,
        )
        return round(float(json.loads(out.stdout)["format"]["duration"]), 3)
    except Exception:
        return None


def _is_log(name: str) -> bool:
    """ForeFlight track log by NAME (starts with 'track', .csv — mirrors gps.find_track_files)."""
    base, ext = os.path.splitext(name)
    return base.lower().startswith("track") and ext.lstrip(".").lower() == "csv"


@app.get("/api/media")
def api_media():
    """List the footage library grouped by folder — ONE FOLDER PER ANALYSIS. Each subfolder of the root
    is one analysis unit: its mp4 clips (name order = stitch order) and raw .insv masters (parallel capture,
    never stitched — their IMU drives the measured attitude channels), plus its track*.csv logs, which are
    copied into the run dir on creation. Root-level loose clips + logs go under a '(loose clips)' group."""
    root = _media_root()
    if not os.path.isdir(root):
        return {"root": MEDIA_DIR, "groups": []}

    def fobj(path):
        return {
            "name": os.path.basename(path),
            "path": path,
            "size_bytes": os.path.getsize(path),
            "duration_s": _probe_duration(path),
            "modified": os.path.getmtime(path),
        }

    def is_log(name):  # ForeFlight exports: name starts with 'track', .csv (mirrors gps.find_track_files)
        return _is_log(name)

    groups = []
    loose_videos, loose_logs = [], []
    for name in sorted(os.listdir(root), key=str.lower):
        path = os.path.join(root, name)
        ext = os.path.splitext(name)[1].lstrip(".").lower()
        if os.path.isdir(path):
            videos, logs = [], []
            for fname in sorted(os.listdir(path), key=str.lower):
                fpath = os.path.join(path, fname)
                fext = os.path.splitext(fname)[1].lstrip(".").lower()
                if not os.path.isfile(fpath):
                    continue
                if fext in ("mp4", "insv"):
                    videos.append(fobj(fpath))  # linear footage + raw masters are offered; .lrv sidecars skipped
                elif is_log(fname):
                    logs.append({"name": fname, "path": fpath})
            if videos:  # a folder without clips is not an analysis unit
                groups.append({"name": name, "videos": videos, "logs": logs})
        elif ext in ("mp4", "insv"):
            loose_videos.append(fobj(path))
        elif is_log(name):
            loose_logs.append({"name": name, "path": path})
    if loose_videos or loose_logs:
        groups.append({"name": "(loose clips)", "videos": loose_videos, "logs": loose_logs})
    return {"root": MEDIA_DIR, "groups": groups}


@app.get("/api/media/file")
def api_media_file(request: Request, path: str = ""):
    """Stream a library file (Range-aware) so the browser can preview before analysis."""
    if not _in_media_dir(path):
        raise HTTPException(status_code=403, detail="Not a file inside the media library")
    return serve_file(request, os.path.realpath(path))


# ------------------------------------------- create runs (import + upload) ----

def _create_run(name: str, videos: list, gps_offset_s=None, logs=None) -> dict:
    """Create <run_dir> with config.json + sources.json (+ copied-in track logs) and enqueue analysis."""
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name or ""):
        raise HTTPException(status_code=400, detail="Invalid run name (letters/digits/._-)")
    run_dir = os.path.join(RUNS_DIR, name)
    if os.path.exists(run_dir):
        raise HTTPException(status_code=409, detail=f"Run '{name}' already exists — completed runs are never overwritten")

    os.makedirs(run_dir)
    try:
        write_sources(run_dir, videos=videos)
        for lp in logs or []:  # the folder's track logs become part of the run (self-contained dir)
            shutil.copy2(lp, os.path.join(run_dir, os.path.basename(lp)))
        save_run_config(
            run_dir,
            RunConfig(gps_offset_s=None if gps_offset_s is None else float(gps_offset_s)),
        )
    except Exception:
        shutil.rmtree(run_dir, ignore_errors=True)  # don't leave a half-created run behind
        raise
    job_manager.enqueue(run_dir)
    return _run_meta(name)


@app.post("/api/runs")
async def api_create_run(request: Request):
    """Create a run from library picks (paths must be inside the media folder).

    Multiple videos are stitched into one timeline; the UI sends them in filename
    order so stitch order never depends on click order.
    """
    body = await request.json()
    paths = [os.path.abspath(p) for p in (body.get("paths") or [])]
    if not paths:
        raise HTTPException(status_code=400, detail="paths required")
    videos = []
    for p in paths:
        if not _in_media_dir(p):
            raise HTTPException(status_code=400, detail=f"Source file not found in the media library: {p}")
        videos.append(p)
    # Folder-per-analysis: every track log sitting next to a selected clip comes along too — copied
    # into the run dir (self-contained), exactly as if the pilot had dropped it there by hand.
    logs, seen = [], set()
    for v in videos:
        d = os.path.dirname(v)
        if d in seen:
            continue
        seen.add(d)
        for f in sorted(os.listdir(d)):
            if _is_log(f):
                logs.append(os.path.join(d, f))
    meta = _create_run(
        body.get("name") or "",
        videos,
        gps_offset_s=body.get("gps_offset_s"),
        logs=logs,
    )
    return {"ok": True, "run": meta}


# ---- chunked/resumable upload (source files are huge: ~GB GoPro clips) ------

def _staged_file(upload_id: str) -> tuple:
    if not re.fullmatch(r"[a-f0-9]{12}", upload_id or ""):
        raise HTTPException(status_code=404, detail="No such upload")
    meta_path = os.path.join(UPLOADS_DIR, ".staging", upload_id, "meta.json")
    if not os.path.exists(meta_path):
        raise HTTPException(status_code=404, detail="No such upload")
    with open(meta_path) as fh:
        meta = json.load(fh)
    return meta["filename"], os.path.join(UPLOADS_DIR, ".staging", upload_id, meta["filename"])


@app.post("/api/uploads")
async def upload_create(request: Request):
    body = await request.json()
    filename = os.path.basename(body.get("filename") or "")
    if not re.fullmatch(r"[A-Za-z0-9._ -+()]+", filename):
        raise HTTPException(status_code=400, detail="Invalid filename")
    uid = uuid.uuid4().hex[:12]
    staging = os.path.join(UPLOADS_DIR, ".staging", uid)
    os.makedirs(staging)
    write_json(os.path.join(staging, "meta.json"), {"filename": filename})
    return {"upload_id": uid, "offset": 0}


@app.get("/api/uploads/{uid}")
def upload_status(uid: str):
    _, staged = _staged_file(uid)
    received = os.path.getsize(staged) if os.path.exists(staged) else 0
    return {"received": received}


@app.post("/api/uploads/{uid}/chunk")
async def upload_chunk(uid: str, request: Request):
    """Append one chunk; the client must send `offset` == bytes already stored (resumable)."""
    filename, staged = _staged_file(uid)
    chunk = await request.body()  # drain body BEFORE any error response so clients never see torn connections
    try:
        offset = int(request.query_params.get("offset", ""))
    except ValueError:
        raise HTTPException(status_code=400, detail="Bad offset")
    received = os.path.getsize(staged) if os.path.exists(staged) else 0
    if offset != received:
        # Resumable-upload contract: client re-queries GET /api/uploads/{uid} and retries from `received`.
        raise HTTPException(status_code=409, detail=f"Offset mismatch: server has {received} bytes")
    with open(staged, "ab") as fh:
        fh.write(chunk)
    return {"offset": received + len(chunk), "filename": filename}


@app.post("/api/uploads/{uid}/complete")
async def upload_complete(uid: str, request: Request):
    """Finish an upload batch: move every staged file into place and create + enqueue ONE run.

    A flight is a BATCH (mp4 exports + raw .insv masters + track*.csv logs), so the client lists every
    upload_id here — not just the last. Files split by name exactly like the library picker: track logs
    become the run's GPS source; everything else is footage, stitched in filename order (raws ride along
    as parallel capture, never concatenated)."""
    body = await request.json()
    uids = [uid] + [u for u in (body.get("upload_ids") or []) if u != uid]

    dest_dir = os.path.join(UPLOADS_DIR, ".complete")
    os.makedirs(dest_dir, exist_ok=True)
    videos, logs = [], []
    for u in uids:
        filename, staged = _staged_file(u)
        if not os.path.exists(staged):
            raise HTTPException(status_code=404, detail=f"Upload {u} has no data")
        dest = os.path.join(dest_dir, filename)
        shutil.move(staged, dest)
        (logs if _is_log(filename) else videos).append(dest)
    videos.sort(key=lambda p: os.path.basename(p).lower())  # filename order = stitch order (library rule)

    meta = _create_run(
        body.get("run_name") or "",
        videos,
        gps_offset_s=body.get("gps_offset_s"),
        logs=logs,
    )
    for u in uids:
        shutil.rmtree(os.path.join(UPLOADS_DIR, ".staging", u), ignore_errors=True)
    return {"ok": True, "run": meta}


@app.post("/api/runs/{name}/retry")
def api_run_retry(name: str):
    """Re-queue a finished/failed run; idempotent stages reuse completed work and resume.

    Runs analyzed via the CLI (no job.json) stay read-only for the web layer.
    """
    run_dir = _run_dir(name)
    job_path = os.path.join(run_dir, "job.json")
    if not os.path.exists(job_path):
        raise HTTPException(status_code=409, detail=f"Run '{name}' has no analysis job (completed runs are read-only)")
    with open(job_path) as fh:
        state = json.load(fh)
    if state.get("status") in ("queued", "running"):
        raise HTTPException(status_code=409, detail=f"Job already {state.get('status')}")
    job_manager.enqueue(run_dir)
    return {"ok": True, "run": _run_meta(name)}


@app.post("/api/runs/{name}/settings")
async def api_settings(name: str, request: Request):
    """Persist ALL live-HUD settings at once (clock offset + trail windows) and re-run analysis.

    Everything is FINE-TUNED LIVE in the browser first: every fix carries raw_t, so the HUD shifts
    instantly as you type — watch the footage until the HUD matches what is visibly on screen, THEN
    apply here. `offset_s` = camera clock error (positive = camera ran FAST); tail/head = seconds of
    flown track kept BEHIND / future path shown AHEAD; pip_yaw_deg/pip_pitch_deg = where the perspective
    PiP looks (degrees right/up of the nose, body-fixed — runs with raw masters only), pip_zoom magnifies
    both axes, pip_aspect widens the canvas at fixed focal, pip_sync_s fine-adjusts time between the two
    sources. The stitcher knobs (defaults/ranges = the reference tuner's PARAMS): pip_focal is THE lens scale
    ("far objects don't meet" — tune it first), pip_rim each image circle's usable radius; pip_b_yaw_deg/
    pip_b_pitch_deg tilt the inside lens axis left-right/up-down and pip_mount_roll_deg twists its frame
    (content still offset after the scale is right? these do it), pip_b_cx/pip_b_cy shift its disk center,
    pip_mount_mirrored flips BOTH tracks' chirality; pip_seam_deg centers the candidate band the cut routes
    through, pip_feather_deg is edge softness, pip_colour colour-matching strength, pip_seam_search_deg how
    far the measured cut line may steer around objects; and audio_source picks which mic the burned clips
    carry ("main" = the mp4 footage's track, "raw" = the paired .insv master's). The seam CURVE itself is
    measured from footage by virtcam.estimate_seam under whatever these knobs say — so ANY change re-queues
    the pipeline, which re-estimates it and re-burns every clip with the new look. Apply with unchanged
    values is a cheap no-op."""
    run_dir = _run_dir(name)
    body = await request.json()
    try:
        offset_s = float(body.get("offset_s"))
        tail_s, head_s = float(body.get("tail_s")), float(body.get("head_s"))
        zoom = float(body.get("zoom", 1.0))
        pip_yaw, pip_pitch = float(body.get("pip_yaw_deg", 0.0)), float(body.get("pip_pitch_deg", 0.0))
        pip_zoom, pip_aspect = float(body.get("pip_zoom", 1.0)), float(body.get("pip_aspect", 1.0))
        pip_sync = float(body.get("pip_sync_s", 0.0))
        focal, rim = float(body.get("pip_focal", 593.0)), float(body.get("pip_rim", 968.0))
        pip_roll = float(body.get("pip_mount_roll_deg", 0.0))
        seam_c = float(body.get("pip_seam_deg", 90.0))
        b_yaw, b_pitch = float(body.get("pip_b_yaw_deg", 0.0)), float(body.get("pip_b_pitch_deg", 0.0))
        b_cx, b_cy = float(body.get("pip_b_cx", 0.0)), float(body.get("pip_b_cy", 0.0))
        search = float(body.get("pip_seam_search_deg", 3.7))
        feather = float(body.get("pip_feather_deg", 1.0))
        colour = float(body.get("pip_colour", 1.0))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="offset_s, tail_s and head_s must be numbers (seconds); zoom a number")
    if not (5.0 <= tail_s <= 3600.0) or not (5.0 <= head_s <= 3600.0):
        raise HTTPException(status_code=400, detail="trail windows must be between 5 and 3600 seconds")
    if not (0.25 <= zoom <= 4.0):
        raise HTTPException(status_code=400, detail="zoom must be between 0.25 and 4")
    if not (-180.0 <= pip_yaw <= 180.0) or not (-90.0 <= pip_pitch <= 90.0):
        raise HTTPException(status_code=400, detail="PiP look direction must stay within yaw ±180° / pitch ±90°")
    if not (0.25 <= pip_zoom <= 4.0):
        raise HTTPException(status_code=400, detail="pip_zoom must be between 0.25 and 4")
    if not (0.5 <= pip_aspect <= 3.0):
        raise HTTPException(status_code=400, detail="pip_aspect must be a w/h ratio between 0.5 and 3")
    if abs(pip_sync) > 10.0:
        raise HTTPException(status_code=400, detail="pip_sync_s must stay within ±10 seconds")
    if not (540.0 <= focal <= 650.0):
        raise HTTPException(status_code=400, detail="pip_focal must stay within 540..650")
    if not (930.0 <= rim <= 1000.0):
        raise HTTPException(status_code=400, detail="pip_rim must stay within 930..1000")
    if not (-5.0 <= pip_roll <= 5.0):
        raise HTTPException(status_code=400, detail="pip_mount_roll_deg must stay within ±5°")
    if not (85.0 <= seam_c <= 95.0):
        raise HTTPException(status_code=400, detail="pip_seam_deg must stay within 85..95")
    if not (-5.0 <= b_yaw <= 5.0) or not (-5.0 <= b_pitch <= 5.0):
        raise HTTPException(status_code=400, detail="inside-lens tilt must stay within ±5°")
    if abs(b_cx) > 0.03 or abs(b_cy) > 0.03:
        raise HTTPException(status_code=400, detail="inside-lens center offset must stay within ±0.03 of the disk half-width")
    if not (0.0 <= search <= 6.0):
        raise HTTPException(status_code=400, detail="pip_seam_search_deg must be between 0 and 6")
    if not (0.1 <= feather <= 6.0):
        raise HTTPException(status_code=400, detail="pip_feather_deg must be between 0.1 and 6")
    if not (0.0 <= colour <= 1.5):
        raise HTTPException(status_code=400, detail="pip_colour must be between 0 and 1.5")
    mirrored = bool(body.get("pip_mount_mirrored", False))
    audio = str(body.get("audio_source", "main"))
    if audio not in ("main", "raw"):
        raise HTTPException(status_code=400, detail="audio_source must be 'main' or 'raw'")
    cfg_path = os.path.join(run_dir, "config.json")
    if not os.path.exists(cfg_path):
        raise HTTPException(status_code=409, detail=f"Run '{name}' has no config to update")
    cfg = load_run_config(run_dir)
    new = {"gps_offset_s": offset_s, "tail_s": tail_s, "head_s": head_s, "zoom": zoom,
           "pip_yaw_deg": pip_yaw, "pip_pitch_deg": pip_pitch, "pip_zoom": pip_zoom,
           "pip_aspect": pip_aspect, "pip_sync_s": pip_sync, "audio_source": audio,
           "pip_focal": focal, "pip_rim": rim,
           "pip_mount_roll_deg": pip_roll, "pip_mount_mirrored": mirrored,
           "pip_seam_deg": seam_c,
           "pip_b_yaw_deg": b_yaw, "pip_b_pitch_deg": b_pitch,
           "pip_b_cx": b_cx, "pip_b_cy": b_cy, "pip_seam_search_deg": search,
           "pip_feather_deg": feather, "pip_colour": colour}
    changed = any(new[k] != getattr(cfg, k) for k in new)
    for k, v in new.items():
        setattr(cfg, k, v)
    save_run_config(run_dir, cfg)
    if changed:  # burned clips show the OLD settings -> clear their markers so every window re-burns
        hpath = os.path.join(run_dir, "highlights.json")
        hdoc = _load_json(hpath) or {}
        for item in hdoc.get("items", []):
            item.pop("burned", None)
        write_json(hpath, hdoc)
    job_manager.enqueue(run_dir)
    return {"ok": True, **new}




@app.post("/api/runs/{name}/highlights")
async def api_highlights(name: str, request: Request):
    """Replace the run's highlight windows (pilot-owned list) and re-run so they get burned.
    Windows whose [start,end] is unchanged keep their existing clip file — only changed windows are
    re-burned on the next pass.

    Body: {"items": [{kind, label, start, end}, ...]} in stitched-timeline seconds. Detection only
    seeds this list while the clock offset stays put; after that every edit or custom window here is
    what gets burned — until a DIFFERENT offset is applied, which re-detects (windows are timeline
    positions: realigning moves every event along the footage)."""
    run_dir = _run_dir(name)
    body = await request.json()
    raw = body.get("items")
    if not isinstance(raw, list):
        raise HTTPException(status_code=400, detail="items must be a list of {kind,label,start,end}")
    old_items = ((_load_json(os.path.join(run_dir, "highlights.json")) or {}).get("items")) or []
    taken, items = set(), []
    for it in raw:
        kind = str((it or {}).get("kind") or "")
        try:
            start, end = float(it["start"]), float(it["end"])
        except (TypeError, ValueError, KeyError):
            raise HTTPException(status_code=400, detail=f"window {kind!r} needs numeric start/end")
        if not re.fullmatch(r"[a-z-]{1,20}", kind) or end <= start:
            raise HTTPException(status_code=400, detail=f"bad window (kind={kind!r}, start={start}, end={end})")
        new_it = {"kind": kind, "label": str(it.get("label") or kind), "start": start, "end": end}
        for oi in old_items:  # unchanged window -> carry its burned state so re-run skips it (incremental)
            if id(oi) in taken or not oi.get("clip"):
                continue
            if str(oi.get("kind")) == kind and float(oi["start"]) == start and float(oi["end"]) == end:
                new_it["clip"] = oi["clip"]
                new_it["burned"] = [start, end]
                taken.add(id(oi))
                break
        items.append(new_it)
    cfg = load_run_config(run_dir)  # stamp the alignment these windows belong to (same rule as detection)
    write_json(os.path.join(run_dir, "highlights.json"), {"aligned_at": cfg.gps_offset_s, "items": items})
    job_manager.enqueue(run_dir)
    return {"ok": True, "count": len(items)}


# ------------------------------------------------------- media + Range ----

_CHUNK = 1 << 16

# mimetypes guesses wrong for these (e.g. .m4a -> audio/mp4a-latm, which Safari refuses).
_CT_OVERRIDES = {".m4a": "audio/mp4", ".mp4": "video/mp4", ".mov": "video/quicktime"}


def _ctype(path: str) -> str:
    return _CT_OVERRIDES.get(os.path.splitext(path)[1].lower()) or mimetypes.guess_type(path)[0] or "application/octet-stream"


def _stream_range(path: str, start: int, end: int):
    """Generator yielding file bytes [start, end] inclusive."""
    remaining = end - start + 1
    with open(path, "rb") as fh:
        fh.seek(start)
        while remaining > 0:
            block = fh.read(min(_CHUNK, remaining))
            if not block:
                break
            remaining -= len(block)
            yield block


def serve_file(request: Request, path: str) -> Response:
    """Serve a file honoring Range requests (206 + Content-Range) so <video> seeking works.

    Conditional GETs are honored too: ETag = md5("<mtime>-<size>") — exactly what Starlette's
    FileResponse generates internally — answered with 304. Every response is Cache-Control:
    no-cache, so a regenerated artifact NEVER shows stale in the browser; without this
    browsers apply heuristic freshness and keep rendering the old copy."""
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="File not found")
    st = os.stat(path)
    etag = '"' + hashlib.md5(f"{st.st_mtime}-{st.st_size}".encode(), usedforsecurity=False).hexdigest() + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    size = st.st_size
    ctype = _ctype(path)

    header = request.headers.get("range")
    if not header:
        return FileResponse(
            path, media_type=ctype,
            headers={"Accept-Ranges": "bytes", "Cache-Control": "no-cache"},
        )

    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not match or (not match.group(1) and not match.group(2)):
        # Malformed/unsupported range -> whole file.
        return FileResponse(
            path, media_type=ctype,
            headers={"Accept-Ranges": "bytes", "Cache-Control": "no-cache"},
        )

    start_s, end_s = match.group(1), match.group(2)
    if start_s:
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    else:  # suffix range: last N bytes
        length = int(end_s)
        start, end = max(0, size - length), size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
        )

    return StreamingResponse(
        _stream_range(path, start, end),
        status_code=206,
        media_type=ctype,
        headers={
            "Content-Range": f"bytes {start}-{end}/{size}",
            "Content-Length": str(end - start + 1),
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-cache",
        },
    )


@app.get("/runs/{name}/{rel:path}")
def run_media(name: str, rel: str, request: Request):
    """Serve any artifact inside a run dir (full.mp4, highlights/*.mp4...) with Range."""
    run_dir = _run_dir(name)
    path = os.path.realpath(os.path.join(run_dir, *rel.split("/")))
    if not path.startswith(run_dir + os.sep):
        raise HTTPException(status_code=403, detail="Outside run directory")
    return serve_file(request, path)


# --- SPA (built React app) last: API routes above take precedence. -----------
_dist = os.path.join(ROOT, "web", "dist")
if not os.path.isdir(_dist):  # placeholder before `npm run build` has ever run
    os.makedirs(_dist, exist_ok=True)
    with open(os.path.join(_dist, "index.html"), "w") as fh:
        fh.write("<h1>AeroTrackHUD</h1><p>web/dist not built yet — run npm run build in web/</p>")
app.mount("/", StaticFiles(directory=_dist, html=True), name="spa")
