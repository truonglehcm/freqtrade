"""
FlowStrategy: trades on live order flow (from the "flow" container) with a light technical guard.

Entry (checked every bot loop, ~5s, not only on candle close):
  LONG  when flow_score >= FLOW_ENTRY_SCORE, regime is not DISTRIBUTION / LONG_FLUSH / DUMP_NEW_SHORTS,
        funding not overheated for longs, RSI(5m) below 75.
  SHORT when flow_score <= -FLOW_ENTRY_SCORE, regime is not SHORT_SQUEEZE / PUMP_NEW_LONGS / ACCUMULATION,
        funding not deeply negative, RSI(5m) above 25.
  No entry when flow data is stale / missing or the spread is too wide.

Exit (custom_exit, every loop): flow flips against the position (score past -FLOW_EXIT_SCORE for a long,
+FLOW_EXIT_SCORE for a short) or the regime turns hostile (DISTRIBUTION / LONG_FLUSH for longs,
SHORT_SQUEEZE / PUMP_NEW_LONGS for shorts). Stoploss, ROI, leverage and protections come from
SafeSampleStrategy.

On-chain gate (from the "chain" container, when its data is fresh): insider wallets or heavy net deposits
moving tokens to exchanges block new longs and close open longs; heavy net withdrawals block new shorts.
Without chain data the gate does nothing.

News gate (from the "news" container, when its data is fresh): no new trades around US macro events
(CPI, FOMC); strong bad news about the coin or the whole market blocks new longs, strong good news blocks
new shorts, for NEWS_BLOCK_MIN. It never opens or closes a trade by itself.

Thresholds are environment variables (see .env.example). This is a first version to be validated
with dry-run and a tiny live test; it is NOT a proven profitable strategy.
"""

import json
import os
import time
from datetime import datetime
from pathlib import Path

from pandas import DataFrame

from SafeSampleStrategy import SafeSampleStrategy


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


ENTRY_SCORE = _f("FLOW_ENTRY_SCORE", 0.35)
EXIT_SCORE = _f("FLOW_EXIT_SCORE", 0.35)
MAX_FUNDING_LONG = _f("FLOW_MAX_FUNDING_LONG", 0.0005)  # 0.05% / period
MIN_FUNDING_SHORT = _f("FLOW_MIN_FUNDING_SHORT", -0.0005)
MAX_SPREAD_PCT = _f("FLOW_MAX_SPREAD_PCT", 0.3)
MAX_AGE_S = _f("FLOW_MAX_AGE_S", 20)
CHAIN_MAX_AGE_S = _f("CHAIN_MAX_AGE_S", 600)
CHAIN_GATE = os.environ.get("CHAIN_GATE", "true").lower() in ("1", "true", "yes", "on")
NEWS_MAX_AGE_S = _f("NEWS_MAX_AGE_S", 300)
NEWS_GATE = os.environ.get("NEWS_GATE", "true").lower() in ("1", "true", "yes", "on")

NO_LONG = {"DISTRIBUTION", "LONG_FLUSH", "DUMP_NEW_SHORTS"}
NO_SHORT = {"SHORT_SQUEEZE", "PUMP_NEW_LONGS", "ACCUMULATION"}
EXIT_LONG = {"DISTRIBUTION", "LONG_FLUSH"}
EXIT_SHORT = {"SHORT_SQUEEZE", "PUMP_NEW_LONGS"}


def _symbol(pair: str) -> str:
    base, rest = pair.split("/", 1)
    return f"{base}{rest.split(':', 1)[0]}".upper()


