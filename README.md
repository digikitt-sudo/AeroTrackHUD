# AeroTrackHUD

**Your GPS track log as a 3D HUD — live in the browser over the full footage, and burned into short
highlight clips.** The pilot's ForeFlight track log is the authoritative instrument source — on-screen
camera gauges are never read. This tool aligns that track log to the camera's clock (automatically first,
then you fine-tune), floats an interactive HUD over the whole stitched timeline in the browser, and once you
confirm the alignment it burns the SAME HUD into deterministic takeoff / landing / cruise highlights. When
the run folder also holds raw Insta360 masters (`.insv`), their embedded IMU becomes MEASURED bank/pitch/g —
fitted against the track with evidence gates, never assumed — and their dual fisheye video becomes a
pilot-steered PERSPECTIVE picture-in-picture steerable, zoomable and resizable live — rendered by a LITERAL
port of the reference stitcher (`reference/stitch_x4.py`): the nose lens's image frame IS the body gauge, the
inside lens hangs EXACTLY back-to-back with it, and where the two copies hand off is MEASURED from footage (a
cheapest-path cut curve per azimuth, frozen into the run). What no file carries (residual mount tilt/twist,
disk-center offset, storage chirality) are honest pilot knobs. Every direction comes from exactly ONE lens's
copy across a narrow soft edge; near content ghosts across that ramp (parallax: the lenses sit centimetres
apart). Burned clips carry whichever mic you pick (mp4 or insv).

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
   (optional, same .insv) perspective PiP: each master stream-copies into per-lens mp4s; a pinhole view
         (mild barrel) is warped out of the two ~182° fisheye tracks — equidistant radial model CONFIRMED
         by landmark triangulation — oriented by the pilot's look direction (yaw/pitch degrees right/up of
         the nose), magnified and reshaped by live knobs. The stitcher is a LITERAL port of reference/stitch_x4.py:
         the nose lens's image frame IS the canonical body gauge, the inside lens hangs EXACTLY back-to-back
         with it (the flip diag(−1,1,−1) at zero knobs), focal scale + rim radius are pilot knobs. Where the
         two copies hand off is MEASURED from sampled footage: both disks warp into an equirectangular canvas,
         ring-resample into azimuth × candidate-band cells, and a two-pass cheapest-path dynamic program picks
         ONE cut angle per azimuth — routing through sky/smooth content, away from rigid near objects — frozen
         into the run. Every pixel comes from exactly ONE lens's copy; around the cut line a NARROW ramp
         (feather) hands off. Near content ghosts across that ramp — parallax: two viewpoints centimetres apart
         cannot agree on close objects under any rotation. That ghosting is disclosed physics, not a bug to tune
         away. What NO file carries and footage cannot reveal — residual tilt/twist of the inside lens, its
         disk-center offset, the chirality flip of BOTH tracks — are honest pilot knobs (Inside tilt / Twist /
         Center / Mirror), applied at use time with identical math on both surfaces. Burned clips carry
         whichever mic you pick (mp4 or insv); the live
         player always plays the mp4's own sound. Body-fixed like a real mounted
         camera: the PiP horizon banks with the aircraft
                                      │
                                      ▼
        FULL FOOTAGE plays in the browser with the LIVE HUD floating on top — never burned.
        Oblique 3D view: nose-up rotating frame; flown track orange at true height with dotted
        drop lines to the white ground track (ringed circle under the marker); gray dashed future
        path; real runways as white strokes with small designators on each threshold's outside
        edge; airport IDENT label; red/white compass rose — no grid. The airplane glyph is a low-poly
        3D model shaded by which way its faces point. Cards: AGL/MSL/GS/VS/BANK/PITCH/G + h:mm:ss clock.
        Upper-right (raw masters only): the perspective PiP as a picture-frame rectangle — rounded corners,
        drop shadow — strictly under 1/3 of the frame width; ALL controls (panel-view presets, look presets,
        PiP zoom / aspect / cross-source time sync) live in a row BELOW
        the footage — nothing floats over the HUD. The browser mirrors the burn warp exactly (same shader
        math — 16-tap Mitchell–Netravali cubic gather with reflect-101 index folding, identical texel-center
        convention).
                                      │
                                      ▼  ("Apply & re-burn" persists your offset + all PiP knobs)
        highlights: liftoff/touchdown (Schmitt surface flag) + level airborne stretches DETECTED from
        the aligned track → those windows burned with the identical HUD — PiP included, decoded from the
        PAIRED raw segment shifted by the measured footage↔footage offset K plus your sync fine-adjust, so
        PiP content and main footage are the same instants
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
python main.py <flight_video.mp4|.insv> [more files ...] [--run-name NAME] [--offset 12.5] [--tail 180] [--head 60] [--zoom 1] [--pip-yaw 0] [--pip-pitch 0] [--pip-zoom 1] [--pip-aspect 1] [--pip-sync 0]
```

Drop the ForeFlight export into `<run_dir>/track*.csv` (the picker copies it in automatically when it
sits next to a selected clip). Without a persisted offset the pipeline auto-aligns and says so; the
alignment card in the browser then fine-tunes live (every fix carries `raw_t`, so nudging shifts every
HUD instantly) and persists only when you press Apply — which is also what unlocks burning the
highlight clips. The PiP knobs (look direction, zoom, canvas aspect, cross-source sync —
drag/presets/steppers in the browser) are likewise live first and persisted only on Apply; because every
setting changes what the burned clips show, any changed value clears their burned-markers so the re-run
re-burns all of them.

## Honest data, everywhere

- Ground speed ≠ indicated airspeed (wind); course is TRUE over ground, not magnetic heading — disclosed wherever shown.
- Bank/pitch/g come from motion sensors, never from on-screen gauges: surface fixes read exactly 0°/+1.0 G, and the median of raw
  on-surface readings (the mount tilt) is subtracted from airborne readings; logs whose IMU never
  calibrated show NO bank/pitch/g readings at all — their track-derived attitude steers only the glyph.
- A raw master's IMU is trusted only after fitting: chip-vertical from at-rest gravity, polarity resolved by
  which way the gyro tracks turn rate, forward azimuth scanned against the run's pitch reference — both
  correlations must clear r=0.6 or NOTHING ships (the disclosed note says so). Bank is never fitted from
  accel tilt (coordinated-turn physics forbids it): it is atan(measured turn rate × speed / g), same as derived.
- The PiP warp uses the equidistant fisheye model CONFIRMED by landmark triangulation (a tail number visible in
  both lenses sums to 168.5° off-axis under equidistant vs 141° under orthographic). The stitcher's geometry is
  the reference script's: lens A's image frame IS the canonical body gauge, and lens B hangs EXACTLY back-to-back
  with it — rows of F=diag(−1,1,−1) at zero knobs. The per-unit factory calibration block in each .insv trailer
  is no longer parsed into the mount: what footage cannot pin down exactly stays an honest pilot knob dialed
  against real content, never data dressed as geometry.
- The inside lens's residual mount tilt is deliberately NOT refined from footage — that is an honest limit, not
  laziness: with axes ~178° apart the band both lenses share is razor-thin and its content is smooth, and
  synthetic-scene tests proved every candidate shift correlates just as well as the truth there. A
  footage-"measured" residual would be noise dressed as data, so it is refused outright; the exact back-to-back
  flip stands and the pilot dials knobs against real content. What IS measured from footage: where the two
  copies hand off (the cut curve per azimuth), the colour step along it, and the gain between the lenses.
- Every direction renders from exactly ONE lens's copy — a CUT with a narrow feather ramp at the hand-off line,
  placed by a two-pass cheapest-path dynamic program over sampled footage (it routes through sky/smooth content
  and away from rigid near objects). Distant content crosses the line continuous; NEAR content ghosts across
  the ramp: two viewpoints centimetres apart cannot agree on close objects under any rotation (parallax). That
  is disclosed physics — optical-flow morphing was offered and declined; no honest math reconciles two views.
- What no file carries is pilot-owned, not faked: the inside lens's residual tilt/twist about its own axis, its
  disk-center offset, and the storage CHIRALITY flip of both tracks are unmeasurable from footage by the same
  proof. pip_b_yaw_deg/pip_b_pitch_deg tip its axis, pip_mount_roll_deg twists its frame, pip_b_cx/pip_b_cy
  shift its disk center, pip_mount_mirrored negates both right vectors (a storage convention switch — it
  relabels body-left ↔ body-right for EVERYTHING) — applied at use time on both surfaces, dialed against real
  content where it crosses the seam.
- PiP zoom magnifies at the SAME focal — it never fabricates detail.
- Burned clips carry whichever mic the pilot picks (mp4 footage or insv master, time-mapped like its video);
  a master without an audio track honestly yields silence, and the live player always plays the mp4's own sound.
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
aerotrackhud/virtcam.py   literal port of reference/stitch_x4.py: canonical gauge frame (nose = body gauge, inside
                          = back-to-back flip), footage-measured seam curve + colour + gain, MN-cubic gather, per-lens mp4s
reference/stitch_x4.py    the authoritative stitcher (verbatim); reference/tune_x4.py its slider tuner — defaults
                          and ranges of every knob above come from ITS PARAMS table
aerotrackhud/field.py     airport/runway lookup     aerotrackhud/terrain.py  per-fix ground height
aerotrackhud/overlay.py   HUD geometry + highlight burn-in (cards band, chase panel, PiP picture-frame)
aerotrackhud/highlights.py deterministic event detection
web/src/App.jsx       SPA — mirrors overlay.py's geometry AND the virtcam warp (fragment shader) exactly (parity-tested <1e-6 px)
```

## Trust model

Plain HTTP on your LAN, no auth: this is a single-pilot local tool. Run it on a trusted network only.
