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

MOUNT MODEL: the mount IS largely in the file — every .insv trailer carries factory-calibrated per-lens
calibration groups (legacy [focal, cx, cy, yaw°, pitch°, half_fov°] and MEI-extended shapes alike carry the
two angles): each lens's tilt against a shared canonical (IMU-chip) frame. The aft lens's 180° flip about
canonical Y is NOT one of those numbers (no small angle encodes it); virtcam applies the convention
factory_bases() = R_k = Ry(180° if aft)·Ry(yaw)·Rx(pitch), the exact composition an independent open-source
X5 pipeline uses to reproduce Studio output. GAUGE: body frame := lens A's image frame — F̂ = axis_A,
D̂ = down_A; lens A's basis is therefore exactly DEFAULT_BASES[0] forever (a gauge constant, not a guess),
and the factory angles only ever say how lens B hangs relative to it (~1.7° off ideal back-to-back on real
units — exactly the size of the seam doubling this replaced). DEFAULT_BASES[1] survives only as the honest
fallback when a file carries no mount block. What NO file carries and footage CANNOT measure (the shared band
is too thin and its content too smooth — synthetic-scene tests proved every candidate scores as well as the
truth there) stays honest pilot knobs: lens B's ROLL about its own axis, the tracks' storage CHIRALITY
(whether they are stored u-flipped), and WHERE the cut line falls (a bias — roll/mirror cannot move it, both
leave the two axes untouched). pip_mount_roll_deg / pip_mount_mirrored / pip_seam_shift_deg are applied at
USE time by edit_bases() on top of whatever basis the doc stores (mirror flips BOTH tracks; roll rotates
lens B only), so burn and browser run identical math and undo is just dialing back. The view direction is
BODY-fixed like a real mounted camera: when the aircraft banks, the PiP horizon banks. That is why virtcam
needs no attitude channels at all — the footage content already moves with attitude.

Everything downstream (burn + browser) consumes ONE precomputed gather map per run (source_lut): every pixel
of the perspective canvas -> bilinear weights into BOTH lens disks plus one selection weight. The overlap is
CUT, not blended: each direction is rendered by exactly ONE lens — whichever sees it more head-on (smaller
off-axis angle). Blending was tried and abandoned honestly: the two lenses sit centimetres apart, so near
content (cabin, door post, propeller) cannot be aligned across both views by ANY rotation — parallax — and a
feathered mix of two offset copies of one scene ghosts exactly at the seam. The factory numbers fully specify
the geometry: reach 91.107° + 89.107° = 180.214° against axes ~178.3° apart leaves a shared band only ~1.9°
wide, and the cut line is simply where theta_A = theta_B — every ray gets its most frontal source, which is
also its least-distorted one. The browser mirrors this exact math in a fragment shader over two <video>
textures; both surfaces composite the result as a picture-frame PiP (drop shadow) at top-right.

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


# The gauge basis (lens A's own image frame, by definition) plus the honest fallback for a file whose
# calibration carries no mount block. When mount angles ARE present, factory_bases() computes both bases
# from them — lens A still comes out exactly DEFAULT_BASES[0] because that IS the gauge.
DEFAULT_BASES = [
    {"axis": [1.0, 0.0, 0.0], "right": [0.0, 1.0, 0.0], "down": [0.0, 0.0, 1.0]},   # forward lens (gauge)
    {"axis": [-1.0, 0.0, 0.0], "right": [0.0, -1.0, 0.0], "down": [0.0, 0.0, 1.0]},  # aft lens
]


def mount_basis(b: dict, roll_deg: float, mirrored: bool) -> dict:
    """The stored basis (factory or idealized) for ONE lens as the pilot's knobs make it REAL — composed into
    edit_bases() below and mirrored exactly by web/src mountBasis(), so live preview and burned clips can
    never diverge. Mirror negates the lens's right vector first (storage chirality), then roll rotates the
    pair about the lens axis by Rodrigues: v' = v·cos δ + (axis×v)·sin δ. With axis⊥both, that works out to
    right' = c·r0 + s·d0 and down' = −s·r0 + c·d0 — identical to the web mirror."""
    r0 = [-x for x in b["right"]] if mirrored else list(b["right"])
    d0 = list(b["down"])
    t = math.radians(float(roll_deg))
    c, s = math.cos(t), math.sin(t)
    return {**b, "axis": list(b["axis"]),
            "right": [c * x + s * y for x, y in zip(r0, d0)],
            "down": [-s * x + c * y for x, y in zip(r0, d0)]}


