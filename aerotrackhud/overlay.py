"""Burn the SAME HUD the browser shows into highlight clips — deterministic, no model involved.

Two surfaces, ONE design (the web mirror lives in web/src/App.jsx and must agree exactly):

  * top CARD BAND (full frame width): GPS group AGL(ft) / MSL(ft) / GS(kt) / VS(fpm), then MOTION group
    BANK / PITCH / G — every cell blanks to "—" when its channel is missing or the log went stale (>5 s
    without a fix). The stitched T+ clock is NOT a cell: it sits right-aligned at the band's top-right.
    The web cards render as SVG with the same viewBox so they occupy the same fraction of the frame.

  * lower-right PANEL (exactly the frame's bottom-right QUADRANT): an oblique view from BEHIND the
    aircraft — chase camera pitched ~25° below horizontal once airborne, ROTATING with course. Ground
    distance ahead is foreshortened toward the horizon (not a flat map anymore), cross-track runs
    sideways at full scale, and ABSOLUTE AGL lifts a point vertically at _AS px/m — exaggerated over
    the ground scale so the airborne path floats clearly ABOVE its ground shadow instead of collapsing
    onto it when flying level. The airplane glyph is a LOW-POLY 3D MODEL riding at the marker's own lifted
    point: a real light-aircraft scan mesh (quadric-decimated to 260 triangles) lives in BODY coordinates,
    rotated by the instant's
    roll/pitch (measured when the log's IMU was calibrated; on uncalibrated logs derived from the track —
    turn rate × speed / flight-path angle — feeding ONLY the glyph, never a card cell); faces pointing away
    from the camera are culled and each visible one is shaded by how much it points UP (top bright orange,
    belly dark) and drawn far-to-near — so it banks into turns, noses over climbs, and you can always tell
    which side is down.
    The flown path draws in ORANGE (thick) floating at its true height; dotted DROP LINES — one per
    _DROP_EVERY_FT feet of flown path, evenly spaced by DISTANCE and anchored where drawn — fall from it
    to the flat WHITE GROUND TRACK below, ending in a ringed circle at the point directly under the
    marker — that vertical is the altitude made visible. The not-yet-flown path is gray dashed (thin).
    EVERY dash on those two lines is a mark glued to an absolute flown-distance position too: it appears
    when the aircraft passes it and never crawls as fixes age out of the window.
    How far each reaches is pilot-adjustable per run (config tail_s / head_s; defaults 180 s back,
    60 s ahead). Real runways are thick white strokes with their SMALL designators at each threshold
    and the airport IDENT labelled just OUTSIDE the cluster's screen-right edge — never on
    top of a runway when the view rotates; a red/white compass rose sits at the panel's bottom-right
    corner (= the VIDEO frame's bottom-right corner, since the panel IS that quadrant) and keeps TRUE
    orientation honest (the red tip IS north — no letter). No grid.

  * upper-right PICTURE-FRAME PiP (only when the run carries raw .insv masters): a perspective view warped
    out of the dual fisheye by virtcam, oriented by the pilot's persisted look direction (config
    pip_yaw_deg / pip_pitch_deg — body-fixed like a real mounted camera: the horizon banks with the aircraft),
    magnified by pip_zoom and widened at fixed focal by pip_aspect; the lens MOUNT is the exact back-to-back
    flip of the gauge lens plus pilot knobs (tilt/twist/center/chirality — see virtcam.edit_bases).
    Strictly less than 1/3 of the frame width, drop
    shadow + rounded corners; its decode window is the PAIRED raw segment shifted by the measured
    footage<->footage offset K plus the pilot's pip_sync_s fine-adjust, so PiP content and main footage are the
    same instants. The web mirror renders this in a fragment shader over two <video> textures (live).

RESOLUTION: everything is designed in a 1920x1080 DESIGN space, but the canvases are RASTERIZED at
the footage's REAL resolution (probed with ffprobe): _world/_scene_at stay design-space and every draw call
multiplies coordinates, stroke widths, dashes, glyph and fonts by k = W/1920 — then that raster is drawn
at k*_SS and Lanczos-downsampled to native px, so edges are anti-aliased (PIL cannot AA on its own) and
the footage itself is NEVER upscaled or downscaled. The PiP canvas is the one exception: it draws straight
at k (its photographic content is gathered per display pixel — no super-sampling needed). The web mirrors
this with viewBox-scaled SVGs sized
as percentages of the video element, so live HUD and burned footage cover the identical fraction of the
frame at any resolution.

SMOOTHING: the stored track stays RAW (~1 Hz fixes). GEOMETRY interpolates at render time, exactly alike
on both surfaces (_world/_fix_at/_scene_at mirror App.jsx): position + height lerp linearly between the
surrounding fixes (bearing on the shortest arc), HOLD when a gap exceeds _STALE_S or no next fix exists,
blank before coverage or past _STALE_S stale. TEXT cells never interpolate: each shows its last raw
measurement held until the next fix replaces it (blank when stale), and the stitched clock ticks whole
seconds — a number jittering between samples is fabricated precision, not smoothing.

Burning streams RGBA canvases through rawvideo pipes into ffmpeg (ffv1 lossless intermediates at HUD
fps); each highlight window is composited in one pass per source segment it overlaps and multi-segment
windows are concatenated so file time == stitched global timeline time.
"""

import bisect
import json
import math
import os
import shutil
import subprocess
import tempfile

from . import virtcam
from .config import load_run_config
from .field import load_field
from .gps import load_gps
from .jsonio import write_json

_HUD_FPS = 10.0     # HUD CANVAS stream fps (cards band + map panel) — geometry interpolates continuously so
                    # every frame genuinely differs. The PiP does NOT ride this: it warps one frame per FOOTAGE
                    # frame (probe_fps of the source), because the live preview shows every decoded lens frame.
_SS = 3             # SUPER-SAMPLE factor for burned canvases: PIL raster drawing has no anti-aliasing,
                    # so every stroke/glyph edge would stair-step (the live SVG gets AA from the browser
                    # for free). Canvases draw at k*_SS then Lanczos down to native px.
_STALE_S = 5.0      # longer than this without a fresh fix -> blank the cards (no stale values)
_TAIL_S = 180.0     # DEFAULT seconds of flown track kept behind the marker — per-run override lives
_HEAD_S = 60.0      # in config.json (tail_s/head_s); these are only the fallback both surfaces start on
_DROP_EVERY_FT = 1000.0  # dotted drop line every N FEET of flown path — equal DISTANCE spacing anchored to
                         # fixed world points: a drop appears when the aircraft passes it and never moves
                         # again (a time-based rule re-anchored dots to newer fixes, so they crawled)
_TAIL_W, _HEAD_W = 3, 2  # flown track is thicker than the future path

# Shared HUD geometry in DESIGN space (a 1920x1080 frame; scaled to real resolution at burn time).
# MUST match the web mirror in App.jsx exactly. Zoomed so a field's two parallel runways (~90 m apart)
# separate enough for their designators to sit side by side.
_CARD_W, _CARD_H = 1920, 110  # FULL-WIDTH top-band canvas: data cells start at the left margin, and the
                              # stitched T+ clock is its own element right-aligned at the band's right end
_CELL_W = 165                 # design px per data cell (7 cells) — MUST match the web mirror
_MARGIN = 42                  # text inset from frame edges (both mirrors agree)
_PW, _PH = 960, 540           # panel fills EXACTLY the bottom-right quarter of the frame (both mirrors agree)
_CX, _CY = _PW / 2, _PH / 2   # ground point under the aircraft = panel origin; forward is always UP on screen
# The view DYNAMICALLY tilts and zooms with altitude (same ramp on both mirrors): ON THE SURFACE it is
# a plain top-down map at close zoom; by ~200 ft AGL it fully reads as the third-person CHASE camera —
# floating BEHIND and SLIGHTLY ABOVE the aircraft (~25° below horizontal, game-style), zoomed out so the
# whole airport stays visible during pattern work. The foreshortening factor is sin(camera depression):
# 1.0 = straight top-down (90°), the airborne value = sin(25°) ≈ 0.42 — ground ahead bunches hard toward
# the horizon while altitude lifts vertically, which is what makes the chase view read from behind.
_TILT_AIR = math.sin(math.radians(25.0))
_RAMP_M = 60.0              # AGL meters over which tilt + zoom interpolate (linear in height)
_S_GND, _S_AIR = 0.24, 0.12   # px per metre cross-track: ground detail -> airborne pattern overview
_AS_GND, _AS_AIR = 0.72, 0.36  # px per metre of ALTITUDE — exaggerated vs the (foreshortened) ground scale
                             # so climbs/descents read as slopes and drop lines dominate the vertical
