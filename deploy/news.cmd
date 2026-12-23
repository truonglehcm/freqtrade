@echo off
REM Show recent news, active pauses and the next macro events. Examples: news   news --json   news --log 50
cd /d "%~dp0"
docker compose exec -T news python /freqtrade/user_data/tools/newsctl.py %*
