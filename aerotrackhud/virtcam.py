"""Virtual perspective camera rendered out of the RAW dual-fisheye master (the .insv side of a run).

The raw master carries two ~182° fisheye tracks. The virtual camera is ONE pinhole view — it ORIENTS by
pilot steering, and its zoom/shape are pilot-selectable too — with MILD barrel distortion so it reads like
a real fixed-angle action cam:

    pinhole:   theta = atan(r)                       (r = normalized radius in the view plane)
    barrel:    rd  = r(1 + K2 r^2),  K2 = -0.06       (inverse solved by BISECTION on the monotone branch —
                                                       fixed-point iteration diverges near saturation)

Fisheye radial model CONFIRMED equidistant (rs = f_dec * theta): a landmark visible in BOTH lenses sums to
168.5 deg of off-axis angle under this model vs 141 deg for orthographic — equidistant wins. The per-lens
radial scale comes straight from the parsed calibration: f_dec = (frame/2) / radians(half_fov_deg).

MOUNT MODEL: the .insv carries lens INTRINSICS only — every calibration string in the trailer was dumped,
and the "mount_block" candidates read nearly identical for BOTH lenses (they are duplicated chip-IMU bias
records; a shared rotation cannot produce non-collinear axes, and the landmark pair summed to 168.5°, not
180°). So real per-lens orientation is NOT in the file: it is MEASURED from the footage by calibrate_mount()
— both fisheye views are unwrapped into polar (angle x azimuth) tables where a near-opposed mount is just a
TRANSLATION, and one global normalized-cosine correspondence over the overlap region pins lens B down —
and stored per run.
Until calibrated, the idealized back-to-back guess stands (and overlap content near the seam will double —
the pilot calibrates to fix it). GAUGE: body frame := lens A's real image frame — F̂ = axis_A, D̂ = down_A;
lens A's basis is therefore exactly (F̂, R̂, D̂) = ((1,0,0),(0,1,0),(0,0,1)) and calibration solves lens B
relative to it. The view direction is BODY-fixed like a real mounted camera: when the aircraft banks, the
PiP horizon banks. That is why virtcam needs no attitude channels at all — the footage content already moves
with attitude.

Everything downstream (burn + browser) consumes ONE precomputed gather map per run (source_lut): every pixel
of the perspective canvas -> bilinear weights into the hstacked dual-fisheye decode frame, lens selected per
pixel by which hemisphere contains the ray. The browser mirrors this exact math in a fragment shader over two
<video> textures; both surfaces composite the result as a picture-frame PiP (drop shadow) at top-right.

The raw .insv itself is not playable in a browser, so each master is also stream-copied into per-lens mp4s
(ensure_lens_streams) — same frames, same codec, no re-encode; the live preview plays those.
"""

import math
import os
import subprocess

import numpy as np

# ---- virtual camera defaults (pilot can steer/zoom/reshape live; these are the design defaults) -----------
FOV_DEG = 60.0   # pinhole vertical FOV at zoom x1 (edge-center of the square canvas)
K2 = -0.06       # mild barrel on the virtual camera; saturation radius sqrt(-1/(3*K2)) still covers the
                 # default canvas diagonal (a stiffer k2 smeared garbage rings across the corners in testing)
_BISECT_ITERS = 48

# ---- PiP placement + "picture frame" styling, DESIGN space (must match the web mirror exactly) -------------
IMG = 384.0      # perspective view HEIGHT in design px (< 1920/3 — strictly less than a third of the screen);
                 # width = IMG * aspect so the right edge always lands on the frame margin
PAD = 6.0        # transparent padding inside the canvas around image + shadow
DX, DY = 8.0, 10.0   # drop-shadow offset (down-right), like a framed picture hanging on the wall
RAD = 8.0        # rounded corner radius (image AND shadow)
MARGIN_R = 42.0  # design-px right margin: image right edge lands here
TOP = 134.0      # canvas top: below the full-width card band (band ends at design y=110, gap 24)


def img_w(aspect: float) -> float:
    return IMG * aspect


def canvas_w(aspect: float) -> float:
    return img_w(aspect) + DX + 2 * PAD


