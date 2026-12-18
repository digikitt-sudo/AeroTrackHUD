import React, { useEffect, useMemo, useRef, useState } from 'react'
import { getJSON, postJSON } from './api.js'

const STAGE_LABELS = {
  probe: 'Probe footage + stitch full.mp4',
  gps: 'Align GPS track (auto clock estimate)',
  highlights: 'Detect run-up/hold-short/takeoff/slip/landing windows',
}

// Clock-style time: h:mm:ss (e.g. 1176 -> "0:19:36")
export function fmtClock(s) {
  if (s == null || Number.isNaN(Number(s))) return '—'
  s = Math.round(Number(s))
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60
  const p = (n) => String(n).padStart(2, '0')
  return `${h}:${p(m)}:${p(sec)}`
}

function fmtBytes(b) {
  if (!b) return '—'
  const mb = b / 1e6
  return mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${Math.round(mb)} MB`
}

// Run-name suggestion: when every picked clip lives in the SAME folder (folder = analysis unit) that's
// the run name; otherwise fall back to the first file — drop extension + trailing clip number
// ("VID_20240101_120000_001.mp4" -> "VID_20240101_120000"). Spaces -> "_".
function suggestName(paths, root) {
  if (!paths.length) return ''
  const dirs = new Set(paths.map((p) => p.slice(0, p.lastIndexOf('/'))))
  if (dirs.size === 1) {
    const dir = [...dirs][0]
    if (dir && dir !== root) return dir.split('/').pop().replace(/\s+/g, '_') // loose clips sit AT the root -> filename fallback
  }
  const base = paths.map((p) => p.split('/').pop()).sort()[0].replace(/\.[^.]+$/, '')
  return base.replace(/[-_ ]\d+$/, '').trim().replace(/\s+/g, '_')
}

// ---- chunked, resumable upload: send file in slices, resync offset on mismatch.
async function uploadFileResumably(file, onProgress) {
  const { upload_id } = await postJSON('/api/uploads', { filename: file.name })
  let offset = 0
  const CHUNK = 8 * 1024 * 1024
  while (offset < file.size) {
    const buf = await file.slice(offset, Math.min(offset + CHUNK, file.size)).arrayBuffer()
    for (let attempt = 0; ; attempt++) {
      try {
        const res = await fetch(`/api/uploads/${upload_id}/chunk?offset=${offset}`, { method: 'POST', body: buf })
        if (res.status === 409) { // server knows better -> resume from its offset
          offset = (await getJSON(`/api/uploads/${upload_id}`)).received
          continue
        }
        if (!res.ok) throw new Error(`${res.status} ${await res.text()}`)
        offset = (await res.json()).offset
        break
      } catch (err) {
        if (attempt >= 3) throw err
        await new Promise((r) => setTimeout(r, 1000 * (attempt + 1)))
      }
    }
    onProgress(file.name, offset / file.size)
  }
  return upload_id
}

function JobPanel({ job }) {
  if (!job) return null
  const order = Object.keys(STAGE_LABELS).filter((s) => job.stages && s in job.stages)
  const icon = { running: '🔄', done: '✅', skipped: '⏭️' }
  return (
    <div className="clip-card" style={{ borderLeftColor: job.status === 'failed' ? '#ef4444' : '#38bdf8' }}>
      <div className="time">job: {job.status}{job.stage ? ` — ${STAGE_LABELS[job.stage] || job.stage}` : ''}</div>
      {order.map((s) => (
        <div key={s} style={{ fontSize: 13, padding: '2px 0' }}>
          {icon[job.stages[s]] || '⏳'} {STAGE_LABELS[s]}
        </div>
      ))}
      {job.error && <p style={{ color: '#fca5a5', fontSize: 13 }}>{job.error}</p>}
    </div>
  )
}

function RunList({ runs, open }) {
  if (!runs.length) return <div className="empty">No runs yet.</div>
  return (
    <div className="grid">
      {runs.map((r) => (
        <button key={r.name} className="card" onClick={() => open(r.name)}>
          <h3>✈️ {r.name}</h3>
          <div className="kv">
            <span>⏱ {fmtClock(r.duration_s)}</span>
            <span>🛰 {r.fix_count ?? '—'} fixes</span>
            {r.has_full && <span>🎬 full footage</span>}
            {r.highlight_count > 0 && <span>⭐ {r.highlight_count} window(s){r.burned_count ? ` · ${r.burned_count} burned` : ' — not cut yet'}</span>}
          </div>
          <div className="kv" style={{ marginTop: 8 }}>
            {r.job && <span className={`badge ${r.job.status === 'done' ? 'ok' : ''}`}>job: {r.job.status}</span>}
          </div>
        </button>
      ))}
    </div>
  )
}

// ---- Shared HUD design — MIRRORS aerotrackhud/overlay.py exactly (same numbers, same math). ----------
// Both surfaces draw in a 1920x1080 DESIGN space: the card band spans the FULL frame width at the top
// (7 equal cells from the left margin; the T+ clock is its own element right-aligned at the right edge)
// and the chase-cam panel fills EXACTLY the bottom-right QUADRANT. Burned canvases draw at
// (realWidth/1920)*3 then Lanczos-down to native px for anti-aliasing; here the SVGs are sized as
// percentages of the video element (100% / 50%), so live HUD and burned footage cover the identical
// fraction of the frame at any resolution.

export const CARD_W = 1920, CARD_H = 110
export const CELL_W = 165, MARGIN = 42 // matches overlay._CELL_W / _MARGIN
export const PW = 960, PH = 540 // panel == bottom-right quarter of the design frame
const CX = PW / 2, CY = PH / 2 // ground point under the aircraft = panel origin; forward is always UP on screen

// Dynamic view (mirrors overlay.py exactly): linear ramp on the fix's AGL height — a plain top-down
// map at close zoom ON THE SURFACE; by RAMP_M fully in third-person CHASE-cam mode, floating BEHIND
// and SLIGHTLY ABOVE the aircraft (~25° below horizontal, game-style) AND zoomed out so the whole
// airport stays visible during pattern work. Foreshortening factor = sin(camera depression).
const TILT_AIR = Math.sin((25 * Math.PI) / 180) // airborne ground foreshortening (1 = top-down, 0 = front)
const RAMP_M = 60                      // AGL meters over which tilt + zoom interpolate
const S_GND = 0.24, S_AIR = 0.12       // px per metre cross-track: ground detail -> pattern overview
const AS_GND = 0.72, AS_AIR = 0.36     // px per metre of ALTITUDE (exaggerated vs the foreshortened ground)
const RWY_W = 4                        // runway stroke width in px (visual only; sub-pixel at this scale)
const DROP_EVERY_FT = 1000             // dotted drop line every N FEET of flown path — equal DISTANCE spacing
                                       // anchored to fixed world points (mirrors overlay._DROP_EVERY_FT)
// Dash marks on the ground track and future path are anchored by DISTANCE too: ON intervals sit at fixed
// meters of flown path, so every mark is glued to its own world point and never crawls as fixes age out
// of the window (a per-frame restart at the moving edge made the dotted line appear to move). Meters are
// chosen so the SURFACE map keeps its old 4/5 px density at ground scale S_GND — mirrors overlay._DASH_*.
const DASH_GND = [4 / S_GND, 5 / S_GND]    // [on, gap] meters of flown path — white ground track
const DASH_HEAD = [5 / S_GND, 4 / S_GND]   // [on, gap] meters of flown path — gray future path
const TAIL_S = 180, HEAD_S = 60, STALE_S = 5 // DEFAULT flown-track / future-path windows (s); per-run
                                             // overrides arrive as sceneAt args from config.json

// The airplane glyph is a LOW-POLY 3D MODEL in BODY coordinates (x right, y forward, z up; px): a real
// light-aircraft scan mesh quadric-decimated to these 260 triangles over 132 shared verts, scaled ×1.5 to a
// ~44 px span. sceneAt rotates every vertex AND face normal by the instant's roll/pitch into world axes
// (body axes built from HEADING alone, so dragging spins the airplane exactly like the world it rides in),
// culls faces pointing away from the camera, shades each visible face by how much it points UP (top bright
// orange, belly dark) and draws far-to-near. The icon stays ISOTROPIC: body-up maps at plain cross-track
// weight (k=1×lift), NOT the ×3 altitude exaggeration world points get — that is what made it read tall.
function planeModel() { // identical construction to overlay._plane_model — same verts, faces, normals
  const verts = [
    [2.28, -16.83, 1.215], [1.395, 15.3, 3.03], [9.63, -15.75, 0.66], [-2.01, -18.96, 1.695],
    [-11.49, -1.335, 0.765], [-0.81, -18.735, 1.86], [-2.235, -17.07, 0.06], [2.175, -17.055, 0.045],
    [-4.89, 6.525, -1.215], [-1.905, -18.96, -1.41], [4.845, 6.51, -1.2], [4.245, -2.445, -1.29],
    [-4.08, 3.135, 0.825], [5.235, 8.43, -8.55], [14.475, 7.035, -0.135], [6.18, 7.905, -5.295],
    [0.6, 16.68, 2.205], [6.285, 5.94, -9.6], [1.59, 15.525, 1.35], [1.47, 17.355, -1.065],
    [4.125, 7.89, -0.06], [4.125, 4.365, 0.645], [-0.225, 18.96, -0.435], [2.55, 15.48, 1.95],
    [0.69, 15.555, -1.38], [21.645, 0.57, 1.965], [21.75, 6.39, 0.765], [1.575, -2.265, -3.735],
    [21.555, 0.525, 0.645], [0.57, -11.85, -2.445], [6.195, 4.935, -4.86], [-21.705, 0.555, 1.89],
    [9.54, -15.87, 1.545], [4.035, -2.835, -2.865], [1.575, 8.595, -3.6], [9.6, -12.825, 1.71],
    [12.465, -1.125, 0.885], [2.88, -12.0, 1.965], [-21.75, 5.97, 1.905], [-21.75, 6.39, 0.735],
    [3.555, 8.685, -2.565], [3.0, -12.015, 0.69], [-3.9, 7.89, -1.32], [5.28, 3.315, -7.215],
    [-1.68, 8.01, 4.2], [-5.715, 4.575, -1.155], [4.74, 6.03, -9.51], [9.63, -12.81, 0.765],
    [-1.74, 5.55, 6.855], [-0.96, 2.955, 7.23], [-3.525, 6.945, 3.135], [3.915, -1.035, 3.135],
    [3.015, -1.305, 5.415], [4.74, 4.77, -4.8], [4.815, 8.25, -5.79], [-3.015, -1.245, 5.415],
    [-3.87, -0.765, 3.06], [-4.755, 4.935, -4.83], [-2.505, 15.405, 2.19], [4.77, 6.75, -4.56],
    [-3.255, 13.89, -0.12], [-2.865, -12.015, 2.025], [-1.38, 13.8, 3.42], [21.735, 6.015, 1.92],
    [1.86, -18.945, 1.605], [-2.265, 16.14, -4.695], [-1.635, 15.18, -2.04], [-0.375, 16.56, -1.56],
    [-1.08, 15.555, 1.77], [-9.885, 4.605, 1.05], [-2.415, -17.145, 1.17], [-0.93, 17.82, 1.905],
    [-9.735, -15.825, 1.065], [-9.63, -12.81, 1.725], [-4.14, 7.905, -0.06], [-4.185, -2.355, -1.275],
    [-0.105, -1.095, 6.405], [3.255, 13.845, -0.075], [4.245, -2.28, 0.45], [-4.29, -2.37, 0.3],
    [-1.65, -2.535, -3.705], [1.515, 15.45, -1.815], [-1.53, -3.6, 4.305], [1.53, -3.57, 4.275],
    [4.95, 4.605, -1.2], [-14.04, 7.065, -0.18], [0.375, -17.94, 9.435], [6.03, 6.51, -1.095],
    [0.57, -14.16, 9.66], [-5.76, 8.55, -8.28], [-4.77, 7.275, -4.815], [-4.785, 6.465, -9.48],
    [-5.235, 3.33, -7.545], [3.885, 7.8, -1.29], [1.215, -14.67, 2.37], [3.75, 8.055, 3.15],
    [-5.385, 16.575, -3.63], [-3.63, 8.295, -2.58], [-1.545, 8.43, -3.63], [2.88, 7.275, 3.78],
    [-6.27, 4.875, -4.875], [-21.705, 0.57, 0.675], [-4.05, -2.745, -2.85], [-6.285, 5.7, -9.66],
    [-0.645, -14.205, 9.525], [-6.225, 7.095, -4.515], [-4.08, 16.785, -6.255], [-1.755, 16.11, -0.645],
    [0.81, -10.89, 2.88], [-1.17, -14.445, 2.565], [0.57, -11.31, -8.475], [-0.69, -11.46, -7.62],
    [-0.105, -13.575, -9.585], [-0.465, -17.925, 9.6], [-3.9, -3.195, 3.195], [0.54, -14.31, -7.425],
    [1.875, -18.93, -1.44], [0.57, -12.15, -6.165], [-0.465, -11.595, -2.475], [0.99, 5.115, 7.455],
    [2.1, 16.38, 5.685], [2.415, 5.115, 6.03], [-3.015, -12.03, 0.72], [-0.78, -12.765, -2.445],
    [-0.525, -14.175, -7.065], [-9.585, -12.81, 0.765], [4.35, 16.275, 7.035], [1.83, 16.665, 1.29],
    [-6.045, 6.51, -1.095], [-0.915, -10.965, 2.955], [5.07, 16.53, 4.245], [-11.94, -1.26, -0.495]
  ]
  const faces = [
    [127, 22, 71], [19, 22, 127], [19, 67, 22], [107, 71, 22], [22, 67, 107], [16, 127, 71], [120, 126, 130],
    [16, 130, 127], [16, 120, 130], [106, 107, 67], [96, 107, 106], [71, 68, 16], [65, 106, 67], [107, 68, 71],
    [16, 127, 120], [107, 65, 67], [96, 65, 107], [67, 19, 24], [19, 127, 18], [120, 127, 130], [96, 106, 65],
    [120, 130, 126], [16, 18, 127], [107, 67, 24], [24, 19, 18], [68, 18, 16], [66, 24, 81], [66, 107, 24],
    [24, 23, 81], [18, 23, 24], [107, 58, 68], [18, 1, 23], [58, 1, 68], [68, 1, 18], [58, 62, 1],
    [107, 66, 60], [58, 107, 60], [81, 23, 77], [81, 77, 40], [34, 81, 40], [66, 81, 34], [74, 58, 60],
    [1, 95, 23], [23, 95, 77], [1, 99, 95], [77, 95, 20], [74, 50, 58], [77, 20, 40], [62, 58, 50],
    [66, 97, 60], [66, 34, 98], [97, 74, 60], [62, 99, 1], [66, 98, 97], [99, 62, 44], [44, 62, 50],
    [97, 42, 74], [13, 54, 15], [89, 105, 90], [13, 15, 17], [91, 89, 90], [40, 20, 93], [44, 119, 99],
    [17, 46, 13], [93, 20, 14], [17, 15, 30], [15, 54, 59], [74, 12, 50], [74, 42, 85], [103, 89, 91],
    [14, 87, 93], [42, 8, 128], [20, 63, 14], [121, 99, 119], [89, 100, 105], [39, 74, 85], [103, 100, 89],
    [105, 128, 90], [59, 87, 15], [97, 102, 42], [39, 38, 74], [128, 8, 90], [93, 87, 10], [46, 54, 13],
    [59, 10, 87], [84, 87, 14], [12, 56, 50], [54, 53, 59], [102, 75, 42], [14, 63, 26], [21, 63, 20],
    [50, 48, 44], [57, 91, 90], [15, 87, 30], [20, 95, 21], [10, 84, 93], [8, 42, 45], [12, 74, 69],
    [48, 119, 44], [46, 53, 54], [53, 10, 59], [74, 38, 69], [91, 57, 92], [46, 43, 53], [90, 8, 57],
    [105, 100, 128], [95, 51, 21], [53, 84, 10], [45, 42, 75], [95, 99, 51], [34, 27, 98], [40, 93, 11],
    [45, 57, 8], [84, 14, 11], [100, 45, 128], [30, 87, 84], [100, 57, 45], [84, 53, 30], [93, 84, 11],
    [91, 92, 103], [42, 128, 85], [46, 17, 43], [103, 92, 100], [17, 30, 43], [34, 40, 27], [100, 92, 57],
    [48, 49, 119], [53, 43, 30], [128, 45, 131], [52, 99, 121], [45, 75, 131], [85, 128, 131], [14, 26, 28],
    [38, 31, 69], [121, 119, 52], [21, 36, 63], [50, 55, 48], [55, 49, 48], [40, 33, 27], [78, 36, 21],
    [102, 97, 98], [38, 39, 31], [85, 101, 39], [21, 51, 78], [56, 55, 50], [69, 31, 4], [52, 51, 99],
    [40, 11, 33], [76, 119, 49], [26, 63, 28], [39, 101, 31], [27, 80, 98], [119, 76, 52], [55, 76, 49],
    [28, 63, 25], [12, 114, 56], [98, 80, 102], [63, 36, 25], [28, 25, 36], [14, 28, 11], [85, 131, 101],
    [101, 131, 31], [11, 28, 36], [12, 69, 4], [31, 131, 4], [12, 4, 79], [82, 55, 56], [82, 76, 55],
    [11, 36, 78], [131, 75, 4], [4, 75, 79], [12, 79, 114], [51, 52, 83], [52, 76, 83], [56, 114, 82],
    [33, 11, 78], [102, 79, 75], [76, 82, 83], [102, 80, 9], [83, 37, 51], [27, 29, 80], [27, 33, 29],
    [78, 51, 41], [41, 51, 37], [41, 33, 78], [102, 9, 79], [61, 82, 114], [82, 129, 83], [29, 118, 80],
    [82, 61, 129], [33, 41, 116], [29, 33, 116], [80, 118, 123], [80, 123, 9], [83, 108, 37], [83, 129, 108],
    [79, 122, 114], [79, 9, 122], [37, 108, 94], [61, 114, 122], [117, 110, 111], [111, 118, 117], [118, 29, 117],
    [129, 109, 104], [129, 104, 108], [111, 110, 112], [47, 41, 37], [125, 61, 122], [125, 73, 61], [88, 108, 104],
    [6, 122, 9], [108, 88, 94], [47, 37, 35], [111, 124, 118], [117, 29, 115], [124, 123, 118], [123, 115, 29],
    [61, 73, 70], [123, 124, 115], [41, 47, 7], [125, 72, 73], [122, 6, 125], [112, 110, 117], [41, 7, 116],
    [37, 0, 35], [47, 35, 32], [109, 129, 61], [117, 115, 112], [125, 6, 72], [112, 124, 111], [112, 115, 124],
    [47, 32, 2], [0, 37, 64], [94, 64, 37], [104, 113, 88], [86, 94, 88], [123, 29, 9], [47, 2, 7],
    [0, 32, 35], [29, 116, 9], [73, 72, 70], [72, 6, 70], [7, 2, 32], [70, 3, 61], [3, 109, 61],
    [88, 113, 86], [7, 32, 0], [6, 3, 70], [109, 3, 5], [7, 0, 64], [109, 113, 104], [5, 113, 109],
    [7, 64, 116], [64, 94, 86], [5, 86, 113], [9, 3, 6], [5, 64, 86], [5, 3, 64], [116, 64, 9],
    [3, 9, 64]
  ]
  const norms = faces.map((f) => { // outward face normal = normalized cross of its first two edges
    const a = [0, 1, 2].map((i) => verts[f[1]][i] - verts[f[0]][i])
    const b = [0, 1, 2].map((i) => verts[f[2]][i] - verts[f[0]][i])
    const n = [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
    const m = Math.hypot(n[0], n[1], n[2])
    return [n[0] / m, n[1] / m, n[2] / m]
  })
  return { verts, faces, norms }
}
const PLANE = planeModel()

// Binary searches over w.ts (ascending fix times) — mirror Python's bisect_left / bisect_right exactly.
function lowerBound(ts, t) { let lo = 0, hi = ts.length; while (lo < hi) { const m = (lo + hi) >> 1; if (ts[m] < t) lo = m + 1; else hi = m } return lo } // first idx with ts[idx] >= t
function upperBound(ts, t) { let lo = 0, hi = ts.length; while (lo < hi) { const m = (lo + hi) >> 1; if (ts[m] <= t) lo = m + 1; else hi = m } return lo } // first idx with ts[idx] > t
const posMod = (x, m) => ((x % m) + m) % m // Python's % is always positive for a positive modulus

// Polyline dashed at FIXED flown-distance positions — the dash analogue of the drop-line rule: ON
// intervals are [k·P, k·P+on) meters of ABSOLUTE path distance (P = on+gap), so every mark is glued to
// its own world point and never crawls as fixes age out of the window. Returns one 2-point segment per
// visible dash, clipped where it crosses a boundary. Identical arithmetic in overlay._dash_segs.
function dashSegs(pts, sv, onM, gapM) {
  const p = onM + gapM, segs = []
  for (let j = 0; j < pts.length - 1; j++) {
    const s1 = sv[j], s2 = sv[j + 1]
    if (s2 <= s1) continue // zero ground displacement -> no dash marks to draw there
    const [x1, y1] = pts[j], [x2, y2] = pts[j + 1]
    for (let k = Math.floor(s1 / p); k * p < s2; k++) {
      const a = Math.max(s1, k * p), b = Math.min(s2, k * p + onM)
      if (b > a) {
        const f1 = (a - s1) / (s2 - s1), f2 = (b - s1) / (s2 - s1)
        segs.push([[x1 + (x2 - x1) * f1, y1 + (y2 - y1) * f1], [x1 + (x2 - x1) * f2, y1 + (y2 - y1) * f2]])
      }
    }
  }
  return segs
}

// Camera-measured channel at content time t: linear interpolation on that channel's (already-smoothed,
// 10 Hz) series — interpolating to frame rate fabricates nothing. null before/after its coverage, and for
// the whole channel when this run carries no camera series. Glued to FOOTAGE content, NEVER slid by the live
// clock belief: fix-derived channels slide with off; these coincide with them exactly when off is the truth.
function camVal(w, ch, t) {
  const rows = w.cam && w.cam[ch]
  if (!rows) return null
  const [ts, vs] = rows
  if (t < ts[0] || t > ts[ts.length - 1]) return null
  const i = upperBound(ts, t) // count of cam samples at or before t (>= 1 since t >= ts[0])
  if (i >= ts.length) return Number(vs[vs.length - 1])
  const f = ts[i] > ts[i - 1] ? (t - ts[i - 1]) / (ts[i] - ts[i - 1]) : 0
  return Number(vs[i - 1]) + (Number(vs[i]) - Number(vs[i - 1])) * f
}

// THE geometry smoothing rule — identical in both mirrors: linearly interpolate the surrounding raw
// fixes' POSITION and HEIGHT at time t (bearing on the shortest arc); HOLD a's values when there is no
// next fix or the gap exceeds STALE_S; null before coverage or once the last fix ages past STALE_S. Only
// GEOMETRY interpolates — it is what makes the glyph glide. Text channels deliberately do NOT: every
// card cell shows the last raw measurement, held until the next fix replaces it (blank when stale). A
// number jittering between samples would be fabricated precision.
function fixAt(w, t) {
  const i = upperBound(w.ts, t) // count of raw fixes at or before t
  if (i === 0) return null // before coverage -> honestly blank
  const a = w.pts[i - 1], ta = Number(a.t)
  if (t - ta > STALE_S) return null // stale -> honestly blank
  const b = i < w.pts.length ? w.pts[i] : null
  const keys = ['lat', 'lon', 'agl_ft', 'bank_deg', 'pitch_deg', 'turn_bank_deg', 'path_angle_deg'] // geometry only — the cards read raw held fixes, never this dict
  const r = {}
  if (b != null && Number(b.t) - ta <= STALE_S) {
    const f = (t - ta) / (Number(b.t) - ta)
    for (const key of keys) {
      const va = a[key], vb = b[key]
      if (va != null && vb != null) r[key] = Number(va) + (Number(vb) - Number(va)) * f
      else if (va != null) r[key] = Number(va) // channel only exists on one side -> hold, never invent
    }
    const ba = w.bearings[i - 1], bb = w.bearings[i]
    const d = posMod(bb - ba + 180, 360) - 180 // shortest arc, always
    r.brg = posMod(ba + d * f, 360)
  } else {
    for (const key of keys) if (a[key] != null) r[key] = Number(a[key])
    r.brg = w.bearings[i - 1]
  }
  return r
}

// Whole track -> shared WORLD frame: local ENU meters + altitude (m) per RAW fix, resolved view bearings
// forward/back-filled, real runways in world meters, cluster anchor. Nothing is precomputed per fix —
// both surfaces interpolate this at render time (fixAt/sceneAt) so the HUD GLIDES between the ~1 Hz
// fixes instead of stepping once per second.
function worldFrame(rawPts, field) {
  const pts = rawPts.filter((p) => Number.isFinite(p.lat) && Number.isFinite(p.lon))
  if (!pts.length) return null
  const lat0 = pts.reduce((s, p) => s + p.lat, 0) / pts.length
  const lon0 = pts.reduce((s, p) => s + p.lon, 0) / pts.length
  const kx = 111320 * Math.cos((lat0 * Math.PI) / 180) // m per degree longitude at this latitude
  const e = pts.map((p) => (p.lon - lon0) * kx)
  const n = pts.map((p) => (p.lat - lat0) * 110540)
  const a = pts.map((p) => (p.agl_ft != null ? Number(p.agl_ft) * 0.3048 : 0)) // AGL ft -> m
  const ts = pts.map((p) => Number(p.t))

  // Which fixes carry a drop line: cumulative flown distance crosses every DROP_EVERY_FT-th boundary.
  // Computed ONCE over the whole track, so anchors are absolute world points — a drop appears when the
  // aircraft passes it and stays glued there forever (equal spacing by DISTANCE, not time).
  const dM = DROP_EVERY_FT * 0.3048
  const sCum = [0]
  const anchored = [false]
  for (let j = 1; j < pts.length; j++) {
    sCum.push(sCum[j - 1] + Math.hypot(e[j] - e[j - 1], n[j] - n[j - 1]))
    anchored.push(Math.floor(sCum[j] / dM) > Math.floor(sCum[j - 1] / dM))
  }

  // View bearing per fix — already resolved + smoothed upstream in gps.channels(): logged course when
  // valid, else position-derived track angle; held while parked. Just read it (defensively forward-filled).
  const bearings = []
  let last = null
  for (const p of pts) {
    if (p.course_deg != null) last = Number(p.course_deg)
    bearings.push(last)
  }
  const firstOk = bearings.find((b) => b != null) ?? 0.0
  for (let i = 0; i < bearings.length; i++) if (bearings[i] == null) bearings[i] = firstOk

  const rwy = (((field && field.runways) || []).map((r) => ({
    le: [(Number(r.le_lon) - lon0) * kx, (Number(r.le_lat) - lat0) * 110540],
    he: [(Number(r.he_lon) - lon0) * kx, (Number(r.he_lat) - lat0) * 110540],
    li: String(r.le_ident), hi: String(r.he_ident),
  })))
  let anchor = null
  if (rwy.length) {
    const xs = rwy.flatMap((r) => [r.le[0], r.he[0]])
    const ys = rwy.flatMap((r) => [r.le[1], r.he[1]])
    anchor = [xs.reduce((s, v) => s + v, 0) / xs.length, ys.reduce((s, v) => s + v, 0) / ys.length]
  }
  return { pts, e, n, a, ts, sCum, bearings, rwy, anchor, airport: (field && field.airport) || {}, lat0, lon0, kx, anchored }
}

// The scene drawn at time t: raw fixes within [t-tailS, t+headS] projected into the interpolated fix's
// heading-up chase-cam frame (forward up, right cross-track, ABSOLUTE AGL lifting vertically so a level
// leg floats above its ground shadow), with that interpolated point appended as the live tip — so the
// flown line always ends exactly under the gliding glyph. gnd/head come back as LISTS OF DASH SEGMENTS
// anchored to absolute flown distance (never crawl); tail is the solid orange polyline. Identical math to
// aerotrackhud/overlay.py. `zoom` scales BOTH px/m scales together (pilot-adjustable like the trail
// windows; persisted in config.json).
// `cam` is the LIVE-ONLY camera steering from dragging the panel: rot = degrees added to the view
// bearing; dep = fixed camera depression (null = the dynamic top-down->chase ramp, what gets burned).
function sceneAt(w, t, tailS = TAIL_S, headS = HEAD_S, cam = null, zoom = 1) {
  const r = fixAt(w, t)
  if (!r) return null // before coverage / stale -> honestly blank (mirrors _scene_at)
  const rot = cam?.rot ?? 0
  const b = ((r.brg + rot) * Math.PI) / 180, sb = Math.sin(b), cb = Math.cos(b)
  const ei0 = (Number(r.lon) - w.lon0) * w.kx, ni0 = (Number(r.lat) - w.lat0) * 110540 // interpolated position = frame origin
  const h0 = r.agl_ft != null ? Number(r.agl_ft) * 0.3048 : 0

  // Dynamic view: linear ramp on THIS instant's height (identical rule to overlay.py).
  const g = Math.min(1, Math.max(0, h0 / RAMP_M))
  const s_i = (S_GND + (S_AIR - S_GND) * g) * zoom      // px per metre cross-track for this scene
  const as_i = (AS_GND + (AS_AIR - AS_GND) * g) * zoom   // px per metre of altitude for this scene
  const tilt_i = cam && cam.dep != null ? Math.sin((cam.dep * Math.PI) / 180) : 1 - (1 - TILT_AIR) * g
  // How much of the altitude lift is VISIBLE from this camera: straight-down (dep=90°) shows none —
  // the airborne path then lies exactly ON its ground shadow. Normalized so a fixed chase view (25°)
  // matches the auto ramp's full lift exactly; cam=null keeps today's burned-in behavior untouched.
  const lift = cam && cam.dep != null ? Math.cos((cam.dep * Math.PI) / 180) / Math.cos((25 * Math.PI) / 180) : 1

  const tf = (ea, na, ha) => {
    const de = ea - ei0, dn = na - ni0
    const along = de * sb + dn * cb, cross = de * cb - dn * sb
    let y = CY - along * s_i * tilt_i // ground foreshortened toward the horizon (airborne)
    if (ha !== undefined) y -= ha * as_i * lift // ABSOLUTE AGL lifts the point vertically (exaggerated on purpose)
    return [CX + cross * s_i, y]
  }

  const tlEnd = lowerBound(w.ts, t) // raw fixes strictly before t (the current position IS r now)
  const after = upperBound(w.ts, t) // ...and strictly after start here
  const lo = lowerBound(w.ts, t - tailS)
  const hi = upperBound(w.ts, t + headS)

  const rp = tf(ei0, ni0, h0), gp = tf(ei0, ni0) // the aircraft's lifted point + its ground shadow
  const tail = []
  for (let j = lo; j < tlEnd; j++) tail.push(tf(w.e[j], w.n[j], w.a[j]))
  tail.push(rp)

  // Flown distance AT the interpolated tip — same interpolation fixAt applied to position (held when
  // there is no next fix or the gap went stale), so dash boundaries keep landing on fixed world points.
  const ta = w.ts[after - 1]
  const sTip = after < w.ts.length && w.ts[after] - ta <= STALE_S
    ? w.sCum[after - 1] + (w.sCum[after] - w.sCum[after - 1]) * ((t - ta) / (w.ts[after] - ta))
    : w.sCum[after - 1]

  // Both lines come back as LISTS OF DASH SEGMENTS anchored to absolute flown distance (never crawl).
  const gndPts = [], gndSv = []
  for (let j = lo; j < tlEnd; j++) { gndPts.push(tf(w.e[j], w.n[j])); gndSv.push(w.sCum[j]) }
  gndPts.push(gp); gndSv.push(sTip)
  const gnd = dashSegs(gndPts, gndSv, DASH_GND[0], DASH_GND[1])
  const headPts = [rp], headSv = [sTip]
  for (let j = after; j < hi; j++) { headPts.push(tf(w.e[j], w.n[j], w.a[j])); headSv.push(w.sCum[j]) }
  const head = dashSegs(headPts, headSv, DASH_HEAD[0], DASH_HEAD[1])

  // Drop lines: current fix first, then every ANCHORED fix in the window — anchors were picked once in
  // worldFrame at equal-distance spacing, so each drop appears when the aircraft passes it and stays
  // glued to its own world point forever. Identical rule in both mirrors.
  const drops = [[rp, gp]]
  for (let j = tlEnd - 1; j >= lo; j--) {
    if (w.anchored[j]) drops.push([tf(w.e[j], w.n[j], w.a[j]), tf(w.e[j], w.n[j])])
  }

  // The airplane glyph — a LOW-POLY 3D MODEL: every body-coordinate vertex AND face normal rotated by this
  // instant's pitch/roll into world axes (body axes from HEADING alone — NOT the rotated view basis — so
  // dragging spins the airplane exactly like the world it rides in). Faces pointing away from the camera
  // are culled; each visible one is shaded by how much it points UP and drawn far-to-near. Attitude:
  // camera-measured channels REPLACE both styles when present; else MEASURED bank/pitch where calibrated,
  // else the track-derived pair (feeds ONLY this glyph, never cells).
  const hb = (Number(r.brg) * Math.PI) / 180, sh = Math.sin(hb), ch = Math.cos(hb)
  const bv = w.cam ? camVal(w, 'bank', t) : r.bank_deg != null ? Number(r.bank_deg) : r.turn_bank_deg != null ? Number(r.turn_bank_deg) : null
  const pv = w.cam ? camVal(w, 'pitch', t) : r.pitch_deg != null ? Number(r.pitch_deg) : r.path_angle_deg != null ? Number(r.path_angle_deg) : null
  const th = pv != null ? (pv * Math.PI) / 180 : 0, ph = bv != null ? (bv * Math.PI) / 180 : 0
  const ct = Math.cos(th), st = Math.sin(th), cf = Math.cos(ph), sf = Math.sin(ph)
  const f3e = sh * ct, f3n = ch * ct, f3u = st                                       // nose axis in (E, N, up)
  const l3e = ch * cf + sh * st * sf, l3n = -sh * cf + ch * st * sf, l3u = -ct * sf  // right-wing axis
  const u3e = l3n * f3u - l3u * f3n, u3n = l3u * f3e - l3e * f3u, u3u = l3e * f3n - l3n * f3e // body-up axis
  const k = lift // isotropic icon: body-up maps at plain cross-track weight (×lift for the live camera's
  // depression), NOT the ×3 altitude exaggeration world points get — that is what made the glyph read tall
  const nmag = Math.hypot(k, tilt_i)
  const vce = -k * sb / nmag, vcn = -k * cb / nmag, vcw = tilt_i / nmag // unit toward camera (back + up)
  const die = k * sb / nmag, din = k * cb / nmag, diu = -tilt_i / nmag  // into screen — painter sort runs on this
  const lit = []
  for (const [fi, f] of PLANE.faces.entries()) {
    const nb = PLANE.norms[fi]
    const ne = nb[0] * l3e + nb[1] * f3e + nb[2] * u3e
    const nn = nb[0] * l3n + nb[1] * f3n + nb[2] * u3n
    const nu = nb[0] * l3u + nb[1] * f3u + nb[2] * u3u
    if (ne * vce + nn * vcn + nu * vcw <= 1e-9) continue // faces away from (or exactly edge-on to) the camera — hidden on a solid object
    const pts = []
    let dz = 0
    for (const i of f) {
      const [bx, by, bz] = PLANE.verts[i]
      const qe = bx * l3e + by * f3e + bz * u3e
      const qn = bx * l3n + by * f3n + bz * u3n
      const qu = bx * l3u + by * f3u + bz * u3u
      pts.push([rp[0] + (qe * cb - qn * sb), rp[1] - (qe * sb + qn * cb) * tilt_i - qu * k])
      dz += qe * die + qn * din + qu * diu
    }
    const g = 0.35 + 0.65 * Math.max(0, nu) // shade by UP-facingness of the normal: top bright, belly dark
    lit.push([Math.round((dz / f.length) * 1000), pts, [Math.round(249 * g), Math.round(115 * g), Math.round(22 * g)]])
  }
  lit.sort((a, b) => b[0] - a[0]) // far faces first — quantized so both languages order EXACT ties alike
  const plane = lit.map(([, pts, rgb]) => ({ pts, rgb }))

  const rwys = w.rwy.map((q) => ({ le: tf(q.le[0], q.le[1]), he: tf(q.he[0], q.he[1]), li: q.li, hi: q.hi }))
  // Smart label sides (mirrors Python exactly): rank runways by mean screen-x so a parallel pair's
  // designators sit on their OUTSIDE — left runway's label to its left, right one's to its right.
  if (rwys.length) {
    const mids = [...rwys.keys()].sort((a, b2) => (rwys[a].le[0] + rwys[a].he[0]) / 2 - (rwys[b2].le[0] + rwys[b2].he[0]) / 2)
    for (let rank = 0; rank < mids.length; rank++) {
      const k = mids[rank]
      rwys[k].side = mids.length === 1 ? 0 : rank === 0 ? -1 : rank === mids.length - 1 ? 1 : 0
    }
  }
  let field2 = null
  if (w.anchor) {
    const [fx, fy] = tf(w.anchor[0], w.anchor[1])
    // IDENT sits just OUTSIDE the cluster's screen-right edge — a point right of every runway
    // endpoint can never sit on a runway stroke, no matter how the view rotates. Left-aligned draw.
    let rx = -Infinity
    for (const q of rwys) rx = Math.max(rx, q.le[0], q.he[0])
    field2 = { x: rx + 6, y: fy + 5, ident: w.airport.ident || '' }
  }
  return { tail, head, gnd, drops, plane, rwy: rwys, field: field2, tilt: tilt_i, north: { ux: -sb, uy: -cb } }
}

const line = (pts) => pts.map((p, i) => `${i ? 'L' : 'M'}${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(' ')
const poly = (pts) => pts.map((q) => q.join(',')).join(' ')
const signed = (v, d) => { const s = Number(v).toFixed(d); return Number(s) >= 0 ? `+${s}` : s } // mirrors Python's "+.0f" style

// ---- Perspective PiP — live mirror of aerotrackhud/virtcam.py (same numbers, same math) -------------------
// Design geometry: perspective view IMG=384 tall (<1/3 of frame height), width = IMG*aspect so the image's
// right edge ALWAYS lands on the frame margin (design x=1878); canvas adds PAD padding + DX/DY drop-shadow
// offset and RAD rounded corners; positioned directly below the card band. The fragment shader reproduces
// virtcam exactly: pinhole ray -> barrel inverse by 48-iteration bisection -> equidistant fisheye projection
// per lens (focal px/radian normalized to a 2000-px image, rim-trimmed) -> gain match -> feather ramp around
// the FROZEN seam curve (a table texture: cut angle + colour step per azimuth bin, measured from footage by
// virtcam.estimate_seam under the CURRENT knobs — no live shift knob anymore) -> colour-step correction with
// falloff — MANUAL 16-tap Mitchell–Netravali cubic gather at integer source positions with reflect_101 index
// folding (NEAREST textures + texel-center convention), an exact mirror of virtcam.gather_cubic. The CANONICAL
// frame is the nose lens's image frame (x̂=nose-right, ŷ=down, ẑ=nose-axis); the inside lens hangs EXACTLY
// back-to-back with it — rows of F=diag(−1,1,−1) at zero knobs. What footage cannot pin down exactly
// (residual tilt/twist, disk-center offset, storage chirality) are pilot knobs: editBases() below applies
// math IDENTICAL to virtcam.edit_bases; uGain/uFeat/uColour/uOff/uFocal/uRim carry the knobs into the shader.

export const PIP_IMG = 384, PIP_PAD = 6, PIP_DX = 8, PIP_DY = 10, PIP_RAD = 8 // mirrors virtcam.py
const PIP_FOV = 60.0                            // design FOV at zoom x1 (virtcam.FOV_DEG)

export const pipImgW = (a) => PIP_IMG * a                       // mirrors virtcam.img_w
export const pipCanvasW = (a) => pipImgW(a) + PIP_DX + 2 * PIP_PAD // ...canvas_w
export const pipCanvasH = () => PIP_IMG + PIP_DY + 2 * PIP_PAD     // ...canvas_h
export const pipLeft = (a) => 1920 - 42 - (PIP_PAD + pipImgW(a))   // ...left: image right edge on the margin

// look-direction presets: [yaw deg right of nose, pitch deg up] — body-fixed like a real mounted camera
export const PIP_VIEWS = { fwd: [0, 0], left: [-90, 0], right: [90, 0], aft: [180, 0] }

// mirror of virtcam.edit_bases: the inside lens's frame is the ROWS of M = rot·F with F=diag(-1,1,-1) (the
// exact back-to-back flip) and rot = Rz(roll)·Rx(pitch)·Ry(yaw) about the CANONICAL axes — yaw tips the aft
// axis toward body-right, pitch down, roll twists about the nose axis (exactly as the tuner's sliders label
// them). The nose basis is the gauge constant; mirrored negates BOTH lenses' right vectors. At zero knobs
// this reproduces DEFAULT_BASES exactly; Apply persists the knob VALUES and virtcam.edit_bases applies the
// identical transform at burn time, so live preview and burned clips can never diverge.
export function editBases(lenses, m) {
  const rad = (x) => (x * Math.PI) / 180
  const cy = Math.cos(rad(m.byaw)), sy = Math.sin(rad(m.byaw))
  const cp = Math.cos(rad(m.bpitch)), sp = Math.sin(rad(m.bpitch))
  const cg = Math.cos(rad(m.roll)), sg = Math.sin(rad(m.roll))
  // rot = Rz(roll) @ Rx(pitch) @ Ry(yaw), exactly virtcam._rz @ _rx @ _ry (hand-multiplied, no matrix lib)
  const mm = (A, B) => A.map((r) => r.map((_, j) => r[0] * B[0][j] + r[1] * B[1][j] + r[2] * B[2][j]))
  const rot = mm(mm([[cg, -sg, 0], [sg, cg, 0], [0, 0, 1]], [[1, 0, 0], [0, cp, -sp], [0, sp, cp]]),
                 [[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]])
  const F = [-1, 1, -1]   // the flip: M[i][j] = rot[i][j]·F[j] — right=row0, down=row1, axis=row2
  let inside = { axis: rot[2].map((x, j) => x * F[j]), right: rot[0].map((x, j) => x * F[j]), down: rot[1].map((x, j) => x * F[j]) }
  let nose = lenses[0]
  if (m.mirrored) {
    nose = { ...nose, right: nose.right.map((x) => -x) }
    inside = { ...inside, right: inside.right.map((x) => -x) }
  }
  return [nose, inside]
}

// mirror of virtcam.view_basis (canonical coords x̂=nose-right, ŷ=down, ẑ=nose-axis): yaw rotates about
// body-down first, then pitch about body-right; right = cross(axis, up) — at yaw=pitch=0 that is body-right
export function viewBasis(yawDeg, pitchDeg) {
  const y = (yawDeg * Math.PI) / 180, p = (pitchDeg * Math.PI) / 180
  const cy = Math.cos(y), sy = Math.sin(y), cp = Math.cos(p), sp = Math.sin(p)
  const axis = [cp * sy, -sp, cp * cy]
  const up = [-sp * sy, -cp, -sp * cy]
  const right = [axis[1] * up[2] - axis[2] * up[1], axis[2] * up[0] - axis[0] * up[2], axis[0] * up[1] - axis[1] * up[0]]
  return { axis, right, down: [-up[0], -up[1], -up[2]] }
}

const PIP_VS = `attribute vec2 aPos; void main(){ gl_Position = vec4(aPos, 0.0, 1.0); }`
const PIP_FS = `precision highp float;
uniform sampler2D uTA, uTB, uTS; uniform vec2 uRes, uSrc; uniform vec4 uImg, uSh;
uniform float uRad, uBw, uTx, uTy; uniform vec3 uAxis, uRight, uDown; uniform vec2 uOff; uniform vec3 uGain;
uniform float uFeat, uColour, uFocal, uRim, uBin;  // feather°, colour strength, focal+rim (px @ 2000), half-bin shift
uniform vec3 uAx0, uRt0, uDn0, uAx1, uRt1, uDn1;   // the two lens bases (knob-edited) in canonical body coords
const float K2 = -0.06;                       // mirrors virtcam.K2 (bisection below solves rd = r(1+K2r^2))
float cover(vec2 p, vec4 box, float r){       // rounded-rect coverage, ~1px AA edge (PIL: SS raster + Lanczos)
  vec2 q = abs(p - 0.5*(box.xy+box.zw)) - (0.5*(box.zw-box.xy) - r);
  return smoothstep(1.0, -1.0, length(max(q,0.0)) + min(max(q.x,q.y),0.0) - r);
}
float refl101(float i, float n){              // BORDER_REFLECT_101 index fold — virtcam._refl
  return i < 0.0 ? -i : (i >= n ? 2.0*(n-1.0) - i : i);
}
float mnw(float t){                           // Mitchell–Netravali B=C=1/3, the kernel cv2 INTER_CUBIC ships
  float a = abs(t);
  float inner = (7.0*a*a*a - 12.0*a*a + 16.0/3.0)/6.0;
  float outer = ((-7.0/3.0)*a*a*a + 12.0*a*a - 20.0*a + 32.0/3.0)/6.0;
  return a < 1.0 ? inner : outer;
}
// 4×4-tap cubic gather — exact mirror of virtcam.gather_cubic, ONE FUNCTION PER LENS: ESSL 1.00 forbids passing
// samplers as function parameters (strict compilers reject the whole shader), so uTA/uTB are referenced directly.
// ×255 because GL normalizes byte textures to [0,1] while virtcam's gather_cubic returns RAW uint8-scale values
// (0..255) — the exact scale warp_frame/estimate_seam do their math in. Texel centers == sample points.
vec3 cubA(vec2 p){                            // nose lens (texA): raw 0..255 at texel-center px position p
  vec2 q = floor(p); float fx = p.x - q.x, fy = p.y - q.y;
  vec3 acc = vec3(0.0);
  for (int dx = -1; dx <= 2; dx++) {
    for (int dy = -1; dy <= 2; dy++) {
      vec2 idx = vec2(refl101(q.x + float(dx), uSrc.x), refl101(q.y + float(dy), uSrc.y));
      acc += texture2D(uTA, (idx+0.5)/uSrc).rgb*255.0 * (mnw(float(dx) - fx) * mnw(float(dy) - fy));
    }
  }
  return acc;
}
vec3 cubB(vec2 p){                            // inside lens (texB), same kernel and convention
  vec2 q = floor(p); float fx = p.x - q.x, fy = p.y - q.y;
  vec3 acc = vec3(0.0);
  for (int dx = -1; dx <= 2; dx++) {
    for (int dy = -1; dy <= 2; dy++) {
      vec2 idx = vec2(refl101(q.x + float(dx), uSrc.x), refl101(q.y + float(dy), uSrc.y));
      acc += texture2D(uTB, (idx+0.5)/uSrc).rgb*255.0 * (mnw(float(dx) - fx) * mnw(float(dy) - fy));
    }
  }
  return acc;
}
void main(){
  vec2 f = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y);   // top-down device coords (PIL canvas convention)
  float aSh = cover(f, uSh, uRad);
  vec4 outc = vec4(0.0, 0.0, 0.0, aSh*0.588);               // drop shadow == PIL fill alpha 150/255
  float aImg = cover(f, uImg, uRad);
  if (aImg > 0.0) {
    vec2 ui = (f - uImg.xy) / (uImg.zw - uImg.xy);          // [0,1]^2 inside the image rect
    float qx = (ui.x-0.5)*2.0*uTx, qy = (ui.y-0.5)*2.0*uTy; // normalized pinhole coords (resolution-free)
    float rdd = max(length(vec2(qx,qy)), 0.0);
    float lo = 0.0, hi = sqrt(-1.0/(3.0*K2));               // bisection on the monotone branch — virtcam.undistort
    for (int i = 0; i < 48; i++) { float m = 0.5*(lo+hi); if (m*(1.0+K2*m*m) < rdd) lo = m; else hi = m; }
    float thv = atan(0.5*(lo+hi));                          // pinhole: theta = atan(r)
    float phiv = atan(qy, qx);
    vec3 d = uAxis*cos(thv) + (uRight*cos(phiv) + uDown*sin(phiv))*sin(thv);  // unit ray in canonical body coords
    float feff = (uFocal/2000.0)*uSrc.x;                    // px per radian on THIS texture (reference: F*n)
    float reach = uRim/uFocal;                              // usable off-axis angle, rad: r<RIM*n ⇔ theta<RIM/F
    vec2 wa = vec2(dot(d,uRt0), dot(d,uDn0));               // image-plane components per lens...
    vec2 wb = vec2(dot(d,uRt1), dot(d,uDn1));               // ...and off-axis angles (rad) from each axis
    float tn = acos(clamp(dot(d,uAx0),-1.0,1.0));
    float ti = acos(clamp(dot(d,uAx1),-1.0,1.0));
    vec2 pN = 0.5*uSrc + wa*(feff*tn/max(length(wa), 1e-9));        // nose disk px (no center knob there)
    vec2 pI = 0.5*uSrc + wb*(feff*ti/max(length(wb), 1e-9)) + uOff; // inside disk px (+ its center offset)
    // MIX WEIGHT from the FROZEN seam curve: table texel at this ray's azimuth phi=atan2(d.y,d.x) carries the
    // cut angle (packed alpha) and colour step (packed rgb). LINEAR+REPEAT + half-bin shift == _sample_bins.
    float azim = degrees(atan(d.y, d.x));
    vec4 tb = texture2D(uTS, vec2((azim+180.0)/360.0 + uBin, 0.5));
    float cut = tb.a*24.0 + 78.0;                           // hand-off line at this azimuth (deg) — no live shift
    float dd = cut - degrees(tn);                           // signed angular distance to the cut line (deg)
    float wA = clamp(dd/uFeat + 0.5, 0.0, 1.0);             // NARROW linear ramp — identical to source_lut
    if (ti >= reach) wA = 1.0;                              // past the inside lens's reach: nose copy ALONE
    if (tn >= reach) wA = 0.0;                              // past the nose lens's reach: inside alone (order!)
    float fall = pow(clamp(1.0-abs(dd)/35.0,0.0,1.0),1.5)*clamp(2.0*sqrt(max(1e-12, 1.0-d.y*d.y)),0.0,1.0);
    vec3 corr = 0.5*uColour*(tb.rgb*128.0-64.0)*fall;       // seam-local colour step × strength × falloff
    // gain-matched copies mixed by w and truncated like the reference's astype(uint8) — identical to warp_frame.
    // Near content ghosts across that ramp: parallax, disclosed physics (two viewpoints centimetres apart).
    vec3 bn = clamp(cubA(pN)*uGain, 0.0, 255.0);         // nose copy × gain (lens_rel[0] == hstack LEFT)
    vec3 ai = clamp(cubB(pI)/uGain, 0.0, 255.0);         // inside copy ÷ gain
    vec3 rgb = floor(clamp(bn+corr,0.0,255.0)*wA + clamp(ai-corr,0.0,255.0)*(1.0-wA)) / 255.0;
    float aIn = cover(f, vec4(uImg.xy+vec2(uBw), uImg.zw-vec2(uBw)), max(uRad-uBw, 0.5));
    float ring = clamp(aImg - aIn, 0.0, 1.0);               // thin light border (the "picture frame")
    outc = mix(outc, vec4(mix(rgb, vec3(0.973,0.98,0.988), ring*0.92), 1.0), aImg);
  }
  gl_FragColor = outc;
}`

function VirtPip({ vref, name, vc, pip, mount, onSteer }) {
  const canvasRef = useRef(null)
  const aRef = useRef(null), bRef = useRef(null) // hidden per-lens players (the browser cannot demux .insv)
  const glRef = useRef(null)                     // {gl, u:{...locations}, texA, texB, texS}
  const keyRef = useRef('\u0000')                // lens-file pair currently loaded ('\0' = none)
  const dragRef = useRef(null)
  const dirtyRef = useRef(true)                  // redraw needed even while paused (seek / steer / resize)

  useEffect(() => { // WebGL init once: fullscreen triangle + NEAREST lens textures (the bilinear is manual)
    const gl = canvasRef.current.getContext('webgl', { alpha: true, premultipliedAlpha: false })
    if (!gl) return
    const sh = (type, src) => { const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s); return s }
    const prog = gl.createProgram()
    gl.attachShader(prog, sh(gl.VERTEX_SHADER, PIP_VS))
    gl.attachShader(prog, sh(gl.FRAGMENT_SHADER, PIP_FS))
    gl.linkProgram(prog)
    gl.useProgram(prog)
    const buf = gl.createBuffer()
    gl.bindBuffer(gl.ARRAY_BUFFER, buf)
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW) // one big triangle
    const loc = gl.getAttribLocation(prog, 'aPos')
    gl.enableVertexAttribArray(loc)
    gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0)
    const tex = () => {
      const t = gl.createTexture()
      gl.bindTexture(gl.TEXTURE_2D, t)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST) // manual bilinear in the shader
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE)
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, new Uint8Array([0, 0, 0, 255]))
      return t
    }
    // seam table: ONE texel per azimuth bin; LINEAR + REPEAT reproduces virtcam._sample_bins periodic interp
    const texS = () => {
      const t = gl.createTexture()
      gl.bindTexture(gl.TEXTURE_2D, t)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.REPEAT)
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE)
      return t
    }
    const u = (n) => gl.getUniformLocation(prog, n)
    glRef.current = { gl, u: { Res: u('uRes'), Src: u('uSrc'), Img: u('uImg'), Sh: u('uSh'), Rad: u('uRad'), Bw: u('uBw'), Tx: u('uTx'), Ty: u('uTy'), Axis: u('uAxis'), Right: u('uRight'), Down: u('uDown'), Gain: u('uGain'), Off: u('uOff'), Feat: u('uFeat'), Colour: u('uColour'), Focal: u('uFocal'), Rim: u('uRim'), Bin: u('uBin'), Ax0: u('uAx0'), Rt0: u('uRt0'), Dn0: u('uDn0'), Ax1: u('uAx1'), Rt1: u('uRt1'), Dn1: u('uDn1'), TA: u('uTA'), TB: u('uTB'), TS: u('uTS') }, texA: tex(), texB: tex(), texS: texS() }
    gl.clearColor(0, 0, 0, 0)
    dirtyRef.current = true
  }, [])

  useEffect(() => { // freeze the measured seam curve into the table texture (packing mirrors _sample_bins consumers)
    const G = glRef.current
    if (!G || !vc?.seam) return
    const s = vc.seam, na = s.cut_deg.length
    const px = new Uint8Array(na * 4)
    for (let i = 0; i < na; i++) {
      px[i * 4 + 0] = Math.round(((s.diff[i][0] + 64) / 128) * 255)   // colour step, packed (d+64)/128
      px[i * 4 + 1] = Math.round(((s.diff[i][1] + 64) / 128) * 255)
      px[i * 4 + 2] = Math.round(((s.diff[i][2] + 64) / 128) * 255)
      px[i * 4 + 3] = Math.round(((s.cut_deg[i] - 78) / 24) * 255)    // cut angle (79..101°), packed into alpha
    }
    const { gl } = G
    gl.activeTexture(gl.TEXTURE2); gl.bindTexture(gl.TEXTURE_2D, G.texS)
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, na, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, px)
    dirtyRef.current = true
  }, [vc])

  useEffect(() => { dirtyRef.current = true }, [pip.yaw, pip.pitch, pip.zoom, pip.aspect, pip.sync, vc]) // live knobs + stitcher edits (vc is a fresh object whenever they move)

  function tick() {
    const v = vref.current, a = aRef.current, b = bRef.current, cv = canvasRef.current
    const G = glRef.current
    if (!v || !a || !b || !cv || !G) return
    const t = v.currentTime || 0
    const seg = (vc.segments || []).find((s) => t >= Number(s.main_offset) && t < Number(s.main_offset) + Number(s.duration))
    const key = seg ? seg.lens_rel.join('|') : ''
    if (key !== keyRef.current) { // segment boundary -> repoint BOTH hidden players at that raw's lens files
      keyRef.current = key
      if (seg) {
        a.src = `/runs/${encodeURIComponent(name)}/${seg.lens_rel[0]}`
        b.src = `/runs/${encodeURIComponent(name)}/${seg.lens_rel[1]}`
      } else {
        a.removeAttribute('src'); b.removeAttribute('src'); a.load(); b.load()
      }
      dirtyRef.current = true
    }
    // raw-local time of THIS content instant: main-local m sits at p = m + K + sync (exactly like the burn)
    const p = seg ? t - Number(seg.main_offset) + Number(seg.k_s) + Number(pip.sync) : null
    for (const lv of [a, b]) {
      if (!lv.getAttribute('src')) continue
      if (v.paused === !lv.paused) v.paused ? lv.pause() : lv.play().catch(() => {}) // mirror play state
    }
    if (p != null && (v.paused || Math.abs(a.currentTime - p) > 0.5)) {
      try { a.currentTime = p; b.currentTime = p } catch { /* metadata not ready yet — next tick retries */ }
      dirtyRef.current = true
    }
    const cwD = pipCanvasW(pip.aspect), chD = pipCanvasH() // design-space canvas geometry (px @ 1920-wide)
    const dpr = window.devicePixelRatio || 1
    const wpx = Math.max(1, Math.round(cv.clientWidth * dpr))
    if (cv.width !== wpx || cv.height !== Math.round(wpx * (chD / cwD))) {
      cv.width = wpx; cv.height = Math.round(wpx * (chD / cwD))
      dirtyRef.current = true
    }
    const { gl, u, texA, texB } = G
    gl.viewport(0, 0, cv.width, cv.height)
    if (p == null) { gl.clear(gl.COLOR_BUFFER_BIT); dirtyRef.current = false; return } // outside raw coverage
    if (v.paused && !dirtyRef.current) return // paused + clean: the last drawn frame stands
    if (a.readyState < 2 || b.readyState < 2) return // honest: nothing decoded yet -> previous frame stays
    const s = cv.width / cwD // device px per design px (aspect locked, so one scale serves both axes)
    gl.uniform2f(u.Res, cv.width, cv.height)
    gl.uniform2f(u.Src, vc.src_w, vc.src_h)
    const iw = pipImgW(pip.aspect)
    gl.uniform4f(u.Img, PIP_PAD * s, PIP_PAD * s, (PIP_PAD + iw) * s, (PIP_PAD + PIP_IMG) * s)
    gl.uniform4f(u.Sh, (PIP_PAD + PIP_DX) * s, (PIP_PAD + PIP_DY) * s,
                 (PIP_PAD + PIP_DX + iw) * s, (PIP_PAD + PIP_DY + PIP_IMG) * s)
    gl.uniform1f(u.Rad, PIP_RAD * s)
    gl.uniform1f(u.Bw, 2 * s)
    const ty = Math.tan((PIP_FOV / 2) * (Math.PI / 180)) / pip.zoom // pinhole half-extent at this zoom...
    gl.uniform1f(u.Ty, ty); gl.uniform1f(u.Tx, ty * pip.aspect)     // ...and the same focal widened by aspect
    const vb = viewBasis(pip.yaw, pip.pitch)
    gl.uniform3fv(u.Axis, vb.axis); gl.uniform3fv(u.Right, vb.right); gl.uniform3fv(u.Down, vb.down)
    const L = vc.lenses || []
    gl.uniform3fv(u.Ax0, Float32Array.from(L[0].axis)); gl.uniform3fv(u.Rt0, Float32Array.from(L[0].right)); gl.uniform3fv(u.Dn0, Float32Array.from(L[0].down))
    gl.uniform3fv(u.Ax1, Float32Array.from(L[1].axis)); gl.uniform3fv(u.Rt1, Float32Array.from(L[1].right)); gl.uniform3fv(u.Dn1, Float32Array.from(L[1].down))
    gl.uniform1f(u.Focal, mount.focal); gl.uniform1f(u.Rim, mount.rim)           // lens scale + rim trim (px @ 2000 wide)
    gl.uniform3fv(u.Gain, Float32Array.from(vc.seam.gain))                       // per-channel gain to the geometric mean
    gl.uniform2f(u.Off, mount.cx * (vc.src_w / 2), mount.cy * (vc.src_w / 2))    // inside-lens disk-center shift (px)
    gl.uniform1f(u.Feat, mount.feather); gl.uniform1f(u.Colour, mount.colour)    // ramp width + colour-match strength
    gl.uniform1f(u.Bin, 0.5 / vc.seam.cut_deg.length)                            // half-bin shift: texel centers == bin centers
    gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, texA); gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, a)
    gl.uniform1i(u.TA, 0)
    gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, texB); gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, b)
    gl.uniform1i(u.TB, 1)
    gl.activeTexture(gl.TEXTURE2); gl.bindTexture(gl.TEXTURE_2D, G.texS); gl.uniform1i(u.TS, 2) // seam table (uploaded on vc change)
    gl.clear(gl.COLOR_BUFFER_BIT)
    gl.drawArrays(gl.TRIANGLES, 0, 3)
    dirtyRef.current = false
  }

  const tickRef = useRef(tick)
  useEffect(() => { tickRef.current = tick }) // freshest closure (new pip knobs / vc each render)
  useEffect(() => {
    let raf = 0
    const step = () => { tickRef.current(); raf = requestAnimationFrame(step) }
    raf = requestAnimationFrame(step)
    return () => cancelAnimationFrame(raf)
  }, [])

  function dragStart(e) {
    e.currentTarget.setPointerCapture(e.pointerId)
    dragRef.current = { x: e.clientX, y: e.clientY, base: { yaw: pip.yaw, pitch: pip.pitch } } // from what's on screen now
  }
  function dragMove(e) {
    const d = dragRef.current
    if (!d) return
    // content follows the finger: drag LEFT -> view yaws RIGHT (yaw decreases with +dx); drag DOWN -> up
    const yawN = ((((d.base.yaw - (e.clientX - d.x) * 0.25 + 180) % 360) + 360) % 360) - 180
    const pitchN = Math.min(85, Math.max(-85, d.base.pitch + (e.clientY - d.y) * 0.2))
    onSteer(Math.round(yawN * 10) / 10, Math.round(pitchN * 10) / 10)
  }

  return (
    <>
      <video ref={aRef} muted playsInline preload="auto" style={{ display: 'none' }} />
      <video ref={bRef} muted playsInline preload="auto" style={{ display: 'none' }} />
      <canvas
        ref={canvasRef} className="pip" title="Drag to steer the perspective view"
        style={{ left: `${(pipLeft(pip.aspect) / 1920) * 100}%`, top: `${(134 / 1080) * 100}%`,
                 width: `${(pipCanvasW(pip.aspect) / 1920) * 100}%`, aspectRatio: `${pipCanvasW(pip.aspect)} / ${pipCanvasH()}` }}
        onPointerDown={dragStart}
        onPointerMove={dragMove}
        onPointerUp={() => { dragRef.current = null }}
        onPointerCancel={() => { dragRef.current = null }}
      />
    </>
  )
}

