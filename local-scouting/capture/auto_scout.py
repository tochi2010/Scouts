"""Rolling, conservative match-window processor.

This first pass uses configurable windows and marks results for review. A trained
robot/action detector is intentionally not inferred from generic video frames.
"""
import json, threading, time
from pathlib import Path
from datetime import datetime, timezone
import cv2
from backend.config import ROOT, settings
from backend.db import connect

class AutoScoutWorker:
    def __init__(self):
        self.thread = None
        self.stop_event = threading.Event()
        self.path = None
        self.processed_until = 0.0

    def start(self, path: Path):
        if self.thread and self.thread.is_alive(): return
        self.path = path
        self.stop_event.clear()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while not self.stop_event.is_set():
            self.process_available()
            time.sleep(10)

    def process_available(self):
        if not self.path or not self.path.exists(): return
        cap = cv2.VideoCapture(str(self.path))
        fps = float(cap.get(cv2.CAP_PROP_FPS)) or 30.0
        duration = float(cap.get(cv2.CAP_PROP_FRAME_COUNT)) / fps
        cap.release()
        window = 150.0
        while duration - self.processed_until >= window:
            start, end = self.processed_until, self.processed_until + window
            self.create_window(start, end, fps)
            self.processed_until = end

    def create_window(self, start, end, fps):
        conn = connect()
        now = datetime.now(timezone.utc).isoformat()
        path = str(self.path)
        cur = conn.execute("INSERT OR IGNORE INTO recordings(source,path,duration_seconds,status,created_at) VALUES(?,?,?,?,?)", ("live", path, None, "RECORDING", now))
        recording_id = cur.lastrowid or conn.execute("SELECT id FROM recordings WHERE path=? ORDER BY id DESC LIMIT 1", (path,)).fetchone()[0]
        match_number = f"auto-{int(start//150)+1}"
        cur = conn.execute("INSERT OR IGNORE INTO matches(recording_id,match_number,start_seconds,end_seconds,status,confidence,created_at) VALUES(?,?,?,?,?,?,?)", (recording_id, match_number, start, end, "NEEDS_REVIEW", 0.25, now))
        match_id = cur.lastrowid or conn.execute("SELECT id FROM matches WHERE recording_id=? AND match_number=?", (recording_id, match_number)).fetchone()[0]
        metadata = {"window_start": start, "window_end": end, "fps": round(fps, 3), "backend": "rolling-window-heuristic", "note": "Boundary and robot actions require review"}
        conn.execute("INSERT INTO observations(match_id,action_type,value,phase,confidence,evidence_reference,model_id,status,created_at) VALUES(?,?,?,?,?,?,?,?,?)", (match_id, "VIDEO_FRAME_ANALYSIS", json.dumps(metadata), "SYSTEM", 0.25, path, "rolling-window", "needs_review", now))
        conn.commit(); conn.close()

    def stop(self):
        self.stop_event.set()

auto_scout_worker = AutoScoutWorker()
