# Control local supervisado con Qwen

`qwen_computer_use.py` es un prototipo para que Qwen interprete una captura de
Gemini Web y proponga un clic, una escritura o un desplazamiento. La automatización
solo se ejecuta con una ventana cuyo título contiene “Gemini”, y pide aprobación
antes de cada acción. Si aparece un inicio de sesión, CAPTCHA o permiso, se detiene.

Por seguridad, este prototipo no carga ni envía videos: inicia sesión tú mismo,
adjunta el video y envía el prompt desde Gemini. Los archivos que subas se envían
a Google. Gemini web limita la duración de video según el tipo de cuenta; consulta
la ayuda oficial antes de procesar partidos completos.

## Preparar

En PowerShell, desde la carpeta del proyecto:

```powershell
.\.venv\Scripts\python.exe -m pip install -r automations\requirements-computer-use.txt
```

Abre Gemini Web, inicia sesión manualmente y déjalo visible. Con Qwen local
encendido, inicia el asistente:

```powershell
.\.venv\Scripts\python.exe automations\qwen_computer_use.py --task "Escribe un prompt para analizar el video de scouting adjunto y pedir un JSON por robot"
```

Revisa cada acción y responde `s` para permitirla o `n` para detenerla. Mueve el
cursor a la esquina superior izquierda para activar el freno de emergencia de
PyAutoGUI, o usa `Ctrl+C` en la consola.

El modelo puede interpretar mal controles o coordenadas. Revisa la pantalla antes
de aprobar cada paso. La salida no se descarga ni se convierte automáticamente
en JSON en esta primera versión.