def canvas_h() -> float:
    return IMG + DY + 2 * PAD


def left(aspect: float) -> float:
    """Canvas left so the IMAGE's right edge lands on the frame margin."""
    return 1920.0 - MARGIN_R - (PAD + img_w(aspect))


# Default (uncalibrated) lens bases in body coordinates — stream 0 forward, stream 1 aft, both upright.
DEFAULT_BASES = [
    {"axis": [1.0, 0.0, 0.0], "right": [0.0, 1.0, 0.0], "down": [0.0, 0.0, 1.0]},   # forward lens (gauge)
    {"axis": [-1.0, 0.0, 0.0], "right": [0.0, -1.0, 0.0], "down": [0.0, 0.0, 1.0]},  # aft lens
]


def view_basis(yaw_deg: float, pitch_deg: float):
    """Unit axes of the virtual camera in body coordinates for a look direction yaw deg RIGHT of the nose /
    pitch deg UP (drag steering uses exactly these). right_v = cross(axis, up_v): at yaw=pitch=0 that is
    body-right; looking straight right it is body-AFT — what an observer turned right actually sees right."""
    y, p = math.radians(yaw_deg), math.radians(pitch_deg)
    cy, sy, cp, sp = math.cos(y), math.sin(y), math.cos(p), math.sin(p)
    axis = (cp * cy, cp * sy, -sp)                       # look direction (up = -D)
    up_v = (-sp * cy, -sp * sy, -cp)                     # screen-up (perpendicular to axis by construction)
    right_v = (axis[1] * up_v[2] - axis[2] * up_v[1],    # cross(axis, up_v): at yaw=pitch=0 -> body-right
               axis[2] * up_v[0] - axis[0] * up_v[2],
               axis[0] * up_v[1] - axis[1] * up_v[0])
    down_v = tuple(-x for x in up_v)
    return axis, right_v, down_v


def undistort(rd):
    """Solve rd = r(1 + K2 r^2) for r by bisection on [0, r_sat] (monotone there). Identical iteration
    count and clamp in the browser shader so both surfaces agree to float noise."""
    r_sat = math.sqrt(-1.0 / (3.0 * K2))
    rd = np.clip(rd, 0.0, None)          # beyond saturation -> clamp (smeared rim, honest)
    lo = np.zeros_like(rd)
    hi = np.full_like(rd, r_sat)
    for _ in range(_BISECT_ITERS):
        mid = 0.5 * (lo + hi)
        too_low = mid * (1.0 + K2 * mid * mid) < rd
        lo = np.where(too_low, mid, lo)
        hi = np.where(too_low, hi, mid)
    return 0.5 * (lo + hi)


