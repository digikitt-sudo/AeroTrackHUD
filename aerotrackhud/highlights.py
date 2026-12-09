"""Highlight detection — deterministic, straight from the pilot's track log. No model guesses.

Every clip is cut where the DATA says a phase happened:

  run-up      a STATIONARY engine test — running the engine at DIFFERENT power settings while parked
              (magneto checks, high-power runs). Landmark = the longest fully-parked phase before the
              first liftoff; taxiing in before it and taxi-out after are not part of the clip.
  hold-short  a genuine STOP immediately before a takeoff roll (never invented — if the pilot never
              stopped before liftoff, e.g. continuous touch-and-gos, there is no hold-short clip);
  takeoff     Schmitt surface flag flips to airborne (first liftoff of the session);
  landing     that flag flips back to surface (last touchdown of the session) — and the window runs
              through the rollout until the aircraft is FULLY STOPPED on the ground;
  slip-to-land a sustained very-high descent rate right before a touchdown — a forward slip;
  cruise      an airborne stretch holding roughly constant height long enough (never exists in pure
              pattern work, and this detector says so instead of inventing one).

Each moment gets a tight window around the event; overlay.render_clips burns those windows (same HUD
as the web) into short clips — but only once the pilot has confirmed the clock alignment by
persisting an offset.

Written to <run_dir>/highlights.json: {"aligned_at", "items": [{kind,start,end,label,clip?}]} — `clip`
appears only after burning; before that the run just shows detected windows in the browser. Windows
are stitched-timeline positions stamped with the offset they were detected against (aligned_at): they
stay frozen (pilot-owned) while that offset stands, and re-detect the moment a different one is applied.
"""

import json
import os

from .gps import _AIRBORNE_AGL_FT, _SURFACE_AGL_FT  # the SAME Schmitt band that zeroed attitude
from .jsonio import write_json

_TAKEOFF_BEFORE_S = 20.0   # a little rollout before liftoff is part of the takeoff
_TAKEOFF_AFTER_S = 45.0    # climb-out through pattern altitude
_LAND_BEFORE_S = 60.0      # downwind/base entry into the approach is part of the landing
_CRUISE_MIN_S = 90.0       # airborne + level for at least this long to count as cruise
_CRUISE_BAND_FT = 75.0     # max |altitude - mean| over the stretch to call it "level"
_CRUISE_CAP_S = 180.0      # never dump a 20-minute leg whole into a highlight

_STOP_KT = 2.0             # below this ground speed the aircraft is stopped (parked / holding short)
_TAXI_KT = 5.0             # above this it is clearly rolling (taxi or takeoff roll)
_SLIP_FPM = -1200.0        # sustained descent at least this steep near touchdown = forward slip
_SLIP_LOOKBACK_S = 90.0    # how far before touchdown to look for the slip
_SLIP_BEFORE_S = 5.0       # pad ahead of the slip's start
_SLIP_AFTER_S = 12.0       # pad past touchdown (the flare/rollout is part of it)


def _surface_flags(points):
    """Schmitt surface flag per fix (identical rule gps.channels() zeroed attitude with)."""
    flags, state = [], True  # recording begins parked -> starts on the surface
    for p in points:
        if p.get("agl_ft") is None:
            flags.append(state)
            continue
        a = float(p["agl_ft"])
        if a < _SURFACE_AGL_FT:
            state = True
        elif a > _AIRBORNE_AGL_FT:
            state = False
        flags.append(state)
    return flags