_RWY_W = 4.0                  # runway stroke width in px (visual only; sub-pixel at this scale)
# Dash marks on the ground track and future path are anchored by DISTANCE too — the dash analogue of the
# drop-line rule: ON intervals sit at fixed meters of flown path, so every mark is glued to its own world
# point — it appears when the aircraft passes it and never crawls. (A per-frame restart at the moving
# window edge made the dashes slide as fixes aged out of the tail — the "moving" dotted line.) Meters are
# chosen so the SURFACE map keeps its old 4/5 px density at ground scale _S_GND.
_DASH_GND = (4.0 / _S_GND, 5.0 / _S_GND)    # (on, gap) meters of flown path — white ground track
_DASH_HEAD = (5.0 / _S_GND, 4.0 / _S_GND)    # (on, gap) meters of flown path — gray future path

# The airplane glyph is a LOW-POLY 3D MODEL in BODY coordinates (x right, y forward, z up; px): a real
# light-aircraft scan mesh quadric-decimated to these 260 triangles over 132 shared verts, scaled ×1.5 to a
# ~44 px span. _scene_at rotates every vertex AND face normal by this
# instant's
# roll/pitch into world axes, culls faces pointing away from the camera, shades each visible face by how
# much it points UP (top bright orange, belly/side dark) and draws far-to-near — real volume with honest
# shading instead of a flat decal. The icon stays ISOTROPIC in body coords: its up axis maps at plain
# cross-track weight (k=1), NOT the ×3 altitude exaggeration world points get — that exaggeration is what
# made it read tall.


