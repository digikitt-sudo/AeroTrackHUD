# Project Roadmap v3: Executable Steps (Phase-Gated)

**Foundation (Phases 0–2, CFI-debrief era): [REMOVED]** — vision phase classification, Whisper/radio
transcripts, gauge reading/labeling, anomaly flags and LLM debrief reports were stripped out entirely
(preserved in git history). What survived: the GPS track pipeline and the HUD.

## PHASE 4: AeroTrackHUD (current)
*   **Goal:** footage + `track*.csv` → aligned fixes → burned-in 3D HUD master → deterministic
    takeoff/landing/cruise highlights; identical interactive mirror in the browser. No auth, LAN HTTP.
*   **Step 4.1 Probe-only ingest:** ffprobe durations + wall-clock creation_time per segment into
    `manifest.json` (no keyframes, no audio). - [COMPLETE]
*   **Step 4.2 Auto clock alignment:** footage motion energy (mean frame-to-frame pixel change at 2 fps)
    cross-correlated with logged ground speed over a ±2 h lag search → camera-clock error + Pearson
    confidence, disclosed in `gps_track.json.clock`; pilot fine-tunes live via raw_t + steppers. - [COMPLETE]
*   **Step 4.3 Oblique-3D HUD:** heading-up rotating frame; flown track orange at true height with dotted
    drop lines to the white ground track (ringed circle under the marker), gray dashed future path, real
    runways as white strokes with designators at each end, airport ident/name label, red/white compass
    rose, no grid; cards ALT/GS/FPM/BANK/PITCH/G + h:mm:ss clock. Burn-in and web mirror parity-tested. - [COMPLETE]
*   **Step 4.4 Deterministic highlights:** liftoff/touchdown = Schmitt surface-flag flips; cruise = long
    level airborne stretch; clips cut from the master (same HUD included). - [COMPLETE]

**Gate Checkpoint:** on a different device's browser: pick footage, drop in the track log, watch the
auto-aligned HUD land on the right moment without touching the terminal, fine-tune with steppers,
Apply, and see the rebuilt master + highlight clips.
