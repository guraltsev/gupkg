@echo off
if defined GUPKG_IN_SCRIPT goto :main
set "GUPKG_IN_SCRIPT=1"
call "%~f0" %*
set "GUPKG_RC=%ERRORLEVEL%"
set "GUPKG_IN_SCRIPT="
rem A script a person starts waits for a key so its window stays readable; GUPKG_NO_PAUSE turns that off (tests, other scripts).
if not defined GUPKG_NO_PAUSE pause
exit /b %GUPKG_RC%
:main
rem Build gupkg from this working tree and install it on this machine; nothing is committed, tagged or uploaded.
rem   _scripts\install-local.cmd                 install in C:\opt; Windows asks for administrator rights
rem   _scripts\install-local.cmd --scope user    install for the current user
rem   _scripts\install-local.cmd --build-only    only build the ZIP in dist\local
rem The version is the declared one with a local number (1.1.23.local.1), so the next release replaces it.
rem To go back: gupkg switch gupkg ^<version^>
setlocal EnableExtensions
call "%~dp0_python.cmd" || exit /b %ERRORLEVEL%
pushd "%REPO_ROOT%"
%PY% tools\install_local.py %*
set "RESULT=%ERRORLEVEL%"
popd
exit /b %RESULT%
