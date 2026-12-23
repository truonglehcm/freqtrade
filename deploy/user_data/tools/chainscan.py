"""
chainscan: read a token's whole transfer history and work out which wallets belong together.

    ./chain scan XYZ                    scan (resumes where it stopped), print the report
    ./chain scan XYZ --from-block N     start at block N (the token's creation block, from the explorer)
    ./chain scan XYZ --apply            also write the suggested wallets into chain_watch.json "watch"

From every Transfer event since the token was created it rebuilds:
  * balances now -> top holders (exchanges, their deposit addresses, pools and burn addresses removed)
  * the insider tree: wallets that got tokens from the mint recipient, directly or through up to
    3 hops of large transfers. These are the team / investor / treasury / market-maker wallets.
  * clusters: wallets that received most of their tokens from the same sender
  * how much each of them has already sent to exchanges and to DEX pools

It reads public chain data only and changes nothing unless --apply is given.
The first scan can take from minutes to an hour on a public RPC node; it saves progress as it goes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from collections import defaultdict
from pathlib import Path

import aiohttp

import chainwatch as cw


log = logging.getLogger("chainscan")

DEAD = {cw.ZERO, "0x000000000000000000000000000000000000dead"}
SCAN_RANGE = int(cw._env_float("CHAIN_SCAN_RANGE", 5000))  # starting blocks per call; adapts
TREE_MIN_PCT = cw._env_float("CHAIN_TREE_MIN_PCT", 0.1)  # a transfer this big (% of supply) extends the insider tree
TREE_MAX_HOPS = int(cw._env_float("CHAIN_TREE_MAX_HOPS", 3))
WATCH_MIN_PCT = cw._env_float("CHAIN_WATCH_MIN_PCT", 0.05)  # suggest wallets holding at least this % of supply
TOP_N = int(cw._env_float("CHAIN_TOP_N", 30))
# Backward scan (node without old state) stops when the mints found add up to the whole supply and a
# few quiet days follow, or after this many days without any transfer.
EMPTY_DAYS = cw._env_float("CHAIN_SCAN_EMPTY_DAYS", 120)
BUSY_OUT = 200  # a contract with more outgoing transfers than this is treated as a pool / router


# ---------------------------------------------------------------- analysis (pure)
def analyze(transfers: list, supply_raw: int, exchanges: dict, pools: dict) -> dict:
    """
    transfers: [block, from, to, raw_amount, tx] oldest first. Returns per-wallet stats, the insider
    tree, learned deposit addresses and clusters. Amounts are returned as % of supply.
    """
    pct = lambda raw: raw / supply_raw * 100 if supply_raw else 0.0  # noqa: E731
    bal: dict[str, int] = defaultdict(int)
    stats: dict[str, dict] = {}
    inflow_from: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    def st(a: str) -> dict:
        s = stats.get(a)
        if s is None:
            s = stats[a] = {"in": 0, "out": 0, "to_exchange": 0, "to_pool": 0, "n_out": 0, "first": None, "last": None}
        return s

    # pass 1: deposit addresses = anything that ever forwarded to an exchange hot wallet
    deposits = {f: exchanges[t] for _, f, t, _, _ in transfers if t in exchanges and f not in exchanges and f not in DEAD}
    deposits = {a: n for a, n in deposits.items() if a not in pools}

    # pass 2: balances, per-wallet flows, insider tree
    roots: dict[str, int] = {}
    tree: dict[str, dict] = {}  # wallet -> {hop, parent, got}
    tree_min = supply_raw * TREE_MIN_PCT / 100
    for block, f, t, raw, _tx in transfers:
        raw = int(raw)
        if f != cw.ZERO:
            bal[f] -= raw
        if t != cw.ZERO:
            bal[t] += raw
        sf, s_t = st(f), st(t)
        sf["out"] += raw
        sf["n_out"] += 1
        s_t["in"] += raw
        for s in (sf, s_t):
            s["first"] = block if s["first"] is None else s["first"]
            s["last"] = block
        inflow_from[t][f] += raw
        if t in exchanges or t in deposits:
            sf["to_exchange"] += raw
        elif t in pools:
            sf["to_pool"] += raw
        if f == cw.ZERO and t not in DEAD:
            roots[t] = roots.get(t, 0) + raw
            tree.setdefault(t, {"hop": 0, "parent": None, "got": 0})["got"] += raw
        elif f in tree and raw >= tree_min and tree[f]["hop"] < TREE_MAX_HOPS:
            if t not in DEAD and t not in exchanges and t not in deposits and t not in pools:
                node = tree.setdefault(t, {"hop": tree[f]["hop"] + 1, "parent": f, "got": 0})
                node["got"] += raw

    # clusters: wallets that got at least half of their tokens from the same (non-exchange) sender
    by_funder: dict[str, list[str]] = defaultdict(list)
    for w, srcs in inflow_from.items():
        total = sum(srcs.values())
        if not total or w in exchanges or w in deposits or w in pools or w in DEAD:
            continue
        funder, amt = max(srcs.items(), key=lambda kv: kv[1])
        if funder in DEAD or funder in exchanges or funder in pools or funder in deposits:
            continue
        if amt * 2 >= total and pct(total) >= WATCH_MIN_PCT / 5:
            by_funder[funder].append(w)
    clusters = {f: sorted(ws, key=lambda w: -bal[w]) for f, ws in by_funder.items() if len(ws) >= 3}

    wallets = {}
    for a, s in stats.items():
        if a in DEAD:
            continue
        wallets[a] = {
            "balance_pct": round(pct(bal[a]), 4),
            "received_pct": round(pct(s["in"]), 4),
            "to_exchange_pct": round(pct(s["to_exchange"]), 4),
            "to_pool_pct": round(pct(s["to_pool"]), 4),
            "n_out": s["n_out"],
            "first_block": s["first"],
            "last_block": s["last"],
        }
    return {
        "wallets": wallets,
        "roots": {a: round(pct(v), 4) for a, v in roots.items()},
        "tree": {a: {"hop": n["hop"], "parent": n["parent"], "got_pct": round(pct(n["got"]), 4)} for a, n in tree.items()},
        "deposits": deposits,
        "clusters": clusters,
        "burned_pct": round(sum(pct(bal[d]) for d in DEAD if d != cw.ZERO and d in bal), 4),
    }


def suggest(res: dict, exchanges: dict, pools: dict, contracts: set[str]) -> tuple[dict, dict, list]:
    """Pick wallets worth watching. Returns (watch {addr: label}, pool candidates {addr: why}, top holder rows)."""
    W, tree = res["wallets"], res["tree"]
    skip = set(exchanges) | set(pools) | set(res["deposits"])
    busy = {a for a in contracts if W.get(a, {}).get("n_out", 0) > BUSY_OUT}
    watch: dict[str, str] = {}
    pool_like = {a: f"contract, {W[a]['n_out']} lệnh chuyển ra, đang giữ {W[a]['balance_pct']:.2f}%" for a in busy if a not in skip}

    def kind(a: str) -> str:
        return "contract " if a in contracts else ""

    # 1. insider tree members that still hold tokens or have fed exchanges
    for a, n in sorted(tree.items(), key=lambda kv: (kv[1]["hop"], -kv[1]["got_pct"])):
        w = W.get(a)
        if not w or a in skip or a in busy:
            continue
        if w["balance_pct"] >= WATCH_MIN_PCT or w["to_exchange_pct"] >= TREE_MIN_PCT:
            role = "Ví nhận mint" if n["hop"] == 0 else f"Nội bộ hop {n['hop']}"
            watch[a] = f"{role} ({kind(a)}giữ {w['balance_pct']:.2f}%, đã lên sàn {w['to_exchange_pct']:.2f}%)"
    # 2. top holders
    top = sorted(((a, w) for a, w in W.items() if a not in skip), key=lambda kv: -kv[1]["balance_pct"])[:TOP_N]
    rows = []
    for i, (a, w) in enumerate(top, 1):
        tag = "pool/router?" if a in busy else ("nội bộ" if a in tree else "")
        rows.append((i, a, w, tag, a in contracts))
        if a not in watch and a not in busy and w["balance_pct"] >= WATCH_MIN_PCT:
            watch[a] = f"Top {i} ({kind(a)}giữ {w['balance_pct']:.2f}%)"
    # 3. clusters: members with a meaningful balance
    for n, (funder, members) in enumerate(sorted(res["clusters"].items(), key=lambda kv: -len(kv[1])), 1):
        for a in members:
            w = W[a]
            if a not in watch and a not in skip and a not in busy and w["balance_pct"] >= WATCH_MIN_PCT / 2:
                watch[a] = f"Cụm {n} từ {cw.short(funder)} (giữ {w['balance_pct']:.2f}%)"
    return watch, pool_like, rows


def report(sym: str, res: dict, watch: dict, pool_like: dict, rows: list, n_transfers: int, lo: int, hi: int) -> str:
    W, out = res["wallets"], []
    ex_now = sum(1 for _ in res["deposits"])
    out.append(f"== {sym}: {n_transfers:,} lệnh chuyển, block {lo:,} → {hi:,}, {len(W):,} ví, {ex_now:,} ví nạp sàn đã nhận diện")
    out.append("Ví nhận mint (gốc): " + (", ".join(f"{a} {p:.2f}%" for a, p in res["roots"].items()) or "không thấy lệnh mint trong khoảng đã quét"))
    if not res["roots"]:
        out.append("  !! Không có lệnh mint: khoảng quét chưa tới lúc tạo token. Chạy lại với --from-block <block tạo contract>.")
    tree_now = sum(W[a]["balance_pct"] for a in res["tree"] if a in W)
    tree_ex = sum(W[a]["to_exchange_pct"] for a in res["tree"] if a in W)
    out.append(f"Cây nội bộ: {len(res['tree'])} ví, đang giữ {tree_now:.2f}% cung, đã đưa lên sàn {tree_ex:.2f}% cung")
    out.append(f"\nTop {len(rows)} ví đang giữ (đã bỏ sàn, ví nạp, pool đã biết):")
    for i, a, w, tag, is_c in rows:
        out.append(
            f"  {i:>2}. {a}  {w['balance_pct']:>7.3f}%  lên sàn {w['to_exchange_pct']:.2f}%  DEX {w['to_pool_pct']:.2f}%"
            f"  {'contract' if is_c else 'ví'}  {tag}"
        )
    if res["clusters"]:
        out.append("\nCụm ví cùng nguồn (≥3 ví nhận phần lớn token từ cùng một ví):")
        for funder, members in sorted(res["clusters"].items(), key=lambda kv: -len(kv[1]))[:10]:
            held = sum(W[m]["balance_pct"] for m in members)
            out.append(f"  nguồn {funder}: {len(members)} ví, đang giữ tổng {held:.2f}%")
    if pool_like:
        out.append("\nCó vẻ là pool DEX / router (nếu đúng, thêm vào \"pools\" trong chain_watch.json):")
        out += [f"  {a}  {why}" for a, why in pool_like.items()]
    out.append(f"\nĐề xuất canh {len(watch)} ví" + (":" if watch else " (không có)"))
    out += [f"  {a}  {label}" for a, label in watch.items()]
    return "\n".join(out)


# ---------------------------------------------------------------- IO
async def find_creation_block(rpc: cw.Rpc, contract: str, head: int) -> int | None:
    """Binary search for the first block where the contract has code. Needs a node that keeps old state."""
    try:
        lo, hi = 1, head
        if await rpc.call("eth_getCode", [contract, hex(lo)]) not in ("0x", None):
            return lo
        while lo + 1 < hi:
            mid = (lo + hi) // 2
            if await rpc.call("eth_getCode", [contract, hex(mid)]) in ("0x", None):
                lo = mid
            else:
                hi = mid
        return hi
    except Exception as e:
        log.warning("cannot find the creation block on this node (%s)", str(e)[:120])
        return None


async def scan_logs(rpc: cw.Rpc, contract: str, cache: Path, start: int, head: int) -> list:
    """Fetch Transfer logs start..head into the cache file (append, resumable). Returns all cached rows."""
    pos_file = cache.with_suffix(".pos")
    rows, pos = [], start
    if cache.exists() and pos_file.exists():
        saved = json.loads(pos_file.read_text())
        if saved.get("start", start) <= start or "lowest" in saved:
            rows = [json.loads(x) for x in cache.read_text().splitlines() if x]
            start, pos = saved["start"], saved["next"]
        else:
            cache.unlink()  # asked for an earlier start than what is cached: rescan
    chunk, calls, t0 = SCAN_RANGE, 0, time.time()
    with cache.open("a") as f:
        while pos <= head:
            hi = min(pos + chunk - 1, head)
            try:
                logs = await rpc.transfers(contract, pos, hi)
            except Exception as e:
                if chunk <= 50:
                    raise RuntimeError(f"node keeps refusing eth_getLogs even for 50 blocks: {e}") from e
                chunk //= 2
                continue
            for lg in logs:
                row = log_row(lg)
                if row:
                    rows.append(row)
                    f.write(json.dumps(row) + "\n")
            f.flush()
            pos = hi + 1
            pos_file.write_text(json.dumps({"start": start, "next": pos}))
            calls += 1
            if len(logs) < 2000 and chunk < 50000:
                chunk *= 2
            if calls % 20 == 0:
                done = (pos - start) / max(1, head - start + 1) * 100
                print(f"  ... {done:5.1f}%  block {pos:,}  {len(rows):,} lệnh chuyển  ({time.time() - t0:.0f}s)", flush=True)
            await asyncio.sleep(0.05)
    return rows


async def scan_back(rpc: cw.Rpc, contract: str, cache: Path, head: int, supply_raw: int = 0) -> int:
    """
    For nodes that cannot tell when the contract was created: read Transfer logs backwards from the
    head until EMPTY_DAYS days pass without a single transfer (= before the token existed).
    Rows go to the cache; returns the first block of the history. Resumable.
    """
    pos_file = cache.with_suffix(".pos")
    saved = json.loads(pos_file.read_text()) if pos_file.exists() else {}
    top = saved.get("next", head + 1) - 1  # forward scans continue after this block
    hi = saved.get("back", top)
    lowest = saved.get("lowest")
    minted = int(saved.get("minted", 0))  # mints minus burns seen so far
    try:
        span = min(200_000, top - 1)
        per_day = span / max(1.0, (await rpc.block_ts(top) - await rpc.block_ts(top - span))) * 86400
    except Exception:
        per_day = 30_000
    empty_limit, quiet_limit = int(per_day * EMPTY_DAYS), int(per_day * min(3, EMPTY_DAYS))
    chunk, calls, t0 = SCAN_RANGE, 0, time.time()
    with cache.open("a") as f:
        while hi >= 1:
            lo = max(1, hi - chunk + 1)
            try:
                logs = await rpc.transfers(contract, lo, hi)
            except Exception as e:
                if chunk <= 50:
                    raise RuntimeError(f"node keeps refusing eth_getLogs even for 50 blocks: {e}") from e
                chunk //= 2
                continue
            for lg in logs:
                row = log_row(lg)
                if row:
                    f.write(json.dumps(row) + "\n")
                    lowest = row[0] if lowest is None else min(lowest, row[0])
                    if row[1] == cw.ZERO:
                        minted += int(row[3])
                    elif row[2] == cw.ZERO:
                        minted -= int(row[3])
            f.flush()
            hi = lo - 1
            pos_file.write_text(json.dumps({"start": hi + 1, "next": top + 1, "back": hi, "lowest": lowest, "minted": str(minted)}))
            calls += 1
            if len(logs) < 2000 and chunk < 50000:
                chunk *= 2
            if calls % 20 == 0:
                print(f"  ... lùi tới block {hi:,} ({time.time() - t0:.0f}s)", flush=True)
            if lowest is not None and lowest - hi > empty_limit:
                break
            if lowest is not None and supply_raw and minted >= supply_raw * 0.99 and lowest - hi > quiet_limit:
                break  # every token in existence is accounted for
            if lowest is None and top - hi > empty_limit * 4:
                raise RuntimeError("no Transfer events found: wrong contract address or the node has no history")
            await asyncio.sleep(0.05)
    start = lowest if lowest is not None else hi + 1
    pos_file.write_text(json.dumps({"start": start, "next": top + 1}))
    return start


def log_row(lg: dict) -> list | None:
    t = lg.get("topics", [])
    if len(t) != 3 or lg.get("removed"):
        return None
    raw = int(lg["data"], 16) if lg.get("data") not in (None, "0x") else 0  # exact integer
    return [int(lg["blockNumber"], 16), cw._topic_addr(t[1]), cw._topic_addr(t[2]), str(raw), lg["transactionHash"]]


async def contracts_among(rpc: cw.Rpc, addrs: list[str]) -> set[str]:
    out = set()
    for a in addrs:
        try:
            if await rpc.call("eth_getCode", [a, "latest"]) not in ("0x", None):
                out.add(a)
        except Exception:
            pass
    return out


async def scan_token(rpc: cw.Rpc, key: str, tok: dict, cfg: dict, from_block: int | None = None) -> dict:
    """Scan (or continue scanning) one token and analyse it. Returns watch / pool suggestions and the report."""
    contract = tok["contract"].lower()
    cw.OUT_DIR.mkdir(parents=True, exist_ok=True)
    cache = cw.OUT_DIR / f"scan-{key}.jsonl"
    pos_file = cache.with_suffix(".pos")
    head = await rpc.block_number() - cw.CONFIRMATIONS
    supply_raw = await rpc.eth_call(contract, "0x18160ddd")
    saved = json.loads(pos_file.read_text()) if pos_file.exists() else {}
    if from_block is None and "back" not in saved:
        from_block = saved.get("start")
    if from_block is None and "back" not in saved:
        from_block = await find_creation_block(rpc, contract, head)
    if from_block is None:
        print(f"{key}: node không cho tra block tạo contract, quét lùi từ block mới nhất", flush=True)
        from_block = await scan_back(rpc, contract, cache, head, supply_raw)
    print(f"{key}: quét block {from_block:,} → {head:,} trên {tok['chain']}", flush=True)
    rows = await scan_logs(rpc, contract, cache, from_block, head)
    rows.sort(key=lambda r: r[0])  # stable: keeps log order inside a block
    res = analyze(rows, supply_raw, cfg["exchanges"], cfg["pools"])
    # which candidates are contracts (vesting, multisig, pools) rather than plain wallets
    cand = set(res["tree"]) | set(res["clusters"])
    cand |= {a for a, _ in sorted(res["wallets"].items(), key=lambda kv: -kv[1]["balance_pct"])[: TOP_N * 2]}
    contracts = await contracts_among(rpc, sorted(cand))
    watch, pool_like, top = suggest(res, cfg["exchanges"], cfg["pools"], contracts)
    text = report(key, res, watch, pool_like, top, len(rows), from_block, head)
    cw._write_atomic(
        cw.OUT_DIR / f"scan-{key}-report.json",
        {"ts": int(time.time()), "from_block": from_block, "to_block": head, "roots": res["roots"], "tree": res["tree"],
         "clusters": res["clusters"], "watch_suggested": watch, "pool_candidates": pool_like,
         "top": [{"rank": i, "address": a, **w, "tag": tag, "contract": c} for i, a, w, tag, c in top]},
    )
    tree_w = [a for a in res["tree"] if a in res["wallets"]]
    return {
        "watch": watch, "pools": pool_like, "text": text, "transfers": len(rows),
        "tree_wallets": len(tree_w),
        "tree_held_pct": round(sum(res["wallets"][a]["balance_pct"] for a in tree_w), 2),
        "tree_to_exchange_pct": round(sum(res["wallets"][a]["to_exchange_pct"] for a in tree_w), 2),
    }


async def run(sym: str, from_block: int | None, apply: bool) -> int:
    cfg = cw.load_config()
    key = next((k for k in cfg.get("tokens", {}) if k.startswith(sym.upper())), None)
    if not key:
        print(f"Không có token '{sym}' trong {cw.CONFIG.name}", file=sys.stderr)
        return 1
    tok = cfg["tokens"][key]
    async with aiohttp.ClientSession() as session:
        out = await scan_token(cw.Rpc(session, tok["chain"]), key, tok, cfg, from_block)
    print(out["text"])
    watch = out["watch"]
    if apply and watch:
        raw = json.loads(cw.CONFIG.read_text())
        have = {a.lower() for a in raw.get("watch", {})}
        new = {a: f"{key.replace('USDT', '')}: {label}" for a, label in watch.items() if a not in have}
        raw.setdefault("watch", {}).update(new)
        cw.CONFIG.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n")
        print(f"\nĐã thêm {len(new)} ví vào \"watch\" trong {cw.CONFIG.name}.")
    elif watch:
        print("\nContainer chain tự quét và tự canh các ví này mỗi ngày; --apply chỉ cần khi anh muốn ghi cố định vào chain_watch.json.")
    return 0


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    apply = "--apply" in argv
    from_block = None
    if "--from-block" in argv:
        from_block = int(argv[argv.index("--from-block") + 1])
        argv = [a for i, a in enumerate(argv) if i not in (argv.index("--from-block"), argv.index("--from-block") + 1)]
    names = [a for a in argv if not a.startswith("--")]
    if len(names) != 1:
        print(__doc__, file=sys.stderr)
        return 1
    return asyncio.run(run(names[0], from_block, apply))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
