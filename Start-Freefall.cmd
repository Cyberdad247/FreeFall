@echo off
setlocal
title Freefall (OpenRouter)
cd /d "%~dp0"

if "%OPENROUTER_API_KEY%"=="" (
    for /f "tokens=2,*" %%A in ('reg query "HKCU\Environment" /v OPENROUTER_API_KEY 2^>nul ^| findstr /i "OPENROUTER_API_KEY"') do set "OPENROUTER_API_KEY=%%B"
)
if "%OPENROUTER_API_KEY%"=="" (
    echo [Error] OPENROUTER_API_KEY is not set in this window.
    echo Close and reopen after setting it in Windows User Environment Variables.
    pause
    exit /b 1
)

:menu
cls
echo ============================================
echo   Freefall v0.2.0  (OpenRouter connected)
echo   Model: openrouter:google/gemini-3.1-flash-lite
echo   Decider: structured:openrouter:google/gemini-3.1-flash-lite
echo ============================================
echo.
echo   1. Run a task (Dry-run - safe, clicks nothing)
echo   2. Run a task (Live - full access, no prompts, Esc x2 stops)
echo   3. Start local brain server (for freefall-windows)
echo   4. Run freefall doctor
echo   5. Exit
echo.
set /p choice="Select an option [1-5]: "

if "%choice%"=="1" goto dryrun
if "%choice%"=="2" goto live
if "%choice%"=="3" goto serve
if "%choice%"=="4" goto doctor
if "%choice%"=="5" exit /b 0
goto menu

:dryrun
echo.
set /p task="What should Freefall plan? "
if "%task%"=="" goto menu
echo.
".venv\Scripts\freefall.exe" run --dry-run --fps 6 --max-turns 8 --provider openrouter:google/gemini-3.1-flash-lite --decider structured:openrouter:google/gemini-3.1-flash-lite --text "%task%"
echo.
pause
goto menu

:live
echo.
set /p task="What should Freefall do? (Esc twice stops immediately) "
if "%task%"=="" goto menu
echo.
".venv\Scripts\freefall.exe" run --live --yes-live --no-confirm --fps 6 --max-turns 25 --provider openrouter:google/gemini-3.1-flash-lite --decider structured:openrouter:google/gemini-3.1-flash-lite --text "%task%"
echo.
pause
goto menu

:serve
echo.
echo Starting Freefall brain on ws://127.0.0.1:8765/v1/session ...
echo In another terminal run: freefall-windows --text "your task" --mode dry-run
echo Press Ctrl+C to stop.
echo.
".venv\Scripts\freefall.exe" serve --provider openrouter:google/gemini-3.1-flash-lite --decider structured:openrouter:google/gemini-3.1-flash-lite
echo.
pause
goto menu

:doctor
echo.
".venv\Scripts\freefall.exe" doctor
echo.
pause
goto menu
