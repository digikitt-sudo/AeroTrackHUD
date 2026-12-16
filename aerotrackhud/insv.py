"""Insta360 .insv telemetry — the raw dual-fisheye footage carries its OWN instruments.

An .insv is an MP4-family container ffmpeg demuxes directly (two HEVC fisheye tracks + AAC). Its tail
is a trailer: a 72-byte footer of padding(32) + size u32 LE + version u32 LE + magic(32) closes the
trailer, whose LAST record before the footer is an offsets table — 10-byte entries of [id u8][flags u8]
[payload-size u32 LE][payload-offset u32 LE relative to the trailer start]. Records are NOT contiguous
(zero/0x81 padding sits between them), so only this table gives exact boundaries.

What we take from it, and why:
  * IMU (record id 3): [u64 boot-relative µs][6× u16 raw counts centered at 32768] — acc xyz then gyro
    xyz — at ~1 kHz. Raw counts; the physical scale is NOT labeled anywhere in the file, so it gets
    calibrated downstream by fitting against the track (same evidence-first philosophy as gps.py).
  * ExtraMetadata (record id 1, protobuf): camera model + firmware strings for disclosure and per-lens
    calibration strings — fisheye intrinsics on the SENSOR grid plus each lens's FACTORY MOUNT: small
    yaw/pitch tilt angles against a shared canonical (IMU-chip) frame, plus a translation that reads
    exactly 0,0,0 for lens A. The mount was always in these files; earlier code just misread the layout.

What we deliberately NEVER extract: the device serial and internal file paths that sit in the same
protobuf. Personal data stops here.

Timestamps are boot-relative microseconds — a camera-LOCAL clock; converting to stitched-timeline
seconds (subtracting the first sample, adding timeline_offset) is the caller's job, exactly like a GPS
fix's UTC placement is gps.py's job.
"""

import os
import re
import struct

_MAGIC = b"8db42d694ccc418790edff439fe026bf"
_FOOTER_SIZE = 32 + 4 + 4 + 32

_IMU_RECORD = 3          # record id carrying the IMU stream (observed on X4 fw v1.9.x)
_MODEL_RE = re.compile(r"(Insta360 [A-Za-z0-9 .]{2,16})")
_FW_RE = re.compile(r"^v\d[\w.]*$")
# A calibration string: underscore-separated numbers ("2_2887.480_4007.150_...").
_CAL_RE = re.compile(r"^\d+([_-][-\d.]+){6,}$")


def is_insv(path) -> bool:
    return os.path.splitext(path)[1].lower() == ".insv"


# ----------------------------------------------------------------- trailer ----

