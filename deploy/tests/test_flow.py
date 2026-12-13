"""
Checks for the order-flow monitor and FlowStrategy. Runs inside the bot image, no network needed:

    docker compose run --rm --no-deps --entrypoint python flow /freqtrade/user_data/../tests/test_flow.py
(see README: "Kiểm tra code dòng tiền")
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace


HERE = Path(__file__).resolve().parent
UD = Path(os.environ.get("FLOW_USER_DATA", HERE.parent / "user_data"))
sys.path.insert(0, str(UD / "tools"))
sys.path.insert(0, str(UD / "strategies"))

import flowwatch as fw  # noqa: E402


def trade(ts, price, usd, sell):
    return {"e": "aggTrade", "s": "XUSDT", "p": str(price), "q": str(usd / price), "T": int(ts * 1000), "m": sell}


def test_classify():
    assert fw.classify(None, None, 0, 0, 0, 0)[0] == "NEUTRAL"
    assert fw.classify(5, 3, 0.4, 0.5, 0, 0)[0] == "PUMP_NEW_LONGS"
    assert fw.classify(5, 3, -0.3, 0.0, 0, 0)[0] == "DISTRIBUTION"  # price up, takers selling
    assert fw.classify(5, 0.5, 0.2, -0.6, 0, 0)[0] == "DISTRIBUTION"  # price up, whales selling
    assert fw.classify(5, -3, 0.3, 0.2, 0, 50_000)[0] == "SHORT_SQUEEZE"
    assert fw.classify(5, None, 0.3, 0.2, 0, 50_000)[0] == "SHORT_SQUEEZE"  # OI unknown, liqs decide
    assert fw.classify(-5, -3, -0.3, -0.2, 50_000, 0)[0] == "LONG_FLUSH"
    assert fw.classify(-5, 3, -0.3, -0.2, 0, 0)[0] == "DUMP_NEW_SHORTS"
    assert fw.classify(0.2, 0, 0.3, 0.1, 0, 0)[0] == "ACCUMULATION"
    assert fw.classify(0.2, 0, 0.05, 0.1, 0, 0)[0] == "NEUTRAL"
    assert fw.classify(5, None, 0.4, 0.5, 0, 0)[0] == "NEUTRAL"  # pump without OI data is not called


def test_state_windows():
    st = fw.FlowState("XUSDT")
    now = time.time()
    st.on_agg_trade(trade(now - 600, 1.00, 1000, False))  # before 5m window: reference price
    st.on_agg_trade(trade(now - 100, 1.02, 3000, False))
    st.on_agg_trade(trade(now - 50, 1.05, 10_000, False))  # whale buy (>= 5000)
    st.on_agg_trade(trade(now - 10, 1.05, 1000, True))
    st.on_force_order({"o": {"s": "XUSDT", "S": "BUY", "q": "1000", "p": "1.05", "ap": "1.05", "z": "1000", "T": int((now - 5) * 1000)}})
    st.on_depth({"b": [["1.049", "10000"]], "a": [["1.051", "2000"]]})
    st.on_mark_price({"p": "1.05", "i": "1.04", "r": "0.0001", "T": 0})
    st.on_open_interest(now - 1000, 100_000)
    st.on_open_interest(now, 110_000)
    s = st.snapshot(now)
    w5 = s["windows"]["5m"]
    assert w5["buy_usd"] == 13_000 and w5["sell_usd"] == 1000, w5
    assert w5["whale_buy_usd"] == 10_000 and w5["whale_sell_usd"] == 0
    assert w5["liq_short_usd"] == 1050 and w5["liq_long_usd"] == 0
    assert abs(w5["price_chg_pct"] - 5.0) < 1e-6, w5
    assert s["oi_chg_pct"]["15m"] == 10.0
    assert s["book_imbalance"] > 0.6
    assert s["flow_score"] > 0.5
    assert s["regime"] == "PUMP_NEW_LONGS", s["regime_reason"]
    assert not s["stale"]
    assert s["recent_whales"][0]["side"] == "BUY"


def test_stale():
    st = fw.FlowState("XUSDT")
    now = time.time()
    st.on_agg_trade(trade(now - 300, 1, 100, False))
    assert st.snapshot(now)["stale"]


def test_alerts_and_cooldown():
    a = fw.Alerter(session=None)
    st = fw.FlowState("XUSDT")
    now = time.time()
    st.on_depth({"b": [["0.99", "1"]], "a": [["1.01", "1"]]})
    st.on_agg_trade(trade(now - 400, 1.00, 100, False))
    st.on_agg_trade(trade(now - 2, 1.10, 30_000, False))  # +10% in 5m and a 30k whale
    st.on_force_order({"o": {"s": "XUSDT", "S": "SELL", "q": "30000", "p": "1", "ap": "1", "z": "30000", "T": int((now - 1) * 1000)}})
    st.on_mark_price({"p": "1.1", "i": "1.1", "r": "0.002", "T": 0})
    lines = a.check(st.snapshot(now))
    text = "\n".join(lines)
    for key in ("Thanh lý", "Lệnh lớn BUY", "Funding", "Giá +"):
        assert key in text, (key, lines)
    assert a.check(st.snapshot(now + 5)) == []  # cooldown


def test_pair_to_symbol():
    assert fw.pair_to_symbol("BTW/USDT:USDT") == "BTWUSDT"
    assert fw.pair_to_symbol("GRVT/USDT:USDT") == "GRVTUSDT"


def test_strategy_rules():
    try:
        import FlowStrategy as fsmod
    except ImportError as e:  # needs freqtrade (run inside the container)
        print("skip strategy test:", e)
        return
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "flow_data").mkdir()
        strat = fsmod.FlowStrategy.__new__(fsmod.FlowStrategy)
        strat.config = {"user_data_dir": d}

        def put(**kw):
            snap = {"ts": int(time.time()), "stale": False, "spread_pct": 0.05, "flow_score": 0.0,
                    "regime": "NEUTRAL", "funding_rate": 0.0001}
            snap.update(kw)
            (Path(d) / "flow_data" / "GRVTUSDT.json").write_text(json.dumps(snap))
            return strat._flow("GRVT/USDT:USDT")

        assert strat._side_allowed(put(flow_score=0.5), "long")[0]
        assert not strat._side_allowed(put(flow_score=0.5, regime="DISTRIBUTION"), "long")[0]
        assert not strat._side_allowed(put(flow_score=0.5, funding_rate=0.002), "long")[0]
        assert not strat._side_allowed(put(flow_score=0.5, spread_pct=1.0), "long")[0]
        assert not strat._side_allowed(put(flow_score=0.2), "long")[0]
        assert strat._side_allowed(put(flow_score=-0.5), "short")[0]
        assert not strat._side_allowed(put(flow_score=-0.5, regime="SHORT_SQUEEZE"), "short")[0]
        assert put(ts=int(time.time()) - 60) is None  # too old
        assert put(stale=True) is None

        long_t, short_t = SimpleNamespace(is_short=False), SimpleNamespace(is_short=True)
        now = None
        put(flow_score=-0.5)
        assert strat.custom_exit("GRVT/USDT:USDT", long_t, now, 1, 0)
        assert strat.custom_exit("GRVT/USDT:USDT", short_t, now, 1, 0) is None
        put(flow_score=0.1, regime="SHORT_SQUEEZE")
        assert strat.custom_exit("GRVT/USDT:USDT", short_t, now, 1, 0)
        assert strat.custom_exit("GRVT/USDT:USDT", long_t, now, 1, 0) is None
        put(stale=True, flow_score=-0.9)
        assert strat.custom_exit("GRVT/USDT:USDT", long_t, now, 1, 0) is None  # no data -> stoploss rules


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"{len(tests)} tests passed")
