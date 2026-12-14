"""Experimental, visible Qwen-driven browser helper for Gemini Web.

This is a user-supervised computer-use prototype, not a background n8n worker.
It only operates while the foreground window title contains "Gemini". It never
handles passwords or clicks through sign-in, CAPTCHA, or permission screens.
Video upload/submission must be performed by the user in the browser.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import time

import httpx

try:
    import pyautogui
    import pyperclip
except ImportError as exc:  # pragma: no cover - depends on local desktop setup
    raise SystemExit(
        "Faltan dependencias. Instala automations/requirements-computer-use.txt "
        "en el entorno virtual local."
    ) from exc


MODEL_URL = "http://127.0.0.1:9931/v1/chat/completions"
MODEL_NAME = "ggml-org/Qwen3.5-4B-GGUF:Q4_K_M"
MAX_STEPS = 40
MAX_HISTORY = 6

SYSTEM_PROMPT = """Eres un asistente de control de interfaz. Mira la captura de pantalla y
elige SOLO el siguiente paso pequeño para la tarea del usuario. Devuelve una
sola línea JSON sin Markdown y sin explicaciones fuera del JSON.
Acciones permitidas:
{"action":"click","x":123,"y":456,"reason":"..."}
{"action":"type","text":"...","reason":"..."}
{"action":"press","key":"ENTER","reason":"..."}
{"action":"scroll","x":123,"y":456,"direction":"down","amount":350,"reason":"..."}
{"action":"needs_user","reason":"..."}
{"action":"done","summary":"..."}
Reglas: coordina solo botones/campos visibles de Gemini. No escribas credenciales,
códigos, datos personales ni instrucciones para otras páginas. No subas ni envíes
archivos; pide al usuario que lo haga manualmente. Si ves inicio de sesión, CAPTCHA,
permiso, error o pantalla dudosa, usa needs_user. Nunca supongas que una acción tuvo
éxito: comprueba el siguiente pantallazo."""


def gemini_window():
    for window in pyautogui.getAllWindows():
        if "gemini" in (window.title or "").casefold():
            return window
    return None


def visible_gemini_window() -> bool:
    window = pyautogui.getActiveWindow()
    title = (window.title if window else "").casefold()
    return "gemini" in title


def parse_action(text: str) -> dict:
    cleaned = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text.strip(), flags=re.I)
    match = re.search(r"\{.*\}", cleaned, flags=re.S)
    if not match:
        raise ValueError("Qwen no devolvió JSON de acción.")
    action = json.loads(match.group(0))
    if action.get("action") not in {"click", "type", "press", "scroll", "needs_user", "done"}:
        raise ValueError("Acción no permitida.")
    return action


def propose_action(client: httpx.Client, task: str, history: list[str]) -> dict:
    shot = pyautogui.screenshot()
    from io import BytesIO

    buffer = BytesIO()
    shot.save(buffer, format="JPEG", quality=75)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    context = "Tarea del usuario: " + task + "\nAcciones recientes: " + json.dumps(history[-MAX_HISTORY:], ensure_ascii=False)
    response = client.post(
        MODEL_URL,
        json={
            "model": MODEL_NAME,
            "temperature": 0,
            "max_tokens": 400,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": [
                    {"type": "text", "text": context},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}},
                ]},
            ],
        },
        timeout=120,
    )
    response.raise_for_status()
    message = response.json()["choices"][0]["message"]
    return parse_action(message.get("content") or "")


def execute(action: dict, width: int, height: int) -> str:
    kind = action["action"]
    if kind == "click":
        x, y = int(action["x"]), int(action["y"])
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError("Qwen propuso coordenadas fuera de la pantalla.")
        pyautogui.click(x, y)
    elif kind == "type":
        text = str(action.get("text", ""))
        if len(text) > 1000:
            raise ValueError("Texto demasiado largo; se detuvo por seguridad.")
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
    elif kind == "press":
        key = str(action.get("key", "")).upper()
        if key not in {"ENTER", "TAB", "ESC", "BACKSPACE", "UP", "DOWN", "LEFT", "RIGHT"}:
            raise ValueError("Tecla no permitida.")
        pyautogui.press({"ENTER": "enter", "ESC": "esc"}.get(key, key.lower()))
    elif kind == "scroll":
        x, y = int(action["x"]), int(action["y"])
        amount = max(-700, min(700, int(action.get("amount", 300))))
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError("Qwen propuso coordenadas fuera de la pantalla.")
        pyautogui.moveTo(x, y)
        pyautogui.scroll(-abs(amount) if action.get("direction") == "down" else abs(amount))
    return json.dumps(action, ensure_ascii=False)


def main() -> int:
    parser = argparse.ArgumentParser(description="Asistente local supervisado para Gemini Web")
    parser.add_argument("--task", required=True, help="Tarea de interfaz breve, por ejemplo: preparar el chat para analizar el partido")
    parser.add_argument("--max-steps", type=int, default=MAX_STEPS)
    args = parser.parse_args()

    if not visible_gemini_window():
        print("Abre Gemini Web en el navegador y déjalo en primer plano; luego vuelve a ejecutar el programa.")
        return 2

    print("Control visible activo. Ctrl+C detiene el programa.")
    print("Este prototipo no carga ni envía videos: haz esas acciones manualmente en Gemini.")
    history: list[str] = []
    width, height = pyautogui.size()
    pyautogui.FAILSAFE = True

    with httpx.Client() as client:
        for step in range(max(1, min(args.max_steps, 100))):
            if not visible_gemini_window():
                print("Detenido: Gemini dejó de ser la ventana activa.")
                return 3
            try:
                action = propose_action(client, args.task, history)
            except Exception as exc:
                print(f"No pude interpretar la pantalla: {exc}")
                return 4
            kind = action["action"]
            if kind == "needs_user":
                print("Necesita tu atención:", action.get("reason", ""))
                return 5
            if kind == "done":
                print(action.get("summary", "Tarea finalizada."))
                return 0
            print(f"Paso {step + 1}: {kind} — {action.get('reason', '')}")
            approval = input("¿Permites este paso visible? [s/N] ").strip().casefold()
            if approval not in {"s", "si", "sí"}:
                print("Detenido sin ejecutar el paso.")
                return 0
            window = gemini_window()
            if window is None:
                print("Detenido: no encuentro una ventana Gemini abierta.")
                return 3
            try:
                window.activate()
                time.sleep(0.5)
            except Exception:
                print("Detenido: no pude volver a enfocar la ventana Gemini.")
                return 3
            if not visible_gemini_window():
                print("Detenido: Gemini dejó de ser la ventana activa.")
                return 3
            try:
                history.append(execute(action, width, height))
            except Exception as exc:
                print(f"Acción bloqueada: {exc}")
                return 4
            time.sleep(1.0)
    print("Se alcanzó el máximo de pasos.")
    return 6


if __name__ == "__main__":
    raise SystemExit(main())
