@echo off
cd /d "%~dp0"

echo Starting BSE Catalyst Bot (live paper trading)...
start "BSE Catalyst Bot" cmd /k ".venv\Scripts\python -m src.main --mode live"

echo Starting BSE Desk UI on http://127.0.0.1:8000 ...
start "BSE Desk UI" cmd /k ".venv\Scripts\uvicorn dashboard.app:app --host 127.0.0.1 --port 8000"

timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8000"