def detect(points):
    """Aligned fixes -> highlight windows [{kind,start,end,label}] in stitched-timeline seconds."""
    ts = [float(p["t"]) for p in points]
    agl = [float(p["agl_ft"]) if p.get("agl_ft") is not None else None for p in points]
    gs = [float(p["gs_kt"]) if p.get("gs_kt") is not None else 0.0 for p in points]
    fpm = [float(p["fpm"]) if p.get("fpm") is not None else 0.0 for p in points]
    flags = _surface_flags(points)

    items = []

    liftoffs, touchdowns = [], []
    for i in range(1, len(flags)):
        if flags[i - 1] and not flags[i]:
            liftoffs.append(i)
        elif not flags[i - 1] and flags[i]:
            touchdowns.append(i)
    n_circuits = max(len(liftoffs), len(touchdowns))

    def clamp(t):
        return max(ts[0], min(ts[-1], t))

    # ---- run-up: a STATIONARY engine TEST (running the engine at different power settings) = --
    #      the LONGEST fully-parked phase before the first liftoff. Recording may start parked or  --
    #      already taxiing — what matters is the dead-stopped stretch bracketed by taxi; never it. --
    ref = liftoffs[0] if liftoffs else len(points)
    phases, k = [], 0
    while k < ref:
        if gs[k] >= _STOP_KT:
            k += 1
            continue
        j = k
        while j + 1 < ref and gs[j + 1] < _STOP_KT:
            j += 1
        phases.append((k, j))
        k = j + 1
    if phases:
        a, b = max(phases, key=lambda ph: ts[ph[1]] - ts[ph[0]])
        items.append({
            "kind": "runup", "start": clamp(ts[a]), "end": clamp(ts[b]),
            "label": (f"Run-up (engine tested at different power settings while parked {ts[a]:.0f}s-{ts[b]:.0f}s; "
                      f"taxiing in before and taxi-out after)"),
        })

    # ---- hold-short: a genuine STOP bracketed by movement, right before each liftoff. ------------
    # The initial parked run never counts (nothing moved before it — that's the run-up). A touch-and-go
    # circuit that never stopped honestly gets NO clip; walking back stops at the PREVIOUS touchdown so
    # an earlier circuit's stop can never leak into a later one. The stopped->rolling edge inside this
    # window is also the sharpest landmark for fine-tuning the clock offset by eye.
    for n, i in enumerate(liftoffs):
        prev_touch = max((j for j in touchdowns if j < i), default=0)  # start of THIS surface phase
        j = i - 1
        while j > prev_touch and gs[j] >= _STOP_KT:
            j -= 1  # walk back over the takeoff roll
        if gs[j] >= _STOP_KT:
            continue  # never stopped before this liftoff (continuous touch-and-go) -> no honest clip
        a = j
        while a > prev_touch and gs[a - 1] < _STOP_KT:
            a -= 1
        if not any(gs[k] >= _TAXI_KT for k in range(0, a)):
            continue  # nothing moved before that stop -> it's just parking at the ramp (run-up)
        items.append({
            "kind": "hold-short", "start": clamp(ts[a]), "end": clamp(ts[i] + 8.0),
            "label": (f"Holding short (stopped {ts[a]:.0f}s-{ts[j]:.0f}s, then rolled at the stopped->moving "
                      f"edge ~{ts[j + 1]:.0f}s; liftoff {ts[i]:.0f}s; circuit {n + 1})"),
        })

    # ---- canonical takeoff (first liftoff) and landing (last touchdown). -----------------------
    if liftoffs:
        i = liftoffs[0]
        items.append({
            "kind": "takeoff", "start": clamp(ts[i] - _TAKEOFF_BEFORE_S), "end": clamp(ts[i] + _TAKEOFF_AFTER_S),
            "label": f"Takeoff (liftoff at {ts[i]:.0f}s; circuit 1 of {n_circuits})",
        })
    if touchdowns:
        i = touchdowns[-1]
        # The landing clip owns the WHOLE rollout: it ends where the aircraft is fully stopped on the
        # ground (or the recording does) — not a fixed beat after touchdown.
        j = next((k for k in range(i, len(points)) if gs[k] < _STOP_KT), len(points) - 1)
        items.append({
            "kind": "landing", "start": clamp(ts[i] - _LAND_BEFORE_S), "end": clamp(ts[j]),
            "label": (f"Landing (touchdown at {ts[i]:.0f}s; rolled out to a full stop by {ts[j]:.0f}s; "
                      f"circuit {len(touchdowns)} of {n_circuits})"),
        })

    # ---- slip-to-land: sustained very-high descent right before a touchdown. -------------------
    for n, i in enumerate(touchdowns):
        lo = next((j for j in range(i, -1, -1) if ts[i] - ts[j] >= _SLIP_LOOKBACK_S), 0)
        deep = [j for j in range(lo, i + 1) if fpm[j] <= _SLIP_FPM]
        if not deep:
            continue
        items.append({
            "kind": "slip", "start": clamp(ts[min(deep)] - _SLIP_BEFORE_S), "end": clamp(ts[i] + _SLIP_AFTER_S),
            "label": (f"Slip to land (descent to {min(fpm[j] for j in deep):.0f} fpm before touchdown at "
                      f"{ts[i]:.0f}s; circuit {n + 1})"),
        })

    # ---- cruise: longest airborne stretch whose altitude stays inside a flat band. --------------
    best = None  # (start_i, end_i)
    i = 0
    while i < len(points):
        if flags[i]:
            i += 1
            continue
        j = i
        while j + 1 < len(points) and not flags[j + 1]:
            j += 1
        seg = [a for a in agl[i:j + 1] if a is not None]
        if seg and ts[j] - ts[i] >= _CRUISE_MIN_S:
            mean = sum(seg) / len(seg)
            if max(abs(a - mean) for a in seg) <= _CRUISE_BAND_FT:
                if best is None or (ts[j] - ts[i]) > (ts[best[1]] - ts[best[0]]):
                    best = (i, j)
        i = j + 1
    if best:
        s = clamp(ts[best[0]])
        items.append({
            "kind": "cruise", "start": s, "end": clamp(min(s + _CRUISE_CAP_S, ts[best[1]])),
            "label": f"Cruise (level ≥{int(_CRUISE_MIN_S)}s stretch at {ts[best[1]] - ts[best[0]]:.0f}s)",
        })

    items.sort(key=lambda it: it["start"])
    return items


def write_highlights(run_dir: str, points, aligned_at=None) -> list:
    """Detect + persist highlights.json (`clip` is filled in later by overlay.render_clips).

    Windows are stamped with the clock offset they were DETECTED against (aligned_at), because a
    window is stitched-timeline seconds — re-aligning moves every event along the footage, so frozen
    windows would cut the wrong moments. While the offset stays put the list is PILOT-OWNED: edits and
    custom windows survive every re-run (detection never overwrites them) and only burning refreshes
    each item's `clip`. The moment a different offset is applied, detection runs again against the
    realigned fixes — stale auto-detected windows are worth less than honest fresh ones."""
    path = os.path.join(run_dir, "highlights.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        existing = doc.get("items", [])
        was = doc.get("aligned_at")
        # Same alignment (or none stamped yet) -> pilot-owned list stands untouched... unless the file
        # predates this stamp: then its windows were detected under an UNKNOWN offset — re-detect.
        if existing and aligned_at is not None and was is not None and abs(float(was) - float(aligned_at)) < 1e-9:
            return existing
    items = detect(points) if points else []
    write_json(path, {"aligned_at": None if aligned_at is None else round(float(aligned_at), 3), "items": items})
    return items
