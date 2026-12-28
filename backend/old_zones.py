"""Copy the no-go zones and virtual walls of an old map onto a new one.

After a factory reset the robot has no maps and can't be given the old ones back
(docs/COMMAND_PROTOCOL.md, "Use a stored map"): it has to map the home again. The old
maps are still in the Tuya cloud, or here on disk, with their zones and walls. A new map
has its own zero point, and is turned as well when the run started somewhere else, so the
old coordinates don't fit it.

line_up() finds how the old map lies on the new one by its walls: it turns the old walls
in steps, finds the best shift for every step in one go (a cross-correlation by FFT) and
then fine-tunes the best few. The result is a proposal: the page draws the old zones on the
new map, where they can be moved and turned before anything is saved.

Everything here is in map pixels (5 cm on the robots seen so far) with y pointing down. A
position is {"angle", "dx", "dy"}: turn the old map clockwise by `angle` degrees around its
`pivot`, then shift it.
"""
from __future__ import annotations

import os
import re

import numpy as np

import frames
import stored_map

MATCH_PX = 2          # a wall within this many pixels (10 cm) of a wall of the other map is the same wall
MIN_WALLS = 30        # wall pixels a map needs before its walls say anything
MAX_FITS = 3          # positions to propose, the best first
TURN_STEP = 3         # degrees between two turns of the first search
_NEAR = np.array([1.0, 0.8, 0.5, 0.25, 0.0], dtype=np.float32)   # worth of a wall 0, 1, 2, 3, more pixels away
_ON_FLOOR = -0.3      # worth of an old wall in the middle of the new map's floor
_KEY = re.compile(r"\d{1,20}_\d{1,12}")
_SLOT = re.compile(r"mm_map_(\d+)_")   # the robot's number of a map, also in the map file's header
_COPY = re.compile(r"(\d+)_(\d+)_robot_map\.bin")


# ---- the old maps -------------------------------------------------------------

def _copies():
    """{key: path} of the map files on disk; key = "<record id>_<upload time>"."""
    out = {}
    for folder in (stored_map.OLD, stored_map.STORE):
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            m = _COPY.fullmatch(name)
            if m:
                out[f"{m[1]}_{m[2]}"] = os.path.join(folder, name)
    return out


def _known_maps():
    """{key: {"id", "time", "name"}} of every map upload in the cloud's list, hidden ones and
    the older ones of a floor too, or on disk."""
    records = []
    for f in stored_map.floors() + stored_map.hidden_floors():
        m = _SLOT.search(str(f.get("slot") or ""))
        records += [{**r, "number": int(m[1]) if m else None} for r in f["records"] if r["time"]]
    names = {r["id"]: r["name"] for r in records}
    out = {f"{r['id']}_{r['time']}": r for r in records}
    for key, path in _copies().items():
        if key not in out:
            rid, stamp = (int(v) for v in key.split("_"))
            out[key] = {"id": rid, "time": stamp, "name": names.get(rid) or _name_before(records, path, stamp)}
    return out


def _name_before(records, path, stamp):
    """A name for a copy of a map that the cloud no longer lists (a new mapping run made it drop
    three of them): that of the last older upload with the same map number, which is a floor's
    own. None when there is none."""
    with open(path, "rb") as f:
        head = f.read(24)
    number = stored_map.parse_header(head)["map_id"] if len(head) == 24 else None
    older = [r for r in records if r["number"] is not None and r["number"] == number and r["time"] <= stamp]
    return max(older, key=lambda r: r["time"])["name"] if older else None


def _map_bytes(key, info):
    path = _copies().get(key)
    if path:
        with open(path, "rb") as f:
            return f.read()
    return stored_map.floor_map_bytes(info)


def sources(floor):
    """The maps whose zones can be copied onto `floor` (one of stored_map.floors()): every
    other upload with zones or walls, the newest first.
    -> ([{"key", "name", "time", "zones", "walls"}], how many maps could not be read)"""
    out, unreadable = [], 0
    for key, info in _known_maps().items():
        if (info["id"], info["time"]) == (floor["id"], floor["time"]):
            continue
        try:
            ov = frames.overlays(stored_map.split_robot_map(_map_bytes(key, info))[1])
        except Exception:   # not downloadable or not a map: the other maps still count
            unreadable += 1
            continue
        zones, walls = len(ov.get("zones") or []), len(ov.get("walls") or [])
        if zones or walls:
            out.append({"key": key, "name": info["name"], "time": info["time"], "zones": zones, "walls": walls})
    return sorted(out, key=lambda s: s["time"], reverse=True), unreadable


