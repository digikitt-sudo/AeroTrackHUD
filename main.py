#!/usr/bin/env python3
"""AeroTrackHUD orchestrator (CLI front-end for aerotrackhud/pipeline.py).

Usage:
    python main.py <flight_video.mp4|.insv> [more files ...] [--run-name NAME]
                   [--offset 12.5] [--tail 180] [--head 60] [--zoom 1]
                   [--pip-yaw 0] [--pip-pitch 0] [--pip-zoom 1] [--pip-aspect 1] [--pip-sync 0]
                   [--focal 593] [--rim 968] [--inside-yaw 0] [--inside-pitch 0] [--inside-cx 0] [--inside-cy 0]
                   [--pip-mount-roll 0] [--pip-mirror / --no-pip-mirror] [--seam 90] [--seam-search 3.7]
                   [--feather 1] [--colour 1] [--audio main|raw]

Multiple MAIN (mp4) inputs are stitched into ONE continuous timeline (segment offsets accumulate) —
e.g. a flight recorded across two split files. Raw .insv masters may ride along: they are never stitched,
their embedded IMU becomes measured bank/pitch/g once attitude.fit gates pass (paired to the mains by clip
order), and their dual-fisheye video becomes the pilot-steered perspective PiP (--pip-yaw/--pip-pitch =
degrees right/up of the nose to look; --pip-zoom magnifies; --pip-aspect widens at fixed focal; body-fixed
like a real mounted camera). The stitcher's tuning knobs mirror the reference tuner (defaults and ranges
are ITS PARAMS): --focal is THE lens scale in px per radian normalized to 2000 px wide (tune it FIRST,
until distant things like the horizon meet across the seam); --rim each image circle's usable radius;
--inside-yaw/--inside-pitch tilt the inside lens if content is still offset; --pip-mount-roll twists its
frame; --inside-cx/--inside-cy shift its disk center; --seam centers the candidate band the cut routes
through; --feather is edge softness; --colour matching strength; --seam-search how far the cut may steer
around objects; --pip-mirror flips both tracks' chirality. The seam CURVE itself (where the two copies
hand off, per azimuth) is MEASURED from sampled footage frames under those knobs and frozen into
gps_track.json — re-estimated whenever Apply persists new ones; --pip-sync fine-adjusts time between the
two sources; --audio picks which mic burned clips carry.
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
    parser.add_argument("--focal", dest="focal", type=float, default=None, help="THE lens scale: px per radian normalized to a 2000-px-wide image (default 593): if distant things like the horizon and buildings do not MEET across the seam, tune this FIRST — it is what aligns them")
    parser.add_argument("--rim", dest="rim", type=float, default=None, help="Usable image-circle radius in the same units (default 968): beyond it — the chromatic blue rim — no lens ever speaks")
    parser.add_argument("--inside-yaw", dest="inside_yaw", type=float, default=None, help="Inside lens tilt fine-tune: tips its axis toward body-left (degrees, default 0) — content still offset after the scale is right? dial this")
    parser.add_argument("--inside-pitch", dest="inside_pitch", type=float, default=None, help="Inside lens tilt fine-tune: tips its axis down (degrees, default 0)")
    parser.add_argument("--inside-cx", dest="inside_cx", type=float, default=None, help="Inside-lens disk center X offset as a fraction of the disk half-width (default 0, ±0.03 max)")
    parser.add_argument("--inside-cy", dest="inside_cy", type=float, default=None, help="Inside-lens disk center Y offset as a fraction of the disk half-width (default 0, ±0.03 max)")
    parser.add_argument("--pip-mount-roll", dest="pip_mount_roll", type=float, default=None, help="Twist the aft lens's stored frame about its own axis by this many degrees (default 0) — footage cannot measure this mount degree of freedom, so you dial it against real content")
    parser.add_argument("--pip-mirror", dest="pip_mirror", action=argparse.BooleanOptionalAction, default=None, help="Both lens tracks are stored left-right flipped: negate their right vectors (fixes content that flows backwards across the seam)")
    parser.add_argument("--seam", dest="seam_deg", type=float, default=None, help="Center of the candidate band the estimator routes the cut through (degrees off the nose axis, default 90; higher favours the nose lens). Changing this re-measures the curve")
    parser.add_argument("--seam-search", dest="seam_search", type=float, default=None, help="Half-width of the band the seam estimator may route the cut through (degrees, default 3.7): wider = more freedom to steer around the strut/head/hands")
    parser.add_argument("--feather", dest="feather", type=float, default=None, help="Width of the linear blend ramp across the cut line in degrees (default 1) — edge softness")
    parser.add_argument("--colour", dest="colour", type=float, default=None, help="Strength 0..1.5 of the seam-local colour-step correction (default 1): both copies pushed toward their mean along the seam")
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
    if args.focal is not None:
        cfg.pip_focal = args.focal
    if args.rim is not None:
        cfg.pip_rim = args.rim
    if args.inside_yaw is not None:
        cfg.pip_b_yaw_deg = args.inside_yaw
    if args.inside_pitch is not None:
        cfg.pip_b_pitch_deg = args.inside_pitch
    if args.inside_cx is not None:
        cfg.pip_b_cx = args.inside_cx
    if args.inside_cy is not None:
        cfg.pip_b_cy = args.inside_cy
    if args.pip_mount_roll is not None:
        cfg.pip_mount_roll_deg = args.pip_mount_roll
    if args.pip_mirror is not None:
        cfg.pip_mount_mirrored = args.pip_mirror
    if args.seam_deg is not None:
        cfg.pip_seam_deg = args.seam_deg
    if args.seam_search is not None:
        cfg.pip_seam_search_deg = args.seam_search
    if args.feather is not None:
        cfg.pip_feather_deg = args.feather
    if args.colour is not None:
        cfg.pip_colour = args.colour
    if args.audio_source is not None:
        cfg.audio_source = args.audio_source
    save_run_config(run_dir, cfg)
    print(f"Per-run config -> {os.path.join(run_dir, 'config.json')}")

    pipeline.run_pipeline(run_dir)


if __name__ == "__main__":
    main()
