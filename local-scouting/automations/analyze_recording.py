"""Local, human-reviewed scouting analysis for recordings imported by the app."""
from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

import httpx
from backend.config import ROOT, settings

ROOT = Path(__file__).resolve().parents[1]
MODEL_URL = "http://127.0.0.1:9931/v1/chat/completions"
MODEL_NAME = "ggml-org/Qwen3.5-4B-GGUF:Q4_K_M"
MODEL_LOCK = Lock()

PROMPT = """Eres asistente de scouting FTC BIOBUZZ. Evalúa SOLO lo visible en estos fotogramas, que llevan su segundo absoluto del video. No infieras acciones entre fotogramas. No inventes números de equipo, marcador, éxito ni eventos. Si no se ve claramente usa null. Devuelve SOLO JSON válido con esta forma: {\"match_number\":null,\"robots\":[{\"team_number\":null,\"alliance\":null,\"position\":null,\"observations\":[{\"phase\":\"AUTONOMOUS|TELEOP|ENDGAME|unknown\",\"action\":\"LEAVE|PARK|HIVE_TIP|LAUNCH_ATTEMPT|LAUNCH_SUCCESS|GARDEN|FLOWERS|NECTAR|DEFENSE|MOBILITY\",\"timestamp_seconds\":0,\"value\":null,\"confidence\":0.0,\"evidence\":\"descripción visual breve\"}]}],\"notes\":\"\"}. Registra solamente hechos inequívocos visibles. Cada observación debe estar anclada a un fotograma. Usa value=1 solo para un evento puntual claramente visible, true para estados booleanos claros y null si no se puede precisar. Confianza 0-1; si es menor de 0.65, no lo conviertas en un dato resumido."""


def recording_row(recording_id: int) -> dict:
    from backend.db import rows
    found = rows("SELECT * FROM recordings WHERE id=?", (recording_id,))
    if not found:
        raise ValueError(f"No existe recording_id={recording_id}")
    return found[0]


def set_status(recording_id: int, status: str) -> None:
    from backend.db import connect
    conn = connect()
    conn.execute("UPDATE recordings SET status=? WHERE id=?", (status, recording_id))
    conn.commit()
    conn.close()


def extract_frames(video: Path, folder: Path) -> list[tuple[int, Path]]:
    # One frame every 3 sec keeps local 4B inference manageable; this is sampling,
    # not continuous action recognition. Label timestamps for manual verification.
    pattern = folder / "frame_%06d.jpg"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(video),
                    "-vf", "fps=1/3,scale='min(640\\,iw)':-2", "-q:v", "5", str(pattern)],
                   check=True, timeout=1800)
    paths = sorted(folder.glob("frame_*.jpg"))
    return [(i * 3, path) for i, path in enumerate(paths)]


def ask_model(frames: list[tuple[int, Path]], client: httpx.Client) -> dict:
    content = [{"type": "text", "text": PROMPT}]
    for seconds, path in frames:
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        content.append({"type": "text", "text": f"Fotograma en t={seconds}s:"})
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}})
    response = client.post(MODEL_URL, json={"model": MODEL_NAME, "temperature": 0.1,
        "max_tokens": 1800, "chat_template_kwargs": {"enable_thinking": False},
        "messages": [{"role": "user", "content": content}]}, timeout=900)
    response.raise_for_status()
    text = response.json()["choices"][0]["message"]["content"]
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I)
    parsed = json.loads(text)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("robots", []), list):
        raise ValueError("Qwen devolvió una estructura inesperada")
    return parsed


