"""Fetch + render the robot's STORED maps.

This is the working path. The documented `realtime-map` endpoint returns an empty
array on this robot because laser vacuums stream the live map over P2P (device
<-> app, via a STUN server) rather than persisting it to cloud storage — so there
is no object for that endpoint to link to, even mid-run.

The saved multi-floor maps, however, DO go through cloud file storage:

    GET /v1.0/users/sweepers/file/{dev}/list?fileType=collect_recode&pageNo=1&pageSize=20
        -> result.datas[] = [{id, extend, time}, ...]
    GET /v1.0/users/sweepers/file/{dev}/download?id={id}
        -> {app_map: <url>, robot_map: <url>}      (pre-signed, ~1h, no auth)

`robot_map` is the Tuya layout-v1 binary (24-byte header + LZ4 body) we can parse
into rooms and pixels. `app_map` is a zlib-compressed bitmap for app display.

NOTE the literal API typo: fileType value is `collect_recode` (not "record").
`fileType=pic` lists per-cleaning history records instead.
"""
from __future__ import annotations
import os, json, io, re, time
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STORE = os.path.join(ROOT, "maps", "stored")
STATIC = os.path.join(ROOT, "web", "static")


def _cloud():
    from tuya_cloud import TuyaCloud, load_cfg
    cfg = load_cfg()
    return TuyaCloud(cfg), cfg["device_id"]


def list_maps(file_type="collect_recode", page_size=20):
    c, did = _cloud()
    r = c.get(f"/v1.0/users/sweepers/file/{did}/list"
              f"?fileType={file_type}&pageNo=1&pageSize={page_size}")
    if not r.get("success"):
        raise RuntimeError(f"list failed: {r.get('code')} {r.get('msg')}")
    return r.get("result", {}).get("datas", []) or []


def _store_path(map_id, key, stamp=None):
    # The cloud updates a floor's record in place (same id, new time) when its
    # zones or rooms change, so cached copies are keyed by upload time too.
    return os.path.join(STORE, f"{map_id}_{stamp}_{key}.bin" if stamp else f"{map_id}_{key}.bin")


_download_locks: dict = {}
_download_locks_guard = __import__("threading").Lock()


def download_map(map_id, stamp=None):
    """Return {'app_map': bytes|None, 'robot_map': bytes|None} for a record id.
    Downloads of one record run one at a time, so an older one can't remove the
    files of a newer one that finished first."""
    with _download_locks_guard:
        lock = _download_locks.setdefault(str(map_id), __import__("threading").Lock())
    with lock:
        return _download_map(map_id, stamp)


def _download_map(map_id, stamp=None):
    c, did = _cloud()
    r = c.get(f"/v1.0/users/sweepers/file/{did}/download?id={map_id}")
    if not r.get("success"):
        raise RuntimeError(f"download failed: {r.get('code')} {r.get('msg')}")
    res = r.get("result") or {}
    os.makedirs(STORE, exist_ok=True)
    out = {}
    for key in ("app_map", "robot_map"):
        url = res.get(key)
        if not url:
            out[key] = None
            continue
        blob = requests.get(url, timeout=30).content   # pre-signed, no auth
        with open(_store_path(map_id, key, stamp), "wb") as f:
            f.write(blob)
        out[key] = blob
    if stamp:   # drop older copies of this record (never newer ones)
        for name in os.listdir(STORE):
            parts = name.split("_")
            if (name.startswith(f"{map_id}_") and len(parts) > 2 and parts[1].isdigit()
                    and int(parts[1]) < int(stamp)):
                try:
                    os.remove(os.path.join(STORE, name))
                except OSError:
                    pass
    return out


