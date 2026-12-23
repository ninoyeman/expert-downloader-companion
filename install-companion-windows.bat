@echo off
setlocal EnableExtensions
echo Installation du companion Expert_Downloader (Windows)
echo.

rem Dossier personnel : ne demande pas de droits administrateur.
set "INSTALL_DIR=%LOCALAPPDATA%\Expert_Downloader\companion"
if not exist "%INSTALL_DIR%" (
  mkdir "%INSTALL_DIR%"
  if errorlevel 1 (
    echo Impossible de creer "%INSTALL_DIR%".
    pause
    exit /b 1
  )
)

set "SOURCE=%~dp0com.nino.downloadhelper.py"
if not exist "%SOURCE%" (
  echo Fichier com.nino.downloadhelper.py introuvable a cote du .bat
  pause
  exit /b 1
)

copy /Y "%SOURCE%" "%INSTALL_DIR%\com.nino.downloadhelper.py" >nul
if errorlevel 1 (
  echo Copie du companion impossible.
  pause
  exit /b 1
)

rem Firefox ne sait pas lancer directement un .py sous Windows : on passe par
rem un petit lanceur .cmd, et le manifeste pointe vers ce lanceur.
set "PY_CMD="
where py >nul 2>nul
if not errorlevel 1 set "PY_CMD=py -3"
if not defined PY_CMD (
  where python >nul 2>nul
  if not errorlevel 1 set "PY_CMD=python"
)
if not defined PY_CMD (
  echo Python 3 est introuvable.
  echo Installez-le depuis https://www.python.org/downloads/windows/ en cochant
  echo "Add Python to PATH", puis relancez ce script.
  pause
  exit /b 1
)
%PY_CMD% --version >nul 2>nul
if errorlevel 1 (
  echo Le lanceur Python trouve ne fonctionne pas. Installez Python 3 depuis python.org.
  pause
  exit /b 1
)

set "HOST_PY=%INSTALL_DIR%\com.nino.downloadhelper.py"
> "%INSTALL_DIR%\com.nino.downloadhelper.cmd" echo @echo off
>> "%INSTALL_DIR%\com.nino.downloadhelper.cmd" echo %PY_CMD% "%HOST_PY%" %%*

rem Manifeste : chemin RELATIF au manifeste (accepte par Firefox sous Windows).
rem Cela evite tout probleme d'echappement des antislashes.
set "MANIFEST=%INSTALL_DIR%\com.nino.downloadhelper.json"
(
  echo {
  echo   "name": "com.nino.downloadhelper",
  echo   "description": "Companion pour Expert_Downloader",
  echo   "path": "com.nino.downloadhelper.cmd",
  echo   "type": "stdio",
  echo   "allowed_extensions": ["{d8ce70ff-457f-4bba-82ed-5f172228b319}"]
  echo }
) > "%MANIFEST%"
if not exist "%MANIFEST%" (
  echo Impossible d'ecrire le manifeste.
  pause
  exit /b 1
)

rem Depuis Firefox 64, sous Windows, Firefox ne lit PAS un manifeste simplement
rem pose dans un dossier : il faut une cle de registre (utilisateur courant)
rem dont la valeur par defaut est le chemin absolu du manifeste.
reg add "HKCU\Software\Mozilla\NativeMessagingHosts\com.nino.downloadhelper" /ve /t REG_SZ /d "%MANIFEST%" /f >nul
if errorlevel 1 (
  echo Impossible d'enregistrer le companion dans le registre Windows.
  pause
  exit /b 1
)

where ffmpeg >nul 2>nul
if errorlevel 1 (
  echo.
  echo ATTENTION : ffmpeg n'est pas trouve dans le PATH.
  echo Le companion cherche aussi les emplacements WinGet, Scoop et Chocolatey.
  echo Sinon installez-le, par exemple : winget install Gyan.FFmpeg
)

echo.
echo Companion installe dans :
echo   %INSTALL_DIR%
echo Cle de registre : HKCU\Software\Mozilla\NativeMessagingHosts\com.nino.downloadhelper
echo.
echo Redemarrez Firefox. Verifiez ensuite dans l'extension :
echo Parametres et aide - Verifier le companion.
echo.
echo Pour desinstaller :
echo   reg delete "HKCU\Software\Mozilla\NativeMessagingHosts\com.nino.downloadhelper" /f
echo   rmdir /s "%INSTALL_DIR%"
pause
