"""Local HTTP API + static host for the HomeRun control UI.

Endpoints:
  GET  /api/state          -> current semantic state (json)
  GET  /api/capabilities   -> what this model supports (fan/water levels, features)
  GET  /api/events         -> SSE stream, pushes state on change
  POST /api/command        -> {"action": "start|pause|stop|home|locate"}
  POST /api/fan            -> {"level": "..."}
  POST /api/water          -> {"level": "..."}
  POST /api/dp             -> {"dp": "3", "value": ...}   (raw escape hatch)
  GET  /api/map            -> latest map PNG (fetched via cloud, cached)
  GET  /api/map/meta       -> map metadata json
  GET  /                   -> built Svelte app (web/dist) if present, else status page

Runs the controller (real robot if robot_secrets.json has a local_key, else the
simulator) so the UI is fully exercised before the key exists.
"""
from __future__ import annotations
import os, sys, json, time, threading, queue
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "pylib"))

from flask import Flask, jsonify, request, Response, send_from_directory
from controller import make_controller

controller = make_controller()


def _cfg():
    for name in ("config.json", "robot_secrets.json"):
        try:
            with open(os.path.join(ROOT, name)) as f:
                yield json.load(f)
        except Exception:
            yield {}


_config, _secrets = _cfg()

# Stuck watchdog (watchdog.py): frees the robot, learns no-go zones, notifies
from notifier import Notifier
from watchdog import Watchdog

watchdog = Watchdog(controller, Notifier(_config.get("notify_targets")),
                    _config.get("watchdog"), robot_name=_secrets.get("name") or "The robot")
if controller.source == "robot":
    watchdog.start()

# background poller pushes state to SSE subscribers
_subs: "list[queue.Queue]" = []
_subs_lock = threading.Lock()
_last_state = {}
# The robot accepts exactly ONE local connection at a time, so while we install a
# voice pack (which drives the same socket) we must stop the poller touching it.
_poll_paused = threading.Event()


def _poll_loop():
    global _last_state
    while True:
        if _poll_paused.is_set():
            time.sleep(0.5)
            continue
        try:
            controller.refresh()
        except Exception as e:
            pass
        st = controller.state()
        if st != _last_state:
            _last_state = st
            with _subs_lock:
                for q in list(_subs):
                    try: q.put_nowait(st)
                    except queue.Full: pass
        time.sleep(2.0)


threading.Thread(target=_poll_loop, daemon=True).start()

app = Flask(__name__, static_folder=None)
DIST = os.path.join(ROOT, "web", "dist")
STATIC = os.path.join(ROOT, "web", "static")


# Who may call /api (access.py): trusted networks or the API token; CORS only
# for configured origins.
from access import Access

access = Access(_config)


@app.before_request
def _check_access():
    if not request.path.startswith("/api/"):
        return None   # the web UI's files; its API calls are checked
    if request.method == "OPTIONS":
        return Response(status=204, headers=access.cors_headers(request))
    if not access.allowed(request):
        return jsonify({"ok": False, "error": "unauthorized: send the API token"}), 401
    return None


@app.after_request
def _cors(resp):
    for k, v in access.cors_headers(request).items():
        resp.headers[k] = v
    return resp


@app.get("/api/state")
def api_state():
    return jsonify(controller.state())


@app.get("/api/diagnostics")
def api_diagnostics():
    try:
        d = controller.diagnostics()
        if "device_timer" in d.get("capabilities", {}).get("features", []):
            d["schedules"] = _public_schedules()
        try:   # cached cloud listing; lets the HA floor select follow changes
            from stored_map import floors, current_floor_id
            d["floors"] = {"floors": floors(), "selected": current_floor_id()}
        except Exception:
            pass
        return jsonify(d)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ---- cleaning schedules (DP 32, schedule.py) -----------------------------------
def _public_schedules():
    """The schedules without the robot's raw room/settings bytes."""
    import schedule
    out = []
    for i, s in enumerate(controller.schedules().get("schedules") or []):
        out.append({"index": i, "enabled": s["enabled"], "days": s["days"], "time": s["time"],
                    "whole_floor": s["whole_floor"], "other_map": s["status"] == 2,
                    "rooms": [r["id"] for r in s.get("rooms", [])],
                    **{f: s.get(f) for f in schedule.SETTING_FIELDS}})
    return out


