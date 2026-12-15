"""End-to-end orchestration (used by BOTH the CLI main.py and the web service).

A run is fully described by its directory: <run_dir>/config.json (the persisted camera-clock offset +
trail windows + zoom + PiP look direction — NOTHING else; the AGL ground reference comes from sampled terrain,
falling back to the looked-up airport elevation) plus <run_dir>/sources.json listing the source media. The whole product:

    probe sources -> stitch full.mp4 (stream copy, never burned) -> align the pilot's GPS track log
    to the footage clock (auto first) -> the pilot watches the full footage with the LIVE web HUD and
    fine-tunes -> once they APPLY a final offset, takeoff/landing/cruise highlights are detected from
    the aligned track and burned with the same HUD.

`on_stage(stage, status)` is called as each stage starts/finishes so callers can surface live
progress (CLI prints; the web job queue persists to job.json). Everything here is idempotent: a
re-run reuses finished work and only redoes what its inputs changed under.
"""

import json
import os

from .jsonio import write_json


def write_sources(run_dir: str, videos: list) -> str:
    return write_json(os.path.join(run_dir, "sources.json"), {"videos": [os.path.abspath(v) for v in videos]})


def read_sources(run_dir: str) -> dict:
    with open(os.path.join(run_dir, "sources.json"), encoding="utf-8") as fh:
        return json.load(fh)


def run_pipeline(run_dir: str, on_stage=None) -> dict:
    """Run every stage for this run; idempotent (finished stages are reused)."""

    def stage(name, status):
        if on_stage:
            on_stage(name, status)

    sources = read_sources(run_dir)
    videos = sources.get("videos") or []
    if not videos:
        raise ValueError(f"{run_dir}: sources.json lists no source video — nothing to overlay onto")

    # ---- Probe the footage (durations + wall-clock creation times) + stitch full.mp4. --
    from . import ingest

    stage("probe", "running")
    manifest = ingest.ingest_videos(videos, run_dir)
    full = ingest.stitch_copy(manifest["sources"], os.path.join(run_dir, "full.mp4"))
    print(f"Probed {len(manifest['sources'])} source(s), stitched duration {manifest['stitched_duration']:.0f}s -> {full}")
    stage("probe", "done")

    # ---- GPS track: parse + align (auto clock estimate unless the pilot persisted one). The
    #      same stage resolves the real airfield (cached field.json: runways AND its elevation, which
    #      grounds AGL — zero pilot input) before normalizing.                              --
    from . import gps as gps_mod

    stage("gps", "running")
    gdoc = gps_mod.process_run(run_dir)
    if not gdoc:
        raise ValueError(f"{run_dir}: no track log found — drop a ForeFlight CSV (track*.csv) into the run dir")
    print(f"GPS overlay: {len(gdoc['points'])} aligned fixes -> {run_dir}/gps_track.json")
    stage("gps", "done")

    # ---- Highlights: detect events from the aligned track. Burn-in happens ONLY once the --
    #      pilot confirmed the alignment (a persisted offset in config.json) — until then the --
    #      full footage is watched with the live web HUD and nothing is cut.                  --
    from . import highlights as hl_mod

    stage("highlights", "running")
    items = hl_mod.write_highlights(run_dir, gdoc["points"], float(gdoc["clock"]["offset_s"]))
    cfg = json.load(open(os.path.join(run_dir, "config.json"))) if os.path.exists(os.path.join(run_dir, "config.json")) else {}
    if cfg.get("gps_offset_s") is not None:
        from . import overlay as overlay_mod

        burned = overlay_mod.render_clips(run_dir)
        print(f"Highlights: {len(burned)} window(s); only changed ones re-burned -> {run_dir}/highlights/")
    else:
        for it in items:
            print(f"[highlights] detected {it['kind']} at {it['start']:.0f}s–{it['end']:.0f}s — not cut yet: "
                  f"watch the full footage with the live HUD, then Apply your final clock offset to burn them")
    stage("highlights", "done")

    return {"manifest": manifest, "items": items}