def _plane_model():
    """Shared model data: vertex list (body px), face index triples ordered so cross(v1-v0, v2-v0) points
    OUTWARD, and the precomputed unit body normals. Identical construction in both mirrors."""
    verts = [
        (2.28, -16.83, 1.215), (1.395, 15.3, 3.03), (9.63, -15.75, 0.66), (-2.01, -18.96, 1.695),
        (-11.49, -1.335, 0.765), (-0.81, -18.735, 1.86), (-2.235, -17.07, 0.06), (2.175, -17.055, 0.045),
        (-4.89, 6.525, -1.215), (-1.905, -18.96, -1.41), (4.845, 6.51, -1.2), (4.245, -2.445, -1.29),
        (-4.08, 3.135, 0.825), (5.235, 8.43, -8.55), (14.475, 7.035, -0.135), (6.18, 7.905, -5.295),
        (0.6, 16.68, 2.205), (6.285, 5.94, -9.6), (1.59, 15.525, 1.35), (1.47, 17.355, -1.065),
        (4.125, 7.89, -0.06), (4.125, 4.365, 0.645), (-0.225, 18.96, -0.435), (2.55, 15.48, 1.95),
        (0.69, 15.555, -1.38), (21.645, 0.57, 1.965), (21.75, 6.39, 0.765), (1.575, -2.265, -3.735),
        (21.555, 0.525, 0.645), (0.57, -11.85, -2.445), (6.195, 4.935, -4.86), (-21.705, 0.555, 1.89),
        (9.54, -15.87, 1.545), (4.035, -2.835, -2.865), (1.575, 8.595, -3.6), (9.6, -12.825, 1.71),
        (12.465, -1.125, 0.885), (2.88, -12.0, 1.965), (-21.75, 5.97, 1.905), (-21.75, 6.39, 0.735),
        (3.555, 8.685, -2.565), (3.0, -12.015, 0.69), (-3.9, 7.89, -1.32), (5.28, 3.315, -7.215),
        (-1.68, 8.01, 4.2), (-5.715, 4.575, -1.155), (4.74, 6.03, -9.51), (9.63, -12.81, 0.765),
        (-1.74, 5.55, 6.855), (-0.96, 2.955, 7.23), (-3.525, 6.945, 3.135), (3.915, -1.035, 3.135),
        (3.015, -1.305, 5.415), (4.74, 4.77, -4.8), (4.815, 8.25, -5.79), (-3.015, -1.245, 5.415),
        (-3.87, -0.765, 3.06), (-4.755, 4.935, -4.83), (-2.505, 15.405, 2.19), (4.77, 6.75, -4.56),
        (-3.255, 13.89, -0.12), (-2.865, -12.015, 2.025), (-1.38, 13.8, 3.42), (21.735, 6.015, 1.92),
        (1.86, -18.945, 1.605), (-2.265, 16.14, -4.695), (-1.635, 15.18, -2.04), (-0.375, 16.56, -1.56),
        (-1.08, 15.555, 1.77), (-9.885, 4.605, 1.05), (-2.415, -17.145, 1.17), (-0.93, 17.82, 1.905),
        (-9.735, -15.825, 1.065), (-9.63, -12.81, 1.725), (-4.14, 7.905, -0.06), (-4.185, -2.355, -1.275),
        (-0.105, -1.095, 6.405), (3.255, 13.845, -0.075), (4.245, -2.28, 0.45), (-4.29, -2.37, 0.3),
        (-1.65, -2.535, -3.705), (1.515, 15.45, -1.815), (-1.53, -3.6, 4.305), (1.53, -3.57, 4.275),
        (4.95, 4.605, -1.2), (-14.04, 7.065, -0.18), (0.375, -17.94, 9.435), (6.03, 6.51, -1.095),
        (0.57, -14.16, 9.66), (-5.76, 8.55, -8.28), (-4.77, 7.275, -4.815), (-4.785, 6.465, -9.48),
        (-5.235, 3.33, -7.545), (3.885, 7.8, -1.29), (1.215, -14.67, 2.37), (3.75, 8.055, 3.15),
        (-5.385, 16.575, -3.63), (-3.63, 8.295, -2.58), (-1.545, 8.43, -3.63), (2.88, 7.275, 3.78),
        (-6.27, 4.875, -4.875), (-21.705, 0.57, 0.675), (-4.05, -2.745, -2.85), (-6.285, 5.7, -9.66),
        (-0.645, -14.205, 9.525), (-6.225, 7.095, -4.515), (-4.08, 16.785, -6.255), (-1.755, 16.11, -0.645),
        (0.81, -10.89, 2.88), (-1.17, -14.445, 2.565), (0.57, -11.31, -8.475), (-0.69, -11.46, -7.62),
        (-0.105, -13.575, -9.585), (-0.465, -17.925, 9.6), (-3.9, -3.195, 3.195), (0.54, -14.31, -7.425),
        (1.875, -18.93, -1.44), (0.57, -12.15, -6.165), (-0.465, -11.595, -2.475), (0.99, 5.115, 7.455),
        (2.1, 16.38, 5.685), (2.415, 5.115, 6.03), (-3.015, -12.03, 0.72), (-0.78, -12.765, -2.445),
        (-0.525, -14.175, -7.065), (-9.585, -12.81, 0.765), (4.35, 16.275, 7.035), (1.83, 16.665, 1.29),
        (-6.045, 6.51, -1.095), (-0.915, -10.965, 2.955), (5.07, 16.53, 4.245), (-11.94, -1.26, -0.495)
    ]
    faces = [
        (127, 22, 71), (19, 22, 127), (19, 67, 22), (107, 71, 22), (22, 67, 107), (16, 127, 71), (120, 126, 130),
        (16, 130, 127), (16, 120, 130), (106, 107, 67), (96, 107, 106), (71, 68, 16), (65, 106, 67), (107, 68, 71),
        (16, 127, 120), (107, 65, 67), (96, 65, 107), (67, 19, 24), (19, 127, 18), (120, 127, 130), (96, 106, 65),
        (120, 130, 126), (16, 18, 127), (107, 67, 24), (24, 19, 18), (68, 18, 16), (66, 24, 81), (66, 107, 24),
        (24, 23, 81), (18, 23, 24), (107, 58, 68), (18, 1, 23), (58, 1, 68), (68, 1, 18), (58, 62, 1),
        (107, 66, 60), (58, 107, 60), (81, 23, 77), (81, 77, 40), (34, 81, 40), (66, 81, 34), (74, 58, 60),
        (1, 95, 23), (23, 95, 77), (1, 99, 95), (77, 95, 20), (74, 50, 58), (77, 20, 40), (62, 58, 50),
        (66, 97, 60), (66, 34, 98), (97, 74, 60), (62, 99, 1), (66, 98, 97), (99, 62, 44), (44, 62, 50),
        (97, 42, 74), (13, 54, 15), (89, 105, 90), (13, 15, 17), (91, 89, 90), (40, 20, 93), (44, 119, 99),
        (17, 46, 13), (93, 20, 14), (17, 15, 30), (15, 54, 59), (74, 12, 50), (74, 42, 85), (103, 89, 91),
        (14, 87, 93), (42, 8, 128), (20, 63, 14), (121, 99, 119), (89, 100, 105), (39, 74, 85), (103, 100, 89),
        (105, 128, 90), (59, 87, 15), (97, 102, 42), (39, 38, 74), (128, 8, 90), (93, 87, 10), (46, 54, 13),
        (59, 10, 87), (84, 87, 14), (12, 56, 50), (54, 53, 59), (102, 75, 42), (14, 63, 26), (21, 63, 20),
        (50, 48, 44), (57, 91, 90), (15, 87, 30), (20, 95, 21), (10, 84, 93), (8, 42, 45), (12, 74, 69),
        (48, 119, 44), (46, 53, 54), (53, 10, 59), (74, 38, 69), (91, 57, 92), (46, 43, 53), (90, 8, 57),
        (105, 100, 128), (95, 51, 21), (53, 84, 10), (45, 42, 75), (95, 99, 51), (34, 27, 98), (40, 93, 11),
        (45, 57, 8), (84, 14, 11), (100, 45, 128), (30, 87, 84), (100, 57, 45), (84, 53, 30), (93, 84, 11),
        (91, 92, 103), (42, 128, 85), (46, 17, 43), (103, 92, 100), (17, 30, 43), (34, 40, 27), (100, 92, 57),
        (48, 49, 119), (53, 43, 30), (128, 45, 131), (52, 99, 121), (45, 75, 131), (85, 128, 131), (14, 26, 28),
        (38, 31, 69), (121, 119, 52), (21, 36, 63), (50, 55, 48), (55, 49, 48), (40, 33, 27), (78, 36, 21),
        (102, 97, 98), (38, 39, 31), (85, 101, 39), (21, 51, 78), (56, 55, 50), (69, 31, 4), (52, 51, 99),
        (40, 11, 33), (76, 119, 49), (26, 63, 28), (39, 101, 31), (27, 80, 98), (119, 76, 52), (55, 76, 49),
        (28, 63, 25), (12, 114, 56), (98, 80, 102), (63, 36, 25), (28, 25, 36), (14, 28, 11), (85, 131, 101),
        (101, 131, 31), (11, 28, 36), (12, 69, 4), (31, 131, 4), (12, 4, 79), (82, 55, 56), (82, 76, 55),
        (11, 36, 78), (131, 75, 4), (4, 75, 79), (12, 79, 114), (51, 52, 83), (52, 76, 83), (56, 114, 82),
        (33, 11, 78), (102, 79, 75), (76, 82, 83), (102, 80, 9), (83, 37, 51), (27, 29, 80), (27, 33, 29),
        (78, 51, 41), (41, 51, 37), (41, 33, 78), (102, 9, 79), (61, 82, 114), (82, 129, 83), (29, 118, 80),
        (82, 61, 129), (33, 41, 116), (29, 33, 116), (80, 118, 123), (80, 123, 9), (83, 108, 37), (83, 129, 108),
        (79, 122, 114), (79, 9, 122), (37, 108, 94), (61, 114, 122), (117, 110, 111), (111, 118, 117), (118, 29, 117),
        (129, 109, 104), (129, 104, 108), (111, 110, 112), (47, 41, 37), (125, 61, 122), (125, 73, 61), (88, 108, 104),
        (6, 122, 9), (108, 88, 94), (47, 37, 35), (111, 124, 118), (117, 29, 115), (124, 123, 118), (123, 115, 29),
        (61, 73, 70), (123, 124, 115), (41, 47, 7), (125, 72, 73), (122, 6, 125), (112, 110, 117), (41, 7, 116),
        (37, 0, 35), (47, 35, 32), (109, 129, 61), (117, 115, 112), (125, 6, 72), (112, 124, 111), (112, 115, 124),
        (47, 32, 2), (0, 37, 64), (94, 64, 37), (104, 113, 88), (86, 94, 88), (123, 29, 9), (47, 2, 7),
        (0, 32, 35), (29, 116, 9), (73, 72, 70), (72, 6, 70), (7, 2, 32), (70, 3, 61), (3, 109, 61),
        (88, 113, 86), (7, 32, 0), (6, 3, 70), (109, 3, 5), (7, 0, 64), (109, 113, 104), (5, 113, 109),
        (7, 64, 116), (64, 94, 86), (5, 86, 113), (9, 3, 6), (5, 64, 86), (5, 3, 64), (116, 64, 9),
        (3, 9, 64)
    ]
    norms = []
    for f in faces:  # outward face normal = normalized cross of its first two edges
        a = tuple(verts[f[1]][i] - verts[f[0]][i] for i in range(3))
        b = tuple(verts[f[2]][i] - verts[f[0]][i] for i in range(3))
        n = (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])
        m = math.sqrt(sum(x * x for x in n))
        norms.append(tuple(x / m for x in n))
    return verts, faces, norms


_PLANE_V, _PLANE_F, _PLANE_N = _plane_model()
_DONE = (249, 115, 22, 255)               # orange — flown path + the glyph's fully up-lit faces
_DONE_SOFT = (249, 115, 22, 170)          # dotted drop lines off the flown path
_TODO = (148, 163, 184, 200)              # slate-gray — not-yet-flown path
_GND_COL = (226, 232, 240, 225)           # white ground-track line + current drop/circle
_RWY_COL = (248, 250, 252, 235)           # runways: thick white strokes
_LABEL = (203, 213, 225, 235)
_NEEDLE_N, _NEEDLE_S = (248, 113, 113, 240), (241, 245, 249, 235)  # compass halves


