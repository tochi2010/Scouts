import shutil
import subprocess
import threading
from tempfile import TemporaryDirectory
from collections import deque
from pathlib import Path
from datetime import datetime
from backend.config import ROOT, settings
from capture.signal_scout import PROFILE, SignalScout, monitor, segment_command

class CaptureService:
    def __init__(self):
        self.process: subprocess.Popen | None = None
        self.ffmpeg: subprocess.Popen | None = None
        self.url: str | None = None
        self.output: Path | None = None
        self.started_at: datetime | None = None
        self.logs = deque(maxlen=100)
        self.detector_thread = None
        self.preview = None
        self.signal_mode = False
        self.detector = None

    def log(self, message: str):
        self.logs.append({"time": datetime.now().isoformat(timespec="seconds"), "message": message})

    def display_path(self, path: Path | None):
        if not path: return None
        try: return str(path.relative_to(ROOT))
        except ValueError: return str(path)

    def start(self, url: str, name: str = "live", signal_mode: bool = False, event=None) -> dict:
        if not shutil.which("streamlink"): raise RuntimeError("Streamlink no está instalado")
        if not shutil.which("ffmpeg"): raise RuntimeError("FFmpeg no está instalado; instala FFmpeg antes de capturar")
        if ((self.ffmpeg and self.ffmpeg.poll() is None)
                or (self.detector_thread and self.detector_thread.is_alive())):
            raise RuntimeError("Ya hay una captura activa; detenla antes de iniciar otra")
        if signal_mode and not PROFILE.is_file():
            raise RuntimeError("Falta calibrar la trompeta y el marcador")
        detector = SignalScout() if signal_mode else None
        self.detector = detector
        name = "".join(ch for ch in name if ch.isalnum() or ch in "-_")[:60] or "live"
        output = ROOT / settings.recordings_dir / f"{name}_{datetime.now():%Y%m%d_%H%M%S}.ts"
        self.signal_mode = signal_mode
        self.preview = None
        self.process = subprocess.Popen(
            ["streamlink", "--retry-streams", "5", "--retry-max", "3",
             "--stream-segment-attempts", "5", "--stdout", url, "best"], stdout=subprocess.PIPE,
        )
        scratch = TemporaryDirectory(prefix="scout-live-") if signal_mode else None
        try:
            command = segment_command("pipe:0") if signal_mode else ["ffmpeg", "-i", "pipe:0", "-c", "copy", str(output)]
            self.ffmpeg = subprocess.Popen(command, stdin=self.process.stdout, cwd=scratch.name if scratch else None)
        except OSError:
            self.process.terminate()
            if scratch:
                scratch.cleanup()
            raise
        finally:
            self.process.stdout.close()
        self.url, self.output = url, None if signal_mode else output
        self.started_at = datetime.now()
        self.log(f"Captura iniciada: {url}")
        if signal_mode:
            def work():
                try:
                    monitor(self.ffmpeg, Path(scratch.name), detector, url, self.log,
                            on_clip=lambda clip: setattr(self, "output", clip),
                            on_preview=lambda frame: setattr(self, "preview", frame), event=event)
                except Exception as exc:
                    self.log(f"Detector detenido: {exc}")
                    if self.process.poll() is None:
                        self.process.terminate()
                    if self.ffmpeg.poll() is None:
                        self.ffmpeg.terminate()
                        self.ffmpeg.wait()
                finally:
                    self.preview = None
                    scratch.cleanup()
            self.log("Escuchando trompeta y buscando resultados en este equipo.")
            self.detector_thread = threading.Thread(target=work, daemon=True)
            self.detector_thread.start()
        else:
            self.log(f"Guardando vídeo en {self.display_path(output)}")
        return {"url": url, "output": self.display_path(self.output), "pid": self.ffmpeg.pid,
                "status": "LISTENING" if signal_mode else "RECORDING"}

    def stop(self) -> dict:
        if self.process and self.process.poll() is None: self.process.terminate()
        if not self.signal_mode and self.ffmpeg and self.ffmpeg.poll() is None: self.ffmpeg.terminate()
        self.log("Captura detenida por el usuario")
        return {"status": "STOPPED", "url": self.url, "output": self.display_path(self.output)}

    def status(self) -> dict:
        active = bool(self.ffmpeg and self.ffmpeg.poll() is None)
        size = self.output.stat().st_size if self.output and self.output.exists() else 0
        status = ("LISTENING" if self.signal_mode else "RECORDING") if active else "IDLE"
        if active and self.detector and self.detector.playing_since is not None:
            status = "IN_MATCH"
        return {"active": active, "status": status, "url": self.url, "output": self.display_path(self.output), "bytes": size, "started_at": self.started_at.isoformat() if self.started_at else None, "logs": list(self.logs), "preview_ready": bool(self.preview or size)}

capture_service = CaptureService()
