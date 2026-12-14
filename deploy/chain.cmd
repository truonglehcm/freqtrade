@echo off
REM Show on-chain token flow. Examples: chain   chain BTW   chain GRVT --json
cd /d "%~dp0"
docker compose exec -T chain python /freqtrade/user_data/tools/chainctl.py %*
