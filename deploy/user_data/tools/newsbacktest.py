"""
Exam on past news for a Claude version that does not know the answers.

A current Claude model has read about 2026 already, so its opinion on old headlines is hindsight. Claude
Opus 4.6 was trained on data up to August 2025. This script gives it every crypto headline published after
that and grades its forecasts with the real prices, using the same grading rule as the live forecasts.

    ./news --backtest          count the headlines and estimate the cost; spends nothing
    ./news --backtest --run    send them to Claude (Batch API, half price), wait, grade, report

Safe to interrupt: progress is in news_data/backtest/, and running it again continues from there.

How it avoids fooling itself:
  * Headlines: everything in the public sitemaps of The Block and Decrypt, nothing hand-picked.
    Time = last modification, never earlier than publication. Articles edited long after are dropped.
  * Each request holds headlines from random dates, without dates, in random order: a later headline must not
    give away how an earlier one ended.
  * The prompt has none of the lessons we learned from this period.
  * Entry at the next full hour, cost included. One position per coin at a time. Funding is not included.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone

import aiohttp

import newsforecast as nf


START = datetime(2025, 9, 1, tzinfo=timezone.utc).timestamp()  # first month after the training data ends
MODEL = "claude-opus-4-6"
PRICE = (5 / 2, 25 / 2)  # USD per million tokens, input/output, Batch API
PER_REQUEST = 25
DIR = nf.Path(os.environ.get("FREQTRADE_USER_DATA", "/freqtrade/user_data")) / "news_data" / "backtest"
UA = {"User-Agent": "Mozilla/5.0 (compatible; trading-bot-newswatch)"}
LOC = re.compile(r"<loc>(.*?)</loc>\s*<lastmod>(.*?)</lastmod>")


def _ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def parse_theblock(xml: str) -> list[dict]:
    out = []
    for url, mod in LOC.findall(xml):
        m = re.search(r"/news/[^/]+/(\d{4}-\d\d-\d\d)-(.*?)(?:-\d+)?$", url)
        if m:
            day, ts = _ts(m[1] + "T00:00:00+00:00"), _ts(mod)
            if 0 <= ts - day < 2 * nf.DAY:  # else: edited long after publication, true time unknown
                out.append({"ts": ts, "title": m[2].replace("-", " "), "source": "The Block"})
    return out


def parse_decrypt(xml: str) -> list[dict]:
    """Decrypt numbers its articles in order, so an article modified long after a later-numbered one was
    edited afterwards and its true time is unknown."""
    rows = []
    for url, mod in LOC.findall(xml):
        m = re.search(r"decrypt\.co/(\d+)/([^/]+)$", url)
        if m:
            rows.append((int(m[1]), _ts(mod), m[2].replace("-", " ")))
    out, earliest = [], float("inf")
    for _, ts, title in sorted(rows, reverse=True):
        earliest = min(earliest, ts)
        if ts - earliest < 6 * 3600:
            out.append({"ts": ts, "title": title, "source": "Decrypt"})
    return out


async def headlines(session: aiohttp.ClientSession) -> list[dict]:
    async def get(url: str) -> str:
        async with session.get(url, headers=UA, timeout=aiohttp.ClientTimeout(total=90)) as r:
            r.raise_for_status()
            return await r.text()

    rows = []
    for url in re.findall(r"<loc>(.*?post_type_post_\d+\.xml)</loc>", await get("https://www.theblock.co/sitemap_tbco_index.xml")):
        rows += parse_theblock(await get(url))
    # every file, not only the recent ones: the dates in Decrypt's index don't match the files behind it
    files = re.findall(r"<loc>(https://decrypt\.co/post-sitemap\d*\.xml)</loc>", await get("https://decrypt.co/sitemap_index.xml"))
    rows += parse_decrypt("".join([await get(u) for u in files]))
    seen, out = set(), []
    for r in sorted(rows, key=lambda x: x["ts"]):
        if START <= r["ts"] < time.time() - 26 * 3600 and r["title"] not in seen:
            seen.add(r["title"])
            out.append(r)
    found = {r["source"] for r in out}
    if found != {"The Block", "Decrypt"}:
        raise RuntimeError(f"a source returned no headlines (got only {found}): its sitemap has changed")
    return out


def groups(items: list[dict]) -> list[list[int]]:
    order = list(range(len(items)))
    random.Random(20261223).shuffle(order)
    return [order[i:i + PER_REQUEST] for i in range(0, len(order), PER_REQUEST)]


def estimate(items: list[dict]) -> float:
    n = len(groups(items))
    tokens_in = n * 900 + sum(len(x["title"]) for x in items) / 4 + 4 * len(items)
    tokens_out = n * 400  # a few forecasts per request; 1500 is the hard limit
    return (tokens_in * PRICE[0] + tokens_out * PRICE[1]) / 1e6


async def ask_claude(items: list[dict]) -> list[dict]:
    import anthropic

    client = anthropic.AsyncAnthropic()
    file = DIR / "batch.json"
    if file.exists():
        batch_id = json.loads(file.read_text())["id"]
    else:
        reqs = []
        for i, g in enumerate(groups(items)):
            listing = "\n".join(f"{k}. {items[j]['title']}" for k, j in enumerate(g, 1))
            user = f"The headlines are from different dates, in random order. They come from web addresses, so punctuation is missing.\n\n{listing}"
            reqs.append({"custom_id": f"g{i}", "params": nf.request_params(MODEL, nf.TASK, user, 1500)})
        batch_id = (await client.messages.batches.create(requests=reqs)).id
        file.write_text(json.dumps({"id": batch_id}))
    while (b := await client.messages.batches.retrieve(batch_id)).processing_status != "ended":
        c = b.request_counts
        print(f"Claude đang đọc: xong {c.succeeded}/{c.succeeded + c.processing + c.errored}", flush=True)
        await asyncio.sleep(60)
    out, usage, failed = [], [0, 0], 0
    gs = groups(items)
    async for r in await client.messages.batches.results(batch_id):
        if r.result.type != "succeeded":
            failed += 1
            continue
        usage[0] += r.result.message.usage.input_tokens
        usage[1] += r.result.message.usage.output_tokens
        g = gs[int(r.custom_id[1:])]
        out += [{**c, **items[g[c["n"] - 1]]} for c in nf.parse_calls(r.result.message, len(g))]
    print(f"Chi phí thật: {(usage[0] * PRICE[0] + usage[1] * PRICE[1]) / 1e6:.2f} USD. Yêu cầu lỗi: {failed}/{len(gs)}")
    return out


async def add_returns(calls: list[dict], px: nf.Prices) -> list[dict]:
    """Entry at the open of the next full hour. Coins without a USDT perpetual at that time are dropped."""
    trades, by_symbol = [], {}
    for c in calls:
        s = await px.symbol(c["coin"])
        if s:
            by_symbol.setdefault(s, []).append({**c, "news_ts": c["ts"], "ts": (int(c["ts"]) // 3600 + 1) * 3600})
    for s, cs in by_symbol.items():
        opens, start, end = {}, min(c["ts"] for c in cs), max(c["ts"] for c in cs) + 25 * 3600
        while start < end:
            k = await px.klines(s, "1h", start, 1000)
            if not k:
                break
            opens.update(k)
            start = k[-1][0] + 3600
            await asyncio.sleep(0.2)
        for c in cs:
            p = [opens.get(c["ts"] + h * 3600) for h in (0, 4, 24)]
            if p[0] and p[2]:
                trades.append({**c, "symbol": s, "r4": p[1] / p[0] - 1 if p[1] else None, "r24": p[2] / p[0] - 1})
    return trades


async def main(argv: list[str]) -> int:
    DIR.mkdir(parents=True, exist_ok=True)
    async with aiohttp.ClientSession() as session:
        file = DIR / "headlines.jsonl"
        if not file.exists():  # frozen at the first run, so that a resumed run asks and grades the same list
            print("Đang tải tiêu đề tin (khoảng một phút)...", flush=True)
            nf.append_jsonl(file, await headlines(session))
        items = nf.read_jsonl(file)
        day = lambda t: time.strftime("%d/%m/%Y", time.gmtime(t))  # noqa: E731
        print(f"{len(items)} tiêu đề, từ {day(items[0]['ts'])} tới {day(items[-1]['ts'])}. "
              f"Model: {MODEL}. Chi phí ước tính: khoảng {estimate(items):.1f} USD.")
        if "--run" not in argv:
            print("Chưa tốn gì. Để chạy thật, thêm --run")
            return 0
        if not os.environ.get("ANTHROPIC_API_KEY"):
            print("Thiếu ANTHROPIC_API_KEY trong .env")
            return 1
        calls = await ask_claude(items)
        trades = await add_returns(calls, nf.Prices(session))
        (DIR / "trades.jsonl").unlink(missing_ok=True)
        nf.append_jsonl(DIR / "trades.jsonl", trades)
        text = nf.report(trades, f"🎯 Thi lại quá khứ: {MODEL} đọc {len(items)} tiêu đề, chọn {len(calls)} tin")
        print("\n" + text)
        await nf.send_telegram(session, text)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
