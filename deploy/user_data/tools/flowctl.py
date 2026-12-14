"""
Show the live order flow written by the flow container. Used by ./flow (and by Claude).

    ./flow                 summary of every watched pair
    ./flow GRVT            one pair, more detail
    ./flow GRVT --json     raw snapshot (all fields)
    ./flow GRVT --history 60   last 60 one-minute snapshots (score, regime, price, OI, CVD)
"""

import json
import sys
import time
from pathlib import Path


DIR = Path("/freqtrade/user_data/flow_data")


def money(x):
    if x is None:
        return "-"
    return f"{x / 1e6:+.2f}M" if abs(x) >= 1e6 else f"{x / 1e3:+.1f}k"


def usd(x):
    if x is None:
        return "-"
    return f"{x / 1e6:.2f}M" if abs(x) >= 1e6 else f"{x / 1e3:.1f}k"


def pct(x):
    return "-" if x is None else f"{x:+.2f}%"


def summary(s: dict, detail: bool) -> str:
    age = time.time() - s["ts"]
    w = s["windows"]
    lines = [
        f"== {s['symbol']}  giá {s['price']}  score {s['flow_score']:+.2f}  [{s['regime']}]"
        + ("  !! DỮ LIỆU CŨ" if s["stale"] or age > 20 else ""),
        f"   lý do: {s['regime_reason']}",
        f"   funding {pct((s['funding_rate'] or 0) * 100)}  basis {pct(s['basis_pct'])}  spread {pct(s['spread_pct'])}"
        f"  sổ lệnh (±2%) bid {usd(s['book_bid_usd'])} / ask {usd(s['book_ask_usd'])} lệch {s['book_imbalance']:+.2f}",
        f"   OI {usd(s['oi_value_usd'])}  thay đổi 5m {pct(s['oi_chg_pct'].get('5m'))} 15m {pct(s['oi_chg_pct'].get('15m'))}"
        f" 1h {pct(s['oi_chg_pct'].get('1h'))}   L/S taker {s['taker_ls_ratio']} global {s['global_ls_ratio']} top {s['top_ls_ratio']}",
    ]
    for k in ("1m", "5m", "15m", "1h"):
        x = w[k]
        lines.append(
            f"   {k:>3}: giá {pct(x['price_chg_pct'])}  CVD {money(x['cvd_usd'])} ({x['cvd_ratio']:+.2f})"
            f"  cá voi mua {usd(x['whale_buy_usd'])} bán {usd(x['whale_sell_usd'])}"
            f"  thanh lý long {usd(x['liq_long_usd'])} short {usd(x['liq_short_usd'])}  {x['trades']} lệnh"
        )
    if detail:
        for t in s["recent_whales"]:
            lines.append(f"   whale {time.strftime('%H:%M:%S', time.localtime(t['ts']))} {t['side']} {t['usd']:,}$ @ {t['price']}")
        for t in s["recent_liquidations"]:
            lines.append(f"   liq   {time.strftime('%H:%M:%S', time.localtime(t['ts']))} {t['liquidated']} {t['usd']:,}$ @ {t['price']}")
    return "\n".join(lines)


def history(sym: str, n: int) -> str:
    files = sorted((DIR / "history").glob(f"{sym}-*.jsonl"))[-2:]
    rows = []
    for f in files:
        rows += f.read_text().splitlines()
    out = ["time   price        score  regime            OI15m   CVD5m     liqL5m  liqS5m"]
    for r in rows[-n:]:
        s = json.loads(r)
        w = s["windows"]["5m"]
        out.append(
            f"{time.strftime('%H:%M', time.localtime(s['ts']))}  {str(s['price']):<11} {s['flow_score']:+.2f}  "
            f"{s['regime']:<16} {pct(s['oi_chg_pct'].get('15m')):>7} {money(w['cvd_usd']):>8} "
            f"{usd(w['liq_long_usd']):>7} {usd(w['liq_short_usd']):>7}"
        )
    return "\n".join(out)


def main(argv):
    as_json = "--json" in argv
    hist = None
    if "--history" in argv:
        i = argv.index("--history")
        hist = int(argv[i + 1]) if i + 1 < len(argv) else 60
        argv = argv[:i] + argv[i + 2:]
    names = [a for a in argv if not a.startswith("--")]
    files = sorted(DIR.glob("*.json"))
    if names:
        files = [f for f in files if any(f.stem.startswith(n.upper().replace("/", "")) for n in names)]
    if not files:
        print("Chưa có dữ liệu dòng tiền. Kiểm tra: docker compose logs flow", file=sys.stderr)
        return 1
    for f in files:
        s = json.loads(f.read_text())
        if hist:
            print(f"== {s['symbol']}\n" + history(s["symbol"], hist))
        elif as_json:
            print(json.dumps(s, indent=2, ensure_ascii=False))
        else:
            print(summary(s, detail=bool(names)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
