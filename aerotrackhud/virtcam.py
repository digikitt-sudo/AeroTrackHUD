"""The X4 stitcher itself, ported to video — the .insv side of a run is rendered by EXACTLY the algorithm in
reference/stitch_x4.py (its slider tuner is reference/tune_x4.py). No re-derived conventions: every formula,
kernel size, border mode and operation ORDER below mirrors that script literally, so live preview and burned
clips show what the standalone tool would show on the same frames.

CANVAS: the stitcher works on an equirectangular canvas (EQ_W x EQ_H) whose pole IS the nose lens's axis. The
canonical body frame used everywhere in this app is that canvas frame: x̂ = right of the nose lens, ŷ = down of
it, ẑ = nose axis; the inside lens hangs EXACTLY back-to-back with it (the flip F = diag(-1,1,-1) applied to
directions), and what the file cannot pin down stays honest pilot knobs: pip_b_yaw_deg / pip_b_pitch_deg tilt
that flip about the body axes, pip_mount_roll_deg twists it about the nose axis, pip_b_cx/pip_b_cy shift the
inside disk's center, pip_focal is THE lens scale (px per radian normalized to a 2000-px-wide image; "far
objects don't meet" — tune this first), pip_rim is each image circle's usable radius in the same units
(everything outside it — the chromatic blue rim — is TRIMMED from measurement AND render: no lens ever speaks
from its rim). pip_mount_mirrored negates BOTH lenses' right vectors for firmware that stores both tracks
left-right flipped; note it relabels body-left <-> body-right for EVERYTHING, so it is a storage convention
switch, never an alignment fix.

SEAM (one-lens-wins): the two lenses see ~90° off each other's axes; inside the shared band every pixel comes
from exactly ONE lens's copy. Where? estimate_seam() warps sampled footage frames into the stitcher's canvas
(cubic Mitchell-Netravali gather, reflect-101 at disk edges), resamples that into ring space (off-axis angle ×
azimuth, bilinear + wrap), blurs |inside−nose| per cell (+1 floor; forbidden cells 1e5) and runs the SAME
two-pass cheapest-path dynamic program — free start column, then pinned to close the loop. The winning curve
(one cut angle per azimuth bin, frozen into gps_track.json) routes the cut through sky/smooth content and away
from rigid near objects (strut, canopy rail, head/hands): parallax means two viewpoints centimetres apart
CANNOT agree on close objects under any rotation — disclosed physics. Around the cut line the hand-off ramps
over a NARROW soft edge (pip_feather_deg); pip_seam_deg centers the candidate band and pip_seam_search_deg
widens it.

COLOUR: the two lenses never white-balance identically. The gain between them (per-channel sqrt(median inside /
max(median nose,1)) over both-visible cells, applied as inside/g and nose*g to park both at their geometric
mean) is measured from the same sampled frames; the colour step ALONG the finished seam (blurred, read at the
cut row per column, blurred again across azimuth) is stored too. Both surfaces apply it scaled by pip_colour
with the reference's falloff around the cut line.

The raw .insv itself is not playable in a browser, so each master is also stream-copied into per-lens mp4s
(ensure_lens_streams) — same frames, same codec, no re-encode; the live preview plays those.

Honest approximations vs the OpenCV original (all sub-perceptual): INTER_CUBIC's kernel is the
Mitchell-Netravali B=C=1/3 definition it implements, applied in float instead of OpenCV's fixed-point tap
weights (source pixels are uint8 anyway); blur kernels use OpenCV's exact ksize and auto-sigma formula.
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

# ---- stitcher grid (reference/stitch_x4.py: NA, NT and W=2048 as its tuner calls it) -------------------------
EQ_W = 2048      # equirect canvas width == azimuth bins of the frozen seam table (the reference's W and NA)
EQ_H = EQ_W // 2  # ...canvas height (H = W//2, reference convention)
NT_ROWS = 240    # candidate-cut rows in ring space (the reference's NT)
K_SAMPLE = 8     # footage instants sampled per raw master when measuring seam + colour + gain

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


# The back-to-back flip F (reference: dB * [-1, 1, -1]) as a matrix: with rot = Rz(roll)·Rx(pitch)·Ry(yaw),
# the inside lens's frame is the ROWS of M = rot·F — right=row0, down=row1, axis=row2. At zero knobs that is
# exactly F's rows, which is what DEFAULT_BASES stores. Both frames use ONE convention: axis = right × down
# (check: [1,0,0]×[0,1,0]=[0,0,1] for the nose; [-1,0,0]×[0,1,0]=[0,0,-1] for the inside). Lens 0 is the
# gauge: its image frame IS the canonical/body frame.
DEFAULT_BASES = [
    {"axis": [0.0, 0.0, 1.0], "right": [1.0, 0.0, 0.0], "down": [0.0, 1.0, 0.0]},   # nose (gauge)
    {"axis": [0.0, 0.0, -1.0], "right": [-1.0, 0.0, 0.0], "down": [0.0, 1.0, 0.0]},  # inside = rows of F
]


def _ry(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]])


def _rx(b):
    c, s = math.cos(b), math.sin(b)
    return np.array([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]])


def _rz(g):
    c, s = math.cos(g), math.sin(g)
    return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])


_FLIP = np.diag([-1.0, 1.0, -1.0])   # F: the reference's dB * [-1, 1, -1] as a matrix


def edit_bases(lenses: list, dyaw_deg: float, dpitch_deg: float, roll_deg: float, mirrored: bool) -> list:
    """The two bases AS THE PILOT'S KNOBS MAKE THEM REAL — the reference's exact convention: rot =
    Rz(roll)·Rx(pitch)·Ry(yaw) about the CANONICAL axes (yaw tips the aft axis toward body-right, pitch tips
    it down, roll twists about the nose axis — exactly as the tuner's sliders label them), and the inside
    lens's frame is the rows of M = rot·F. The nose basis is the gauge constant — nothing to rotate there.
    mirrored negates BOTH lenses' right vectors (storage chirality). Applied at USE time by gps.py (before
    seam estimation) and overlay.render_clips; web/src editBases() mirrors the identical math, so burn and
    browser run identical pixels and undo is just dialing back."""
    rot = (_rz(math.radians(float(roll_deg)))
           @ _rx(math.radians(float(dpitch_deg)))
           @ _ry(math.radians(float(dyaw_deg))))
    m = rot @ _FLIP
    inside = {"axis": [float(x) for x in m[2]], "right": [float(x) for x in m[0]], "down": [float(x) for x in m[1]]}
    nose = lenses[0]
    if mirrored:
        nose = {**nose, "right": [-x for x in nose["right"]]}
        inside = {**inside, "right": [-x for x in inside["right"]]}
    return [nose, inside]


def view_basis(yaw_deg: float, pitch_deg: float):
    """Unit axes of the virtual camera in CANONICAL coordinates (x̂=nose-right, ŷ=down, ẑ=nose-axis) for a look
    direction yaw deg RIGHT of the nose / pitch deg UP (drag steering uses exactly these): yaw rotates about
    body-down first, then pitch about body-right; right_v = cross(axis, up_v), so at yaw=pitch=0 it is
    body-right and looking straight right it points body-AFT — what an observer turned right sees right."""
    y, p = math.radians(yaw_deg), math.radians(pitch_deg)
    cy, sy, cp, sp = math.cos(y), math.sin(y), math.cos(p), math.sin(p)
    axis = (cp * sy, -sp, cp * cy)                       # look direction (up = -down)
    up_v = (-sp * sy, -cp, -sp * cy)                     # screen-up (perpendicular to axis by construction)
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
    hi = np.full(np.shape(rd), r_sat)
    for _ in range(_BISECT_ITERS):
        mid = 0.5 * (lo + hi)
        too_low = mid * (1.0 + K2 * mid * mid) < rd
        lo = np.where(too_low, mid, lo)
        hi = np.where(too_low, hi, mid)
    return 0.5 * (lo + hi)


# ---- resampling primitives: literal ports of the stitcher's cv2 calls ----------------------------------------

def _kern(ksize: int, sigma: float):
    """OpenCV's Gaussian kernel EXACTLY: radius (ksize-1)/2, and when sigma<=0 OpenCV computes it as
    0.3·((ksize-1)·0.5 - 1) + 0.5 — the reference passes sigma=0 on two of its three blurs."""
    if sigma <= 0:
        sigma = 0.3 * ((ksize - 1) * 0.5 - 1) + 0.5
    r = (ksize - 1) // 2
    x = np.arange(-r, r + 1, dtype=np.float64)
    k = np.exp(-0.5 * (x / sigma) ** 2)
    return k / k.sum(), r


def _blur(f: np.ndarray, ksize: int, sigma: float, axis: int | None = None) -> np.ndarray:
    """Separable gaussian blur with BORDER_REFLECT_101 on the blurred axes (mirror WITHOUT repeating the edge
    sample — numpy's 'reflect'), EXACTLY like cv2.GaussianBlur. axis=None blurs both spatial axes; axis=0/1
    only that one (the reference's diff blur is ksize=(1,201): vertical only)."""
    if axis is None:
        return _blur(_blur(f, ksize, sigma, axis=0), ksize, sigma, axis=1)
    k, r = _kern(ksize, sigma)
    pad = [(0, 0)] * f.ndim
    pad[axis] = (r, r)
    g = np.pad(f, pad, mode="reflect")
    n = f.shape[axis]
    out = None
    for m, w in enumerate(k):
        sl = [slice(None)] * f.ndim
        sl[axis] = slice(m, m + n)
        term = w * g[tuple(sl)]
        out = term if out is None else out + term
    return out


def _mn(x: np.ndarray) -> np.ndarray:
    """Mitchell-Netravali B=C=1/3 kernel — the cubic INTER_CUBIC the reference's warp uses, by definition.
    Inner branch (7|t|^3 - 12t^2 + 16/3)/6; outer branch fixed by the filter's own constraints (C^1 at |t|=1,
    value AND slope vanish at |t|=2): (-7/3|t|^3 + 12t^2 - 20|t| + 32/3)/6. Sums to exactly 1 over the four
    taps (partition of unity — a constant field stays constant), and reproduces integer sample points exactly."""
    t = np.abs(x)
    inner = (7.0 * t ** 3 - 12.0 * t ** 2 + 16.0 / 3.0) / 6.0
    outer = ((-7.0 / 3.0) * t ** 3 + 12.0 * t ** 2 - 20.0 * t + 32.0 / 3.0) / 6.0
    return np.where(t < 1.0, inner, outer)


def _refl(i: np.ndarray, n: int) -> np.ndarray:
    """BORDER_REFLECT_101 index fold (mirror without repeating the edge sample): -3 -> 3, w+2 -> w-3."""
    return np.where(i < 0, -i, np.where(i >= n, 2 * (n - 1) - i, i))


def gather_cubic(img: np.ndarray, xs: np.ndarray, ys: np.ndarray, off: int) -> np.ndarray:
    """cv2.remap(img, mx, my, INTER_CUBIC) with default BORDER_REFLECT_101 — literal port. img is the hstacked
    decode frame [h][2w][3]; xs/ys are disk-local float px positions; off selects that lens's half. 4×4 taps at
    floor-1..floor+2 per axis, Mitchell-Netravali weights from the fractional part."""
    h, w = img.shape[0], img.shape[1] // 2
    xf, yf = np.floor(xs), np.floor(ys)
    fx, fy = xs - xf, ys - yf
    xi = [_refl(xf.astype(np.int32) + dx, w) + off for dx in (-1, 0, 1, 2)]
    yi = [_refl(yf.astype(np.int32) + dy, h) for dy in (-1, 0, 1, 2)]
    wx = [_mn(float(dx) - fx) for dx in (-1.0, 0.0, 1.0, 2.0)]
    wy = [_mn(float(dy) - fy) for dy in (-1.0, 0.0, 1.0, 2.0)]
    acc = None
    for dx in range(4):
        for dy in range(4):
            v = img[yi[dy], xi[dx]].astype(np.float64)
            t = v * (wx[dx] * wy[dy])[..., None]
            acc = t if acc is None else acc + t
    return acc.astype(np.float32)


def gather_bilinear_wrap(img: np.ndarray, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """cv2.remap(..., INTER_LINEAR, borderMode=BORDER_WRAP) — literal port for the canvas->ring resample: both
    axes wrap (the strip's mx/my reach half a texel past the canvas edges at ±pi / ±90°)."""
    h, w = img.shape[0], img.shape[1]
    xf, yf = np.floor(xs), np.floor(ys)
    fx, fy = (xs - xf)[..., None], (ys - yf)[..., None]
    x0, y0 = xf.astype(np.int64) % w, yf.astype(np.int64) % h
    x1, y1 = (x0 + 1) % w, (y0 + 1) % h
    return (img[y0, x0] * (1 - fx) * (1 - fy) + img[y0, x1] * fx * (1 - fy)
            + img[y1, x0] * (1 - fx) * fy + img[y1, x1] * fx * fy).astype(np.float32)


def _dp_path(cost: np.ndarray, start=None) -> np.ndarray:
    """Cheapest-path dynamic program over the [NT rows × NA cols] cost grid, EXACTLY as the stitcher ships it:
    free-start column (or pinned on the second pass), each next column continues from row i-1/i/i+1, edges pinned
    at 1e12. Returns the per-bin cut row index."""
    nt, na = cost.shape

    def path(start=None):
        d = cost[:, 0].astype(float)
        if start is not None:
            d = np.full(nt, 1e12)
            d[start] = cost[start, 0]
        back = np.zeros((nt, na), int)
        for j in range(1, na):
            s = np.stack([np.r_[d[1:], 1e12], d, np.r_[1e12, d[:-1]]])
            k = s.argmin(0)
            back[:, j] = np.arange(nt) + 1 - k
            d = s[k, np.arange(nt)] + cost[:, j]
        i = int(np.argmin(d)) if start is None else int(start)
        p = np.zeros(na, int)
        for j in range(na - 1, -1, -1):
            p[j] = i
            i = int(back[i, j])
        return p

    p = path(start)
    if start is None:
        p = path(int(p[0]))     # second pass closes the loop, exactly like the reference stitcher
    return p


def _sample_bins(vals: np.ndarray, az_deg):
    """Periodic linear interp of a per-bin table whose bin j sits at az = -180 + 360·j/na (the reference's
    linspace(-pi, pi, NA, endpoint=False) grid), evaluated at azimuth angles — the browser mirrors this with
    LINEAR+REPEAT filtering on the seam-table texture sampled at u=(phi+pi)/(2pi) + 1/(2·na)."""
    na = vals.shape[0]
    x = (np.asarray(az_deg, dtype=np.float64) + 180.0) / (360.0 / na)
    i0 = np.floor(x).astype(int)
    f = x - i0
    v0 = vals[i0 % na]
    v1 = vals[(i0 + 1) % na]
    if vals.ndim == 2:
        f = f[..., None]
    return v0 + (v1 - v0) * f


# ---- seam estimation: the stitcher's whole pipeline on sampled footage, frozen as calibration -----------------

def estimate_seam(lenses: list, src_w: int, src_h: int, segments: list, focal: float, rim: float,
                  cx_norm: float, cy_norm: float, seam_deg: float, search_deg: float) -> dict:
    """Measure the run's seam ONCE from real footage and freeze it as calibration data — literally running the
    reference stitcher's machinery on sampled instants (one frame per timestamp, K_SAMPLE per master):

    1. warp BOTH disks into the equirect canvas with the cubic gather above; usable reach is r < RIM·n counted
       INWARD from each image circle (the chromatic rim is never used, here or at render);
    2. gain g = sqrt(median inside / max(median nose, 1)) per channel over both-visible cells (pooled across
       the sampled instants — one frozen number for the run), applied as inside/g and nose*g;
    3. ring-resample both gained canvases into [NT_ROWS × EQ_W] strips (bilinear + wrap); cost = blurred
       |inside−nose| summed over channels (+1 floor, averaged across sampled instants), forbidden cells -> 1e5;
    4. the two-pass cheapest-path DP picks, PER AZIMUTH BIN, where the cut sits — routing through sky/smooth
       content and away from rigid near objects (valid because every obstacle that matters is mounted to the
       same airframe: in body frame the optimal curve does not move over time);
    5. the colour difference ALONG the finished seam (blurred, read at the cut row per column, blurred again
       across azimuth) is stored too — both surfaces apply it with the reference's falloff, scaled by pip_colour.

    The candidate band is [seam−search, seam+search] degrees off the NOSE axis; changing any of these knobs
    re-runs this function (Apply persists new values and re-queues analysis)."""
    n = int(src_w)                                   # per-lens disk width == the reference's n = A.shape[1]
    f_eff = (float(focal) / 2000.0) * n               # px per radian on THIS decode (reference: F*n)
    reach = float(rim) / float(focal)                 # usable off-axis angle, rad: r<RIM*n ⇔ theta < RIM/F
    axis_i = np.asarray(lenses[1]["axis"])            # inside lens frame (already knob-edited by the caller)
    right_i = np.asarray(lenses[1]["right"])
    down_i = np.asarray(lenses[1]["down"])

    # canvas grid EXACTLY as the reference builds it, and the constant per-pixel gather maps + validity masks
    lon = (np.arange(EQ_W) + 0.5) / EQ_W * 2 * np.pi - np.pi
    lat = (np.arange(EQ_H) + 0.5) / EQ_H * np.pi - np.pi / 2
    lon_g, lat_g = np.meshgrid(lon, lat)
    dbx = np.cos(lat_g) * np.sin(lon_g)
    dby = np.sin(lat_g) + 0.0 * lon_g          # sin(lat) broadcast across azimuth (float64, full grid)
    dbz = np.cos(lat_g) * np.cos(lon_g)
    theta_nose = np.arccos(np.clip(dbz, -1.0, 1.0))               # off-axis from the nose axis (rad)
    theta_in = np.arccos(np.clip(dbx * axis_i[0] + dby * axis_i[1] + dbz * axis_i[2], -1.0, 1.0))
    va = theta_in < reach                                          # inside lens sees here at all?
    vb = theta_nose < reach                                        # nose lens sees here at all?
    both = va & vb
    du_i = dbx * right_i[0] + dby * right_i[1] + dbz * right_i[2]  # ray components in the inside frame
    dv_i = dbx * down_i[0] + dby * down_i[1] + dbz * down_i[2]
    rho_i = np.maximum(np.hypot(du_i, dv_i), 1e-9)
    ox, oy = float(cx_norm) * (n / 2.0), float(cy_norm) * (n / 2.0)  # inside-lens disk-center shift (px)
    xs_a = n / 2 + ox + f_eff * theta_in * du_i / rho_i             # raw px in the INSIDE disk per canvas px
    ys_a = n / 2 + oy + f_eff * theta_in * dv_i / rho_i
    rho_n = np.maximum(np.hypot(dbx, dby), 1e-9)
    xs_b = n / 2 + f_eff * theta_nose * dbx / rho_n                 # ...and in the NOSE disk (no offset there)
    ys_b = n / 2 + f_eff * theta_nose * dby / rho_n

    # ring map: strip cell (row tt, col aa) -> canvas texel coords (reference's mx/my, -0.5 texel-center shift)
    az = np.linspace(-np.pi, np.pi, EQ_W, endpoint=False)
    band = np.radians(np.linspace(float(seam_deg) - float(search_deg),
                                  float(seam_deg) + float(search_deg), NT_ROWS))
    aa_g, tt_g = np.meshgrid(az, band)
    dx_ = np.sin(tt_g) * np.cos(aa_g)
    dy_ = np.sin(tt_g) * np.sin(aa_g)
    dz_ = np.cos(tt_g)
    mx = ((np.arctan2(dx_, dz_) + np.pi) / (2 * np.pi) * EQ_W - 0.5).astype(np.float32)
    my = ((np.arcsin(np.clip(dy_, -1, 1)) + np.pi / 2) / np.pi * EQ_H - 0.5).astype(np.float32)

    # the validity mask travels through the SAME ring resample: a cell is forbidden where either blurred copy
    # is not fully valid (reference: ring((both*255)) <= 250 -> cost 1e5)
    both_f = (both * 255).astype(np.float32)[..., None]
    mask_invalid = gather_bilinear_wrap(both_f, mx, my)[..., 0] <= 250

    times = []
    for seg in segments:
        dur = float(seg.get("duration") or 0.0)
        if dur <= 1.5:
            continue
        times += [(seg["raw_source"], float(t0)) for t0 in np.linspace(0.5, max(0.7, dur - 0.7), K_SAMPLE)]
    if not times:
        raise ValueError("seam estimation decoded no frames from the raw masters")

    # pass 1: pooled medians over both-visible cells -> the frozen gain (reference computes it per frame; a run
    # gets ONE number, so pool the samples — disclosed generalization of the single-frame original)
    ins_vals, nose_vals = [], []
    for src_path, t0 in times:
        frame = next(decode_frames(src_path, t0, t0 + 0.1, 10.0, n, src_h))
        ins_vals.append(gather_cubic(frame, xs_a, ys_a, off=n)[both])   # inside lens = RIGHT half of hstack
        nose_vals.append(gather_cubic(frame, xs_b, ys_b, off=0)[both])
    ins_all, nose_all = np.concatenate(ins_vals), np.concatenate(nose_vals)
    g = np.sqrt(np.array([np.median(ins_all[:, c]) for c in range(3)]) /
                np.maximum(np.array([np.median(nose_all[:, c]) for c in range(3)]), 1.0))

    # pass 2: gain-matched canvases -> ring strips -> cost grid (averaged across instants) -> DP
    cost = np.zeros((NT_ROWS, EQ_W), dtype=np.float64)
    sa_list, sb_list = [], []
    for src_path, t0 in times:
        frame = next(decode_frames(src_path, t0, t0 + 0.1, 10.0, n, src_h))
        a = np.clip(gather_cubic(frame, xs_a, ys_a, off=n) / g, 0.0, 255.0).astype(np.float32)
        b = np.clip(gather_cubic(frame, xs_b, ys_b, off=0) * g, 0.0, 255.0).astype(np.float32)
        sa_list.append(gather_bilinear_wrap(a, mx, my))
        sb_list.append(gather_bilinear_wrap(b, mx, my))
    for sa_, sb_ in zip(sa_list, sb_list):
        cost += np.abs(sa_ - sb_).sum(2)
    cost = _blur(cost / len(sa_list), 9, 0.0) + 1.0
    cost[mask_invalid] = 1e5

    p = _dp_path(cost)                             # free start...
    p = _dp_path(cost, int(p[0]))                  # ...then pinned, so the curve closes on itself
    cut_deg = np.degrees(band[p])                  # per azimuth bin: where the two copies hand off (deg)

    def along(strips):                             # value AT the cut row per column, exactly like the reference
        out = np.zeros((EQ_W, 3), dtype=np.float64)
        for s in strips:
            sm = _blur(s, 31, 0.0)                 # (31,31) auto-sigma blur of the [NT][NA][3] strip
            rows = np.arange(EQ_W)
            out += sm[p[rows], rows][:, :]         # interp at T[p[j]] == read row p[j] (grid point itself)
        return out / len(strips)

    diff = np.clip(along(sa_list) - along(sb_list), -60.0, 60.0)
    # blur ALONG azimuth too: tile the table x3 vertically, gaussian sigma=40 over 201 rows (reference's
    # GaussianBlur(tile(diff,(3,1))[:,None,:], (1,201), 40)), keep the middle third
    diff = _blur(np.tile(diff, (3, 1)), 201, 40.0, axis=0)[EQ_W:2 * EQ_W]

    return {"na": EQ_W, "bin_deg": 360.0 / EQ_W,
            "cut_deg": [round(float(x), 2) for x in cut_deg],
            "diff": [[round(float(x), 1) for x in row] for row in diff],
            "gain": [round(float(x), 4) for x in g],
            "note": "seam curve + colour step measured from sampled footage frames under the CURRENT knobs; "
                    "re-estimated whenever Apply persists new ones. The cut routes through least-disagreement "
                    "directions (rigid obstacles dominate); near content still ghosts across the ramp — parallax"}


# ---- per-pixel gather map (burn side; the browser shader computes identical math per fragment) --------------

def source_lut(lenses: list, src_w: int, src_h: int, yaw_deg: float, pitch_deg: float,
               zoom: float, aspect: float, n_h: int, seam: dict, focal: float, rim: float,
               cx_norm: float, cy_norm: float, feather_deg: float, colour: float) -> dict:
    """Precomputed gather map for the WHOLE run: every pixel of the perspective canvas (n_h rows x
    round(n_h*aspect) cols) -> float px positions into BOTH lens disks of the hstacked decode frame
    [nose | inside], plus per-pixel mix weight w (1 = nose wins, exactly like the reference's alpha) and colour
    correction c. Resolution-independent by construction: qx/qy are normalized pinhole coords built from
    tan(FOV/2)/zoom per axis, and pixel centers sample at (i+0.5)/n on both surfaces. SELECTION rule identical
    to the reference render path and to the browser shader, same ORDER: w starts as a NARROW linear ramp of
    width feather_deg around the frozen cut curve sampled at that ray's azimuth phi=atan2(d.y,d.x); then w is
    FORCED to 1 where the inside lens cannot see (theta_in >= rim/focal) and forced to 0 where the nose lens
    cannot — order matters, both surfaces do it in this order. A direction outside BOTH circles keeps whatever
    the ramp says: unrecoverable either way, disclosed physics."""
    axis_v, right_v, down_v = view_basis(yaw_deg, pitch_deg)
    t_y = math.tan(math.radians(FOV_DEG / 2.0)) / zoom          # vertical half-extent in pinhole units
    t_x = t_y * aspect                                          # same focal -> wider canvas sees proportionally more
    n_w = round(n_h * aspect)
    uu, vv = np.meshgrid(np.arange(n_w, dtype=np.float64), np.arange(n_h, dtype=np.float64))
    qx = ((uu + 0.5) / n_w - 0.5) * 2.0 * t_x   # normalized pinhole coords (pixel-center convention BOTH sides)
    qy = ((vv + 0.5) / n_h - 0.5) * 2.0 * t_y
    r = undistort(np.hypot(qx, qy))
    theta_v = np.arctan(r)                  # pinhole: theta = atan(r) — angle off the view axis
    phi_v = np.arctan2(qy, qx)
    d = [axis_v[i] * np.cos(theta_v) + (right_v[i] * np.cos(phi_v) + down_v[i] * np.sin(phi_v)) * np.sin(theta_v)
         for i in range(3)]

    n = int(src_w)
    f_eff = (float(focal) / 2000.0) * n
    reach_deg = math.degrees(float(rim) / float(focal))          # usable off-axis angle, deg
    ox, oy = float(cx_norm) * (n / 2.0), float(cy_norm) * (n / 2.0)   # inside-lens disk-center shift (px)

    proj, theta_deg = [], []
    for k, b in enumerate(lenses):          # BOTH disks gather every pixel; the mix weight picks ONE per pixel
        c = d[0] * b["axis"][0] + d[1] * b["axis"][1] + d[2] * b["axis"][2]
        th = np.arccos(np.clip(c, -1.0, 1.0))          # equidistant off-axis angle (rad)
        du = d[0] * b["right"][0] + d[1] * b["right"][1] + d[2] * b["right"][2]
        dv = d[0] * b["down"][0] + d[1] * b["down"][1] + d[2] * b["down"][2]
        rho = np.maximum(np.hypot(du, dv), 1e-9)
        dx_, dy_ = (ox, oy) if k == 1 else (0.0, 0.0)  # center shift belongs to the inside lens only
        proj.append((n / 2 + dx_ + f_eff * th * du / rho, n / 2 + dy_ + f_eff * th * dv / rho))
        theta_deg.append(np.degrees(th))

    phi_deg = np.degrees(np.arctan2(d[1], d[0]))       # azimuth around the nose axis (reference's readout)
    cut = _sample_bins(np.asarray(seam["cut_deg"], dtype=np.float64), phi_deg)
    dd = cut - theta_deg[0]                            # signed angular distance to the cut line (deg)
    w = np.clip(dd / float(feather_deg) + 0.5, 0.0, 1.0)          # NARROW linear ramp — reference's alpha
    w = np.where(theta_deg[1] >= reach_deg, 1.0, w)    # past the inside lens's reach: nose copy ALONE
    w = np.where(theta_deg[0] >= reach_deg, 0.0, w)    # past the nose lens's reach: inside copy ALONE (order!)
    # the reference's fall: a 35° window around the cut line (**1.5), damped by the canvas LATITUDE factor
    # clip(2·cos(lat)). In the canonical frame dB.y = sin(lat) exactly, so cos(lat) = sqrt(1 - d.y^2) —
    # NOT a function of theta alone (lat 45°, lon 90°: sin(theta)=1 but cos(lat)=0.707).
    fall = (np.clip(1.0 - np.abs(dd) / 35.0, 0.0, 1.0) ** 1.5
            * np.clip(2.0 * np.sqrt(np.maximum(1e-12, 1.0 - d[1] ** 2)), 0.0, 1.0))
    cvec = 0.5 * float(colour) * _sample_bins(np.asarray(seam["diff"], dtype=np.float64), phi_deg) * fall[..., None]

    lut = {"w": w.astype(np.float32)[..., None], "c": cvec.astype(np.float32),
           "gain": np.asarray(seam["gain"], dtype=np.float32)}
    # proj[0] is the NOSE lens (lenses[0]) but warp_frame gathers tag "a" from the RIGHT half = INSIDE: store
    # nose under "b", inside under "a" so the tags line up with the halves of the hstacked decode frame. Then
    # COMPILE each lens's gather ONCE for the whole run — folded int tap indices + Mitchell–Netravali float
    # weights, the exact floor/frac/refl101/kernel arithmetic a per-frame gather would redo every tick (same
    # dtype flow: float32 positions, int32 folds, float32 weights). warp_frame is then a pure 16-tap
    # fancy-index gather — and at native canvas resolution, like the browser shader gathers per device px.
    h = int(src_h)
    for tag, (xs_, ys_), off in (("b", proj[0], 0), ("a", proj[1], n)):
        xs_ = xs_.astype(np.float32)
        ys_ = ys_.astype(np.float32)
        xf, yf = np.floor(xs_), np.floor(ys_)
        fx, fy = xs_ - xf, ys_ - yf
        lut["tap_" + tag] = (
            [_refl(xf.astype(np.int32) + dx, n) + off for dx in (-1, 0, 1, 2)],
            [_refl(yf.astype(np.int32) + dy, h) for dy in (-1, 0, 1, 2)],
            [_mn(float(dx) - fx) for dx in (-1.0, 0.0, 1.0, 2.0)],
            [_mn(float(dy) - fy) for dy in (-1.0, 0.0, 1.0, 2.0)])
    return lut


def warp_frame(rgb_h: np.ndarray, lut: dict) -> np.ndarray:
    """Gather one hstacked dual-fisheye frame through the run's COMPILED tap map — 16 taps per output pixel at
    the pre-folded integer positions with the pre-computed Mitchell–Netravali weights (source_lut baked them,
    so this hot loop is pure fancy-index + weighted sum; identical arithmetic to a fresh floor/frac/refl pass).
    Gain-matched and colour-corrected per pixel exactly like the reference render path (a=clip(inside/g),
    b=clip(nose*g); out=clip(b+corr)·w + clip(a−corr)(1−w)), then truncated to uint8 like its astype. The exact
    math the browser fragment shader runs per device pixel."""
    outs = []
    for tag in ("a", "b"):                                       # a = inside (right half), b = nose (left)
        xi, yi, wx, wy = lut["tap_" + tag]
        acc = None
        for dx in range(4):
            for dy in range(4):
                v = rgb_h[yi[dy], xi[dx]].astype(np.float64)
                t = v * (wx[dx] * wy[dy])[..., None]
                acc = t if acc is None else acc + t
        outs.append(acc.astype(np.float32))
    a, b = outs
    g = lut["gain"]
    a = np.clip(a / g, 0.0, 255.0)
    b = np.clip(b * g, 0.0, 255.0)
    out = np.clip(b + lut["c"], 0.0, 255.0) * lut["w"] + np.clip(a - lut["c"], 0.0, 255.0) * (1.0 - lut["w"])
    return np.floor(out).astype(np.uint8)


def decode_frames(insv_path: str, p_lo: float, p_hi: float, fps: float, src_w: int, src_h: int):
    """Decode the raw master's LOCAL window [p_lo, p_hi] into hstacked (src_h, 2*src_w, 3) frames at fps —
    both lens tracks of one file in ONE process, so they are frame-locked by construction. Generator; ends
    honestly when the stream does. src_w/src_h are the decode target size — the run's LUT was built for it."""
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-ss", f"{p_lo:.3f}", "-to", f"{p_hi:.3f}", "-i", insv_path,
         "-filter_complex", f"[0:v:0][0:v:1]hstack=inputs=2,fps={fps},scale={2 * src_w}:{src_h},format=rgb24[out]",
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
