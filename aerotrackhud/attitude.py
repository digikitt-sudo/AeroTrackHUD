"""Camera-IMU attitude — measured BANK/PITCH/G from the .insv's own chip, gated on physical evidence.

The Insta360's IMU is rigidly mounted to the airframe, so its chip frame differs from the body frame by ONE
constant rotation, and its raw counts by constant scales and sign conventions nothing in the file labels. All
of it is FITTED against the track log — same evidence-first philosophy as gps.py:

  * At-rest anchor: fixes whose own speed says stopped (<1 kt) pin the chip's reading of vertical (median unit
    accel vector = m_vec, its magnitude median = counts per 1.0 G). The gyro's bias is the at-rest gyro median.
  * Axis polarity + turn-rate gate: a RIGHT turn rotates about TRUE down under the gyro's right-hand rule, so
    corr((gyro-bias)·m_vec, track turn rate) must be strongly nonzero — and its SIGN resolves what the accel's
    hidden sign convention secretly is (accel reads +specific-force along up  <=>  m_vec IS body-up <=> that
    correlation is negative). su picks the call; u_body = su·m_vec is physical body-up and b = su·a always
    reads +|a| along u_body at rest. Below the gate nothing here counts as a measurement and NOTHING ships.
  * Forward azimuth: one horizontal angle about u_body remains unknown; it is scanned in 5° steps to maximize
    corr(measured pitch, the run's existing pitch reference — measured bank/pitch or track-derived flight-path
    angle, whichever keys this run's fixes carry). The fit against turn rate (signed least squares through the
    origin) yields a signed turn-rate estimate in the SAME positive-right convention gps.channels derives in.

WHY BANK IS NOT FITTED FROM THE ACCEL: in a coordinated turn ALL non-gravitational force is lift along
body-up (L/m = g/cos φ), so the specific-force vector NEVER tilts with bank — an accelerometer physically
cannot see bank as tilt. Bank therefore comes from what IS measured, by physics: atan(ω·v/g) with ω the
fitted signed turn rate and v the logged ground speed. (Verified on real data: accel's lateral axis shows
no correlation with the calibrated portable log's bank at all — exactly what that physics predicts.)

WHY A SEPARATE SERIES, NOT PER-FIX FIELDS: camera readings are glued to FOOTAGE content (the chip rode in
the aircraft that filmed it); fixes slide along the timeline as the pilot fine-tunes the clock. Merging one
into the other would silently slide measured attitude with the wrong axis. So the output is its own series on
the CONTENT-time axis (both mirrors read it at the playhead), surface samples read exactly 0°/0°/+1.0 G,
readings beyond the plausibility guards blank to None, and every fit / gate / omission is disclosed."""

import bisect
import math
import statistics

import numpy as np

_MIN_R = 0.6     # Pearson gate for BOTH fits — below it nothing here counts as a measurement
_SMOOTH_S = 1.0  # centered moving-average width (s): the chip's readings are dominated by airframe
                 # vibration while the attitude signal is slow, and WITHOUT this smoothing real gates fail
                 # (r=-0.38 vs -0.69 on the same recording)
_CAM_HZ = 10.0   # stored series rate (matches the burn canvas fps; far past the signal bandwidth anyway)

# Same physical plausibility guards gps.channels applies to any measured attitude (a GA airframe banks up
# to ~75° in practice work and never pitches past ±45°; beyond that is not an attitude measurement).
_BANK_MAX_DEG = 75.0
_PITCH_MAX_DEG = 45.0

_KT_TO_MS = 0.514444
_G0_MS2 = 9.80665


def _turn_rate(pts):
    """(deg/s per point, positive RIGHT) wrap-safe centered bearing-rate over ±2 fixes — the same estimator
    gps.channels uses internally for its derived glyph channels; recomputed here so this module is self-
    contained and never depends on which channel keys that run happened to carry."""
    out = []
    for i in range(len(pts)):
        j0, j1 = max(0, i - 2), min(len(pts) - 1, i + 2)
        b0, b1 = pts[j0].get("course_deg"), pts[j1].get("course_deg")
        dt = float(pts[j1]["t"]) - float(pts[j0]["t"])
        if b0 is None or b1 is None or dt <= 0.0:
            out.append(0.0)
            continue
        out.append(((b1 - b0 + 180.0) % 360.0 - 180.0) / dt)
    return out


