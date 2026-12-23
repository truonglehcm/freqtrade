"""
Blind news forecasts: Claude says what it expects BEFORE the outcome is known, and we grade it later.

Why: on 2024-2026 data, no simple way of reading headlines (keyword rules, sentiment model, text models)
predicted the price after the headline. Claude may read better, but it already knows how past news ended,
so testing it on old headlines proves nothing. The honest test is to write the forecast down first.

Used by newswatch.py. It never places orders and never changes the bot's behaviour.

  * Once every NEWS_FORECAST_EVERY_MIN the headlines collected since the last call go to Claude in ONE call.
    Claude picks the few that should move a coin over the next day (usually none) and gives direction and
    confidence. Appended to news_data/forecasts.jsonl right away, never edited afterwards.
  * After 24h the result is read from Binance's own candles and appended to news_data/outcomes.jsonl.
  * ./news --score shows the grade. The rule for "it works" is fixed below, before any data exists.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time
from pathlib import Path

import aiohttp

from notify import send_telegram


log = logging.getLogger("newsforecast")

FAPI = os.environ.get("BINANCE_FAPI", "https://fapi.binance.com")
COST = 0.0012  # fees + slippage for one round trip, as a fraction of the position
MIN_CONF = 60  # forecasts below this confidence are recorded but not graded as trades
MIN_N = 50  # no verdict before this many graded forecasts
PASS_T, PASS_WIN = 2.0, 0.52  # verdict needs profit after cost with t >= PASS_T and win rate >= PASS_WIN
DAY = 86400

SCHEMA = {
    "type": "object",
    "properties": {
        "calls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "coin": {"type": "string"},
                    "direction": {"type": "integer", "enum": [-1, 1]},
                    "confidence": {"type": "integer"},
                    "why_vi": {"type": "string"},
                },
                "required": ["n", "coin", "direction", "confidence", "why_vi"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["calls"],
    "additionalProperties": False,
}

TASK = """You read crypto news headlines and forecast prices. For each headline decide whether it gives a real
reason for one specific coin to be higher or lower 24 hours after publication than at publication.

Most headlines give no such reason: opinion, recaps, interviews, price commentary (it describes a move that
already happened), and events everyone expected. Leave those out. Usually only a few in a hundred deserve a
forecast, and an empty list is a good answer.

For each headline you keep, return: n (its number), coin (the ticker most directly affected; BTC when the news
moves the whole market), direction (1 higher, -1 lower), confidence (50 = coin flip, 100 = certain; be
calibrated: about 60 of 100 forecasts given 60 should turn out right), and why_vi (one short Vietnamese
sentence with the reason). Give at most one forecast per event."""

LIVE_HINTS = """

What measuring past news showed: the first jump after easy-to-read news is over within minutes, so do not
forecast that it simply continues. Good news with a known date (ETF launch, halving, upgrade) tended to be sold
afterwards. News that is technical or needs careful reading was sometimes priced in only hours later: that is
where a careful reader can add something. The current prices are given so you can see what already moved."""


def request_params(model: str, system: str, user: str, max_tokens: int = 4000) -> dict:
    return {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": user}],
        "output_config": {"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
    }


def parse_calls(msg, n_titles: int) -> list[dict]:
    """Valid forecasts from a Claude message; [] when it was refused, cut off or malformed."""
    if msg.stop_reason != "end_turn":
        return []
    try:
        calls = json.loads("".join(b.text for b in msg.content if b.type == "text"))["calls"]
    except (ValueError, KeyError):
        return []
    return [
        {**c, "coin": c["coin"].upper().removesuffix("USDT"), "confidence": max(50, min(100, c["confidence"]))}
        for c in calls
        if 1 <= c["n"] <= n_titles
    ]


# ---------------------------------------------------------------- prices (public Binance data, no key)


class Prices:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session
        self._symbols: dict[str, str] = {}

    async def _get(self, path: str, **params):
        async with self.session.get(FAPI + path, params=params, timeout=aiohttp.ClientTimeout(total=20)) as r:
            r.raise_for_status()
            return await r.json()

    async def symbol(self, coin: str) -> str | None:
        """Ticker -> USDT perpetual, crypto only (Binance also lists stock and commodity perps)."""
        if not self._symbols:
            info = await self._get("/fapi/v1/exchangeInfo")
            for s in info["symbols"]:
                if s.get("quoteAsset") == "USDT" and s.get("contractType") == "PERPETUAL" and s.get("underlyingType") == "COIN":
                    base = s["baseAsset"]
                    self._symbols[base] = s["symbol"]
                    if base.startswith("1000"):
                        self._symbols.setdefault(re.sub(r"^10{3,}", "", base), s["symbol"])
        return self._symbols.get(coin)

    async def klines(self, symbol: str, interval: str, start: float, limit: int) -> list[tuple[float, float]]:
        """[(open time in seconds, open price)] from the first candle at or after start."""
        k = await self._get("/fapi/v1/klines", symbol=symbol, interval=interval, startTime=int(start * 1000), limit=limit)
        return [(x[0] / 1000, float(x[1])) for x in k]

    async def open_after(self, symbol: str, ts: float) -> float | None:
        k = await self.klines(symbol, "1m", ts, 1)
        return k[0][1] if k and k[0][0] - ts < 600 else None  # a gap means the coin was halted or delisted


# ---------------------------------------------------------------- grading


def one_per_coin_day(trades: list[dict]) -> list[dict]:
    """The bot would hold one position per coin: later forecasts within 24h of an open one don't count."""
    out, last = [], {}
    for t in sorted(trades, key=lambda x: x["ts"]):
        if t["ts"] - last.get(t["coin"], -DAY) >= DAY:
            out.append(t)
            last[t["coin"]] = t["ts"]
    return out


