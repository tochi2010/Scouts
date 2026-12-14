# Local FTC scouting and video analysis

This folder contains the local FastAPI service and n8n workflow used to review match recordings with FFmpeg and Qwen3.5-4B. The service binds to `127.0.0.1`; videos and generated JSON stay on the PC. Import `n8n/ftc-scout-local-workflow.json` into a local n8n instance at `http://localhost:5678`.

## Requirements

- Windows, Python 3.11+, Node.js/npm, FFmpeg, and n8n.
- llama.cpp `llama-server` installed with WinGet. The launcher downloads Qwen3.5-4B-GGUF the first time it starts if the model cache is empty.

## Start the app

From this directory, run in PowerShell:

```powershell
.\install.ps1
.\start-all.ps1
```

The local scouting PWA is at `http://localhost:5173`, the API is at `http://127.0.0.1:8000`, and n8n is at `http://localhost:5678`. Set `RECORDINGS_DIR` in a local `.env` file to the folder that receives match videos. Keep `.env`, `API_KEYS.txt`, recordings, model files, and generated exports local; they are ignored by Git.

## n8n workflow

The exported workflow checks the folder every minute, queues each new stable recording, and polls until local analysis is complete. The first scan establishes a baseline and skips videos that were already there. Results are written under `exports/n8n_review/` as a match summary and per-robot JSON files. No API key is required for Qwen.

## Qwen desktop helper

`automations/qwen_computer_use.py` is an experimental, user-supervised helper for Gemini Web. Install its optional dependencies with:

```powershell
.\.venv\Scripts\python.exe -m pip install -r automations\requirements-computer-use.txt
```

It proposes visible clicks and text based on Qwen's screenshot reading and asks before each action. It does not upload or submit videos; those actions stay manual. See [`automations/COMPUTER_USE.md`](automations/COMPUTER_USE.md).

## Review and limits

FFmpeg samples one frame every three seconds and Qwen analyses frames in short windows. This can miss actions between samples, robot identification may be uncertain, and every result needs human review against the original video.