def latest_route():
    """Decode the route (cleaning path) from the newest cleaning record.

    Cleaning records (fileType=pic) return ONE file containing layout+route
    concatenated. The split point is encoded in the record's `extend` string:

        1784960654_20260725_145407_012_012_05172_02307_00001
                                          ^^^^^ ^^^^^
                                    layout_size  route_size

    Returns {"points": [[px,py],…], "last": [px,py], "count": n} in PIXEL space,
    or {"error": …}. Verified: the final point lands on the charger position
    from the layout header, which validates the transform.
    """
    import requests
    try:
        recs = list_maps(file_type="pic", page_size=5)
    except Exception as e:
        return {"error": f"list failed: {e}"}
    if not recs:
        return {"error": "no cleaning records"}
    rec = max(recs, key=lambda r: r.get("time", 0))
    parts = str(rec.get("extend", "")).split("_")
    if len(parts) < 7:
        return {"error": f"unexpected extend format: {rec.get('extend')}"}
    try:
        layout_size, route_size = int(parts[5]), int(parts[6])
    except ValueError:
        return {"error": f"bad sizes in extend: {rec.get('extend')}"}
    if route_size <= 0:
        return {"error": "record has no route"}

    c, did = _cloud()
    dl = c.get(f"/v1.0/users/sweepers/file/{did}/download?id={rec['id']}")
    if not dl.get("success"):
        return {"error": f"download failed: {dl.get('msg')}"}
    url = (dl.get("result") or {}).get("app_map")
    if not url:
        return {"error": "record has no app_map"}
    blob = requests.get(url, timeout=30).content
    layout, route = blob[:layout_size], blob[layout_size:layout_size + route_size]
    hdr = parse_header(layout)
    # path points are already world/10; pixel = point + origin/10
    ox, oy = hdr["origin_x"] / 10.0, hdr["origin_y"] / 10.0
    try:
        from tuya_vacuum.map.path import Path as TPath
        pts = [[round(p["x"] + ox, 1), round(p["y"] + oy, 1)]
               for p in getattr(TPath(route), "_path_data", [])]
    except Exception as e:
        return {"error": f"route parse failed: {type(e).__name__}: {e}"}
    if not pts:
        return {"error": "route decoded to zero points"}
    return {"points": pts, "last": pts[-1], "count": len(pts), "map_id": hdr["map_id"],
            "record_id": rec["id"], "at": rec.get("time")}


def parse_header(b):
    g = lambda i: (b[i] << 8) | b[i + 1]
    return {
        "version": b[0], "map_id": g(1), "type": b[3],
        "width": g(4), "height": g(6),
        "origin_x": g(8), "origin_y": g(10),
        "resolution_cm": g(12),
        "pile_x": g(14), "pile_y": g(16),
        "total_count": (b[18] << 24) | (b[19] << 16) | (b[20] << 8) | b[21],
        "compressed_length": g(22),
    }


def split_robot_map(b):
    """(layout, overlay_trailer). The XU2000 appends its virtual walls and no-go
    zones after the LZ4 block; tuya_vacuum reads to the end of the buffer, so
    the layout must be cut at header + compressed_length before parsing."""
    end = 24 + parse_header(b)["compressed_length"]
    return b[:end], b[end:]


def cmd_to_px(hdr, x, y):
    """Command coordinate -> map pixel (docs/COMMAND_PROTOCOL.md)."""
    return [round((x + hdr["origin_x"]) / 10.0, 1), round((hdr["origin_y"] - y) / 10.0, 1)]


def px_to_cmd(hdr, px, py):
    return [int(round(px * 10 - hdr["origin_x"])), int(round(hdr["origin_y"] - py * 10))]


def with_px(ov, hdr):
    """frames.overlays() result -> the vector map's no_go_zones / virtual_walls."""
    zones = [{"mode": z["mode"], "cmd": z["cmd"], "px": [cmd_to_px(hdr, *p) for p in z["cmd"]]}
             for z in ov.get("zones") or []]
    walls = [{"cmd": w["cmd"][0] + w["cmd"][1],
              "px": cmd_to_px(hdr, *w["cmd"][0]) + cmd_to_px(hdr, *w["cmd"][1])}
             for w in ov.get("walls") or []]
    return {"no_go_zones": zones, "virtual_walls": walls}


def parse_overlays(trailer, hdr):
    """Decode the 0xAA command frames stored after the map body (frames.py):
    virtual walls (0x49) and no-go zones (0x39, mode 0 no-go / 2 no-mop), with
    pixel copies for drawing."""
    import frames
    out = with_px(frames.overlays(trailer), hdr)
    out["unknown_cmds"] = [c for c, _ in frames.parse(trailer)
                           if c not in (frames.ZONES_GET, frames.WALLS_GET)]
    return out


def same_overlays(stored, live):
    """stored has the same zones and walls as live (comparing only what live reports)."""
    def zones(ov):
        return sorted((z["mode"], tuple(map(tuple, z["cmd"]))) for z in ov.get("zones") or [])

    def walls(ov):
        return sorted(tuple(map(tuple, w["cmd"])) for w in ov.get("walls") or [])
    return ((live.get("zones") is None or zones(stored) == zones(live))
            and (live.get("walls") is None or walls(stored) == walls(live)))


