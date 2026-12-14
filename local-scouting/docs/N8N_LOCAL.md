# Análisis local de scouting con n8n y Qwen

n8n revisa cada minuto la carpeta configurada en `RECORDINGS_DIR` mediante el endpoint local `GET /api/automation/discover-recordings`. Al detectar un archivo de video nuevo y estable, separa cada grabación, la envía a `POST /api/recordings/{id}/analyze-local` y consulta `GET /api/recordings/{id}/status` hasta que termine.

La app local usa FFmpeg para extraer un fotograma cada 3 segundos y Qwen3.5-4B, servido por llama.cpp en `127.0.0.1:9931`, para analizar ventanas de hasta ocho fotogramas. Se guardan un JSON consolidado y JSON por robot distinguible en `exports/n8n_review/`; observaciones inciertas permanecen como `null` y requieren revisión humana.

Los videos permanecen en el equipo. El workflow no necesita una API key ni un webhook público. n8n corre en `http://localhost:5678` y el backend en `http://127.0.0.1:8000`.

En la primera ejecución, el escáner crea una línea base y omite grabaciones que ya existían. A partir de ahí procesa archivos nuevos con extensiones `.mp4`, `.mkv`, `.mov`, `.webm`, `.avi`, `.m4v`, `.mpeg`, `.mpg` y `.ts`. El progreso y los resultados se consultan desde el historial de ejecuciones de n8n y la carpeta de exportación local.

El muestreo puede omitir acciones que sucedan entre fotogramas; las marcas de tiempo y evidencias deben revisarse contra el video original.
