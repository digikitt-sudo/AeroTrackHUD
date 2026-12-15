"""Virtual perspective camera rendered out of the RAW dual-fisheye master (the .insv side of a run).

The raw master carries two ~182° fisheye tracks. The virtual camera is ONE fixed-FOV pinhole view — it only
ever ORIENTS, never zooms — with MILD barrel distortion so it reads like a real fixed-angle action cam:

    pinhole:   theta = atan(r)                       (r = normalized radius in the view plane)
    barrel:    rd  = r(1 + K2 r^2),  K2 = -0.06       (inverse solved by BISECTION on the monotone branch —
                                                       fixed-point iteration diverges near saturation)

Fisheye radial model CONFIRMED equidistant (rs = f_dec * theta): a landmark visible in BOTH lenses sums to
168.5 deg of off-axis angle under this model vs 141 deg for orthographic — equidistant wins. The per-lens
radial scale comes straight from the parsed calibration: f_dec = (frame/2) / radians(half_fov_deg).

MOUNT MODEL (verified on real footage, not guessed): the X4 sits upright in the cabin facing FORWARD, so
decoded stream 0 is the lens looking forward over the cowl/prop and stream 1 looks aft into the cabin. Both
lenses are UPRIGHT (image-up == body-up — the pilot reads upright through the aft lens), a forward-facing
camera shows body-right on image-right, hence the aft lens shows body-LEFT on image-right. Body frame is
(F, R, D) = (forward, right, down), right-handed. The axes sit ~6 deg off exact collinearity (the landmark
pair summed to 168.5°, not 180°); that residual tilt is accepted and disclosed — the pilot steers around it.

The view direction is BODY-fixed like a real mounted camera: when the aircraft banks, the PiP horizon banks.
That is why virtcam needs no attitude channels at all — the footage content already moves with attitude.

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

# ---- virtual camera (fixed for the whole clip — only orientation moves, never zoom) ----------------------
FOV_DEG = 60.0   # fixed pinhole FOV at edge-center of the square canvas
K2 = -0.06       # mild barrel on the virtual camera; saturation radius sqrt(-1/(3*K2)) still covers the
                 # canvas diagonal (a stiffer k2 smeared garbage rings across the corners in testing)
_BISECT_ITERS = 48

# ---- PiP placement + "picture frame" styling, DESIGN space (must match the web mirror exactly) -------------
IMG = 384.0      # square perspective view side (< 1920/3 — strictly less than a third of the screen)
PAD = 6.0        # transparent padding inside the canvas around image + shadow
DX, DY = 8.0, 10.0   # drop-shadow offset (down-right), like a framed picture hanging on the wall
RAD = 8.0        # rounded corner radius (image AND shadow)
CANVAS_W = IMG + DX + 2 * PAD   # 404 design px wide
CANVAS_H = IMG + DY + 2 * PAD   # 406 design px tall
LEFT = 1920 - 42 - (PAD + IMG)  # canvas left so the IMAGE's right edge lands on the frame margin (1878)
TOP = 134.0      # canvas top: below the full-width card band (band ends at design y=110, gap 24)

# Body axes (forward, right, down) — right-handed. Lens bases in body coordinates (see module docstring):
_AXIS_A = (1.0, 0.0, 0.0); _RIGHT_A = (0.0, 1.0, 0.0); _DOWN_A = (0.0, 0.0, 1.0)   # stream 0: forward lens
_AXIS_B = (-1.0, 0.0, 0.0); _RIGHT_B = (0.0, -1.0, 0.0); _DOWN_B = (0.0, 0.0, 1.0)  # stream 1: aft lens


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


def source_lut(lenses: list, src_w: int, src_h: int, yaw_deg: float, pitch_deg: float, n: int) -> dict:
    """Precomputed gather map for the WHOLE run: every pixel of the n x n perspective canvas -> bilinear
    weights (integer corners + fractions) into the hstacked decode frame [lens0 | lens1]. Resolution-
    independent by construction: qx/qy are normalized so the edge-center ray is exactly FOV_DEG/2 off-axis
    at ANY grid size, and pixel centers sample at (i+0.5)/n on both surfaces."""
    axis_v, right_v, down_v = view_basis(yaw_deg, pitch_deg)
    t = math.tan(math.radians(FOV_DEG / 2.0))
    uu, vv = np.meshgrid(np.arange(n, dtype=np.float64), np.arange(n, dtype=np.float64))
    qx = ((uu + 0.5) / n - 0.5) * 2.0 * t   # normalized pinhole coords (pixel-center convention BOTH sides)
    qy = ((vv + 0.5) / n - 0.5) * 2.0 * t
    r = undistort(np.hypot(qx, qy))
    theta_v = np.arctan(r)                  # angle off the view axis (pinhole: r = tan(theta))
    phi = np.arctan2(qy, qx)
    sin_t, cos_t = np.sin(theta_v), np.cos(theta_v)
    d = [axis_v[i] * cos_t + (right_v[i] * np.cos(phi) + down_v[i] * np.sin(phi)) * sin_t for i in range(3)]

    cx, cy = (src_w - 1) / 2.0, (src_h - 1) / 2.0
    xs, ys = None, None
    mask_a = None
    for i, (a, m, dn) in enumerate(((_AXIS_A, _RIGHT_A, _DOWN_A), (_AXIS_B, _RIGHT_B, _DOWN_B))):
        c = d[0] * a[0] + d[1] * a[1] + d[2] * a[2]
        if i == 0:
            mask_a = c > 0.0                 # ray in the forward lens's hemisphere -> stream 0 supplies it
        theta_f = np.arccos(np.clip(c, -1.0, 1.0))          # equidistant off-axis angle
        du = d[0] * m[0] + d[1] * m[1] + d[2] * m[2]        # ray components along the lens image axes
        dv = d[0] * dn[0] + d[1] * dn[1] + d[2] * dn[2]
        rho = np.hypot(du, dv)
        f_dec = (src_w / 2.0) / math.radians(float(lenses[i]["half_fov_deg"]))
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