def overlay_key(ov):
    """A string that is equal for equal zones and walls, whatever their order
    (None = not reported)."""
    zones = None if ov.get("zones") is None else sorted(
        (z["mode"], tuple(map(tuple, z["cmd"]))) for z in ov["zones"])
    walls = None if ov.get("walls") is None else sorted(tuple(map(tuple, w["cmd"])) for w in ov["walls"])
    return json.dumps([zones, walls])


# ---- floors -----------------------------------------------------------------
# Multi-floor robots keep one stored map per floor. The cloud keeps older uploads
# of the same floor too (e.g. renamed ones), all sharing the robot's file slot in
# `extend` (/tmp/mm_map_<slot>_1.bin) — the newest upload per slot wins.
FLOOR_FILE = os.path.join(ROOT, "maps", "floor.json")
_floor_cache = {"ts": 0.0, "data": None, "hidden": [], "gen": 0}


def invalidate_floors():
    _floor_cache.update(ts=0.0, gen=_floor_cache["gen"] + 1)


def floors(max_age=600):
    """Cached: every map view needs this, and the Tuya IoT API quota is small.
    One entry per floor: {id, name, time, cloud_name, slot, records}. `records` are
    all cloud records of the floor (newest first), `slot` is the file slot they
    share; `name` is the cloud's name unless a local one replaces it
    (floor_overrides). Hidden floors are left out (see hidden_floors)."""
    return _floor_lists(max_age)[0]


def hidden_floors():
    """Floors left out of floors() by delete_floor's local fallback."""
    return _floor_lists()[1]


def _floor_lists(max_age=600):
    """(shown, hidden) floors, from the cache or the cloud's list."""
    if _floor_cache["data"] is not None and time.time() - _floor_cache["ts"] < max_age:
        return _floor_cache["data"], _floor_cache["hidden"]
    import floor_overrides
    gen = _floor_cache["gen"]
    by_slot = {}
    for m in list_maps():
        by_slot.setdefault(m.get("extend") or str(m["id"]), []).append(m)
    local_names, hidden = floor_overrides.names(), floor_overrides.hidden_ids()
    shown, gone = [], []
    for slot, recs in by_slot.items():
        recs = sorted(recs, key=lambda r: r.get("time", 0), reverse=True)
        local = next((local_names[r["id"]] for r in recs if r["id"] in local_names), None)
        floor = {"id": recs[0]["id"], "name": local or recs[0].get("file_name") or str(recs[0]["id"]),
                 "time": recs[0].get("time"), "cloud_name": recs[0].get("file_name") or "", "slot": slot,
                 "records": [{"id": r["id"], "time": r.get("time")} for r in recs]}
        (gone if any(r["id"] in hidden for r in recs) else shown).append(floor)
    shown.sort(key=lambda f: f["name"])
    gone.sort(key=lambda f: f["name"])
    if gen == _floor_cache["gen"]:   # not when the list was invalidated while it was being read
        _floor_cache.update(ts=time.time(), data=shown, hidden=gone)
    return shown, gone


FLOOR_NAME_MAX = 30
_FLOOR_NAME = re.compile(r"[\w .,'()\-]+")


def clean_floor_name(name):
    """A map name the cloud and the Home Assistant select can carry; ValueError says why not."""
    if not isinstance(name, str):
        raise ValueError("the name must be text")
    name = " ".join(name.split())
    if not name or len(name) > FLOOR_NAME_MAX:
        raise ValueError(f"a map name has 1 to {FLOOR_NAME_MAX} characters")
    if not _FLOOR_NAME.fullmatch(name):
        raise ValueError("use letters, digits, spaces and . , ' ( ) - in a map name")
    return name


def _floor_by_id(map_id, hidden=False):
    invalidate_floors()
    for f in (hidden_floors() if hidden else floors()):
        if f["id"] == map_id:
            return f
    raise KeyError(map_id)


def _floor_by_slot(slot):
    """The floor of a file slot, after the cloud list changed (an id can change when a floor is renamed)."""
    invalidate_floors()
    return next((f for f in floors() + hidden_floors() if f["slot"] == slot), None)


