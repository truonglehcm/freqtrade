"""
flowwatch: live order-flow / money-flow monitor for Binance USDT-M futures.

Runs as its own container next to the bot (see docker-compose.yml, service "flow").
For every pair in user_data/config.json -> exchange.pair_whitelist it tracks, in real time:

  * taker buy vs sell volume (CVD) from aggTrade            (websocket, /market)
  * whale trades (single trades >= FLOW_WHALE_USD)          (websocket, /market)
  * liquidations, long vs short                             (websocket, /market forceOrder)
  * mark price, index price, funding rate                   (websocket, /market markPrice@1s)
  * order book imbalance within +-FLOW_BOOK_PCT of mid      (websocket, /public depth20)
  * open interest and its change                            (REST, every 60s)
  * taker long/short ratio, global and top-trader ratios    (REST, every 60s)

Every 2s it writes user_data/flow_data/<SYMBOL>.json (latest snapshot, read by FlowStrategy and
./flow) and once a minute appends to user_data/flow_data/history/<SYMBOL>-<YYYYMMDD>.jsonl
(kept for analysis / FreqAI features later). Unusual flow triggers Telegram alerts.

Crash-risk rule "premium + OI" (alert only, it never opens a trade), checked every 5 minutes:
  stage 1  price +20% in 72h, perp premium (4h avg) below -2%, OI value down 10% in 12h
  stage 2  within 12h price falls 8% off its high since stage 1 while 15m taker CVD is negative

Only public market data is used: no API key needed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
import websockets

from notify import Commentator, send_telegram


log = logging.getLogger("flowwatch")

USER_DATA = Path(os.environ.get("FLOW_USER_DATA", "/freqtrade/user_data"))
OUT_DIR = USER_DATA / "flow_data"
REST_BASE = os.environ.get("FLOW_REST_BASE", "https://fapi.binance.com")
WS_BASE = os.environ.get("FLOW_WS_BASE", "wss://fstream.binance.com")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


WHALE_USD = _env_float("FLOW_WHALE_USD", 100000)
BOOK_PCT = _env_float("FLOW_BOOK_PCT", 2.0)
ALERT_OI_PCT = _env_float("FLOW_ALERT_OI_PCT", 5.0)  # OI change over 15m, %
ALERT_LIQ_USD = _env_float("FLOW_ALERT_LIQ_USD", 500000)  # liquidations in 1m
ALERT_WHALE_USD = _env_float("FLOW_ALERT_WHALE_USD", 1000000)  # one trade
ALERT_FUNDING = _env_float("FLOW_ALERT_FUNDING", 0.001)  # 0.1% per funding period
ALERT_PRICE_PCT = _env_float("FLOW_ALERT_PRICE_PCT", 5.0)  # price move in 5m, %
ALERT_COOLDOWN_S = _env_float("FLOW_ALERT_COOLDOWN_MIN", 15) * 60

RISK_ON = os.environ.get("RISK_ALERT", "true").lower() in ("1", "true", "yes", "on")
RISK_HOT_PCT = _env_float("RISK_HOT_PCT", 20.0)  # price change over 72h, %
RISK_PREM_PCT = _env_float("RISK_PREM_PCT", -2.0)  # mean perp premium over 4h, %
RISK_OI_PCT = _env_float("RISK_OI_PCT", -10.0)  # OI value change over 12h, %
RISK_DROP_PCT = _env_float("RISK_DROP_PCT", 8.0)  # stage 2: drop off the high, %
RISK_WAIT_S = _env_float("RISK_WAIT_H", 12) * 3600  # stage 2 must come within this
RISK_REARM_S = _env_float("RISK_REARM_H", 24) * 3600  # no new stage 1 for this long

WINDOWS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600}


def pair_to_symbol(pair: str) -> str:
    """'BTC/USDT:USDT' -> 'BTCUSDT'"""
    base, rest = pair.split("/", 1)
    quote = rest.split(":", 1)[0]
    return f"{base}{quote}".upper()


def _ratio(a: float, b: float) -> float:
    total = a + b
    return 0.0 if total <= 0 else (a - b) / total


def _pct(new: float | None, old: float | None) -> float | None:
    if not new or not old:
        return None
    return (new / old - 1.0) * 100.0


@dataclass
class Bucket:
    """Aggregates for one second."""

    buy_usd: float = 0.0
    sell_usd: float = 0.0
    trades: int = 0
    whale_buy_usd: float = 0.0
    whale_sell_usd: float = 0.0
    liq_long_usd: float = 0.0  # longs liquidated (forced sells)
    liq_short_usd: float = 0.0  # shorts liquidated (forced buys)
    last_price: float | None = None


@dataclass
class FlowState:
    symbol: str
    buckets: dict[int, Bucket] = field(default_factory=dict)
    oi_hist: deque = field(default_factory=lambda: deque(maxlen=180))  # (ts, oi_contracts)
    mark: float | None = None
    index: float | None = None
    funding: float | None = None
    next_funding_ms: int | None = None
    best_bid: float | None = None
    best_ask: float | None = None
    book_bid_usd: float = 0.0
    book_ask_usd: float = 0.0
    taker_ls_ratio: float | None = None
    global_ls_ratio: float | None = None
    top_ls_ratio: float | None = None
    last_whales: deque = field(default_factory=lambda: deque(maxlen=20))
    last_liqs: deque = field(default_factory=lambda: deque(maxlen=20))
    last_trade_ts: float = 0.0
    last_book_ts: float = 0.0
    last_mark_ts: float = 0.0
    risk: "RiskRule" = field(default_factory=lambda: RiskRule())

    # ---- event handlers (pure, unit-testable) ----
    def _bucket(self, ts: float) -> Bucket:
        sec = int(ts)
        b = self.buckets.get(sec)
        if b is None:
            b = self.buckets[sec] = Bucket()
            cutoff = sec - WINDOWS["1h"] - 5
            if len(self.buckets) > WINDOWS["1h"] + 60:
                for k in [k for k in self.buckets if k < cutoff]:
                    del self.buckets[k]
        return b

    def on_agg_trade(self, d: dict) -> None:
        price, qty = float(d["p"]), float(d["q"])
        usd = price * qty
        ts = d["T"] / 1000.0
        b = self._bucket(ts)
        is_sell = bool(d["m"])  # buyer is maker -> taker sold
        if is_sell:
            b.sell_usd += usd
        else:
            b.buy_usd += usd
        b.trades += 1
        b.last_price = price
        if usd >= WHALE_USD:
            if is_sell:
                b.whale_sell_usd += usd
            else:
                b.whale_buy_usd += usd
            self.last_whales.append(
                {"ts": int(ts), "side": "SELL" if is_sell else "BUY", "usd": round(usd), "price": price}
            )
        self.last_trade_ts = ts

    def on_force_order(self, d: dict) -> None:
        o = d["o"]
        price = float(o.get("ap") or o["p"])
        usd = price * float(o.get("z") or o["q"])
        ts = o["T"] / 1000.0
        b = self._bucket(ts)
        if o["S"] == "SELL":  # forced sell -> a long was liquidated
            b.liq_long_usd += usd
            side = "LONG"
        else:
            b.liq_short_usd += usd
            side = "SHORT"
        self.last_liqs.append({"ts": int(ts), "liquidated": side, "usd": round(usd), "price": price})

    def on_mark_price(self, d: dict) -> None:
        self.mark = float(d["p"])
        self.index = float(d["i"]) if d.get("i") else self.index
        self.funding = float(d["r"]) if d.get("r") not in (None, "") else self.funding
        self.next_funding_ms = d.get("T")
        self.last_mark_ts = time.time()

    def on_depth(self, d: dict) -> None:
        bids = [(float(p), float(q)) for p, q in d.get("b", [])]
        asks = [(float(p), float(q)) for p, q in d.get("a", [])]
        if not bids or not asks:
            return
        self.best_bid, self.best_ask = bids[0][0], asks[0][0]
        mid = (self.best_bid + self.best_ask) / 2
        lo, hi = mid * (1 - BOOK_PCT / 100), mid * (1 + BOOK_PCT / 100)
        self.book_bid_usd = sum(p * q for p, q in bids if p >= lo)
        self.book_ask_usd = sum(p * q for p, q in asks if p <= hi)
        self.last_book_ts = time.time()

    def on_open_interest(self, ts: float, oi: float) -> None:
        self.oi_hist.append((ts, oi))

    # ---- derived metrics ----
    def _window(self, now: float, seconds: int) -> dict:
        start = int(now) - seconds
        agg = Bucket()
        first_price = last_price = None
        for sec in sorted(k for k in self.buckets if k > start):
            b = self.buckets[sec]
            agg.buy_usd += b.buy_usd
            agg.sell_usd += b.sell_usd
            agg.trades += b.trades
            agg.whale_buy_usd += b.whale_buy_usd
            agg.whale_sell_usd += b.whale_sell_usd
            agg.liq_long_usd += b.liq_long_usd
            agg.liq_short_usd += b.liq_short_usd
            if b.last_price is not None:
                first_price = first_price if first_price is not None else b.last_price
                last_price = b.last_price
        # Price change: last price in window vs last price before the window started.
        before = [k for k in self.buckets if k <= start and self.buckets[k].last_price is not None]
        ref = self.buckets[max(before)].last_price if before else first_price
        return {
            "buy_usd": round(agg.buy_usd),
            "sell_usd": round(agg.sell_usd),
            "cvd_usd": round(agg.buy_usd - agg.sell_usd),
            "cvd_ratio": round(_ratio(agg.buy_usd, agg.sell_usd), 3),
            "trades": agg.trades,
            "whale_buy_usd": round(agg.whale_buy_usd),
            "whale_sell_usd": round(agg.whale_sell_usd),
            "whale_ratio": round(_ratio(agg.whale_buy_usd, agg.whale_sell_usd), 3),
            "liq_long_usd": round(agg.liq_long_usd),
            "liq_short_usd": round(agg.liq_short_usd),
            "liq_bias": round(_ratio(agg.liq_short_usd, agg.liq_long_usd), 3),
            "price_chg_pct": None if ref is None or last_price is None else round(_pct(last_price, ref), 3),
        }

    def _oi_change(self, now: float, seconds: int) -> float | None:
        if not self.oi_hist:
            return None
        cur = self.oi_hist[-1][1]
        old = [oi for ts, oi in self.oi_hist if ts <= now - seconds]
        if not old:
            return None
        return round(_pct(cur, old[-1]), 3)

    def snapshot(self, now: float | None = None) -> dict:
        now = now or time.time()
        win = {k: self._window(now, s) for k, s in WINDOWS.items()}
        oi_chg = {k: self._oi_change(now, s) for k, s in WINDOWS.items() if k != "1m"}
        book_imb = round(_ratio(self.book_bid_usd, self.book_ask_usd), 3)
        w5, w15 = win["5m"], win["15m"]

        # Flow score in [-1, 1]: who is pushing right now (5m), positive = buyers in control.
        score = 0.4 * w5["cvd_ratio"] + 0.25 * w5["whale_ratio"] + 0.2 * book_imb + 0.15 * w5["liq_bias"]
        score = round(max(-1.0, min(1.0, score)), 3)

        regime, why = classify(
            price_chg=w15["price_chg_pct"],
            oi_chg=oi_chg.get("15m"),
            cvd_ratio=w15["cvd_ratio"],
            whale_ratio=w15["whale_ratio"],
            liq_long=w15["liq_long_usd"],
            liq_short=w15["liq_short_usd"],
        )
        spread_pct = None
        if self.best_bid and self.best_ask:
            spread_pct = round((self.best_ask / self.best_bid - 1) * 100, 4)
        stale = (now - self.last_trade_ts > 120) or (now - self.last_book_ts > 30)
        return {
            "symbol": self.symbol,
            "ts": int(now),
            "stale": stale,
            "last_trade_age_s": None if not self.last_trade_ts else round(now - self.last_trade_ts, 1),
            "price": (self.buckets[max(self.buckets)].last_price if self.buckets else None),
            "mark": self.mark,
            "index": self.index,
            "basis_pct": None if not (self.mark and self.index) else round(_pct(self.mark, self.index), 4),
            "funding_rate": self.funding,
            "next_funding_ms": self.next_funding_ms,
            "spread_pct": spread_pct,
            "book_bid_usd": round(self.book_bid_usd),
            "book_ask_usd": round(self.book_ask_usd),
            "book_imbalance": book_imb,
            "open_interest": self.oi_hist[-1][1] if self.oi_hist else None,
            "oi_value_usd": (
                round(self.oi_hist[-1][1] * self.mark) if self.oi_hist and self.mark else None
            ),
            "oi_chg_pct": oi_chg,
            "taker_ls_ratio": self.taker_ls_ratio,
            "global_ls_ratio": self.global_ls_ratio,
            "top_ls_ratio": self.top_ls_ratio,
            "windows": win,
            "flow_score": score,
            "regime": regime,
            "regime_reason": why,
            "recent_whales": list(self.last_whales)[-5:],
            "recent_liquidations": list(self.last_liqs)[-5:],
            "risk": self.risk.as_dict(now),
        }


def classify(
    price_chg: float | None,
    oi_chg: float | None,
    cvd_ratio: float,
    whale_ratio: float,
    liq_long: float,
    liq_short: float,
    move_pct: float = 1.5,
    oi_pct: float = 1.0,
) -> tuple[str, str]:
    """
    Classify the last 15 minutes. Names are deliberately plain:
      PUMP_NEW_LONGS   price up, OI up, buyers aggressive    -> new money chasing up
      SHORT_SQUEEZE    price up, OI down, shorts liquidated  -> forced buying, often ends abruptly
      DISTRIBUTION     price up but takers / whales selling  -> someone unloading into strength
      DUMP_NEW_SHORTS  price down, OI up, sellers aggressive -> new shorts piling in
      LONG_FLUSH       price down, OI down, longs liquidated -> forced selling / capitulation
      ACCUMULATION     price flat/down but takers / whales buying
      NEUTRAL          nothing clear
    """
    if price_chg is None:
        return "NEUTRAL", "not enough data yet"
    oi_txt = "n/a" if oi_chg is None else f"{oi_chg:+.1f}%"
    oi = oi_chg or 0.0
    oi_known = oi_chg is not None
    up, down = price_chg >= move_pct, price_chg <= -move_pct
    if up and (cvd_ratio < -0.1 or whale_ratio < -0.3):
        return "DISTRIBUTION", f"price {price_chg:+.1f}% while takers/whales sell (cvd {cvd_ratio:+.2f}, whales {whale_ratio:+.2f})"
    if up and (oi <= -oi_pct or not oi_known) and liq_short > 2 * max(liq_long, 1):
        return "SHORT_SQUEEZE", f"price {price_chg:+.1f}%, OI {oi_txt}, shorts liquidated"
    if up and oi >= oi_pct:
        return "PUMP_NEW_LONGS", f"price {price_chg:+.1f}%, OI {oi_txt}, cvd {cvd_ratio:+.2f}"
    if down and (oi <= -oi_pct or not oi_known) and liq_long > 2 * max(liq_short, 1):
        return "LONG_FLUSH", f"price {price_chg:+.1f}%, OI {oi_txt}, longs liquidated"
    if down and oi >= oi_pct:
        return "DUMP_NEW_SHORTS", f"price {price_chg:+.1f}%, OI {oi_txt}, cvd {cvd_ratio:+.2f}"
    if not up and (cvd_ratio > 0.2 or whale_ratio > 0.4):
        return "ACCUMULATION", f"price {price_chg:+.1f}% while takers/whales buy (cvd {cvd_ratio:+.2f}, whales {whale_ratio:+.2f})"
    return "NEUTRAL", f"price {price_chg:+.1f}%, OI {oi_txt}, cvd {cvd_ratio:+.2f}"


# ---------------------------------------------------------------- crash-risk rule (alert only)
@dataclass
class RiskRule:
    """
    "Premium + OI" rule from the historical study (717 coins, Apr-Nov 2026): in hours where it held,
    a drop of 25% or more within 24h followed 44% of the time, against 8.4% for other hot hours.
    It was a loser often enough that it only raises alerts; it never opens a trade.
    """

    ret72: float | None = None  # price change over 72h, %
    prem4: float | None = None  # mean premium of the last 4 hourly closes, %
    oi12: float | None = None  # OI value change over 12h, %
    updated: float = 0.0
    armed_ts: float | None = None
    high: float | None = None
    confirmed_ts: float | None = None

    def update(self, closes: list[float], prems: list[float], oi_values: list[float], now: float) -> None:
        """closes: hourly closes oldest first (>=73); prems: hourly premium closes as fractions; oi_values: hourly OI in USD."""
        self.ret72 = _pct(closes[-1], closes[-73]) if len(closes) >= 73 else None
        self.prem4 = sum(prems[-4:]) / 4 * 100 if len(prems) >= 4 else None
        self.oi12 = _pct(oi_values[-1], oi_values[-13]) if len(oi_values) >= 13 else None
        self.updated = now

    def conditions_met(self, now: float) -> bool:
        if None in (self.ret72, self.prem4, self.oi12) or now - self.updated > 1800:
            return False
        return self.ret72 >= RISK_HOT_PCT and self.prem4 <= RISK_PREM_PCT and self.oi12 <= RISK_OI_PCT

    def check(self, now: float, price: float | None, cvd15: float) -> tuple[str, str] | None:
        """Return ("risk" | "confirm", text) when a stage fires, else None."""
        if not RISK_ON or not price:
            return None
        if self.armed_ts is not None and now - self.armed_ts > RISK_REARM_S:
            self.armed_ts = self.high = self.confirmed_ts = None
        if self.armed_ts is None:
            if not self.conditions_met(now):
                return None
            self.armed_ts, self.high, self.confirmed_ts = now, price, None
            return "risk", (
                f"⚠️ RỦI RO SẬP (luật premium + OI): giá {self.ret72:+.0f}%/72h, premium 4h {self.prem4:+.2f}%, "
                f"OI {self.oi12:+.0f}%/12h. Trong lịch sử, 44% lần có tín hiệu này giá giảm từ 25% trong 24h "
                f"(bình thường 8%). Chỉ là cảnh báo, bot không tự vào lệnh."
            )
        self.high = max(self.high or price, price)
        if self.confirmed_ts is None and now - self.armed_ts <= RISK_WAIT_S:
            if price <= self.high * (1 - RISK_DROP_PCT / 100) and cvd15 < 0:
                self.confirmed_ts = now
                return "confirm", (
                    f"🔻 XÁC NHẬN (luật premium + OI): giá {price} đã rơi {(_pct(price, self.high)):.1f}% từ đỉnh "
                    f"{self.high} và CVD 15 phút âm ({cvd15:+,.0f} $). Mô phỏng quá khứ: 48 lệnh short, thắng 60%, "
                    f"chưa đủ chắc để tự động. Chỉ là cảnh báo, bot không tự vào lệnh."
                )
        return None

    def as_dict(self, now: float) -> dict:
        rnd = lambda x: None if x is None else round(x, 2)  # noqa: E731
        stage = "off"
        if self.armed_ts is not None:
            stage = "confirmed" if self.confirmed_ts else ("armed" if now - self.armed_ts <= RISK_WAIT_S else "expired")
        return {
            "ret72_pct": rnd(self.ret72),
            "premium4h_pct": rnd(self.prem4),
            "oi_usd_12h_pct": rnd(self.oi12),
            "conditions_met": self.conditions_met(now),
            "stage": stage,
            "armed_ts": None if self.armed_ts is None else int(self.armed_ts),
            "high_since_armed": self.high,
        }


# ---------------------------------------------------------------- alerts
class Alerter:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.last_sent: dict[str, float] = {}
        self.last_regime: dict[str, str] = {}

    def check(self, s: dict) -> list[str]:
        """Return alert lines for a snapshot (respecting cooldowns)."""
        sym, now, out = s["symbol"], s["ts"], []
        if s["stale"]:
            return out

        def fire(key: str, text: str):
            k = f"{sym}:{key}"
            if now - self.last_sent.get(k, 0) >= ALERT_COOLDOWN_S:
                self.last_sent[k] = now
                out.append(text)

        w1, w5 = s["windows"]["1m"], s["windows"]["5m"]
        oi15 = (s["oi_chg_pct"] or {}).get("15m")
        if oi15 is not None and abs(oi15) >= ALERT_OI_PCT:
            fire("oi", f"OI {oi15:+.1f}% trong 15 phút (giá {s['windows']['15m']['price_chg_pct']:+.1f}%)")
        liq = w1["liq_long_usd"] + w1["liq_short_usd"]
        if liq >= ALERT_LIQ_USD:
            fire("liq", f"Thanh lý 1 phút: long {w1['liq_long_usd']:,} $ / short {w1['liq_short_usd']:,} $")
        big = [w for w in s["recent_whales"] if w["usd"] >= ALERT_WHALE_USD and now - w["ts"] <= 10]
        if big:
            w = max(big, key=lambda x: x["usd"])
            fire("whale", f"Lệnh lớn {w['side']} {w['usd']:,} $ @ {w['price']}")
        if s["funding_rate"] is not None and abs(s["funding_rate"]) >= ALERT_FUNDING:
            fire("funding", f"Funding {s['funding_rate'] * 100:+.3f}% / kỳ")
        p5 = w5["price_chg_pct"]
        if p5 is not None and abs(p5) >= ALERT_PRICE_PCT:
            fire("move", f"Giá {p5:+.1f}% trong 5 phút, CVD {w5['cvd_usd']:+,} $")
        prev = self.last_regime.get(sym)
        if s["regime"] != prev:
            self.last_regime[sym] = s["regime"]
            if prev is not None and s["regime"] != "NEUTRAL":
                fire("regime", f"Trạng thái: {s['regime']} ({s['regime_reason']})")
        return out

    async def send(self, sym: str, lines: list[str], score: float) -> None:
        if lines:
            await send_telegram(self.session, f"📊 {sym} | flow score {score:+.2f}\n" + "\n".join(f"• {x}" for x in lines))


# ---------------------------------------------------------------- IO loops
async def ws_loop(path: str, streams: list[str], handler) -> None:
    url = f"{WS_BASE}/{path}/stream?streams={'/'.join(streams)}"
    delay = 1.0
    while True:
        try:
            async with websockets.connect(url, ping_interval=60, ping_timeout=60, max_size=2**22) as ws:
                log.info("connected %s (%d streams)", path, len(streams))
                delay = 1.0
                async for raw in ws:
                    msg = json.loads(raw)
                    try:
                        handler(msg.get("stream", ""), msg.get("data", msg))
                    except Exception as e:
                        log.warning("bad %s message: %s", path, e)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("ws %s disconnected: %s; retry in %.0fs", path, e, delay)
        await asyncio.sleep(delay + random.random())
        delay = min(delay * 2, 60)


async def _get(session: aiohttp.ClientSession, path: str, **params):
    async with session.get(f"{REST_BASE}{path}", params=params, timeout=aiohttp.ClientTimeout(total=10)) as r:
        r.raise_for_status()
        return await r.json()


async def bootstrap_oi(session: aiohttp.ClientSession, states: dict[str, FlowState]) -> None:
    """Seed OI history with the last hour of 5m points so OI change works right after start."""
    for sym, st in states.items():
        try:
            rows = await _get(session, "/futures/data/openInterestHist", symbol=sym, period="5m", limit=13)
            for r in sorted(rows, key=lambda x: x["timestamp"]):
                st.on_open_interest(r["timestamp"] / 1000.0, float(r["sumOpenInterest"]))
        except Exception as e:
            log.warning("OI history %s failed: %s", sym, e)


async def update_risk(session: aiohttp.ClientSession, sym: str, st: FlowState) -> None:
    """Hourly inputs of the premium + OI rule: 72h of price, 4h of premium, 12h of OI value."""
    try:
        kl = await _get(session, "/fapi/v1/klines", symbol=sym, interval="1h", limit=73)
        pr = await _get(session, "/fapi/v1/premiumIndexKlines", symbol=sym, interval="1h", limit=4)
        oi = await _get(session, "/futures/data/openInterestHist", symbol=sym, period="1h", limit=13)
        oi = sorted(oi, key=lambda x: x["timestamp"])
        st.risk.update(
            [float(k[4]) for k in kl], [float(k[4]) for k in pr], [float(r["sumOpenInterestValue"]) for r in oi], time.time()
        )
    except Exception as e:
        log.warning("risk inputs %s failed: %s", sym, e)


async def rest_loop(session: aiohttp.ClientSession, states: dict[str, FlowState]) -> None:
    await bootstrap_oi(session, states)
    tick = 0
    while True:
        if RISK_ON and tick % 5 == 0:
            for sym, st in states.items():
                await update_risk(session, sym, st)
        tick += 1
        for sym, st in states.items():
            try:
                oi = await _get(session, "/fapi/v1/openInterest", symbol=sym)
                st.on_open_interest(time.time(), float(oi["openInterest"]))
                for path, attr, key in (
                    ("/futures/data/takerlongshortRatio", "taker_ls_ratio", "buySellRatio"),
                    ("/futures/data/globalLongShortAccountRatio", "global_ls_ratio", "longShortRatio"),
                    ("/futures/data/topLongShortPositionRatio", "top_ls_ratio", "longShortRatio"),
                ):
                    rows = await _get(session, path, symbol=sym, period="5m", limit=1)
                    if rows:
                        setattr(st, attr, float(rows[-1][key]))
            except Exception as e:
                log.warning("REST %s failed: %s", sym, e)
        await asyncio.sleep(60)


def _write_atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, path)


async def send_risk_alert(alerter: Alerter, claude: Commentator, sym: str, text: str, snap: dict) -> None:
    await send_telegram(alerter.session, f"{sym}\n{text}")
    note = await claude.comment(f"{sym}: {text}", snap)
    if note:
        await send_telegram(alerter.session, f"🤖 Claude về {sym}:\n{note}")


async def writer_loop(states: dict[str, FlowState], alerter: Alerter, claude: Commentator) -> None:
    hist_dir = OUT_DIR / "history"
    hist_dir.mkdir(parents=True, exist_ok=True)
    last_minute = 0
    tasks: set = set()
    while True:
        now = time.time()
        minute = int(now // 60)
        for sym, st in states.items():
            snap = st.snapshot(now)
            _write_atomic(OUT_DIR / f"{sym}.json", snap)
            if minute != last_minute:
                day = time.strftime("%Y%m%d", time.gmtime(now))
                with (hist_dir / f"{sym}-{day}.jsonl").open("a") as f:
                    f.write(json.dumps(snap, ensure_ascii=False) + "\n")
            await alerter.send(sym, alerter.check(snap), snap["flow_score"])
            fired = None if snap["stale"] else st.risk.check(now, snap["price"], snap["windows"]["15m"]["cvd_usd"])
            if fired:
                log.info("risk alert %s: %s", sym, fired[0])
                snap["risk"] = st.risk.as_dict(now)
                tasks.add(t := asyncio.create_task(send_risk_alert(alerter, claude, sym, fired[1], snap)))
                t.add_done_callback(tasks.discard)
        last_minute = minute
        await asyncio.sleep(2)


def load_symbols() -> list[str]:
    cfg = json.loads((USER_DATA / "config.json").read_text())
    pairs = cfg.get("exchange", {}).get("pair_whitelist", [])
    syms = [pair_to_symbol(p) for p in pairs]
    if not syms:
        raise SystemExit("No pairs in config.json exchange.pair_whitelist")
    return syms


async def main() -> None:
    syms = load_symbols()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    states = {s: FlowState(s) for s in syms}
    log.info("watching %s", ", ".join(syms))

    def on_market(stream: str, d: dict) -> None:
        ev = d.get("e")
        sym = d.get("s") or d.get("o", {}).get("s")
        st = states.get(sym)
        if st is None:
            return
        if ev == "aggTrade":
            st.on_agg_trade(d)
        elif ev == "forceOrder":
            st.on_force_order(d)
        elif ev == "markPriceUpdate":
            st.on_mark_price(d)

    def on_public(stream: str, d: dict) -> None:
        sym = stream.split("@", 1)[0].upper()
        st = states.get(d.get("s", sym))
        if st is not None:
            st.on_depth(d)

    market = [f"{s.lower()}@{x}" for s in syms for x in ("aggTrade", "forceOrder", "markPrice@1s")]
    public = [f"{s.lower()}@depth20@500ms" for s in syms]
    async with aiohttp.ClientSession() as session:
        alerter = Alerter(session)
        await asyncio.gather(
            ws_loop("market", market, on_market),
            ws_loop("public", public, on_public),
            rest_loop(session, states),
            writer_loop(states, alerter, Commentator()),
        )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
