"""Source probing — the ONLY ingestion this system needs.

No keyframes, no audio: the pilot's GPS track log is the instrument source, so a run's media needs just its
durations and WALL-CLOCK creation times. Several MAIN files are stitched into ONE continuous timeline (segment
i starts at cumulative duration of 0..i-1); each segment's creation_time (UTC) maps a fix's UTC timestamp onto
that stitched timeline: global_t = timeline_offset + (fix_utc − segment_start_utc) — see aerotrackhud/gps.py.

A run folder may ALSO hold raw Insta360 .insv masters (dual fisheye + IMU). Those are NOT concatenated into
full.mp4 — they are a PARALLEL capture of the same recording, consumed on the side by camera.py/attitude.py and
rendered as the pilot-steered perspective view. They carry kind="raw" and contribute nothing to stitched_duration;
main clips carry kind="main".

manifest.json written: {"sources": [{source, kind, width, height, fps, duration, creation_time, timeline_offset}],
"stitched_duration"} (timeline_offset/stitched_duration are over MAIN segments only — the played timeline)."""

import json
import os
import subprocess
import tempfile

from .jsonio import write_json
from .insv import is_insv


def probe_video(video_path: str) -> dict:
    """Duration/fps/resolution metadata + the WALL-CLOCK creation time (UTC ISO) for a source's primary video
    stream — the anchor every GPS fix is aligned against. For an .insv this is lens A's fisheye track."""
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
    manifest.json covering exactly these sources is reused untouched.

    MAIN clips (mp4/mov) define the played timeline — concatenated in filename order, their durations
    accumulating into each segment's timeline_offset. RAW masters (.insv) are probed for reference but carry
    kind="raw" and never enter full.mp4 or stitched_duration; camera.py places them on that axis by measurement."""
    path = os.path.join(run_dir, "manifest.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = json.load(fh)
        srcs = old.get("sources", [])
        # Reuse ONLY when it covers exactly these sources AND every entry carries the full meta downstream
        # needs (older manifests probed raw masters without width/height/duration — those get re-probed).
        if [s.get("source") for s in srcs] == list(video_paths) and all(
                "width" in s and "duration" in s for s in srcs):
            return old

    metas, offset = [], 0.0
    for vp in video_paths:
        meta = probe_video(vp)
        raw = is_insv(vp)
        # Raw masters ride along WITHOUT a timeline_offset (they are not concatenated and nothing places on
        # their axis by stamp — camera.py pairs them with mains and measures the footage<->footage offset).
        metas.append({"source": vp, "kind": "raw" if raw else "main", **meta,
                      **({} if raw else {"timeline_offset": round(offset, 3)})})
        if not raw:
            offset += meta["duration"]

    manifest = {"sources": metas, "stitched_duration": round(offset, 3)}
    write_json(path, manifest)
    return manifest


def stitch_copy(sources_meta, out_path: str) -> str:
    """Concatenate the MAIN sources into ONE seekable file by STREAM COPY (no re-encode — the full footage is
    never burned anymore; the browser plays this and floats the live HUD over it). Raw (.insv) masters are
    skipped — they are a parallel capture, not extra timeline. Idempotent."""
    mains = [s for s in sources_meta if s.get("kind", "main") != "raw"]
    if os.path.exists(out_path):
        return out_path
    list_path = os.path.join(tempfile.gettempdir(), f"thud_concat_{os.getpid()}.txt")
    with open(list_path, "w") as fh:
        for s in mains:
            # the concat demuxer resolves relative paths against the LIST file's dir -> absolute.
            fh.write(f"file '{os.path.abspath(s['source'])}'\n")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", list_path,
         "-c", "copy", out_path],
        check=True,
    )
    os.remove(list_path)
    return out_path