def _cloud_ok(r):
    if not r.get("success"):
        raise RuntimeError(f"{r.get('code')} {r.get('msg')}")
    if r.get("result") is False:
        raise RuntimeError("the cloud answered false")


def rename_floor(map_id, name):
    """Rename a map in the cloud (what the Smart Life app shows too). The change
    is read back from the cloud's list; where the cloud refuses or does not apply
    it, the name is kept locally instead. A name another map has is refused.
    -> {"ok", "name", "local", "cloud_error"?}"""
    import floor_overrides
    name = clean_floor_name(name)
    floor = _floor_by_id(map_id)
    taken = {f["name"].casefold() for f in floors() + hidden_floors() if f["slot"] != floor["slot"]}
    if name.casefold() in taken:
        raise ValueError("another map already has that name")
    c, did = _cloud()
    try:
        _cloud_ok(c.request("POST", f"/v1.0/users/sweepers/file/{did}/file-name",
                            {"id": floor["id"], "fileName": name}))
        now = _floor_by_slot(floor["slot"])
        if not now or now["cloud_name"] != name:
            raise RuntimeError("the cloud still lists the old name")
        for rec in floor["records"] + now["records"]:
            floor_overrides.clear_name(rec["id"])
        invalidate_floors()
        return {"ok": True, "name": name, "local": False}
    except Exception as e:
        cloud_error = str(e)
    floor_overrides.set_name(floor["id"], name)
    invalidate_floors()
    return {"ok": True, "name": name, "local": True, "cloud_error": cloud_error}


def backup_floor(floor):
    """Save the map files of every record of a floor under maps/deleted/ before the
    cloud copies go. Raises, without the pre-signed link in the message, when a file
    that exists in the cloud cannot be saved in full: nothing is deleted then.
    A record the cloud holds no file for has nothing to lose. -> (folder, files saved)"""
    c, did = _cloud()
    folder = os.path.join(ROOT, "maps", "deleted", f"{int(time.time())}_{floor['id']}")
    os.makedirs(folder, exist_ok=True)
    saved = 0
    for rec in floor["records"]:
        r = c.get(f"/v1.0/users/sweepers/file/{did}/download?id={rec['id']}")
        if not r.get("success"):
            raise RuntimeError(f"backup failed: record {rec['id']}: {r.get('code')} {r.get('msg')}")
        for key in ("app_map", "robot_map"):
            url = (r.get("result") or {}).get(key)
            if not url:
                continue
            try:
                resp = requests.get(url, timeout=30)   # pre-signed, no auth
                resp.raise_for_status()
                blob = resp.content
            except requests.RequestException as e:
                raise RuntimeError(f"backup failed: record {rec['id']} {key} could not be downloaded "
                                   f"({type(e).__name__})") from None
            if not blob:
                raise RuntimeError(f"backup failed: record {rec['id']} {key} came back empty")
            with open(os.path.join(folder, f"{rec['id']}_{rec['time']}_{key}.bin"), "wb") as f:
                f.write(blob)
            saved += 1
    with open(os.path.join(folder, "floor.json"), "w") as f:
        json.dump({**{k: floor[k] for k in ("id", "name", "cloud_name", "time", "records")}, "files": saved}, f)
    return folder, saved


def delete_floor(map_id, guard=None):
    """Delete a floor's map records in the cloud, after saving a backup. `guard` is
    a context manager entered just before the cloud call and held through it (the
    server uses it to keep the robot from starting a job in between); what it raises
    aborts the delete. The cloud list is read again to confirm; where the cloud
    refuses or still lists the map, the floor is hidden locally instead. The robot
    keeps its own copy of the map: it can come back in the cloud list after the
    robot's next upload. -> {"ok", "local", "backup", "files", "cloud_error"?}"""
    import contextlib
    import floor_overrides
    floor = _floor_by_id(map_id)
    ids = [r["id"] for r in floor["records"]]
    folder, files = backup_floor(floor)
    backup = os.path.relpath(folder, ROOT)
    c, did = _cloud()
    with guard or contextlib.nullcontext():
        try:
            _cloud_ok(c.request("DELETE", f"/v1.0/users/sweepers/file/{did}/clean-history",
                                {"fileIds": ",".join(str(i) for i in ids)}))
            invalidate_floors()
            left = {r["id"] for f in floors() + hidden_floors() for r in f["records"]}
            if left & set(ids):
                raise RuntimeError("the cloud still lists the map")
            floor_overrides.forget(ids)
            return {"ok": True, "local": False, "backup": backup, "files": files}
        except Exception as e:
            cloud_error = str(e)
    floor_overrides.hide(floor["id"])
    invalidate_floors()
    return {"ok": True, "local": True, "backup": backup, "files": files, "cloud_error": cloud_error}


