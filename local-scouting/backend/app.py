import json, re, shutil, uuid
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from fastapi import BackgroundTasks, FastAPI, HTTPException, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from .config import ROOT, settings
from .db import connect, init_db, rows
from .schemas import EventCreate, MatchCreate, ObservationCreate, ReviewResolve
from .analytics import team_rankings
from .exporter import export_all
from integrations.ftcscout import discover_todays_events
from capture.service import capture_service
from capture.signal_scout import missing_match_fields, resume_pending_analyses, schedule_clip

app = FastAPI(title="Taman Keet AI Scout", version="0.1.0")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"], allow_methods=["*"], allow_headers=["*"])
app.mount("/static", StaticFiles(directory=str(ROOT / "frontend")), name="static")

def now(): return datetime.now(timezone.utc).isoformat()
def one(sql, params=()):
    result = rows(sql, params)
    return result[0] if result else None

@app.on_event("startup")
def startup():
    init_db()
    resume_pending_analyses(capture_service.log)

@app.get("/", response_class=HTMLResponse)
def home(): return (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")

@app.get("/api/health")
def health(): return {"ok": True, "service":"taman-keet-ai-scout", "mode":settings.analysis_mode}

@app.get("/api/status")
def status():
    return {"recordings":len(rows("SELECT id FROM recordings")), "matches":len(rows("SELECT id FROM matches")), "processed":len(rows("SELECT id FROM matches WHERE status='COMPLETED'")), "pending_reviews":len(rows("SELECT id FROM observations WHERE status='needs_review'")), "mode":settings.analysis_mode, "ffmpeg":shutil.which("ffmpeg") is not None}

@app.get("/api/providers")
def providers():
    return [{"name":"local","ready":True,"capabilities":["frames","metadata","rules","export"]},{"name":"gemini","ready":bool(settings.gemini_api_key),"capabilities":["consultas manuales"]},{"name":"nvidia","ready":bool(settings.nvidia_api_key),"capabilities":["Nemotron 3.5 Super VL","scouting automático de video"]},{"name":"twitch","ready":bool(settings.twitch_client_id and settings.twitch_client_secret),"capabilities":["live","vod"]}]

@app.get("/api/ftcscout/events/today")
def ftcscout_events():
    try: return {"events": discover_todays_events()}
    except Exception as exc: raise HTTPException(502, f"FTCScout no disponible: {exc}") from exc

@app.post("/api/streams/start")
def start_stream(url: str, name: str = "live", signal_mode: bool = False, event: str | None = None):
    event = ((event or "").strip() or (settings.ftcscout_event_code or "").strip()).upper() or None
    if event and not re.fullmatch(r"[A-Z0-9]{1,24}", event):
        raise HTTPException(422, "Código de evento FTCScout inválido")
    try: return capture_service.start(url, name, signal_mode=signal_mode, event=event)
    except RuntimeError as exc: raise HTTPException(503, str(exc)) from exc

@app.post("/api/streams/stop")
def stop_stream(): return capture_service.stop()

@app.get("/api/streams/status")
def stream_status(): return capture_service.status()

@app.get("/api/streams/reports")
def stream_reports(all_reports: bool = False):
    folder = ROOT / settings.recordings_dir
    result = []
    paths = sorted(folder.glob("partido_*.json"), key=lambda file: file.stat().st_mtime, reverse=True)
    for path in paths if all_reports else paths[:20]:
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        analysis = report.get("analysis") or report.get("provisional_analysis") or {}
        pending = missing_match_fields(report) if analysis else report.get("pending_fields", [])
        status = report["status"]
        if pending and status == "NEEDS_REVIEW":
            status = "INCOMPLETE"
        stage = report.get("analysis_stage")
        if report["status"] == "NEEDS_REVIEW" and not report.get("retry_at"):
            failures = sum("error" in item for item in report.get("phase_observations") or [])
            if failures:
                stage = f"Cobertura parcial · {failures} revisiones pendientes"
        result.append({
            "id": path.stem,
            "status": status,
            "pendingFields": pending,
            "stage": stage,
            "nextRetryAt": report.get("retry_at"),
            "matchNumber": analysis.get("matchNumber"),
            "provisionalReady": bool(analysis.get("matchNumber") is not None and report.get("provisional_analysis")),
        })
    return result

@app.get("/api/streams/reports/{report_id}")
def stream_report(report_id: str, compact: bool = False):
    path = signal_report_path(report_id)
    if compact:
        report = json.loads(path.read_text(encoding="utf-8"))
        return {key: report.get(key) for key in (
            "source", "analysis", "provisional_analysis", "reviewed_analysis", "nvidia_review",
            "analysis_revisions", "official_review",
        )}
    return FileResponse(path, media_type="application/json")


def signal_report_path(report_id: str):
    if not re.fullmatch(r"partido_[a-f0-9]{12}", report_id):
        raise HTTPException(404, "Informe no encontrado")
    path = ROOT / settings.recordings_dir / f"{report_id}.json"
    if not path.is_file():
        raise HTTPException(404, "Informe no encontrado")
    return path


report_retry_lock = Lock()


@app.post("/api/streams/reports/{report_id}/retry", status_code=202)
def retry_stream_report(report_id: str, background_tasks: BackgroundTasks):
    path = signal_report_path(report_id)
    clip = path.with_suffix(".mp4")
    if not clip.is_file():
        raise HTTPException(404, "El recorte ya no está disponible")
    with report_retry_lock:
        report = json.loads(path.read_text(encoding="utf-8"))
        if report["status"] not in {"AI_FAILED", "LOCAL_TEST", "NEEDS_REVIEW", "INCOMPLETE"}:
            raise HTTPException(409, "El informe ya se está analizando o está listo")
        if report.get("error"):
            report.setdefault("previous_errors", []).append(report["error"])
        report.pop("error", None)
        if not schedule_clip(clip, path, report, capture_service.log):
            raise HTTPException(409, "Este informe ya tiene un análisis o reintento programado")
    return {"id": report_id, "status": "QUEUED"}

@app.get("/api/streams/frame")
def stream_frame():
    info=capture_service.status()
    source = capture_service.preview or info["output"]
    if not source: raise HTTPException(404, "No hay captura activa")
    try:
        import cv2
        cap=cv2.VideoCapture(str(ROOT / source))
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, int(cap.get(cv2.CAP_PROP_FRAME_COUNT))-1))
        ok, frame=cap.read(); cap.release()
        if not ok: raise ValueError("Aún no hay un frame disponible")
        ok, encoded=cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        if not ok: raise ValueError("No se pudo codificar el frame")
        return Response(content=encoded.tobytes(), media_type="image/jpeg")
    except Exception as exc: raise HTTPException(404, str(exc)) from exc

