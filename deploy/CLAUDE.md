# Working with the running Freqtrade bot

The owner (truongle) writes in Vietnamese; answer in Vietnamese.
This folder runs Freqtrade in Docker. Talk to the bot only through `./bot` (Windows PowerShell: `.\bot`),
which calls the bot's REST API inside the container. Never print or copy values from `.env`.

## Read-only (do freely)
```
./bot show_config     # dry_run true/false, stake, max_open_trades, strategy
./bot status          # open trades
./bot profit | ./bot daily | ./bot performance | ./bot balance
./bot whitelist       # pairs the bot is watching
./bot pair_candles GRVT/USDT:USDT 5m    # recent candles + strategy indicators for analysis
./bot logs            # recent bot log lines
```

## Actions (change the bot)
```
./bot forceenter GRVT/USDT:USDT long stake_amount=20   # or: short
./bot forceexit <trade_id>        # or: ./bot forceexit all
./bot stopbuy                     # stop new entries, keep managing open trades
./bot start | ./bot stop
```
- Check `./bot show_config` first. In dry-run you may act when the owner asks.
- In live mode (`dry_run: false`) the tool refuses actions unless `--confirm` is added. Add it only after
  the owner approved that exact action (pair, size, trade id) in this conversation. Never on your own idea.
- Never change `DRY_RUN`, API keys, stake or max open trades in `.env` without the owner asking.
- Bot trades Binance USDT-M futures (isolated, leverage from LEVERAGE, max 3x). Pairs use the XXX/USDT:USDT format.
- Keep stake_amount at or below the configured STAKE_AMOUNT unless the owner says otherwise.

## Bot on a VPS
Run the same commands over SSH: `ssh <user>@<vps> "cd freqtrade/deploy && ./bot status"`.