def edit_bases(lenses: list, roll_deg: float, mirrored: bool) -> list:
    """The two stored bases as the pilot's knobs make them REAL — applied at USE time by overlay.render_clips;
    web/src editBases() mirrors the identical math. Mirror flips BOTH tracks (one firmware convention stores both
    left-right flipped); roll rotates only lens B's pair about its own axis, because lens A is the gauge: its
    in-plane orientation DEFINES the body axes, so there is nothing to rotate there."""
    a = lenses[0]
    if mirrored:
        a = {**a, "right": [-x for x in a["right"]]}
    return [a, mount_basis(lenses[1], roll_deg, mirrored)]


def factory_bases(gA: dict, gB: dict) -> list:
    """The two stored bases (axis/right/down unit vectors in BODY coords, gauge = lens A's image frame)
    built from the factory mount groups parsed by insv.parse_calibration. Composition is the reference
    pipeline's exact convention: R_k maps lens-frame components to canonical-frame components via
    R_front = Ry(yaw)·Rx(pitch), R_aft = Ry(180°)·Ry(yaw)·Rx(pitch); a ray then reads (right,down,axis)
    components in lens k's frame as R_kᵀ·ray_canonical. Expressing every axis back in body coords is
    taking components along (axis_A, right_A, down_A). By construction the result for lens A is exactly
    DEFAULT_BASES[0] — the gauge cannot disagree with itself."""

    def _ry(a):
        c, s = math.cos(a), math.sin(a)
        return np.array([[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]])

    def _rx(b):
        c, s = math.cos(b), math.sin(b)
        return np.array([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]])

    RA = _ry(math.radians(float(gA["yaw_deg"]))) @ _rx(math.radians(float(gA["pitch_deg"])))
    RB = _ry(math.pi) @ _ry(math.radians(float(gB["yaw_deg"]))) @ _rx(math.radians(float(gB["pitch_deg"])))
    out = []
    for R in (RA, RB):
        b = {}
        for name, j in (("axis", 2), ("right", 0), ("down", 1)):   # lens frame: x=right, y=down, z=axis
            v = R[:, j]                                            # that lens axis in canonical coords
            b[name] = [float(v @ RA[:, k]) for k in (2, 0, 1)]     # components along (axis_A, right_A, down_A)
        out.append(b)
    return out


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


def select_weight(theta_a: np.ndarray, theta_b: np.ndarray, shift_deg: float = 0.0) -> np.ndarray:
    """SELECTION weight w in {0,1} for lens A (the browser shader computes the identical rule). Each direction
    on the sphere is rendered by exactly ONE lens — whichever sees it more head-on: w = 1 where theta_a <=
    theta_b + shift, else 0. The overlap band (~1.9° wide: reach 91.107+89.107=180.214° against axes ~178.3°
    apart) is CUT at its middle instead of blended — two lenses centimetres apart cannot agree on NEAR content
    under any rotation (parallax), so a feather there ghosts; a cut switches sources cleanly and distant
    content crosses continuous. Directions inside neither reach sample black disk-corner either way. shift_deg
    (pilot knob pip_seam_shift_deg) BIASES that line: positive hands more directions to lens A — for opposed
    axes the boundary sits at theta_A ≈ 90° + shift/2, so this is the honest dial for WHERE the seam falls;
    roll and mirror cannot move it (both leave the two AXES, hence the argmin boundary, untouched)."""
    return np.where(theta_a <= theta_b + math.radians(float(shift_deg)), 1.0, 0.0)