def summarize_robots(windows: list[dict]) -> dict[str, list[dict]]:
    """Map only high-confidence, visually anchored detections to the Scout schema."""
    grouped: dict[tuple, dict] = {}
    fields = {
        "LEAVE": ("auto", "leave", "boolean"),
        "HIVE_TIP_AUTO": ("auto", "tips", "count"),
        "PARK_AUTO": ("auto", "park", "boolean"),
        "LAUNCH_ATTEMPT_AUTO": ("auto", "launched", "count"),
        "HIVE_TIP_TELEOP": ("teleop", "tips", "count"),
        "LAUNCH_ATTEMPT_TELEOP": ("teleop", "launched", "count"),
        "GARDEN": ("teleop", "garden", "count"),
        "DEFENSE": ("teleop", "defense", "boolean"),
        "FLOWERS": ("endgame", "flower_elements", "count"),
        "NECTAR": ("endgame", "flower_nectar", "boolean"),
        "PARK_ENDGAME": ("endgame", "park", "boolean"),
    }
    for window in windows:
        for robot in window.get("robots", []):
            alliance = str(robot.get("alliance") or "").strip().lower()
            team = robot.get("team_number")
            position = robot.get("position")
            if alliance not in {"red", "blue"} or not isinstance(position, int) or position not in {1, 2, 3}:
                continue
            if not isinstance(team, int) or team <= 0:
                team = None
            key = (alliance, position)
            if key not in grouped:
                grouped[key] = {"team_number": team, "team_name": None, "position": position,
                    "auto": {"leave": None, "park": None, "tips": None, "launched": None, "official_points": None},
                    "teleop": {"launched": None, "tips": None, "garden": None, "launch_accuracy": None, "defense": None},
                    "endgame": {"flower_elements": None, "flower_nectar": None, "park": None},
                    "scores": {"alliance": None, "opponent": None},
                    "subjective": {"driver_skill": None, "robot_speed": None, "tags": ["Revisión humana"],
                                   "notes": "Solo detecciones de fotogramas muestreados; confirmar conteos en el video."},
                    "review_evidence": []}
            elif grouped[key]["team_number"] != team:
                # Conflicting OCR is not resolved by guessing which team is right.
                grouped[key]["team_number"] = None
            for obs in robot.get("observations", []):
                grouped[key]["review_evidence"].append(obs)
                try:
                    if float(obs.get("confidence") or 0) < 0.65:
                        continue
                except (TypeError, ValueError):
                    continue
                action, phase = str(obs.get("action") or "").upper(), str(obs.get("phase") or "").upper()
                mapped = action
                if action == "HIVE_TIP" and phase == "AUTONOMOUS": mapped = "HIVE_TIP_AUTO"
                elif action == "HIVE_TIP" and phase == "TELEOP": mapped = "HIVE_TIP_TELEOP"
                elif action == "PARK" and phase == "AUTONOMOUS": mapped = "PARK_AUTO"
                elif action == "PARK" and phase == "ENDGAME": mapped = "PARK_ENDGAME"
                elif action == "LAUNCH_ATTEMPT" and phase == "AUTONOMOUS": mapped = "LAUNCH_ATTEMPT_AUTO"
                elif action == "LAUNCH_ATTEMPT" and phase == "TELEOP": mapped = "LAUNCH_ATTEMPT_TELEOP"
                if mapped not in fields:
                    continue
                phase_key, field, kind = fields[mapped]
                if field == "leave" and obs.get("value") is not True:
                    continue
                if field in {"park", "defense", "flower_nectar"}:
                    if obs.get("value") is True:
                        grouped[key][phase_key][field] = True
                elif kind == "count":
                    amount = obs.get("value")
                    if isinstance(amount, int) and amount > 0:
                        current = grouped[key][phase_key][field] or 0
                        grouped[key][phase_key][field] = current + amount
    result = {"red": [], "blue": []}
    for (alliance, _), robot in sorted(grouped.items(), key=lambda item: (item[0][0], item[0][1])):
        result[alliance].append(robot)
    return result


def unassigned_detections(windows: list[dict]) -> list[dict]:
    pending = []
    for window_index, window in enumerate(windows):
        for robot_index, robot in enumerate(window.get("robots", [])):
            alliance = str(robot.get("alliance") or "").strip().lower()
            position = robot.get("position")
            if alliance not in {"red", "blue"} or not isinstance(position, int) or position not in {1, 2, 3}:
                pending.append({"window": window_index, "robot_detection": robot_index, **robot})
    return pending


