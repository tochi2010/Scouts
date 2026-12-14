"""Local audio and scoreboard detection for a calibrated broadcast."""
import csv
import argparse
import copy
import json
import math
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import cv2
import httpx
import numpy as np

from backend.config import ROOT, settings
from integrations.nvidia import NVIDIA_MODEL, analyze_scoreboard, analyze_start_positions, analyze_video

PROFILE = ROOT / "models" / "signal-scout.npz"
RATE = 8000
HOP = 160
WINDOW = 512

# Process independent matches concurrently. The setting is capped because each
# job can temporarily hold a decoded clip and one remote vision request.
ANALYSIS_WORKERS = min(4, max(1, int(settings.max_workers)))
ANALYSIS_EXECUTOR = ThreadPoolExecutor(max_workers=ANALYSIS_WORKERS, thread_name_prefix="scout-analysis")
ANALYSIS_LOCK = threading.Lock()
SCHEDULED_REPORTS = set()


def ffmpeg(*args, **kwargs):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", *map(str, args)],
        check=True, capture_output=True, timeout=60, **kwargs,
    ).stdout


def pcm(path, start=None, duration=None):
    seek = [] if start is None else ["-ss", start]
    limit = [] if duration is None else ["-t", duration]
    raw = ffmpeg(*seek, "-i", path, *limit, "-vn", "-ac", 1, "-ar", RATE, "-f", "f32le", "-")
    return np.frombuffer(raw, dtype="<f4")


