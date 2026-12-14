"""
Show what the chain container sees on-chain. Used by ./chain (and by Claude).

    ./chain              net exchange flow of every watched token + recent notable transfers
    ./chain BTW          one token
    ./chain BTW --json   raw snapshot
    ./chain scan BTW [--from-block N] [--apply]
                         read the token's whole history, find the insider wallets (see chainscan.py)
"""

import json
import sys
import time
from pathlib import Path


DIR = Path("/freqtrade/user_data/chain_data")


def num(x):
    if x is None:
        return "-"
    return f"{x / 1e6:+.2f}M" if abs(x) >= 1e6 else f"{x / 1e3:+.1f}k"


def summary(s: dict) -> str:
    age = time.time() - s["ts"]
    lines = [
        f"== {s['symbol']} ({s['chain']})  block {s['last_block']}  ví nạp đã biết {s['known_deposit_addresses']}"
        f"  ví theo dõi {s['watched_wallets']}" + ("  !! DỮ LIỆU CŨ" if s["stale"] or age > 180 else "")
    ]
    for k, f in s["flows"].items():
        usd = "" if f["exchange_net_usd"] is None else f" ≈ {f['exchange_net_usd']:+,} $"
        pct = "" if f["exchange_net_pct_supply"] is None else f" ({f['exchange_net_pct_supply']:+.3f}% cung)"
        lines.append(
            f"   {k:>3}: lên sàn {num(f['exchange_in'])}  rút {num(f['exchange_out'])}  ròng {num(f['exchange_net'])}{usd}{pct}"
            f"   DEX bán {num(f['dex_sell'])} mua {num(f['dex_buy'])}"
        )
    for e in s["recent"]:
        lines.append(f"   {time.strftime('%m-%d %H:%M', time.localtime(e['ts']))} {e['text']}")
    return "\n".join(lines)


def main(argv):
    if argv and argv[0] == "scan":
        import chainscan

        return chainscan.main(argv[1:])
    names = [a.upper() for a in argv if not a.startswith("--")]
    files = [f for f in sorted(DIR.glob("*USDT.json")) if not f.name.startswith("deposits-")]
    if names:
        files = [f for f in files if any(f.stem.startswith(n) for n in names)]
    if not files:
        print("Chưa có dữ liệu on-chain. Kiểm tra: docker compose logs chain", file=sys.stderr)
        return 1
    for f in files:
        s = json.loads(f.read_text())
        print(json.dumps(s, indent=2, ensure_ascii=False) if "--json" in argv else summary(s))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
