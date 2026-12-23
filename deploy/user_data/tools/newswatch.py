"""
newswatch: live news watcher for the traded pairs. Runs in the "news" container (no API key needed;
Claude is used only if ANTHROPIC_API_KEY is set).

Sources (polled):
  * Binance announcements (new listings, delistings, other)        every NEWS_POLL_S (30s)
  * RSS of large crypto news sites (NEWS_RSS, comma separated)      every NEWS_POLL_S
  * US macro calendar in user_data/macro_events.json (CPI, FOMC)    known in advance

Each new headline is scored: which coins it is about (a traded pair, or "*" = whole market), which way
(-1 bad, 0 unclear, +1 good) and how strong (0..3). Keyword rules always run; when Claude is enabled it
re-scores the headlines that matter (rate limited) and writes a one-line Vietnamese summary.

What it does with that (it never places orders):
  * Telegram alert for strong news and for any news about a traded coin.
  * Writes user_data/news_data/state.json, read by FlowStrategy:
      - around each macro event (NEWS_MACRO_BEFORE_MIN before .. NEWS_MACRO_AFTER_MIN after):
        no new trades on any pair;
      - strong bad news about a traded coin (strength >= 2) or the whole market (strength 3):
        no new longs for NEWS_BLOCK_MIN;
      - strong good news: no new shorts for NEWS_BLOCK_MIN.
  * Appends every headline with the price at that moment to news_data/log.jsonl, so that later we
    can measure which kinds of news actually moved the price before letting the bot trade on them.
  * With Claude enabled, also records blind 24h forecasts and grades them later (newsforecast.py).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import aiohttp

from newsforecast import Forecaster
from notify import send_telegram


log = logging.getLogger("newswatch")

USER_DATA = Path(os.environ.get("FREQTRADE_USER_DATA", "/freqtrade/user_data"))
OUT_DIR = USER_DATA / "news_data"
MACRO_FILE = USER_DATA / "macro_events.json"
CONFIG = USER_DATA / "config.json"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


POLL_S = _env_float("NEWS_POLL_S", 30)
BLOCK_MIN = _env_float("NEWS_BLOCK_MIN", 60)
MACRO_BEFORE_MIN = _env_float("NEWS_MACRO_BEFORE_MIN", 30)
MACRO_AFTER_MIN = _env_float("NEWS_MACRO_AFTER_MIN", 60)
ALERT_MIN_STRENGTH = _env_float("NEWS_ALERT_MIN_STRENGTH", 2)
CLAUDE_MAX_PER_HOUR = int(_env_float("NEWS_CLAUDE_MAX_PER_HOUR", 30))
MAX_ITEM_AGE_S = 6 * 3600  # ignore headlines older than this (feeds keep old items)

BINANCE_CMS = os.environ.get(
    "NEWS_BINANCE_URL",
    "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&pageNo=1&pageSize=20",
)
DEFAULT_RSS = ",".join([
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
    "https://www.theblock.co/rss.xml",
])
RSS = [u.strip() for u in os.environ.get("NEWS_RSS", DEFAULT_RSS).split(",") if u.strip()]

# Names people write in headlines, by ticker. Tickers of the traded pairs are always matched too.
ALIASES = {
    "BTC": ["bitcoin"], "ETH": ["ethereum", "ether"], "SOL": ["solana"], "XRP": ["ripple"],
    "DOGE": ["dogecoin"], "BNB": ["bnb chain", "binance coin"], "ADA": ["cardano"], "LINK": ["chainlink"],
    "AVAX": ["avalanche"], "DOT": ["polkadot"], "TRX": ["tron"], "LTC": ["litecoin"], "TON": ["toncoin"],
    "SUI": ["sui network"], "ARB": ["arbitrum"], "OP": ["optimism"],
}
MARKET_WORDS = [
    "federal reserve", "fed ", "fomc", "powell", "rate cut", "rate hike", "interest rate", "cpi",
    "inflation", "jobs report", "nonfarm", "tariff", "sec ", "crypto market", "crypto etf", "stablecoin",
    "treasury", "recession", "liquidations",
]
# (pattern, direction, strength). First match per direction wins the strength; both can match.
RULES = [
    (r"\b(hack(s|ed|ers?)?|exploit(s|ed)?|drain(s|ed)?|stolen|theft|breach)\b", -1, 3),
    (r"\b(delist(s|ing|ed)?|will (remove|delist))\b", -1, 3),
    (r"\b(halts?|suspends?|pauses?) (withdrawals|deposits|trading)\b", -1, 3),
    (r"\b(insolven(t|cy)|bankrupt(cy)?|collapse[sd]?)\b", -1, 3),
    (r"\b(sues|lawsuit|charges|indict(ed|ment)?|crackdown|bans?|banned)\b", -1, 2),
    (r"\b(rate hike|hawkish|hotter than expected|outflows?)\b", -1, 2),
    (r"\b(plunge[sd]?|crash(es|ed)?|tumble[sd]?|slump[sd]?)\b", -1, 1),
    (r"\b(will list|lists|listing|launchpool|hodler airdrop)\b", 1, 2),
    (r"\b(approve[sd]?|approval)\b.*\b(etf|fund)\b|\betf\b.*\b(approve[sd]?|approval)\b", 1, 3),
    (r"\b(rate cut|dovish|cooler than expected|inflows?)\b", 1, 2),
    (r"\b(partnership|adopts?|reserve|treasury buys?|buys? .* (btc|bitcoin|eth))\b", 1, 1),
    (r"\b(surge[sd]?|soar(s|ed)?|rall(y|ies|ied)|record high|all-time high)\b", 1, 1),
]


def traded_bases() -> list[str]:
    try:
        pairs = json.loads(CONFIG.read_text())["exchange"]["pair_whitelist"]
    except Exception:
        pairs = []
    return sorted({p.split("/")[0].upper() for p in pairs})


def find_coins(text: str, bases: list[str]) -> list[str]:
    t = f" {text.lower()} "
    out = []
    for b in bases:
        names = [b.lower()] + ALIASES.get(b, [])
        if any(re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", t) for n in names):
            out.append(b)
    if any(re.search(rf"\b{re.escape(w.strip())}\b", t) for w in MARKET_WORDS) or re.search(r"(?<![a-z])(bitcoin|btc)(?![a-z])", t):
        out.append("*")  # macro, regulation and bitcoin news move the whole market
    return out


def rule_score(text: str) -> tuple[int, int]:
    """(direction, strength) from keyword rules. Mixed signals -> direction 0."""
    t = text.lower()
    best = {-1: 0, 1: 0}
    for pat, d, s in RULES:
        if re.search(pat, t):
            best[d] = max(best[d], s)
    if best[-1] and best[1]:
        return (0, max(best.values()) - 1) if best[-1] == best[1] else ((-1, best[-1]) if best[-1] > best[1] else (1, best[1]))
    if best[-1]:
        return -1, best[-1]
    if best[1]:
        return 1, best[1]
    return 0, 0


# ---------------------------------------------------------------- macro calendar


def load_macro(path: Path = MACRO_FILE) -> list[dict]:
    try:
        ev = json.loads(path.read_text()).get("events", [])
    except Exception as e:
        log.warning("could not read %s: %s", path.name, e)
        return []
    out = []
    for e in ev:
        try:
            ts = datetime.fromisoformat(e["utc"].replace("Z", "+00:00")).timestamp()
            out.append({"ts": ts, "name": e["name"]})
        except Exception:
            continue
    return sorted(out, key=lambda x: x["ts"])


def macro_blocks(events: list[dict], now: float) -> list[dict]:
    out = []
    for e in events:
        start, end = e["ts"] - MACRO_BEFORE_MIN * 60, e["ts"] + MACRO_AFTER_MIN * 60
        if start <= now <= end:
            out.append({"sym": "*", "side": "both", "until": int(end), "why": f"lịch vĩ mô: {e['name']}"})
    return out


# ---------------------------------------------------------------- Claude scoring

CLAUDE_SYSTEM = """You score crypto news headlines for a small trading bot on Binance USDT-M futures.
For each headline decide: which coins it directly affects (tickers from the given list, or "*" when it
moves the whole crypto market, e.g. US macro, regulation, bitcoin itself), the likely direction of the
price over the next hour (-1 down, 0 unclear or already expected, 1 up) and the strength (0 noise,
1 minor, 2 notable, 3 major: hacks, delistings, exchange failures, ETF decisions, surprise rate moves).
Most headlines are opinion, recaps or price commentary: those are strength 0 or 1. Be conservative.
summary_vi: one short Vietnamese sentence saying what happened."""

SCHEMA = {
    "type": "object",
    "properties": {
        "coins": {"type": "array", "items": {"type": "string"}},
        "direction": {"type": "integer", "enum": [-1, 0, 1]},
        "strength": {"type": "integer", "enum": [0, 1, 2, 3]},
        "summary_vi": {"type": "string"},
    },
    "required": ["coins", "direction", "strength", "summary_vi"],
    "additionalProperties": False,
}


class ClaudeScorer:
    """Optional. No-op without ANTHROPIC_API_KEY or with NEWS_CLAUDE=false."""

    def __init__(self) -> None:
        self.model = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
        self.calls: deque = deque()
        self.client = None
        if os.environ.get("NEWS_CLAUDE", "true").lower() not in ("1", "true", "yes", "on"):
            return
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return
        try:
            import anthropic

            self._anthropic = anthropic
            self.client = anthropic.AsyncAnthropic(timeout=60.0, max_retries=1)
            log.info("Claude news scoring on (%s, max %d/hour)", self.model, CLAUDE_MAX_PER_HOUR)
        except ImportError:
            log.warning("ANTHROPIC_API_KEY is set but the 'anthropic' package is missing: docker compose build")

    def _allow(self, now: float) -> bool:
        while self.calls and now - self.calls[0] > 3600:
            self.calls.popleft()
        if len(self.calls) >= CLAUDE_MAX_PER_HOUR:
            return False
        self.calls.append(now)
        return True

    async def score(self, title: str, source: str, bases: list[str]) -> dict | None:
        if self.client is None or not self._allow(time.time()):
            return None
        user = f"Traded coins: {', '.join(bases) or '(none)'}\nSource: {source}\nHeadline: {title}"
        try:
            resp = await self.client.beta.messages.create(
                model=self.model,
                max_tokens=1000,
                system=CLAUDE_SYSTEM,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except self._anthropic.AuthenticationError:
            log.warning("Claude: API key rejected; news scoring off until restart")
            self.client = None
            return None
        except self._anthropic.APIError as e:
            log.warning("Claude call failed: %s", type(e).__name__)
            return None
        if resp.stop_reason != "end_turn":
            return None
        try:
            out = json.loads("".join(b.text for b in resp.content if b.type == "text"))
        except ValueError:
            return None
        out["coins"] = [c.upper() if c != "*" else c for c in out.get("coins", []) if c == "*" or c.upper() in bases]
        return out


# ---------------------------------------------------------------- sources


def _id(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def parse_rss(xml_text: str, source: str) -> list[dict]:
    items = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return items
    for it in root.iter():
        tag = it.tag.rsplit("}", 1)[-1]
        if tag not in ("item", "entry"):
            continue
        get = {c.tag.rsplit("}", 1)[-1]: c for c in it}
        title = (get["title"].text or "").strip() if "title" in get else ""
        link = ""
        if "link" in get:
            link = (get["link"].text or get["link"].attrib.get("href", "")).strip()
        when = None
        for k in ("pubDate", "published", "updated"):
            if k in get and get[k].text:
                try:
                    when = parsedate_to_datetime(get[k].text).timestamp()
                except (TypeError, ValueError):
                    try:
                        when = datetime.fromisoformat(get[k].text.replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        pass
                break
        if title:
            items.append({"id": _id(source, link or title), "source": source, "title": title, "link": link, "ts": when})
    return items


def parse_binance(data: dict) -> list[dict]:
    items = []
    for cat in (data.get("data") or {}).get("catalogs", []) or []:
        for a in cat.get("articles", []) or []:
            title = a.get("title") or ""
            code = a.get("code") or ""
            ts = a.get("releaseDate")
            items.append({
                "id": _id("binance", code or title), "source": f"Binance: {cat.get('catalogName', '')}".strip(),
                "title": title, "ts": ts / 1000 if ts else None,
                "link": f"https://www.binance.com/en/support/announcement/{code}" if code else "",
            })
    return items


async def fetch(session: aiohttp.ClientSession, url: str, as_json: bool = False):
    headers = {"User-Agent": "Mozilla/5.0 (compatible; trading-bot-newswatch)"}
    async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as r:
        r.raise_for_status()
        return await r.json(content_type=None) if as_json else await r.text()


# ---------------------------------------------------------------- state


class NewsState:
    def __init__(self, out_dir: Path = OUT_DIR) -> None:
        self.dir = out_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.seen_file = self.dir / "seen.json"
        try:
            self.seen: list[str] = json.loads(self.seen_file.read_text())
        except Exception:
            self.seen = []
        self.seen_set = set(self.seen)
        self.blocks: list[dict] = []
        self.recent: deque = deque(maxlen=50)

    def is_new(self, item_id: str) -> bool:
        if item_id in self.seen_set:
            return False
        self.seen.append(item_id)
        self.seen_set.add(item_id)
        if len(self.seen) > 5000:
            drop = self.seen[:1000]
            self.seen = self.seen[1000:]
            self.seen_set.difference_update(drop)
        return True

    def save_seen(self) -> None:
        self.seen_file.write_text(json.dumps(self.seen))

    def add_block(self, sym: str, side: str, until: float, why: str) -> None:
        self.blocks.append({"sym": sym, "side": side, "until": int(until), "why": why})

    def snapshot(self, macro: list[dict], now: float) -> dict:
        self.blocks = [b for b in self.blocks if b["until"] > now]
        upcoming = [e for e in macro if e["ts"] > now][:3]
        return {
            "ts": int(now),
            "block": self.blocks + macro_blocks(macro, now),
            "next_macro": [{"name": e["name"], "ts": int(e["ts"])} for e in upcoming],
            "recent": list(self.recent),
        }

    def write(self, snap: dict) -> None:
        tmp = self.dir / "state.json.tmp"
        tmp.write_text(json.dumps(snap, ensure_ascii=False))
        tmp.replace(self.dir / "state.json")


def price_now(base: str) -> float | None:
    try:
        return json.loads((USER_DATA / "flow_data" / f"{base}USDT.json").read_text()).get("price")
    except Exception:
        return None


async def handle(item: dict, st: NewsState, claude: ClaudeScorer, bases: list[str], session, alert: bool) -> None:
    now = time.time()
    text = item["title"]
    coins = find_coins(text, bases)
    direction, strength = rule_score(text)
    if item["source"].startswith("Binance"):
        # Binance's own announcements only matter for coins it names; listings/delistings are strong.
        coins = [c for c in coins if c != "*"]
    summary, scored_by = None, "rules"
    if coins and (strength >= 1 or item["source"].startswith("Binance")):
        c = await claude.score(text, item["source"], bases)
        if c is not None:
            coins, direction, strength, summary, scored_by = c["coins"], c["direction"], c["strength"], c["summary_vi"], "claude"
    rec = {
        **item, "seen_ts": int(now), "coins": coins, "direction": direction, "strength": strength,
        "summary_vi": summary, "scored_by": scored_by,
        "prices": {b: price_now(b) for b in bases},
    }
    with open(st.dir / "log.jsonl", "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    if not coins:
        return
    st.recent.append({k: rec[k] for k in ("seen_ts", "source", "title", "coins", "direction", "strength", "summary_vi", "link")})
    if not alert:  # first pass after a restart: record, don't act on old headlines
        return
    fresh = item.get("ts") is None or now - item["ts"] < 3600
    if strength >= 2 and direction != 0 and fresh:
        side = "long" if direction < 0 else "short"
        for c in coins:
            if c == "*" and strength < 3:
                continue  # pause the whole market only for major news
            st.add_block(c, side, now + BLOCK_MIN * 60, f"tin {'xấu' if direction < 0 else 'tốt'}: {text[:80]}")
    traded = [c for c in coins if c != "*"]
    if strength >= ALERT_MIN_STRENGTH or (traded and strength >= 1):
        arrow = {-1: "🔻 XẤU", 0: "⚪", 1: "🟢 TỐT"}[direction]
        msg = f"📰 {arrow} (mức {strength}/3) {', '.join(coins)}\n{text}"
        if summary:
            msg += f"\n🤖 {summary}"
        if strength >= 2 and direction != 0 and fresh:
            if [c for c in coins if c != "*"] or strength >= 3:
                msg += f"\nBot: không mở {'long' if direction < 0 else 'short'} mới trong {BLOCK_MIN:.0f} phút."
        if item.get("link"):
            msg += f"\n{item['link']}"
        await send_telegram(session, msg)


async def main() -> None:
    st, claude = NewsState(), ClaudeScorer()
    forecaster = Forecaster(st.dir)
    first = not st.seen  # empty history: don't alert on what the feeds already hold
    warned_macro: set[str] = set()
    async with aiohttp.ClientSession() as session:
        while True:
            now = time.time()
            bases = traded_bases()
            macro = load_macro()
            items: list[dict] = []
            try:
                items += parse_binance(await fetch(session, BINANCE_CMS, as_json=True))
            except Exception as e:
                log.warning("binance announcements: %s", type(e).__name__)
            for url in RSS:
                try:
                    items += parse_rss(await fetch(session, url), url.split("/")[2])
                except Exception as e:
                    log.warning("rss %s: %s", url.split("/")[2], type(e).__name__)
            for it in items:
                if it.get("ts") and now - it["ts"] > MAX_ITEM_AGE_S:
                    st.is_new(it["id"])
                    continue
                if st.is_new(it["id"]):
                    await handle(it, st, claude, bases, session, alert=not first)
                    if not first:
                        forecaster.add(it, now)
            st.save_seen()
            forecaster.tick(session, now)
            for e in macro:  # reminder when the pause starts
                key = f"{e['name']}@{int(e['ts'])}"
                if e["ts"] - MACRO_BEFORE_MIN * 60 <= now < e["ts"] and key not in warned_macro:
                    warned_macro.add(key)
                    mins = (e["ts"] - now) / 60
                    await send_telegram(session, f"🗓 {e['name']} sau {mins:.0f} phút. Bot tạm không mở lệnh mới "
                                                 f"tới {MACRO_AFTER_MIN:.0f} phút sau khi công bố.")
            st.write(st.snapshot(macro, now))
            first = False
            await asyncio.sleep(POLL_S)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
