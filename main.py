#!/usr/bin/env python3
"""AeroTrackHUD orchestrator (CLI front-end for aerotrackhud/pipeline.py).

Usage:
    python main.py <flight_video.mp4|.insv> [more files ...] [--run-name NAME]
                   [--offset 12.5] [--tail 180] [--head 60] [--zoom 1]
                   [--pip-yaw 0] [--pip-pitch 0] [--pip-zoom 1] [--pip-aspect 1] [--pip-sync 0]
                   [--pip-mount-roll 0] [--pip-mirror / --no-pip-mirror] [--seam-shift 0] [--audio main|raw]

Multiple MAIN (mp4) inputs are stitched into ONE continuous timeline (segment offsets accumulate) —
e.g. a flight recorded across two split files. Raw .insv masters may ride along: they are never stitched,
their embedded IMU becomes measured bank/pitch/g once attitude.fit gates pass (paired to the mains by clip
order), and their dual-fisheye video becomes the pilot-steered perspective PiP (--pip-yaw/--pip-pitch =
degrees right/up of the nose to look; --pip-zoom magnifies; --pip-aspect widens at fixed focal; body-fixed
like a real mounted camera — the lens mount TILT is not a setting: it ships factory-calibrated inside each
.insv and the pipeline reads it; but lens B's roll about its own axis (--pip-mount-roll), the storage chirality
flip of BOTH tracks (--pip-mirror / --no-pip-mirror), and WHERE the cut line between the lenses falls
(--seam-shift, positive = forward lens A wins more directions) are NOT in any file and unmeasurable from
footage, so they are honest pilot knobs applied at use time; --pip-sync fine-adjusts time between the two
sources; --audio picks which mic burned clips carry).
The pilot's ForeFlight track
log must be in the run dir as track*.csv before the pipeline runs (drop it in, then re-run). Ground height
is NOT a flag: terrain sampled along the flown path grounds AGL, falling back to the looked-up airport elevation.

Alignment: without --offset the camera-clock error is AUTO-ALIGNED (footage motion energy vs logged
ground speed) and disclosed; with --offset that value is persisted instead. Either way the web app
can fine-tune live afterwards. Flags only seed config.json on FIRST use; afterwards the pipeline
reads that file (same source of truth as the web service).
"""

import argparse
import os

from aerotrackhud import pipeline
from aerotrackhud.config import load_run_config, save_run_config


def main(argv=None):
    parser = argparse.ArgumentParser(description="AeroTrackHUD — GPS-track HUD overlay + clock alignment")
    parser.add_argument("video", nargs="+", help="Input flight video file(s): mp4 footage (multiple = stitched into one timeline) and/or raw .insv masters (parallel capture; their IMU becomes measured attitude)")
    parser.add_argument("--run-name", default=None, help="Name for this run's data directory (default: first file's basename)")
    parser.add_argument("--offset", type=float, default=None, help="Camera clock error in seconds (positive = camera ran FAST); omit to auto-align")
    parser.add_argument("--tail", type=float, default=None, help="Seconds of flown track the HUD keeps behind the marker (default 180)")
    parser.add_argument("--head", type=float, default=None, help="Seconds of future path the HUD shows ahead of the marker (default 60)")
    parser.add_argument("--zoom", type=float, default=None, help="Panel view scale multiplier on both px/m scales (default 1)")
    parser.add_argument("--pip-yaw", dest="pip_yaw", type=float, default=None, help="Perspective PiP look direction: degrees RIGHT of the nose (runs with raw .insv masters; default 0 = straight ahead)")
    parser.add_argument("--pip-pitch", dest="pip_pitch", type=float, default=None, help="Perspective PiP look direction: degrees UP of the body horizon (default 0)")
    parser.add_argument("--pip-zoom", dest="pip_zoom", type=float, default=None, help="Perspective PiP zoom multiplier on both axes (default 1; >1 magnifies)")
    parser.add_argument("--pip-aspect", dest="pip_aspect", type=float, default=None, help="Perspective PiP canvas aspect w/h (default 1; presets: 1.333 = 4:3, 1.778 = 16:9) — widens the view at the SAME focal")
    parser.add_argument("--pip-sync", dest="pip_sync", type=float, default=None, help="Fine time adjust between the main footage and the raw fisheye source in seconds (default 0): shared content must land in step across the seam")
    parser.add_argument("--pip-mount-roll", dest="pip_mount_roll", type=float, default=None, help="Rotate the aft lens's stored frame about its own axis by this many degrees (default 0) — footage cannot measure this mount degree of freedom, so you dial it against real content")
    parser.add_argument("--pip-mirror", dest="pip_mirror", action=argparse.BooleanOptionalAction, default=None, help="Both lens tracks are stored left-right flipped: negate their right vectors (fixes content that flows backwards across the seam)")
    parser.add_argument("--seam-shift", dest="seam_shift", type=float, default=None, help="Bias the CUT line between the lenses (degrees; positive = forward lens A wins more directions). Roll/mirror cannot move this line — only a bias can")
    parser.add_argument("--audio", dest="audio_source", choices=["main", "raw"], default=None, help="Which mic burned clips carry: main = the mp4 footage's own track (default); raw = the paired .insv master's audio, time-mapped like its video")
    args = parser.parse_args(argv)

    for v in args.video:
        if not os.path.exists(v):
            raise SystemExit(f"Input video not found: {v}")

    run_name = args.run_name or os.path.splitext(os.path.basename(args.video[0]))[0]
    run_dir = os.path.join("data", "runs", run_name)
    os.makedirs(run_dir, exist_ok=True)

    pipeline.write_sources(run_dir, videos=args.video)

    cfg = load_run_config(run_dir)
    if args.offset is not None:
        cfg.gps_offset_s = args.offset
    if args.tail is not None:
        cfg.tail_s = args.tail
    if args.head is not None:
        cfg.head_s = args.head
    if args.zoom is not None:
        cfg.zoom = args.zoom
    if args.pip_yaw is not None:
        cfg.pip_yaw_deg = args.pip_yaw
    if args.pip_pitch is not None:
        cfg.pip_pitch_deg = args.pip_pitch
    if args.pip_zoom is not None:
        cfg.pip_zoom = args.pip_zoom
    if args.pip_aspect is not None:
        cfg.pip_aspect = args.pip_aspect
    if args.pip_sync is not None:
        cfg.pip_sync_s = args.pip_sync
    if args.pip_mount_roll is not None:
        cfg.pip_mount_roll_deg = args.pip_mount_roll
    if args.pip_mirror is not None:
        cfg.pip_mount_mirrored = args.pip_mirror
    if args.seam_shift is not None:
        cfg.pip_seam_shift_deg = args.seam_shift
    if args.audio_source is not None:
        cfg.audio_source = args.audio_source
    save_run_config(run_dir, cfg)
    print(f"Per-run config -> {os.path.join(run_dir, 'config.json')}")

    pipeline.run_pipeline(run_dir)


if __name__ == "__main__":
    main()
