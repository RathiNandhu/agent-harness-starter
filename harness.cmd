@echo off
rem harness.cmd - lets PowerShell and cmd run the same short commands: harness check
rem Runs the bash launcher "harness" under Git Bash. Deliberately NOT a bare "bash": on Windows that
rem can resolve to System32's WSL launcher, which stalls and fails when no WSL distro is installed.
setlocal
set "HARNESS_GITBASH=%ProgramFiles%\Git\bin\bash.exe"
if defined QA_BASH set "HARNESS_GITBASH=%QA_BASH%"
if defined HARNESS_BASH set "HARNESS_GITBASH=%HARNESS_BASH%"
if not exist "%HARNESS_GITBASH%" (
  echo harness: Git Bash not found at "%HARNESS_GITBASH%". Install Git for Windows, or set HARNESS_BASH to bash.exe. 1>&2
  exit /b 2
)
"%HARNESS_GITBASH%" "%~dp0harness" %*
exit /b %ERRORLEVEL%
