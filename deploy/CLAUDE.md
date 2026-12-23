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
./bot pair_candles ETH/USDT:USDT 5m    # recent candles + strategy indicators for analysis
./bot logs            # recent bot log lines
```

## Live order flow (do freely)
```
./flow                      # all pairs: flow score, regime, CVD, whales, liquidations, OI, funding, book
./flow ETH                 # one pair + last whale trades and liquidations
./flow BTC --history 60     # last 60 one-minute snapshots
./flow ETH --json          # every field
```
- flow_score in [-1, 1]: positive = buyers in control (taker CVD, whale trades, book imbalance, liquidations).
- regime: PUMP_NEW_LONGS, SHORT_SQUEEZE, DISTRIBUTION (price up but takers/whales selling, typical of a
  team unloading), DUMP_NEW_SHORTS, LONG_FLUSH, ACCUMULATION, NEUTRAL.
- When analysing, combine ./flow with `./bot pair_candles <pair> 5m`, state the numbers you rely on, and
  say when data is stale. This is market microstructure; on-chain wallets are covered by ./chain.
- `./flow ETH --json` has a `risk` block: the "premium + OI" crash-risk rule (alert only, never a trade).

## On-chain token flow (do freely)
```
./chain              # per token: exchange deposits/withdrawals net over 1h/6h/24h, recent notable transfers
./chain XYZ --json   # every field
```
- No tokens are configured while the bot trades BTC/ETH (native coins), so `./chain` shows nothing and the gate is off.
- Labels live in `user_data/chain_watch.json` (`watch` = team/top-holder wallets, `pools`, `exchanges`).
  When the owner gives you wallet addresses to follow, add them there; the container reloads on its own.
- A deposit to an exchange means tokens are ready to sell, not that they were sold. Say so.
- The chain container finds the insider wallets by itself (history scan at start and daily) and watches them.
  `./chain scan XYZ` prints the full scan report (read-only, slow the first time).
- `./chain XYZ --json` has a `signal` block. FlowStrategy obeys it: `block_long` = no new longs and open longs
  are closed; `block_short` = no new shorts. Mention it when explaining why the bot did or did not trade.

## Live news (do freely)
```
./news             # active entry pauses, next CPI/FOMC, recent headlines about the traded coins
./news --log 50    # every logged headline with its score and the prices at that moment
./news --json      # raw state
./news --score     # grade of Claude's blind 24h forecasts so far (they never trade)
./news --backtest  # exam on past news: cost estimate only. Adding --run spends the owner's API money: ask first
```
- FlowStrategy obeys the pauses: no new trades around CPI/FOMC, no new longs after strong bad news, no new
  shorts after strong good news. Mention it when explaining why the bot did or did not trade.
- A headline score is a guess from the title (keyword rules or Claude), not a verified effect on price.
- Macro dates live in `user_data/macro_events.json`; add new ones there when the owner asks.

## Actions (change the bot)
```
./bot forceenter ETH/USDT:USDT long stake_amount=20   # or: short
./bot forceexit <trade_id>        # or: ./bot forceexit all
./bot stopbuy                     # stop new entries, keep managing open trades
./bot start | ./bot stop
```
- Check `./bot show_config` first. In dry-run you may act when the owner asks.
- In live mode (`dry_run: false`) the tool refuses actions unless `--confirm` is added. Add it only after
  the owner approved that exact action (pair, size, trade id) in this conversation. Never on your own idea.
- Never change `DRY_RUN`, API keys, stake or max open trades in `.env` without the owner asking.
- Bot trades Binance USDT-M futures (isolated, leverage from LEVERAGE, max 3x). Pairs use the XXX/USDT:USDT format.
- Default strategy OverboughtShortStrategy: short only; RSI(14) > 75 and close above the upper Bollinger band
  while BTC 1h is below its 168h EMA; TP 3% / SL 8% price, max 48h; obeys news pauses for shorts. NOT
  VALIDATED: on 2021-2024 data it lost 0.30% of margin per trade and wiped out a 50 USDT account (see README).
  Dry-run only; say so when the owner asks how good it is or wants to go live.
- Keep stake_amount at or below the configured STAKE_AMOUNT unless the owner says otherwise.

## Bot on a VPS
Run the same commands over SSH: `ssh <user>@<vps> "cd freqtrade/deploy && ./bot status"`.
