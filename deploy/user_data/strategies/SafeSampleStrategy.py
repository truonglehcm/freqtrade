"""
SafeSampleStrategy: Freqtrade's built-in SampleStrategy (RSI / TEMA / Bollinger, 5m) for Binance
USDT-M futures, long and short, with low isolated leverage and protections that pause trading
after losing streaks or drawdown.

This is a starting point to validate the deployment, NOT a proven profitable strategy.
Backtest and dry-run before using real money. Replace it with your own strategy later.
"""

import os
from datetime import datetime

from freqtrade.templates.sample_strategy import SampleStrategy


# Leverage for every trade, from LEVERAGE in .env (default 2, hard-capped at 3 here).
MAX_SAFE_LEVERAGE = 3.0
TARGET_LEVERAGE = min(float(os.environ.get("LEVERAGE", "2")), MAX_SAFE_LEVERAGE)


class SafeSampleStrategy(SampleStrategy):
    # The sample strategy already has short entry/exit signals; enable them for futures.
    can_short = True

    # Stoploss as a share of the margin (Freqtrade accounts for leverage):
    # -8% at 2x leverage = exit after a ~4% adverse price move.
    # config.json "stoploss" overrides this value if set there.
    stoploss = -0.08

    def leverage(
        self,
        pair: str,
        current_time: datetime,
        current_rate: float,
        proposed_leverage: float,
        max_leverage: float,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> float:
        return max(1.0, min(TARGET_LEVERAGE, max_leverage))

    @property
    def protections(self):
        candles_per_hour = 12  # 5m timeframe
        return [
            # Wait 30 minutes before re-entering the same pair after a trade closed.
            {"method": "CooldownPeriod", "stop_duration_candles": 6},
            # 3 stoplosses on any pair within 6h -> stop all trading for 6h.
            {
                "method": "StoplossGuard",
                "lookback_period_candles": 6 * candles_per_hour,
                "trade_limit": 3,
                "stop_duration_candles": 6 * candles_per_hour,
                "only_per_pair": False,
            },
            # Drawdown above 10% over the last 48h -> stop all trading for 12h.
            {
                "method": "MaxDrawdown",
                "lookback_period_candles": 48 * candles_per_hour,
                "trade_limit": 5,
                "stop_duration_candles": 12 * candles_per_hour,
                "max_allowed_drawdown": 0.10,
            },
            # Pair that lost money over its last 2 trades in 24h -> lock that pair for 12h.
            {
                "method": "LowProfitPairs",
                "lookback_period_candles": 24 * candles_per_hour,
                "trade_limit": 2,
                "stop_duration_candles": 12 * candles_per_hour,
                "required_profit": 0.0,
            },
        ]
