@echo off
REM Show on-chain token flow. Examples: chain   chain XYZ   chain XYZ --json
cd /d "%~dp0"
docker compose exec -T chain python /freqtrade/user_data/tools/chainctl.py %*
