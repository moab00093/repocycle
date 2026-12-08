@echo off
setlocal enableextensions

REM === DEFAULTS (overridden by config.json) ===
set "CFG_FILE=%~dp0config.json"
set "MODEL_KEY=minicpm5-2b"
set "MODEL_ID=minicpm5-2b"
set "PORT=1234"
set "CTX=32768"
set "EVAL_BATCH=512"
set "GPU=max"

REM 0. Python must be on PATH (pythonw launches the UI, python is used for checks)
where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] python not found in PATH.
    pause
    exit /b 1
)
where pythonw >nul 2>&1
if errorlevel 1 (
    echo [ERROR] pythonw not found in PATH.
    pause
    exit /b 1
)

REM Read model, port, context_length, eval_batch_size from config.json
if exist "%CFG_FILE%" (
    for /f "usebackq tokens=1* delims==" %%A in (`python -c "import json,os,urllib.parse; c=json.load(open(os.environ['CFG_FILE'],encoding='utf-8-sig')); u=urllib.parse.urlparse(c.get('llm_url','http://127.0.0.1:1234/v1/chat/completions')); m=str(c.get('model','minicpm5-2b')).strip(); print('MODEL_ID='+m); print('MODEL_KEY='+(m if m.lower()!='auto' else os.environ['MODEL_KEY'])); print('CTX='+str(int(c.get('context_length',32768)))); print('EVAL_BATCH='+str(int(c.get('eval_batch_size',512)))); print('PORT='+str(u.port or 1234))"`) do set "%%A=%%B"
)

REM 1. Locate LM Studio CLI (lms.exe)
set "LMS="
for /f "delims=" %%I in ('where lms 2^>nul') do if not defined LMS set "LMS=%%I"
if not defined LMS if exist "%USERPROFILE%\.lmstudio\bin\lms.exe" set "LMS=%USERPROFILE%\.lmstudio\bin\lms.exe"

if not defined LMS (
    echo [ERROR] LM Studio CLI ^(lms.exe^) not found.
    pause
    exit /b 1
)
set "LMS_EXE=%LMS%"

echo [1/4] Starting LM Studio headless daemon...
call "%LMS%" daemon up >nul 2>&1

echo [2/4] Starting LM Studio API server on port %PORT%...
call "%LMS%" server start --port %PORT%
if errorlevel 1 (
    echo [ERROR] Failed to start LM Studio server.
    pause
    exit /b 1
)

REM Wait until the HTTP API actually answers (up to ~20 s)
set /a TRIES=0
:wait_api
python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:%PORT%/v1/models', timeout=2)" >nul 2>&1
if not errorlevel 1 goto api_ready
set /a TRIES+=1
if %TRIES% GEQ 20 (
    echo [ERROR] LM Studio API did not respond on port %PORT%.
    pause
    exit /b 1
)
timeout /t 1 /nobreak >nul
goto wait_api
:api_ready

echo [3/4] Checking loaded model in memory...
python -c "import json,os,subprocess,sys; d=json.loads(subprocess.check_output([os.environ['LMS_EXE'],'ps','--json'])); sys.exit(0 if any(m.get('identifier')=='%MODEL_ID%' or m.get('modelKey')=='%MODEL_KEY%' for m in d) else 1)" 2>nul
if errorlevel 1 (
    echo Loading "%MODEL_KEY%" ^(ctx=%CTX%, eval_batch_size=%EVAL_BATCH%^)...
    python -c "import json,os,urllib.request; body=json.dumps({'model':os.environ['MODEL_KEY'],'context_length':int(os.environ['CTX']),'eval_batch_size':int(os.environ['EVAL_BATCH']),'echo_load_config':True}).encode('utf-8'); req=urllib.request.Request(f'http://127.0.0.1:{os.environ[\"PORT\"]}/api/v1/models/load',data=body,headers={'Content-Type':'application/json'}); r=urllib.request.urlopen(req,timeout=120); res=json.loads(r.read().decode('utf-8')); print('Loaded:',res.get('instance_id'),res.get('load_config',{}))" 2>nul
    if errorlevel 1 (
        echo REST load unavailable, falling back to lms load ^(ctx=%CTX%, gpu=%GPU%^)...
        call "%LMS%" load "%MODEL_KEY%" --gpu %GPU% --context-length %CTX% --parallel 1 --identifier "%MODEL_ID%" -y
        if errorlevel 1 (
            echo.
            echo [ERROR] Could not load "%MODEL_KEY%". Your downloaded model keys:
            call "%LMS%" ls
            pause
            exit /b 1
        )
    )
) else (
    echo "%MODEL_ID%" already loaded.
)

echo [4/4] Launching Repo Cycle...
start "" pythonw "%~dp0repo_cycle.py"
exit /b 0