def spectrum(samples):
    if len(samples) < WINDOW:
        return np.empty((160, 0), np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(samples, WINDOW)[::HOP]
    power = np.abs(np.fft.rfft(frames * np.hanning(WINDOW)))[:, 16:176]
    power /= np.maximum(power.max(axis=1, keepdims=True), 0.03)
    return np.ascontiguousarray(np.sqrt(power).T, dtype=np.float32)


def score_crop(frame):
    image = cv2.resize(frame, (320, 180))
    # The FIRST results layout shows fixed category text in this region.
    return cv2.cvtColor(image[56:105, 129:186], cv2.COLOR_BGR2GRAY)


def calibrate(audio, horn, length, video, results, profile=PROFILE):
    template = spectrum(pcm(audio, horn, length))
    cap = cv2.VideoCapture(str(video))
    try:
        cap.set(cv2.CAP_PROP_POS_MSEC, results * 1000)
        ok, frame = cap.read()
    finally:
        cap.release()
    if not ok or template.shape[1] < 8 or float(template.std()) < 0.03:
        raise ValueError("La referencia debe tener una trompeta audible y un fotograma de resultados")
    profile.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(profile, horn=template, scoreboard=score_crop(frame))


class SignalScout:
    def __init__(self, profile=PROFILE):
        with np.load(profile, allow_pickle=False) as data:
            self.horn = data["horn"]
            self.scoreboard = data["scoreboard"]
        self.tail = np.empty(0, np.float32)
        self.playing_since = None
        self.score_hits = 0
        self.last_horn = -np.inf

    def inspect(self, path, start, end):
        """Return a confirmed interval only after the two signals arrive in order."""
        try:
            samples = pcm(path)
        except subprocess.CalledProcessError:
            samples = np.empty(0, np.float32)
            self.tail = samples
        if not len(samples):
            self.tail = samples
        audio = spectrum(np.concatenate((self.tail, samples)))
        audio_start = start - len(self.tail) / RATE
        keep = WINDOW + self.horn.shape[1] * HOP
        self.tail = np.concatenate((self.tail, samples))[-keep:] if len(samples) else samples
        if self.playing_since is None and audio.shape[1] >= self.horn.shape[1]:
            matches = cv2.matchTemplate(audio, self.horn, cv2.TM_CCOEFF_NORMED)[0]
            for offset in np.flatnonzero(matches >= 0.84):
                onset = audio_start + offset * HOP / RATE
                if onset > self.last_horn + 8:
                    self.playing_since = max(0, onset)
                    self.last_horn = onset
                    self.score_hits = 0
                    break
        if self.playing_since is None:
            return None
        if end - self.playing_since > 300:
            self.playing_since = None
            self.score_hits = 0
            return "timeout"
        if end - self.playing_since < 145:
            return None

        cap = cv2.VideoCapture(str(path))
        try:
            for offset in (0.1, 0.8, 1.5):
                if start + offset >= end:
                    break
                cap.set(cv2.CAP_PROP_POS_MSEC, offset * 1000)
                ok, frame = cap.read()
                similarity = float(cv2.matchTemplate(
                    score_crop(frame), self.scoreboard, cv2.TM_CCOEFF_NORMED
                )[0, 0]) if ok else 0
                self.score_hits = self.score_hits + 1 if similarity >= 0.86 else 0
                if self.score_hits >= 2:
                    interval = (self.playing_since, start + offset)
                    self.playing_since = None
                    self.score_hits = 0
                    return interval
        finally:
            cap.release()
        return None


def segment_command(source):
    return [
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(source), "-map", "0:v:0", "-map", "0:a:0",
        "-vf", "scale=854:-2,fps=15", "-c:v", "libx264", "-preset", "veryfast",
        "-g", "30", "-keyint_min", "30", "-sc_threshold", "0", "-b:v", "440k",
        "-maxrate", "520k", "-bufsize", "800k", "-c:a", "aac", "-b:a", "48k",
        "-f", "segment", "-segment_time", "2", "-reset_timestamps", "1",
        "-segment_list", "segments.csv", "-segment_list_type", "csv", "%08d.mp4",
    ]


def finish_match(directory, segments, recording_dir, interval, source, log, send_ai, event=None):
    start, end = interval
    manifest = directory / "match.ffconcat"
    manifest.write_text("ffconcat version 1.0\n" + "".join(f"file {name}\n" for name, _, _ in segments))
    clip = recording_dir / f"partido_{uuid4().hex[:12]}.mp4"
    # Reencode the short boundary cuts; stream copy could lose the start keyframe.
    ffmpeg("-f", "concat", "-safe", 1, "-i", manifest, "-ss", max(0, start - 1 - segments[0][1]),
           "-t", end - max(start - 1, segments[0][1]), "-c:v", "libx264",
           "-preset", "veryfast", "-b:v", "480k", "-maxrate", "560k", "-bufsize", "800k",
           "-c:a", "aac", "-b:a", "48k", "-movflags", "+faststart", clip)
    report = clip.with_suffix(".json")
    result = {"source": source, "start_seconds": start, "results_seconds": end,
              "clip": str(clip), "status": "QUEUED" if send_ai else "LOCAL_TEST", "analysis": None}
    if send_ai:
        result["analysis_stage"] = "En cola"
    if event:
        result["event_code"] = event
    save_report(report, result)
    log(f"Recorte guardado: {clip.name}")
    return clip, report, result


PROVIDER_ERRORS = (ValueError, RuntimeError, httpx.HTTPError, subprocess.SubprocessError, OSError)


def analyze_scouting_clip(clip, *, focus, fields, roster):
    if tuple(fields) == ("startSpot",):
        return analyze_start_positions(clip, focus=focus, roster=roster)
    return analyze_video(clip, focus=focus, fields=fields, roster=roster)


def read_match_overview(clip, duration):
    raw = analyze_scoreboard(clip)
    if valid_roster(raw):
        return raw
    with TemporaryDirectory(prefix="scout-scoreboard-") as temp:
        sample = Path(temp) / "marcador.mp4"
        ffmpeg("-ss", max(0, duration - 22), "-i", clip, "-an",
               "-c:v", "libx264", "-preset", "veryfast", sample)
        raw = analyze_video(
            sample, focus="Lee del marcador final el número de partido, los cuatro equipos "
            "por alianza y los puntajes. Devuelve robots=[] para esta lectura.", fields=(),
        )
    if not valid_roster(raw):
        raise ValueError("El marcador no permite identificar a los cuatro equipos")
    return raw


def valid_roster(analysis):
    red, blue = analysis.get("redTeams"), analysis.get("blueTeams")
    return (isinstance(red, list) and isinstance(blue, list) and len(red) == len(blue) == 2
            and all(type(team) is int and team > 0 for team in red + blue)
            and len(set(red + blue)) == 4)


def missing_match_fields(result):
    analysis = result.get("reviewed_analysis") or result.get("analysis") or {}
    if not valid_roster(analysis):
        return ["Equipos y marcador"]
    official = result.get("official_review") or {}
    official_rows = {row["teamNumber"]: row for row in official.get("robots", [])}
    fields = {field for _, _, _, group in PHASES for field in group}
    duration = result.get("results_seconds", 0) - max(0, result.get("start_seconds", 0) - 1)
    rows = {row["teamNumber"]: row for row in reviewable_analysis(analysis, duration)["robots"]}
    missing = []
    for side in ("red", "blue"):
        alliance = official.get("alliances", {}).get(side, {})
        for field, value in (
            ("matchNumber", analysis.get("matchNumber")),
            (f"{side}Score", alliance.get("finalScore", analysis.get(f"{side}Score"))),
            (f"{side}AutoPoints", alliance.get("officialAutoPoints", analysis.get(f"{side}AutoPoints"))),
        ):
            if value is None and field not in missing:
                missing.append(field)
        for team in analysis[f"{side}Teams"]:
            row = rows.get(team, {})
            if row.get("alliance") != side:
                row = {}
            official_row = official_rows.get(team, {})
            for field in sorted(fields):
                if row.get(field) is None and official_row.get(field) is None:
                    missing.append(f"{team} · {field}")
    return missing


def submit_clip(clip, report, result, log):
    try:
        result["status"] = "ANALYZING"
        result["analysis_stage"] = "Lectura general"
        save_report(report, result)
        log(f"Iniciando análisis AI: {clip.name}")
        old_raw = result.get("raw_analysis")
        if old_raw is not None and not result.get("retry_at"):
            result.setdefault("previous_analyses", []).append({
                "raw_analysis": old_raw, "analysis": result.get("analysis"),
                "reviewed_analysis": result.get("reviewed_analysis"),
                "phase_observations": result.get("phase_observations"),
            })
        duration = result["results_seconds"] - max(0, result["start_seconds"] - 1)
        # The clip is immutable. Its saved roster and scoreboard let a retry
        # resume the detailed review without spending quota on the overview.
        raw = old_raw if old_raw and valid_roster(old_raw) else read_match_overview(clip, duration)
        if raw is old_raw and any(raw.get(key) is None for key in ("matchNumber", "redScore", "blueScore")):
            try:
                refreshed = read_match_overview(clip, duration)
                if all(set(refreshed[key]) == set(raw[key]) for key in ("redTeams", "blueTeams")):
                    raw = {**raw, **{key: refreshed[key] for key in ("matchNumber", "redScore", "blueScore")
                                    if raw.get(key) is None and refreshed.get(key) is not None}}
            except PROVIDER_ERRORS as exc:
                log(f"Identidad o marcador todavía pendiente: {exc}")

        def progress(stage):
            result["analysis_stage"] = stage
            save_report(report, result)

        result["raw_analysis"] = raw
        result["provisional_analysis"] = reviewable_analysis(raw, duration)
        progress("Ficha provisional · marcador identificado")
        event_code = (result.get("event_code") or settings.ftcscout_event_code or "").strip().upper()
        if event_code and not result.get("official_review"):
            try:
                from capture.official_review import lookup_official_result
                result["official_review"] = lookup_official_result(result["provisional_analysis"], 2026, event_code)
                progress("Ficha provisional · resultado FTCScout confirmado")
            except (ValueError, httpx.HTTPError, KeyError, TypeError) as exc:
                log(f"Resultado FTCScout pendiente para {report.stem}: {exc}")

        def checkpoint(records):
            result["window_checkpoint"] = {
                "redTeams": raw.get("redTeams"), "blueTeams": raw.get("blueTeams"),
                "records": records,
            }
            save_report(report, result)

        analysis, phases = analyze_match_phases(
            clip, raw, duration, min(1, result["start_seconds"]), log, progress,
            previous=result, checkpoint=checkpoint,
        )
        fill_from_previous_analysis(analysis, result.get("analysis"), result.get("official_review"))
        fill_from_previous_analysis(analysis, result.get("reviewed_analysis"), result.get("official_review"))
        analysis["model"] = NVIDIA_MODEL
        result["analysis"] = analysis
        result["provisional_analysis"] = analysis
        result["phase_observations"] = phases
        result.pop("window_checkpoint", None)
        result["uploaded_bytes"] = raw.get("uploadedBytes")
        nvidia_review = result.pop("nvidia_review", None)
        if nvidia_review is not None:
            result.setdefault("previous_nvidia_reviews", []).append(nvidia_review)
        result["reviewed_analysis"] = copy.deepcopy(analysis)
        result["status"] = "NEEDS_REVIEW"
        result.pop("provisional_analysis", None)
        failed_windows = sum("error" in record for record in phases)
        result["analysis_stage"] = (
            f"Cobertura parcial · {failed_windows} tramos pendientes" if failed_windows else "Completado"
        )
        result.pop("error", None)
    except Exception as exc:
        result.update(status="NEEDS_REVIEW" if result.get("analysis") else "AI_FAILED",
                      analysis_stage="Error", error=str(exc))
        log(f"Análisis pendiente de {clip.name}: {exc}")
    finally:
        save_report(report, result)
    if result["status"] == "NEEDS_REVIEW":
        if result.get("event_code") and not result.get("official_review"):
            try:
                from capture.official_review import attach_official_result
                attach_official_result(report.stem, 2026, result["event_code"])
            except Exception as exc:
                log(f"Resultado oficial pendiente para {report.stem}: {exc}")
        log(f"Análisis disponible: {report.name}")


def schedule_clip(clip, report, result, log):
    """Keep a single job per report, including while it waits for another pass."""
    key = str(Path(report).resolve()).casefold()
    with ANALYSIS_LOCK:
        if key in SCHEDULED_REPORTS:
            return False
        if not result.get("retry_at"):
            result.update(status="QUEUED", analysis_stage="En cola")
            save_report(report, result)
        SCHEDULED_REPORTS.add(key)

    def run():
        waiting = False
        try:
            current = json.loads(report.read_text(encoding="utf-8"))
            submit_clip(clip, report, current, log)
            # Official reconciliation can update the report after submit_clip saves it.
            current = json.loads(report.read_text(encoding="utf-8"))
            pending = missing_match_fields(current)
            current["pending_fields"] = pending
            if pending and clip.is_file():
                attempt = int(current.get("retry_attempt", 0)) + 1
                delay = min(1800, 60 * 2 ** min(attempt - 1, 5))
                current.update(
                    status="INCOMPLETE" if current.get("analysis") else "WAITING_RETRY",
                    analysis_stage=f"Reintento automático · {len(pending)} datos pendientes",
                    retry_attempt=attempt, retry_at=time.time() + delay,
                )
                save_report(report, current)
                defer(delay)
                waiting = True
            else:
                if not pending:
                    current.update(status="NEEDS_REVIEW", analysis_stage="Ficha completa · para revisión")
                current.pop("retry_at", None)
                current.pop("retry_attempt", None)
                save_report(report, current)
        finally:
            if not waiting:
                with ANALYSIS_LOCK:
                    SCHEDULED_REPORTS.discard(key)

    def defer(delay):
        timer = threading.Timer(delay, lambda: ANALYSIS_EXECUTOR.submit(run))
        timer.daemon = True
        timer.start()

    delay = max(0, (result.get("retry_at") or 0) - time.time())
    if delay:
        defer(delay)
    else:
        ANALYSIS_EXECUTOR.submit(run)
    return True


def resume_pending_analyses(log=print):
    """Resume unfinished clips once, preserving any completed prior analysis."""
    output = ROOT / settings.recordings_dir
    resumed = 0
    jobs = []
    for item in sorted(output.glob("partido_*.json"), key=lambda path: path.stat().st_mtime):
        try:
            pending = json.loads(item.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if pending.get("status") not in {"ANALYZING", "QUEUED", "WAITING_RETRY", "INCOMPLETE"} and not pending.get("retry_at"):
            continue
        jobs.append((item, pending))
    # Recover the interrupted match ahead of clips that had not started.
    for item, pending in sorted(jobs, key=lambda job: job[1]["status"] != "ANALYZING"):
        clip = item.with_suffix(".mp4")
        if clip.is_file() and schedule_clip(clip, item, pending, log):
            resumed += 1
    return resumed


def save_report(report, result):
    pending = report.with_suffix(".tmp")
    pending.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    pending.replace(report)


def match_number(number):
    qualified = re.fullmatch(r"(?:qualification|qualifier|clasificaci[oó]n|q)\s*#?\s*(\d+)(?:\s+(?:of|de)\s+\d+)?",
                             str(number).strip(), re.IGNORECASE)
    return qualified[1] if qualified else number


def reviewable_analysis(raw, duration):
    """Keep the original response and expose only typed, timestamped robot fields."""
    result = {key: raw.get(key) for key in ("model", "matchNumber", "redTeams", "blueTeams", "redScore", "blueScore", "notes")}
    result["matchNumber"] = match_number(result["matchNumber"])
    result["robots"] = []
    toggles = ("autoLeave", "autoPark", "defensePlayed", "flowerNectar", "endPark", "pitCanLaunch", "pitCanFlower")
    counts = ("autoLaunched", "autoTips", "teleopLaunched", "teleopTips", "gardenElements", "flowerElements")
    ratings = ("launchAccuracy", "driverSkill", "robotSpeed")
    for robot in raw.get("robots") or []:
        if not isinstance(robot, dict):
            continue
        evidence = robot.get("evidence")
        evidence = evidence if isinstance(evidence, dict) else {}
        team = robot.get("teamNumber")
        row = {"teamNumber": team, "alliance": robot.get("alliance"), "evidence": {}}
        for key in (*toggles, *counts, *ratings, "startSpot", "tags", "notes", "drivetrainType", "pitNotes"):
            value = robot.get(key)
            stamps = evidence.get(key)
            timestamped = (
                isinstance(stamps, list) and bool(stamps)
                and all(type(t) in (int, float) and math.isfinite(t) and 0 <= t <= duration for t in stamps)
            )
            valid = (
                type(value) is bool if key in toggles else
                type(value) is int and value >= 0 if key in counts else
                type(value) is int and 1 <= value <= 5 if key in ratings else
                isinstance(value, list) and all(isinstance(tag, str) for tag in value) if key == "tags" else
                isinstance(value, str) and bool(value.strip())
            )
            if key == "startSpot" and valid:
                try:
                    x, y = map(float, value.split(","))
                    valid = 0 <= x <= 100 and 0 <= y <= 100
                except ValueError:
                    valid = False
            if key == "drivetrainType":
                valid = value in ("Mecanum", "Swerve", "Tanque", "Otro")
            if key in ("pitCanLaunch", "pitCanFlower"):
                valid = value is True
            row[key] = value if valid and timestamped else None
            if valid and timestamped:
                row["evidence"][key] = stamps
        result["robots"].append(row)
    return result


PHASES = (
    ("Parrilla de salida", -1, 7, ("startSpot",)),
    ("Autónomo", 0, 30, ("autoLeave", "autoPark", "autoLaunched", "autoTips")),
    ("TeleOp", 38, 158, ("teleopLaunched", "teleopTips", "gardenElements", "launchAccuracy", "defensePlayed")),
    ("Endgame", 98, 161, ("flowerElements", "flowerNectar", "endPark")),
    ("Pit y subjetivo", 38, 158, (
        "driverSkill", "robotSpeed", "tags", "notes", "drivetrainType", "pitCanLaunch", "pitCanFlower", "pitNotes",
    )),
)

COUNT_WINDOWS = (
    ("Autónomo", 0, 30, ("autoLaunched", "autoTips")),
    ("TeleOp", 38, 98, ("teleopLaunched", "teleopTips", "gardenElements")),
    ("TeleOp y Endgame", 98, 158, ("teleopLaunched", "teleopTips", "gardenElements", "flowerElements")),
)
WINDOW_COUNTS = {field for _, _, _, fields in COUNT_WINDOWS for field in fields}


def review_count_windows(clip, duration, horn, teams, by_team, log, progress, previous=(), checkpoint=None,
                         official_rows=None):
    windows = []
    for label, first, last, fields in COUNT_WINDOWS:
        for offset in range(first, last, 15):
            windows.append((label, horn + offset, horn + min(offset + 15, last), fields))

    coverage = {team: {field: [] for field in WINDOW_COUNTS} for team in teams}
    completed = {
        (record.get("phase"), record.get("start"), record.get("end")): record
        for record in previous if "clip_start" in record
    }
    passes = []
    for index, (label, start, end, fields) in enumerate(windows, 1):
        clip_start = max(0, start - 1)
        clip_end = min(duration, end + 1)
        stage = f"{label} · tramo {index}/{len(windows)}"
        if progress:
            progress(stage)
        log(f"{stage}: {start:.1f}–{end:.1f} s de {clip.name}")
        record = {"phase": label, "start": start, "end": end, "clip_start": clip_start}
        passes.append(record)
        if end > duration + 0.05:
            record["error"] = "El recorte termina antes de este tramo."
            continue
        accepted = {}
        # Earlier reports recorded separate TeleOp and Endgame passes for these same seconds.
        for (_, prior_start, prior_end), prior in completed.items():
            if (prior_start, prior_end) != (start, end):
                continue
            for team, observations in (prior.get("accepted") or {}).items():
                counts = accepted.setdefault(team, {})
                for field in fields:
                    if field in observations:
                        counts.setdefault(field, copy.deepcopy(observations[field]))
            if prior.get("raw"):
                collect_window_counts(accepted, prior["raw"], teams, fields, start, end, clip_start, clip_end)
        needed = {team: [field for field in fields if field not in accepted.get(str(team), {})
                         and (official_rows or {}).get(team, {}).get(field) is None]
                  for team in teams}
        pending = [field for field in fields if any(field in missing for missing in needed.values())]
        if pending:
            try:
                raw = analyze_count_window(clip, label, pending, teams, start, end, clip_start, clip_end, needed)
                record["raw"] = raw
                collect_window_counts(accepted, raw, teams, pending, start, end, clip_start, clip_end)
            except PROVIDER_ERRORS as exc:
                record["error"] = str(exc)
        else:
            record["reused"] = True
        record["accepted"] = accepted
        for team in teams:
            for field, observation in accepted.get(str(team), {}).items():
                coverage[team][field].append(observation)
        if checkpoint:
            completed[(label, start, end)] = record
            checkpoint(list(completed.values()))

    expected = {
        field: sum(field in fields for _, _, _, fields in windows) for field in WINDOW_COUNTS
    }
    for team, row in by_team.items():
        row["count_coverage"] = {}
        for field, required in expected.items():
            accepted = coverage[team][field]
            row["count_coverage"][field] = {
                "reviewed": len(accepted), "required": required,
                "observed": sum(value for value, _ in accepted) if accepted else None,
            }
            row[field] = sum(value for value, _ in accepted) if len(accepted) == required else None
            row["evidence"].pop(field, None)
            if row[field] is not None:
                row["evidence"][field] = sorted({stamp for _, stamps in accepted for stamp in stamps})
    return passes


def collect_window_counts(accepted, raw, teams, fields, start, end, clip_start, clip_end):
    rows = reviewable_analysis(raw, clip_end - clip_start)["robots"]
    for team, side in teams.items():
        matches = [row for row in rows if row["teamNumber"] == team and row["alliance"] == side]
        if len(matches) != 1:
            continue
        row = matches[0]
        team_counts = accepted.setdefault(str(team), {})
        for field in fields:
            value = row[field]
            stamps = [round(clip_start + stamp, 3) for stamp in row["evidence"].get(field, [])]
            if field in team_counts or value is None:
                continue
            if value == 0:
                valid = min(stamps) <= start + 0.6 and max(stamps) >= end - 0.6
            else:
                valid = len(stamps) == value and all(start <= stamp < end for stamp in stamps)
            if valid:
                team_counts[field] = [value, stamps]


def analyze_count_window(clip, label, fields, teams, start, end, clip_start, clip_end, needed):
    with TemporaryDirectory(prefix="scout-window-") as temp:
        sample = Path(temp) / "tramo.mp4"
        ffmpeg("-ss", clip_start, "-i", clip, "-t", clip_end - clip_start,
               "-c:v", "libx264", "-preset", "veryfast", "-crf", 22, "-c:a", "aac", sample)
        focus = (
            f"Fase {label}. Plantilla conocida, equipo: alianza = {teams}. "
            "Revisa toda la cancha y sigue a los cuatro robots durante todo el tramo. "
            f"Devuelve solo estos campos pendientes por robot: {needed}. "
            f"Cuenta únicamente acciones completadas en [{start - clip_start:.2f}, "
            f"{end - clip_start:.2f}) segundos de este fragmento. El resto solo da contexto. "
            "Para lanzamientos cuenta cada pieza que sale hacia la CELL aunque falle; para TIP "
            "observa el giro completo del HIVE y atribúyelo solo si se ve quién lo causó. "
            "Para GARDEN y FLOWERS cuenta cada pieza colocada. "
            "Devuelve una marca de tiempo por acción. Para cero, incluye los tiempos inicial "
            "y final del tramo como evidencia de seguimiento. Si una oclusión, corte o duda de "
            "identidad impide dar un total del tramo, devuelve null."
        )
        return analyze_scouting_clip(sample, focus=focus, fields=fields, roster=teams)


def prefer_subjective_pass(row, suggestion, field, start):
    if field not in ("driverSkill", "robotSpeed"):
        return False
    value = suggestion.get(field)
    stamps = suggestion.get("evidence", {}).get(field, [])
    if type(value) is not int or len(stamps) < 2 or max(stamps) - min(stamps) < 5:
        return False
    row[field] = value
    row["evidence"][field] = [round(start + stamp, 2) for stamp in stamps]
    row.setdefault("estimates", {})[field] = "Valoración visual aproximada de la pasada de TeleOp."
    return True


def analyze_match_phases(clip, raw, duration, horn, log, progress=None, previous=None, checkpoint=None):
    analysis = reviewable_analysis(raw, duration)
    teams = {}
    for side in ("red", "blue"):
        for team in analysis.get(f"{side}Teams") or []:
            if type(team) is int and team > 0:
                teams[team] = side
    by_team = {
        row["teamNumber"]: row for row in analysis["robots"]
        if type(row["teamNumber"]) is int and teams.get(row["teamNumber"]) == row.get("alliance")
        and row["teamNumber"] in teams
    }
    blank = reviewable_analysis({"robots": [{}]}, duration)["robots"][0]
    for team, side in teams.items():
        by_team.setdefault(team, {**copy.deepcopy(blank), "teamNumber": team, "alliance": side})
    analysis["robots"] = list(by_team.values())
    passes = []
    if not teams:
        return analysis, passes

    prior = previous or {}
    previous_analysis = prior.get("analysis") or {}
    same_roster = all(
        set(analysis.get(key) or []) == set(previous_analysis.get(key) or [])
        for key in ("redTeams", "blueTeams")
    )
    if same_roster:
        fill_from_previous_analysis(analysis, previous_analysis, prior.get("official_review"))
    pending = set(missing_match_fields(prior)) if prior.get("retry_at") and same_roster else None
    official_rows = {row["teamNumber"]: row for row in (prior.get("official_review") or {}).get("robots", [])}
    for label, a, b, fields in PHASES:
        fields = tuple(field for field in fields if field not in WINDOW_COUNTS)
        needed = {team: [field for field in fields if official_rows.get(team, {}).get(field) is None
                         and (pending is None or f"{team} · {field}" in pending)]
                  for team in teams}
        fields = tuple(field for field in fields if any(field in group for group in needed.values()))
        if not fields:
            continue
        start = max(0, horn + a)
        end = min(duration, horn + b)
        if end - start < 3:
            continue
        # Short clips provide a smaller temporal search space and more detail per action.
        focus = (
            f"Esta es la revisión de {label}. Los equipos observados en el marcador son {teams}. "
            f"Inspecciona solo {', '.join(fields)} para los robots que se puedan identificar. "
            f"Campos por número de robot: {needed}. "
            "Los segundos de evidencia se cuentan desde el inicio de ESTE fragmento. "
            "Contrasta la fase con el reloj visible o el audio y deja null si la acción "
            "ocurrió en otra fase o no puede seguirse con claridad."
        )
        if label == "Parrilla de salida":
            focus += (
                " El punto de inicio es la posición del chasis antes de su primer movimiento, en porcentajes del rectángulo "
                "del campo visto desde arriba. Estima x,y si se ven sus límites y puedes identificar el robot. "
                "Marca con el tiempo ese fotograma inicial como evidencia."
            )
        elif label == "TeleOp":
            focus += (
                " Anota un segundo por cada lanzamiento y TIP contado para el robot. "
                "Un lanzamiento es una pieza que sale del robot hacia la CELL, aunque falle. "
                "Un TIP es un cambio completo y visible de orientación del HIVE; no es una pieza lanzada. "
                "Identifica el último lanzamiento que provoca el giro. No atribuyas un TIP al robot más cercano "
                "si no se ve la secuencia."
            )
        if label == "Pit y subjetivo":
            focus += (
                " Escribe una nota corta por robot con algo observable. Evalúa la velocidad y el manejo "
                "en varias trayectorias y describe los fotogramas que apoyan la calificación. "
                "Usa 3 para desempeño intermedio observado, no como valor por defecto. "
                "Si el robot muestra que lanza o coloca una pieza, anota esa capacidad como true."
            )
        try:
            if progress:
                progress(label)
            log(f"Analizando {label} de {clip.name}")
            with TemporaryDirectory(prefix="scout-phase-") as temp:
                sample = Path(temp) / "fase.mp4"
                ffmpeg("-ss", start, "-i", clip, "-t", end - start, "-c:v", "libx264",
                       "-preset", "veryfast", "-crf", 24, "-c:a", "aac", "-b:a", "40k", sample)
                focused = analyze_scouting_clip(sample, focus=focus, fields=fields, roster=teams)
        except (ValueError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
            passes.append({"phase": label, "start": start, "end": end, "error": str(exc)})
            continue
        passes.append({"phase": label, "start": start, "end": end, "raw": focused})
        for suggestion in reviewable_analysis(focused, end - start)["robots"]:
            team = suggestion["teamNumber"]
            row = by_team.get(team) if type(team) is int else None
            if row is None or suggestion.get("alliance") != teams[team]:
                continue
            for field in needed[team]:
                value = suggestion.get(field)
                if value is None:
                    continue
                current = row.get(field)
                if label == "Pit y subjetivo" and prefer_subjective_pass(row, suggestion, field, start):
                    if current is not None and current != value:
                        row.setdefault("conflicts", []).append(field)
                    continue
                if current is not None and current != value:
                    row.setdefault("conflicts", []).append(field)
                    row[field] = None
                    row["evidence"].pop(field, None)
                    continue
                row[field] = value
                row["evidence"][field] = [round(start + stamp, 2) for stamp in suggestion["evidence"][field]]
    cached = (prior.get("phase_observations") or []) if same_roster else []
    saved_windows = prior.get("window_checkpoint") or {}
    if all(set(analysis.get(key) or []) == set(saved_windows.get(key) or []) for key in ("redTeams", "blueTeams")):
        cached = [*cached, *saved_windows.get("records", [])]
    passes.extend(review_count_windows(clip, duration, horn, teams, by_team, log, progress,
                                      cached, checkpoint, official_rows))
    add_observed_capabilities(analysis)
    return analysis, passes


def add_observed_capabilities(analysis):
    for robot in analysis["robots"]:
        evidence = robot["evidence"]
        for capability, actions in (
            ("pitCanLaunch", ("autoLaunched", "teleopLaunched")),
            ("pitCanFlower", ("flowerElements", "flowerNectar")),
        ):
            if robot.get(capability) is True:
                continue
            timestamps = [
                second for action in actions if robot.get(action) and evidence.get(action)
                for second in evidence[action]
            ]
            if timestamps:
                robot[capability] = True
                evidence[capability] = sorted(set(timestamps))


def fill_from_previous_analysis(analysis, previous, official=None):
    """Reuse evidence for the same clip when a new pass leaves a field unanswered."""
    if not previous:
        return
    if str(match_number(previous.get("matchNumber"))) != str(match_number(analysis.get("matchNumber"))) or any(
        set(previous.get(side) or []) != set(analysis.get(side) or [])
        for side in ("redTeams", "blueTeams")
    ):
        return
    old_rows = {row["teamNumber"]: row for row in previous["robots"]}
    for row in analysis["robots"]:
        old = old_rows.get(row["teamNumber"], {})
        if old.get("alliance") != row["alliance"]:
            continue
        for field, stamps in old.get("evidence", {}).items():
            if field in row.get("count_coverage", {}):
                continue
            if field not in row or row[field] is not None or field in row.get("conflicts", ()):
                continue
            value = old.get(field)
            if value is None:
                continue
            if field in ("autoTips", "teleopTips") and official:
                total = official["alliances"][row["alliance"]].get(field)
                known = sum(
                    peer.get(field) or 0 for peer in analysis["robots"]
                    if peer["alliance"] == row["alliance"]
                )
                if total is not None and known + value > total:
                    continue
            row[field] = value
            row["evidence"][field] = stamps
            row.setdefault("from_previous_pass", []).append(field)
    add_observed_capabilities(analysis)


def monitor(process, directory, detector, source, log=print, send_ai=True, on_clip=None, on_preview=None, event=None):
    output = ROOT / settings.recordings_dir
    playlist = directory / "segments.csv"
    playlist_offset = 0
    segments = []
    preview = None
    reports = []
    if send_ai and on_clip:
        resumed = resume_pending_analyses(log)
        if resumed:
            log(f"{resumed} análisis pendientes añadidos a la cola.")
    try:
        while True:
            running = process.poll() is None
            if playlist.exists():
                with playlist.open("rb") as listing:
                    listing.seek(playlist_offset)
                    chunk = listing.read()
                # Ignore a partial line until the next read. Only consume new, closed segments.
                boundary = chunk.rfind(b"\n") + 1
                playlist_offset += boundary
                ready = csv.reader(chunk[:boundary].decode("ascii").splitlines())
                for name, a, b in ready:
                    start, end = float(a), float(b)
                    segments.append((name, start, end))
                    if preview != name and on_preview:
                        on_preview(directory / name)
                    preview = name
                    was_idle = detector.playing_since is None
                    try:
                        interval = detector.inspect(directory / name, start, end)
                    except (OSError, subprocess.SubprocessError, cv2.error) as exc:
                        detector.tail = np.empty(0, np.float32)
                        log(f"No se pudo leer el segmento {name}: {exc}")
                        interval = None
                    if was_idle and detector.playing_since is not None:
                        log(f"Trompeta detectada en {detector.playing_since:.1f} s. Grabando partido.")
                    if interval == "timeout":
                        log("No se detectó pantalla de resultados dentro de cinco minutos.")
                    elif interval:
                        log(f"Pantalla de resultados detectada en {interval[1]:.1f} s.")
                        try:
                            clip, report, result = finish_match(directory, segments, output, interval, source, log, send_ai, event)
                            reports.append(report)
                            if on_clip:
                                on_clip(clip)
                            if send_ai:
                                schedule_clip(clip, report, result, log)
                        except (subprocess.SubprocessError, OSError) as exc:
                            log(f"No se pudo guardar el recorte: {exc}")
                    if detector.playing_since is None:
                        while len(segments) > 3:
                            old, _, _ = segments.pop(0)
                            (directory / old).unlink(missing_ok=True)
            if not running:
                break
            time.sleep(0.25)
        if process.returncode:
            log(f"FFmpeg terminó con código {process.returncode}. Comprueba la conexión y que la fuente tenga audio.")
        if detector.playing_since is not None:
            log("La fuente terminó antes de confirmar la pantalla de resultados.")
    finally:
        pass
    return reports


def replay(path, send_ai=False, profile=PROFILE):
    with TemporaryDirectory(prefix="scout-signals-") as scratch:
        directory = Path(scratch)
        process = subprocess.Popen(segment_command(Path(path).resolve()), cwd=directory)
        try:
            return monitor(process, directory, SignalScout(profile), str(path), send_ai=send_ai)
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Calibra y prueba el detector local de partidos.")
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("calibrate")
    setup.add_argument("audio", type=Path)
    setup.add_argument("horn", type=float, help="Segundo de inicio de la trompeta")
    setup.add_argument("length", type=float, help="Duración de la muestra en segundos")
    setup.add_argument("video", type=Path)
    setup.add_argument("results", type=float, help="Segundo con pantalla de resultados visible")
    test = commands.add_parser("replay")
    test.add_argument("video", type=Path)
    test.add_argument("--gemini", action="store_true", help="Analiza los recortes confirmados con Gemini")
    args = parser.parse_args()
    if args.command == "calibrate":
        calibrate(args.audio, args.horn, args.length, args.video, args.results)
        print(f"Perfil local guardado en {PROFILE}")
    else:
        replay(args.video, send_ai=args.gemini)
