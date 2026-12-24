@echo off
setlocal
cd /d "D:\Programming\Development\playnite-shelf"

set "EXPORT_FILE=D:\Programming\Development\playnite-shelf\sync\playnite-library.json"
set "MEDIA_ROOT=%APPDATA%\Playnite\library\files"
set "STAMP_FILE=D:\Programming\Development\playnite-shelf\sync\.last_export_ts"

if not exist "%EXPORT_FILE%" (
  echo Export file missing: %EXPORT_FILE%
  exit /b 1
)

for /f "delims=" %%T in ('powershell -NoProfile -Command "(Get-Item '%EXPORT_FILE%').LastWriteTimeUtc.Ticks"') do set "CUR_TS=%%T"
set "PREV_TS="
if exist "%STAMP_FILE%" set /p PREV_TS=<"%STAMP_FILE%"

if "%CUR_TS%"=="%PREV_TS%" (
  echo Timestamp unchanged - skipping build.
  exit /b 0
)

python .\sync\build_library.py --input "%EXPORT_FILE%" --media-root "%MEDIA_ROOT%" --out-dir ".\web\dist-local"
if errorlevel 1 exit /b %errorlevel%

> "%STAMP_FILE%" echo %CUR_TS%

git add .
git diff --cached --quiet
if errorlevel 1 (
  git commit -m "Auto-sync Playnite library"
  if errorlevel 1 exit /b %errorlevel%
  git push
  if errorlevel 1 exit /b %errorlevel%
) else (
  echo No changes to commit.
)