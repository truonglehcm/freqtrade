"""
OverboughtShortStrategy: short an altcoin that has spiked too far, only while bitcoin is in a downtrend.

Entry (on 5m candle close), SHORT only:
  * RSI(14) > 75 and close above the upper Bollinger band (20, 2)      -> the coin spiked
  * BTC 1h close below its 168-hour EMA (about 7 days)                  -> the market is falling
  * no news pause for shorts (strong good news, CPI / FOMC window) from the news container
Exit: take profit at a 3% price drop (minimal_roi 0.06 at 2x), stoploss at an 8% price rise
(-0.16 at 2x, on the exchange), or close after 48 hours.

STATUS: NOT VALIDATED. Dry-run only.
How it was chosen (see winrate-study/ in the project files): 480 rule variants were tried on 7 altcoins,
01/2025 - 11/2026, with real fees and funding. This family was the only one with profit in both halves.
It then lost the whole account on 12 other coins, and the BTC filter was added after seeing that loss,
so the later good numbers on those 12 coins (win rate 62-68%) were not a clean test.
The clean test came afterwards, on 2021 - 2024 (19 coins, 6,111 trades): 65% wins, but -0.30% of margin
per trade on average, and a 50 USDT account was wiped out in 2021. It only did well in 2023 - 2024
and 2025 - 2026. See regime-study/ in the project files.
"""

import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import talib.abstract as ta
from pandas import DataFrame

from freqtrade.strategy import IStrategy, informative, merge_informative_pair  # noqa: F401
from technical import qtpylib


MAX_SAFE_LEVERAGE = 3.0
TARGET_LEVERAGE = min(float(os.environ.get("LEVERAGE", "2")), MAX_SAFE_LEVERAGE)
NEWS_GATE = os.environ.get("NEWS_GATE", "true").lower() in ("1", "true", "yes", "on")
NEWS_MAX_AGE_S = float(os.environ.get("NEWS_MAX_AGE_S", 300))

# Thresholds in price terms; Freqtrade's ROI and stoploss count leverage, so they are scaled below.
TP_PRICE = float(os.environ.get("OBS_TAKE_PROFIT_PCT", 3)) / 100
SL_PRICE = float(os.environ.get("OBS_STOP_PCT", 8)) / 100
MAX_HOURS = float(os.environ.get("OBS_MAX_HOURS", 48))
RSI_MIN = float(os.environ.get("OBS_RSI", 75))


class OverboughtShortStrategy(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "5m"
    can_short = True
    process_only_new_candles = True
    startup_candle_count = 100

    minimal_roi = {"0": TP_PRICE * TARGET_LEVERAGE}
    stoploss = -SL_PRICE * TARGET_LEVERAGE
    trailing_stop = False
    use_exit_signal = False
    use_custom_stoploss = False

    @property
    def protections(self):
        # Safety net only: a drawdown above 20% over 48h pauses trading for 12h.
        return [{
            "method": "MaxDrawdown", "lookback_period_candles": 48 * 12, "trade_limit": 4,
            "stop_duration_candles": 12 * 12, "max_allowed_drawdown": 0.20,
        }]

    def informative_pairs(self):
        return [("BTC/USDT:USDT", "1h", "futures")]

    def leverage(self, pair: str, current_time: datetime, current_rate: float, proposed_leverage: float,
                 max_leverage: float, entry_tag: str | None, side: str, **kwargs) -> float:
        return max(1.0, min(TARGET_LEVERAGE, max_leverage))

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["rsi"] = ta.RSI(dataframe, timeperiod=14)
        bb = qtpylib.bollinger_bands(dataframe["close"], window=20, stds=2)
        dataframe["bb_upper"] = bb["upper"]
        btc = self.dp.get_pair_dataframe("BTC/USDT:USDT", "1h", "futures")
        if btc is None or btc.empty:
            dataframe["btc_down"] = False
            return dataframe
        btc = btc[["date", "close"]].copy()
        btc["ema"] = ta.EMA(btc, timeperiod=168)
        btc["down"] = (btc["close"] < btc["ema"]).astype(int)
        dataframe = merge_informative_pair(dataframe, btc[["date", "down"]], self.timeframe, "1h", ffill=True)
        dataframe["btc_down"] = dataframe["down_1h"].fillna(0).astype(bool)
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["enter_long"] = 0
        dataframe.loc[
            (dataframe["rsi"] > RSI_MIN)
            & (dataframe["close"] > dataframe["bb_upper"])
            & dataframe["btc_down"]
            & (dataframe["volume"] > 0),
            ["enter_short", "enter_tag"],
        ] = (1, "overbought_short")
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0
        return dataframe

    def custom_exit(self, pair: str, trade, current_time: datetime, current_rate: float,
                    current_profit: float, **kwargs):
        if current_time - trade.open_date_utc >= timedelta(hours=MAX_HOURS):
            return "time_exit_48h"
        return None

    def _news_block(self, pair: str, side: str) -> str | None:
        if not NEWS_GATE or self.dp.runmode.value not in ("live", "dry_run"):
            return None
        try:
            snap = json.loads((Path(self.config["user_data_dir"]) / "news_data" / "state.json").read_text())
        except (OSError, ValueError):
            return None
        now = time.time()
        if now - snap.get("ts", 0) > NEWS_MAX_AGE_S:
            return None
        base = pair.split("/")[0].upper()
        for b in snap.get("block", []):
            if b.get("until", 0) > now and b.get("sym") in ("*", base) and b.get("side") in ("both", side):
                return b.get("why", "news")
        return None

    def confirm_trade_entry(self, pair: str, order_type: str, amount: float, rate: float, time_in_force: str,
                            current_time: datetime, entry_tag: str | None, side: str, **kwargs) -> bool:
        why = self._news_block(pair, side)
        if why:
            self.dp.send_msg(f"{pair}: bỏ lệnh {side} (tin tức: {why})")
            return False
        return True
