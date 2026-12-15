"""Insta360 raw masters (.insv) -> telemetry on the footage timeline (the .insv side of a run).

A run's folder can hold BOTH the Insta360-app mp4 exports (what full.mp4 plays — the linear view) AND the
RAW dual-fisheye .insv master of that SAME recording. They are frame-locked: content at main-local m shows
the identical scene as raw-local p = m + K, one small constant K per segment pair (measured below; ~0 in
practice because both cover the whole capture and split it at the same points — their creation_time stamps
can even disagree by minutes without any content actually shifting). Alignment is measured footage<->footage,
never believed from metadata.

Two things come off a raw master, both consumed on the stitched global axis:
  * IMU (insv.py) -> attitude.derive fits MEASURED bank/pitch/g (replacing the track-derived channels).
  * dual fisheye video -> virtcam renders the pilot-steered perspective view.

Placement is belief-independent by construction: a raw sample at local p in segment j sits at global
g = off_j + p - K_j, where off_j is that raw's PAIRED main segment's timeline_offset (raws pair with mains
by clip order). GPS fixes slide as the pilot fine-tunes the clock; camera readings stay glued to footage —
they coincide exactly when the applied offset equals the true one, which is the whole point of tuning.

Raw IMU arrives at ~1 kHz; what is CACHED (and everything downstream) is a 10 Hz block-mean — far past the
attitude signal's bandwidth and small enough for JSON. Personal data stops at insv.py: serial + internal
paths are never parsed out of the trailer."""

import json
import os

from .jsonio import write_json
from .insv import read_trailer, decode_imu, parse_calibration, is_insv, parse_extra_metadata
from .gps import _motion_series  # same motion-energy estimator the GPS auto-align uses (footage side)

_K_WIN_S = 300.0   # seconds of each file decoded to measure K (both sides overlap fully when they pair)
_K_SEARCH_S = 60.0  # lag search span; beyond it a "pair" is not this recording and the gate must fail
_MIN_R_SYNC = 0.3  # footage<->footage pairing gate — below it the raw is NOT placed on the timeline
_IMU_HZ = 10.0     # cached/downsampled IMU rate (block-mean)


def _downsample(imu: list, hz: float = _IMU_HZ) -> list:
    """[(boot_us, ax..gz)] at ~1 kHz -> [[local_s, ax..gz]] block-averaged at hz. Boot-relative timestamps
    become local seconds against the same axis the video frames start on."""
    if not imu:
        return []
    t0 = float(imu[0][0])
    ts = [(float(s[0]) - t0) / 1e6 for s in imu]
    n = len(imu)
    w = max(1, int(round((n / max(ts[-1], 1e-9)) / hz)))   # samples per output block (stream is ~1 kHz)
    out, k = [], 0
    while k < n:
        j = min(n, k + w)
        cnt = float(j - k)
        row = [round(sum(ts[k:j]) / cnt, 4)]
        row += [round(sum(float(imu[m][c]) for m in range(k, j)) / cnt, 2) for c in range(1, 7)]
        out.append(row)
        k = j
    return out


def measure_k(main_src: dict, raw_path: str) -> tuple:
    """Cross-correlate a raw master's lens-A motion energy against its PAIRED main segment's energy (both in
    their OWN local time over the first _K_WIN_S seconds) to find K: content at main-local m appears in the
    raw at p = m + K. A wrong pairing shows no peak and the gate fails honestly.

    Returns (k_s or None, r, scored_s)."""
    me = _motion_series(main_src["source"], int(main_src["width"]), int(main_src["height"]), max_s=_K_WIN_S)
    re_ = _motion_series(raw_path, 2880, 2880, max_s=_K_WIN_S)  # lens A stream (v:0); square fisheye
    if len(me) < 60 or len(re_) < 60:
        return None, 0.0, 0.0
    import numpy as np
    mt_a = np.array([x[0] for x in me]); mv_a = np.array([x[1] for x in me])
    rt_a = np.array([x[0] for x in re_]); rv_a = np.array([x[1] for x in re_])

    def score(K):
        # content at main-local m sits in raw at p = m + K -> sample raw energy at (m + K)
        rv_at = np.interp(mt_a + K, rt_a, rv_a)
        if mv_a.std() <= 1e-9 or rv_at.std() <= 1e-9:
            return -2.0, 0
        m = ~np.isnan(rv_at)
        if m.sum() < 60:
            return -2.0, int(m.sum())
        return float(np.corrcoef(mv_a[m], rv_at[m])[0, 1]), int(m.sum())

    def search(lo, hi, step):
        best = (-2.0, 0.0, 0)
        s = lo
        while s <= hi + 1e-9:
            r, n = score(s)
            if r > best[0]:
                best = (r, s, n)
            s += step
        return best

    r, K, n = search(-_K_SEARCH_S, _K_SEARCH_S, 5.0)
    r, K, n = search(K - 5, K + 5, 0.25)
    if r < _MIN_R_SYNC:
        return None, round(r, 3), n
    return round(float(K), 3), round(r, 3), n


def ensure_telemetry(run_dir: str, manifest: dict) -> list:
    """Idempotently parse every raw (.insv) source's trailer once into <run>/imu/<basename>.json (IMU cached
    at _IMU_HZ on its LOCAL axis + the measured pairing offset K) and return the placed samples on the global
    axis. Each raw pairs with the main segment of the SAME clip order; re-runs never re-decode."""
    sources = manifest.get("sources", [])
    mains = [s for s in sources if not is_insv(s["source"])]
    raws = [s for s in sources if is_insv(s["source"])]
    if not raws:
        return []

    imu_dir = os.path.join(run_dir, "imu")
    out = []
    for i, rs in enumerate(raws):
        base = os.path.basename(rs["source"])
        cache = os.path.join(imu_dir, base + ".json")
        paired = mains[i] if i < len(mains) else None  # raw j pairs with main j (same clip order)
        if not os.path.exists(cache):
            tr = read_trailer(rs["source"])
            recs = tr["records"]
            meta = parse_extra_metadata(recs[1]) if 1 in recs else {"model": None, "firmware": None, "cal_strings": []}
            imu = _downsample(decode_imu(recs[3])) if 3 in recs else []
            cal = [parse_calibration(s) for s in meta["cal_strings"]]
            k_s, r_k, n_k = (measure_k(paired, rs["source"]) if paired else (None, 0.0, 0.0))
            os.makedirs(imu_dir, exist_ok=True)
            write_json(cache, {"model": meta["model"], "firmware": meta["firmware"],
                               "calibration": cal, "imu": imu,
                               "k_s": k_s, "gate_r_sync": r_k, "scored_s": n_k})
        with open(cache, encoding="utf-8") as fh:
            doc = json.load(fh)
        if doc.get("k_s") is None:
            out.append({"source": rs["source"], "placed": False,
                        "reason": f"footage<->footage sync gate failed (r={doc.get('gate_r_sync')})"})
            continue
        off_j = float(paired["timeline_offset"])
        K = float(doc["k_s"])
        placed = [[round(off_j + s[0] - K, 3), *s[1:]] for s in doc["imu"]]
        out.append({"source": rs["source"], "placed": True, "samples": placed,
                    "calibration": doc.get("calibration", []), "gate_r_sync": doc.get("gate_r_sync"),
                    "main_offset": off_j, "main_duration": float(paired["duration"]), "k_s": K,
                    "width": int(rs["width"]), "height": int(rs["height"])})
    return out
