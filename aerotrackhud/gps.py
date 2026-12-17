"""GPS track ingestion + clock alignment — the authoritative instrument source.

The pilot exports their ForeFlight Track Log (CSV from ForeFlight on the Web) and drops it into
the run dir; several files are allowed and MERGE by timestamp (deduped), because one flight may
span several logs. This module:

1. PARSING — header-adaptive CSV. ForeFlight's logbook export prefixes a metadata block before
   the real header row, which is located by scanning for lat/lon/time columns. Each fix carries
   extras beyond position: Speed kt, Course °T, Bank°, Pitch°, g Load.
2. UNIT NORMALIZATION — per FILE: fixes whose position says "stationary" must median at the GROUND
   HEIGHT under them (per-fix terrain samples from terrain.json, falling back to the looked-up airport
   elevation) in ONE of ft/m — whichever fits is that file's unit. No reference -> feet disclosed
   (ForeFlight logbook CSVs carry feet).
3. ATTITUDE — Bank/Pitch/G-load all come from ONE portable IMU chip (a Sentry) positioned differently on
   every flight, so handling is PER LOG and gated on calibration evidence that is physical: an aircraft ON
   THE SURFACE sits at exactly +1.0 G. A log whose raw surface g readings median there was calibrated —
   its bank/pitch are true attitude in the mount's frame: each one's surface median IS that tilt, subtracted
   from airborne readings (surface fixes themselves read exactly 0°/0°/+1.0 G). A log whose surface g median
   sits anywhere else never aligned; accel and gyro share the chip, so its "bank"/"pitch" are just as
   untrustworthy (verified: such a log's raw bank correlates NEGATIVELY with real turn rate) — there,
   attitude is DERIVED from the track itself instead: a coordinated turn at speed v whose course changes
   at rate ω requires bank φ = atan(ω·v/g), and "pitch" honestly reads as flight-path angle (vertical vs
   horizontal speed). Those two live on their OWN keys (turn_bank_deg / path_angle_deg): they steer ONLY
   the 3D glyph — a log without calibrated IMU shows no BANK/PITCH/G readings at all. Surface fixes read
   exactly 0°/0° either way — level on the ground. Every offset, derivation and omission is disclosed in
   meta.
4. ALIGNMENT — every source mp4 carries a wall-clock creation_time (UTC) and a timeline_offset on
   the stitched timeline (manifest.json), so each fix's UTC timestamp maps to an EXACT global
   second once the camera's clock error is known. The error is AUTO-ALIGNED first: footage motion
   energy (mean frame-to-frame pixel change) cross-correlated against logged ground speed over a
   wide lag search — parked = still + 0 kt, taxi/rollout = shaking + fast; the lag that best lines
   the two signals up IS the clock error. The pilot then fine-tunes manually in the web app.
5. PLACEMENT — global_t = offset + (fix_utc − segment_start_utc). Fixes outside coverage are
   dropped and counted. Both sides are UTC — no local-time math anywhere. Each aligned fix ALSO
   carries raw_t = the placement computed at ZERO clock error (t_global − shift): the web HUD
   re-derives any offset live as raw_t + offset, so fine-tuning needs no re-analysis — only
   persisting the final value does.

The result lands in <run_dir>/gps_track.json and is AUTHORITATIVE: these are measurements. Honest
caveats carried everywhere they're shown: ground speed ≠ indicated airspeed (wind); course is TRUE
over ground, not magnetic heading; where the log carries no valid course/speed (low-speed dropouts),
the view bearing comes from position deltas instead and GS from position deltas too — all median-
smoothed, held while parked.
"""

import csv
import io
import json
import math
import os
import statistics
import subprocess
from datetime import datetime, timezone

import numpy as np

from .field import ensure_field
from .jsonio import write_json
from .terrain import ensure_terrain, ground_at

_MS_TO_FT = 3.280839895013123
_KT_PER_MS = 1.9438444924406047

# Smoothing windows for the derived channels (seconds, centered).
_GS_WIN = 2.5
_FPM_WIN = 5.0  # altitude derivative is noisier -> wider window
_TRACK_MIN_M = 8.0  # min displacement over that window to trust a position-derived track angle —
                    # parked GPS wander (~1-3 m) must never invent a heading

# Height band separating "on the surface" from "airborne" for attitude purposes — a Schmitt pair:
# inside the GPS-altitude noise band between these, the previous state holds. Speed never decides
# (taxi legitimately HAS ground speed); only height separates ground from air.
_SURFACE_AGL_FT = 60.0
_AIRBORNE_AGL_FT = 150.0

# A calibrated chip's on-surface readings ARE the mount tilt — but only up to a plausible angle: past this
# something is contradictory (e.g. the frame changed mid-log), and that channel is omitted rather than
# subtracted from everything else.
_MAX_TILT_DEG = 45.0

# The IMU calibration switch, and it is physical: an aircraft ON THE SURFACE sits at exactly +1.0 G. Within
# this of 1.0 the chip was calibrated — its bank/pitch are true attitude (in the mount's frame) and usable;
# outside it accel AND gyro share the unaligned chip, so that log's Bank/Pitch get DERIVED from the track
# instead (see below) and G stays omitted.
_G_GROUND_TOL = 0.25

# Physics behind DERIVED attitude (used when a log's IMU never calibrated): a coordinated turn at speed v
# whose course changes at rate ω requires tan(bank) = ω·v/g; "pitch" honestly reads as flight-path angle
# atan(vs/hs). Verified against the one calibrated log: derived bank correlates 0.925 with measured.
_G0_MS2 = 9.80665     # standard gravity, m/s²
_KT_TO_MS = 0.514444  # knots -> m/s (bank derivation)
_KT_TO_FTS = 1.68781  # knots -> ft/s (path-angle derivation; the fpm channel is ft/min)