def copy_onto(floor, key):
    """The zones and walls of the old map `key` (see sources), in that map's own pixels, and
    how that map lies on `floor`. KeyError for an unknown map, ValueError when one of the two
    can't be read or they can't be compared.
    -> {"key", "name", "time", "pivot", "zones", "walls", "outline" (the old wall pixels), "fits"}"""
    info = _known_maps().get(key) if _KEY.fullmatch(str(key)) else None
    if info is None:
        raise KeyError(key)
    old, new = _decode(_map_bytes(key, info)), _decode(stored_map.floor_map_bytes(floor))
    if old["hdr"]["resolution_cm"] != new["hdr"]["resolution_cm"]:
        raise ValueError("the two maps have another scale")
    ov = stored_map.with_px(frames.overlays(old["trailer"]), old["hdr"])
    ys, xs = np.nonzero(old["walls"])
    return {"key": key, "name": info["name"], "time": info["time"], "pivot": _pivot(old),
            "zones": [{"mode": z["mode"], "px": z["px"]} for z in ov["no_go_zones"]],
            "walls": [{"px": w["px"]} for w in ov["virtual_walls"]],
            "outline": np.column_stack([xs, ys]).tolist(),
            "fits": line_up(old, new)}


def _decode(blob):
    """{"hdr", "trailer", "walls", "floor"}: the last two are height x width masks."""
    from tuya_vacuum.map.layout import Layout
    try:
        layout, trailer = stored_map.split_robot_map(blob)
        hdr = stored_map.parse_header(layout)
        lay = Layout(layout)
        grid = np.frombuffer(bytes(lay._map_data_array), dtype=np.uint8).reshape(lay.height, lay.width)
    except Exception as e:
        raise ValueError(f"a map file can't be read ({type(e).__name__})") from None
    blank = (grid == 243) | (grid == 255)   # map_vector.BG_VALUES
    return {"hdr": hdr, "trailer": trailer,
            "walls": ~blank & (grid % 2 == 1), "floor": ~blank & (grid % 4 == 0)}


def _pivot(m):
    return [m["walls"].shape[1] / 2, m["walls"].shape[0] / 2]


# ---- lining up ----------------------------------------------------------------

def line_up(old, new):
    """How the old map lies on the new one: up to MAX_FITS clearly different positions, the
    best first, as [{"angle", "dx", "dy", "match"}]. `match` (0 to 1) is the share of the walls
    that have a wall of the other map next to them, counted on the map where that share is
    larger: one of the two may cover fewer rooms. The position for a new map with the same
    zero point is always tried; it is the only one when a map has too few walls to compare."""
    pivot = np.array(_pivot(old), dtype=np.float32)
    pts, new_pts = _points(old["walls"]) - pivot, _points(new["walls"])
    same_origin = (0.0, (new["hdr"]["origin_x"] - old["hdr"]["origin_x"]) / 10,
                   (new["hdr"]["origin_y"] - old["hdr"]["origin_y"]) / 10)
    if len(pts) < MIN_WALLS or len(new_pts) < MIN_WALLS:
        return [_fit(same_origin, 0.0)]
    worth, new_far, old_far = _worth(new), _distance(new["walls"]), _distance(old["walls"])

    def match(pose):
        there = _at(new_far, _place(pts, pose) + pivot, MATCH_PX + 1) <= MATCH_PX
        back = _at(old_far, _place_back(new_pts - pivot, pose) + pivot, MATCH_PX + 1) <= MATCH_PX
        return float(max(there.mean(), back.mean()))

    found = []
    for pose in [same_origin, *_search(pts, pivot, worth)]:
        pose = _tune(pts, pivot, worth, pose)
        found.append((match(pose), _score(pts, pivot, worth, pose), pose))
    found.sort(key=lambda f: (round(f[0], 2), f[1]), reverse=True)
    fits: list[dict] = []
    for share, _, pose in found:
        if len(fits) < MAX_FITS and all(_differs(pose, f) for f in fits):
            fits.append(_fit(pose, share))
    return fits


def _fit(pose, share):
    angle = round((pose[0] + 180) % 360 - 180, 1)
    return {"angle": angle, "dx": round(pose[1], 1), "dy": round(pose[2], 1), "match": round(share, 2)}


def _differs(pose, fit):
    turn = abs((pose[0] - fit["angle"] + 180) % 360 - 180)
    return turn > 8 or abs(pose[1] - fit["dx"]) > 10 or abs(pose[2] - fit["dy"]) > 10


