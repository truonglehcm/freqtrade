"""
Show what the news container sees. Used by ./news (and by Claude).

    ./news            active pauses, next macro events, recent headlines about the traded coins
    ./news --json     raw state
    ./news --log 50   last 50 logged headlines (all, with scores and the prices at that moment)
    ./news --score    grade of Claude's blind forecasts so far, and the latest ones
    ./news --backtest [--run]   exam on past news for an older Claude (without --run: cost estimate only)
"""

import json
import sys
import time
from pathlib import Path


DIR = Path("/freqtrade/user_data/news_data")


def t(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts))


def score():
    from newsforecast import load_trades, read_jsonl, report

    trades = load_trades(DIR)
    print(report(trades, "== Bảng điểm dự đoán theo tin"))
    graded = {x["id"]: x for x in trades}
    for f in read_jsonl(DIR / "forecasts.jsonl")[-15:]:
        r = graded.get(f["id"], {}).get("r24")
        result = "đang chờ" if f["id"] not in graded else "không đo được" if r is None else f"giá {r:+.1%}"
        print(f"   {t(f['ts'])} {f['coin']} {'tăng' if f['direction'] > 0 else 'giảm'} ({f['confidence']}%), "
              f"{result}: {f['title'][:90]}")
    return 0


def main(argv):
    if "--backtest" in argv:
        import asyncio

        import newsbacktest

        return asyncio.run(newsbacktest.main(argv))
    if "--score" in argv:
        return score()
    try:
        s = json.loads((DIR / "state.json").read_text())
    except (OSError, ValueError):
        print("Chưa có dữ liệu tin tức (container news chưa chạy hoặc vừa khởi động).")
        return 1
    if "--json" in argv:
        print(json.dumps(s, ensure_ascii=False, indent=1))
        return 0
    if "--log" in argv:
        n = int(argv[argv.index("--log") + 1]) if len(argv) > argv.index("--log") + 1 else 30
        lines = (DIR / "log.jsonl").read_text().splitlines()[-n:]
        for line in lines:
            r = json.loads(line)
            print(f"{t(r['seen_ts'])} [{r['scored_by']}] dir {r['direction']:+d} mức {r['strength']} "
                  f"{','.join(r['coins']) or '-'}  {r['title'][:110]}")
        return 0
    age = time.time() - s["ts"]
    print(f"== Tin tức  (cập nhật {age:.0f}s trước)" + ("  !! DỮ LIỆU CŨ" if age > 300 else ""))
    now = time.time()
    blocks = [b for b in s["block"] if b["until"] > now]
    print("Đang tạm dừng:" if blocks else "Không có lệnh tạm dừng nào.")
    for b in blocks:
        side = {"both": "mọi lệnh", "long": "long", "short": "short"}[b["side"]]
        print(f"   {b['sym']}: không mở {side} mới tới {t(b['until'])}  ({b['why']})")
    for e in s.get("next_macro", []):
        print(f"Lịch: {t(e['ts'])}  {e['name']}")
    for r in s.get("recent", [])[-15:]:
        arrow = {-1: "XẤU", 0: "  -", 1: "TỐT"}[r["direction"]]
        print(f"   {t(r['seen_ts'])} {arrow} {r['strength']}/3 {','.join(r['coins'])}: {r['title'][:100]}")
        if r.get("summary_vi"):
            print(f"      {r['summary_vi']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