def read_trailer(path: str) -> dict:
    """Parse an .insv tail into {"version", "trailer_len", "records": {id: payload_bytes}}.
    Raises ValueError when the file does not end in a valid Insta360 trailer footer."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        f.seek(size - _FOOTER_SIZE)
        footer = f.read(_FOOTER_SIZE)
        if footer[40:72] != _MAGIC:
            raise ValueError(f"{os.path.basename(path)} does not end in an Insta360 telemetry trailer")
        trailer_len = int.from_bytes(footer[32:36], "little")
        version = int.from_bytes(footer[36:40], "little")
        T = size - trailer_len

        # The offsets table is the record whose descriptor ends exactly where the footer begins.
        f.seek(size - _FOOTER_SIZE - 6)
        desc = f.read(6)
        if desc[1] != 0:
            raise ValueError(f"{os.path.basename(path)}: record before footer is id={desc[1]}, not the offsets table")
        tsize = int.from_bytes(desc[2:6], "little")
        f.seek(size - _FOOTER_SIZE - 6 - tsize)
        table = f.read(tsize)

        records = {}
        for i in range(0, len(table) - 9, 10):
            rid = table[i]
            rsize = int.from_bytes(table[i + 2:i + 6], "little")
            roff = int.from_bytes(table[i + 6:i + 10], "little")
            if not (rsize and T + roff + rsize <= size):
                continue
            f.seek(T + roff)
            records[rid] = f.read(rsize)
        return {"version": version, "trailer_len": trailer_len, "records": records}


# --------------------------------------------------------------------- IMU ----

def decode_imu(buf: bytes) -> list:
    """IMU payload -> [(t_us, acc_x, acc_y, acc_z, gyro_x, gyro_y, gyro_z), ...].

    Two entry layouts exist across firmware; which one a file uses is decided by size divisibility.
    raw-u16 counts arrive centered at 32768 (rest reads ~0); f64 entries are already engineering-ish."""
    f64_entry, raw_entry = 8 + 6 * 8, 8 + 6 * 2
    if len(buf) % f64_entry == 0 and len(buf) % raw_entry != 0:
        fmt, stride, center = "<Q6d", f64_entry, None
    elif len(buf) % raw_entry == 0:
        fmt, stride, center = "<Q6H", raw_entry, 32768.0
    else:
        raise ValueError(f"IMU record of {len(buf)} bytes matches neither entry layout")
    out = []
    for i in range(0, len(buf), stride):
        v = struct.unpack_from(fmt, buf, i)
        if center is not None:
            out.append((v[0], *(x - center for x in v[1:])))
        else:
            out.append(v)
    return out


# ----------------------------------------------------------- ExtraMetadata ----

def _varint(buf, i):
    r = s = 0
    while True:
        b = buf[i]
        i += 1
        r |= (b & 127) << s
        s += 7
        if not b & 128:
            return r, i


def _pb_fields(buf):
    """Protobuf wire-format walk -> (field_no, kind, value); nested messages are NOT descended."""
    i = 0
    while i < len(buf):
        try:
            key, i = _varint(buf, i)
        except IndexError:
            return
        fn, wt = key >> 3, key & 7
        if fn == 0:
            return
        if wt == 0:
            try:
                v, i = _varint(buf, i)
            except IndexError:
                return
            yield fn, "v", v
        elif wt == 5 and i + 4 <= len(buf):
            yield fn, "b4", buf[i:i + 4]; i += 4
        elif wt == 1 and i + 8 <= len(buf):
            yield fn, "b8", buf[i:i + 8]; i += 8
        elif wt == 2:
            try:
                ln, i = _varint(buf, i)
            except IndexError:
                return
            sub = buf[i:i + ln]
            if len(sub) < ln:
                return
            i += ln
            yield fn, "bytes", sub
        else:
            return  # unknown wire type — stop honestly rather than guess


def parse_extra_metadata(buf: bytes) -> dict:
    """ExtraMetadata protobuf -> {"model", "firmware", "cal_strings"}.

    Only the fields this product uses are decoded; the serial and internal paths that share the message
    are simply never looked at (see module docstring)."""
    model = firmware = None
    cal = []
    for _fn, kind, v in _pb_fields(buf):
        if kind != "bytes":
            continue
        try:
            s = v.decode("ascii")
        except (UnicodeDecodeError, ValueError):
            continue
        if not s:
            continue
        m = _MODEL_RE.search(s)
        if model is None and m:
            model = m.group(1)
        elif firmware is None and _FW_RE.match(s):
            firmware = s
        elif _CAL_RE.match(s) and s not in cal:  # serials/paths/timestamps never match this shape
            cal.append(s)
    return {"model": model, "firmware": firmware, "cal_strings": cal}


def parse_calibration(s: str) -> dict:
    """One calibration string -> {"model_type", "lenses": [typed lens dicts], "extra": [...], "raw": s}.

    Two group shapes are recognized by SHAPE (never guessed):

    * MEI extended group — starts with the mirror parameter xi (0.5 < v < 3, e.g. 1.94817) and carries
      separate fx/fy: [xi, fx, fy, cx, cy, yaw°, pitch°, half_fov°, t_x,t_y,t_z, k1..k4, zero, p1, p2,
      s1..s4, tauX, tauY] then this group's sensor-grid pair (ref_w, ref_h). This is the model Insta360
      Studio actually projects with (unified spherical: x = X/(Z+xi), then radial k1..k4 + tangential
      p1,p2 + thin-prism s1..s4 in normalized space) — cross-confirmed against an independent open-source
      X5 pipeline that reproduces Studio output to ~22 dB PSNR with exactly these fields.

    * Legacy group — starts with a single focal length (v > 1000): [focal_px, cx, cy, yaw°, pitch°,
      half_fov°], optionally followed by the same t(3) + flag(≈1.0) + tail(3) block seen on X4.

    The per-lens yaw/pitch ARE the factory mount extrinsics: small degrees of lens-frame tilt against a
    shared canonical (IMU-chip) frame, composed exactly as R_k = Ry(180° if aft)·Ry(yaw)·Rx(pitch). Lens
    A's t reads exactly 0,0,0 — it sits at the canonical center; lens B's t (~3 cm along the axis) is
    its physical back-to-back offset, irrelevant for distant scenery. The aft lens's 180° flip about
    canonical Y is NOT in these numbers (no small angle can encode it); callers apply it by convention.
    Principal points sit on the SENSOR grid (cx ~4007 for a lens covering an 8000-wide half of a
    16000x6000 stitched sensor). tau/tail values ride along raw — meaning not claimed, never used."""
    try:
        vals = [float(t) for t in s.split("_")]
    except ValueError:
        return {"model_type": None, "lenses": [], "extra": [], "raw": s}

    def is_ref(j):  # a sensor-grid pair reads big-then-small (16000_6000), never focal/cx order
        return j + 1 < len(vals) and vals[j] > 2.0 * vals[j + 1] > 4000.0

    lenses, i = [], 1  # vals[0] is the group type tag — kept raw, meaning not claimed
    while i < len(vals):
        v = vals[i]
        if 0.5 < v < 3.0 and i + 2 <= len(vals) and vals[i + 1] > 1000.0:  # MEI group (xi first)
            full = is_ref(i + 24)   # full profile carries k1..k4, s1..s4 and tauX/tauY too
            if full and i + 27 <= len(vals):
                g = {"model": "mei", "xi": v, "fx_px": vals[i + 1], "fy_px": vals[i + 2],
                     "cx_px": vals[i + 3], "cy_px": vals[i + 4], "yaw_deg": vals[i + 5],
                     "pitch_deg": vals[i + 6], "half_fov_deg": vals[i + 7], "t": vals[i + 8:i + 11],
                     "k1": vals[i + 11], "k2": vals[i + 12], "k3": vals[i + 13], "k4": vals[i + 14],
                     "p1": vals[i + 16], "p2": vals[i + 17],
                     "s1": vals[i + 18], "s2": vals[i + 19], "s3": vals[i + 20], "s4": vals[i + 21],
                     "tau_x": vals[i + 22], "tau_y": vals[i + 23],
                     "ref_w": vals[i + 24], "ref_h": vals[i + 25]}
                i += 27  # group(24) + ref pair(2) + per-group type tag(1)
            elif not full and is_ref(i + 16) and i + 19 <= len(vals):
                g = {"model": "mei", "xi": v, "fx_px": vals[i + 1], "fy_px": vals[i + 2],
                     "cx_px": vals[i + 3], "cy_px": vals[i + 4], "yaw_deg": vals[i + 5],
                     "pitch_deg": vals[i + 6], "half_fov_deg": vals[i + 7], "t": vals[i + 8:i + 11],
                     "k1": vals[i + 11], "k2": vals[i + 12], "k3": vals[i + 13],
                     "p1": vals[i + 14], "p2": vals[i + 15],
                     "ref_w": vals[i + 16], "ref_h": vals[i + 17]}
                i += 19  # group(16) + ref pair(2) + per-group type tag(1)
            else:
                break  # xi-shaped value that fits no known MEI layout — stop honestly
        elif v > 1000.0 and i + 6 <= len(vals) and 20.0 < vals[i + 5] < 179.5:  # legacy group
            g = {"model": "equi", "focal_px": v, "cx_px": vals[i + 1], "cy_px": vals[i + 2],
                 "yaw_deg": vals[i + 3], "pitch_deg": vals[i + 4], "half_fov_deg": vals[i + 5]}
            i += 6
            if (i + 7 <= len(vals) and all(abs(x) < 0.5 for x in vals[i:i + 3])
                    and abs(vals[i + 3] - 1.0) < 0.2):  # t(3)+flag+bias block by shape
                g["t"] = vals[i:i + 3]
                g["tail"] = vals[i + 4:i + 7]
                i += 7
            if is_ref(i):
                g["ref_w"], g["ref_h"] = vals[i], vals[i + 1]
                i += 2
        else:
            break  # no longer looking at a lens group — stop honestly, keep the tail raw
        lenses.append(g)
    return {"model_type": int(vals[0]) if vals else None, "lenses": lenses,
            "extra": vals[i:], "raw": s}


# ------------------------------------------------------------------ public ----

def read_telemetry(path: str) -> dict:
    """One .insv -> everything this product needs from its telemetry trailer:

        {"model", "firmware", "imu": [(t_us, ax, ay, az, gx, gy, gz), ...],
         "calibration": [parsed calibration string dicts...]}   # per-lens intrinsics + factory mount angles

    Personal fields (serial, internal paths) are never parsed out of the protobuf — see module docstring."""
    tr = read_trailer(path)
    recs = tr["records"]
    if _IMU_RECORD not in recs:
        raise ValueError(f"{os.path.basename(path)}: trailer carries no IMU record")
    meta = parse_extra_metadata(recs[1]) if 1 in recs else {"model": None, "firmware": None, "cal_strings": []}
    return {
        "model": meta["model"],
        "firmware": meta["firmware"],
        "imu": decode_imu(recs[_IMU_RECORD]),
        "calibration": [parse_calibration(s) for s in meta["cal_strings"]],
    }