# Physical plausibility guards for airframe attitude readings: this aircraft banks up to ~60° in practice
# work (guard at 75) and never pitches past ±45°. A reading beyond its guard is not an attitude measurement
# at all (this is what the rotated-frame junk of a mid-log frame change looks like), so that fix's value
# blanks rather than showing — calibration only ever removes the TRUE mount offset; everything still
# implausible after that isn't shown.
_BANK_MAX_DEG = 75.0
_PITCH_MAX_DEG = 45.0

# A logged Course only means something while the aircraft actually MOVES (course over ground is defined by
# motion). Parked receivers still write one — often exactly 0.0, which must never point the glyph north.
_COURSE_MIN_KT = 1.0  # same "stationary" threshold normalize_file uses for unit detection

# Auto-alignment: motion energy is sampled at this fps; the clock-error search spans ±this lag.
_MOTION_FPS = 2.0
_SEARCH_S = 7200.0
_MIN_R = 0.2  # below this peak correlation the auto-align honestly reports "inconclusive"


def _iso_utc(s):
    """ISO-8601 timestamp -> epoch seconds (UTC). fromisoformat parses 'Z' natively on >=3.11."""
    s = (s or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # naive stamps are UTC in aviation logs
    return dt.timestamp()


# ------------------------------------------------------------------ parsers ----

# Exact normalized header names per logical column. EXACT match matters: the logbook CSV puts a
# metadata block first whose headers ("Start Latitude", "End Time"...) must NOT count as columns.
_CSV_KEYS = {
    "lat": ("latitude", "lat"),
    "lon": ("longitude", "long", "lng", "lon"),
    "t": ("timestamp", "time", "datetime", "utc", "when"),
    "ele": ("altitude", "elev", "elevation", "alt"),
    "spd": ("speed",),
    "crs": ("course",),
    "bnk": ("bank",),
    "pch": ("pitch",),
    "gl": ("gload", "gforce"),
}


def _csv_col(headers):
    """Map each logical key to its CSV column index by exact normalized header match."""
    norm = ["".join(ch.strip().lower().split()) for ch in headers]
    out = {}
    for key, alts in _CSV_KEYS.items():
        hit = next((i for i, h in enumerate(norm) if h in alts), None)
        if hit is not None and hit not in out.values():
            out[key] = hit
    return out


def parse_csv(path):
    """Header-adaptive CSV -> raw points. The logbook export prefixes a metadata block, so the
    real header row is located by scanning the first lines for one carrying lat/lon/time."""
    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        rows = list(csv.reader(io.StringIO(fh.read())))
    col, hdr_i = None, None
    for i in range(min(5, len(rows))):
        c = _csv_col(rows[i])
        if {"lat", "lon", "t"} <= set(c):
            col, hdr_i = c, i
            break
    if col is None:
        raise ValueError(f"no lat/lon/time header row found in first lines of {os.path.basename(path)}")

    def num(r, key):
        return float(r[col[key]]) if key in col and r[col[key]].strip() else None

    pts = []
    for r in rows[hdr_i + 1:]:
        try:
            raw_t = r[col["t"]].strip()
            t = _iso_utc(raw_t)
            if t is None:
                v = float(raw_t)  # epoch seconds (ForeFlight writes e.g. 1.794005216658E9)
                t = v / 1000.0 if abs(v) > 1e11 else v
            pts.append({
                "t": t,
                "lat": float(r[col["lat"]]),
                "lon": float(r[col["lon"]]),
                "ele": num(r, "ele"),
                "spd": num(r, "spd"),   # reported ground speed (kt) when the log carries one
                "crs": num(r, "crs"),   # course over ground (degrees TRUE — not magnetic heading)
                "bnk": num(r, "bnk"),   # bank/pitch from the mounted sensor (tilt calibrated later)
                "pch": num(r, "pch"),
                "gl": num(r, "gl"),     # load factor from the same mounted sensor
            })
        except (IndexError, ValueError):
            continue  # malformed row: skip, the track is long enough to spare one
    return pts


def load_track(path):
    """Parse a ForeFlight logbook CSV export -> raw points."""
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    if ext != "csv":
        raise ValueError(f"Unsupported track file type: {ext or path} (this system ingests CSV exports only)")
    return parse_csv(path), "csv"


# ----------------------------------------------------------------- geometry ----

def _haversine_m(lat1, lon1, lat2, lon2):
    """Great-circle distance in meters."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _speed_kt(pts, i, tk="t"):
    """Position-delta ground speed (kt) at index i over a centered window (time-keyed)."""
    t = pts[i][tk]
    lo = next((j for j in range(i - 1, -1, -1) if pts[j][tk] <= t - _GS_WIN), 0)
    hi = next((j for j in range(i + 1, len(pts)) if pts[j][tk] >= t + _GS_WIN), len(pts) - 1)
    dt = pts[hi][tk] - pts[lo][tk]
    if dt <= 0:
        return None
    d = _haversine_m(pts[lo]["lat"], pts[lo]["lon"], pts[hi]["lat"], pts[hi]["lon"])
    return d / dt * _KT_PER_MS


def _track_deg(pts, i, tk="t"):
    """Position-derived track angle (deg TRUE) at index i over the centered window: bearing of the net
    displacement. None while that displacement stays under _TRACK_MIN_M — a stationary aircraft has no
    course over ground to point with, and GPS wander must not invent one."""
    t = pts[i][tk]
    lo = next((j for j in range(i - 1, -1, -1) if pts[j][tk] <= t - _GS_WIN), 0)
    hi = next((j for j in range(i + 1, len(pts)) if pts[j][tk] >= t + _GS_WIN), len(pts) - 1)
    lat_lo, lon_lo = float(pts[lo]["lat"]), float(pts[lo]["lon"])
    lat_hi, lon_hi = float(pts[hi]["lat"]), float(pts[hi]["lon"])
    lat0 = math.radians((lat_lo + lat_hi) / 2)
    de = (lon_hi - lon_lo) * 111320.0 * math.cos(lat0)
    dn = (lat_hi - lat_lo) * 110540.0
    if math.hypot(de, dn) < _TRACK_MIN_M:
        return None
    return round(math.degrees(math.atan2(de, dn)) % 360.0, 1)


# ----------------------------------------------------------------- pipeline ----

def find_track_files(run_dir):
    """Every GPS export in the run dir (name starts with 'track', .csv)."""
    out = []
    for name in sorted(os.listdir(run_dir)):
        base, ext = os.path.splitext(name)
        if base.lower().startswith("track") and ext.lstrip(".").lower() == "csv":
            out.append(os.path.join(run_dir, name))
    return out


def _medfilt(vals, window=3):
    """Centered moving MEDIAN over a fix-count window (None passes through). Median, not mean:
    it erases single-fix GPS jitter spikes while keeping real dynamics like rollout deceleration."""
    half = window // 2
    out = []
    for i in range(len(vals)):
        lo, hi = max(0, i - half), min(len(vals), i + half + 1)
        win = [v for v in vals[lo:hi] if v is not None]
        out.append(statistics.median(win) if win else None)
    return out


def normalize_file(raw):
    """One file's raw points -> elevation converted to ft + jitter-smoothed channels. Each point keeps
    its attached ground_ft (terrain height under THAT fix — per-fix from terrain.json, or the constant
    airport elevation when no profile exists) for AGL downstream.

    Unit DETECTION per file: fixes whose position says "stationary" (derived speed ~0) median at the
    ground height AT THOSE SPOTS in ONE unit system — whichever fits is this file's unit. Fixes whose
    altitude sits outside any altitude a GA aircraft reaches (-1k..60k ft — e.g. the repeated
    -328,084 sentinel a receiver writes once it LOSES its fix) are dropped as no-fix and counted:
    coverage honestly ends at the last real fix."""
    pts = sorted((dict(p) for p in raw if p.get("ele") is not None), key=lambda p: p["t"])
    if not pts:
        return [], "n/a", "file carried no elevations", 0

    speeds = [_speed_kt(pts, i) for i in range(len(pts))]
    ground = [p["ele"] for p, s in zip(pts, speeds) if s is not None and s < 1.0]
    eles = [p["ele"] for p in pts]
    grefs = [float(p["ground_ft"]) for p, s in zip(pts, speeds)
             if s is not None and s < 1.0 and p.get("ground_ft") is not None]
    if grefs:
        med = float(statistics.median(ground or eles))  # median survives the sentinel tail
        ref = float(statistics.median(grefs))
        ft_fit, m_fit = abs(med - ref), abs(med * _MS_TO_FT - ref)
        unit = "ft" if ft_fit < m_fit else "m"
        basis = (
            f"stationary fixes median at the ground height at that spot ({ref:.0f} ft)" if unit == "ft"
            else f"stationary-fixes median matches the local ground height ({ref:.0f} ft) only after m->ft conversion"
        )
    else:
        unit, basis = "ft", "no stationary fixes to compare against a ground height — assumed feet per ForeFlight logbook convention"

    scale = _MS_TO_FT if unit == "m" else 1.0
    kept, no_fix = [], 0
    for p in pts:
        v = float(p["ele"]) * scale
        if not (-1000.0 <= v <= 60000.0):  # no-fix sentinel / absurd garbage -> honest drop
            no_fix += 1
            continue
        p["ele_ft"] = round(v, 1)
        kept.append(p)

    # Jitter smoothing on the surviving series (single-fix spikes out, dynamics preserved).
    for key in ("ele_ft", "bnk", "pch", "gl"):
        vals = [p.get(key) for p in kept]
        if any(v is not None for v in vals):
            for p, v in zip(kept, _medfilt(vals)):
                p[key] = v
    return kept, unit, basis, no_fix


def merge(fix_lists):
    """Concatenate several normalized logs into one series sorted by UTC time; fixes already
    present (same instant within 0.1 s — the same log exported twice) are dropped."""
    merged = []
    seen = set()
    for pts in fix_lists:
        for p in pts:
            key = round(float(p["t"]), 1)
            if key in seen:
                continue
            seen.add(key)
            merged.append(p)
    return sorted(merged, key=lambda p: float(p["t"]))


# ------------------------------------------------------- auto clock alignment ----

def _motion_series(video_path, width, height, max_s=None):
    """Decode a source at _MOTION_FPS into tiny grayscale frames and return (local_ts, energy)
    pairs, where energy = mean absolute pixel change vs the previous sampled frame. Parked camera +
    still scene -> near-zero; taxi/rollout/cruise motion -> high. This is the footage-side signal
    the ground-speed log gets cross-correlated against. max_s caps the decode window (used by the
    raw-master pairing measurement, which only needs enough overlap to find a peak)."""
    w = 160
    h = max(2, int(round(height * (w / width) / 2)) * 2)
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", *(["-t", str(max_s)] if max_s else []), "-i", video_path,
         "-vf", f"fps={_MOTION_FPS},scale={w}:{h}", "-pix_fmt", "gray",
         "-f", "rawvideo", "-"],
        stdout=subprocess.PIPE,
    )
    frame_bytes = w * h
    out, prev, i = [], None, 0
    try:
        while True:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            cur = np.frombuffer(buf, dtype=np.uint8).astype(np.int16)
            if prev is not None:
                out.append((i / _MOTION_FPS, float(np.abs(cur - prev).mean())))
            prev = cur
            i += 1
    finally:
        try:
            proc.stdout.close()
        except BrokenPipeError:
            pass
        proc.wait()
    return out


def auto_align(points, sources):
    """Estimate the camera clock error (seconds, positive = camera ran FAST) WITHOUT any gauge
    reading: cross-correlate footage motion energy against logged ground speed over a wide lag
    search. Parked/still and fast/moving must line up for every segment at once (one camera clock).

    Returns (shift_s or None, peak Pearson r, coverage_seconds_scored)."""
    # Footage side: one global motion series on the stitched timeline.
    tau, energy = [], []
    for s in sources:
        for local_t, e in _motion_series(s["source"], int(s["width"]), int(s["height"])):
            tau.append(float(s["timeline_offset"]) + local_t)
            energy.append(e)
    if len(tau) < 100:
        return None, 0.0, 0.0

    # Track-log side: ground speed (kt) vs UTC time — reported Speed when present, else position deltas.
    ut = np.array([float(p["t"]) for p in points])
    derived = [_speed_kt(points, i) for i in range(len(points))]
    gv = np.array([
        float(p["spd"]) if p.get("spd") is not None else (derived[i] if derived[i] is not None else 0.0)
        for i, p in enumerate(points)
    ])

    # For candidate shift s, a global second tau maps to UTC u = base_u(tau) − s; precompute the
    # segment-anchored base (creation_time + tau − timeline_offset) and the segment coverage mask.
    segs = []
    for s in sources:
        c = _iso_utc(s.get("creation_time"))
        if c is None:
            return None, 0.0, 0.0
        segs.append((c, float(s["timeline_offset"]), float(s["duration"])))
    tau_grid = np.arange(0.0, max(tau), 1.0)
    base_u = np.full(tau_grid.shape, np.nan)
    for (c, off, dur) in segs:
        m = (tau_grid >= off) & (tau_grid < off + dur)
        base_u[m] = c + (tau_grid[m] - off)
    mv = np.interp(tau_grid, np.array(tau), np.array(energy))

    def score(shift):
        g = np.interp(base_u - shift, ut, gv)
        m = ~np.isnan(base_u) & ~np.isnan(g)
        if m.sum() < 60:
            return -1.0, int(m.sum())
        a, b = mv[m], g[m]
        if a.std() <= 1e-9 or b.std() <= 1e-9:
            return -1.0, int(m.sum())
        return float(np.corrcoef(a, b)[0, 1]), int(m.sum())

    def search(lo, hi, step):
        best = (-2.0, 0.0, 0)
        s = lo
        while s <= hi + 1e-9:
            r, n = score(s)
            if r > best[0]:
                best = (r, s, n)
            s += step
        return best

    r, shift, n = search(-_SEARCH_S, _SEARCH_S, 60.0)          # coarse: whole search span
    r, shift, n = search(shift - 60, shift + 60, 5.0)          # medium
    r, shift, n = search(shift - 5, shift + 5, 0.5)            # fine (manual steppers go finer)
    if r < _MIN_R:
        return None, r, n
    return round(float(shift), 1), r, n


# ---------------------------------------------------------------- placement ----

def align(points, sources, shift_s=0.0):
    """UTC-stamped fixes -> stitched-timeline seconds via each segment's creation_time.

    The camera's clock may be wrong by shift_s seconds (POSITIVE = camera ran fast), so a segment that
    CLAIMS to start at C truly started at C − shift_s, and a fix at UTC t sits at video time
    timeline_offset + (t − (C − shift_s)). Fixes outside coverage are dropped and counted.

    Every aligned fix also carries raw_t = t_global − shift_s: the placement under a ZERO clock
    error. The web HUD shifts by any new estimate live (raw_t + offset) — re-analysing only to
    persist the final value would make fine-tuning unbearably slow.

    Returns (aligned [{...,'t_global','raw_t'}], dropped_before, dropped_after)."""
    segs = []
    for s in sources:
        start = _iso_utc(s.get("creation_time"))
        if start is None:
            raise ValueError(f"source {s.get('source')} has no creation_time — cannot align GPS")
        segs.append((start - float(shift_s), float(s["timeline_offset"]), float(s["duration"])))
    segs.sort(key=lambda s: s[0])

    out = []
    before = after = 0
    first_start, last_end = segs[0][0], segs[-1][0] + segs[-1][2]
    for p in points:
        t = float(p["t"])
        if t < first_start:
            before += 1
            continue
        if t >= last_end:
            after += 1
            continue
        placed = False
        for (start, offset, dur), nxt in zip(segs, segs[1:] + [None]):
            if start <= t < start + dur:  # inside this segment
                tg = round(offset + (t - start), 3)
                out.append({**p, "t_global": tg, "raw_t": round(tg - float(shift_s), 3)})
                placed = True
                break
            if nxt and start + dur <= t < nxt[0]:
                # Split gap between segments (~1 s): clamp to the boundary — a fix there is
                # at most a second from where it would land on the other side of the split.
                tg = round(nxt[1] - 0.05, 3)
                out.append({**p, "t_global": tg, "raw_t": round(tg - float(shift_s), 3)})
                placed = True
                break
        if not placed:
            after += 1
    return out, before, after


def channels(points):
    """Derive gs/fpm/agl, resolve the view bearing, and calibrate attitude PER LOG on the merged, aligned
    series (sorted by t_global; every fix carries its source file in "src" — the sensor is portable and sat
    somewhere different on each flight, so each log's own surface readings anchor only that log's channels).

    Ground speed is the log's REPORTED Speed when it carries one (>0 = carrying; several receivers drop
    the Speed channel to 0 at taxi speeds), else position deltas. The VIEW BEARING is resolved here once,
    so both mirrors just READ course_deg: the logged course ONLY while moving (course over ground is
    defined by motion — parked logs still write one, often exactly 0.0, which must never point the glyph
    north; -1 is the explicit invalid sentinel), else the position-derived track angle; below the motion
    threshold the bearing goes None and the running HOLD takes over (this is why taxi turns rotate the view
    even where a log's own Speed/Course channels dropped out). All median-smoothed, wrap-safe. AGL = ele −
    that fix's OWN ground height (ground_ft: per-fix terrain samples from terrain.json — or the constant
    airport elevation when no profile exists), FLOORED at 0 (noise around the surface cannot read below its
    own ground); no ground reference -> agl honestly omitted. Attitude is gated per log on calibration
    evidence: only if that log's surface g Load median sits at ≈ +1.0 G was the chip calibrated — then its
    bank/pitch surface medians ARE the mount tilt, subtracted from airborne readings (surface fixes read
    exactly 0°/0°/+1.0 G). A log failing that gate never carried trustworthy attitude (accel and gyro share
    one chip), so its attitude is DERIVED from the track instead — coordinated-turn bank atan(ω·v/g) from
    turn rate × speed, flight-path angle atan(vs/hs) — on their OWN keys (turn_bank_deg / path_angle_deg)
    that steer ONLY the glyph: BANK/PITCH/G cells stay blank there and G is omitted outright; surface fixes
    read exactly 0°/0° either way (level on the ground). Beyond-guard readings (>±75° bank / ±45° pitch)
    blank per fix as a safety net. FPM obeys the surface rule: an aircraft ON THE SURFACE is not climbing —
    GNSS altitude drift is noise, so surface fixes read exactly 0 fpm."""
    pts = sorted(points, key=lambda p: p["t_global"])

    # On-surface flag per fix (Schmitt pair — inside the altitude noise band the state holds).
    surf, state = [], True  # recording begins parked -> starts on the surface
    for p in pts:
        gf = p.get("ground_ft")
        if gf is None:  # no ground reference at this fix -> never claim surface
            surf.append(False)
            continue
        a = float(p["ele_ft"]) - float(gf)
        if a < _SURFACE_AGL_FT:
            state = True
        elif a > _AIRBORNE_AGL_FT:
            state = False
        surf.append(state)

    # Derived ground speed (used where the log reports none — several receivers drop Speed to 0 at taxi
    # speeds) and the VIEW BEARING per fix, resolved ONCE here so both mirrors just READ course_deg. The
    # logged course counts ONLY while that log's OWN Speed channel carries motion: a stopped receiver has
    # no course over ground yet still writes one — often exactly 0.0, which must never point the glyph
    # north (-1 is the explicit invalid sentinel) — and channels go quiet together, so fake course always
    # comes with silent speed. Where the log's Speed dropped out or reads stopped, the position-derived
    # track angle takes over (slow taxi HAS a direction); no displacement -> None and the running HOLD
    # takes over. Jitter-smoothed with the same centered median as the other channels (wrap-safe: unwrap
    # against the running value first).
    derived = [_speed_kt(pts, i, tk="t_global") for i in range(len(pts))]
    tracks = [_track_deg(pts, i, tk="t_global") for i in range(len(pts))]
    brg_raw = []
    for p, tr in zip(pts, tracks):
        crs, spd = p.get("crs"), p.get("spd")
        moving = spd is not None and float(spd) > _COURSE_MIN_KT
        brg_raw.append(float(crs) if moving and crs is not None and 0.0 <= float(crs) < 360.0 else tr)
    unwrapped, ref = [], None
    for b in brg_raw:
        if b is None:
            unwrapped.append(None)
            continue
        v = b + 360.0 * round((ref - b) / 360.0) if ref is not None else b
        unwrapped.append(v)
        ref = v
    bearings, last_brg = [], None
    for v in _medfilt(unwrapped):
        if v is not None:
            last_brg = round(v % 360.0, 1)
        bearings.append(last_brg)
    first_brg = next((v for v in bearings if v is not None), None)
    if first_brg is not None:  # parked before the first bearing -> backfill the head
        bearings = [first_brg if v is None else v for v in bearings]

    # PER-LOG attitude handling — the accel and the gyro live on ONE chip (a portable Sentry, positioned
    # differently every flight), so calibration is verified per log and gates ALL THREE IMU channels. The
    # switch is physical: an aircraft ON THE SURFACE sits at exactly +1.0 G. A log whose raw surface g
    # readings median there was calibrated — its bank/pitch are true attitude in the mount's frame, and each
    # one's surface median IS that frame's tilt (subtracted from airborne readings; surface fixes themselves
    # read exactly 0°/0°/+1.0 G). A log whose surface g median sits anywhere else never aligned — and its
    # "bank"/"pitch" are just as untrustworthy (verified: such a log's raw bank correlates NEGATIVELY with
    # real turn rate) — so instead of showing that junk, its Bank/Pitch are DERIVED from the track itself
    # (coordinated-turn bank, flight-path-angle pitch; see _G0_MS2) and G stays omitted.
    cal, notes = {}, []

    def tilt(vals, src):
        """(offset, disclosure) — that log's raw on-surface median IS its mount tilt, but only up to a
        plausible angle; past it something is contradictory and the channel is omitted, not subtracted."""
        if not vals:
            return None, f"[{src}] no surface fixes carried this channel — omitted rather than shown uncalibrated"
        med = float(statistics.median(vals))
        if abs(med) <= _MAX_TILT_DEG:
            return round(med, 2), ""
        return None, (f"[{src}] surface readings median at {med:+.1f}° — not a plausible mount tilt; omitted "
                      f"rather than subtracted")

    for src in sorted({p["src"] for p in pts}):
        g_bnk = [q["bnk"] for q, s in zip(pts, surf) if s and q.get("bnk") is not None and q["src"] == src]
        g_pch = [q["pch"] for q, s in zip(pts, surf) if s and q.get("pch") is not None and q["src"] == src]
        g_gl = [q["gl"] for q, s in zip(pts, surf) if s and q.get("gl") is not None and q["src"] == src]
        if not g_gl:
            notes.append(f"[{src}] no surface fixes carried g Load — calibration unverifiable; attitude DERIVED "
                         f"from the track instead (turn rate × speed / flight-path angle) feeding ONLY the glyph; "
                         f"BANK/PITCH/G cells stay blank, G omitted")
            cal[src] = {"mode": "derived", "bank": None, "pitch": None, "g": None}
            continue
        med_g = float(statistics.median(g_gl))
        if abs(med_g - 1.0) > _G_GROUND_TOL:
            notes.append(f"[{src}] IMU uncalibrated (surface g Load median {med_g:+.2f}; a calibrated chip reads "
                         f"exactly +1.0 on the ground) — attitude DERIVED from the track instead (turn rate × "
                         f"speed / flight-path angle) feeding ONLY the glyph; BANK/PITCH/G cells stay blank, G omitted")
            cal[src] = {"mode": "derived", "bank": None, "pitch": None, "g": None}
            continue
        b_off, n1 = tilt(g_bnk, src)
        p_off, n2 = tilt(g_pch, src)
        notes += [x for x in (n1, n2) if x]
        cal[src] = {"mode": "measured", "bank": b_off, "pitch": p_off, "g": round(med_g - 1.0, 3)}

    for i, p in enumerate(pts):  # climb/descent rate (ft/min) from altitude deltas over a wider window
        if surf[i]:  # on the surface = NOT climbing: altitude drift is noise, not vertical speed
            p["fpm"] = 0.0
            continue
        t = p["t_global"]
        lo = next((j for j in range(i - 1, -1, -1) if pts[j]["t_global"] <= t - _FPM_WIN), 0)
        hi = next((j for j in range(i + 1, len(pts)) if pts[j]["t_global"] >= t + _FPM_WIN), len(pts) - 1)
        dt = pts[hi]["t_global"] - pts[lo]["t_global"]
        if dt > 0:
            p["fpm"] = round((pts[hi]["ele_ft"] - pts[lo]["ele_ft"]) / dt * 60.0, 0)

    # Turn rate per fix (deg/s, wrap-safe, centered ±2 fixes) — with ground speed this IS the bank a
    # coordinated turn requires; feeds attitude on logs whose IMU never calibrated.
    rate = []
    for i in range(len(pts)):
        j0, j1 = max(0, i - 2), min(len(pts) - 1, i + 2)
        dt = pts[j1]["t_global"] - pts[j0]["t_global"]
        b0, b1 = bearings[j0], bearings[j1]
        rate.append(0.0 if (b0 is None or b1 is None or dt <= 0.0) else ((b1 - b0 + 180.0) % 360.0 - 180.0) / dt)

    out = []
    for i, p in enumerate(pts):
        # t = placement under the CURRENT clock estimate; raw_t = same placement at zero error. The
        # web HUD applies any live offset as raw_t + offset so alignment fine-tuning needs no re-run.
        # surf (ground/air Schmitt flag) rides along so the camera-IMU stage (attitude.py) can force its own
        # surface readings to exactly 0°/0°/+1.0 G on the SAME rule, and both mirrors can blank altitude-lift
        # logic identically. It is a restatement of what already gated this fix above — never new information.
        rec = {"t": p["t_global"], "raw_t": p.get("raw_t", p["t_global"]), "lat": p["lat"], "lon": p["lon"],
               "surf": bool(surf[i])}
        if p.get("ele_ft") is not None:
            rec["ele_ft"] = p["ele_ft"]
            gf = p.get("ground_ft")
            if gf is not None:  # AGL needs a ground reference; floored at 0 (see docstring)
                rec["agl_ft"] = round(max(0.0, float(p["ele_ft"]) - float(gf)), 1)
        spd = p.get("spd")  # reported Speed wins when it carries one (>0); else position-delta speed
        gs = float(spd) if spd is not None and float(spd) > 0 else derived[i]
        if gs is not None:
            rec["gs_kt"] = round(float(gs), 1)
        if p.get("fpm") is not None:
            rec["fpm"] = p["fpm"]
        if bearings[i] is not None:
            rec["course_deg"] = bearings[i]
        off = cal[p["src"]]
        if off["mode"] == "measured":
            if p.get("bnk") is not None and off["bank"] is not None:
                v = 0.0 if surf[i] else round(float(p["bnk"]) - off["bank"], 1)
                if abs(v) <= _BANK_MAX_DEG:  # beyond plausible airframe attitude -> not a measurement, blank it
                    rec["bank_deg"] = v
            if p.get("pch") is not None and off["pitch"] is not None:
                v = 0.0 if surf[i] else round(float(p["pch"]) - off["pitch"], 1)
                if abs(v) <= _PITCH_MAX_DEG:
                    rec["pitch_deg"] = v
            if p.get("gl") is not None and off["g"] is not None:
                rec["g_load"] = 1.0 if surf[i] else round(float(p["gl"]) - off["g"], 2)
        elif surf[i]:  # uncalibrated chip, on the surface -> level on the ground (nothing to derive)
            rec["turn_bank_deg"] = 0.0
            rec["path_angle_deg"] = 0.0
        else:
            # Attitude DERIVED from the track (physics, not measurement): a coordinated turn at this speed
            # REQUIRES bank atan(ω·v/g); "pitch" honestly reads as flight-path angle atan(vs/hs). Their OWN
            # keys — they steer only the glyph; without real sensors there is no BANK/PITCH reading to show.
            gs_now = float(rec.get("gs_kt") or 0.0)
            w_ms = math.radians(rate[i])
            rec["turn_bank_deg"] = round(math.degrees(math.atan(w_ms * (gs_now * _KT_TO_MS) / _G0_MS2)), 1)
            hs = max(gs_now * _KT_TO_FTS, 1.0)
            rec["path_angle_deg"] = round(math.degrees(math.atan((float(p.get("fpm") or 0.0) / 60.0) / hs)), 1)
        out.append(rec)
    return out, cal, notes


def process_run(run_dir):
    """Parse + normalize + merge -> AUTO-align (unless the pilot persisted a value) -> derive.
    Writes <run_dir>/gps_track.json.

    The AGL ground reference is attached per fix BEFORE normalize: real terrain sampled along the flown
    path (terrain.json — correct across countries too), else the constant airport elevation from
    field.json, else nothing at all. The pilot configures none of this."""
    files = find_track_files(run_dir)
    if not files:
        return None
    manifest = json.load(open(os.path.join(run_dir, "manifest.json")))
    if not manifest.get("sources"):
        print("[gps] no video sources carry creation_time — cannot align a GPS track to this run")
        return None
    cfg = json.load(open(os.path.join(run_dir, "config.json"))) if os.path.exists(os.path.join(run_dir, "config.json")) else {}

    raws = []
    for fp in files:  # every fix carries its source file — attitude calibration is PER LOG (portable sensor,
        fname = os.path.basename(fp)  # positioned differently on each flight; see channels())
        pts_raw, fmt = load_track(fp)
        raws.append((fname, [{**q, "src": fname} for q in pts_raw], fmt))
    all_raw = sorted((p for _, raw, _ in raws for p in raw), key=lambda p: float(p["t"]))

    # Ground reference BEFORE normalize (unit detection needs it; the pilot configures nothing): real
    # terrain under each fix when reachable, else the constant airport elevation, else honestly nothing.
    fdoc = ensure_field(run_dir, all_raw) if all_raw else None
    if fdoc:
        print(f"[field] {fdoc['airport']['ident']} — {fdoc['airport'].get('name') or 'unnamed'} "
              f"({len(fdoc['runways'])} runway(s); bearings TRUE)")
    samples = ensure_terrain(run_dir, all_raw) if all_raw else None
    airport_elev = (fdoc.get("airport") or {}).get("elev_ft") if fdoc else None
    if samples:
        for p in all_raw:
            p["ground_ft"] = ground_at(samples, float(p["t"]))
        ground_basis = ("Copernicus DEM GLO-30 sampled along the flown path (cached terrain.json), interpolated per fix; AGL floored at 0")
    elif airport_elev is not None:
        for p in all_raw:
            p["ground_ft"] = float(airport_elev)
        ground_basis = f"no terrain profile available — constant airport elevation {airport_elev} ft from field.json; AGL floored at 0"
    else:
        ground_basis = "no ground reference (offline, no terrain.json or field.json) — agl omitted"

    fix_lists, metas, no_fix_total = [], [], 0
    for fname, raw, fmt in raws:
        norm, unit, ubasis, no_fix = normalize_file(raw)
        no_fix_total += no_fix
        fix_lists.append(norm)
        metas.append({"file": fname, "format": fmt, "ele_unit_in": unit, "unit_basis": ubasis, "fixes": len(norm)})
        print(f"[gps] {fname}: {len(norm)} usable fixes ({no_fix} no-fix sentinels dropped; elevation in {unit} — {ubasis})")

    merged = merge(fix_lists)

    # Fixes place onto the PLAYED timeline — MAIN segments only. Raw .insv masters are a parallel capture and
    # never contribute to placement (camera.py places their IMU on this same axis by measurement instead).
    main_sources = [s for s in manifest.get("sources", []) if s.get("kind", "main") != "raw"]

    persisted = cfg.get("gps_offset_s")
    if persisted is None:
        shift, r, n = auto_align(merged, main_sources)
        if shift is None:
            print(f"[gps] AUTO-ALIGN inconclusive (peak correlation {r:.2f} over {n}s scored) — using 0 s; fine-tune manually in the web app")
            shift, basis = 0.0, f"auto-align inconclusive (peak r={r:.2f}) — defaulted to 0 s, adjust manually"
        else:
            print(f"[gps] AUTO-ALIGN camera clock error {shift:+.1f}s (motion↔ground-speed correlation r={r:.2f} over {n}s) — fine-tune manually in the web app if needed")
            basis = f"auto: footage motion energy cross-correlated with logged ground speed; peak Pearson r={r:.2f}"
        auto = True
    else:
        shift, basis, auto = float(persisted), "persisted in config.json — accepted estimate from auto-alignment or pilot fine-tune", False

    aligned, before, after = align(merged, main_sources, shift)
    points, cal, cal_notes = channels(aligned)

    # ---- Camera-IMU (raw .insv masters): MEASURED bank/pitch/g on the content axis, gated per fit. Runs --
    #      AFTER channels() so it can reuse each fix's resolved course/speed/surface state; when its gates pass
    #      these measured channels REPLACE the track-derived ones (the pilot chose "camera IMU replaces"). --
    camera = None
    virtcam_doc = None
    if any(s.get("kind") == "raw" for s in manifest.get("sources", [])):
        from . import camera as cam_mod
        from . import attitude, virtcam as vc_mod
        placed = cam_mod.ensure_telemetry(run_dir, manifest)
        flat = [smp for grp in placed if grp.get("placed") for smp in grp["samples"]]
        if flat:
            cam_doc, omit = attitude.derive(flat, points)
            if cam_doc is None:
                cal_notes.append(f"[camera-imu] {omit['omitted']} — BANK/PITCH/G stay derived from the track")
            else:
                camera = {"samples": cam_doc["samples"], "meta": cam_doc["meta"]}
                print(f"[camera] measured attitude on {len(cam_doc['samples'])} content-axis samples "
                      f"(turn-rate r={cam_doc['meta']['gate_r_turn_rate']}, pitch r={cam_doc['meta']['gate_r_pitch']})")
        # The fisheye VIDEO side: per-lens mp4s for the browser + one virtcam segment per paired raw. This
        # is independent of the attitude gates above — the perspective view works regardless.
        ok = [r for r in placed if r.get("placed")]
        if ok:
            segments = []
            for r in ok:
                rels = vc_mod.ensure_lens_streams(r["source"], run_dir)
                segments.append({"raw_source": r["source"], "main_offset": r["main_offset"],
                                 "duration": r["main_duration"], "k_s": r["k_s"], "lens_rel": rels})
            src_w, src_h = int(ok[0]["width"]), int(ok[0]["height"])
            cals = ok[0].get("calibration") or []
            # The mount tilt IS in the file: the first calibration entry whose TWO lens groups carry yaw/pitch
            # factory angles pins lens B's TILT against lens A (the gauge) — reach 91.1°+89.1° against axes that
            # are ~1.7° off perfectly opposed leaves a shared band only ~1.9° wide, and every direction is then
            # rendered by exactly ONE lens (select_weight's argmin; blending two views of one scene cannot work:
            # the lenses sit centimetres apart, so near content never aligns — parallax). The tilt is deliberately
            # NOT refined from footage: synthetic-scene tests proved no mount shift is distinguishable on that
            # razor band, so any "measured" residual would be fabricated. What the file does NOT carry (lens B's
            # roll about its own axis, the storage chirality flip of both tracks, and where the cut line should
            # fall — a bias) is equally unmeasurable and stays honest pilot knobs (pip_mount_roll_deg /
            # pip_mount_mirrored / pip_seam_shift_deg), applied at USE time by virtcam on both surfaces.
            # Files/caches without a mount block fall back to the idealized guess, honestly labeled.
            groups = next((c.get("lenses") or [] for c in cals
                           if len(c.get("lenses") or []) == 2
                           and all("yaw_deg" in g and "pitch_deg" in g for g in c["lenses"])), [])
            if len(groups) == 2:
                bases = vc_mod.factory_bases(groups[0], groups[1])
                lenses_doc = [{"half_fov_deg": float(g["half_fov_deg"]), **b} for g, b in zip(groups, bases)]
                mount = {"ok": True, "note": "factory-calibrated per-unit mount tilt from the trailer "
                                             "calibration (lens A's image frame IS the body gauge); not "
                                             "refined from footage — shared band ~1.9° too thin to discriminate. "
                                             "Every direction renders from ONE lens (argmin of off-axis angle, "
                                             "never a blend — parallax across the lens separation cannot align "
                                             "near content). Lens B's roll about its own axis, the chirality "
                                             "flip of both tracks, and WHERE the cut line falls (a bias; roll/"
                                             "mirror leave the axes, hence the boundary, untouched) are NOT in "
                                             "any file and unmeasurable — pilot knobs pip_mount_roll_deg / "
                                             "pip_mount_mirrored / pip_seam_shift_deg, applied at use time"}
            else:
                hfs = [float(l["half_fov_deg"]) for l in (cals[0].get("lenses") or []) if "half_fov_deg" in l] \
                    if cals else []
                lenses_doc = [{"half_fov_deg": h, **b} for h, b in zip(hfs, vc_mod.DEFAULT_BASES)] \
                    if len(hfs) == 2 else []
                mount = {"ok": False, "note": "no mount block in this file's calibration — idealized "
                                              "back-to-back guess stored instead"}
            virtcam_doc = {"src_w": src_w, "src_h": src_h, "lenses": lenses_doc,
                           "segments": segments, "mount": mount}
            print(f"[virtcam] perspective view over {len(segments)} raw master(s) "
                  f"(equidistant fisheye, design {vc_mod.FOV_DEG:.0f} deg FOV at zoom x1)")
    for m in metas:  # disclose each log's per-channel offsets (None = channel omitted for that file)
        c = cal.get(m["file"], {})
        m["bank_offset_deg"] = c.get("bank")
        m["pitch_offset_deg"] = c.get("pitch")
        m["g_load_offset"] = c.get("g")
    if not points:
        raise ValueError("GPS track(s) have no fixes inside the footage window")

    doc = {
        "files": metas,
        "clock": {
            "offset_s": shift, "auto": auto, "basis": basis + "; POSITIVE = camera clock ran fast. The web app re-aligns LIVE from raw_t + any new estimate; Apply persists the value and re-analyzes.",
        },
        "quality": {"no_fix_dropped": no_fix_total},
        "calibration": {
            "basis": 'per-LOG attitude calibration anchored on each log\'s own surface readings (the sensor is portable — positioned differently on every flight): bank/pitch forced to exactly 0° on surface fixes and that log\'s surface median (when plausible as a mount tilt) subtracted from its airborne readings; g Load counts as load factor only if its surface median sits at ≈ +1.0 G, else the channel is omitted; FPM reads exactly 0 on those same surface fixes',
            "ground_basis": ground_basis,
            "notes": cal_notes,
        },
        "coverage": {"first_t": points[0]["t"], "last_t": points[-1]["t"], "dropped_before_start": before, "dropped_after_end": after},
        "points": points,
    }
    if camera:  # measured attitude series (content-axis) — both mirrors read it at the playhead when present
        doc["camera"] = camera
    if virtcam_doc:  # raw fisheye masters + pairing: both surfaces render the pilot-steered perspective view
        doc["virtcam"] = virtcam_doc
    out_path = os.path.join(run_dir, "gps_track.json")
    write_json(out_path, doc)
    print(f"[gps] {len(points)} aligned fixes (clock shift {shift:+.1f}s; {before} before recording start, {after} after footage end dropped) -> {out_path}")
    for n in cal_notes:
        print(f"[calib] {n}")
    return doc


def load_gps(run_dir):
    """The processed track (dict) or None when this run has no GPS overlay."""
    path = os.path.join(run_dir, "gps_track.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)