function GpsVideo({ vref, name, rel, gps, vc, field, off, tail, head, zoom, preview, onPreviewDone, pip, onPip, mount, onMount }) {
  const tlRef = useRef(0) // last playhead position (global stitched seconds)
  const dragRef = useRef(null) // pointer-drag origin while steering the camera
  // LIVE clock alignment: display time of each fix = raw_t + current estimate — no re-analysis needed.
  const baked = gps.clock?.offset_s ?? 0
  const pts = useMemo(() => (gps.points || []).map((p) => ({ ...p, t: (p.raw_t ?? p.t - baked) + off })), [gps, off, baked])
  // Camera-measured attitude rides on the CONTENT axis — deliberately NOT re-placed by the live offset.
  const cam3 = useMemo(() => {
    const cs = gps.camera && gps.camera.samples
    if (!cs || !cs.length) return null
    const f = (j) => { const t2 = [], v2 = []; for (const r of cs) if (r[j] != null) { t2.push(Number(r[0])); v2.push(Number(r[j])) } return [t2, v2] }
    return { bank: f(1), pitch: f(2), g: f(3) }
  }, [gps])
  const w = useMemo(() => { const ww = worldFrame(pts, field); if (ww && cam3) ww.cam = cam3; return ww }, [pts, cam3])
  const [tNow, setTNow] = useState(null) // playhead time driving the interpolated HUD (null until first tick)
  // Camera steering (LIVE ONLY — burned clips always use the default dynamic chase view):
  // rot spins the whole world around the marker; dep fixes the camera depression in degrees.
  // Presets: auto = the dynamic ramp (cam null, what gets burned); chase/top fix the depression;
  // left/right spin the world ±90° with a near-horizontal camera — forward runs sideways, altitude
  // stays vertical. Dragging fine-tunes any preset and deselects it (custom angle).
  const VIEWS = { auto: null, chase: { rot: 0, dep: 25 }, top: { rot: 0, dep: 90 }, left: { rot: 90, dep: 15 }, right: { rot: -90, dep: 15 } }
  const [mode, setMode] = useState('auto') // '' once the pilot drags (custom angle)
  const [cam, setCam] = useState(null)

  function tick() {
    const v = vref.current
    if (!v || !w) return
    tlRef.current = v.currentTime || 0
    setTNow((old) => (old === tlRef.current ? old : tlRef.current)) // re-render only when the playhead actually moved
    if (preview && tlRef.current >= preview.end) { // the exported window is over — honest stop
      v.pause()
      onPreviewDone?.()
    }
  }

  const tickRef = useRef(tick)
  useEffect(() => { tickRef.current = tick }) // always drive with the freshest closure (new w/preview each render)
  useEffect(() => { // rAF, not timeupdate (~4 Hz): the live HUD re-renders at display refresh rate —
    let raf = 0            // this is what makes the overlay read as truly smooth
    const step = () => { tickRef.current(); raf = requestAnimationFrame(step) }
    raf = requestAnimationFrame(step)
    return () => cancelAnimationFrame(raf)
  }, [])

  useEffect(() => { // preview request: jump to the window start and roll
    const v = vref.current
    if (!v || !preview) return
    v.currentTime = preview.at
    v.play().catch(() => {})
  }, [preview?.id]) // eslint-disable-line react-hooks/exhaustive-deps

  function dragStart(e) {
    if (!w) return
    e.currentTarget.setPointerCapture(e.pointerId)
    setMode('') // steering by hand from here — no preset is active
    const f = fixAt(w, tlRef.current)
    // Leaving the default view must NOT jump: start from what's on screen right now.
    const tiltNow = f ? Math.min(1, Math.max(0, (f.agl_ft != null ? Number(f.agl_ft) * 0.3048 : 0) / RAMP_M)) : 1
    dragRef.current = {
      x: e.clientX, y: e.clientY,
      base: cam ?? { rot: 0, dep: Math.round((Math.asin(1 - (1 - TILT_AIR) * tiltNow) * 180) / Math.PI) },
    }
  }
  function dragMove(e) {
    const d = dragRef.current
    if (!d) return
    const rot = ((d.base.rot + (e.clientX - d.x) * 0.4) % 360 + 360) % 360
    const dep = Math.min(90, Math.max(5, d.base.dep + (e.clientY - d.y) * 0.15)) // drag DOWN to look more top-down, UP for horizon
    setCam({ rot, dep })
  }

  const sc = useMemo(() => (tNow == null || !w ? null : sceneAt(w, tNow, tail, head, cam, zoom)), [w, tNow, tail, head, cam, zoom])
  if (!w) return null
  // Cards read the last RAW fix at/before the playhead — held measurements, never interpolated numbers.
  const fi = tNow == null ? -1 : upperBound(w.ts, tNow) - 1
  const held = fi >= 0 && tNow - w.ts[fi] <= STALE_S ? w.pts[fi] : null // (null -> blank cells)
  let pos = held
  if (w.cam && tNow != null) { // camera trio replaces whatever the fix carried (same cells, same rule);
    const m = { ...(held || {}) } // with cam a card still renders when fixes went stale — different sensor!
    for (const [key, ch] of [['bank_deg', 'bank'], ['pitch_deg', 'pitch'], ['g_load', 'g']]) {
      const v = camVal(w, ch, tNow)
      if (v != null) m[key] = v
    }
    pos = m
  }
  const nr = sc && sc.north
  // Compass rose geometry — panel corner == video frame's bottom-right corner (needle spins with world).
  let rose = null
  if (nr) {
    const cx2 = PW - 45, cy2 = PH - 45
    const ux = nr.ux, uy = nr.uy, px = -uy, py = ux
    rose = { // the red half IS north — no letter needed
      red: [[cx2 + ux * 16, cy2 + uy * 16], [cx2 + px * 5, cy2 + py * 5], [cx2 - px * 5, cy2 - py * 5]],
      white: [[cx2 - ux * 16, cy2 - uy * 16], [cx2 + px * 5, cy2 + py * 5], [cx2 - px * 5, cy2 - py * 5]],
      cx2, cy2,
    }
  }
  return (<>
    <div className="gps-wrap">
      <video ref={vref} controls preload="metadata" src={`/runs/${encodeURIComponent(name)}/${rel}`} />
      {pos && (
        <svg className="hudcards" viewBox={`0 0 ${CARD_W} ${CARD_H}`} aria-label="data cards">
          {[
            // Group chips keep per-cell labels short: GPS = channels off the track log (GNSS altitude /
            // ground speed); MOTION = iPad motion-sensor channels. The clock is separate, top-right.
            { chip: 'GPS', lab: 'AGL(ft)', val: pos.agl_ft != null ? Math.round(pos.agl_ft).toLocaleString('en-US') : '—' },
            { lab: 'MSL(ft)', val: pos.ele_ft != null ? Math.round(pos.ele_ft).toLocaleString('en-US') : '—' },
            { lab: 'GS(kt)', val: pos.gs_kt != null ? String(Math.round(pos.gs_kt)) : '—' },
            { lab: 'VS(fpm)', val: pos.fpm != null ? Math.round(pos.fpm).toLocaleString('en-US') : '—' },
            { chip: 'MOTION', lab: 'BANK', val: pos.bank_deg != null ? `${signed(pos.bank_deg, 0)}°` : '—' },
            { lab: 'PITCH', val: pos.pitch_deg != null ? `${signed(pos.pitch_deg, 0)}°` : '—' },
            { lab: 'G', val: pos.g_load != null ? Number(pos.g_load).toFixed(1) : '—' },
          ].map((c, k) => (
            <g key={k}>
              {c.chip && <text className="hudchip" x={MARGIN + k * CELL_W} y={17}>{c.chip}</text>}
              <text className="hudlbl" x={MARGIN + k * CELL_W} y={45}>{c.lab}</text>
              {c.val && <text className="hudval" x={MARGIN + k * CELL_W} y={83}>{c.val}</text>}
            </g>
          ))}
          {/* the clock shows THIS instant (the playhead), exactly like the burned canvas shows its frame time */}
          <text className="hudlbl" x={CARD_W - MARGIN} y={45} textAnchor="end">{`T+${fmtClock(tNow)}`}</text>
        </svg>
      )}
      {sc && rose && (
        <svg className="hud3d" viewBox={`0 0 ${PW} ${PH}`} aria-label="heading-up oblique-3D flight view">
          {sc.rwy.map((r, k) => (
            <g key={`r${k}`}>
              <line x1={r.le[0]} y1={r.le[1]} x2={r.he[0]} y2={r.he[1]} stroke="#f8fafc" strokeOpacity=".92" strokeWidth="4" strokeLinecap="round" />
              {[{ pt: r.le, lab: r.li }, { pt: r.he, lab: r.hi }].map(({ pt, lab }, j) => (
                <text key={j} className="hudlbl hudrwy" x={r.side === 0 ? pt[0] : r.side < 0 ? pt[0] - 3 : pt[0] + 3} y={pt[1] - 8} textAnchor={r.side === 0 ? 'middle' : r.side < 0 ? 'end' : 'start'}>{lab}</text>
              ))}
            </g>
          ))}
          {sc.field && (
            <text className="hudlbl" x={sc.field.x} y={sc.field.y + 12} textAnchor="start">{sc.field.ident}</text>
          )}
          <path d={sc.gnd.map(line).join(' ')} fill="none" stroke="#e2e8f0" strokeOpacity=".9" strokeWidth="2" />
          {sc.drops.map((d, k) => (
            <g key={`d${k}`}>
              <line x1={d[0][0]} y1={d[0][1]} x2={d[1][0]} y2={d[1][1]} stroke={k === 0 ? '#e2e8f0' : '#f97316'} strokeOpacity={k === 0 ? '.88' : '.67'} strokeWidth="1" strokeDasharray="2 3" />
              <circle cx={d[1][0]} cy={d[1][1]} r={k === 0 ? 4 : 1.5} fill={k === 0 ? '#e2e8f0' : '#f97316'} fillOpacity={k === 0 ? '.88' : '.67'} />
            </g>
          ))}
          <path d={sc.head.map(line).join(' ')} fill="none" stroke="#94a3b8" strokeOpacity=".8" strokeWidth="2" />
          <path d={line(sc.tail)} fill="none" stroke="#f97316" strokeWidth="3" />
          {rose && (
            <g>
              <polygon points={poly(rose.red)} fill="#f87171" fillOpacity=".94" />
              <polygon points={poly(rose.white)} fill="#f1f5f9" fillOpacity=".92" />
              <circle cx={rose.cx2} cy={rose.cy2} r="2" fill="#0f172a" fillOpacity=".86" />
            </g>
          )}
          {/* the aircraft itself — low-poly 3D model drawn face by face (far to near), each shaded by its up-facingness */}
          {sc.plane.map((fc, j) => <polygon key={j} points={poly(fc.pts)} fill={`rgb(${fc.rgb[0]},${fc.rgb[1]},${fc.rgb[2]})`} />)}
        </svg>
      )}
      {/* drag surface over the panel quadrant: horizontal = spin the view, vertical = camera depression */}
      <div
        className="hud3d-drag" title="Drag to steer the camera"
        onPointerDown={dragStart}
        onPointerMove={dragMove}
        onPointerUp={() => { dragRef.current = null }}
        onPointerCancel={() => { dragRef.current = null }}
      />
      {/* perspective PiP over the raw dual-fisheye master (live; Apply persists + re-estimates the seam) */}
      {vc && <VirtPip vref={vref} name={name} vc={vc} pip={pip} mount={mount} onSteer={(y, p) => onPip({ yaw: y, pitch: p })} />}
    </div>
    {/* controls BELOW the footage — preset BUTTONS on one row (each group labeled with what it drives),
        then DIAL clusters grouped by what they drive; they never overlap the HUD they control */}
    <div className="ctrls">
      <label className="field"><span>Track perspective</span>
        <div className="btnrow" role="group" aria-label="track perspective">
          {[['auto', 'Auto'], ['chase', 'Chase'], ['top', 'Top'], ['left', 'Left'], ['right', 'Right']].map(([m, lab]) => (
            <button key={m} className={mode === m ? 'on' : ''} onClick={() => { setMode(m); setCam(VIEWS[m]); }}>{lab}</button>
          ))}
        </div>
      </label>
      {vc && (<>
        <label className="field"><span>PiP look</span>
          <div className="btnrow" role="group" aria-label="perspective look">
            {Object.entries(PIP_VIEWS).map(([m, [y, p]]) => (
              <button key={m} className={pip.yaw === y && pip.pitch === p ? 'on' : ''} onClick={() => onPip({ yaw: y, pitch: p })}>{m}</button>
            ))}
          </div>
        </label>
        <label className="field"><span>PiP canvas</span>
          <div className="btnrow" role="group" aria-label="PiP aspect">
            {[[1, '1:1'], [4 / 3, '4:3'], [16 / 9, '16:9']].map(([a, lab]) => (
              <button key={lab} className={Math.abs(pip.aspect - a) < 0.01 ? 'on' : ''} onClick={() => onPip({ aspect: a })}>{lab}</button>
            ))}
          </div>
        </label>
        {/* what no file carries and footage cannot pin down exactly: the storage chirality flip of BOTH
            tracks — pilot-set, live here, persisted by Apply (see virtcam.edit_bases) */}
        <label className="field"><span>PiP mirror</span>
          <div className="btnrow" role="group" aria-label="PiP mirror">
            <button className={mount.mirrored ? 'on' : ''} title="Both lens tracks are stored left-right flipped — negate their right vectors (fixes content that flows backwards across the seam)" onClick={() => onMount({ mirrored: !mount.mirrored })}>Mirror</button>
          </div>
        </label>
      </>)}
    </div>
    {vc && <div className="ctrls">
      <label className="field"><span>PiP zoom ×</span>
        <div className="stepper">
          <button onClick={() => onPip({ zoom: Math.min(4, Math.max(0.25, +(pip.zoom - 0.25).toFixed(2))) })}>−</button>
          <input type="number" min="0.25" max="4" step="any" value={pip.zoom} onChange={(e) => onPip({ zoom: Number(e.target.value) })} />
          <button onClick={() => onPip({ zoom: Math.min(4, Math.max(0.25, +(pip.zoom + 0.25).toFixed(2))) })}>+</button>
        </div>
      </label>
      <label className="field"><span>PiP sync (s)</span>
        <div className="stepper">
          <button onClick={() => onPip({ sync: Math.min(10, Math.max(-10, +(pip.sync - 0.25).toFixed(2))) })}>−</button>
          <input type="number" min="-10" max="10" step="any" value={pip.sync} onChange={(e) => onPip({ sync: Number(e.target.value) })} />
          <button onClick={() => onPip({ sync: Math.min(10, Math.max(-10, +(pip.sync + 0.25).toFixed(2))) })}>+</button>
        </div>
      </label>
      {/* THE lens scale (px per radian normalized to a 2000-px-wide image) — tune this FIRST: distant things
          (horizon, buildings) not MEETING across the seam is exactly what this knob fixes */}
      <label className="field"><span>Focal (px)</span>
        <div className="stepper">
          <button onClick={() => onMount({ focal: Math.min(650, Math.max(540, mount.focal - 1)) })}>−</button>
          <input type="number" min="540" max="650" step="any" value={mount.focal} onChange={(e) => onMount({ focal: Number(e.target.value) })} />
          <button onClick={() => onMount({ focal: Math.min(650, Math.max(540, mount.focal + 1)) })}>+</button>
        </div>
      </label>
      {/* each image circle's usable radius in the same units — beyond it (the chromatic blue rim) no lens speaks */}
      <label className="field"><span>Rim (px)</span>
        <div className="stepper">
          <button onClick={() => onMount({ rim: Math.min(1000, Math.max(930, mount.rim - 1)) })}>−</button>
          <input type="number" min="930" max="1000" step="any" value={mount.rim} onChange={(e) => onMount({ rim: Number(e.target.value) })} />
          <button onClick={() => onMount({ rim: Math.min(1000, Math.max(930, mount.rim + 1)) })}>+</button>
        </div>
      </label>
    </div>}
    {vc && <div className="ctrls">
      {/* THE SEAM CLUSTER: where the cut is chosen (position + search) and how the two copies blend across it
          (feather ramp, colour step) — all four ride on the frozen seam table */}
      {/* CENTER of the candidate band the estimator routes the cut through (degrees off the nose axis; higher
          favours the nose lens) — changing this re-measures the curve from footage on Apply */}
      <label className="field"><span>Seam position (°)</span>
        <div className="stepper">
          <button onClick={() => onMount({ seam: Math.min(95, Math.max(85, +(mount.seam - 0.1).toFixed(1))) })}>−</button>
          <input type="number" min="85" max="95" step="any" value={mount.seam} onChange={(e) => onMount({ seam: Number(e.target.value) })} />
          <button onClick={() => onMount({ seam: Math.min(95, Math.max(85, +(mount.seam + 0.1).toFixed(1))) })}>+</button>
        </div>
      </label>
      {/* half-width of the band the seam estimator may route the cut through — wider = freer to steer around
          the strut/head/hands; changing it re-measures the curve from footage on Apply */}
      <label className="field"><span>Seam search (°)</span>
        <div className="stepper">
          <button onClick={() => onMount({ search: Math.min(6, Math.max(0, +(mount.search - 0.1).toFixed(1))) })}>−</button>
          <input type="number" min="0" max="6" step="any" value={mount.search} onChange={(e) => onMount({ search: Number(e.target.value) })} />
          <button onClick={() => onMount({ search: Math.min(6, Math.max(0, +(mount.search + 0.1).toFixed(1))) })}>+</button>
        </div>
      </label>
      {/* width of the linear blend ramp across the frozen cut line — edge softness */}
      <label className="field"><span>Feather (°)</span>
        <div className="stepper">
          <button onClick={() => onMount({ feather: Math.min(6, Math.max(0.1, +(mount.feather - 0.1).toFixed(1))) })}>−</button>
          <input type="number" min="0.1" max="6" step="any" value={mount.feather} onChange={(e) => onMount({ feather: Number(e.target.value) })} />
          <button onClick={() => onMount({ feather: Math.min(6, Math.max(0.1, +(mount.feather + 0.1).toFixed(1))) })}>+</button>
        </div>
      </label>
      <label className="field"><span>Colour match</span>
        <div className="stepper">
          <button onClick={() => onMount({ colour: Math.min(1.5, Math.max(0, +(mount.colour - 0.05).toFixed(2))) })}>−</button>
          <input type="number" min="0" max="1.5" step="any" value={mount.colour} onChange={(e) => onMount({ colour: Number(e.target.value) })} />
          <button onClick={() => onMount({ colour: Math.min(1.5, Math.max(0, +(mount.colour + 0.05).toFixed(2))) })}>+</button>
        </div>
      </label>
    </div>}
    {vc && <div className="ctrls">
      {/* THE MOUNT CLUSTER: orientation degrees of freedom no file carries — twist, tilt, disk center */}
      {/* twist of the inside lens's frame about its OWN axis — a mount degree of freedom no file carries */}
      <label className="field"><span>Twist (°)</span>
        <div className="stepper">
          <button onClick={() => onMount({ roll: Math.min(5, Math.max(-5, +(mount.roll - 0.1).toFixed(1))) })}>−</button>
          <input type="number" min="-5" max="5" step="any" value={mount.roll} onChange={(e) => onMount({ roll: Number(e.target.value) })} />
          <button onClick={() => onMount({ roll: Math.min(5, Math.max(-5, +(mount.roll + 0.1).toFixed(1))) })}>+</button>
        </div>
      </label>
      {/* inside-lens tilt fine-tune: after the focal is right, still-offset content across the seam is fixed
          by these (tips its axis toward body-left / down) */}
      <label className="field"><span>Inside tilt yaw (°)</span>
        <div className="stepper">
          <button onClick={() => onMount({ byaw: Math.min(5, Math.max(-5, +(mount.byaw - 0.1).toFixed(1))) })}>−</button>
          <input type="number" min="-5" max="5" step="any" value={mount.byaw} onChange={(e) => onMount({ byaw: Number(e.target.value) })} />
          <button onClick={() => onMount({ byaw: Math.min(5, Math.max(-5, +(mount.byaw + 0.1).toFixed(1))) })}>+</button>
        </div>
      </label>
      <label className="field"><span>Inside tilt pitch (°)</span>
        <div className="stepper">
          <button onClick={() => onMount({ bpitch: Math.min(5, Math.max(-5, +(mount.bpitch - 0.1).toFixed(1))) })}>−</button>
          <input type="number" min="-5" max="5" step="any" value={mount.bpitch} onChange={(e) => onMount({ bpitch: Number(e.target.value) })} />
          <button onClick={() => onMount({ bpitch: Math.min(5, Math.max(-5, +(mount.bpitch + 0.1).toFixed(1))) })}>+</button>
        </div>
      </label>
      {/* inside-lens disk center offset (fraction of the disk half-width; ±30px in the tuner's units) — where
          its pixels sit on the sphere */}
      <label className="field"><span>Center X</span>
        <div className="stepper">
          <button onClick={() => onMount({ cx: Math.min(0.03, Math.max(-0.03, +(mount.cx - 0.001).toFixed(4))) })}>−</button>
          <input type="number" min="-0.03" max="0.03" step="any" value={mount.cx} onChange={(e) => onMount({ cx: Number(e.target.value) })} />
          <button onClick={() => onMount({ cx: Math.min(0.03, Math.max(-0.03, +(mount.cx + 0.001).toFixed(4))) })}>+</button>
        </div>
      </label>
      <label className="field"><span>Center Y</span>
        <div className="stepper">
          <button onClick={() => onMount({ cy: Math.min(0.03, Math.max(-0.03, +(mount.cy - 0.001).toFixed(4))) })}>−</button>
          <input type="number" min="-0.03" max="0.03" step="any" value={mount.cy} onChange={(e) => onMount({ cy: Number(e.target.value) })} />
          <button onClick={() => onMount({ cy: Math.min(0.03, Math.max(-0.03, +(mount.cy + 0.001).toFixed(4))) })}>+</button>
        </div>
      </label>
    </div>}
    </>
  )
}

