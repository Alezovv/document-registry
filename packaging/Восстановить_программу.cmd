@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion

set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
set "DRIVE_URL=__UPDATE_DRIVE_FOLDER_URL__"

if exist "%APP_DIR%\updater\DocumentRegistryUpdater.exe" goto :run_updater

echo ==============================================================
echo DocumentRegistry — восстановление программы
echo ==============================================================
echo.
if exist "%APP_DIR%\data\requests.db" goto :has_db
echo [INFO] Пользовательская папка: "%APP_DIR%\data"
goto :after_db_check

:has_db
echo [OK] База данных (data\requests.db) и ваши PDF-документы на месте.

:after_db_check
echo.
echo Файл "%APP_DIR%\updater\DocumentRegistryUpdater.exe" не найден
echo ^(возможно, он был удалён или помещён в карантин антивирусом^).
echo.
echo Нажмите любую клавишу, чтобы открыть «Журнал защиты Windows»
echo для восстановления файлов из карантина и страницу обновлений...
pause >nul

start "" "windowsdefender://threat"
set "UNCONFIGURED_TAG=__UPDATE_DRIVE_FOLDER"
set "UNCONFIGURED_TAG=%UNCONFIGURED_TAG%_URL__"
if "%DRIVE_URL%"=="" goto :no_url
if "%DRIVE_URL%"=="%UNCONFIGURED_TAG%" goto :no_url
start "" "%DRIVE_URL%"
exit /b 0

:run_updater
start "" "%APP_DIR%\updater\DocumentRegistryUpdater.exe" --repair --target "%APP_DIR%"
exit /b 0

:no_url
echo.
echo Ссылка на папку обновлений не задана в этом комплекте.
echo Скачайте свежий portable-архив у администратора и распакуйте его
echo с сохранением ваших папок data\, backups\ и models\.
pause >nul
exit /b 0