def _fmt_clock(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{(t % 3600) // 60:02d}:{t % 60:02d}"


# ------------------------------------------------------------- geometry ----

def _world(points, field):
    """Raw fixes -> shared WORLD frame — the exact math mirrored by the web's worldFrame(): local ENU
    meters + altitude m per fix, resolved bearings forward/back-filled, runways in world meters, cluster
    anchor. Scenes are NOT precomputed per fix: both surfaces interpolate this at render time
    (_fix_at/_scene_at) so the HUD GLIDES between the ~1 Hz fixes instead of stepping once per second."""
    pts = [p for p in points if p.get("lat") is not None and p.get("lon") is not None]
    n_pts = len(pts)
    lats = [float(p["lat"]) for p in pts]
    lons = [float(p["lon"]) for p in pts]
    lat0, lon0 = sum(lats) / n_pts, sum(lons) / n_pts
    kx = 111320.0 * math.cos(math.radians(lat0))  # m per degree longitude at this latitude

    e = [(lo - lon0) * kx for lo in lons]
    n = [(la - lat0) * 110540.0 for la in lats]
    a = [float(p["agl_ft"]) * 0.3048 if p.get("agl_ft") is not None else 0.0 for p in pts]  # AGL ft -> m
    ts = [float(p["t"]) for p in pts]

    # View bearing per fix — already RESOLVED upstream in gps.channels(); defensively forward-filled and
    # backfilled here too (a log that never carried a course falls to 0.0).
    brgs, last = [], None
    for p in pts:
        if p.get("course_deg") is not None:
            last = float(p["course_deg"])
        brgs.append(last)
    first_ok = next((b for b in brgs if b is not None), 0.0)
    brgs = [first_ok if b is None else b for b in brgs]

    rwy_world = []
    for r in (field or {}).get("runways") or []:
        le = ((float(r["le_lon"]) - lon0) * kx, (float(r["le_lat"]) - lat0) * 110540.0)
        he = ((float(r["he_lon"]) - lon0) * kx, (float(r["he_lat"]) - lat0) * 110540.0)
        rwy_world.append((le, he, str(r["le_ident"]), str(r["he_ident"])))
    ap = (field or {}).get("airport") or {}
    anchor = None
    if rwy_world:
        xs = [q[0] for rw in rwy_world for q in (rw[0], rw[1])]
        ys = [q[1] for rw in rwy_world for q in (rw[0], rw[1])]
        anchor = (sum(xs) / len(xs), sum(ys) / len(ys))

    # Which fixes carry a drop line: cumulative flown distance crosses every _DROP_EVERY_FT-th boundary.
    # Computed ONCE over the whole track, so anchors are absolute world points — a drop appears when the
    # aircraft passes it and stays glued there forever (equal spacing by DISTANCE, not time).
    d_m = _DROP_EVERY_FT * 0.3048
    s_cum, anchored = [0.0], [False]
    for j in range(1, n_pts):
        s_cum.append(s_cum[-1] + math.hypot(e[j] - e[j - 1], n[j] - n[j - 1]))
        anchored.append(int(s_cum[j] // d_m) > int(s_cum[j - 1] // d_m))
    return {"pts": pts, "e": e, "n": n, "a": a, "ts": ts, "s": s_cum, "brgs": brgs, "rwy": rwy_world,
            "anchor": anchor, "airport": ap, "lat0": lat0, "lon0": lon0, "kx": kx, "anchored": anchored}


def _cam_val(w, ch, t):
    """Camera-measured channel at content time t: linear interpolation on that channel's (already-smoothed,
    10 Hz) series — interpolating to canvas fps fabrices nothing. None before/after its coverage, and None
    for the whole channel when this run carries no camera series. Glued to FOOTAGE content, never slid by the
    clock belief: it coincides with the fix-derived channels exactly when the applied offset is the true one."""
    rows = (w.get("cam") or {}).get(ch)
    if not rows:
        return None
    ts, vs = rows
    if t < ts[0] or t > ts[-1]:
        return None
    i = bisect.bisect_right(ts, t)
    if i == 0:
        return float(vs[0])
    if i >= len(ts):
        return float(vs[-1])
    f = (t - ts[i - 1]) / (ts[i] - ts[i - 1]) if ts[i] > ts[i - 1] else 0.0
    return float(vs[i - 1]) + (float(vs[i]) - float(vs[i - 1])) * f


def _fix_at(w, t):
    """THE geometry smoothing rule — identical in both mirrors: linearly interpolate the surrounding raw
    fixes' POSITION and HEIGHT at time t (bearing on the shortest arc); HOLD a's values when there is no
    next fix or the gap exceeds _STALE_S; None before coverage or once the last fix ages past _STALE_S.
    Only GEOMETRY interpolates — it is what makes the glyph glide. Text channels deliberately do NOT:
    every card cell shows the last raw measurement, held until the next fix replaces it (blank when
    stale). A number jittering between samples would be fabricated precision."""
    ts = w["ts"]
    i = bisect.bisect_right(ts, t)  # count of raw fixes at or before t
    if i == 0:
        return None  # before coverage -> honestly blank
    a = w["pts"][i - 1]
    ta = float(a["t"])
    if t - ta > _STALE_S:
        return None  # stale -> honestly blank
    b = w["pts"][i] if i < len(w["pts"]) else None
    keys = ("lat", "lon", "agl_ft", "bank_deg", "pitch_deg", "turn_bank_deg",
            "path_angle_deg")  # geometry only — the cards read raw held fixes, never this dict
    r = {}
    if b is not None and (float(b["t"]) - ta) <= _STALE_S:
        f = (t - ta) / (float(b["t"]) - ta)
        for key in keys:
            va, vb = a.get(key), b.get(key)
            if va is not None and vb is not None:
                r[key] = float(va) + (float(vb) - float(va)) * f
            elif va is not None:
                r[key] = float(va)  # channel only exists on one side -> hold, never invent
        ba, bb = w["brgs"][i - 1], w["brgs"][i]
        d = ((bb - ba + 180.0) % 360.0) - 180.0  # shortest arc, always
        r["brg"] = (ba + d * f) % 360.0
    else:
        for key in keys:
            if a.get(key) is not None:
                r[key] = float(a[key])
        r["brg"] = w["brgs"][i - 1]
    return r


def _dash_segs(pts, sv, on_m, gap_m):
    """Polyline dashed at FIXED flown-distance positions — the dash analogue of the drop-line rule: ON
    intervals are [k·P, k·P+on) meters of ABSOLUTE path distance (P = on+gap), so every mark is glued to
    its own world point and never crawls as fixes age out of the window. Returns one 2-point segment per
    visible dash, clipped where it crosses a boundary. Identical arithmetic in the web mirror."""
    p = on_m + gap_m
    segs = []
    for (x1, y1), (x2, y2), s1, s2 in zip(pts, pts[1:], sv, sv[1:]):
        if s2 <= s1:
            continue  # zero ground displacement -> no dash marks to draw there
        k = math.floor(s1 / p)
        while k * p < s2:
            a, b = max(s1, k * p), min(s2, k * p + on_m)
            if b > a:
                f1, f2 = (a - s1) / (s2 - s1), (b - s1) / (s2 - s1)
                segs.append([[x1 + (x2 - x1) * f1, y1 + (y2 - y1) * f1],
                             [x1 + (x2 - x1) * f2, y1 + (y2 - y1) * f2]])
            k += 1
    return segs


def _scene_at(w, t, tail_s=_TAIL_S, head_s=_HEAD_S, zoom=1.0):
    """The scene drawn at time t: raw fixes within [t-tail_s, t+head_s] projected into the interpolated
    fix's heading-up chase frame, with that interpolated point appended as the live tip of tail/gnd/head —
    so the flown line always ends exactly under the gliding glyph. gnd/head come back as LISTS OF DASH
    SEGMENTS anchored to absolute flown distance (never crawl); tail is the solid orange polyline. Dynamic
    tilt/zoom ramp on THIS instant's height; None (blank) when _fix_at says there is no honest data."""
    r = _fix_at(w, t)
    if r is None:
        return None
    ts, e, n, a, s = w["ts"], w["e"], w["n"], w["a"], w["s"]
    tl_end = bisect.bisect_left(ts, t)  # raw fixes strictly before t (the current position IS r now)
    after = bisect.bisect_right(ts, t)  # ...and strictly after start here
    lo = bisect.bisect_left(ts, t - tail_s)
    hi = bisect.bisect_right(ts, t + head_s)

    b = math.radians(r["brg"])
    sb, cb = math.sin(b), math.cos(b)
    ei0 = (float(r["lon"]) - w["lon0"]) * w["kx"]  # interpolated position = the frame origin
    ni0 = (float(r["lat"]) - w["lat0"]) * 110540.0
    h0 = float(r["agl_ft"]) * 0.3048 if r.get("agl_ft") is not None else 0.0

    # Dynamic view: linear ramp on THIS instant's height — top-down map + close zoom on the surface;
    # chase-cam (behind & slightly above) foreshortened view + overview zoom by _RAMP_M m AGL.
    g = min(1.0, max(0.0, h0 / _RAMP_M))
    s_i = (_S_GND + (_S_AIR - _S_GND) * g) * zoom      # px per metre cross-track for this scene
    as_i = (_AS_GND + (_AS_AIR - _AS_GND) * g) * zoom  # px per metre of altitude for this scene
    tilt_i = 1.0 - (1.0 - _TILT_AIR) * g               # ground foreshortening factor

    def tf(ea, na, ha=None):
        """ENU meters -> screen px in THIS instant's frame; ha=None projects onto the ground. ABSOLUTE
        AGL lifts the point vertically (exaggerated on purpose)."""
        de, dn = ea - ei0, na - ni0
        along, cross = de * sb + dn * cb, de * cb - dn * sb
        x = _CX + cross * s_i
        y = _CY - along * s_i * tilt_i  # ground foreshortened toward the horizon (airborne)
        if ha is not None:
            y -= ha * as_i
        return (x, y)

    rp, gp = tf(ei0, ni0, h0), tf(ei0, ni0)  # the aircraft's lifted point + its ground shadow
    tail = [tf(e[j], n[j], a[j]) for j in range(lo, tl_end)] + [rp]
    # Flown distance AT the interpolated tip — same interpolation _fix_at applied to position (held when
    # there is no next fix or the gap went stale), so dash boundaries keep landing on fixed world points.
    ta = ts[after - 1]
    if after < len(ts) and (ts[after] - ta) <= _STALE_S:
        s_tip = s[after - 1] + (s[after] - s[after - 1]) * ((t - ta) / (ts[after] - ta))
    else:
        s_tip = s[after - 1]
    gnd = _dash_segs([tf(e[j], n[j]) for j in range(lo, tl_end)] + [gp],
                     [s[j] for j in range(lo, tl_end)] + [s_tip], *_DASH_GND)
    head = _dash_segs([rp] + [tf(e[j], n[j], a[j]) for j in range(after, hi)],
                      [s_tip] + [s[j] for j in range(after, hi)], *_DASH_HEAD)

    # Drop lines: current fix first (drawn white with the ringed circle), then every ANCHORED fix in the
    # window — anchors were picked once in _world at equal-distance spacing, so each drop appears when the
    # aircraft passes it and stays glued to its own world point forever. Identical rule in both mirrors.
    drops = [[rp, gp]]
    for j in range(tl_end - 1, lo - 1, -1):
        if w["anchored"][j]:
            drops.append([tf(e[j], n[j], a[j]), tf(e[j], n[j])])

    # The airplane glyph — a LOW-POLY 3D MODEL: every body-coordinate vertex AND face normal rotated by this
    # instant's pitch/roll into world axes (MEASURED bank/pitch where calibrated; else the track-derived pair,
    # which feeds ONLY this glyph and never a card cell). When this run carries camera-IMU channels they REPLACE
    # both per-fix styles — same positive-right/nose-up convention, read at the playhead on the content axis.
    # Faces pointing away from the camera are culled; each visible one is shaded by how much it points UP (top
    # bright orange, belly/side dark) and drawn far-to-near. Wings-level with no attitude data = a clean
    # top-lit model, nose along the flight path.
    if w.get("cam"):
        bv, pv = _cam_val(w, "bank", t), _cam_val(w, "pitch", t)
    else:
        bv = r.get("bank_deg")
        if bv is None:
            bv = r.get("turn_bank_deg")
        pv = r.get("pitch_deg")
        if pv is None:
            pv = r.get("path_angle_deg")
    th = math.radians(float(pv)) if pv is not None else 0.0
    ph = math.radians(float(bv)) if bv is not None else 0.0
    ct, st = math.cos(th), math.sin(th)
    cf, sf = math.cos(ph), math.sin(ph)
    f3e, f3n, f3u = sb * ct, cb * ct, st                                       # nose axis in (E, N, up)
    l3e, l3n, l3u = cb * cf + sb * st * sf, -sb * cf + cb * st * sf, -ct * sf  # right-wing axis
    u3e, u3n, u3u = l3n * f3u - l3u * f3n, l3u * f3e - l3e * f3u, l3e * f3n - l3n * f3e  # body-up axis
    k = 1.0  # isotropic icon: the model's own up axis maps at plain cross-track weight, NOT the ×3
             # altitude exaggeration world points get (that exaggeration is what made the glyph read tall)
    nmag = math.hypot(k, tilt_i)
    vce, vcn, vcw = -k * sb / nmag, -k * cb / nmag, tilt_i / nmag  # unit toward camera (back + up)
    die, din, diu = k * sb / nmag, k * cb / nmag, -tilt_i / nmag   # into screen — painter sort runs on this
    lit = []
    for f, nb in zip(_PLANE_F, _PLANE_N):
        ne = nb[0] * l3e + nb[1] * f3e + nb[2] * u3e
        nn = nb[0] * l3n + nb[1] * f3n + nb[2] * u3n
        nu = nb[0] * l3u + nb[1] * f3u + nb[2] * u3u
        if ne * vce + nn * vcn + nu * vcw <= 1e-9:
            continue  # faces away from (or exactly edge-on to) the camera — hidden on a solid object
        pts, dz = [], 0.0
        for i in f:
            bx, by, bz = _PLANE_V[i]
            qe = bx * l3e + by * f3e + bz * u3e
            qn = bx * l3n + by * f3n + bz * u3n
            qu = bx * l3u + by * f3u + bz * u3u
            pts.append((rp[0] + (qe * cb - qn * sb), rp[1] - (qe * sb + qn * cb) * tilt_i - qu * k))
            dz += qe * die + qn * din + qu * diu
        g = 0.35 + 0.65 * max(0.0, nu)  # shade by UP-facingness of the normal: top bright, belly dark
        lit.append((round(dz / len(f) * 1000), pts, (round(249 * g), round(115 * g), round(22 * g))))
    lit.sort(key=lambda x: -x[0])  # far faces first — quantized so both languages order EXACT ties alike
    plane = [{"pts": p, "rgb": c} for _, p, c in lit]

    rwys_screen = [
        {"le": tf(rw[0][0], rw[0][1]), "he": tf(rw[1][0], rw[1][1]), "li": rw[2], "hi": rw[3]}
        for rw in w["rwy"]
    ]
    # Smart label sides: rank runways by mean screen-x so a parallel pair's designators sit on their
    # OUTSIDE; a lone runway centers over its ends — identical rule in both mirrors.
    if rwys_screen:
        mids = sorted(range(len(rwys_screen)),
                      key=lambda kk: (rwys_screen[kk]["le"][0] + rwys_screen[kk]["he"][0]) / 2.0)
        for rank, kk in enumerate(mids):
            rwys_screen[kk]["side"] = 0 if len(mids) == 1 else (-1 if rank == 0 else (1 if rank == len(mids) - 1 else 0))
    f_screen = None
    if w["anchor"]:
        ax, ay = tf(w["anchor"][0], w["anchor"][1])
        # IDENT sits just OUTSIDE the cluster's screen-right edge — a point right of every runway
        # endpoint can never sit on a runway stroke, no matter how the view rotates. Left-aligned draw.
        rx = max(q[0] for rw in rwys_screen for q in (rw["le"], rw["he"])) if rwys_screen else ax
        f_screen = {"x": rx + 6.0, "y": ay + 5.0, "ident": w["airport"].get("ident", "")}

    return {"tilt": tilt_i, "tail": tail, "head": head, "gnd": gnd, "drops": drops, "plane": plane,
            "rwy": rwys_screen, "field": f_screen, "north": {"ux": -sb, "uy": -cb}}


# ------------------------------------------------------------- rendering ----

def _text(draw, xy, txt, fill, font, sc, anchor=None):
    """HUD text with a soft drop shadow AND a thin dark outline so glyphs pop over ANY footage (bright
    sky included) — no background slab. PIL has no blur: stacked translucent copies at increasing offsets
    fake it (the supersampled raster + Lanczos downsample soften the edges), and the main glyphs get a
    stroke for hard edge contrast. Offsets and stroke carry the draw scale `sc` — without that they would
    be sub-pixel after downsampling, which is what made burned text wash out over bright sky."""
    x, y = xy
    for o, a in ((3.0, 60), (2.0, 110), (1.2, 190)):
        draw.text((x + o * sc, y + o * sc), txt, fill=(0, 0, 0, a), font=font, anchor=anchor)
    draw.text((x, y), txt, fill=fill, font=font, anchor=anchor,
              stroke_width=max(1, round(0.35 * sc)), stroke_fill=(8, 12, 20, 200))


def _polyline(draw, pts, color, width):
    for a, b in zip(pts, pts[1:]):
        draw.line([a, b], fill=color, width=width)


def _dashed(draw, pts, color, width, on=5.0, gap=4.0):
    """Polyline drawn with an on/off dash — mirrors the web SVG's stroke-dasharray."""
    if len(pts) < 2:
        return
    state_on, remain, used = True, on, 0.0
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        ln = math.hypot(x2 - x1, y2 - y1)
        if ln <= 0:
            continue
        ux, uy = (x2 - x1) / ln, (y2 - y1) / ln
        walked = 0.0
        while walked < ln - 1e-9:
            take = min(ln - walked, remain - used)
            if state_on:
                draw.line(
                    [(x1 + ux * walked, y1 + uy * walked), (x1 + ux * (walked + take), y1 + uy * (walked + take))],
                    fill=color, width=width,
                )
            walked += take
            used += take
            if used >= remain - 1e-9:
                state_on = not state_on
                remain = on if state_on else gap
                used = 0.0


def _draw_card(pos, t_global, font_v, font_l, s):
    """Full-width top-band canvas for one fix (blank cells where a channel carries no data).

    Two labeled groups so per-cell labels stay short: the GPS chip crowns the four channels that come
    off the track log (GNSS altitude / ground speed); the MOTION chip crowns the iPad motion-sensor
    trio. The stitched clock is its OWN element, right-aligned at the band's top-right corner. `s` =
    k*_SS: drawn SUPER-SAMPLED and downsampled to native px by the caller (see _burn_window)."""
    from PIL import Image, ImageDraw

    card = Image.new("RGBA", (round(_CARD_W * s), round(_CARD_H * s)), (0, 0, 0, 0))
    dc = ImageDraw.Draw(card)
    pos = pos or {}  # a dict ALWAYS (possibly empty): with camera channels the trio can outlive stale fixes
    cells = [
        ("GPS", "AGL(ft)", f"{round(float(pos['agl_ft'])):,}" if pos.get("agl_ft") is not None else "\u2014"),
        (None, "MSL(ft)", f"{round(float(pos['ele_ft'])):,}" if pos.get("ele_ft") is not None else "\u2014"),
        (None, "GS(kt)", f"{float(pos['gs_kt']):.0f}" if pos.get("gs_kt") is not None else "\u2014"),
        (None, "VS(fpm)", f"{round(float(pos['fpm'])):,}" if pos.get("fpm") is not None else "\u2014"),
        ("MOTION", "BANK", f"{float(pos['bank_deg']):+.0f}\u00b0" if pos.get("bank_deg") is not None else "\u2014"),
        (None, "PITCH", f"{float(pos['pitch_deg']):+.0f}\u00b0" if pos.get("pitch_deg") is not None else "\u2014"),
        (None, "G", f"{float(pos['g_load']):.1f}" if pos.get("g_load") is not None else "\u2014"),
    ]
    for c, (chip, label, value) in enumerate(cells):
        x = (_MARGIN + c * _CELL_W) * s
        if chip:  # group tag above its cluster
            _text(dc, (x, 2 * s), chip, _DONE, font_l, s)
        _text(dc, (x, 30 * s), label, _LABEL, font_l, s)
        if value:
            _text(dc, (x, 52 * s), value, (255, 255, 255, 245), font_v, s)
    _text(dc, ((_CARD_W - _MARGIN) * s, 30 * s), f"T+{_fmt_clock(t_global)}", _LABEL, font_l, s, anchor="ra")
    return card


def _draw_panel(sc, s):
    """One fix's oblique scene rasterized at SUPER-SAMPLE scale `s` (= k*_SS; downsampled to native by
    the caller): white ground track + orange airborne path under the fixed glyph."""
    from PIL import Image, ImageDraw

    panel = Image.new("RGBA", (round(_PW * s), round(_PH * s)), (0, 0, 0, 0))
    if sc is None:
        return panel
    dp = ImageDraw.Draw(panel)
    sp = lambda p: (p[0] * s, p[1] * s)

    for r in sc["rwy"]:  # real runways: thick white strokes + small designator at each threshold
        dp.line([sp(r["le"]), sp(r["he"])], fill=_RWY_COL, width=max(1, int(round(_RWY_W * s))))
        for pt, lab in ((r["le"], r["li"]), (r["he"], r["hi"])):
            w = dp.textlength(lab, font=_FONT_R)  # _FONT_R is already loaded at design-px × s
            # Smart side: a parallel pair's labels sit on their OUTSIDE edges (screen-left runway's
            # label to its left, right one's to its right); a lone runway centers over its ends.
            x = pt[0] * s - w - 3.0 * s
            if r["side"] > 0:
                x = pt[0] * s + 3.0 * s
            elif r["side"] < 0:
                x = pt[0] * s - w - 3.0 * s
            else:
                x = pt[0] * s - w / 2.0
            _text(dp, (x, (pt[1] - 17) * s), lab, _LABEL, _FONT_R, s)
    f = sc["field"]
    if f:  # airport IDENT — left-aligned just outside the cluster's screen-right edge
        _text(dp, (f["x"] * s, f["y"] * s), f["ident"], _LABEL, _FONT_L, s)

    for pa, pg in sc["gnd"]:  # white ground track: dashes glued to fixed flown-distance marks
        dp.line([sp(pa), sp(pg)], fill=_GND_COL, width=max(1, int(round(2 * s))))
    for k, (pa, pg) in enumerate(sc["drops"]):  # dotted verticals: altitude made visible
        cur = k == 0
        _dashed(dp, [sp(pa), sp(pg)], _GND_COL if cur else _DONE_SOFT, max(1, int(round(1 * s))),
                on=2.0 * s, gap=3.0 * s)
        r = (4.0 if cur else 1.5) * s
        gx, gy = pg[0] * s, pg[1] * s
        dp.ellipse([gx - r, gy - r, gx + r, gy + r], fill=_GND_COL if cur else _DONE_SOFT)
    for pa, pb in sc["head"]:  # gray future path: same distance-anchored dashes
        dp.line([sp(pa), sp(pb)], fill=_TODO, width=max(1, int(round(_HEAD_W * s))))
    _polyline(dp, [sp(p) for p in sc["tail"]], _DONE, max(1, int(round(_TAIL_W * s))))

    nr = sc["north"]  # red/white compass rose at the panel's bottom-right corner — which IS the video
    cx2, cy2 = (_PW - 45) * s, (_PH - 45) * s  # frame's bottom-right corner (panel = that quadrant)
    ux, uy = nr["ux"], nr["uy"]
    px_, py_ = -uy, ux  # perpendicular
    tip_n = (cx2 + ux * 16 * s, cy2 + uy * 16 * s)
    tip_s = (cx2 - ux * 16 * s, cy2 - uy * 16 * s)
    p_l, p_r = (cx2 + px_ * 5 * s, cy2 + py_ * 5 * s), (cx2 - px_ * 5 * s, cy2 - py_ * 5 * s)
    dp.polygon([tip_n, p_l, p_r], fill=_NEEDLE_N)  # red half points to TRUE north (no letter needed:
    dp.polygon([tip_s, p_l, p_r], fill=_NEEDLE_S)  # the red tip IS the north needle)
    dp.ellipse([cx2 - 2 * s, cy2 - 2 * s, cx2 + 2 * s, cy2 + 2 * s], fill=(15, 23, 42, 220))

    for fc in sc["plane"]:  # the aircraft itself — low-poly 3D model drawn face by face (far to near),
        dp.polygon([sp(p) for p in fc["pts"]], fill=(*fc["rgb"], 255))  # each shaded by its up-facingness
    return panel


def _draw_pip(img, s, aspect):
    """One PiP frame: the warped perspective view (or None -> fully transparent) inside a 'picture frame' —
    rounded corners + offset drop shadow + thin light border, drawn at NATIVE scale `s` (= k; unlike the HUD
    canvases this one is NOT super-sampled: its content is photographic and the per-pixel tap gather IS its
    resampling, exactly how the browser shader gathers per device px). Geometry constants live in virtcam so
    the browser shader draws the identical frame. The shadow is one solid offset rounded rect (browser: same
    fill with a smoothstep edge — visually equivalent softness, both surfaces agree on shape and placement)."""
    from PIL import Image, ImageDraw

    cv = Image.new("RGBA", (round(virtcam.canvas_w(aspect) * s), round(virtcam.canvas_h() * s)), (0, 0, 0, 0))
    if img is None:
        return cv
    dp = ImageDraw.Draw(cv)
    pad = virtcam.PAD * s
    h_px, w_px = img.shape[0], img.shape[1]  # the warped view, already rasterized at this scale
    box = [pad, pad, pad + w_px, pad + h_px]
    r = round(virtcam.RAD * s)
    dp.rounded_rectangle([box[0] + virtcam.DX * s, box[1] + virtcam.DY * s, box[2] + virtcam.DX * s,
                          box[3] + virtcam.DY * s], radius=r, fill=(0, 0, 0, 150))  # drop shadow (down-right)
    mask = Image.new("L", (w_px, h_px), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w_px - 1, h_px - 1], radius=r, fill=255)
    cv.paste(Image.fromarray(img).convert("RGBA"), (round(pad), round(pad)), mask)
    dp.rounded_rectangle(box, radius=r, outline=(248, 250, 252, 235), width=max(1, int(round(2 * s))))
    return cv


_FONT_V = None  # loaded lazily in _burn_window (PIL import lives there)
_FONT_L = None
_FONT_R = None  # small font for runway designators


def probe_wh(path: str) -> tuple:
    """(width, height) of a source file's video stream — the HUD scales to the REAL resolution."""
    ffprobe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    out = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "json", path],
        capture_output=True, text=True, check=True, timeout=30,
    )
    st = json.loads(out.stdout)["streams"][0]
    return int(st["width"]), int(st["height"])





def _burn_window(src, w, tail_s, head_s, zoom, g_start: float, g_end: float, out_path: str, k: float, vc=None):
    """Composite HUD canvases onto ONE source segment's slice of a highlight window.

    `w` is the shared world frame (raw ~1 Hz fixes); every canvas frame interpolates it at its own
    instant (_fix_at/_scene_at) — the burned HUD GLIDES between fixes exactly like the live web HUD,
    no longer stepping once per second. A clip boundary never truncates the look-ahead windows: at the
    first frame of a clip the orange tail already holds the minutes before it and the gray head
    continues past its end — exactly what the web preview showed the pilot.

    `vc` (None when this run has no raw master) carries the paired raw segment + K + the pilot's cross-source
    time fine-adjust: content at main-local m sits at raw-local p = m + K + sync, so the PiP decode window is
    [lo+K+sync, hi+K+sync]. The warped perspective view rides in as a third overlay — top-right picture-frame,
    width from the persisted canvas aspect — on its OWN stream at FOOTAGE fps (src["fps"]): the live preview
    decodes and shows every lens frame, so burned PiP warps one frame per footage frame, never one per HUD tick.
    The HUD canvases themselves are UNCHANGED: cards + panel still ride the 10 Hz _HUD_FPS canvas grid.

    HUD canvases are rasterized at k*_SS (k = realWidth/1920) then Lanczos-downsampled to NATIVE px — PIL
    has no anti-aliasing, so this is what keeps stroke edges smooth instead of stair-stepped. The PiP canvas
    is drawn straight at native scale k and its content gathered per display pixel (the LUT grid is IMG*k),
    exactly how the browser shader gathers per device px. Footage is NEVER upscaled or downscaled."""
    from PIL import Image, ImageFont
    global _FONT_V, _FONT_L, _FONT_R
    k2 = k * _SS
    _FONT_V = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", round(40 * k2))
    _FONT_L = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", round(20 * k2))
    _FONT_R = ImageFont.truetype("/System/Library/Fonts/Menlo.ttc", round(9 * k2))

    seg_off = float(src["timeline_offset"])
    lo, hi = g_start - seg_off, min(g_end, seg_off + float(src["duration"])) - seg_off

    def pipe(path_out, size, fps=_HUD_FPS):
        return subprocess.Popen(
            ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgba",
             "-s", f"{size[0]}x{size[1]}", "-r", str(fps), "-i", "-",
             "-c:v", "ffv1", "-pix_fmt", "rgba", path_out],
            stdin=subprocess.PIPE)

    tmp = tempfile.mkdtemp(prefix="thud_hud_")
    cards, panel_mov = os.path.join(tmp, "cards.mov"), os.path.join(tmp, "panel.mov")
    cw, ch = round(_CARD_W * k), round(_CARD_H * k)
    pw, ph = round(_PW * k), round(_PH * k)
    pc, pp = pipe(cards, (cw, ch)), pipe(panel_mov, (pw, ph))
    gen = None
    if vc:  # frame-locked decode of the PAIRED raw master on its own local axis (p = m + K + sync), at FOOTAGE fps
        p_lo, p_hi = lo + float(vc["k_s"]) + float(vc["sync"]), hi + float(vc["k_s"]) + float(vc["sync"])
        gen = virtcam.decode_frames(vc["raw_source"], p_lo, p_hi, float(src["fps"]), int(vc["src_w"]), int(vc["src_h"]))
    pip_mov = os.path.join(tmp, "pip.mov")
    ppi = (pipe(pip_mov, (round(virtcam.canvas_w(vc["aspect"]) * k), round(virtcam.canvas_h() * k)), float(src["fps"]))
           if vc else None)
    try:
        n = int(math.ceil((hi - lo) * _HUD_FPS)) + 1
        key_card = None
        card_img = panel_img = None
        for i in range(n):
            tg = g_start + i / _HUD_FPS  # global stitched time this canvas frame stands for
            idx = bisect.bisect_right(w["ts"], tg)
            live = idx > 0 and (tg - float(w["pts"][idx - 1]["t"])) <= _STALE_S
            sec = int(tg)  # the clock cell is the only channel that ticks between fixes
            if (idx, live, sec) != key_card:  # text content changes ONLY on fix arrival / stale flip / second tick
                key_card = (idx, live, sec)    # -> rasterize the band once per change, re-pipe bytes otherwise
                pos = dict(w["pts"][idx - 1]) if live else {}
                if w.get("cam"):  # camera-measured trio replaces whatever the fix carried (same cells, same rule)
                    for fld, chan in (("bank_deg", "bank"), ("pitch_deg", "pitch"), ("g_load", "g")):
                        v = _cam_val(w, chan, tg)
                        if v is not None:
                            pos[fld] = v
                card_img = _draw_card(pos, tg, _FONT_V, _FONT_L, k2).resize((cw, ch), Image.LANCZOS)
            sc = _scene_at(w, tg, tail_s, head_s, zoom)  # interpolated GEOMETRY (None -> blank panel)
            panel_img = _draw_panel(sc, k2).resize((pw, ph), Image.LANCZOS)
            pc.stdin.write(card_img.tobytes())
            pp.stdin.write(panel_img.tobytes())
        if ppi:  # PiP stream at footage fps — one warped frame per FOOTAGE frame (content is photographic;
            n_p = int(math.ceil((hi - lo) * float(src["fps"]))) + 1  # the tap resample IS its anti-aliasing),
            for _ in range(n_p):  # so burned PiP moves as smoothly as the live preview, never at HUD tick rate
                rgb_h = next(gen, None)
                pip_img = _draw_pip(virtcam.warp_frame(rgb_h, vc["lut"]) if rgb_h is not None else None,
                                    k, vc["aspect"])
                ppi.stdin.write(pip_img.tobytes())
    finally:
        for p in (pc, pp) + ((ppi,) if ppi else ()):
            try:
                p.stdin.close()
            except BrokenPipeError:
                pass
            p.wait()

    # Cards band across the TOP (full width; clock right-aligned inside it), panel flush into the
    # bottom-right corner, PiP picture-frame at its design spot — all native px.
    fc = f"[0:v][1:v]overlay=0:{round(24 * k)}[t1];[t1][2:v]overlay=W-w:H-h"
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{lo:.3f}", "-to", f"{hi:.3f}", "-i", src["source"],
           "-i", cards, "-i", panel_mov]
    if ppi:
        fc += (f"[t2];[t2][3:v]overlay={round(virtcam.left(vc['aspect']) * k)}:{round(virtcam.TOP * k)}[out]")
        cmd += ["-i", pip_mov]
    else:
        fc += "[out]"
    # Burned-clip audio follows the pilot's pick (config knob): "main" = the mp4 footage's own track (input 0,
    # the default); "raw" = the paired .insv master's mic, read over its OWN local window (p = m + K + sync —
    # the same mapping the PiP video uses) as input 4. Live preview always plays the mp4's sound; this knob is
    # burned-clips-only, and a master without an audio track honestly yields silence ("a?" maps nothing).
    amap = "0:a?"
    if vc and vc.get("audio") == "raw":
        cmd += ["-ss", f"{p_lo:.3f}", "-to", f"{p_hi:.3f}", "-vn", "-i", vc["raw_source"]]
        amap = "4:a?"
    cmd += [
        "-filter_complex", fc,
        "-map", "[out]", "-map", amap,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
        "-c:a", "aac", out_path,
    ]
    subprocess.run(cmd, check=True)
    shutil.rmtree(tmp, ignore_errors=True)


