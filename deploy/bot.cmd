@echo off
REM Talk to the running bot through its REST API. Example: bot status
cd /d "%~dp0"
docker compose exec -T freqtrade python /freqtrade/user_data/tools/ftctl.py %*