def source_lut(lenses: list, src_w: int, src_h: int, yaw_deg: float, pitch_deg: float,
               zoom: float, aspect: float, n_h: int) -> dict:
    """Precomputed gather map for the WHOLE run: every pixel of the perspective canvas (n_h rows x
    round(n_h*aspect) cols) -> bilinear weights (integer corners + fractions) into the hstacked decode frame
    [lens0 | lens1]. Resolution-independent by construction: qx/qy are normalized pinhole coords built from
    tan(FOV/2)/zoom per axis, and pixel centers sample at (i+0.5)/n on both surfaces. Lens bases come from
    the doc (idealized until calibrate_mount measures the real ones); lens selection is by hemisphere of
    lens 0's axis."""
    axis_v, right_v, down_v = view_basis(yaw_deg, pitch_deg)
    t_y = math.tan(math.radians(FOV_DEG / 2.0)) / zoom          # vertical half-extent in pinhole units
    t_x = t_y * aspect                                          # same focal -> wider canvas sees proportionally more
    n_w = round(n_h * aspect)
    uu, vv = np.meshgrid(np.arange(n_w, dtype=np.float64), np.arange(n_h, dtype=np.float64))
    qx = ((uu + 0.5) / n_w - 0.5) * 2.0 * t_x   # normalized pinhole coords (pixel-center convention BOTH sides)
    qy = ((vv + 0.5) / n_h - 0.5) * 2.0 * t_y
    r = undistort(np.hypot(qx, qy))
    theta_v = np.arctan(r)                  # angle off the view axis (pinhole: r = tan(theta))
    phi = np.arctan2(qy, qx)
    sin_t, cos_t = np.sin(theta_v), np.cos(theta_v)
    d = [axis_v[i] * cos_t + (right_v[i] * np.cos(phi) + down_v[i] * np.sin(phi)) * sin_t for i in range(3)]

    cx, cy = (src_w - 1) / 2.0, (src_h - 1) / 2.0
    xs, ys = None, None
    mask_a = None
    for i, b in enumerate(lenses):
        a, m, dn = b["axis"], b["right"], b["down"]
        c = d[0] * a[0] + d[1] * a[1] + d[2] * a[2]
        if i == 0:
            mask_a = c > 0.0                 # ray in the forward lens's hemisphere -> stream 0 supplies it
        theta_f = np.arccos(np.clip(c, -1.0, 1.0))          # equidistant off-axis angle
        du = d[0] * m[0] + d[1] * m[1] + d[2] * m[2]        # ray components along the lens image axes
        dv = d[0] * dn[0] + d[1] * dn[1] + d[2] * dn[2]
        rho = np.hypot(du, dv)
        f_dec = (src_w / 2.0) / math.radians(float(b["half_fov_deg"]))
        scale = f_dec * theta_f / np.maximum(rho, 1e-9)     # rs/rho; rho->0 pulls the offset to 0 anyway
        px, py = cx + du * scale, cy + dv * scale
        if i == 0:
            xs_a, ys_a = px, py
        else:
            xs = np.where(mask_a, xs_a, px + src_w)          # lens 1 lives in the RIGHT half of the hstack
            ys = np.where(mask_a, ys_a, py)
    x0 = np.clip(np.floor(xs).astype(np.int32), 0, 2 * src_w - 1)
    y0 = np.clip(np.floor(ys).astype(np.int32), 0, src_h - 1)
    return {
        "x0": x0, "y0": y0,
        "x1": np.clip(x0 + 1, 0, 2 * src_w - 1), "y1": np.clip(y0 + 1, 0, src_h - 1),
        "fx": (xs - np.floor(xs)).astype(np.float32)[..., None],
        "fy": (ys - np.floor(ys)).astype(np.float32)[..., None],
    }


def warp_frame(rgb_h: np.ndarray, lut: dict) -> np.ndarray:
    """Bilinear gather of one hstacked decode frame through the run's LUT — the exact math the browser
    fragment shader runs (manual 4-tap bilinear there too, so texel-center conventions agree)."""
    fx, fy = lut["fx"], lut["fy"]
    return (rgb_h[lut["y0"], lut["x0"]] * ((1 - fx) * (1 - fy))
            + rgb_h[lut["y0"], lut["x1"]] * (fx * (1 - fy))
            + rgb_h[lut["y1"], lut["x0"]] * ((1 - fx) * fy)
            + rgb_h[lut["y1"], lut["x1"]] * (fx * fy)).astype(np.uint8)


def decode_frame(insv_path: str, p: float, src_w: int, src_h: int) -> np.ndarray:
    """Decode ONE hstacked dual-fisheye frame at raw-local time p (frame-locked by construction)."""
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{p:.3f}", "-i", insv_path, "-frames:v", "1",
         "-filter_complex", "[0:v:0][0:v:1]hstack=inputs=2,format=rgb24[out]",
         "-map", "[out]", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        stdout=subprocess.PIPE, check=True)
    return np.frombuffer(proc.stdout, dtype=np.uint8).reshape((src_h, src_w * 2, 3))


