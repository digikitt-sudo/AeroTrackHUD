#!/usr/bin/env python3
"""AeroTrackHUD orchestrator (CLI front-end for aerotrackhud/pipeline.py).

Usage:
    python main.py <flight_video.mp4> [more.mp4 ...] [--run-name NAME]
                   [--offset 12.5] [--tail 180] [--head 60]

Multiple input files are stitched into ONE continuous timeline (segment offsets accumulate) —
e.g. a flight recorded across two split GoPro files. The pilot's ForeFlight track log must be in
the run dir as track*.csv before the pipeline runs (drop it in, then re-run). Ground height is NOT
a flag: terrain sampled along the flown path grounds AGL, falling back to the looked-up airport elevation.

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
    parser.add_argument("video", nargs="+", help="Input flight video file(s); multiple files are stitched into one timeline")
    parser.add_argument("--run-name", default=None, help="Name for this run's data directory (default: first file's basename)")
    parser.add_argument("--offset", type=float, default=None, help="Camera clock error in seconds (positive = camera ran FAST); omit to auto-align")
    parser.add_argument("--tail", type=float, default=None, help="Seconds of flown track the HUD keeps behind the marker (default 180)")
    parser.add_argument("--head", type=float, default=None, help="Seconds of future path the HUD shows ahead of the marker (default 60)")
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
    save_run_config(run_dir, cfg)
    print(f"Per-run config -> {os.path.join(run_dir, 'config.json')}")

    pipeline.run_pipeline(run_dir)


if __name__ == "__main__":
    main()