function RunDetail({ name, back }) {
  const [detail, setDetail] = useState(null)
  const [err, setErr] = useState('')
  const [reload, setReload] = useState(0) // bump to force the poll effect below to restart

  const active = !detail || !detail.meta.job || detail.meta.job.status === 'queued' || detail.meta.job.status === 'running'

  useEffect(() => {
    let stop = false
    // Success clears any stale error; failure clears detail so `active` stays true and the poll keeps
    // retrying until it recovers (a transient read during a re-run's write must never strand the page).
    const load = () => getJSON(`/api/runs/${encodeURIComponent(name)}`)
      .then((d) => { if (!stop) { setErr(''); setDetail(d) } })
      .catch((e) => { if (!stop) { setErr(String(e)); setDetail(null) } })
    load()
    if (!active) return () => { stop = true; clearInterval(t) }
    const t = setInterval(load, 2000) // poll live progress until finished
    return () => { stop = true; clearInterval(t) }
  }, [name, active, reload])

  async function rerun() {
    try {
      await postJSON(`/api/runs/${encodeURIComponent(name)}/retry`, {})
      setDetail(null) // stale 'done' state -> clear so the poll effect restarts and tracks the new job
      setReload((r) => r + 1)
    } catch (e) { setErr(String(e)) }
  }

  // Settings — all LIVE: every fix carries raw_t, so typing a new offset shifts the HUD instantly;
  // trail windows resize it instantly too. Apply persists all of them and re-burns with the same look.
  const cfg = detail?.config
  const [offV, setOffV] = useState(null)
  const [tailV, setTailV] = useState(null)
  const [headV, setHeadV] = useState(null)
  const [zoomV, setZoomV] = useState(null)
  const [pipV, setPipV] = useState(null) // perspective PiP knobs {yaw,pitch,zoom,aspect,sync} (live; Apply persists)
  const [mountV, setMountV] = useState(null) // stitcher knobs {roll,mirrored,seam position,byaw,bpitch,cx,cy,focal,rim,feather,colour,search} (live; Apply persists + re-estimates the seam)
  const [audioV, setAudioV] = useState(null) // burned-clip mic pick "main"|"raw" (Apply persists; live player always plays the mp4's sound)
  const offCur = offV ?? cfg?.gps_offset_s ?? detail?.gps?.clock?.offset_s ?? 0
  const tailCur = tailV ?? cfg?.tail_s ?? TAIL_S
  const headCur = headV ?? cfg?.head_s ?? HEAD_S
  const zoomCur = zoomV ?? cfg?.zoom ?? 1 // view-scale multiplier (both px/m scales)
  const pipCur = { yaw: pipV?.yaw ?? cfg?.pip_yaw_deg ?? 0, pitch: pipV?.pitch ?? cfg?.pip_pitch_deg ?? 0,
                   zoom: pipV?.zoom ?? cfg?.pip_zoom ?? 1, aspect: pipV?.aspect ?? cfg?.pip_aspect ?? 1,
                   sync: pipV?.sync ?? cfg?.pip_sync_s ?? 0 }
  const mountCur = { roll: mountV?.roll ?? cfg?.pip_mount_roll_deg ?? 0, mirrored: mountV?.mirrored ?? !!cfg?.pip_mount_mirrored,
                     seam: mountV?.seam ?? cfg?.pip_seam_deg ?? 90, byaw: mountV?.byaw ?? cfg?.pip_b_yaw_deg ?? 0,
                     bpitch: mountV?.bpitch ?? cfg?.pip_b_pitch_deg ?? 0, cx: mountV?.cx ?? cfg?.pip_b_cx ?? 0,
                     cy: mountV?.cy ?? cfg?.pip_b_cy ?? 0, focal: mountV?.focal ?? cfg?.pip_focal ?? 593,
                     rim: mountV?.rim ?? cfg?.pip_rim ?? 968,
                     feather: mountV?.feather ?? cfg?.pip_feather_deg ?? 1, colour: mountV?.colour ?? cfg?.pip_colour ?? 1,
                     search: mountV?.search ?? cfg?.pip_seam_search_deg ?? 3.7 }
  const audioCur = audioV ?? cfg?.audio_source ?? "main" // which mic BURNED clips carry (live player always plays the mp4's own sound)
  // The stored virtcam doc carries DEFAULT_BASES: nose lens frame == canonical body gauge, inside lens the
  // exact back-to-back flip of it. What footage cannot pin down exactly (residual tilt/twist, disk-center
  // offset, storage chirality) is applied HERE at use time — identical math to virtcam.edit_bases at burn
  // time, so live preview and burned clips agree by construction. The seam CURVE itself was measured from
  // footage during analysis (virtcam.estimate_seam under these same knobs) and rides in the doc untouched.
  const vcEff = useMemo(() => {
    const v = detail?.gps?.virtcam || null
    if (!v?.lenses) return v
    return { ...v, lenses: editBases(v.lenses, mountCur) }
  }, [detail, mountV]) // eslint-disable-line react-hooks/exhaustive-deps

  async function applySettings() {
    try {
      await postJSON(`/api/runs/${encodeURIComponent(name)}/settings`, { offset_s: Number(offCur), tail_s: Number(tailCur), head_s: Number(headCur), zoom: Number(zoomCur), pip_yaw_deg: Number(pipCur.yaw), pip_pitch_deg: Number(pipCur.pitch), pip_zoom: Number(pipCur.zoom), pip_aspect: Number(pipCur.aspect), pip_sync_s: Number(pipCur.sync), audio_source: audioCur, pip_focal: Number(mountCur.focal), pip_rim: Number(mountCur.rim), pip_mount_roll_deg: Number(mountCur.roll), pip_mount_mirrored: !!mountCur.mirrored, pip_seam_deg: Number(mountCur.seam), pip_b_yaw_deg: Number(mountCur.byaw), pip_b_pitch_deg: Number(mountCur.bpitch), pip_b_cx: Number(mountCur.cx), pip_b_cy: Number(mountCur.cy), pip_seam_search_deg: Number(mountCur.search), pip_feather_deg: Number(mountCur.feather), pip_colour: Number(mountCur.colour) })
      setOffV(null); setTailV(null); setHeadV(null); setZoomV(null); setPipV(null); setMountV(null); setAudioV(null)
      setDetail(null) // re-analysis started -> clear so the poll effect tracks the new job
      setReload((r) => r + 1)
    } catch (e) { setErr(String(e)) }
  }

  // Highlight windows — pilot-owned: edit any window or add a custom one, Save burns them all.
  const [items, setItems] = useState(null) // null = untouched (show what the server has)
  const hl = items ?? detail?.highlights ?? []
  async function postHl(list) {
    try {
      await postJSON(`/api/runs/${encodeURIComponent(name)}/highlights`, {
        items: list.map((h) => ({ kind: h.kind, label: h.label, start: Number(h.start), end: Number(h.end) })),
      })
      setItems(null)
      setDetail(null)
      setReload((r) => r + 1)
    } catch (e) { setErr(String(e)) }
  }

  // Custom export: pick a window with the sliders, PREVIEW it on the full footage (same HUD math as
  // the burn — the player IS the preview), then add it to the list for burning.
  const vref = useRef(null) // the full-footage <video>, shared so stop-preview can pause it
  const dur = detail?.stitched_duration ?? 0
  const [lo, setLo] = useState(0)
  const [hi, setHi] = useState(60)
  const [preview, setPreview] = useState(null) // {at, end, id} while previewing a window

  if (err) return <div className="error">Failed to load run: {err}</div>
  if (!detail) return <div className="empty">Loading {name}…</div>

  const job = detail.meta.job
  const gps = detail.gps // aligned track log — the authoritative instrument source
  return (
    <>
      <div className="detail-head">
        <button className="link" onClick={back}>← All runs</button>
        <h2>{detail.name}</h2>
        <span className="kv">
          <span>⏱ {fmtClock(detail.stitched_duration)}</span>
          <span>🛰 {gps ? `${gps.points.length} fixes` : 'no track log'}</span>
        </span>
      </div>

      {job && (
        <>
          <JobPanel job={job} />
          {(job.status === 'failed' || job.status === 'done') && (
            <button className="primary" onClick={rerun}>
              {job.status === 'failed' ? 'Retry analysis' : 'Re-run analysis'}
            </button>
          )}
        </>
      )}

      {gps && detail.full && (
        <div className="clip-card" style={{ borderLeftColor: '#f97316' }}>
          <h3 style={{ marginTop: 0 }}>🎬 Full footage — live HUD</h3>
          <GpsVideo vref={vref} name={name} rel={detail.full} gps={gps} vc={vcEff} field={detail.field} off={offCur} tail={tailCur} head={headCur} zoom={zoomCur} preview={preview} onPreviewDone={() => setPreview(null)} pip={pipCur} onPip={(patch) => setPipV({ ...pipCur, ...patch })} mount={mountCur} onMount={(patch) => setMountV({ ...mountCur, ...patch })} />
          <p className="hint" style={{ margin: '6px 0 0' }}>
            Cards top-left, chase-cam view lower-right — same proportions as the burned clips. All controls live in the rows BELOW the footage — preset buttons on one (each group labeled with what it drives), dials grouped by what they drive on the rows after: pick a track-perspective preset or drag the lower-right quadrant to spin/tilt by hand (live only; Auto is what gets burned). When the run carries raw masters, the framed rectangle at the frame's right edge is the perspective PiP: pick Fwd/Left/Right/Aft or drag it to look around, zoom it in/out, reshape its canvas (1:1 / 4:3 / 16:9) and fine-adjust time between the two sources. The PiP stitches both fisheye tracks into ONE view: inside the true shared band (~2° where both reachs overlap) BOTH lenses render together, mixed across a cut curve MEASURED from footage — routed through whatever directions disagree least (sky, smooth content) and away from rigid near objects; outside it each lens stands alone. Near content still ghosts across that ramp — parallax, disclosed physics: two viewpoints centimetres apart cannot agree on close objects under any rotation. Both lens frames are stored back-to-back — the inside frame is the exact flip of the nose gauge, and that IS the starting orientation; what files and footage alike cannot pin down exactly is yours to fine-tune against real content: Focal FIRST (distant things like the horizon not MEETING across the seam is exactly what it fixes), then Inside tilt yaw/pitch if content still sits offset, Twist for the inside frame's roll about its own axis, Center X/Y for its disk center, PiP mirror if both flows run backwards. Seam position centers the band the estimator routes the cut through and Seam search widens it; Feather sets edge softness; Colour match blends the two lenses' white-balance step. Any of these that changes re-measures the seam from footage on Apply — so tune live first, then Apply persists everything, re-estimates and re-burns. Burned clips carry the mic you pick (mp4 or insv); the live player always plays the mp4's own sound.</p>
          <div className="settings">
            <label className="field"><span>Clock offset (s)</span>
              <div className="stepper">
                <button onClick={() => setOffV(offCur - 1)}>−</button>
                <input type="number" step="any" value={offCur} onChange={(e) => setOffV(Number(e.target.value))} />
                <button onClick={() => setOffV(offCur + 1)}>+</button>
              </div>
            </label>
            <label className="field"><span>Trail back (s)</span>
              <div className="stepper">
                <button onClick={() => setTailV(Math.min(3600, Math.max(5, tailCur - 15)))}>−</button>
                <input type="number" min="5" max="3600" step="1" value={tailCur} onChange={(e) => setTailV(Number(e.target.value))} />
                <button onClick={() => setTailV(Math.min(3600, Math.max(5, tailCur + 15)))}>+</button>
              </div>
            </label>
            <label className="field"><span>Trail ahead (s)</span>
              <div className="stepper">
                <button onClick={() => setHeadV(Math.min(3600, Math.max(5, headCur - 15)))}>−</button>
                <input type="number" min="5" max="3600" step="1" value={headCur} onChange={(e) => setHeadV(Number(e.target.value))} />
                <button onClick={() => setHeadV(Math.min(3600, Math.max(5, headCur + 15)))}>+</button>
              </div>
            </label>
            <label className="field"><span>Overlay zoom ×</span>
              <div className="stepper">
                <button onClick={() => setZoomV(Math.min(4, Math.max(0.25, +(zoomCur - 0.25).toFixed(2))))}>−</button>
                <input type="number" min="0.25" max="4" step="any" value={zoomCur} onChange={(e) => setZoomV(Number(e.target.value))} />
                <button onClick={() => setZoomV(Math.min(4, Math.max(0.25, +(zoomCur + 0.25).toFixed(2))))}>+</button>
              </div>
            </label>
            {/* which mic the BURNED clips carry — live preview always plays the mp4's own sound */}
            <div className="btnrow" role="group" aria-label="burned-clip audio">
              {[['main', 'mp4 mic'], ['raw', 'insv mic']].map(([a, lab]) => (
                <button key={a} className={audioCur === a ? 'on' : ''} onClick={() => setAudioV(a)}>{lab}</button>
              ))}
            </div>
            <button className="primary" style={{ marginTop: 0 }} onClick={applySettings}>Apply &amp; re-burn</button>
            {(offV != null || tailV != null || headV != null || zoomV != null || pipV != null || mountV != null || audioV != null) && (
              <button className="link" onClick={() => { setOffV(null); setTailV(null); setHeadV(null); setZoomV(null); setPipV(null); setMountV(null); setAudioV(null) }}>discard</button>
            )}
          </div>
        </div>
      )}

      {gps && detail.full && (
        <div className="clip-card" style={{ borderLeftColor: '#a78bfa' }}>
          <h3 style={{ marginTop: 0 }}>✂️ Export a track clip</h3>
          <div className="row">
            <label className="field"><span>Start — {fmtClock(lo)}</span>
              <input type="range" min="0" max={dur} step="1" value={lo} onChange={(e) => setLo(Math.min(Number(e.target.value), hi - 1))} />
            </label>
            <label className="field"><span>Stop — {fmtClock(hi)}</span>
              <input type="range" min="0" max={dur} step="1" value={hi} onChange={(e) => setHi(Math.max(Number(e.target.value), lo + 1))} />
            </label>
          </div>
          <div className="off-row">
            <button onClick={() => setPreview({ at: lo, end: hi, id: Date.now() })}>▶ Preview on the footage above</button>
            {preview && <button className="link" onClick={() => { vref.current?.pause(); setPreview(null) }}>stop preview</button>}
            <button className="primary" style={{ marginTop: 0 }} onClick={() => postHl([...hl, { kind: 'custom', label: `Custom ${fmtClock(lo)} – ${fmtClock(hi)}`, start: lo, end: hi }])}>
              Export with HUD
            </button>
          </div>
        </div>
      )}

      {gps && (
        <>
          <h3 style={{ marginBottom: 4 }}>⭐ Highlight windows — edit or add, then save to burn</h3>
          {hl.map((h, i) => (
            <div key={i} className="clip-card" style={{ borderLeftColor: '#22c55e' }}>
              <div className="time">⏱ {fmtClock(h.start)} – {fmtClock(h.end)} · {h.kind}</div>
              <p>{h.label}</p>
              <div className="off-row">
                <label><span>start (s)</span><input className="mini" type="number" step="1" value={Math.round(h.start)} onChange={(e) => setItems(hl.map((x, j) => (j === i ? { ...x, start: Number(e.target.value) } : x)))} /></label>
                <label><span>stop (s)</span><input className="mini" type="number" step="1" value={Math.round(h.end)} onChange={(e) => setItems(hl.map((x, j) => (j === i ? { ...x, end: Number(e.target.value) } : x)))} /></label>
                <button className="link" onClick={() => postHl(hl.filter((_, j) => j !== i))}>remove</button>
                {h.clip && (
                  <a className="link" href={`/runs/${encodeURIComponent(name)}/${h.clip}`} download={h.clip.split('/').pop()} title="Save the burned file instead of streaming it">⬇ download</a>
                )}
              </div>
              {h.clip ? (
                <video controls preload="metadata" src={`/runs/${encodeURIComponent(name)}/${h.clip}`} />
              ) : (
                <p className="hint">Not cut yet — Apply the settings above to burn these windows with the HUD.</p>
              )}
            </div>
          ))}

          <div className="off-row">
            <button className="primary" disabled={!items} onClick={() => postHl(hl)}>Save &amp; re-burn</button>
            {items && <button className="link" onClick={() => setItems(null)}>discard edits</button>}
          </div>
        </>
      )}
    </>
  )
}

