"""Actual ground clearance — real terrain height UNDER the aircraft, not one published field value.

A pattern-work flight lives at one airport, so its published elevation grounds AGL fine; a cross-country
trip passes over constantly changing ground, so AGL needs the DEM height under EACH fix. This module:
resample the track every _STEP_M meters of flown ground distance, fetch each sample's ground elevation
(Copernicus DEM GLO-30 via the Open-Meteo elevation API), and cache everything as <run_dir>/terrain.json
— ONE network round-trip per run; every later analysis is offline. Each fix then carries its own ground
height (linear interpolation between samples in time) and AGL = alt − that, floored at 0.

Offline with no cached terrain.json: honest absence — the caller falls back to the airport elevation from
field.json (single-field flights stay correct) or omits AGL entirely.
"""

import json
import math
import os
import time
import urllib.error
import urllib.request

from .jsonio import write_json

_STEP_M = 304.8  # resample spacing along the flown path (~1000 ft — few enough coordinates that the
                 # free-tier quota can never be burst, even for a long cross-country)
_BATCH = 100     # coordinates per API request (endpoint max is 100)
_PAUSE_S = 2.0   # between batches — stay under the free tier's rate limit
_M_TO_FT = 3.280839895013123
_API = "https://api.open-meteo.com/v1/elevation"


def load_terrain(run_dir):
    """Cached/user-provided terrain.json or None."""
    path = os.path.join(run_dir, "terrain.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8-sig") as fh:
        return json.load(fh)


def _dist_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = max(0.0, min(1.0, math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2))
    return 2 * r * math.asin(math.sqrt(a))


def _fetch_ft(lats, lons):
    """One batched elevation call (<= _BATCH coords) -> ft list, same order. 429 backs off and retries."""
    url = f"{_API}?latitude={','.join(str(v) for v in lats)}&longitude={','.join(str(v) for v in lons)}"
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                meters = json.load(resp)["elevation"]
            return [round(float(m) * _M_TO_FT, 1) for m in meters]
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == 2:
                raise
            time.sleep(3.0 * (attempt + 1))  # rate limited — back off, then try once more


def ensure_terrain(run_dir, points):
    """Cached terrain.json when present; else fetch along the path (cached afterwards).

    `points` must be sorted by t and carry lat/lon. Returns the sample list [{t,lat,lon,ft}, ...] or None
    (offline / unreachable — honest absence, never a guess)."""
    cached = load_terrain(run_dir)
    if cached:
        return cached.get("samples") or None

    picks, acc = [0], 0.0
    for i in range(1, len(points)):
        acc += _dist_m(float(points[i - 1]["lat"]), float(points[i - 1]["lon"]),
                       float(points[i]["lat"]), float(points[i]["lon"]))
        if acc >= _STEP_M:
            picks.append(i)
            acc = 0.0

    try:
        ft = []
        for k in range(0, len(picks), _BATCH):
            if k:
                time.sleep(_PAUSE_S)  # pace between batches — bursting is what earns a 429
            chunk = picks[k:k + _BATCH]
            ft += _fetch_ft([float(points[i]["lat"]) for i in chunk], [float(points[i]["lon"]) for i in chunk])
    except Exception as e:  # dataset unreachable — caller falls back to the airport elevation
        print(f"[terrain] online lookup failed ({e}) — no terrain profile; AGL falls back to field elevation")
        return None

    samples = [{"t": points[i]["t"], "lat": points[i]["lat"], "lon": points[i]["lon"], "ft": f}
               for i, f in zip(picks, ft)]
    write_json(os.path.join(run_dir, "terrain.json"), {
        "source": "Copernicus DEM GLO-30 via api.open-meteo.com (metres converted to ft)",
        "step_m": _STEP_M,
        "samples": samples,
    })
    print(f"[terrain] {len(samples)} ground-height samples along the flown path (~{_STEP_M:.0f} m apart) -> terrain.json")
    return samples


def ground_at(samples, t):
    """Ground height (ft MSL) at time t: linear interpolation between bracketing samples, clamped at ends."""
    if not samples:
        return None
    if t <= float(samples[0]["t"]):
        return float(samples[0]["ft"])
    if t >= float(samples[-1]["t"]):
        return float(samples[-1]["ft"])
    lo, hi = 0, len(samples) - 1
    while hi - lo > 1:  # binary search for the bracketing pair (samples are time-sorted)
        m = (lo + hi) // 2
        if float(samples[m]["t"]) <= t:
            lo = m
        else:
            hi = m
    t0, f0 = float(samples[lo]["t"]), float(samples[lo]["ft"])
    t1, f1 = float(samples[hi]["t"]), float(samples[hi]["ft"])
    if t1 == t0:
        return f0
    return round(f0 + (f1 - f0) * (float(t) - t0) / (t1 - t0), 1)