def grade(trades: list[dict], h: int = 24) -> dict:
    """Mean result per trade after cost, win rate and a t-value that treats one day as one observation
    (Newey-West, 2 days), because trades opened on the same day move together."""
    net = [t["direction"] * t[f"r{h}"] - COST for t in trades]
    n = len(net)
    if not n:
        return {"n": 0}
    mean = sum(net) / n
    first = int(min(t["ts"] for t in trades) // DAY)
    days = [0.0] * (int(max(t["ts"] for t in trades) // DAY) - first + 1)
    for t, x in zip(trades, net):
        days[int(t["ts"] // DAY) - first] += x - mean
    var = sum(e * e for e in days)
    for lag in (1, 2):
        var += 2 * (1 - lag / 3) * sum(a * b for a, b in zip(days[lag:], days))
    half = n // 2
    return {
        "n": n,
        "mean": mean,
        "win": sum(x > 0 for x in net) / n,
        "t": mean * n / math.sqrt(var) if var > 1e-12 else 0.0,
        "halves": [sum(p) / len(p) for p in (net[:half], net[half:]) if p],
        "long": sum(t["direction"] > 0 for t in trades) / n,
    }


def passed(g: dict) -> bool | None:
    """None = too early to say. Fixed before any result existed; don't loosen it afterwards."""
    if g["n"] < MIN_N:
        return None
    return g["mean"] > 0 and g["t"] >= PASS_T and g["win"] >= PASS_WIN and min(g["halves"]) > 0


VERDICT = {
    None: f"Chưa kết luận được: cần ít nhất {MIN_N} dự đoán.",
    True: "ĐẠT tiêu chí. Bước sau là chạy thử bằng tiền giả, chưa phải tiền thật.",
    False: "KHÔNG ĐẠT tiêu chí: chưa nên cho bot vào lệnh theo tin.",
}


def report(trades: list[dict], title: str) -> str:
    kept = one_per_coin_day([t for t in trades if t["confidence"] >= MIN_CONF])
    lines, verdict = [title], None
    for h in (24, 4):
        g = grade([t for t in kept if t.get(f"r{h}") is not None], h)
        if not g["n"]:
            lines.append(f"Sau {h} giờ: chưa có dự đoán nào tới hạn.")
            continue
        lines.append(
            f"Sau {h} giờ: {g['n']} dự đoán, {g['win']:.0%} có lời, "
            f"trung bình {g['mean']:+.2%} mỗi lần sau phí (t = {g['t']:.1f})"
        )
        if h == 24:
            verdict = VERDICT[passed(g)]
    return "\n".join(lines + ([verdict] if verdict else []))


# ---------------------------------------------------------------- live forecaster


def read_jsonl(path: Path) -> list[dict]:
    try:
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    except OSError:
        return []


def append_jsonl(path: Path, rows: list[dict]) -> None:
    with open(path, "a") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def load_trades(out_dir: Path) -> list[dict]:
    res = {o["id"]: o for o in read_jsonl(out_dir / "outcomes.jsonl")}
    return [{**f, **res[f["id"]]} for f in read_jsonl(out_dir / "forecasts.jsonl") if f["id"] in res]


class Forecaster:
    """No-op without ANTHROPIC_API_KEY or with NEWS_FORECAST=false."""

    def __init__(self, out_dir: Path) -> None:
        self.dir = out_dir
        self.every = float(os.environ.get("NEWS_FORECAST_EVERY_MIN", 120)) * 60
        self.max_per_day = int(os.environ.get("NEWS_FORECAST_MAX_PER_DAY", 12))
        self.model = os.environ.get("NEWS_FORECAST_MODEL") or os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
        self.buffer: list[dict] = []
        self.calls: list[float] = []
        self.next_call = time.time() + 300
        self.next_grade = 0.0
        self.tasks: dict[str, asyncio.Task] = {}
        self.client = None
        if os.environ.get("NEWS_FORECAST", "true").lower() not in ("1", "true", "yes", "on"):
            return
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return
        try:
            import anthropic

            self._anthropic = anthropic
            self.client = anthropic.AsyncAnthropic(timeout=120.0, max_retries=1)
            log.info("blind news forecasts on (%s, every %.0f min)", self.model, self.every / 60)
        except ImportError:
            log.warning("ANTHROPIC_API_KEY is set but the 'anthropic' package is missing: docker compose build")

    def add(self, item: dict, now: float) -> None:
        if self.client is not None and (item.get("ts") is None or now - item["ts"] < 3 * 3600):
            self.buffer = (self.buffer + [item])[-80:]

    def tick(self, session: aiohttp.ClientSession, now: float) -> None:
        """Called on every poll. Work runs in the background so that polling never waits for it."""
        self.calls = [c for c in self.calls if now - c < DAY]
        if self.client is not None and self.buffer and now >= self.next_call and len(self.calls) < self.max_per_day:
            if self._start("forecast", self.forecast(session)):
                self.next_call = now + self.every
                self.calls.append(now)
        if now >= self.next_grade and self._start("grade", self.settle(session)):
            self.next_grade = now + 1800

    def _start(self, name: str, coro) -> bool:
        if name in self.tasks and not self.tasks[name].done():
            coro.close()
            return False

        async def guarded():
            try:
                await coro
            except Exception as e:  # a failed forecast must never stop the news watcher
                log.warning("%s failed: %s", name, type(e).__name__)

        self.tasks[name] = asyncio.create_task(guarded())
        return True

    async def _context(self, px: Prices) -> str:
        out = []
        for coin in ("BTC", "ETH", "SOL", "XRP"):
            k = await px.klines(f"{coin}USDT", "1h", time.time() - 7 * DAY, 169)
            if len(k) > 24:
                out.append(f"{coin} {k[-1][1]:g} USDT, 24h {k[-1][1] / k[-25][1] - 1:+.1%}, 7d {k[-1][1] / k[0][1] - 1:+.1%}")
        return "\n".join(out)

    async def forecast(self, session: aiohttp.ClientSession) -> None:
        items, px = list(self.buffer), Prices(session)
        listing = "\n".join(f"{i}. {x['title']} ({x['source']})" for i, x in enumerate(items, 1))
        user = f"Time: {time.strftime('%Y-%m-%d %H:%M', time.gmtime())} UTC\n{await self._context(px)}\n\nHeadlines:\n{listing}"
        params = request_params(self.model, TASK + LIVE_HINTS, user)
        if "haiku" not in self.model:  # Claude Haiku has no server-side fallback
            params |= {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
        try:
            msg = await self.client.beta.messages.create(**params)
        except self._anthropic.AuthenticationError:
            log.warning("Claude: API key rejected; forecasts off until restart")
            self.client = None
            return
        sent = {x["id"] for x in items}  # kept until here: after a failed call they are sent again
        self.buffer = [x for x in self.buffer if x["id"] not in sent]
        rows = []
        for c in parse_calls(msg, len(items)):
            symbol = await px.symbol(c["coin"])
            if symbol is None:
                continue
            it = items[c["n"] - 1]
            rows.append({
                "id": hashlib.sha1(f"{it['id']}|{c['coin']}".encode()).hexdigest()[:16],
                "ts": int(time.time()), "coin": c["coin"], "symbol": symbol, "direction": c["direction"],
                "confidence": c["confidence"], "why_vi": c["why_vi"], "title": it["title"], "source": it["source"],
                "link": it.get("link", ""), "news_ts": it.get("ts"), "model": msg.model,
            })
        append_jsonl(self.dir / "forecasts.jsonl", rows)
        for r in rows:
            if r["confidence"] >= MIN_CONF:
                await send_telegram(session, (
                    f"🔮 Dự đoán thử: {r['coin']} {'tăng' if r['direction'] > 0 else 'giảm'} sau 24 giờ "
                    f"(tin {r['confidence']}%)\n{r['title']}\n🤖 {r['why_vi']}\nChỉ ghi lại để chấm điểm, bot không vào lệnh."
                ))

    async def settle(self, session: aiohttp.ClientSession) -> None:
        """Grade the forecasts whose 24 hours are over."""
        now, px = time.time(), Prices(session)
        done = {o["id"] for o in read_jsonl(self.dir / "outcomes.jsonl")}
        before = len(done)
        for f in read_jsonl(self.dir / "forecasts.jsonl"):
            if f["id"] in done or now - f["ts"] < DAY + 120:
                continue
            p0, p4, p24 = [await px.open_after(f["symbol"], f["ts"] + h * 3600) for h in (0, 4, 24)]
            append_jsonl(self.dir / "outcomes.jsonl", [{
                "id": f["id"], "entry": p0,
                "r4": p4 / p0 - 1 if p0 and p4 else None, "r24": p24 / p0 - 1 if p0 and p24 else None,
            }])
            done.add(f["id"])
        await self._announce(session, before, len(done), now)

    async def _announce(self, session: aiohttp.ClientSession, before: int, after: int, now: float) -> None:
        """One Telegram report a week, once there is something to report."""
        stamp = self.dir / "forecast_report.json"
        try:
            last = json.loads(stamp.read_text())["ts"]
        except (OSError, ValueError, KeyError):
            last = 0
        if after and now - last >= 7 * DAY:
            await send_telegram(session, report(load_trades(self.dir), "🎯 Bảng điểm dự đoán theo tin"))
            stamp.write_text(json.dumps({"ts": int(now)}))
