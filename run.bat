@echo off
cd /d "%~dp0"
title MiyoQian
uv run python main.py serve --open-browser
pause
