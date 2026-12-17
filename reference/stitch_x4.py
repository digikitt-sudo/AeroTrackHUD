"""Stitch two Insta360 X4 fisheye frames into one 360 image (one-lens-wins seam).
Usage: python3 stitch_x4.py inside_lens.jpg nose_lens.jpg out.jpg [settings.json]
Defaults were set by eye. Tune them with tune_x4.py, which writes settings.json."""
import sys, json, cv2, numpy as np

# name: (default, min, max, step, label)
PARAMS = {
    "focal":   (593, 540, 650, 1,   "Lens scale (far objects don't meet)"),
    "rim":     (968, 930, 1000, 1,  "Image circle radius (trim blue edge)"),
    "yaw":     (0, -5, 5, .1,       "Inside lens: left / right"),
    "pitch":   (0, -5, 5, .1,       "Inside lens: up / down"),
    "roll":    (0, -5, 5, .1,       "Inside lens: twist"),
    "cx":      (0, -30, 30, 1,      "Inside lens: centre x"),
    "cy":      (0, -30, 30, 1,      "Inside lens: centre y"),
    "seam":    (90, 85, 95, .1,     "Seam position (higher favours nose lens)"),
    "search":  (3.7, 0, 6, .1,      "Seam freedom to avoid objects"),
    "feather": (1, .1, 6, .1,       "Edge softness"),
    "colour":  (1, 0, 1.5, .05,     "Colour matching"),
}
DEFAULTS = {k: v[0] for k, v in PARAMS.items()}

def stitch(A, B, settings=None, W=4096, show_seam=False):
    P = {**DEFAULTS, **(settings or {})}
    H = W // 2
    F, RIM = P["focal"]/2000, P["rim"]/2000
    n = A.shape[1]
    lon, lat = np.meshgrid((np.arange(W) + .5) / W * 2*np.pi - np.pi,
                           (np.arange(H) + .5) / H * np.pi - np.pi/2)
    dB = np.stack([np.cos(lat)*np.sin(lon), np.sin(lat), np.cos(lat)*np.cos(lon)], -1)
    rot = np.eye(3)
    for axis, key in (((0, 1, 0), "yaw"), ((1, 0, 0), "pitch"), ((0, 0, 1), "roll")):
        rot = cv2.Rodrigues(np.array(axis) * np.radians(P[key]))[0] @ rot
    dA = (dB * [-1, 1, -1]) @ rot.T  # other lens faces backwards, plus trim

    def warp(img, d, ox=0, oy=0):
        r = F*n*np.arccos(np.clip(d[..., 2], -1, 1))
        norm = np.maximum(np.hypot(d[..., 0], d[..., 1]), 1e-9)
        mx = (n/2 + ox + r*d[..., 0]/norm).astype(np.float32)
        my = (n/2 + oy + r*d[..., 1]/norm).astype(np.float32)
        return cv2.remap(img, mx, my, cv2.INTER_CUBIC).astype(np.float32), r < RIM*n

    a, va = warp(A, dA, P["cx"]*n/2000, P["cy"]*n/2000)
    b, vb = warp(B, dB)
    both = va & vb
    g = np.sqrt([np.median(a[both][:, c]) / max(np.median(b[both][:, c]), 1) for c in range(3)])
    a, b = np.clip(a/g, 0, 255).astype(np.float32), np.clip(b*g, 0, 255).astype(np.float32)

    # seam: cheapest path through the overlap ring
    NA, NT = 2048, 240
    az = np.linspace(-np.pi, np.pi, NA, endpoint=False)
    T = np.radians(np.linspace(P["seam"]-P["search"], P["seam"]+P["search"], NT))
    aa, tt = np.meshgrid(az, T)
    d = np.stack([np.sin(tt)*np.cos(aa), np.sin(tt)*np.sin(aa), np.cos(tt)], -1)
    mx = ((np.arctan2(d[..., 0], d[..., 2]) + np.pi) / (2*np.pi) * W - .5).astype(np.float32)
    my = ((np.arcsin(np.clip(d[..., 1], -1, 1)) + np.pi/2) / np.pi * H - .5).astype(np.float32)
    ring = lambda im: cv2.remap(im, mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP)
    sa, sb = ring(a), ring(b)
    cost = cv2.GaussianBlur(np.abs(sa - sb).sum(2), (9, 9), 0) + 1
    cost[ring((both*255).astype(np.uint8)) <= 250] = 1e5

    def path(start=None):
        D = cost[:, 0].astype(float)
        if start is not None:
            D = np.full(NT, 1e12); D[start] = cost[start, 0]
        back = np.zeros((NT, NA), int)
        for j in range(1, NA):
            s = np.stack([np.r_[D[1:], 1e12], D, np.r_[1e12, D[:-1]]])
            k = s.argmin(0)
            back[:, j] = np.arange(NT) + 1 - k
            D = s[k, np.arange(NT)] + cost[:, j]
        i = D.argmin() if start is None else start
        p = np.zeros(NA, int)
        for j in range(NA - 1, -1, -1):
            p[j] = i; i = back[i, j]
        return p

    p = path(); p = path(p[0])   # second pass closes the loop
    theta = np.arccos(np.clip(dB[..., 2], -1, 1))
    phi = np.arctan2(dB[..., 1], dB[..., 0])
    seam = np.interp(phi, az, T[p], period=2*np.pi)
    alpha = np.clip((seam - theta) / np.radians(P["feather"]) + .5, 0, 1)  # 1 = nose lens
    alpha[~va] = 1; alpha[~vb] = 0

    # soften the colour step at the seam
    def along(s):
        s = cv2.GaussianBlur(s, (31, 31), 0)
        return np.array([[np.interp(T[p[j]], T, s[:, j, c]) for c in range(3)] for j in range(NA)])
    diff = np.clip(along(sa) - along(sb), -60, 60).astype(np.float32)
    diff = cv2.GaussianBlur(np.tile(diff, (3, 1))[:, None, :], (1, 201), 40)[NA:2*NA, 0]
    fall = np.clip(1 - np.abs(theta - seam)/np.radians(35), 0, 1)**1.5
    fall *= np.clip(2*np.cos(lat), 0, 1)
    corr = .5*P["colour"]*np.stack([np.interp(phi, az, diff[:, c], period=2*np.pi) for c in range(3)], -1)*fall[..., None]
    al = alpha[..., None]
    out = np.clip(b + corr, 0, 255)*al + np.clip(a - corr, 0, 255)*(1 - al)
    out = out.astype(np.uint8)
    if show_seam:
        out[np.abs(seam - theta) < np.radians(.25)] = (0, 0, 255)
    return out

if __name__ == "__main__":
    settings = json.load(open(sys.argv[4])) if len(sys.argv) > 4 else None
    A, B = cv2.imread(sys.argv[1]), cv2.imread(sys.argv[2])
    cv2.imwrite(sys.argv[3], stitch(A, B, settings), [cv2.IMWRITE_JPEG_QUALITY, 92])