def source_lut(lenses: list, src_w: int, src_h: int, yaw_deg: float, pitch_deg: float,
               zoom: float, aspect: float, n_h: int, seam_deg: float = 0.0) -> dict:
    """Precomputed gather map for the WHOLE run: every pixel of the perspective canvas (n_h rows x
    round(n_h*aspect) cols) -> bilinear weights (integer corners + fractions) into the hstacked decode frame
    [lens0 | lens1] FOR BOTH DISKS plus one selection weight per pixel. Resolution-independent by construction:
    qx/qy are normalized pinhole coords built from tan(FOV/2)/zoom per axis, and pixel centers sample at
    (i+0.5)/n on both surfaces. Lens bases come from the doc as already edited by edit_bases() at the call
    site (factory angles + pilot roll/mirror knobs, or DEFAULT_BASES when a file carries no mount block);
    lens selection is select_weight's hard argmin biased by seam_deg — each direction rendered by its most
    frontal lens, and WHERE that line falls is the pilot's dial (roll/mirror cannot move it: both keep axes)."""
    axis_v, right_v, down_v = view_basis(yaw_deg, pitch_deg)
    t_y = math.tan(math.radians(FOV_DEG / 2.0)) / zoom          # vertical half-extent in pinhole units
    t_x = t_y * aspect                                          # same focal -> wider canvas sees proportionally more
    n_w = round(n_h * aspect)
    uu, vv = np.meshgrid(np.arange(n_w, dtype=np.float64), np.arange(n_h, dtype=np.float64))
    qx = ((uu + 0.5) / n_w - 0.5) * 2.0 * t_x   # normalized pinhole coords (pixel-center convention BOTH sides)
    qy = ((vv + 0.5) / n_h - 0.5) * 2.0 * t_y
    r = undistort(np.hypot(qx, qy))
    theta_v = np.arctan(r)                  # pinhole: theta = atan(r) — angle off the view axis
    phi = np.arctan2(qy, qx)
    sin_t, cos_t = np.sin(theta_v), np.cos(theta_v)
    d = [axis_v[i] * cos_t + (right_v[i] * np.cos(phi) + down_v[i] * np.sin(phi)) * sin_t for i in range(3)]

    cx, cy = (src_w - 1) / 2.0, (src_h - 1) / 2.0
    thetas, projs = [], []
    for b in lenses:                        # BOTH disks gather every pixel; the 0/1 weight picks ONE source
        a, m, dn = b["axis"], b["right"], b["down"]
        c = d[0] * a[0] + d[1] * a[1] + d[2] * a[2]
        theta_f = np.arccos(np.clip(c, -1.0, 1.0))          # equidistant off-axis angle
        du = d[0] * m[0] + d[1] * m[1] + d[2] * m[2]        # ray components along the lens image axes
        dv = d[0] * dn[0] + d[1] * dn[1] + d[2] * dn[2]
        rho = np.hypot(du, dv)
        f_dec = (src_w / 2.0) / math.radians(float(b["half_fov_deg"]))
        scale = f_dec * theta_f / np.maximum(rho, 1e-9)     # rs/rho; rho->0 pulls the offset to 0 anyway
        thetas.append(theta_f)
        projs.append((cx + du * scale, cy + dv * scale))    # in each disk's OWN coords (browser has 2 textures)
    w = select_weight(thetas[0], thetas[1], seam_deg)   # radians vs radians — argmin is unit-free
    lut = {"w": w.astype(np.float32)[..., None]}
    for tag, (xs, ys) in zip(("a", "b"), projs):            # integer bilinear corners + fractions per lens
        x0 = np.clip(np.floor(xs).astype(np.int32), 0, src_w - 1)
        y0 = np.clip(np.floor(ys).astype(np.int32), 0, src_h - 1)
        lut[tag + "x0"], lut[tag + "y0"] = x0, y0
        lut[tag + "x1"], lut[tag + "y1"] = np.clip(x0 + 1, 0, src_w - 1), np.clip(y0 + 1, 0, src_h - 1)
        lut[tag + "fx"] = (xs - np.floor(xs)).astype(np.float32)[..., None]
        lut[tag + "fy"] = (ys - np.floor(ys)).astype(np.float32)[..., None]
    return lut


def warp_frame(rgb_h: np.ndarray, lut: dict) -> np.ndarray:
    """Bilinear gather of one hstacked dual-fisheye frame through the run's LUT — each lens gathered from its
    own half of the decode frame, then SELECTED by the stored 0/1 weight (never mixed — parallax across the
    lens separation cannot be blended honestly). The exact math the browser fragment shader runs (manual
    4-tap bilinear there too, so texel-center conventions agree)."""
    out = None
    for tag, off in (("a", 0), ("b", rgb_h.shape[1] // 2)):   # lens 1 lives in the RIGHT half of the hstack
        fx, fy = lut[tag + "fx"], lut[tag + "fy"]
        g = (rgb_h[lut[tag + "y0"], lut[tag + "x0"] + off] * ((1 - fx) * (1 - fy))
             + rgb_h[lut[tag + "y0"], lut[tag + "x1"] + off] * (fx * (1 - fy))
             + rgb_h[lut[tag + "y1"], lut[tag + "x0"] + off] * ((1 - fx) * fy)
             + rgb_h[lut[tag + "y1"], lut[tag + "x1"] + off] * (fx * fy))
        out = g if out is None else (out * lut["w"] + g * (1.0 - lut["w"]))
    return out.astype(np.uint8)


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
