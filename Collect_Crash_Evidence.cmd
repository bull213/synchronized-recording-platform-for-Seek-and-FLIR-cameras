@echo off
rem Collect logs, Windows crash events and the crashed take's reports into a zip on the Desktop.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\collect_crash_evidence.ps1" %*
pause
