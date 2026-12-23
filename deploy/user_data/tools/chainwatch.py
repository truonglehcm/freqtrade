"""
chainwatch: on-chain watcher for the tokens behind the traded pairs.

Runs as its own container (docker-compose.yml, service "chain"). For every token in
user_data/chain_watch.json it reads the token contract's Transfer events from a public RPC node
(no API key) and follows where the tokens go:

  * to an exchange hot wallet, or to an address that has been seen forwarding to one
    (a deposit address)                       -> EXCHANGE INFLOW  = tokens made ready to sell
  * out of an exchange                         -> exchange outflow = tokens taken off the market
  * out of a wallet listed under "watch"       -> team / insider wallet moved
  * into / out of a DEX pool listed under "pools"
  * any other very large transfer, and mints

Deposit addresses are learned automatically: when wallet D sends to a known hot wallet, D is a
deposit address, and whoever sent D a large amount in the previous hours is reported as the depositor.

Fully automatic: at start and then once a day it reads the token's whole transfer history
(chainscan.py), works out the insider wallets (mint recipient, large-transfer tree, same-source
clusters, top holders) and DEX pools, and starts watching them. Nothing has to be filled in by hand;
addresses in chain_watch.json are added on top. Once a day it sends a Telegram brief.

The snapshot carries a "signal" block that FlowStrategy reads: insider / exchange inflow blocks new
longs (and closes open ones), heavy exchange outflow blocks new shorts.

Output: user_data/chain_data/<SYMBOL>.json (net flow over 1h/6h/24h, recent events), read by ./chain;
user_data/chain_data/events-<SYMBOL>.jsonl; Telegram alerts. It only observes and alerts. It never trades.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp

from notify import Commentator, send_telegram


log = logging.getLogger("chainwatch")

USER_DATA = Path(os.environ.get("FLOW_USER_DATA", "/freqtrade/user_data"))
CONFIG = USER_DATA / "chain_watch.json"
OUT_DIR = USER_DATA / "chain_data"
FLOW_DIR = USER_DATA / "flow_data"

TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO = "0x" + "0" * 40

DEFAULT_RPC = {
    "bsc": "https://bsc-rpc.publicnode.com,https://binance.llamarpc.com",
    "eth": "https://ethereum-rpc.publicnode.com,https://eth.llamarpc.com",
}
EXPLORER = {"bsc": "https://bscscan.com", "eth": "https://etherscan.io"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


POLL_S = _env_float("CHAIN_POLL_S", 15)
CONFIRMATIONS = int(_env_float("CHAIN_CONFIRMATIONS", 2))
MAX_RANGE = int(_env_float("CHAIN_MAX_RANGE", 500))  # blocks per eth_getLogs call
BACKFILL_BLOCKS = int(_env_float("CHAIN_BACKFILL_BLOCKS", 20000))  # learn from recent history at start
ALERT_USD = _env_float("CHAIN_ALERT_USD", 50000)  # one transfer to/from an exchange
ALERT_BIG_USD = _env_float("CHAIN_ALERT_BIG_USD", 250000)  # one transfer between unlabelled wallets
ALERT_WATCH_USD = _env_float("CHAIN_ALERT_WATCH_USD", 5000)  # a watched wallet sends this much
ALERT_NETFLOW_USD = _env_float("CHAIN_ALERT_NETFLOW_USD", 150000)  # net exchange inflow over 1h
ALERT_PCT_SUPPLY = _env_float("CHAIN_ALERT_PCT_SUPPLY", 0.05)  # used instead of USD when no price is known
COOLDOWN_S = _env_float("CHAIN_ALERT_COOLDOWN_MIN", 30) * 60
SCAN_ON = os.environ.get("CHAIN_AUTO_SCAN", "true").lower() in ("1", "true", "yes", "on")
SCAN_EVERY_S = _env_float("CHAIN_SCAN_EVERY_H", 24) * 3600
INSIDER_PCT = _env_float("CHAIN_INSIDER_PCT", 0.05)  # insider tokens sent to sale venues in 6h, % of supply -> no longs
OUTFLOW_PCT = _env_float("CHAIN_OUTFLOW_PCT", 0.3)  # net exchange outflow in 6h, % of supply -> no shorts
BRIEF_HOUR_UTC = _env_float("BRIEF_HOUR_UTC", 1)  # daily Telegram brief (1 UTC = 08:00 Vietnam); -1 = off
PENDING_S = 6 * 3600  # how long a large transfer is remembered while waiting for the receiver to deposit

WINDOWS = {"1h": 3600, "6h": 6 * 3600, "24h": 24 * 3600}


def short(addr: str) -> str:
    return f"{addr[:6]}…{addr[-4:]}"


def _topic_addr(topic: str) -> str:
    return "0x" + topic[-40:].lower()


@dataclass
class Labels:
    exchanges: dict[str, str] = field(default_factory=dict)
    watch: dict[str, str] = field(default_factory=dict)
    pools: dict[str, str] = field(default_factory=dict)
    deposits: dict[str, str] = field(default_factory=dict)  # learned: deposit address -> exchange name

    def name(self, addr: str) -> str:
        for d, kind in ((self.exchanges, ""), (self.watch, "★ "), (self.pools, "pool "), (self.deposits, "ví nạp ")):
            if addr in d:
                return f"{kind}{d[addr]}"
        return short(addr)


@dataclass
class TokenState:
    symbol: str
    chain: str
    contract: str
    labels: Labels
    decimals: int = 18
    supply: float = 0.0
    events: deque = field(default_factory=lambda: deque(maxlen=5000))  # (ts, kind, tokens)
    recent: deque = field(default_factory=lambda: deque(maxlen=50))  # readable recent notable events
    pending: dict = field(default_factory=dict)  # receiver -> [(ts, sender, tokens, tx)]
    last_alert: dict = field(default_factory=dict)
    last_block: int = 0
    last_ok: float = 0.0
    noted: int = 0  # notable events so far

    # ---- thresholds: USD when a price is known, otherwise share of supply
    def _is_big(self, tokens: float, usd_limit: float, price: float | None) -> bool:
        if price:
            return tokens * price >= usd_limit
        return self.supply > 0 and tokens / self.supply * 100 >= ALERT_PCT_SUPPLY * usd_limit / ALERT_USD

    def _fmt(self, tokens: float, price: float | None) -> str:
        pct = f", {tokens / self.supply * 100:.3f}% cung" if self.supply else ""
        usd = f" ≈ {tokens * price:,.0f} $" if price else ""
        return f"{tokens:,.0f} {self.symbol.replace('USDT', '')}{usd}{pct}"

    def on_transfer(
        self, ts: float, frm: str, to: str, tokens: float, tx: str, price: float | None = None, live: bool = True
    ) -> list[str]:
        """Process one Transfer. Returns alert lines (empty while backfilling: live=False)."""
        L, out = self.labels, []
        ex_from, ex_to = frm in L.exchanges, to in L.exchanges
        link = f"{EXPLORER.get(self.chain, '')}/tx/{tx}"
        kind = None

        def insider(amount: float) -> None:
            self.events.append((ts, "insider", amount))

        def note(text: str, important: bool) -> None:
            self.noted += 1
            self.recent.append({"ts": int(ts), "kind": kind, "tokens": round(tokens), "from": frm, "to": to, "tx": tx, "text": text})
            if live and important:
                out.append(f"{text}\n{link}")

        if ex_from and ex_to:
            return out  # exchange shuffling its own wallets
        if frm == ZERO:
            kind = "mint"
            note(f"🆕 MINT {self._fmt(tokens, price)} → {L.name(to)}", self._is_big(tokens, ALERT_USD, price))
        elif ex_to:
            if frm in L.deposits:
                return out  # sweep of a known deposit address: already counted when it arrived
            # frm forwards to a hot wallet -> it is a deposit address (unless we already know it as
            # an insider wallet or a pool). Report who funded it.
            known = frm in L.watch or frm in L.pools
            if not known:
                L.deposits[frm] = L.exchanges[to]
            kind = "inflow"
            funders = [] if known else [p for p in self.pending.pop(frm, []) if ts - p[0] <= PENDING_S]
            if funders:
                for _, who, amt, _tx in funders:
                    star = "★ " if who in L.watch else ""
                    if who in L.watch:
                        insider(amt)
                    note(
                        f"🚨 NẠP LÊN SÀN: {star}{L.name(who)} đã gửi {self._fmt(amt, price)} vào ví nạp {L.exchanges[to]} ({short(frm)})",
                        who in L.watch or self._is_big(amt, ALERT_USD, price),
                    )
            else:
                if frm in L.watch:
                    insider(tokens)
                note(f"🚨 NẠP LÊN SÀN: {self._fmt(tokens, price)} → {L.exchanges[to]} (từ {L.name(frm) if known else short(frm)})", frm in L.watch or self._is_big(tokens, ALERT_USD, price))
        elif to in L.deposits:
            kind = "inflow"
            star = "★ " if frm in L.watch else ""
            if frm in L.watch:
                insider(tokens)
            note(
                f"🚨 NẠP LÊN SÀN: {star}{L.name(frm)} gửi {self._fmt(tokens, price)} vào ví nạp {L.deposits[to]} ({short(to)})",
                frm in L.watch or self._is_big(tokens, ALERT_USD, price),
            )
        elif ex_from:
            kind = "outflow"
            note(f"📤 Rút khỏi sàn: {self._fmt(tokens, price)} từ {L.exchanges[frm]} → {L.name(to)}", self._is_big(tokens, ALERT_USD, price))
        elif to in L.pools:
            kind = "dex_sell"
            if frm in L.watch:
                insider(tokens)
            note(f"🔁 Bán trên DEX: {L.name(frm)} đưa {self._fmt(tokens, price)} vào {L.pools[to]}", frm in L.watch or self._is_big(tokens, ALERT_USD, price))
        elif frm in L.pools:
            kind = "dex_buy"
            note(f"🔁 Mua trên DEX: {self._fmt(tokens, price)} từ {L.pools[frm]} → {L.name(to)}", self._is_big(tokens, ALERT_BIG_USD, price))
        elif frm in L.watch:
            kind = "watch_move"
            note(f"👀 Ví theo dõi {L.name(frm)} chuyển {self._fmt(tokens, price)} → {L.name(to)}", self._is_big(tokens, ALERT_WATCH_USD, price))
        else:
            kind = "transfer"
            if self._is_big(tokens, ALERT_BIG_USD, price):
                note(f"💸 Chuyển lớn: {self._fmt(tokens, price)} {short(frm)} → {short(to)}", True)

        # Remember sizeable transfers to unlabelled wallets: the receiver may turn out to be a deposit address.
        if kind in ("transfer", "watch_move", "outflow") and (frm in L.watch or self._is_big(tokens, ALERT_WATCH_USD, price)):
            self.pending.setdefault(to, []).append((ts, frm, tokens, tx))
        if kind in ("inflow", "outflow", "dex_sell", "dex_buy", "mint"):
            self.events.append((ts, kind, tokens))
        return out

    def prune(self, now: float) -> None:
        for k in [k for k, v in self.pending.items() if now - v[-1][0] > PENDING_S]:
            del self.pending[k]

    def netflow(self, now: float, seconds: int) -> dict:
        tot = {"inflow": 0.0, "outflow": 0.0, "dex_sell": 0.0, "dex_buy": 0.0, "mint": 0.0, "insider": 0.0}
        for ts, kind, tokens in self.events:
            if ts > now - seconds:
                tot[kind] += tokens
        return tot

    def snapshot(self, now: float, price: float | None) -> dict:
        flows = {}
        for k, s in WINDOWS.items():
            t = self.netflow(now, s)
            net = t["inflow"] - t["outflow"]
            flows[k] = {
                "exchange_in": round(t["inflow"]),
                "exchange_out": round(t["outflow"]),
                "exchange_net": round(net),
                "exchange_net_usd": None if not price else round(net * price),
                "exchange_net_pct_supply": None if not self.supply else round(net / self.supply * 100, 4),
                "dex_sell": round(t["dex_sell"]),
                "dex_buy": round(t["dex_buy"]),
                "mint": round(t["mint"]),
                "insider_to_market": round(t["insider"]),
                "insider_to_market_pct_supply": None if not self.supply else round(t["insider"] / self.supply * 100, 4),
            }
        return {
            "symbol": self.symbol,
            "chain": self.chain,
            "contract": self.contract,
            "ts": int(now),
            "stale": now - self.last_ok > max(120, 6 * POLL_S),
            "last_block": self.last_block,
            "price": price,
            "supply": self.supply,
            "flows": flows,
            "signal": self.signal(now, price),
            "known_deposit_addresses": len(self.labels.deposits),
            "watched_wallets": len(self.labels.watch),
            "recent": list(self.recent)[-15:],
        }

    def signal(self, now: float, price: float | None) -> dict:
        """What the on-chain flow says about new positions. Read by FlowStrategy."""
        if not self.supply:
            return {"block_long": False, "block_short": False, "why": "no supply data"}
        t1, t6 = self.netflow(now, 3600), self.netflow(now, 6 * 3600)
        insider6 = t6["insider"] / self.supply * 100
        net1 = t1["inflow"] - t1["outflow"]
        net6 = (t6["inflow"] - t6["outflow"]) / self.supply * 100
        if insider6 >= INSIDER_PCT:
            return {"block_long": True, "block_short": False, "why": f"ví nội bộ đưa {insider6:.3f}% cung ra sàn/DEX trong 6h"}
        if net1 > 0 and self._is_big(net1, ALERT_NETFLOW_USD, price):
            return {"block_long": True, "block_short": False, "why": f"nạp ròng lên sàn 1h {net1:,.0f} token"}
        if net6 <= -OUTFLOW_PCT:
            return {"block_long": False, "block_short": True, "why": f"rút ròng khỏi sàn {-net6:.3f}% cung trong 6h"}
        return {"block_long": False, "block_short": False, "why": "không có dòng token bất thường"}

    def netflow_alert(self, now: float, price: float | None) -> str | None:
        t = self.netflow(now, 3600)
        net = t["inflow"] - t["outflow"]
        if net <= 0 or not self._is_big(net, ALERT_NETFLOW_USD, price):
            return None
        if now - self.last_alert.get("netflow", 0) < COOLDOWN_S:
            return None
        self.last_alert["netflow"] = now
        return f"🚨 DÒNG NẠP RÒNG LÊN SÀN 1 giờ: {self._fmt(net, price)} (nạp {t['inflow']:,.0f}, rút {t['outflow']:,.0f})"


# ---------------------------------------------------------------- config
def load_config(path: Path = CONFIG) -> dict:
    cfg = json.loads(path.read_text())
    for k in ("exchanges", "watch", "pools"):
        cfg[k] = {a.lower(): n for a, n in cfg.get(k, {}).items() if a.lower().startswith("0x") and len(a) == 42}
    return cfg


def load_auto(symbol: str) -> dict:
    """Wallets and pools found by the automatic history scan for this token."""
    try:
        d = json.loads((OUT_DIR / f"auto-{symbol}.json").read_text())
        return {"watch": d.get("watch", {}), "pools": d.get("pools", {})}
    except Exception:
        return {"watch": {}, "pools": {}}


def apply_labels(st: "TokenState", cfg: dict) -> None:
    """Labels = automatic scan result, overridden by what the owner wrote in chain_watch.json."""
    auto = load_auto(st.symbol)
    st.labels.exchanges = dict(cfg["exchanges"])
    st.labels.pools = {**{a: "DEX pool (tự nhận diện)" for a in auto["pools"]}, **cfg["pools"]}
    st.labels.watch = {a: n for a, n in {**auto["watch"], **cfg["watch"]}.items() if a not in st.labels.pools and a not in st.labels.exchanges}
    for a in list(st.labels.deposits):
        if a in st.labels.pools or a in st.labels.watch:
            del st.labels.deposits[a]


def labels_for(cfg: dict, learned: dict[str, str]) -> Labels:
    return Labels(dict(cfg["exchanges"]), dict(cfg["watch"]), dict(cfg["pools"]), learned)


def read_price(symbol: str) -> float | None:
    """Latest futures price from the flow container, if it is running."""
    try:
        s = json.loads((FLOW_DIR / f"{symbol}.json").read_text())
        return None if time.time() - s["ts"] > 600 else s.get("price")
    except Exception:
        return None


def _write_atomic(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, path)


# ---------------------------------------------------------------- RPC
class Rpc:
    def __init__(self, session: aiohttp.ClientSession, chain: str):
        raw = os.environ.get(f"CHAIN_RPC_{chain.upper()}") or DEFAULT_RPC.get(chain, "")
        self.urls = [u.strip() for u in raw.split(",") if u.strip()]
        if not self.urls:
            raise SystemExit(f"No RPC URL for chain '{chain}': set CHAIN_RPC_{chain.upper()} in .env")
        self.session, self.i, self.id = session, 0, 0

    async def call(self, method: str, params: list):
        last = None
        for _ in range(len(self.urls)):
            url = self.urls[self.i]
            self.id += 1
            try:
                async with self.session.post(
                    url,
                    json={"jsonrpc": "2.0", "id": self.id, "method": method, "params": params},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as r:
                    r.raise_for_status()
                    d = await r.json(content_type=None)
                if "error" in d:
                    raise RuntimeError(str(d["error"])[:200])
                return d["result"]
            except Exception as e:
                last = e
                self.i = (self.i + 1) % len(self.urls)  # try the next node
        raise RuntimeError(f"{method} failed on all RPC nodes: {last}")

    async def block_number(self) -> int:
        return int(await self.call("eth_blockNumber", []), 16)

    async def block_ts(self, n: int) -> float:
        b = await self.call("eth_getBlockByNumber", [hex(n), False])
        return float(int(b["timestamp"], 16))

    async def eth_call(self, to: str, data: str) -> int:
        return int(await self.call("eth_call", [{"to": to, "data": data}, "latest"]) or "0x0", 16)

    async def transfers(self, contract: str, lo: int, hi: int) -> list[dict]:
        return await self.call(
            "eth_getLogs", [{"address": contract, "topics": [TRANSFER_TOPIC], "fromBlock": hex(lo), "toBlock": hex(hi)}]
        )


def parse_log(lg: dict, decimals: int) -> tuple[int, str, str, float, str] | None:
    t = lg.get("topics", [])
    if len(t) != 3 or lg.get("removed"):
        return None
    raw = int(lg.get("data") or "0x0", 16) if lg.get("data") not in (None, "0x") else 0
    return int(lg["blockNumber"], 16), _topic_addr(t[1]), _topic_addr(t[2]), raw / 10**decimals, lg["transactionHash"]


# ---------------------------------------------------------------- loops
async def emit(session, claude: Commentator, st: TokenState, lines: list[str], price: float | None, now: float) -> None:
    if not lines:
        return
    head = f"⛓ {st.symbol} on-chain"
    await send_telegram(session, head + "\n" + "\n\n".join(lines[:8]))
    if any("NẠP" in x for x in lines):
        ctx = {"onchain": st.snapshot(now, price)}
        try:
            ctx["futures_flow"] = json.loads((FLOW_DIR / f"{st.symbol}.json").read_text())
        except Exception:
            pass
        note = await claude.comment(head + "\n" + "\n".join(lines[:8]), ctx)
        if note:
            await send_telegram(session, f"🤖 Claude về {st.symbol}:\n{note}")


async def token_loop(session, claude: Commentator, rpc: Rpc, st: TokenState, learned_path: Path) -> None:
    while True:  # token metadata; retry until the node answers
        try:
            st.decimals = await rpc.eth_call(st.contract, "0x313ce567") or 18
            st.supply = await rpc.eth_call(st.contract, "0x18160ddd") / 10**st.decimals
            head = await rpc.block_number() - CONFIRMATIONS
            break
        except Exception as e:
            log.warning("%s: cannot reach %s RPC: %s", st.symbol, st.chain, e)
            await asyncio.sleep(30)
    log.info("%s on %s: supply %.0f, head %d", st.symbol, st.chain, st.supply, head)

    # Backfill: learn deposit addresses and recent flow from history, without alerts.
    start = max(0, head - BACKFILL_BLOCKS)
    try:
        t_lo, t_hi = await rpc.block_ts(start), await rpc.block_ts(head)
        per_block = (t_hi - t_lo) / max(1, head - start)
        lo = start
        while lo <= head:
            hi = min(lo + MAX_RANGE - 1, head)
            for lg in await rpc.transfers(st.contract, lo, hi):
                p = parse_log(lg, st.decimals)
                if p:
                    st.on_transfer(t_lo + (p[0] - start) * per_block, p[1], p[2], p[3], p[4], read_price(st.symbol), live=False)
            lo = hi + 1
        log.info("%s: backfilled %d blocks, %d deposit addresses known", st.symbol, head - start, len(st.labels.deposits))
    except Exception as e:
        log.warning("%s: backfill incomplete: %s", st.symbol, e)
    st.last_block = head

    hist = OUT_DIR / f"events-{st.symbol}.jsonl"
    while True:
        now = time.time()
        price = read_price(st.symbol)
        try:
            head = await rpc.block_number() - CONFIRMATIONS
            lines: list[str] = []
            while st.last_block < head:
                hi = min(st.last_block + MAX_RANGE, head)
                for lg in await rpc.transfers(st.contract, st.last_block + 1, hi):
                    p = parse_log(lg, st.decimals)
                    if p:
                        before = st.noted
                        lines += st.on_transfer(now, p[1], p[2], p[3], p[4], price)
                        if st.noted > before:
                            with hist.open("a") as f:
                                for ev in list(st.recent)[before - st.noted:]:
                                    f.write(json.dumps(ev, ensure_ascii=False) + "\n")
                st.last_block = hi
            st.last_ok = now
            net = st.netflow_alert(now, price)
            if net:
                lines.append(net)
            st.prune(now)
            await emit(session, claude, st, lines, price, now)
            _write_atomic(learned_path, st.labels.deposits)
        except Exception as e:
            log.warning("%s: poll failed: %s", st.symbol, e)
        _write_atomic(OUT_DIR / f"{st.symbol}.json", st.snapshot(now, price))
        await asyncio.sleep(POLL_S)


async def wait_for_config_change(every_s: float = 30) -> None:
    mtime = CONFIG.stat().st_mtime
    while CONFIG.stat().st_mtime == mtime:
        await asyncio.sleep(every_s)


async def reload_loop(states: list[TokenState]) -> None:
    """Pick up edits to chain_watch.json (new labels) without a restart."""
    mtime = CONFIG.stat().st_mtime
    while True:
        await asyncio.sleep(30)
        try:
            m = CONFIG.stat().st_mtime
            if m != mtime:
                mtime, cfg = m, load_config()
                for st in states:
                    apply_labels(st, cfg)
                log.info("reloaded labels: %d exchange, %d watched, %d pools", len(cfg["exchanges"]), len(cfg["watch"]), len(cfg["pools"]))
        except Exception as e:
            log.warning("could not reload %s: %s", CONFIG.name, e)


async def scan_loop(session, rpc: Rpc, st: TokenState, tok: dict) -> None:
    """Find the insider wallets from the token's full history, now and then once a day."""
    import chainscan

    known: set[str] = set(load_auto(st.symbol)["watch"])
    first = not known
    while True:
        try:
            cfg = load_config()
            out = await chainscan.scan_token(rpc, st.symbol, tok, cfg)
            _write_atomic(OUT_DIR / f"auto-{st.symbol}.json", {"ts": int(time.time()), "watch": out["watch"], "pools": out["pools"]})
            apply_labels(st, cfg)
            new = set(out["watch"]) - known
            log.info("%s: scan done, %d transfers, %d wallets watched (%d new)", st.symbol, out["transfers"], len(st.labels.watch), len(new))
            if first or new:
                lines = [f"   {short(a)}  {out['watch'][a]}" for a in list(new)[:12]]
                await send_telegram(
                    session,
                    f"⛓ {st.symbol}: đã quét {out['transfers']:,} lệnh chuyển. Cây nội bộ {out['tree_wallets']} ví, đang giữ "
                    f"{out['tree_held_pct']}% cung, đã đưa lên sàn {out['tree_to_exchange_pct']}% cung.\n"
                    f"Đang canh {len(st.labels.watch)} ví" + (f", mới thêm {len(new)}:\n" + "\n".join(lines) if new else "."),
                )
            known, first = set(out["watch"]), False
        except Exception as e:
            log.warning("%s: history scan failed: %s", st.symbol, str(e)[:300])
            if first:
                await send_telegram(session, f"⛓ {st.symbol}: chưa quét được lịch sử on-chain ({str(e)[:150]}). Sẽ thử lại sau 1 giờ; cảnh báo nạp sàn vẫn chạy.")
                first = False
            await asyncio.sleep(3600)
            continue
        await asyncio.sleep(SCAN_EVERY_S)


