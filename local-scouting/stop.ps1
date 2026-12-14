Get-Process python -ErrorAction SilentlyContinue | Where-Object {$_.Path -like "*Prueba scouting AI*\.venv\*"} | Stop-Process -Force