@app.post("/api/ai/analyze-current-frame")
def analyze_current_frame(persist: bool = False, match_id: int | None = None):
    info=capture_service.status()
    if not info["output"]: raise HTTPException(404, "No hay captura disponible")
    try:
        import cv2
        cap=cv2.VideoCapture(str(ROOT / info["output"]))
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, int(cap.get(cv2.CAP_PROP_FRAME_COUNT))-1))
        ok, frame=cap.read(); cap.release()
        if not ok: raise ValueError("No hay frame disponible")
        ok, encoded=cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
        if not ok: raise ValueError("No se pudo codificar el frame")
        from integrations.gemini import analyze_image
        analysis=analyze_image(encoded.tobytes())
        persisted=0
        if persist:
            latest=one("SELECT m.id FROM matches m JOIN recordings r ON r.id=m.recording_id WHERE m.id=? AND r.path=?",(match_id,str(info["output"]))) if match_id is not None else None
            if not latest: raise ValueError("Indica un match_id de esta grabación para guardar observaciones")
            if latest:
                conn=connect()
                fields={"leave":"LEAVE","park":"PARK","launch_attempts":"LAUNCH_ATTEMPT","hive_tips":"HIVE_TIP","garden_elements":"GARDEN","launch_accuracy":"LAUNCH_ACCURACY","defense":"DEFENSE","flower_elements":"FLOWERS","flower_nectar":"NECTAR","end_park":"END_PARK"}
                for robot in analysis.get("robots",[]):
                    team=robot.get("team_number")
                    if not isinstance(team,int): continue
                    for field,action in fields.items():
                        value=robot.get(field)
                        if value is None: continue
                        conn.execute("INSERT INTO observations(match_id,team_number,alliance,action_type,value,phase,confidence,evidence_reference,model_id,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",(latest["id"],team,robot.get("alliance"),action,json.dumps(value),analysis.get("phase") or "unknown",float(robot.get("confidence") or 0),str(info["output"]),analysis.get("provider_model","gemini"),"needs_review",now()))
                        persisted+=1
                conn.commit(); conn.close()
        return {"provider":"gemini","model":analysis.get("provider_model","gemini"),"persisted_observations":persisted,"analysis":analysis}
    except Exception as exc: raise HTTPException(502, f"Análisis Gemini falló: {exc}") from exc

