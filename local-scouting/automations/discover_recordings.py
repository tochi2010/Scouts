"""Folder polling used by the n8n scheduled workflow."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from backend.config import ROOT, settings
from backend.db import connect

VIDEO_SUFFIXES = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".mpeg", ".mpg", ".ts"}
STATE_PATH = ROOT / "data" / "recordings_watcher_state.json"
STABLE_SECONDS = 10
SCAN_LOCK = Lock()


def recording_folder() -> Path:
    configured = Path(settings.recordings_dir)
    return (configured if configured.is_absolute() else ROOT / configured).resolve()


def file_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve())).replace("\\", "/")


def read_state(folder: Path) -> dict:
    if STATE_PATH.is_file():
        try:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if state.get("initialized"):
                state.setdefault("pending", {})
                state.setdefault("discovered", [])
                return state
        except (ValueError, OSError):
            pass
    # First activation establishes a baseline and never queues older recordings.
    existing = [file_key(path) for path in folder.iterdir()
                if path.is_file() and path.suffix.lower() in VIDEO_SUFFIXES]
    return {"initialized": True, "known": existing, "pending": {}, "discovered": []}


def write_state(state: dict) -> None:
    temp_path = STATE_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(STATE_PATH)


def find_or_create(path: Path, key: str) -> dict:
    conn = connect()
    for row in conn.execute("SELECT id,path,status,source FROM recordings").fetchall():
        existing = Path(row["path"])
        if not existing.is_absolute():
            existing = ROOT / existing
        if file_key(existing) == key:
            conn.close()
            return dict(row)
    try:
        stored_path = str(path.resolve().relative_to(ROOT.resolve()))
    except ValueError:
        stored_path = str(path.resolve())
    cur = conn.execute(
        "INSERT INTO recordings(event_id,source,path,status,created_at) VALUES(?,?,?,?,?)",
        (None, "n8n-folder-scan", stored_path, "READY", datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    result = {"id": int(cur.lastrowid), "path": stored_path, "status": "READY", "source": "n8n-folder-scan"}
    conn.close()
    return result


def discover_new_recordings() -> dict:
    """Return stable new videos still waiting for n8n to queue analysis."""
    with SCAN_LOCK:
        folder = recording_folder()
        folder.mkdir(parents=True, exist_ok=True)
        state = read_state(folder)
        known = set(state.get("known", []))
        pending = state.setdefault("pending", {})
        discovered = set(state.setdefault("discovered", []))
        now = time.time()
        files = {file_key(path): path for path in folder.iterdir()
                 if path.is_file() and path.suffix.lower() in VIDEO_SUFFIXES}
        for key in list(pending):
            if key not in files:
                pending.pop(key, None)
        for key, path in files.items():
            if key in known:
                continue
            stat = path.stat()
            entry = pending.get(key)
            if not entry or entry.get("size") != stat.st_size or entry.get("mtime") != stat.st_mtime_ns:
                pending[key] = {"size": stat.st_size, "mtime": stat.st_mtime_ns, "stable_since": now}
                continue
            if stat.st_size <= 0 or now - float(entry.get("stable_since", now)) < STABLE_SECONDS:
                continue
            recording = find_or_create(path, key)
            known.add(key)
            pending.pop(key, None)
            if recording["status"] in {"READY", "N8N_UNAVAILABLE"}:
                discovered.add(key)
        by_key = {file_key(path): path for path in files.values()}
        results = []
        for key in sorted(discovered):
            path = by_key.get(key)
            if path is None:
                discovered.discard(key)
                continue
            recording = find_or_create(path, key)
            status = recording["status"]
            if status in {"READY", "N8N_UNAVAILABLE"}:
                results.append({"recording_id": recording["id"], "path": recording["path"], "status": status})
            else:
                discovered.discard(key)
        state["known"] = sorted(known)
        state["pending"] = pending
        state["discovered"] = sorted(discovered)
        write_state(state)
        return {"folder": str(folder), "recordings": results, "scanned_at": datetime.now(timezone.utc).isoformat()}
