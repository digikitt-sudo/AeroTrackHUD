# AeroTrackHUD

**Your GPS track log as a 3D HUD — live in the browser over the full footage, and burned into short
highlight clips.** The pilot's ForeFlight track log is the authoritative instrument source — on-screen
camera gauges are never read. This tool aligns that track log to the camera's clock (automatically first,
then you fine-tune), floats an interactive HUD over the whole stitched timeline in the browser, and once you
confirm the alignment it burns the SAME HUD into deterministic takeoff / landing / cruise highlights. When
the run folder also holds raw Insta360 masters (`.insv`), their embedded IMU becomes MEASURED bank/pitch/g —
fitted against the track with evidence gates, never assumed.

## Screenshots

![Live HUD over footage](docs/screenshot-live-hud.png)

## How it works

```
flight_video.mp4 (+ more files → stitched full.mp4)   track.csv (ForeFlight logbook export)
        │                                                      │
        ▼                                                      ▼
  probe: durations + wall-clock creation_time      parse → unit-detect → merge (UTC fixes)
        │                                                      │
        └──────────────► AUTO clock alignment ◄────────────────┘
                         footage motion energy cross-correlated with logged ground speed
                         over a wide lag search → camera clock error (disclosed + r-scored)
                                      │
                                      ▼
        aligned fixes: t_global AND raw_t (so the web app re-aligns LIVE, no re-analysis)
        channels: gs_kt · fpm · agl_ft · course_deg · bank/pitch (surface-zeroed, tilt-calibrated) · g_load
                                      │
   (optional) VID_*.insv raw master:  │ trailer → IMU @ ~1 kHz → block-mean 10 Hz, cached per file
        footage↔footage sync against its PAIRED main segment (same estimator as auto-align) places the
        chip's readings on the SAME content axis; bank/pitch/g FITTED (up-axis from at-rest gravity,
        polarity from which way the gyro tracks turn rate, forward azimuth scanned 5°-wise) and gated —
        below r=0.6 nothing ships and the derived channels simply stay as they are
                                      │
                                      ▼
        FULL FOOTAGE plays in the browser with the LIVE HUD floating on top — never burned.
        Oblique 3D view: nose-up rotating frame; flown track orange at true height with dotted
        drop lines to the white ground track (ringed circle under the marker); gray dashed future
        path; real runways as white strokes with small designators on each threshold's outside
        edge; airport IDENT label; red/white compass rose — no grid. The airplane glyph is a low-poly
        3D model shaded by which way its faces point. Cards: AGL/MSL/GS/VS/BANK/PITCH/G + h:mm:ss clock.
                                      │
                                      ▼  ("Apply & re-analyze" persists your offset)
        highlights: liftoff/touchdown (Schmitt surface flag) + level airborne stretches DETECTED from
        the aligned track → those windows burned with the identical HUD into short clips
```

The full footage is **never** re-encoded or burned — it plays under the interactive web HUD. Burning only
happens for the small highlight clips, and only after you confirm the clock alignment by pressing Apply.

## Setup (local)

Prerequisites: Python 3.12+, Node.js, and `ffmpeg`/`ffprobe` on your PATH.

```
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp aerotrackhud.example.json aerotrackhud.json   # machine-local config — edit it:
                                                 #   media_dir = folder holding your footage library
                                                 #             (one subfolder per flight, or loose clips)
                                                 #   host/port = what the service binds (default 0.0.0.0:8000)

cd web && npm install && npm run build && cd ..   # build the SPA once (npm run dev for live reload)
```

Then either start the web service:

```
python serve.py            # open http://<this machine>:<port> — pick clips, analyze, tune live
```

…or use the CLI directly:

```
python main.py <flight_video.mp4|.insv> [more files ...] [--run-name NAME] [--offset 12.5] [--tail 180] [--head 60]
```

Drop the ForeFlight export into `<run_dir>/track*.csv` (the picker copies it in automatically when it
sits next to a selected clip). Without a persisted offset the pipeline auto-aligns and says so; the
alignment card in the browser then fine-tunes live (every fix carries `raw_t`, so nudging shifts every
HUD instantly) and persists only when you press Apply — which is also what unlocks burning the
highlight clips.

## Honest data, everywhere

- Ground speed ≠ indicated airspeed (wind); course is TRUE over ground, not magnetic heading — disclosed wherever shown.
- Bank/pitch/g come from motion sensors, never from on-screen gauges: surface fixes read exactly 0°/+1.0 G, and the median of raw
  on-surface readings (the mount tilt) is subtracted from airborne readings; logs whose IMU never
  calibrated show NO bank/pitch/g readings at all — their track-derived attitude steers only the glyph.
- A raw master's IMU is trusted only after fitting: chip-vertical from at-rest gravity, polarity resolved by
  which way the gyro tracks turn rate, forward azimuth scanned against the run's pitch reference — both
  correlations must clear r=0.6 or NOTHING ships (the disclosed note says so). Bank is never fitted from
  accel tilt (coordinated-turn physics forbids it): it is atan(measured turn rate × speed / g), same as derived.
- No-fix sentinel altitudes are dropped and counted; channels blank out when coverage lapses >5 s — never invented.
- Runway geometry comes from the real OurAirports dataset (TRUE bearings), cached per run as `field.json`.

## Layout

```
main.py                CLI front-end            serve.py        web service entrypoint
aerotrackhud/settings.py  machine-local config loader (aerotrackhud.json — gitignored)
aerotrackhud/pipeline.py  stage orchestration       aerotrackhud/jobs.py     serialized background queue
aerotrackhud/ingest.py    ffprobe → manifest + stitch full.mp4 (stream copy; raw masters ride along, unstitched)
aerotrackhud/gps.py       parse + auto-align + channels (authoritative instruments)
aerotrackhud/insv.py      .insv trailer/offset-table parser → IMU samples + lens calibration (serials never parsed out)
aerotrackhud/camera.py    raw-master pairing (footage↔footage sync) + placed, cached IMU on the content axis
aerotrackhud/attitude.py  camera-IMU attitude fit: gates, polarity, azimuth scan → measured bank/pitch/g series
aerotrackhud/field.py     airport/runway lookup     aerotrackhud/terrain.py  per-fix ground height
aerotrackhud/overlay.py   HUD geometry + highlight burn-in
aerotrackhud/highlights.py deterministic event detection
web/src/App.jsx       SPA — mirrors overlay.py's geometry exactly (parity-tested <1e-6 px)
```

## Trust model

Plain HTTP on your LAN, no auth: this is a single-pilot local tool. Run it on a trusted network only.