class FlowStrategy(SafeSampleStrategy):
    # Re-evaluate on every loop so live flow is used immediately, not once per 5m candle.
    process_only_new_candles = False
    # Only the flow decides exits (plus stoploss / ROI); ignore SampleStrategy's RSI exits.
    use_exit_signal = False

    def _flow(self, pair: str) -> dict | None:
        path = Path(self.config["user_data_dir"]) / "flow_data" / f"{_symbol(pair)}.json"
        try:
            snap = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        if snap.get("stale") or time.time() - snap.get("ts", 0) > MAX_AGE_S:
            return None
        return snap

    def _chain_signal(self, pair: str) -> dict:
        """On-chain signal for the pair's token, or {} when off, missing or stale."""
        if not CHAIN_GATE:
            return {}
        path = Path(self.config["user_data_dir"]) / "chain_data" / f"{_symbol(pair)}.json"
        try:
            snap = json.loads(path.read_text())
        except (OSError, ValueError):
            return {}
        if snap.get("stale") or time.time() - snap.get("ts", 0) > CHAIN_MAX_AGE_S:
            return {}
        return snap.get("signal") or {}

    def _news_block(self, pair: str, side: str) -> str | None:
        """Why news forbids a new `side` trade on `pair` now, or None."""
        if not NEWS_GATE:
            return None
        path = Path(self.config["user_data_dir"]) / "news_data" / "state.json"
        try:
            snap = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        now = time.time()
        if now - snap.get("ts", 0) > NEWS_MAX_AGE_S:
            return None
        base = _symbol(pair).removesuffix("USDT")
        for b in snap.get("block", []):
            if b.get("until", 0) > now and b.get("sym") in ("*", base) and b.get("side") in ("both", side):
                return b.get("why", "news")
        return None

    def _side_allowed(self, snap: dict | None, side: str, chain: dict | None = None,
                      pair: str | None = None) -> tuple[bool, str]:
        if snap is None:
            return False, "no fresh flow data"
        if pair is not None:
            why = self._news_block(pair, side)
            if why:
                return False, f"news: {why}"
        chain = chain or {}
        if side == "long" and chain.get("block_long"):
            return False, f"on-chain: {chain.get('why')}"
        if side == "short" and chain.get("block_short"):
            return False, f"on-chain: {chain.get('why')}"
        spread = snap.get("spread_pct")
        if spread is not None and spread > MAX_SPREAD_PCT:
            return False, f"spread {spread}% too wide"
        score, regime, funding = snap["flow_score"], snap["regime"], snap.get("funding_rate") or 0.0
        if side == "long":
            if score < ENTRY_SCORE:
                return False, f"score {score:+.2f} < {ENTRY_SCORE}"
            if regime in NO_LONG:
                return False, f"regime {regime}"
            if funding > MAX_FUNDING_LONG:
                return False, f"funding {funding:+.4%} too high for long"
        else:
            if score > -ENTRY_SCORE:
                return False, f"score {score:+.2f} > -{ENTRY_SCORE}"
            if regime in NO_SHORT:
                return False, f"regime {regime}"
            if funding < MIN_FUNDING_SHORT:
                return False, f"funding {funding:+.4%} too negative for short"
        return True, f"score {score:+.2f}, regime {regime}"

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        dataframe["enter_tag"] = None
        if dataframe.empty or self.dp.runmode.value not in ("live", "dry_run"):
            return dataframe  # flow data only exists live; nothing to backtest yet
        snap = self._flow(metadata["pair"])
        chain = self._chain_signal(metadata["pair"])
        rsi = dataframe["rsi"].iloc[-1]
        last = dataframe.index[-1]
        if self._side_allowed(snap, "long", chain, metadata["pair"])[0] and rsi < 75:
            dataframe.loc[last, ["enter_long", "enter_tag"]] = (1, f"flow_long {snap['regime']}")
        elif self.can_short and self._side_allowed(snap, "short", chain, metadata["pair"])[0] and rsi > 25:
            dataframe.loc[last, ["enter_short", "enter_tag"]] = (1, f"flow_short {snap['regime']}")
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0
        return dataframe

    def confirm_trade_entry(
        self,
        pair: str,
        order_type: str,
        amount: float,
        rate: float,
        time_in_force: str,
        current_time: datetime,
        entry_tag: str | None,
        side: str,
        **kwargs,
    ) -> bool:
        # Re-check with the newest snapshot right before the order goes out.
        ok, why = self._side_allowed(self._flow(pair), side, self._chain_signal(pair), pair)
        if not ok:
            self.dp.send_msg(f"{pair}: bỏ lệnh {side} ({why})")
        return ok

    def custom_exit(self, pair: str, trade, current_time: datetime, current_rate: float,
                    current_profit: float, **kwargs):
        chain = self._chain_signal(pair)
        if not trade.is_short and chain.get("block_long"):
            return "onchain_exit insider_inflow"
        snap = self._flow(pair)
        if snap is None:
            return None  # keep stoploss / ROI in charge when data is missing
        score, regime = snap["flow_score"], snap["regime"]
        if not trade.is_short and (score <= -EXIT_SCORE or regime in EXIT_LONG):
            return f"flow_exit {regime} {score:+.2f}"
        if trade.is_short and (score >= EXIT_SCORE or regime in EXIT_SHORT):
            return f"flow_exit {regime} {score:+.2f}"
        return None