def _change_schedules(change):
    """Apply change(list) to the robot's current schedules and write them back."""
    import copy
    cur = copy.deepcopy(controller.schedules(max_age=120).get("schedules") or [])
    new = change(cur)
    if not controller.set_schedules(new):
        return jsonify({"ok": False, "error": "the robot did not confirm the schedules"}), 502
    return jsonify({"ok": True, "schedules": _public_schedules()})


def _edit_fields(s, b):
    import schedule
    if "enabled" in b:
        s["enabled"] = bool(b["enabled"])
    if "days" in b:
        days = b["days"].split(",") if isinstance(b["days"], str) else b["days"]
        schedule.list_to_days([d for d in days if str(d).strip()])   # validates
        s["days"] = [str(d).strip()[:3].lower() for d in days if str(d).strip()]
    if "time" in b:
        hh, mm = (int(x) for x in str(b["time"]).split(":")[:2])
        if not (0 <= hh < 24 and 0 <= mm < 60):
            raise ValueError(f"bad time {b['time']}")
        s["time"] = f"{hh:02d}:{mm:02d}"
    # cleaning settings: mode, repeat (1/2/5), suction, water
    schedule.apply_settings(s, {f: b[f] for f in schedule.SETTING_FIELDS if f in b})
    return s


@app.get("/api/schedules")
def api_schedules():
    d = controller.schedules()
    return jsonify({"ok": True, "max": d.get("max"), "schedules": _public_schedules()})


