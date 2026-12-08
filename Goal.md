# Project Goal v3: AeroTrackHUD — GPS track log → burned-in HUD

**Context:** The CFI-debrief layer (vision phase classification, radio filtering/transcripts, gauge
reading, LLM narratives and flagged-segment reports) has been **removed entirely**. What remains is
the part that actually earned its keep: the pilot's ForeFlight track log as the authoritative
instrument source, rendered as a HUD.

**Objective:** Take raw flight footage + the exported GPS track log, align them on the time axis
automatically (then let the pilot fine-tune), and produce a watchable master with the HUD burned in —
plus deterministic takeoff/landing/cruise highlight clips cut from it. Served over LAN HTTP; no auth.

**Success Criteria (v3):**
1. Dropping `track*.csv` into a run + one command (or one browser click) yields: aligned fixes, the
   full-duration HUD master (`overlay.mp4`) and highlight clips — autonomously, live stage progress.
2. Clock alignment is AUTO first (footage motion energy cross-correlated with logged ground speed,
   estimate + confidence disclosed) and manual second: every fix carries `raw_t`, so the web steppers
   (±0.5/±1/±5/±15/±60 s) shift every HUD instantly; Apply persists + re-analyzes.
3. The burned-in HUD and the interactive web HUD are pixel-identical designs — same geometry constants,
   same formulae, parity-tested (< 1e-6 px).
4. All time displays use h:mm:ss clock format everywhere.

**Ultimate Deliverable:** A stable local service (and CLI) that turns footage + track log into the
finished HUD video and its highlights — honest measurements only, nothing invented.
