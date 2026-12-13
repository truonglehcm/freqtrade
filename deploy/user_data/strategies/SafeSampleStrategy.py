"""
SafeSampleStrategy: Freqtrade's built-in SampleStrategy (RSI / TEMA / Bollinger, 5m, long only)
plus protections that pause trading after losing streaks or drawdown.

This is a starting point to validate the deployment, NOT a proven profitable strategy.
Backtest and dry-run before using real money. Replace it with your own strategy later.
"""

from freqtrade.templates.sample_strategy import SampleStrategy


class SafeSampleStrategy(SampleStrategy):
    # Hard stoploss (config.json "stoploss" overrides this value if set there).
    stoploss = -0.08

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