@app.post("/api/schedules/<int:index>")
def api_schedule_edit(index):
    """body: any of {"enabled": bool, "days": ["mon", ...] | "mon,wed", "time": "HH:MM",
    "mode": both_work|only_sweep|only_mop|intensive|quiet, "repeat": 1|2|5,
    "suction": closed|gentle|normal|strong|max, "water": closed|low|middle|high}"""
    b = request.json or {}

    def change(cur):
        if not 0 <= index < len(cur):
            raise IndexError(f"no schedule {index}")
        _edit_fields(cur[index], b)
        return cur
    try:
        return _change_schedules(change)
    except (IndexError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/schedules/add")
def api_schedule_add():
    """body: {"days": [...], "time": "HH:MM", "enabled": true, + the settings of
    POST /api/schedules/<index>} - cleans the whole floor the robot is on, like a
    schedule made in the app; settings default to the app's (vacuum, strong, 1x)."""
    import schedule
    b = request.json or {}

    def change(cur):
        s = _edit_fields({"enabled": True, "days": [], "time": "09:00", "whole_floor": True,
                          "settings": schedule.DEFAULT_SETTINGS.hex()}, b)
        return cur + [s]
    try:
        return _change_schedules(change)
    except (IndexError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.delete("/api/schedules/<int:index>")
@app.post("/api/schedules/<int:index>/delete")   # for clients limited to GET/POST
def api_schedule_delete(index):
    def change(cur):
        if not 0 <= index < len(cur):
            raise IndexError(f"no schedule {index}")
        return cur[:index] + cur[index + 1:]
    try:
        return _change_schedules(change)
    except (IndexError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/capabilities")
def api_capabilities():
    return jsonify(controller.capabilities())


@app.get("/api/events")
def api_events():
    q = queue.Queue(maxsize=10)
    with _subs_lock:
        _subs.append(q)
    def gen():
        try:
            yield f"data: {json.dumps(controller.state())}\n\n"
            while True:
                try:
                    st = q.get(timeout=15)
                    yield f"data: {json.dumps(st)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            with _subs_lock:
                if q in _subs: _subs.remove(q)
    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/command")
def api_command():
    action = (request.json or {}).get("action")
    fn = {"start": controller.start, "pause": controller.pause, "stop": controller.stop,
          "home": controller.home, "locate": controller.locate}.get(action)
    if not fn:
        return jsonify({"ok": False, "error": f"unknown action {action}"}), 400
    fn()
    return jsonify({"ok": True, "action": action})


@app.post("/api/fan")
def api_fan():
    controller.set_fan((request.json or {}).get("level"))
    return jsonify({"ok": True})


@app.post("/api/water")
def api_water():
    controller.set_water((request.json or {}).get("level"))
    return jsonify({"ok": True})


@app.post("/api/mapping")
def api_mapping():
    """Start a fresh mapping run (DP 104 create_map)."""
    controller.start_mapping()
    return jsonify({"ok": True})


@app.post("/api/drive")
def api_drive():
    """Manual drive — lets you walk it home instead of carrying it."""
    try:
        controller.drive((request.json or {}).get("direction"))
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/toggle")
def api_toggle():
    b = request.json or {}
    try:
        controller.set_toggle(b.get("name"), b.get("on"))
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/volume")
def api_volume():
    controller.set_volume((request.json or {}).get("level", 100))
    return jsonify({"ok": True})


@app.post("/api/reset-consumable")
def api_reset_consumable():
    try:
        controller.reset_consumable((request.json or {}).get("which"))
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/goto")
def api_goto():
    b = request.json or {}
    try:
        frame = controller.goto(int(b["x"]), int(b["y"]))
        return jsonify({"ok": True, "frame": frame})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/language")
def api_language():
    lang = (request.json or {}).get("language")
    dp = None
    try:
        from controller import _schema_dp
        dp = _schema_dp("language")
    except Exception:
        pass
    if not dp or not lang:
        return jsonify({"ok": False, "error": "language dp or value missing"}), 400
    controller.set_dp(dp, lang)
    return jsonify({"ok": True, "language": lang})


@app.post("/api/empty")
def api_empty():
    """dust_collection_switch — tell the base to empty the bin."""
    try:
        controller.empty_bin()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/dp")
def api_dp():
    b = request.json or {}
    controller.set_dp(b.get("dp"), b.get("value"))
    return jsonify({"ok": True})


_map_cache = {"ts": 0, "meta": {}}


def _refresh_map(force=False):
    if not force and time.time() - _map_cache["ts"] < 60:
        return _map_cache["meta"]
    try:
        from stored_map import render_latest
        r = render_latest()
        _map_cache.update(ts=time.time(), meta=r)
    except Exception as e:
        _map_cache.update(ts=time.time(), meta={"ok": False, "error": str(e)})
    return _map_cache["meta"]


@app.get("/api/map")
def api_map():
    # Modern vector render (colour-filled rooms, walls, robot, dock) — the same
    # look as the web UI, so the Home Assistant camera isn't a grey bitmap.
    try:
        import map_render
        data = map_render.render_png(force=request.args.get("force") == "1")
    except Exception as e:
        data = None
    if data:
        return Response(data, mimetype="image/png",
                        headers={"Cache-Control": "no-store"})
    return jsonify({"ok": False, "error": "no map yet — needs cloud link + a laser scan"}), 404


@app.get("/api/map/meta")
def api_map_meta():
    return jsonify(_refresh_map(force=request.args.get("force") == "1"))


_vec_cache = {"ts": 0, "data": None}
_route_cache = {"ts": 0, "data": None}


@app.get("/api/map/vector")
def api_map_vector():
    """Vector map: per-room outlines, labels, areas, settings, walls, charger."""
    force = request.args.get("force") == "1"
    from stored_map import current_floor_id
    want = current_floor_id()
    cached = _vec_cache["data"]
    if (not force and cached and cached.get("floor_id") == want
            and time.time() - _vec_cache["ts"] < 120):
        data = cached
    else:
        try:
            from map_vector import build
            from stored_map import current_map_bytes
            rb, floor = current_map_bytes()
            if not rb:
                return jsonify({"ok": False, "error": "no stored map yet"}), 404
            import room_overrides
            data = build(rb, splits=room_overrides.get_splits())
            data["floor"] = floor["name"]
            data["floor_id"] = floor["id"]
            # a floor switch during the build: don't cache the old floor's map
            if current_floor_id() == floor["id"]:
                _vec_cache.update(ts=time.time(), data=data)
        except Exception as e:
            return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500
    out = dict(data)
    # Route replay: the live position is only available over Tuya P2P (there is
    # no local listener — the robot has exactly one open port), so we show the
    # last completed run's route and final position instead of a fake live dot.
    try:
        if not _route_cache["data"] or time.time() - _route_cache["ts"] > 120:
            from stored_map import latest_route
            _route_cache.update(ts=time.time(), data=latest_route())
        r = _route_cache["data"] or {}
        # the last run may have been on another floor
        if r.get("points") and r.get("map_id", out.get("map_id")) == out.get("map_id"):
            out["path"] = r["points"]
            out["robot_px"] = r["last"]
            out["route_info"] = {"points": r.get("count"), "at": r.get("at"),
                                 "live": False}
        elif r.get("error"):
            out["route_error"] = r["error"]
    except Exception as e:
        out["route_error"] = str(e)
    # overlay the user's local renames + merges (the robot won't do these itself)
    try:
        import room_overrides
        out["rooms"] = room_overrides.apply(list(out.get("rooms", [])))
    except Exception:
        pass
    # On the floor the robot is on, its live zones/walls are fresher than the
    # stored map, which the cloud only updates after the robot uploads it.
    try:
        act = _active_floor()
        out["active"] = bool(act and act["id"] == out.get("floor_id"))
        if out["active"]:
            from stored_map import with_px
            hdr = {"origin_x": out["origin"][0], "origin_y": out["origin"][1]}
            live = controller.live_overlays()
            fresh = with_px(live, hdr)
            if live.get("zones") is not None:
                out["no_go_zones"] = fresh["no_go_zones"]
            if live.get("walls") is not None:
                out["virtual_walls"] = fresh["virtual_walls"]
    except Exception as e:
        out["active_error"] = str(e)
    snap = watchdog.snapshot(out.get("floor_id"))
    out["stuck"] = [{"px": i["px"], "exact": i.get("exact"), "ts": i["ts"], "recovered": i["recovered"]}
                    for i in snap["incidents"] if i.get("px")]
    out["suggested_zones"] = [s for s in snap["suggestions"] if s["status"] == "suggested"]
    return jsonify(out)


_active_cache = {"ts": 0.0, "key": None, "floor": None}


def _active_floor():
    """The floor the robot is on (its live zones/walls match that stored map)."""
    try:
        controller.refresh_overlays()
    except Exception:
        pass
    if controller.has_no_map():   # e.g. after a factory reset: no zones is not "a floor without zones"
        return None
    live = controller.live_overlays()
    from stored_map import overlay_key
    key = overlay_key(live)
    if key != _active_cache["key"] or time.time() - _active_cache["ts"] > 600:
        from stored_map import active_floor
        _active_cache.update(ts=time.time(), key=key, floor=active_floor(live))
    return _active_cache["floor"]


OVERLAY_SETTLE_S = 1.5   # the robot's answer to a zones/walls query reaches us within a second or two


def _fresh_active_floor():
    """The floor the robot is on, not from the caches: asks the robot for its zones
    and walls first. For what cannot be taken back (zones on the wrong map, a delete)."""
    try:
        controller.query_overlays()
        time.sleep(OVERLAY_SETTLE_S)
    except Exception:
        pass
    _active_cache.update(key=None)
    return _active_floor()


@app.get("/api/floors")
def api_floors():
    """Stored maps, one per floor, and which one the map views show. `hidden` lists
    floors that could only be hidden here (see /api/floors/delete)."""
    try:
        from stored_map import floors, hidden_floors, selected_floor
        fl = floors()
        sel = selected_floor()
        if sel not in {f["id"] for f in fl}:
            sel = max(fl, key=lambda f: f.get("time") or 0)["id"] if fl else None
        act = _active_floor()
        return jsonify({"ok": True, "floors": fl, "selected": sel, "active": act["id"] if act else None,
                        "hidden": [{"id": f["id"], "name": f["name"]} for f in hidden_floors()]})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def _forget_map_views():
    """Drop what was built from the old floor list."""
    from stored_map import invalidate_floors
    invalidate_floors()
    _vec_cache.update(ts=0, data=None)
    _map_cache.update(ts=0)
    _active_cache.update(key=None)
    import map_render
    map_render._cache.update(ts=0.0, png=None)


@app.post("/api/floors/select")
def api_floors_select():
    """Choose which floor's map to show. Only changes our view, not the robot."""
    try:
        from stored_map import select_floor
        select_floor((request.json or {})["id"])
        _forget_map_views()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


ACTIVE_STATES = ("cleaning", "returning", "paused")


class RobotBusy(Exception):
    """The robot runs a job: nothing that changes its maps or zones now."""


def _json_object():
    """The request's JSON body when it is an object, else {}."""
    b = request.get_json(silent=True)
    return b if isinstance(b, dict) else {}


def _idle_robot():
    """Context manager for a change that must not meet a starting job: holds the
    job lock, and raises RobotBusy when a job runs."""
    import contextlib

    @contextlib.contextmanager
    def guard():
        with controller.job_lock:
            if controller.state()["state"] in ACTIVE_STATES:
                raise RobotBusy("the robot is busy; change maps while it is docked or idle")
            yield
    return guard()


def _offline_reply(consequence):
    """A 503 for a change that needs the robot, while the robot is not connected;
    None while it is. The reason is what the controller last saw (no keys in it)."""
    problem = controller.link_problem()
    if problem is None:
        return None
    return jsonify({"ok": False, "error": f"{problem}, so {consequence}"}), 503


@app.post("/api/floors/rename")
def api_floors_rename():
    """Rename a map: body {"id": record id, "name": "..."}. Done in the Tuya cloud (the Smart
    Life app shows it too); when the cloud refuses, kept in this app only ("local": true)."""
    b = _json_object()
    from stored_map import rename_floor
    try:
        res = rename_floor(b.get("id"), b.get("name"))
    except KeyError:
        return jsonify({"ok": False, "error": "unknown map"}), 404
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 502
    _forget_map_views()
    return jsonify(res)


@app.post("/api/floors/delete")
def api_floors_delete():
    """Delete a map: body {"id": record id, "confirm": true}. Its files are saved under
    maps/deleted/ first. Deleted in the Tuya cloud; when the cloud refuses, the map is
    only hidden in this app ("local": true). Refused for the map the robot is on, when
    the app cannot tell which map that is (also while the robot is not connected: 503),
    for the last map, and while a job runs."""
    b = _json_object()
    if b.get("confirm") is not True:
        return jsonify({"ok": False, "error": "confirm the delete"}), 400
    from stored_map import delete_floor, floors, invalidate_floors
    try:
        invalidate_floors()
        fl = floors()
        if all(f["id"] != b.get("id") for f in fl):
            return jsonify({"ok": False, "error": "unknown map"}), 404
        if len(fl) < 2:
            return jsonify({"ok": False, "error": "this is the only map"}), 409
        offline = _offline_reply("the app can't tell which map it is on and nothing was deleted")
        if offline:
            return offline
        # not from the caches: this is about to be irreversible
        act = _fresh_active_floor()
        if act is None:
            return jsonify({"ok": False, "error": "the app cannot tell which map the robot is on right now "
                            "(it is off, or several maps look alike); try again when it is docked"}), 409
        if act["id"] == b.get("id"):
            return jsonify({"ok": False, "error": "the robot is on this map; it can only be deleted while "
                            "the robot is on another floor"}), 409
        res = delete_floor(b["id"], guard=_idle_robot())
    except RobotBusy as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 502
    _forget_map_views()
    return jsonify(res)


@app.post("/api/floors/restore")
def api_floors_restore():
    """Show a map again that was only hidden here: body {"id": record id}."""
    from stored_map import restore_floor
    try:
        restore_floor(_json_object().get("id"))
    except KeyError:
        return jsonify({"ok": False, "error": "unknown map"}), 404
    _forget_map_views()
    return jsonify({"ok": True})


@app.post("/api/floors/use")
def api_floors_use():
    """Put a stored map on the robot: body {"id": record id, "confirm": true}. The robot
    downloads it from the Tuya cloud and it replaces the map the robot has loaded now, so
    it must be the map of the floor the robot stands on (the app can't check that). Zones
    and walls stored with the map are sent along when the robot doesn't have them after
    loading. Refused while a job runs; 503 while the robot is not connected. Only "ok" when
    the robot shows that it has the map: its answer alone proves nothing (controller.use_map).
    That can take two minutes on a robot without maps, where more ways are tried.
    -> {"ok", "zones": "loaded" (came with the map) | "sent" | "missing"}"""
    b = _json_object()
    if b.get("confirm") is not True:
        return jsonify({"ok": False, "error": "confirm that the robot may replace its map"}), 400
    from stored_map import (floors, floor_overlays, invalidate_floors, pin_active_floor, same_overlays,
                            use_map_tries)
    try:
        invalidate_floors()
        floor = next((f for f in floors() if f["id"] == b.get("id")), None)
    except Exception as e:
        return jsonify({"ok": False, "error": f"the list of maps is not available ({type(e).__name__})"}), 502
    if floor is None:
        return jsonify({"ok": False, "error": "unknown map"}), 404
    offline = _offline_reply("the map can't be sent")
    if offline:
        return offline
    try:
        wanted = floor_overlays(floor)
        tries = use_map_tries(floor, every=controller.has_no_map())
    except (RuntimeError, ValueError) as e:   # our own sentences, without the link
        return jsonify({"ok": False, "error": str(e)}), 502
    except Exception as e:
        return jsonify({"ok": False, "error": f"the map could not be read from the cloud ({type(e).__name__})"}), 502
    try:
        with _idle_robot():
            res = controller.use_map(tries, wanted)
            loaded, zones = res["ok"], "missing"
            if loaded or res["answer"]:
                controller.query_overlays()
                time.sleep(OVERLAY_SETTLE_S)
                live = controller.live_overlays()
                same = (live.get("zones") is not None and live.get("walls") is not None
                        and same_overlays(wanted, live))
                # a robot that was on this map already shows no change, but it has the map's zones
                loaded = loaded or (same and bool(wanted["zones"] or wanted["walls"])
                                    and controller.map_report()["maps"] != 0)
                if loaded and same:
                    zones = "loaded"
                elif loaded:
                    try:
                        sent = controller.set_overlays(zones=wanted["zones"], walls=wanted["walls"])
                        zones = "sent" if sent and all(sent.values()) else "missing"
                    except Exception as e:   # the map itself is on the robot: say so
                        print(f"[maps] zones not sent: {type(e).__name__}", flush=True)
            print(f"[maps] use map {floor['id']}: loaded={loaded} answer={res['answer']} proof={res['proof']} "
                  f"zones={zones}", flush=True)
            if loaded:   # remember it, also when maps look alike
                try:
                    pin_active_floor(floor["id"], controller.live_overlays())
                except OSError:
                    pass
    except RobotBusy as e:
        return jsonify({"ok": False, "error": str(e)}), 409
    except Exception as e:
        return jsonify({"ok": False, "error": f"the robot did not take the map ({type(e).__name__})"}), 502
    finally:
        _forget_map_views()
    if not loaded:
        if res["answer"] is None:
            why = "the robot did not answer"
        elif not res["answer"]:
            why = "the robot refused it"
        elif controller.has_no_map():
            why = "the robot said OK, but it still has no map"
        else:
            why = "the robot said OK, but it doesn't show that it loaded the map"
        return jsonify({"ok": False, "error": why}), 502
    return jsonify({"ok": True, "zones": zones})


MAX_ZONE_CORNERS = 12   # a round shape is drawn with 12; a rectangle has 4
MIN_WALL_PX = 2


def _crosses(p1, p2, p3, p4):
    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    return cross(p3, p4, p1) * cross(p3, p4, p2) < 0 and cross(p1, p2, p3) * cross(p1, p2, p4) < 0


def _self_intersecting(px):
    n = len(px)
    return any(_crosses(px[i], px[(i + 1) % n], px[j], px[(j + 1) % n])
               for i in range(n) for j in range(i + 2, n) if not (i == 0 and j == n - 1))


def _parse_overlays(b, hdr):
    """The zones and walls of a POST /api/overlays body, in command coordinates.
    ValueError says what is wrong. Only zones/walls that are present are returned."""
    import frames
    from stored_map import px_to_cmd
    lim_x, lim_y = hdr["width"] + 2, hdr["height"] + 2
    bad_form = ValueError("the zones or walls are not in the expected form")

    def num(v):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise bad_form
        return float(v)

    def point(x, y):
        if not (-2 <= x <= lim_x and -2 <= y <= lim_y):   # also false for NaN
            raise ValueError("a point lies outside the map")
        return px_to_cmd(hdr, x, y)

    def area(px):   # shoelace, in pixels squared
        n = len(px)
        return abs(sum(px[i][0] * px[(i + 1) % n][1] - px[(i + 1) % n][0] * px[i][1] for i in range(n))) / 2

    if "zones" not in b and "walls" not in b:
        raise ValueError("send zones and/or walls")
    zones = walls = None
    try:
        if "zones" in b:
            zones = []
            for z in b["zones"]:
                px = [[num(p[0]), num(p[1])] for p in z["px"]]
                if not 3 <= len(px) <= MAX_ZONE_CORNERS:
                    raise ValueError(f"a zone has 3 to {MAX_ZONE_CORNERS} corners")
                if _self_intersecting(px):
                    raise ValueError("a zone's outline crosses itself")
                if area(px) < 4:
                    raise ValueError("a zone is too small")
                zones.append({"mode": 2 if num(z.get("mode", 0)) == 2 else 0,
                              "cmd": [point(x, y) for x, y in px]})
        if "walls" in b:
            walls = []
            for w in b["walls"]:
                if len(w["px"]) != 4:
                    raise bad_form
                x1, y1, x2, y2 = (num(v) for v in w["px"])
                if ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5 < MIN_WALL_PX:
                    raise ValueError("a wall is too short")
                walls.append({"cmd": [point(x1, y1), point(x2, y2)]})
    except (KeyError, TypeError, IndexError, AttributeError):
        raise bad_form from None
    for name, items, encode in (("zones", zones, frames.encode_zones), ("walls", walls, frames.encode_walls)):
        if items is None:
            continue
        if any(not -32768 <= v <= 32767 for item in items for p in item["cmd"] for v in p):
            raise ValueError("a point lies outside the map")
        if len(encode(items)) + 1 > 255:   # the frame has one length byte
            raise ValueError(f"too many {name} for the robot: remove some or use fewer corners "
                             "(a rectangle has 4, a round shape 12)")
    return zones, walls


@app.post("/api/overlays")
def api_overlays_set():
    """Replace the robot's no-go zones and/or virtual walls on the floor it is on.

    body: {"floor": id, "zones": [{"mode": 0|2, "px": [[x, y], ...]}], "walls": [{"px": [x1, y1, x2, y2]}]}
    Pixel coordinates of that floor's map; a zone has 3 to 12 corners. Refused while a
    job runs or when the robot is on another floor (it only accepts zones for the map
    it has loaded): the robot is asked for its zones first, so a floor that was only
    cached cannot be written to. 503 while the robot is not connected."""
    b = _json_object()
    from stored_map import floors, floor_map_bytes, parse_header, invalidate_floors, pin_active_floor
    offline = _offline_reply("the zones and walls can't be saved")
    if offline:
        return offline
    act = _fresh_active_floor()
    if not act or act["id"] != b.get("floor"):
        return jsonify({"ok": False, "error": "the robot is not on this floor; edit the floor it is on"}), 409
    try:
        fl = next(f for f in floors() if f["id"] == act["id"])
        hdr = parse_header(floor_map_bytes(fl))
    except Exception:
        return jsonify({"ok": False, "error": "the map of this floor is not available; try again"}), 502
    try:
        zones, walls = _parse_overlays(b, hdr)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    # check and write under the job lock: no job can start in between
    try:
        with controller.job_lock:
            if controller.state()["state"] in ACTIVE_STATES:
                return jsonify({"ok": False, "error": "the robot is busy; edit zones while it is docked or idle"}), 409
            res = controller.set_overlays(zones=zones, walls=walls)
    except Exception as e:
        return jsonify({"ok": False, "error": f"the robot did not take the change ({type(e).__name__})"}), 502
    ok = bool(res) and all(res.values())
    if ok:
        # The cloud's stored map still has the old zones until the robot uploads its
        # map again: note the floor, or it is not recognised until then.
        try:
            pin_active_floor(act["id"], controller.live_overlays())
        except OSError:
            pass
    _vec_cache.update(ts=0, data=None)
    _active_cache.update(key=None)
    invalidate_floors()
    return jsonify({"ok": ok, "confirmed": res,
                    **({} if ok else {"error": "the robot did not confirm the change"})}), (200 if ok else 502)


@app.get("/api/watchdog")
def api_watchdog():
    return jsonify({"ok": True, **watchdog.snapshot()})


@app.post("/api/watchdog/test-notify")
def api_watchdog_test_notify():
    """Send a test notification the way the watchdog would; returns who it reached."""
    n = watchdog.n
    if not n.available:
        return jsonify({"ok": False, "error": "no Home Assistant API (only inside the app)"}), 400
    who = n.send(f"{watchdog.name_}: test", "This is how a stuck robot is reported.", tag="homerun_test")
    return jsonify({"ok": True, "reached": who})


@app.post("/api/watchdog/suggestion")
def api_watchdog_suggestion():
    b = request.json or {}
    try:
        s = watchdog.decide(b.get("id"), b.get("action"))
        _vec_cache.update(ts=0, data=None)
        return jsonify({"ok": True, "suggestion": s})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/rooms/clean")
def api_rooms_clean():
    b = request.json or {}
    try:
        frame = controller.clean_rooms(b.get("rooms") or [], int(b.get("passes", 1)))
        return jsonify({"ok": True, "frame": frame})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/rooms/rename")
def api_rooms_rename():
    b = request.json or {}
    import room_overrides
    try:
        room_overrides.rename(b["id"], b["name"])   # persistent local label
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/rooms/merge")
def api_rooms_merge():
    b = request.json or {}
    import room_overrides
    try:
        room_overrides.merge(b["a"], b["b"])        # local grouping — see module docstring
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/rooms/unmerge")
def api_rooms_unmerge():
    b = request.json or {}
    import room_overrides
    try:
        room_overrides.unmerge(b["id"])
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/rooms/split")
def api_rooms_split():
    b = request.json or {}
    import room_overrides
    try:
        room_overrides.set_split(b["id"], [b["x1"], b["y1"], b["x2"], b["y2"]])
        _vec_cache["ts"] = 0        # geometry changed — force a rebuild
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/rooms/unsplit")
def api_rooms_unsplit():
    b = request.json or {}
    import room_overrides
    try:
        room_overrides.clear_split(b["id"])
        _vec_cache["ts"] = 0
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/rooms/attrs")
def api_rooms_attrs():
    b = request.json or {}
    try:
        return jsonify({"ok": True, "frame": controller.set_room_attrs(
            b["id"], b.get("fan"), b.get("water"), b.get("passes"))})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


# ---- Voice Studio -----------------------------------------------------------
import voice_studio


@app.get("/api/voice/pack")
def api_voice_pack():
    return jsonify(voice_studio.pack())


@app.post("/api/voice/line")
def api_voice_line():
    b = request.json or {}
    num, text = str(b.get("num", "")), b.get("text", "")
    if num not in voice_studio.EVENTS:
        return jsonify({"ok": False, "error": f"unknown prompt {num}"}), 400
    voice_studio.save_line(num, text)
    return jsonify({"ok": True, "num": num})


@app.post("/api/voice/settings")
def api_voice_settings():
    return jsonify({"ok": True, "settings": voice_studio.save_settings(request.json or {})})


@app.post("/api/voice/key")
def api_voice_key():
    key = (request.json or {}).get("key", "")
    voice_studio.set_key(key)
    return jsonify({"ok": True, "key_set": bool(voice_studio.get_key())})


@app.get("/api/voice/audio/<num>")
def api_voice_audio(num):
    d = voice_studio.OUT_DIR
    fn = f"{num}.mp3"
    if os.path.exists(os.path.join(d, fn)):
        resp = send_from_directory(d, fn, mimetype="audio/mpeg")
        resp.headers["Cache-Control"] = "no-store"
        return resp
    return jsonify({"ok": False, "error": "no audio for this prompt yet"}), 404


@app.post("/api/voice/generate")
def api_voice_generate():
    b = request.json or {}
    if b.get("all"):
        nums = list(voice_studio.EVENTS.keys())
    else:
        nums = [str(n) for n in (b.get("nums") or [])]
    if not nums:
        return jsonify({"ok": False, "error": "no prompts to generate"}), 400
    try:
        jid = voice_studio.start_generate(nums)
        return jsonify({"ok": True, "job": jid})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.post("/api/voice/install")
def api_voice_install():
    # Free the robot's single socket for the duration, and drive the install on
    # the controller's own device so we never open a second connection.
    dev = getattr(controller, "dev", None)
    if dev is None:
        return jsonify({"ok": False, "error": "no live robot (simulator) — nothing to install to"}), 400
    try:
        jid = voice_studio.start_install(
            device=dev, pause=_poll_paused.set, resume=_poll_paused.clear)
        return jsonify({"ok": True, "job": jid})
    except Exception as e:
        _poll_paused.clear()
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/api/voice/job/<jid>")
def api_voice_job(jid):
    j = voice_studio.job(jid)
    if not j:
        return jsonify({"ok": False, "error": "unknown job"}), 404
    return jsonify(j)


@app.get("/")
@app.get("/<path:p>")
def spa(p="index.html"):
    if os.path.isdir(DIST) and os.path.exists(os.path.join(DIST, "index.html")):
        target = p if os.path.exists(os.path.join(DIST, p)) else "index.html"
        return send_from_directory(DIST, target)
    # fallback status page before the frontend is built
    st = controller.state()
    return Response(
        "<h2>HomeRun Local</h2><p>Backend up. Source: <b>%s</b>. "
        "Frontend not built yet (web/dist missing).</p><pre>%s</pre>"
        % (st["source"], json.dumps(st, indent=2)),
        mimetype="text/html")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8787))
    print(f"HomeRun Local backend on http://0.0.0.0:{port}  (controller: {controller.source})")
    app.run(host="0.0.0.0", port=port, threaded=True)
