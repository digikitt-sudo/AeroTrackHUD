"""Source probing — the ONLY ingestion this system needs.

No keyframes, no audio: the pilot's GPS track log is the instrument source, so a run's media
needs just its durations and WALL-CLOCK creation times. Several files are stitched into ONE
continuous timeline (segment i starts at cumulative duration of 0..i-1); each segment's
creation_time (UTC) is what maps a fix's UTC timestamp onto that stitched timeline:
global_t = timeline_offset + (fix_utc − segment_start_utc) — see aerotrackhud/gps.py.

manifest.json written: {"sources": [{source, width, height, fps, duration, creation_time,
timeline_offset}], "stitched_duration"}

The stitched timeline is ALSO materialized as one stream-copied full.mp4 — the browser plays that and
floats the live HUD over it. The full footage is never re-encoded/burned; only highlight clips are.
"""

import json
import os
import subprocess
import tempfile

from .jsonio import write_json


def probe_video(video_path: str) -> dict:
    """Duration/fps/resolution metadata + the WALL-CLOCK creation time (UTC ISO) for the video
    stream — the anchor every GPS fix is aligned against."""
    # NB: this ffprobe build cannot FILTER tags via -show_entries (the selector is silently
    # ignored), so the format section is requested whole and parsed here.
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,nb_frames,duration",
        "-show_format",
        "-of", "json", video_path,
    ]
    out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    data = json.loads(out)
    stream = data["streams"][0]
    num, _, den = str(stream.get("r_frame_rate", "30/1")).partition("/")
    fps = float(num) / float(den or 1)
    return {
        "width": int(stream["width"]),
        "height": int(stream["height"]),
        "fps": fps,
        "duration": float(data["format"]["duration"]),
        "creation_time": (data["format"].get("tags") or {}).get("creation_time"),
    }


def ingest_videos(video_paths: list, run_dir: str) -> dict:
    """Probe every source and write the stitched-timeline manifest. Idempotent: an existing
    manifest.json covering exactly these sources is reused untouched."""
    path = os.path.join(run_dir, "manifest.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = json.load(fh)
        if [s.get("source") for s in old.get("sources", [])] == list(video_paths):
            return old

    metas, offset = [], 0.0
    for vp in video_paths:
        meta = probe_video(vp)
        metas.append({"source": vp, **meta, "timeline_offset": round(offset, 3)})
        offset += meta["duration"]

    manifest = {"sources": metas, "stitched_duration": round(offset, 3)}
    write_json(path, manifest)
    return manifest


def stitch_copy(sources_meta, out_path: str) -> str:
    """Concatenate the sources into ONE seekable file by STREAM COPY (no re-encode — the full footage
    is never burned anymore; the browser plays this and floats the live HUD over it). Idempotent."""
    if os.path.exists(out_path):
        return out_path
    list_path = os.path.join(tempfile.gettempdir(), f"thud_concat_{os.getpid()}.txt")
    with open(list_path, "w") as fh:
        for s in sources_meta:
            # the concat demuxer resolves relative paths against the LIST file's dir -> absolute.
            fh.write(f"file '{os.path.abspath(s['source'])}'\n")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", list_path,
         "-c", "copy", out_path],
        check=True,
    )
    os.remove(list_path)
    return out_path