@app.post("/api/ai/pit/{team_number}")
def analyze_pit(team_number: int):
    if team_number != 21229: raise HTTPException(404, "Todavía no hay una fuente de pit verificada para este equipo")
    source="https://www.youtube.com/watch?v=lV66NXFngQs"
    evidence=("Descripción del vídeo del robot 21229 Quality Control publicado por FUN Robotics Network: "
              "toma de 4 pollen desde la pared, lanzamiento mientras se mueve y lanzador top spin con ángulo de salida ajustable. "
              "La descripción no especifica tren motriz, capacidad FLOWERS ni TIPs prometidos en Auto.")
    try:
        from integrations.gemini import analyze_pit_evidence
        return {"team_number":team_number,"source":source,**analyze_pit_evidence(team_number,evidence)}
    except Exception as exc: raise HTTPException(502,f"Análisis de pit falló: {exc}") from exc

@app.post("/api/events")
def create_event(payload: EventCreate):
    conn=connect()
    cur=conn.execute("INSERT INTO events(name,event_code,season,created_at) VALUES(?,?,?,?)",(payload.name,payload.event_code,payload.season,now()))
    conn.commit(); event_id=cur.lastrowid; conn.close()
    return one("SELECT * FROM events WHERE id=?",(event_id,))

@app.post("/api/vods/import")
async def import_vod(file: UploadFile = File(...), event_id: int | None = None):
    suffix=Path(file.filename or "video.bin").suffix.lower()
    if suffix not in {".mp4",".mkv",".mov",".webm",".avi",".m4v",".mpeg",".mpg",".ts"}: raise HTTPException(400,"Formato no soportado")
    target=ROOT/settings.recordings_dir/(f"{uuid.uuid4().hex}{suffix}")
    with target.open("wb") as out: shutil.copyfileobj(file.file,out)
    try: stored_path=str(target.relative_to(ROOT))
    except ValueError: stored_path=str(target.resolve())
    conn=connect()
    cur=conn.execute("INSERT INTO recordings(event_id,source,path,status,created_at) VALUES(?,?,?,?,?)",(event_id,"upload",stored_path,"READY",now()))
    conn.commit(); rid=cur.lastrowid; conn.close()
    return one("SELECT * FROM recordings WHERE id=?",(rid,))

@app.get("/api/recordings")
def recordings(): return rows("SELECT * FROM recordings ORDER BY id DESC")

@app.get("/api/automation/discover-recordings")
def discover_recordings():
    from automations.discover_recordings import discover_new_recordings
    return discover_new_recordings()

@app.get("/api/recordings/{recording_id}/status")
def recording_analysis_status(recording_id: int):
    recording = one("SELECT id,path,status FROM recordings WHERE id=?", (recording_id,))
    if not recording:
        raise HTTPException(404, "Grabación no encontrada")
    output_dir = ROOT / settings.exports_dir / "n8n_review"
    outputs = sorted(str(path) for path in output_dir.glob(f"Scouting_Auto_{recording_id}*.json")) if output_dir.exists() else []
    return {"recording_id": recording_id, "status": recording["status"],
            "complete": recording["status"] in {"NEEDS_REVIEW", "AI_FAILED"},
            "path": recording["path"], "outputs": outputs}

@app.post("/api/recordings/{recording_id}/analyze-local", status_code=202)
def analyze_recording_local(recording_id: int, background_tasks: BackgroundTasks):
    recording = one("SELECT * FROM recordings WHERE id=?", (recording_id,))
    if not recording:
        raise HTTPException(404, "Grabación no encontrada")
    if recording["status"] == "ANALYZING":
        return {"recording_id": recording_id, "status": "ANALYZING"}
    if recording["status"] not in {"READY", "N8N_UNAVAILABLE", "AI_FAILED", "NEEDS_REVIEW", "DISPATCHING", "DISPATCHED"}:
        raise HTTPException(409, f"Grabación en estado {recording['status']}")
    conn = connect()
    conn.execute("UPDATE recordings SET status='QUEUED' WHERE id=?", (recording_id,))
    conn.commit()
    conn.close()
    from automations.analyze_recording import main as analyze_local_video
    background_tasks.add_task(analyze_local_video, recording_id)
    return {"recording_id": recording_id, "status": "QUEUED", "model": "Qwen3.5-4B local"}

