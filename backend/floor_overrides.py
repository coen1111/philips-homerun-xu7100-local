"""Local floor names and hidden floors.

Maps are renamed and deleted in the Tuya cloud (stored_map.rename_floor and
delete_floor). When the cloud refuses, the change is kept here instead, so it
still shows in this app and in Home Assistant: a name replaces the cloud's, a
hidden floor is left out of every list. The Smart Life app is not affected.

Floors are keyed by their cloud record id, as everywhere else.
"""
from __future__ import annotations
import os, json, threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FILE = os.path.join(ROOT, "maps", "floor_overrides.json")
_lock = threading.Lock()


def _load() -> dict:
    try:
        with open(FILE) as f:
            d = json.load(f)
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    names = d.get("names")
    hidden = d.get("hidden")
    return {"names": {str(k): str(v) for k, v in names.items()} if isinstance(names, dict) else {},
            "hidden": sorted({i for i in hidden if isinstance(i, int) and not isinstance(i, bool)}) if isinstance(hidden, list) else []}


def _save(d: dict) -> None:
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    tmp = FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f)
    os.replace(tmp, FILE)


def names() -> dict:
    """{record id (int): local name}"""
    return {int(k): v for k, v in _load()["names"].items() if k.lstrip("-").isdigit()}


def hidden_ids() -> set:
    return set(_load()["hidden"])


def set_name(map_id: int, name: str) -> None:
    with _lock:
        d = _load()
        d["names"][str(int(map_id))] = name
        _save(d)


def clear_name(map_id: int) -> None:
    with _lock:
        d = _load()
        d["names"].pop(str(int(map_id)), None)
        _save(d)


def hide(map_id: int) -> None:
    with _lock:
        d = _load()
        d["hidden"] = sorted(set(d["hidden"]) | {int(map_id)})
        _save(d)


def unhide(map_id: int) -> None:
    with _lock:
        d = _load()
        d["hidden"] = [i for i in d["hidden"] if i != int(map_id)]
        _save(d)


def forget(map_ids) -> None:
    """Drop the local name and the hidden mark of these floors (after the cloud
    took over the change, or when a floor is shown again)."""
    ids = {int(i) for i in map_ids}
    with _lock:
        d = _load()
        d["names"] = {k: v for k, v in d["names"].items() if not k.lstrip("-").isdigit() or int(k) not in ids}
        d["hidden"] = [i for i in d["hidden"] if i not in ids]
        _save(d)