def brief_text(states: list[TokenState], now: float) -> tuple[str, dict]:
    lines, ctx = ["🗞 Bản tin 24h"], {}
    for st in states:
        price = read_price(st.symbol)
        snap = st.snapshot(now, price)
        f24 = snap["flows"]["24h"]
        try:
            fl = json.loads((FLOW_DIR / f"{st.symbol}.json").read_text())
        except Exception:
            fl = {}
        risk = fl.get("risk") or {}
        usd = "" if f24["exchange_net_usd"] is None else f" (≈ {f24['exchange_net_usd']:+,} $)"
        lines += [
            f"\n{st.symbol}  giá {fl.get('price', '-')}  flow {fl.get('flow_score', '-')}  [{fl.get('regime', '-')}]",
            f"  on-chain 24h: lên sàn {f24['exchange_in']:,}, rút {f24['exchange_out']:,}, ròng {f24['exchange_net']:+,}{usd}",
            f"  ví nội bộ đưa ra sàn/DEX 24h: {f24['insider_to_market']:,} ({f24['insider_to_market_pct_supply']}% cung); đang canh {len(st.labels.watch)} ví",
            f"  luật premium + OI: {risk.get('stage', '-')} (giá 72h {risk.get('ret72_pct')}%, premium {risk.get('premium4h_pct')}%, OI 12h {risk.get('oi_usd_12h_pct')}%)",
            f"  tín hiệu on-chain cho bot: {snap['signal']['why']}",
        ]
        ctx[st.symbol] = {"onchain": snap, "futures_flow": fl}
    return "\n".join(lines), ctx