@app.post("/api/matches/{match_id}/analyze")
def analyze_match(match_id:int):
    match=one("SELECT * FROM matches WHERE id=?",(match_id,))
    if not match: raise HTTPException(404,"Match no encontrado")
    recording=one("SELECT * FROM recordings WHERE id=?",(match["recording_id"],)) if match["recording_id"] else None
    metadata={"frames":None,"fps":None,"duration_seconds":None,"backend":"metadata-only"}
    if recording:
        try:
            import cv2
            cap=cv2.VideoCapture(str(ROOT / recording["path"]))
            metadata["frames"]=int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            metadata["fps"]=round(float(cap.get(cv2.CAP_PROP_FPS)),3)
            metadata["duration_seconds"]=round(metadata["frames"]/metadata["fps"],3) if metadata["fps"] else None
            metadata["backend"]="opencv-frame-reader"
            cap.release()
        except Exception as exc:
            metadata["error"]=str(exc)
    conn=connect()
    conn.execute("UPDATE matches SET status='NEEDS_REVIEW' WHERE id=?",(match_id,))
    conn.execute("INSERT INTO observations(match_id,action_type,value,phase,confidence,evidence_reference,model_id,status,created_at) VALUES(?,?,?,?,?,?,?,?,?)",(match_id,"VIDEO_FRAME_ANALYSIS",json.dumps(metadata),"SYSTEM",1 if metadata["frames"] is not None else 0,"recording:"+str(recording["path"] if recording else "none"),"opencv-metadata","needs_review",now()))
    conn.commit(); conn.close()
    return {"match_id":match_id,"metadata":metadata,"status":"NEEDS_REVIEW"}

@app.post("/api/matches")
def create_match(payload: MatchCreate):
    conn=connect()
    try:
        cur=conn.execute("INSERT INTO matches(recording_id,event_id,match_number,level,start_seconds,end_seconds,confidence,status,created_at,red_1,red_2,blue_1,blue_2) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",(payload.recording_id,payload.event_id,payload.match_number,payload.level,payload.start_seconds,payload.end_seconds,payload.confidence,"DETECTED",now(),payload.red_1,payload.red_2,payload.blue_1,payload.blue_2))
        conn.commit()
    except Exception as exc:
        conn.rollback(); raise HTTPException(409, f"Match duplicado o inválido: {exc}") from exc
    mid=cur.lastrowid; conn.close()
    return one("SELECT * FROM matches WHERE id=?",(mid,))

@app.get("/api/matches")
def matches(): return rows("SELECT * FROM matches ORDER BY id DESC")

@app.get("/api/matches/{match_id}")
def match_detail(match_id:int):
    match=one("SELECT * FROM matches WHERE id=?",(match_id,))
    if not match: raise HTTPException(404,"Match no encontrado")
    match["observations"]=rows("SELECT * FROM observations WHERE match_id=? ORDER BY timestamp_start,id",(match_id,))
    return match

@app.post("/api/matches/{match_id}/observations")
def create_observation(match_id:int, payload:ObservationCreate):
    if not one("SELECT id FROM matches WHERE id=?",(match_id,)): raise HTTPException(404,"Match no encontrado")
    conn=connect()
    cur=conn.execute("INSERT INTO observations(match_id,team_number,alliance,position,action_type,value,phase,timestamp_start,timestamp_end,confidence,evidence_reference,model_id,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(match_id,payload.team_number,payload.alliance,payload.position,payload.action_type,json.dumps(payload.value,ensure_ascii=False) if payload.value is not None else None,payload.phase,payload.timestamp_start,payload.timestamp_end,payload.confidence,payload.evidence_reference,payload.model_id,payload.status,now()))
    conn.commit(); oid=cur.lastrowid; conn.close()
    return one("SELECT * FROM observations WHERE id=?",(oid,))

@app.get("/api/reviews")
def reviews(): return rows("SELECT * FROM observations WHERE status='needs_review' ORDER BY id")

@app.post("/api/reviews/{observation_id}/resolve")
def resolve(observation_id:int, payload:ReviewResolve):
    if not one("SELECT id FROM observations WHERE id=?",(observation_id,)): raise HTTPException(404,"Observación no encontrada")
    status={"approved":"confirmed","corrected":"confirmed","discarded":"discarded"}[payload.decision]
    corrected=json.dumps(payload.corrected_value,ensure_ascii=False) if payload.corrected_value is not None else None
    conn=connect()
    conn.execute("UPDATE observations SET status=?, value=COALESCE(?,value) WHERE id=?",(status,corrected,observation_id))
    conn.execute("INSERT INTO validation_reviews(observation_id,decision,corrected_value,notes,created_at) VALUES(?,?,?,?,?)",(observation_id,payload.decision,corrected,payload.notes,now()))
    conn.commit(); conn.close()
    return one("SELECT * FROM observations WHERE id=?",(observation_id,))

@app.get("/api/teams")
def teams(): return rows("SELECT team_number, COUNT(*) observations, AVG(confidence) confidence FROM observations WHERE team_number IS NOT NULL GROUP BY team_number ORDER BY team_number")
@app.get("/api/rankings")
def rankings(): return team_rankings()
@app.post("/api/exports")
def exports(): return export_all()
@app.get("/api/system/metrics")
def metrics(): return {"status":status(),"providers":providers()}