def render_clips(run_dir: str) -> list:
    """Burn highlight windows into <run_dir>/highlights/*.mp4 (called only AFTER the pilot confirmed
    the clock alignment); updates highlights.json entries with run-relative clips. INCREMENTAL: a clip
    is re-rendered ONLY when its window changed since it was burned (item["burned"] records the exact
    window the current file shows) — nudging one window never re-renders the others, and a full pass
    over unchanged windows costs nothing."""
    gdoc = load_gps(run_dir)
    if not gdoc:
        raise ValueError("render_clips requires a gps_track.json (run the gps stage first)")
    fdoc = load_field(run_dir)
    # Burn ONLY the played timeline (MAIN segments). Raw .insv masters are a parallel capture — their IMU
    # already rode into gdoc["camera"]; their fisheye video is never concatenated footage and never burned.
    manifest = json.load(open(os.path.join(run_dir, "manifest.json")))
    sources = [s for s in manifest["sources"] if s.get("kind", "main") != "raw"]
    W, H = probe_wh(sources[0]["source"])  # footage keeps its native resolution; HUD scales to match
    k = W / 1920.0
    w = _world(gdoc["points"], fdoc or {})  # shared world frame; interpolation happens per canvas frame
    cfg = load_run_config(run_dir)  # the pilot's persisted trail window + zoom drive the burned HUD too
    if gdoc.get("camera"):  # camera-measured attitude (content axis): per-channel (ts, values), None readings dropped
        cs = gdoc["camera"]["samples"]
        w["cam"] = {ch: ([r[0] for r in cs if r[j] is not None], [float(r[j]) for r in cs if r[j] is not None])
                    for j, ch in ((1, "bank"), (2, "pitch"), (3, "g"))}

    hpath = os.path.join(run_dir, "highlights.json")
    with open(hpath) as fh:
        data = json.load(fh)
    items = data.get("items", [])

    # Perspective view (raw masters present): ONE gather map for the whole run — look direction, zoom and
    # canvas aspect are fixed config like tail/head/zoom, and the warp math is resolution-independent so any
    # grid size agrees.
    vcfg = gdoc.get("virtcam")
    lut = None
    if vcfg and vcfg.get("lenses"):
        # Stored bases carry the exact back-to-back flip (rows of F at zero knobs); what footage cannot pin
        # down exactly (residual tilt, twist about its own axis, storage chirality, disk-center offset) is
        # applied HERE at use time — identical math to web/src editBases(), so live preview and burned pixels
        # agree by construction. The frozen seam curve (measured from footage under these same knobs) then
        # routes the cut per azimuth; near content still ghosts across the ramp: parallax.
        lenses = virtcam.edit_bases(vcfg["lenses"], cfg.pip_b_yaw_deg, cfg.pip_b_pitch_deg,
                                    cfg.pip_mount_roll_deg, cfg.pip_mount_mirrored)
        lut = virtcam.source_lut(lenses, int(vcfg["src_w"]), int(vcfg["src_h"]),
                                 cfg.pip_yaw_deg, cfg.pip_pitch_deg, cfg.pip_zoom, cfg.pip_aspect,
                                 round(virtcam.IMG * k), vcfg["seam"], cfg.pip_focal, cfg.pip_rim,
                                 cfg.pip_b_cx, cfg.pip_b_cy, cfg.pip_feather_deg, cfg.pip_colour)

    out_dir = os.path.join(run_dir, "highlights")
    os.makedirs(out_dir, exist_ok=True)

    for item in items:
        start, end = float(item["start"]), float(item["end"])
        prev = item.get("clip")
        prev_abs = os.path.normpath(os.path.join(run_dir, prev)) if prev else None
        b = item.get("burned")
        if (prev_abs and os.path.exists(prev_abs) and b
                and abs(float(b[0]) - start) < 1e-9 and abs(float(b[1]) - end) < 1e-9):
            continue  # window unchanged since this clip was burned — existing file stands untouched
        parts = []
        tmp = tempfile.mkdtemp(prefix="thud_clip_")
        try:
            for src in sources:  # every segment the window overlaps, burned slice by slice
                s0, s1 = float(src["timeline_offset"]), float(src["timeline_offset"]) + float(src["duration"])
                gs, ge = max(start, s0), min(end, s1)
                if ge <= gs:
                    continue
                vc = None
                if vcfg:  # the raw segment PAIRED with this main one (same clip order -> same offset)
                    seg = next((s for s in vcfg["segments"]
                                if abs(float(s["main_offset"]) - float(src["timeline_offset"])) < 1e-6), None)
                    if seg:
                        vc = {"lut": lut, "raw_source": seg["raw_source"], "k_s": seg["k_s"],
                              "sync": float(cfg.pip_sync_s), "aspect": float(cfg.pip_aspect),
                              "audio": cfg.audio_source,
                              "src_w": int(vcfg["src_w"]), "src_h": int(vcfg["src_h"])}
                part = os.path.join(tmp, f"part{len(parts)}.mp4")
                _burn_window(src, w, cfg.tail_s, cfg.head_s, cfg.zoom, gs, ge, part, k, vc)
                parts.append(part)
            if not parts:
                continue
            final = os.path.normpath(os.path.join(out_dir, f"{item['kind']}_{int(start)}s-{int(end)}s.mp4"))
            if len(parts) == 1:
                os.replace(parts[0], final)
            else:  # window spans a segment split — re-concat seamlessly (identical encode params)
                list_path = os.path.join(tmp, "concat.txt")
                with open(list_path, "w") as fh:
                    for p in parts:
                        fh.write(f"file '{os.path.abspath(p)}'\n")
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", list_path,
                     "-c", "copy", final],
                    check=True,
                )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        item["clip"] = os.path.relpath(final, run_dir)
        item["burned"] = [start, end]  # what the file on disk now shows
        if prev_abs and prev_abs != final and os.path.exists(prev_abs):
            os.remove(prev_abs)  # the old window's clip is gone

    keep = {os.path.normpath(os.path.join(run_dir, it["clip"])) for it in items if it.get("clip")}
    for f in os.listdir(out_dir):  # sweep clips whose window was removed since the last pass
        p = os.path.normpath(os.path.join(out_dir, f))
        if f.endswith(".mp4") and p not in keep:
            os.remove(p)

    write_json(hpath, data)
    return items