def decode_frames(insv_path: str, p_lo: float, p_hi: float, fps: float, src_w: int, src_h: int):
    """Decode the raw master's LOCAL window [p_lo, p_hi] into hstacked (src_h, 2*src_w, 3) frames at fps —
    both lens tracks of one file in ONE process, so they are frame-locked by construction. Generator; ends
    honestly when the stream does."""
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-ss", f"{p_lo:.3f}", "-to", f"{p_hi:.3f}", "-i", insv_path,
         "-filter_complex", f"[0:v:0][0:v:1]hstack=inputs=2,fps={fps},format=rgb24[out]",
         "-map", "[out]", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        stdout=subprocess.PIPE)
    frame_bytes = src_w * 2 * src_h * 3
    try:
        while True:
            buf = proc.stdout.read(src_w * 2 * src_h * 3)
            if len(buf) < frame_bytes:
                return
            yield np.frombuffer(buf, dtype=np.uint8).reshape((src_h, src_w * 2, 3))
    finally:
        try:
            proc.stdout.close()
        except BrokenPipeError:
            pass
        proc.wait()


def ensure_lens_streams(insv_path: str, run_dir: str) -> list:
    """Stream-copy one .insv's two fisheye tracks into <run>/<basename>.l0.mp4 / .l1.mp4 (idempotent). The
    browser cannot demux .insv; these are what the live preview plays. Stream copy — no re-encode, same
    frames and codec as the master."""
    base = os.path.basename(insv_path)
    rels = []
    for j in (0, 1):
        rel = f"{base}.l{j}.mp4"
        out = os.path.join(run_dir, rel)
        if not os.path.exists(out):
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-i", insv_path, "-map", f"0:v:{j}", "-c", "copy", "-an", out],
                check=True)
        rels.append(rel)
    return rels

# ------------------------------------------------------------------ auto mount calibration -------------------
# THE PILOT'S FORMULATION, APPLIED: "overlap the pixels that are same content and stretch it out" — unwrap
# BOTH fisheye disks into polar (off-axis-angle x azimuth) tables. A direction at gauge spherical coords
# (theta_A, psi_A), with Delta := psi_A - C, sits on B's decoded image at (exact, machine-precision verified):
#
#     theta_B = arccos(cos tA cos tau + sin tA sin tau cos Delta)               [law of cosines]
#     q'      = degrees(atan2(y, x)),  x = sin tA sin Delta,  y = cos tA sin tau - sin tA cos tau cos Delta
#     psi_s   = q' - delta            (proper storage; right_B = canonical pair rolled by delta)
#     psi_s   = 90 - q' + delta      (mirrored storage — left-handed swapped pair; handled by reflecting
#                                     A's scattered table, which is exactly what that labeling means)
#
# So A's content SCATTERED into B's grid coordinates differs from B's own table by a pure circular shift —
# the score is one normalized cosine over the overlap region, computed as one correlation per candidate.
# No seed patches, no RANSAC over point pairs, no circular-wrap contamination: every cell samples its source
# pixel bilinearly exactly ONCE (weights baked into the unwrap), and content outside a lens's decoded disk
# reads black (0) — honest dilution, never a fake peak. The old patch/RANSAC machinery produced garbage on
# real footage; this produces one global measurement.
#
# Conventions: gauge = A's image frame (axis_A=(1,0,0), right_A=(0,1,0), down_A=(0,0,1)); azimuth psi in each
# lens's own frame measured from its "right" toward its "down"; the canonical roll-0 pair is r0 = unit at
# gauge azimuth C+90 and n0 = axis_B x r0. eps=-1 (proper) is what two same-convention upright cameras give:
# measuring azimuth around an axis that points ~opposite flips its sense, so the idealized back-to-back
# mount (DEFAULT_BASES) is eps=-1, C=90, tau=180, delta=0 — a PROPER rotation (diag(-1,-1,+1)); eps=+1
# covers one track stored mirrored relative to the other (a mirror is not a rotation: own hypothesis).

_DS = 4            # calibrate on a /4 box-average downscale (sub-degree accuracy is plenty; keeps unwraps cheap)
_TH_ROWS = 92      # unwrap rows: off-axis angle 0..91 deg at 1 deg — covers both decoded half-FOVs (~89/~91)
_PSI_COLS = 360    # unwrap columns: azimuth at 1 deg, circular (bilinear wraps honestly)
_MIN_SCORE = 0.45  # accept gate: NCC of the overlap region at the winning mount (chance sits near +-1/sqrt(n))