def _analyze_recording(recording_id: int) -> int:
    row = recording_row(recording_id)
    stored_path = Path(row["path"])
    video = (stored_path if stored_path.is_absolute() else ROOT / stored_path).resolve()
    configured_folder = Path(settings.recordings_dir)
    recording_root = (configured_folder if configured_folder.is_absolute() else ROOT / configured_folder).resolve()
    if not video.is_file() or recording_root not in video.parents:
        raise ValueError("Ruta de grabación inválida")
    set_status(recording_id, "ANALYZING")
    started = datetime.now(timezone.utc).isoformat()
    try:
        with httpx.Client() as client:
            # Wait briefly for the model service to start after app launch.
            for _ in range(30):
                try:
                    client.get("http://127.0.0.1:9931/health", timeout=2).raise_for_status()
                    break
                except httpx.HTTPError:
                    time.sleep(2)
            else:
                raise RuntimeError("Qwen local no responde en 127.0.0.1:9931")
            with tempfile.TemporaryDirectory(prefix="ftcscout_frames_") as temp:
                frames = extract_frames(video, Path(temp))
                # Process a small temporal window per request; absolute time is preserved.
                results = []
                for start in range(0, len(frames), 8):
                    results.append(ask_model(frames[start:start+8], client))
        robot_alliances = summarize_robots(results)
        unknown = unassigned_detections(results)
        evidence = {
            "recording_id": recording_id, "video": row["path"],
            "sample_interval_seconds": 3, "review_required": True,
            "model_output_by_window": results,
            "limitations": ["Muestreo de 1 fotograma cada 3 s; acciones entre muestras no verificadas.",
                            "Identificación de equipos y conteos requieren confirmación humana."],
        }
        review = {
            "schema_version": "1.0", "season": 2026, "game": "BIOBUZZ", "manual_version": "TU10",
            "event_code": None, "event_name": None,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": "Taman Keet AI Scout · Qwen local · requires human review",
            "matches": [{
                "match_number": None, "level": None, "match_id": None, "video_url": None,
                "alliances": robot_alliances, "analysis_evidence": evidence,
            }],
        }
        outdir = ROOT / "exports" / "n8n_review"
        outdir.mkdir(parents=True, exist_ok=True)
        path = outdir / f"Scouting_Auto_{recording_id}.json"
        path.write_text(json.dumps(review, ensure_ascii=False, indent=2), encoding="utf-8")
        robot_files = []
        for alliance in ("red", "blue"):
            for robot in robot_alliances[alliance]:
                identity = f"{alliance}_pos{robot['position']}"
                if robot["team_number"] is not None:
                    identity += f"_team{robot['team_number']}"
                robot_path = outdir / f"Scouting_Auto_{recording_id}_{identity}.json"
                single = json.loads(json.dumps(review))
                single["matches"][0]["alliances"] = {"red": [], "blue": []}
                single["matches"][0]["alliances"][alliance] = [robot]
                single["matches"][0]["analysis_evidence"] = {
                    **evidence, "robot_position": robot["position"], "alliance": alliance,
                    "team_number": robot["team_number"],
                }
                robot_path.write_text(json.dumps(single, ensure_ascii=False, indent=2), encoding="utf-8")
                robot_files.append(str(robot_path))
        unknown_path = None
        if unknown:
            unknown_path = outdir / f"Scouting_Auto_{recording_id}_robots_to_identify.json"
            unknown_report = json.loads(json.dumps(review))
            unknown_report["matches"][0]["alliances"] = {"red": [], "blue": []}
            unknown_report["matches"][0]["analysis_evidence"]["unassigned_detections"] = unknown
            unknown_report["matches"][0]["analysis_evidence"]["note"] = (
                "Estas detecciones no se pudieron asignar a una alianza y posición de forma fiable."
            )
            unknown_path.write_text(json.dumps(unknown_report, ensure_ascii=False, indent=2), encoding="utf-8")
        set_status(recording_id, "NEEDS_REVIEW")
        print(json.dumps({"ok": True, "recording_id": recording_id, "status": "NEEDS_REVIEW",
                          "output": str(path), "robot_files": robot_files,
                          "unassigned_file": str(unknown_path) if unknown_path else None,
                          "windows": len(results), "started_at": started}))
        return 0
    except Exception as exc:
        set_status(recording_id, "AI_FAILED")
        error_path = ROOT / "exports" / "n8n_review" / f"Scouting_Auto_{recording_id}.error.json"
        error_path.parent.mkdir(parents=True, exist_ok=True)
        error_path.write_text(json.dumps({"recording_id": recording_id, "status": "AI_FAILED",
                                         "error": str(exc), "started_at": started}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"ok": False, "recording_id": recording_id, "status": "AI_FAILED", "error": str(exc)}))
        return 1

def main(recording_id: int) -> int:
    # Avoid overlapping video runs on this 16 GB desktop; one recording at a time.
    with MODEL_LOCK:
        return _analyze_recording(recording_id)

if __name__ == "__main__":
    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        raise SystemExit("Uso: python automations/analyze_recording.py <recording_id>")
    raise SystemExit(main(int(sys.argv[1])))
