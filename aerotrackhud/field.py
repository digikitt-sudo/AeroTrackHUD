"""Real airfield data — the HUD draws the ACTUAL airport, never a guess from GPS.

The pilot can drop their own <run_dir>/field.json (preferred: they know their field); otherwise we
look up the nearest airport to the track's centroid in the OurAirports dataset (static mirror CSVs)
and CACHE the result as <run_dir>/field.json, so later analysis is reproducible offline. Runway
geometry is real threshold coordinates; bearings are TRUE (disclosed everywhere it is drawn).

Schema written:
  {"source": ..., "basis": ..., "airport": {ident,name,municipality,elev_ft},
   "runways": [{le_ident,he_ident,le_lat,le_lon,he_lat,he_lon,length_ft,width_ft}]}
"""

import csv
import io
import json
import math
import os
import urllib.request
from datetime import datetime, timezone

from .jsonio import write_json

_MIRROR = "https://davidmegginson.github.io/ourairports-data"
_MAX_DIST_NM = 8.0


def load_field(run_dir):
    """Cached/user-provided field.json or None."""
    path = os.path.join(run_dir, "field.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8-sig") as fh:
        return json.load(fh)


def _haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    # Clamp into [0,1]: the dataset carries a few rows with impossible coordinates.
    a = max(0.0, min(1.0, math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2))
    return 2 * r * math.asin(math.sqrt(a))


def _fetch_csv(name):
    with urllib.request.urlopen(f"{_MIRROR}/{name}.csv", timeout=90) as resp:
        return list(csv.DictReader(io.StringIO(resp.read().decode("utf-8-sig", errors="replace"))))


def _lookup(lat0, lon0):
    """Nearest airport to (lat0, lon0) within the radius + its open runways -> field doc."""
    best, best_d = None, float("inf")
    for r in _fetch_csv("airports"):
        try:
            la, lo = float(r["latitude_deg"]), float(r["longitude_deg"])
        except (ValueError, KeyError):
            continue
        d = _haversine_m(lat0, lon0, la, lo) / 1852.0  # nm
        if d < best_d:
            best, best_d = r, d
    if not best or best_d > _MAX_DIST_NM:
        return None
    ident = best["ident"]
    runways = []
    for r in _fetch_csv("runways"):
        if r.get("airport_ident") != ident or (r.get("closed") or "0").strip() == "1":
            continue
        try:
            runways.append({
                "le_ident": r["le_ident"].strip(),
                "he_ident": r["he_ident"].strip(),
                "le_lat": float(r["le_latitude_deg"]), "le_lon": float(r["le_longitude_deg"]),
                "he_lat": float(r["he_latitude_deg"]), "he_lon": float(r["he_longitude_deg"]),
                "length_ft": float(r["length_ft"]) if r.get("length_ft") else None,
                "width_ft": float(r["width_ft"]) if r.get("width_ft") else None,
            })
        except (ValueError, KeyError):
            continue  # runway without usable thresholds: honestly omitted
    return {
        "source": f"OurAirports dataset via {_MIRROR}",
        "basis": f"nearest airport within {_MAX_DIST_NM:g} nm of the track centroid; bearings TRUE",
        "queried_at_utc": datetime.now(timezone.utc).isoformat(),
        "airport": {
            "ident": ident,
            "name": best.get("name", ""),
            "municipality": best.get("municipality", ""),
            "elev_ft": float(best["elevation_ft"]) if best.get("elevation_ft") else None,
        },
        "runways": runways,
    }


def ensure_field(run_dir, points):
    """Cached field.json when present; else online lookup (cached afterwards). None = no runway data."""
    cached = load_field(run_dir)
    if cached:
        return cached
    lats = [float(p["lat"]) for p in points]
    lons = [float(p["lon"]) for p in points]
    try:
        doc = _lookup(sum(lats) / len(lats), sum(lons) / len(lons))
    except Exception as e:  # offline / dataset unreachable — honest absence, never a guess
        print(f"[field] online lookup failed ({e}) — runway schematic unavailable")
        return None
    if not doc:
        print("[field] no airport found near the track — runway schematic unavailable")
        return None
    write_json(os.path.join(run_dir, "field.json"), doc)
    return doc