def _boxdec(img: np.ndarray) -> np.ndarray:
    """Average-decimate by _DS (true LPF resample; point-sampling fine detail would alias and decorrelate
    the two planes' downscaled fields from each other at exactly the positions that must match)."""
    hh, ww = img.shape[0] // _DS * _DS, img.shape[1] // _DS * _DS
    return img[:hh, :ww].reshape(hh // _DS, _DS, ww // _DS, _DS).mean(axis=(1, 3))


def _unwrap(img: np.ndarray, f: float, c: float) -> np.ndarray:
    """Polar resample of one decoded fisheye disk into a (_TH_ROWS, _PSI_COLS) table indexed by
    (off-axis angle deg, azimuth deg): cell (i,j) bilinearly samples img at pixel center position
    (c + f*rad(i)*cos(rad(j)), c + f*rad(i)*sin(rad(j))) — the equidistant forward model. Built exactly
    ONCE per lens, so the gather cost is paid twice total, never per candidate."""
    ii = np.arange(_TH_ROWS, dtype=np.float64)[:, None]      # off-axis angle deg (that lens's own convention)
    jj = np.radians(np.arange(_PSI_COLS, dtype=np.float64))[None, :]
    rad_px = f * np.radians(ii)                              # equidistant: radius px per cell row
    px = c + rad_px * np.cos(jj)
    py = c + rad_px * np.sin(jj)
    W, H = img.shape[1], img.shape[0]
    x0 = np.clip(np.floor(px).astype(np.int64), 0, W - 1)
    y0 = np.clip(np.floor(py).astype(np.int64), 0, H - 1)
    x1 = np.minimum(x0 + 1, W - 1)
    y1 = np.minimum(y0 + 1, H - 1)
    fx, fy = px - x0, py - y0                                # honest clamp at edges (black corners anyway)
    return ((1 - fx) * (1 - fy) * img[y0, x0] + fx * (1 - fy) * img[y0, x1]
            + (1 - fx) * fy * img[y1, x0] + fx * fy * img[y1, x1])

def calibrate_mount(rgb_h: np.ndarray, src_w: int, src_h: int, lenses: list) -> dict:
    """Measure lens B's real orientation relative to lens A from ONE hstacked dual-fisheye frame — fully
    automatic, no clicks. Both decoded disks are unwrapped into polar tables ONCE (exact equidistant forward
    model, bilinear). For each mount hypothesis (C = B-axis azimuth in A's unwrap, tau = axis separation,
    eps = storage parity), every A cell is SCATTERED onto B's grid at its exact roll-free position: row
    theta_B(i,j) (law of cosines, bilinear between integer rows) and column round(q') proper / round(90-q')
    mirrored. That scattered table then differs from UB by exactly the circular roll shift, so num(k) for
    ALL shifts is one axis-1 correlation. The score is a true normalized cosine over the overlap region:
    Cauchy-Schwarz bounds it at 1 and it only comes near that when ONE mount explains ALL shared content
    simultaneously — random texture at wrong parameters cannot agree with itself, so no RANSAC consensus is
    needed anymore. The correlation peak is NARROW (content scale ~ grid scale: a hypothesis off the true
    tau by even 3 deg scores like noise), so the sweep runs at FULL resolution over every integer tau x
    every integer C x both parities; the raw geometry tables are computed once per tau and rolled, never
    recomputed per candidate. Refinement then walks half-degree tau steps around the winner (the roll-free
    labels depend on tau continuously, so sub-degree tau is real signal; C stays integer — its bins are).
    Honest gate: score below _MIN_SCORE -> refuse (the caller keeps the idealized guess and says so).

    Returns {"ok": True, "lenses": [basisA(=gauge constants), basisB], "score": s, "cells": n}."""
    from numpy.fft import rfft, irfft

    f_dec = [(src_w / 2.0) / math.radians(float(l["half_fov_deg"])) for l in lenses]
    hfB = float(lenses[1]["half_fov_deg"])
    gray = rgb_h.mean(axis=2).astype(np.float64)
    gA = _boxdec(gray[:, :src_w])                    # box-average /_DS: point-sampling would alias fine
    gB = _boxdec(gray[:, src_w:])                    # detail into fake decorrelation between the planes
    fAd, fBd = f_dec[0] / _DS, f_dec[1] / _DS
    # downscaled pixel u stands for full-res 4u+(_DS-1)/2 -> the frame center sits at (src/2-(DS-1)/2)/DS.
    cd = (src_w / 2.0 - (_DS - 1) / 2.0) / _DS       # downscaled image center (NOT a radial scale!)
    UA = _unwrap(gA, fAd, cd)                        # both unwraps: exactly ONE resample each, ever
    UB = _unwrap(gB, fBd, cd)
    cFUB, cFUB2 = np.conj(rfft(UB, axis=1)), np.conj(rfft(UB * UB, axis=1))  # B's field in its OWN azimuth

    ci = np.cos(np.radians(np.arange(_TH_ROWS, dtype=np.float64)))[:, None]   # cos(theta_A) per row
    si = np.sin(np.radians(np.arange(_TH_ROWS, dtype=np.float64)))[:, None]
    cj0 = np.cos(np.radians(np.arange(_PSI_COLS, dtype=np.float64)))[None, :]  # cos/sin of the DELTA grid
    sj0 = np.sin(np.radians(np.arange(_PSI_COLS, dtype=np.float64)))[None, :]

    def _raw(tau):                                   # geometry tables as functions of Delta = psi_A - C ...
        t = math.radians(tau)                        # (candidate C then just ROLLS them: cell (i,j) has
        KFt = np.degrees(np.arccos(np.clip(math.cos(t) * ci + math.sin(t) * si * cj0, -1.0, 1.0)))
        xt = si * sj0
        yt = math.sin(t) * ci - math.cos(t) * si * cj0
        qp0 = np.degrees(np.arctan2(yt, xt)) % float(_PSI_COLS)   # roll-free azimuth label at C = 0
        return KFt, qp0

    def _score(Xe, Ye, sumA, varA, n):               # score(k) for every roll shift at once (circular corr)
        rY = rfft(Ye, axis=1)
        num = irfft(rfft(Xe, axis=1) * cFUB, n=_PSI_COLS, axis=1).sum(axis=0)
        sumW = irfft(rY * cFUB, n=_PSI_COLS, axis=1).sum(axis=0)
        varW = (irfft(rY * cFUB2, n=_PSI_COLS, axis=1).sum(axis=0) - sumW * sumW / n)
        cov = num - sumA * sumW / n                  # == sum_M (vA - m_A)(vB - m_B); the n's cancel exactly
        return cov / np.sqrt(np.maximum(varA, 1e-9) * np.maximum(varW, 1e-9))

    cidx = np.mod(90.0 - np.arange(_PSI_COLS, dtype=np.float64), float(_PSI_COLS)).astype(np.int64)
    UAr = UA.ravel()

    def _eval(KFt, qp0, C):                          # both parities at one exact hypothesis -> best score
        kf = np.roll(KFt, int(round(C)), axis=1)
        qp = np.roll(qp0, int(round(C)), axis=1)
        valid = kf <= hfB
        flo = np.floor(kf).astype(np.int64)
        fr = kf - flo
        vb = valid.ravel()
        n = int(vb.sum())
        if not n:
            return -2.0, 0.0, -1.0, n
        lo = flo.ravel()[vb]
        hiC = np.minimum(lo + 1, _TH_ROWS - 1)
        qi = (np.round(qp).astype(np.int64) % _PSI_COLS).ravel()[vb]
        wlo, whi = (1 - fr).ravel()[vb], fr.ravel()[vb]
        uav = UAr[vb]
        Xp = np.bincount(lo * _PSI_COLS + qi, weights=wlo * uav, minlength=_TH_ROWS * _PSI_COLS
                         ).reshape(_TH_ROWS, _PSI_COLS)
        Yp = np.bincount(lo * _PSI_COLS + qi, weights=wlo, minlength=_TH_ROWS * _PSI_COLS
                         ).reshape(_TH_ROWS, _PSI_COLS)
        Xp += np.bincount(hiC * _PSI_COLS + qi, weights=whi * uav, minlength=_TH_ROWS * _PSI_COLS
                          ).reshape(_TH_ROWS, _PSI_COLS)
        Yp += np.bincount(hiC * _PSI_COLS + qi, weights=whi, minlength=_TH_ROWS * _PSI_COLS
                          ).reshape(_TH_ROWS, _PSI_COLS)
        sa = float(UA[valid].sum())
        va = float(np.dot(uav, uav)) - sa * sa / n    # CENTERED (the covariance below is centered too!)
        if not (va > 1e-9):                          # textureless overlap -> nothing measurable here
            return -2.0, 0.0, -1.0, n
        best = (-2.0, 0.0, -1.0)
        for eps in (-1.0, 1.0):
            Xe = Xp if eps < 0 else Xp[:, cidx]
            Ye = Yp if eps < 0 else Yp[:, cidx]
            sc = _score(Xe, Ye, sa, va, n)
            k = int(np.argmax(sc))
            if float(sc[k]) > best[0]:
                best = (float(sc[k]), float(k), eps)
        return best[0], best[1], best[2], n           # (score, rho=k*, eps, cells)

    # ---- full-resolution sweep: every integer tau x every integer C x both parities -------------------------
    best = (-2.0, (0.0, 150.0, 0.0, -1.0), 0)         # (score, (C, tau, rho, eps), cells)
    for tau in range(120, 183):
        KFt, qp0 = _raw(float(tau))
        for C in range(_PSI_COLS):
            s, k, eps, n = _eval(KFt, qp0, float(C))
            if n < 50:                                # too little shared sky to say anything honest
                continue
            if s > best[0]:
                best = (s, (float(C), float(tau), k, eps), n)
    score, (C, tau, rho, eps), cells = best

    # ---- refinement: half-degree tau steps around the winner (labels depend on tau continuously) ------------
    for tn in (tau - 1.0, tau - 0.5, tau + 0.5, tau + 1.0):
        KFt, qp0 = _raw(float(tn))
        s, k, eps2, n = _eval(KFt, qp0, C)
        if n >= 50 and s > best[0]:
            best = (s, (C, float(tn), k, eps2), n)
    score, (C, tau, rho, eps), cells = best

    if score < _MIN_SCORE:
        return {"ok": False, "why": f"overlap content explains no single mount (best normalized cosine {score:.2f} "
                                    f"over {cells} cells) — the footage may lack texture where the views overlap"}

    # basis from the winning hypothesis. With r0 = unit at gauge azimuth C+90 and n0 = axis_B x r0 (right-
    # handed pair): PROPER storage gives psi_s = q' - delta, so k* = +delta; MIRRORED storage (left-handed
    # swapped pair) gives psi_s = 90 - q' + delta2 — exactly the column reflection cidx this branch scattered
    # with — so k* = -delta2. (Both laws verified numerically end-to-end by the synthetic harness.)
    Cr, tr = math.radians(C), math.radians(tau)
    a = np.array([1.0, 0.0, 0.0]); m = np.array([0.0, 1.0, 0.0]); dn = np.array([0.0, 0.0, 1.0])
    e1 = math.cos(Cr) * m + math.sin(Cr) * dn
    axisB = math.cos(tr) * a + math.sin(tr) * e1
    r0 = -math.sin(Cr) * m + math.cos(Cr) * dn       # unit at azimuth C+90: canonical right at roll 0
    n0 = np.cross(axisB, r0)
    if eps < 0:
        dr = math.radians(rho)                       # delta = +k*
        rightB = math.cos(dr) * r0 + math.sin(dr) * n0
        downB = np.cross(axisB, rightB)
    else:
        dr = math.radians(-rho)                      # delta2 = -k*
        rightB = -math.sin(dr) * r0 + math.cos(dr) * n0
        downB = math.cos(dr) * r0 + math.sin(dr) * n0

    return {"ok": True,
            "lenses": [dict(axis=[1.0, 0.0, 0.0], right=[0.0, 1.0, 0.0], down=[0.0, 0.0, 1.0]),
                       {"axis": [float(x) for x in axisB], "right": [float(x) for x in rightB],
                        "down": [float(x) for x in downB]}],
            "score": round(float(score), 3), "cells": int(cells)}
