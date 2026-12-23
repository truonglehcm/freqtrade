@echo off
REM Show live order flow. Examples: flow   flow ETH   flow BTC --history 60
cd /d "%~dp0"
docker compose exec -T flow python /freqtrade/user_data/tools/flowctl.py %*
