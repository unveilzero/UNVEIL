@echo off
setlocal
title Update Odysseus Docker Deployment

pushd "%~dp0" >nul
rem After a pull
if "%~1"=="--pulled" goto :pulled

echo =========================================
echo Updating Odysseus Docker deployment
echo =========================================
echo.

where git >nul 2>nul
if errorlevel 1 (
  echo [!] Git was not found on PATH.
  echo     Install Git for Windows, then run this script again.
  goto :fail
)

where docker >nul 2>nul
if errorlevel 1 (
  echo [!] Docker was not found on PATH.
  echo     Start Docker Desktop, then run this script again.
  goto :fail
)

docker compose version >nul 2>nul
if errorlevel 1 (
  echo [!] Docker Compose is not available.
  echo     Update Docker Desktop, then run this script again.
  goto :fail
)

echo [+] Pulling latest code...
rem Carry on with the version of this script that was just pulled.
git pull --ff-only && .\update_windows.bat --pulled
goto :fail

:pulled
echo.
echo [+] Building the new version. The old version still runs...
docker compose build || goto :fail

echo.
echo [+] Copying the database to the backups folder...
if not exist backups mkdir backups || goto :fail
docker compose run --rm --no-deps -T -v "%CD%\backups:/backups" --entrypoint python odysseus docker/backup_database.py || goto :no_backup

echo.
echo [+] Starting the new version...
docker compose up -d || goto :fail

echo.
echo [+] Waiting for the app to answer. This can take some minutes...
set /a tries=0
:ask
docker compose exec -T odysseus python docker/app_answers.py >nul 2>nul && goto :answers
set /a tries+=1
if %tries% geq 150 goto :no_answer
timeout /t 2 /nobreak >nul
goto :ask

:answers
echo.
echo [+] Removing dangling Docker images...
docker image prune -f
if errorlevel 1 goto :fail

echo.
echo =========================================
echo The update is complete and the app answers.
echo =========================================
popd >nul
pause
exit /b 0

:no_backup
echo.
echo The database backup failed. The update stops here. The running app was not changed.
goto :fail

:no_answer
echo.
echo The app did not answer. The end of its log:
docker compose logs --no-color --tail 40 odysseus

:fail
echo.
echo Update failed. Check the message above and try again.
popd >nul
pause
exit /b 1
