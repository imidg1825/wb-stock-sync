@echo off
setlocal
cd /d "%~dp0" || exit /b 1

if not exist "requirements-lock.txt" (
    echo [ERROR] requirements-lock.txt not found.
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
    if errorlevel 1 (
        echo [ERROR] Python 3.11 or newer is required.
        exit /b 1
    )

    echo [INFO] Creating the .venv environment...
    python -m venv .venv
    if errorlevel 1 goto error
)

set "PYTHON=.venv\Scripts\python.exe"

"%PYTHON%" -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
    echo [ERROR] The Python version in .venv is not supported.
    exit /b 1
)

"%PYTHON%" -c "import importlib.metadata as m; from pathlib import Path; r=[s.strip().split('==',1) for s in Path('requirements-lock.txt').read_text().splitlines() if s.strip()]; d={x.metadata['Name'].lower().replace('_','-'):x.version for x in m.distributions()}; raise SystemExit(0 if all(d.get(n.lower().replace('_','-'))==v for n,v in r) else 1)" >nul 2>&1

if errorlevel 1 (
    echo [INFO] Installing locked dependencies...
    "%PYTHON%" -m pip install -r requirements-lock.txt
    if errorlevel 1 goto error
)

"%PYTHON%" -m wb_stock_sync %*
exit /b %ERRORLEVEL%

:error
echo [ERROR] Could not prepare the virtual environment or install dependencies.
exit /b 1