def restore_floor(map_id):
    """Show a floor that delete_floor only hid locally."""
    import floor_overrides
    floor = _floor_by_id(map_id, hidden=True)
    for r in floor["records"]:
        floor_overrides.unhide(r["id"])
    invalidate_floors()


def selected_floor():
    try:
        with open(FLOOR_FILE) as f:
            return json.load(f).get("id")
    except Exception:
        return None


def select_floor(map_id):
    os.makedirs(os.path.dirname(FLOOR_FILE), exist_ok=True)
    with open(FLOOR_FILE, "w") as f:
        json.dump({"id": int(map_id)}, f)


def current_floor_id():
    """The floor the map views show: the selected one, else the newest upload."""
    sel = selected_floor()
    fl = floors()
    if any(f["id"] == sel for f in fl):
        return sel
    return max(fl, key=lambda f: f.get("time") or 0)["id"] if fl else None


def current_map_bytes():
    """robot_map bytes of the selected floor (newest upload if none chosen),
    downloading it if it isn't cached yet. Returns (bytes, floor) or (None, None)."""
    fl = floors()
    if not fl:
        return None, None
    sel = selected_floor()
    floor = next((f for f in fl if f["id"] == sel), None) \
        or max(fl, key=lambda f: f.get("time") or 0)
    return floor_map_bytes(floor), floor


def floor_map_bytes(floor):
    """robot_map bytes of one floor, downloading it when this upload isn't cached."""
    path = _store_path(floor["id"], "robot_map", floor.get("time"))
    if not os.path.exists(path):
        download_map(floor["id"], floor.get("time"))
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _map_links(floor):
    """{"robot_map", "app_map"} links (valid about an hour, no login needed) to the two files
    of a floor's newest upload; app_map is left out when the cloud has none. The links are
    secrets: never log or return them."""
    c, did = _cloud()
    r = c.get(f"/v1.0/users/sweepers/file/{did}/download?id={floor['id']}")
    if not r.get("success"):
        raise RuntimeError(f"the cloud gave no link for this map: {r.get('code')} {r.get('msg')}")
    links = {k: u for k, u in (r.get("result") or {}).items()
             if k in ("robot_map", "app_map") and isinstance(u, str) and u.startswith("https://") and u.isascii()}
    if "robot_map" not in links:
        raise RuntimeError("the cloud holds no robot file for this map")
    return links


def robot_map_number(floor):
    """The number the robot itself gave this map: it is in the name of the file slot
    (/tmp/mm_map_<number>_1.bin) and in the header of the map file."""
    m = re.search(r"mm_map_(\d+)_", str(floor.get("slot") or ""))
    if m:
        return int(m.group(1))
    b = floor_map_bytes(floor)
    if not b or len(b) < 24:
        raise ValueError("the map file of this floor is not available")
    return parse_header(b)["map_id"]


def use_map_tries(floor, every=False):
    """What to send to make the robot load this floor's map, the most likely first, as
    [{"id", "url", "flag", "what"}]; `what` is for the log and has no link in it.

    Tuya's own panel sends a `mapId` that is not the `id` of the cloud record (it uses that
    one to delete a map), so the robot's own number goes first. Sending the record id with
    robot_map and without the flag is left out: an XU2000 answered "done" to it and still
    had no map. `every` adds the guesses that are only fit for a robot without any map,
    where a wrong file can't damage one."""
    links = _map_links(floor)
    number, record = robot_map_number(floor), floor["id"]
    order = [(number, "robot_map", False), (number, "robot_map", True)]
    if every:
        order += [(number, "app_map", False), (number, "app_map", True), (record, "robot_map", True),
                  (record, "app_map", False), (record, "app_map", True)]
    return [{"id": i, "url": links[f], "flag": flag, "what": f"id {i}, {f}{', flag' if flag else ''}"}
            for i, f, flag in order if f in links]