def _smooth(ts, vals, win):
    """Centered moving average of vals (the cached IMU series on the ts axis), evaluated at every ts —
    vibration-killing low-pass; cumsum trick keeps it O(n log n)."""
    cs = np.concatenate(([0.0], np.cumsum(vals)))
    half = win / 2.0
    lo = np.searchsorted(ts, ts - half)
    hi = np.searchsorted(ts, ts + half)
    return (cs[hi] - cs[lo]) / np.maximum(hi - lo, 1)


def derive(samples, pts):
    """samples: [(t_content, ax, ay, az, gx, gy, gz)] RAW counts already placed on the content-time axis.
    pts: aligned fixes — needs t, course_deg, gs_kt, surf, and a pitch reference under either key style.

    Returns ({"samples": [[t, bank_deg, pitch_deg, g] ...], "meta": {...}}) or
    (None, {"omitted": reason}) when a gate fails."""
    if not samples:
        return None, {"omitted": "no camera IMU samples on the footage timeline"}

    ts = np.array([float(s[0]) for s in samples])
    acc_raw = np.array([[s[1], s[2], s[3]] for s in samples], dtype=np.float64)  # (n,3) raw counts
    gyr_raw = np.array([[s[4], s[5], s[6]] for s in samples], dtype=np.float64)

    def nearest(t):
        return max(0, min(len(ts) - 1, int(bisect.bisect_left(ts, t))))

    # --- at-rest anchor: fixes whose own derived speed says stopped (same <1 kt threshold gps uses). ----
    rest_idx = [nearest(float(p["t"])) for p in pts
                if p.get("gs_kt") is not None and float(p["gs_kt"]) < 1.0]
    if not rest_idx:
        return None, {"omitted": "no stationary fixes to anchor the camera IMU (never moved?)"}

    acc_rest = np.array([acc_raw[i] for i in rest_idx])
    gyr_rest = np.array([gyr_raw[i] for i in rest_idx])
    mag_rest = np.linalg.norm(acc_rest, axis=1)
    g0 = float(statistics.median(mag_rest))                                # counts per 1.0 G
    m_vec = [statistics.median(acc_rest[:, k] / mag_rest) for k in range(3)]  # median UNIT accel vector
    nrm = math.sqrt(sum(v * v for v in m_vec))
    if not (0.9 < nrm < 1.1):  # rest readings must agree on ONE direction, else there is no anchor
        return None, {"omitted": "at-rest accel direction is not a plausible gravity vector"}
    m_vec = np.array([v / nrm for v in m_vec])
    bias = [statistics.median(gyr_rest[:, k]) for k in range(3)]

    # --- low-pass (vibration dominates the raw stream), then gate 1: gyro about the fitted axis must track -
    a_lp = np.column_stack([_smooth(ts, acc_raw[:, k], _SMOOTH_S) for k in range(3)])
    g_lp = np.column_stack([_smooth(ts, gyr_raw[:, k] - bias[k], _SMOOTH_S) for k in range(3)])

    pt_t = np.array([float(p["t"]) for p in pts])
    rt = np.array([math.radians(r) for r in _turn_rate(pts)])              # rad/s, positive RIGHT
    cu_fix = np.interp(pt_t, ts, g_lp @ m_vec)                              # chip-vertical-ish rate at fix times
    if cu_fix.std() <= 1e-9 or rt.std() <= 1e-9:
        return None, {"omitted": "camera gyro carries no turn-rate signal to calibrate against"}
    r_gate = float(np.corrcoef(cu_fix, rt)[0, 1])
    if not math.isfinite(r_gate) or abs(r_gate) < _MIN_R:
        return None, {"omitted": f"camera gyro turn-rate correlation r={r_gate:.2f} below gate {_MIN_R}"}

    # Polarity resolved by the gyro (its right-hand rule is unambiguous): a RIGHT turn rotates about TRUE down,
    # so if gyro·m_vec anti-correlates with right-turn rate, m_vec IS body-up and the accel reads +specific-force
    # along up; if it correlates, the accel's hidden convention is flipped and body-up = -m_vec. su picks that
    # call, and b = su·a then always reads +|a| along u_body at rest — whatever the chip's sign convention was.
    su = 1.0 if r_gate < 0 else -1.0
    u_body = su * m_vec                                                    # physical body-up in chip coords
    b = su * a_lp                                                          # specific force signal, counts
    cu_up = g_lp @ u_body                                                  # rate about body-up (counts)
    cu_up_fix = np.interp(pt_t, ts, cu_up)
    k_gyro = float(np.dot(rt, cu_up_fix) / np.dot(cu_up_fix, cu_up_fix))   # signed rad/s per count

    # --- forward azimuth: scan it so measured pitch tracks the run's existing pitch reference -------------
    pa_ref = np.array([float(p.get("pitch_deg") if p.get("pitch_deg") is not None
                               else (p.get("path_angle_deg") or 0.0)) for p in pts])
    tmp = [1.0, 0.0, 0.0] if abs(u_body[0]) < 0.9 else [0.0, 1.0, 0.0]
    p0 = np.cross(u_body, tmp)
    p0 = p0 / np.linalg.norm(p0)
    q0 = np.cross(u_body, p0)                                              # (u_body, p0, q0) orthonormal

    def pitch_of(phi0):
        f = p0 * math.cos(phi0) + q0 * math.sin(phi0)                      # body-forward in chip coords
        return np.degrees(np.arctan2(-(b @ f), b @ u_body))

    best_phi, best_r = None, 0.0
    for k in range(72):                                                    # 5° scan over the unknown azimuth
        ptc_fix = np.interp(pt_t, ts, pitch_of(math.radians(k * 5.0)))
        r_p = float(np.corrcoef(ptc_fix, pa_ref)[0, 1])
        if not math.isfinite(r_p):   # a degenerate (constant) tilt channel is no candidate at all
            continue
        if best_phi is None or r_p > best_r:
            best_phi, best_r = math.radians(k * 5.0), r_p
    if best_phi is None:
        return None, {"omitted": "camera accel carried no pitch-like signal to fit against"}
    if best_r < _MIN_R:
        return None, {"omitted": f"measured-pitch correlation r={best_r:.2f} below gate {_MIN_R}"}

    # --- assemble the stored series on a uniform content-time grid ----------------------------------------
    fwd = p0 * math.cos(best_phi) + q0 * math.sin(best_phi)                # body-forward in chip coords
    pitch_all = np.degrees(np.arctan2(-(b @ fwd), b @ u_body))             # nose-up positive (scan pinned sign)
    bank_all = np.degrees(np.arctan((k_gyro * cu_up) *
                                    np.interp(ts, pt_t, [float(p.get("gs_kt") or 0.0) for p in pts])
                                    * _KT_TO_MS / _G0_MS2))                # coordinated-turn physics, deg
    g_all = np.linalg.norm(b, axis=1) / g0

    grid = np.arange(math.ceil(ts[0]), math.floor(ts[-1]) + 1.0 / _CAM_HZ, 1.0 / _CAM_HZ)
    gi = np.searchsorted(ts, grid).clip(0, len(ts) - 1)
    si = np.array([max(0, min(len(pts) - 1, int(bisect.bisect_left(pt_t, g)))) for g in grid])

    out = []
    for g, i, s_flag in zip(grid, gi, si):
        if bool(pts[s_flag].get("surf")):  # on the surface = level on the ground, same rule as gps.channels
            out.append([round(float(g), 3), 0.0, 0.0, 1.0])
            continue
        b_v, p_v, gl = float(bank_all[i]), float(pitch_all[i]), float(g_all[i])
        out.append([round(float(g), 3),
                    round(b_v, 1) if abs(b_v) <= _BANK_MAX_DEG else None,
                    round(p_v, 1) if abs(p_v) <= _PITCH_MAX_DEG else None,
                    round(gl, 2) if abs(gl - 1.0) <= 3.0 else None])

    meta = {
        "basis": ("camera IMU rigidly mounted to the airframe: chip-vertical fitted from the at-rest accel "
                  "median, its polarity resolved by which way makes the gyro track turn rate (gate r>=0.6); "
                  f"forward azimuth scanned in 5° steps against this run's pitch reference (gate r>=0.6); bank "
                  "is atan(fitted signed turn-rate x speed / g) — accel cannot see coordinated-turn bank as tilt; "
                  f"signals low-passed {_SMOOTH_S:g}s and held on the CONTENT-time axis at {_CAM_HZ:g} Hz; "
                  "surface samples forced exactly 0/0/+1"),
        "up_axis": [round(float(v), 4) for v in u_body],
        "forward_azimuth_deg": round(math.degrees(best_phi), 1),
        "turn_rate_per_count_signed": k_gyro,
        "gate_r_turn_rate": round(r_gate, 3),
        "gate_r_pitch": round(best_r, 3),
        "counts_per_g": round(g0, 1),
    }
    return {"samples": out, "meta": meta}, None