async def brief_loop(session, claude: Commentator, states: list[TokenState]) -> None:
    if BRIEF_HOUR_UTC < 0:
        return
    while True:
        now = time.time()
        nxt = now - now % 86400 + BRIEF_HOUR_UTC * 3600
        await asyncio.sleep((nxt - now) % 86400 or 86400)
        try:
            text, ctx = brief_text(states, time.time())
            await send_telegram(session, text)
            note = await claude.comment("Bản tin hằng ngày. Tóm tắt điều đáng chú ý nhất trong 24 giờ qua cho từng đồng.\n" + text, ctx)
            if note:
                await send_telegram(session, f"🤖 Claude:\n{note}")
        except Exception as e:
            log.warning("daily brief failed: %s", e)
        await asyncio.sleep(60)


async def main() -> None:
    cfg = load_config()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    async with aiohttp.ClientSession() as session:
        claude, rpcs, states, jobs = Commentator(), {}, [], []
        for sym, t in cfg.get("tokens", {}).items():
            contract = (t.get("contract") or "").lower()
            if not (contract.startswith("0x") and len(contract) == 42):
                log.warning("%s: no contract address in %s, skipped", sym, CONFIG.name)
                continue
            chain = t["chain"]
            learned_path = OUT_DIR / f"deposits-{sym}.json"
            try:
                learned = json.loads(learned_path.read_text())
            except Exception:
                learned = {}
            rpcs.setdefault(chain, Rpc(session, chain))
            st = TokenState(sym, chain, contract, labels_for(cfg, learned))
            apply_labels(st, cfg)
            states.append(st)
            jobs.append(token_loop(session, claude, rpcs[chain], st, learned_path))
            if SCAN_ON:
                jobs.append(scan_loop(session, rpcs[chain], st, t))
        if not jobs:
            # Nothing to watch (e.g. BTC/ETH are native coins). Stay up, quietly, and restart once the
            # config changes so new tokens are picked up; the gate in FlowStrategy then does nothing.
            log.info("no tokens with a contract address in %s; waiting for it to change", CONFIG.name)
            await wait_for_config_change()
            raise SystemExit("chain_watch.json changed, restarting")
        await asyncio.gather(reload_loop(states), brief_loop(session, claude, states), *jobs)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
