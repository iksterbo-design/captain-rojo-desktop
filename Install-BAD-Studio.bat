@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Install-BADStudio.ps1"
if errorlevel 1 (
  echo.
  echo B.A.D. Studio setup did not finish. Read the message above.
  pause
  exit /b 1
)
