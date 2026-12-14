import sqlite3
from pathlib import Path
from typing import Any
from .config import ROOT, settings

def db_path() -> Path:
    raw = settings.database_url.replace("sqlite:///", "")
    return (ROOT / raw).resolve() if not Path(raw).is_absolute() else Path(raw)

def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init_db() -> None:
    conn = connect()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, name TEXT NOT NULL, event_code TEXT, season TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS recordings (id INTEGER PRIMARY KEY, event_id INTEGER, source TEXT NOT NULL, path TEXT NOT NULL, duration_seconds REAL, status TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(event_id) REFERENCES events(id));
    CREATE TABLE IF NOT EXISTS matches (id INTEGER PRIMARY KEY, recording_id INTEGER, event_id INTEGER, match_number TEXT, level TEXT DEFAULT 'qm', official_match_id TEXT, start_seconds REAL, end_seconds REAL, status TEXT NOT NULL DEFAULT 'DETECTED', confidence REAL NOT NULL DEFAULT 0, red_1 INTEGER, red_2 INTEGER, blue_1 INTEGER, blue_2 INTEGER, created_at TEXT NOT NULL, UNIQUE(recording_id, match_number), FOREIGN KEY(recording_id) REFERENCES recordings(id));
    CREATE TABLE IF NOT EXISTS observations (id INTEGER PRIMARY KEY, match_id INTEGER NOT NULL, team_number INTEGER, alliance TEXT, position TEXT, action_type TEXT NOT NULL, value TEXT, phase TEXT, timestamp_start REAL, timestamp_end REAL, confidence REAL NOT NULL DEFAULT 0, evidence_reference TEXT, model_id TEXT, status TEXT NOT NULL DEFAULT 'needs_review', created_at TEXT NOT NULL, FOREIGN KEY(match_id) REFERENCES matches(id));
    CREATE TABLE IF NOT EXISTS evidence (id INTEGER PRIMARY KEY, observation_id INTEGER, path TEXT, timestamp_start REAL, timestamp_end REAL, description TEXT, FOREIGN KEY(observation_id) REFERENCES observations(id));
    CREATE TABLE IF NOT EXISTS validation_reviews (id INTEGER PRIMARY KEY, observation_id INTEGER NOT NULL, decision TEXT NOT NULL, corrected_value TEXT, notes TEXT, created_at TEXT NOT NULL, FOREIGN KEY(observation_id) REFERENCES observations(id));
    CREATE TABLE IF NOT EXISTS analysis_jobs (id INTEGER PRIMARY KEY, match_id INTEGER NOT NULL, state TEXT NOT NULL, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, FOREIGN KEY(match_id) REFERENCES matches(id));
    CREATE INDEX IF NOT EXISTS idx_obs_team ON observations(team_number);
    CREATE INDEX IF NOT EXISTS idx_obs_match ON observations(match_id);
    """)
    conn.commit()
    conn.close()

def rows(sql: str, params: tuple[Any, ...] = ()) -> list[dict]:
    conn = connect()
    result = [dict(r) for r in conn.execute(sql, params).fetchall()]
    conn.close()
    return result