def _points(mask):
    """The centres of a mask's pixels, as [x, y] rows."""
    ys, xs = np.nonzero(mask)
    return np.column_stack([xs, ys]).astype(np.float32) + 0.5


def _turn(angle):
    c, s = np.cos(np.radians(angle)), np.sin(np.radians(angle))
    return np.array([[c, s], [-s, c]], dtype=np.float32)   # for row vectors, y down: clockwise


def _place(pts, pose):
    return pts @ _turn(pose[0]) + np.array(pose[1:], dtype=np.float32)


def _place_back(pts, pose):
    return (pts - np.array(pose[1:], dtype=np.float32)) @ _turn(-pose[0])


def _grown(mask):
    """The mask and the pixels next to it, corners included."""
    p = np.pad(mask, 1)
    p = p[:-2] | p[1:-1] | p[2:]
    return p[:, :-2] | p[:, 1:-1] | p[:, 2:]


def _distance(walls):
    """Pixels to the nearest wall, counted up to the length of _NEAR."""
    far = np.zeros(walls.shape, dtype=np.uint8)
    near = walls
    for _ in range(len(_NEAR) - 1):
        far += ~near
        near = _grown(near)
    return far


def _worth(m):
    """What an old wall on each pixel of the map is worth: much on or next to a wall, less than
    nothing in the middle of a room, nothing outside the map."""
    far = _distance(m["walls"])
    return np.where((far == len(_NEAR) - 1) & m["floor"], np.float32(_ON_FLOOR), _NEAR[far])


def _at(grid, pts, outside):
    """The grid's values under the points."""
    xy = np.floor(pts).astype(np.int32)
    inside = (xy[:, 0] >= 0) & (xy[:, 1] >= 0) & (xy[:, 0] < grid.shape[1]) & (xy[:, 1] < grid.shape[0])
    out = np.full(len(pts), outside, dtype=grid.dtype)
    out[inside] = grid[xy[inside, 1], xy[inside, 0]]
    return out


def _score(pts, pivot, worth, pose):
    return float(_at(worth, _place(pts, pose) + pivot, 0).sum())


def _search(pts, pivot, worth):
    """The best shift for every turn, on half the resolution; the most promising ones that
    differ clearly, as (angle, dx, dy)."""
    h, w = (np.array(worth.shape) + 1) // 2
    padded = np.pad(worth, ((0, h * 2 - worth.shape[0]), (0, w * 2 - worth.shape[1])))
    small = padded.reshape(h, 2, w, 2).mean(axis=(1, 3))
    reach = int(np.ceil(np.hypot(*np.abs(pts).max(axis=0)) / 2)) + 2   # of the old map, turned any way
    size = 2 ** int(np.ceil(np.log2(max(h, w) + 2 * reach)))
    target = np.fft.rfft2(small, s=(size, size))
    peaks = []
    for angle in range(0, 360, TURN_STEP):
        cells = np.floor((pts @ _turn(angle)) / 2 + reach).astype(np.int32)
        count = np.bincount(cells[:, 1] * size + cells[:, 0], minlength=size * size).reshape(size, size)
        total = np.fft.irfft2(target * np.conj(np.fft.rfft2(count)), s=(size, size))
        y, x = np.unravel_index(int(np.argmax(total)), total.shape)
        x, y = (int(v) - size if v > max(h, w) else int(v) for v in (x, y))
        shift = (np.array([x, y]) + reach) * 2 - pivot
        peaks.append((float(total.max()), (float(angle), float(shift[0]), float(shift[1]))))
    peaks.sort(reverse=True)
    best: list[tuple] = []
    for _, pose in peaks:
        if len(best) < 2 * MAX_FITS and all(_differs(pose, _fit(b, 0)) for b in best):
            best.append(pose)
    return best


def _tune(pts, pivot, worth, pose):
    """Climb from a rough position to the best one near it, in ever smaller steps."""
    best = _score(pts, pivot, worth, pose)
    for turn, step in ((1.5, 2.0), (0.7, 1.0), (0.3, 0.5), (0.1, 0.5)):
        for _ in range(12):
            around = [(pose[0] + a * turn, pose[1] + x * step, pose[2] + y * step)
                      for a in (-1, 0, 1) for x in (-1, 0, 1) for y in (-1, 0, 1) if a or x or y]
            top, there = max((_score(pts, pivot, worth, p), p) for p in around)
            if top <= best:
                break
            best, pose = top, there
    return pose