def floor_overlays(floor):
    """The zones and walls stored with a floor's map (frames.overlays shape); a map
    without any gives empty lists. ValueError when there is no readable map file."""
    import frames
    b = floor_map_bytes(floor)
    if not b or len(b) < 24:
        raise ValueError("the map file of this floor is not available")
    ov = frames.overlays(split_robot_map(b)[1])
    return {k: ov.get(k) or [] for k in ("zones", "walls")}


PIN_FILE = os.path.join(ROOT, "maps", "active_pin.json")
EMPTY_PIN_S = 1800   # a note made while no zone or wall was left says little about the floor: short-lived


def pin_active_floor(floor_id, overlays):
    """Remember that the robot, with these zones and walls, is on this floor.

    After an edit the robot reports zones that no stored map has yet: the cloud
    keeps the old ones until the robot uploads its map again, usually after its
    next run. Without this note the floor could not be recognised until then and
    editing would stop right after a save."""
    os.makedirs(os.path.dirname(PIN_FILE), exist_ok=True)
    tmp = PIN_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"floor": floor_id, "key": overlay_key(overlays), "ts": time.time()}, f)
    os.replace(tmp, PIN_FILE)


def _pinned_floor(live):
    """The floor of pin_active_floor, while the robot still reports what it had
    then (and, when that was nothing, only for a while)."""
    try:
        with open(PIN_FILE) as f:
            pin = json.load(f)
    except Exception:
        return None
    if not isinstance(pin, dict) or pin.get("key") != overlay_key(live):
        return None
    if not (live.get("zones") or live.get("walls")) and time.time() - pin.get("ts", 0) > EMPTY_PIN_S:
        return None
    return next((f for f in floors() if f["id"] == pin.get("floor")), None)


def active_floor(live):
    """The floor the robot is on: the one it was last edited on while the robot
    still reports what it had then (the cloud's stored map lags behind an edit);
    else the floor whose stored zones and walls match what the robot reports live
    (frames.overlays() of DP 15); else None (no unambiguous match)."""
    import frames
    if not live or (live.get("zones") is None and live.get("walls") is None):
        return None
    pinned = _pinned_floor(live)
    if pinned:
        return pinned
    hits = []
    for fl in floors():
        b = floor_map_bytes(fl)
        if b and same_overlays(frames.overlays(split_robot_map(b)[1]), live):
            hits.append(fl)
    if len(hits) == 1:
        return hits[0]
    # Several floors look the same (e.g. none has zones or walls): prefer the
    # floor that is shown, otherwise it can't be told which one the robot is on.
    sel = current_floor_id() if hits else None
    return next((f for f in hits if f["id"] == sel), None)


def render_latest(save_png=True):
    """Grab the selected floor's stored map, decode it, write web/static/map.png."""
    rb, floor = current_map_bytes()
    if not floor:
        return {"ok": False, "error": "no stored maps"}
    if not rb:
        return {"ok": False, "error": "record has no robot_map"}

    hdr = parse_header(rb)
    meta = {
        "ok": True, "map_id": floor["id"], "floor": floor["name"],
        "saved_at": floor.get("time"), "floors": floors(),
        "width": hdr["width"], "height": hdr["height"],
        "resolution_mm": hdr["resolution_cm"] * 10,
        "size_m": [round(hdr["width"] * hdr["resolution_cm"] / 100, 2),
                   round(hdr["height"] * hdr["resolution_cm"] / 100, 2)],
        "origin": [hdr["origin_x"], hdr["origin_y"]],
        "charger": [hdr["pile_x"], hdr["pile_y"]],
    }

    try:
        from tuya_vacuum.map.layout import Layout
        lay = Layout(split_robot_map(rb)[0])
        meta["rooms"] = [{"id": r.id, "name": getattr(r, "name", "")} for r in lay.rooms]
        if save_png:
            os.makedirs(STATIC, exist_ok=True)
            img = lay.to_image()
            img.save(os.path.join(STATIC, "map.png"))
            arc = os.path.join(ROOT, "maps", "archive")
            os.makedirs(arc, exist_ok=True)
            img.save(os.path.join(arc, f"map_{int(time.time())}.png"))
            meta["png"] = "/api/map"
    except Exception as e:
        meta["render_error"] = f"{type(e).__name__}: {e}"
    return meta


if __name__ == "__main__":
    print(json.dumps(render_latest(), indent=2))