function NewRun({ created, back }) {
  const [mode, setMode] = useState('library') // 'library' | 'upload'
  const [media, setMedia] = useState(null) // { root, groups: [{name, videos: [{name,path,size_bytes,duration_s}], logs}] }
  const [selected, setSelected] = useState([]) // absolute paths; stitched in filename order
  const [preview, setPreview] = useState('') // path of the file previewing in <video>
  const [files, setFiles] = useState([]) // upload-mode File objects
  const [runName, setRunName] = useState('')
  const [nameTouched, setNameTouched] = useState(false)
  const [progress, setProgress] = useState({})
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  useEffect(() => { getJSON('/api/media').then(setMedia).catch((e) => setErr(String(e))) }, [])

  function toggle(path) {
    const next = selected.includes(path) ? selected.filter((p) => p !== path) : [...selected, path]
    setSelected(next)
    if (!nameTouched) setRunName(suggestName(next, media?.root)) // auto-suggest until user edits the name
  }

  function toggleGroup(g) {
    const paths = g.videos.map((f) => f.path)
    const all = paths.every((p) => selected.includes(p))
    const next = all ? selected.filter((p) => !paths.includes(p)) : [...selected, ...paths.filter((p) => !selected.includes(p))]
    setSelected(next)
    if (!nameTouched) setRunName(suggestName(next, media?.root))
  }

  async function submit(e) {
    e.preventDefault()
    setErr(''); setBusy(true)
    try {
      if (mode === 'library') {
        const paths = [...selected].sort((a, b) => a.split('/').pop().localeCompare(b.split('/').pop()))
        await postJSON('/api/runs', { name: runName, paths })
      } else {
        const uids = []
        for (const f of files) uids.push(await uploadFileResumably(f, (name, frac) => setProgress((p) => ({ ...p, [name]: frac }))))
        const res = await fetch(`/api/uploads/${uids[uids.length - 1]}/complete`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ run_name: runName, upload_ids: uids }),
        })
        if (!res.ok) throw new Error(`${res.status} ${await res.text()}`)
      }
      created(runName)
    } catch (e2) {
      setErr(String(e2))
      setBusy(false)
    }
  }

  const ready = mode === 'upload' || selected.length > 0

  return (
    <form onSubmit={submit} className="clip-card" style={{ borderLeftColor: '#38bdf8' }}>
      <div className="row" style={{ alignItems: 'center', gap: 12 }}>
        <button type="button" className="link" onClick={back}>← Back</button>
        <h3 style={{ margin: 0 }}>New analysis</h3>
      </div>
      {err && <div className="error">{err}</div>}

      <label className="field"><span>Run name</span>
        <input required value={runName} onChange={(e) => { setRunName(e.target.value); setNameTouched(true) }} placeholder="my_flight" pattern="[A-Za-z0-9._-]+" />
      </label>

      <p className="hint" style={{ margin: '4px 0' }}>
        One folder = one analysis: a folder's clips get stitched into one timeline (raw .insv masters ride along as parallel capture — their IMU becomes measured BANK/PITCH/G and their dual fisheye video becomes the steerable perspective PiP) and its ForeFlight track logs are imported automatically — nothing else to configure. The nearest airport's real runways AND its elevation are looked up and cached (that elevation grounds AGL), the camera-clock error is auto-aligned (motion ↔ ground speed), and you fine-tune live in the browser. Applying a final offset burns the takeoff/landing/cruise highlights with the same HUD.
      </p>

      <div className="row">
        <button type="button" className={`tab ${mode === 'library' ? 'on' : ''}`} onClick={() => setMode('library')}>Media library</button>
        <button type="button" className={`tab ${mode === 'upload' ? 'on' : ''}`} onClick={() => setMode('upload')}>Upload files</button>
      </div>

      {mode === 'library' && (
        <>
          <p className="hint" style={{ margin: '4px 0' }}>
            Library root {media?.root ?? '…'} — each folder is one analysis; tick its master box to select ALL its clips, or pick singles. Selected clips stitch in filename order; that folder's track logs come along automatically. Tap ▶ to preview.
          </p>
          {(media?.groups || []).map((g) => {
            const all = g.videos.length > 0 && g.videos.every((f) => selected.includes(f.path))
            return (
              <div key={g.name} className="clip-card" style={{ margin: '6px 0', borderLeftColor: all ? '#38bdf8' : undefined }}>
                <label className="row" style={{ alignItems: 'center', gap: 10, cursor: 'pointer' }}>
                  <input type="checkbox" checked={all} onChange={() => toggleGroup(g)} />
                  <strong>📁 {g.name}</strong>
                  <span className="kv">
                    <span>{g.videos.length} clip(s)</span>
                    <span title={g.logs.map((l) => l.name).join(', ')}>🛰 {g.logs.length} track log(s){g.logs.length ? ' — auto-imported' : ''}</span>
                  </span>
                </label>
                {g.videos.map((f) => (
                  <div key={f.path}>
                    <label className="row" style={{ alignItems: 'center', gap: 10, cursor: 'pointer' }}>
                      <input type="checkbox" checked={selected.includes(f.path)} onChange={() => toggle(f.path)} />
                      <strong onClick={() => setPreview(preview === f.path ? '' : f.path)} style={{ cursor: 'pointer' }}>🎬 {f.name}</strong>
                      <button type="button" className="link" onClick={() => setPreview(preview === f.path ? '' : f.path)}>
                        {preview === f.path ? 'hide ▶' : '▶ preview'}
                      </button>
                      <span className="kv"><span>⏱ {fmtClock(f.duration_s)}</span><span>{fmtBytes(f.size_bytes)}</span></span>
                    </label>
                    {preview === f.path && (
                      <video controls preload="metadata" src={`/api/media/file?path=${encodeURIComponent(f.path)}`} />
                    )}
                  </div>
                ))}
              </div>
            )
          })}
        </>
      )}
      {mode === 'upload' && (
        <>
          <input type="file" multiple accept=".mp4,.insv,track*.csv" onChange={(e) => setFiles([...e.target.files])} />
          {Object.entries(progress).map(([n, f]) => (
            <div key={n} className="hint">{n}: {Math.round(f * 100)}%</div>
          ))}
        </>
      )}

      <button className="primary" disabled={busy || !ready}>
        {busy ? 'Working…' : mode === 'library' && selected.length > 1 ? `Analyze ${selected.length} stitched clips` : 'Start analysis'}
      </button>
    </form>
  )
}

export default function App() {
  const [view, setView] = useState({ type: 'list' })
  const [runs, setRuns] = useState([])

  useEffect(() => {
    getJSON('/api/runs').then((d) => setRuns(d.runs)).catch(() => {})
  }, [])

  return (
    <>
      <div className="topbar">
        <h1>🛰 AeroTrackHUD</h1>
        <span className="sub">GPS track log → live web HUD + burned highlight clips</span>
        <div className="spacer" />
        {view.type !== 'new' && (
          <button className="link" onClick={() => setView({ type: 'new' })}>+ New analysis</button>
        )}
        {view.type === 'list' && (
          <button className="link" onClick={() => getJSON('/api/runs').then((d) => setRuns(d.runs))}>refresh</button>
        )}
      </div>
      <main>
        {view.type === 'new' ? (
          <NewRun created={(name) => setView({ type: 'run', name })} back={() => setView({ type: 'list' })} />
        ) : view.type === 'list' ? (
          <RunList runs={runs} open={(name) => setView({ type: 'run', name })} />
        ) : (
          <RunDetail name={view.name} back={() => setView({ type: 'list' })} />
        )}
      </main>
    </>
  )
}
