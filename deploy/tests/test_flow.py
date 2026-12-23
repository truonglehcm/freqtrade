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

# The tests use small-cap thresholds; the shipped defaults (BTC/ETH) are larger.
for _k, _v in {"FLOW_WHALE_USD": "5000", "FLOW_ALERT_LIQ_USD": "20000", "FLOW_ALERT_WHALE_USD": "25000"}.items():
    os.environ.setdefault(_k, _v)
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


def test_risk_rule():
    now = 1_000_000.0
    hot = [1.0] * 72 + [1.3]  # +30% in 72h
    r = fw.RiskRule()
    assert r.check(now, 1.3, -1) is None  # no inputs yet
    r.update(hot, [-0.01] * 4, [100.0] * 12 + [85.0], now)  # premium only -1%
    assert r.check(now, 1.3, -1) is None
    r.update([1.0] * 73, [-0.03] * 4, [100.0] * 12 + [85.0], now)  # not hot
    assert r.check(now, 1.3, -1) is None
    r.update(hot, [-0.03] * 4, [100.0] * 12 + [95.0], now)  # OI only -5%
    assert r.check(now, 1.3, -1) is None
    r.update(hot, [-0.03] * 4, [100.0] * 12 + [85.0], now)
    stage, text = r.check(now, 1.3, 500)
    assert stage == "risk" and "không tự vào lệnh" in text
    assert r.check(now + 2, 1.3, -1) is None  # stage 1 fires once
    assert r.check(now + 60, 1.4, -1) is None  # new high
    assert r.check(now + 120, 1.3, 800) is None  # -7% only
    assert r.check(now + 180, 1.27, 800) is None  # -9% but takers still buying
    stage, text = r.check(now + 240, 1.27, -800)
    assert stage == "confirm" and r.as_dict(now + 240)["stage"] == "confirmed"
    assert r.check(now + 300, 1.2, -800) is None  # stage 2 fires once
    # stage 2 must come within RISK_WAIT_H; afterwards nothing until re-arm
    r2 = fw.RiskRule()
    r2.update(hot, [-0.03] * 4, [100.0] * 12 + [85.0], now)
    assert r2.check(now, 1.3, -1)[0] == "risk"
    late = now + fw.RISK_WAIT_S + 10
    assert r2.check(late, 1.0, -800) is None and r2.as_dict(late)["stage"] == "expired"
    # stale inputs never arm
    r3 = fw.RiskRule()
    r3.update(hot, [-0.03] * 4, [100.0] * 12 + [85.0], now - 7200)
    assert r3.check(now, 1.3, -1) is None


def test_pair_to_symbol():
    assert fw.pair_to_symbol("BTC/USDT:USDT") == "BTCUSDT"
    assert fw.pair_to_symbol("ETH/USDT:USDT") == "ETHUSDT"


def test_chain_rules():
    import chainwatch as cw

    HOT, TEAM, DEP, DEP2, POOL, X, Y = ["0x" + c * 40 for c in ("a", "b", "c", "d", "e", "f", "1")]
    lab = cw.Labels(exchanges={HOT: "Binance"}, watch={TEAM: "Team 1"}, pools={POOL: "Pancake"})
    st = cw.TokenState("XUSDT", "bsc", "0x" + "9" * 40, lab, supply=1_000_000_000)
    t, price = 1_000_000.0, 0.1
    # small retail transfer: nothing
    assert st.on_transfer(t, X, Y, 1000, "0x1", price) == []
    # team wallet sends 2M (200k $) to an unknown address: watched-wallet alert, remembered
    out = st.on_transfer(t + 1, TEAM, DEP, 2_000_000, "0x2", price)
    assert len(out) == 1 and "Ví theo dõi" in out[0] and "bscscan.com/tx/0x2" in out[0]
    # that address forwards to Binance: it is a deposit address, the team wallet is named as depositor
    out = st.on_transfer(t + 600, DEP, HOT, 2_000_000, "0x3", price)
    assert len(out) == 1 and "NẠP LÊN SÀN" in out[0] and "Team 1" in out[0]
    assert lab.deposits == {DEP: "Binance"}
    # next time the deposit address receives, the alert comes immediately, and the sweep is not double counted
    out = st.on_transfer(t + 700, TEAM, DEP, 1_000_000, "0x4", price)
    assert len(out) == 1 and "NẠP LÊN SÀN" in out[0]
    assert st.on_transfer(t + 800, DEP, HOT, 1_000_000, "0x5", price) == []
    f = st.snapshot(t + 900, price)["flows"]["1h"]
    assert f["exchange_in"] == 3_000_000 and f["exchange_net_usd"] == 300_000
    # withdrawal from the exchange and a DEX sale by the team
    assert "Rút khỏi sàn" in st.on_transfer(t + 900, HOT, Y, 600_000, "0x6", price)[0]
    assert "Bán trên DEX" in st.on_transfer(t + 901, TEAM, POOL, 10_000, "0x7", price)[0]
    f = st.snapshot(t + 902, price)["flows"]["1h"]
    assert f["exchange_net"] == 2_400_000 and f["dex_sell"] == 10_000
    # net-inflow alert fires once per cooldown
    assert "DÒNG NẠP RÒNG" in st.netflow_alert(t + 902, price)
    assert st.netflow_alert(t + 903, price) is None
    # backfill mode learns but stays silent; small deposits are recorded without an alert
    assert st.on_transfer(t + 950, X, HOT, 5_000_000, "0x8", price, live=False) == [] and X in lab.deposits
    assert st.on_transfer(t + 960, Y, DEP2, 100, "0x9", price) == []
    # without a price the threshold falls back to a share of supply (0.05% = 500k tokens)
    assert st.on_transfer(t + 970, HOT, Y, 400_000, "0xa", None) == []
    assert len(st.on_transfer(t + 971, HOT, Y, 600_000, "0xb", None)) == 1
    # log parsing
    lg = {
        "topics": [cw.TRANSFER_TOPIC, "0x" + "0" * 24 + "a" * 40, "0x" + "0" * 24 + "b" * 40],
        "data": hex(5 * 10**18), "blockNumber": "0x10", "transactionHash": "0xabc",
    }
    assert cw.parse_log(lg, 18) == (16, HOT, TEAM, 5.0, "0xabc")
    assert cw.parse_log({**lg, "topics": lg["topics"][:2]}, 18) is None
    cfg = cw.load_config(UD / "chain_watch.json")
    assert cfg["tokens"] == {} and all(a == a.lower() for a in cfg["exchanges"])


def test_chain_signal_and_auto_labels():
    import chainwatch as cw

    HOT, TEAM, DEP, POOL, X = ["0x" + c * 40 for c in ("a", "b", "c", "e", "f")]
    t, price, S = 2_000_000.0, 0.1, 1_000_000_000
    st = cw.TokenState("XUSDT", "bsc", "0x" + "9" * 40, cw.Labels(exchanges={HOT: "Binance"}), supply=S)
    assert st.signal(t, price) == {"block_long": False, "block_short": False, "why": "không có dòng token bất thường"}
    # automatic scan result is merged in; the owner's file wins; pools are never watched
    with tempfile.TemporaryDirectory() as d:
        old, cw.OUT_DIR = cw.OUT_DIR, Path(d)
        (Path(d) / "auto-XUSDT.json").write_text(json.dumps({"watch": {TEAM: "Nội bộ hop 1", POOL: "x"}, "pools": {POOL: "busy"}}))
        cw.apply_labels(st, {"exchanges": {HOT: "Binance"}, "watch": {X: "Của anh"}, "pools": {}})
        cw.OUT_DIR = old
    assert set(st.labels.watch) == {TEAM, X} and POOL in st.labels.pools
    # insider sends 0.06% of supply straight to Binance: alert even though it is small in USD terms, longs blocked
    out = st.on_transfer(t, TEAM, HOT, 600_000, "0x1", 0.001)
    assert len(out) == 1 and "Nội bộ hop 1" in out[0] and TEAM not in st.labels.deposits
    sig = st.signal(t + 1, 0.001)
    assert sig["block_long"] and not sig["block_short"] and "ví nội bộ" in sig["why"]
    assert st.snapshot(t + 1, 0.001)["flows"]["6h"]["insider_to_market_pct_supply"] == 0.06
    assert not st.signal(t + 7 * 3600, 0.001)["block_long"]  # expires after 6h
    # heavy withdrawals from exchanges: shorts blocked
    st2 = cw.TokenState("XUSDT", "bsc", "0x" + "9" * 40, cw.Labels(exchanges={HOT: "Binance"}), supply=S)
    st2.on_transfer(t, HOT, X, 4_000_000, "0x2", price)
    assert st2.signal(t + 1, price) == {"block_long": False, "block_short": True, "why": "rút ròng khỏi sàn 0.400% cung trong 6h"}
    # big anonymous deposits: longs blocked through net inflow
    st3 = cw.TokenState("XUSDT", "bsc", "0x" + "9" * 40, cw.Labels(exchanges={HOT: "Binance"}), supply=S)
    st3.on_transfer(t, DEP, HOT, 2_000_000, "0x3", price)
    assert st3.signal(t + 1, price)["block_long"]
    text, ctx = cw.brief_text([st], t + 2)
    assert "XUSDT" in text and "ví nội bộ" in text and "XUSDT" in ctx


def test_chain_scan():
    import chainscan as cs

    A = lambda c: "0x" + c * 40  # noqa: E731
    ZERO, HOT, POOL = "0x" + "0" * 40, A("a"), A("e")
    DEPLOYER, TEAM1, TEAM2, MM, DEP, RETAIL, FARM = A("1"), A("2"), A("3"), A("4"), A("5"), A("6"), A("7")
    S = 1_000_000  # supply (raw units)
    tx = [
        [1, ZERO, DEPLOYER, S, "t"],
        [2, DEPLOYER, TEAM1, 200_000, "t"],  # 20%
        [3, DEPLOYER, TEAM2, 100_000, "t"],  # 10%
        [4, TEAM1, MM, 50_000, "t"],  # hop 2
        [5, DEPLOYER, POOL, 100_000, "t"],  # liquidity
        [6, MM, DEP, 30_000, "t"],  # market maker deposits...
        [7, DEP, HOT, 30_000, "t"],  # ...to Binance
        [8, POOL, RETAIL, 500, "t"],  # small retail buy: not an insider
        [9, DEPLOYER, FARM, 300, "t"],  # below the tree threshold
    ]
    tx += [[10 + i, FARM, A("b")[:-1] + str(i), 100, "t"] for i in range(3)]  # 3 wallets funded by FARM
    tx = [[b, f, t, str(r), h] for b, f, t, r, h in tx]
    res = cs.analyze(tx, S, {HOT: "Binance"}, {POOL: "Pancake"})
    assert res["roots"] == {DEPLOYER: 100.0}
    assert res["deposits"] == {DEP: "Binance"}
    assert set(res["tree"]) == {DEPLOYER, TEAM1, TEAM2, MM}  # not POOL, DEP, RETAIL, FARM
    assert res["tree"][MM] == {"hop": 2, "parent": TEAM1, "got_pct": 5.0}
    W = res["wallets"]
    assert W[TEAM1]["balance_pct"] == 15.0 and W[MM]["balance_pct"] == 2.0 and W[MM]["to_exchange_pct"] == 3.0
    assert W[DEPLOYER]["to_pool_pct"] == 10.0
    assert abs(sum(w["balance_pct"] for w in W.values()) - 100.0) < 1e-6
    assert set(res["clusters"]) == {DEPLOYER, FARM} and len(res["clusters"][FARM]) == 3
    watch, pool_like, rows = cs.suggest(res, {HOT: "Binance"}, {POOL: "Pancake"}, contracts=set())
    assert {DEPLOYER, TEAM1, TEAM2, MM} <= set(watch) and HOT not in watch and POOL not in watch and DEP not in watch
    assert RETAIL in watch and watch[RETAIL].startswith("Top")  # 0.05% holder shows up as a top holder
    assert "Nội bộ hop 2" in watch[MM] and "đã lên sàn 3.00%" in watch[MM]
    assert rows[0][1] == DEPLOYER
    text = cs.report("XUSDT", res, watch, pool_like, rows, len(tx), 1, 12)
    assert "Cây nội bộ: 4 ví" in text and "đã đưa lên sàn 3.00%" in text
    # a busy contract is offered as a pool, not as a wallet to watch
    res["wallets"][TEAM2]["n_out"] = 999
    watch2, pool2, _ = cs.suggest(res, {HOT: "Binance"}, {POOL: "Pancake"}, contracts={TEAM2})
    assert TEAM2 not in watch2 and TEAM2 in pool2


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
            (Path(d) / "flow_data" / "ETHUSDT.json").write_text(json.dumps(snap))
            return strat._flow("ETH/USDT:USDT")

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
        assert strat.custom_exit("ETH/USDT:USDT", long_t, now, 1, 0)
        assert strat.custom_exit("ETH/USDT:USDT", short_t, now, 1, 0) is None
        put(flow_score=0.1, regime="SHORT_SQUEEZE")
        assert strat.custom_exit("ETH/USDT:USDT", short_t, now, 1, 0)
        assert strat.custom_exit("ETH/USDT:USDT", long_t, now, 1, 0) is None
        put(stale=True, flow_score=-0.9)
        assert strat.custom_exit("ETH/USDT:USDT", long_t, now, 1, 0) is None  # no data -> stoploss rules

        # on-chain gate
        (Path(d) / "chain_data").mkdir()

        def chain(age=0, **sig):
            (Path(d) / "chain_data" / "ETHUSDT.json").write_text(
                json.dumps({"ts": int(time.time()) - age, "stale": False, "signal": {"why": "test", **sig}})
            )
            return strat._chain_signal("ETH/USDT:USDT")

        good_long, good_short = put(flow_score=0.5), put(flow_score=-0.5)
        assert strat._chain_signal("XXX/USDT:USDT") == {}  # no file -> gate does nothing
        assert not strat._side_allowed(good_long, "long", chain(block_long=True))[0]
        assert strat._side_allowed(good_short, "short", chain(block_long=True))[0]
        assert not strat._side_allowed(good_short, "short", chain(block_short=True))[0]
        assert strat._side_allowed(good_long, "long", chain(age=3600, block_long=True))[0]  # stale chain data ignored
        put(flow_score=0.5)
        chain(block_long=True)
        assert strat.custom_exit("ETH/USDT:USDT", long_t, now, 1, 0) == "onchain_exit insider_inflow"
        put(flow_score=0.0)
        assert strat.custom_exit("ETH/USDT:USDT", short_t, now, 1, 0) is None

        # news gate
        (Path(d) / "news_data").mkdir()

        def news(age=0, **b):
            blk = [{"sym": "ETH", "side": "long", "until": int(time.time()) + 600, "why": "test", **b}]
            (Path(d) / "news_data" / "state.json").write_text(json.dumps({"ts": int(time.time()) - age, "block": blk}))

        chain()  # clear on-chain blocks
        good_long, good_short = put(flow_score=0.5), put(flow_score=-0.5)
        assert strat._side_allowed(good_long, "long", {}, "ETH/USDT:USDT")[0]  # no news file
        news()
        assert not strat._side_allowed(good_long, "long", {}, "ETH/USDT:USDT")[0]
        assert strat._side_allowed(good_short, "short", {}, "ETH/USDT:USDT")[0]
        assert strat._side_allowed(good_long, "long", {}, "SOL/USDT:USDT")[0]  # other coin
        news(sym="*", side="both")
        assert not strat._side_allowed(good_short, "short", {}, "SOL/USDT:USDT")[0]
        news(until=int(time.time()) - 1)
        assert strat._side_allowed(good_long, "long", {}, "ETH/USDT:USDT")[0]  # expired
        news(age=3600)
        assert strat._side_allowed(good_long, "long", {}, "ETH/USDT:USDT")[0]  # stale news data ignored


def test_news_rules():
    import newswatch as nw

    bases = ["ETH", "SOL", "XRP"]
    assert nw.find_coins("Solana DEX drained in $40M exploit", bases) == ["SOL"]
    assert "*" in nw.find_coins("Fed holds interest rate, Powell signals patience", bases)
    assert "*" in nw.find_coins("Bitcoin tops $150K", bases)
    assert nw.find_coins("Second-hand market report", bases) == []  # "sec" inside a word
    assert nw.find_coins("Ether ETF sees record inflows", bases)[0] == "ETH"
    assert nw.rule_score("Solana DEX drained in $40M exploit") == (-1, 3)
    assert nw.rule_score("Binance Will Delist XRP") == (-1, 3)
    assert nw.rule_score("Binance Will List FOO (FOO) with Seed Tag") == (1, 2)
    assert nw.rule_score("SEC approves spot SOL ETF") == (1, 3)
    assert nw.rule_score("Analyst says ETH could double") == (0, 0)
    assert nw.rule_score("Crypto exchange Paribu to cover losses after hot wallet theft") == (-1, 3)
    assert nw.find_coins("Crypto exchange Paribu to cover losses", bases) == []  # generic "crypto" is not market-wide

    rss = """<rss><channel><item><title>Ethereum exploit drains $10M</title><link>https://x/1</link>
    <pubDate>Wed, 23 Dec 2026 06:00:00 GMT</pubDate></item></channel></rss>"""
    items = nw.parse_rss(rss, "x")
    assert items[0]["title"].startswith("Ethereum") and items[0]["ts"] > 1.7e9
    atom = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>A</title><link href="https://y/2"/>
    <updated>2026-12-23T06:00:00Z</updated></entry></feed>"""
    assert nw.parse_rss(atom, "y")[0]["link"] == "https://y/2"
    b = nw.parse_binance({"data": {"catalogs": [{"catalogName": "Delisting", "articles": [
        {"title": "Binance Will Delist XRP", "code": "abc", "releaseDate": 1797300000000}]}]}})
    assert b[0]["source"] == "Binance: Delisting" and b[0]["ts"] == 1797300000

    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "m.json"
        f.write_text(json.dumps({"events": [{"utc": "2027-01-13T13:30:00Z", "name": "CPI"}]}))
        ev = nw.load_macro(f)
        t0 = ev[0]["ts"]
        assert nw.macro_blocks(ev, t0 - 31 * 60) == []
        assert nw.macro_blocks(ev, t0 - 29 * 60)[0]["side"] == "both"
        assert nw.macro_blocks(ev, t0 + 59 * 60) and not nw.macro_blocks(ev, t0 + 61 * 60)
        assert len(nw.load_macro(UD / "macro_events.json")) >= 20

        st = nw.NewsState(Path(d) / "news")
        assert st.is_new("a") and not st.is_new("a")
        st.add_block("ETH", "long", t0 + 60, "x")
        st.add_block("SOL", "long", t0 - 11, "old")
        snap = st.snapshot(ev, t0 - 10)
        assert {b["sym"] for b in snap["block"]} == {"ETH", "*"}

        import asyncio

        class NoClaude:
            async def score(self, *a):
                return None

        sent = []

        async def fake_send(session, text):
            sent.append(text)

        nw.send_telegram = fake_send
        st = nw.NewsState(Path(d) / "news2")
        item = {"id": "1", "source": "x", "title": "Solana DEX drained in $40M exploit", "link": "", "ts": time.time()}
        asyncio.run(nw.handle(item, st, NoClaude(), bases, None, alert=True))
        assert sent and "SOL" in sent[0] and st.blocks[0] == {**st.blocks[0], "sym": "SOL", "side": "long"}
        asyncio.run(nw.handle({**item, "id": "2", "title": "Weekly recap"}, st, NoClaude(), bases, None, alert=True))
        assert len(sent) == 1 and len((Path(d) / "news2" / "log.jsonl").read_text().splitlines()) == 2
        n = len(st.blocks)
        asyncio.run(nw.handle({**item, "id": "3", "title": "SEC sues bitcoin miner"}, st, NoClaude(), bases, None, alert=True))
        assert len(st.blocks) == n  # market-wide, strength 2: alert but no pause
        asyncio.run(nw.handle({**item, "id": "4", "title": "Bitcoin bridge hacked for $500M"}, st, NoClaude(), bases, None, alert=True))
        assert st.blocks[-1]["sym"] == "*" and st.blocks[-1]["side"] == "long"


def test_news_forecast():
    import asyncio

    import newsbacktest as bt
    import newsforecast as nf

    def tr(day, coin, d, r24, conf=70):
        return {"ts": day * 86400, "coin": coin, "direction": d, "confidence": conf, "r24": r24, "r4": r24 / 2}

    # a short that falls 2% earns 2% minus cost; the second forecast on an open position doesn't count
    g = nf.grade([tr(1, "ETH", -1, -0.02)])
    assert abs(g["mean"] - (0.02 - nf.COST)) < 1e-12 and g["win"] == 1
    kept = nf.one_per_coin_day([tr(1.5, "ETH", 1, 0), tr(1, "ETH", 1, 0), tr(1.5, "SOL", 1, 0), tr(2, "ETH", 1, 0)])
    assert [(t["ts"] / 86400, t["coin"]) for t in kept] == [(1, "ETH"), (1.5, "SOL"), (2, "ETH")]

    # a steady small edge passes only with enough forecasts; ten trades on one day are not ten observations
    good = [tr(i, "ETH", 1, 0.01 if i % 4 else -0.01) for i in range(80)]
    assert nf.passed(nf.grade(good)) is True
    assert nf.passed(nf.grade(good[:40])) is None
    assert nf.passed(nf.grade([tr(i, "ETH", 1, 0.0005) for i in range(80)])) is False  # does not cover the cost
    clustered = [tr(i // 10, f"C{i}", 1, 0.02 if (i // 10) % 2 else -0.015) for i in range(80)]
    spread = [tr(i, "ETH", 1, 0.02 if i % 2 else -0.015) for i in range(80)]
    assert abs(nf.grade(clustered)["t"]) != abs(nf.grade(spread)["t"])
    text = nf.report([tr(i, "ETH", 1, 0.01, conf=55) for i in range(80)], "x")
    assert "chưa có dự đoán" in text  # low confidence is recorded, not graded

    def msg(calls, stop="end_turn"):
        body = calls if isinstance(calls, str) else json.dumps({"calls": calls})
        return SimpleNamespace(stop_reason=stop, model="m", content=[SimpleNamespace(type="text", text=body)])

    call = {"n": 1, "coin": "ethusdt", "direction": -1, "confidence": 130, "why_vi": "y"}
    assert nf.parse_calls(msg([call, {**call, "n": 9}]), 2) == [{**call, "coin": "ETH", "confidence": 100}]
    assert nf.parse_calls(msg([call], "refusal"), 2) == [] and nf.parse_calls(msg("{"), 2) == []

    # sitemaps: articles edited long after publication are dropped
    row = "<url><loc>{}</loc>\n<lastmod>{}</lastmod></url>".format
    xml = row("https://www.theblock.co/news/markets/2025-10-01-some-coin-falls-123", "2025-10-01T10:00:00Z")
    xml += row("https://www.theblock.co/news/markets/2025-10-01-old-story-124", "2026-08-01T10:00:00Z")
    assert [x["title"] for x in bt.parse_theblock(xml)] == ["some coin falls"]
    xml = row("https://decrypt.co/10/first", "2025-10-01T10:00:00+00:00") + row("https://decrypt.co/11/edited-later", "2025-12-01T10:00:00+00:00")
    xml += row("https://decrypt.co/12/third", "2025-10-01T12:00:00+00:00")
    assert sorted(x["title"] for x in bt.parse_decrypt(xml)) == ["first", "third"]
    assert sorted(sum(bt.groups([{}] * 60), [])) == list(range(60))

    class Px:
        def __init__(self, session):
            pass

        async def symbol(self, coin):
            return {"ETH": "ETHUSDT"}.get(coin)

        async def klines(self, symbol, interval, start, limit):
            return [(start + i * 3600, 100.0 + i) for i in range(limit)]

        async def open_after(self, symbol, ts):
            return 100.0 - (ts - t0) / 3600  # falls 1 per hour

    sent, asked = [], []

    async def fake_send(session, text):
        sent.append(text)

    class Messages:
        async def create(self, **kw):
            asked.append(kw)
            if len(asked) == 1:
                raise RuntimeError("network")
            return msg([call, {**call, "coin": "NOPE"}])

    old = nf.Prices, nf.send_telegram
    nf.Prices, nf.send_telegram = Px, fake_send
    try:
        with tempfile.TemporaryDirectory() as d:
            t0 = time.time()

            async def run():
                fc = nf.Forecaster(Path(d))
                fc.add({"id": "a", "title": "T", "source": "s", "ts": t0}, t0)
                assert fc.buffer == []  # off without an API key
                fc.client, fc._anthropic = SimpleNamespace(beta=SimpleNamespace(messages=Messages())), SimpleNamespace(AuthenticationError=KeyError)
                fc.add({"id": "a", "title": "Ether bridge hacked", "source": "s", "ts": t0}, t0)
                fc.add({"id": "b", "title": "stale", "source": "s", "ts": t0 - 9 * 3600}, t0)
                fc.next_call = 0
                fc.tick(None, t0)
                await asyncio.gather(*fc.tasks.values())
                assert len(fc.buffer) == 1 and not (Path(d) / "forecasts.jsonl").exists()  # failed: kept for the next try
                fc.next_call = 0
                fc.tick(None, t0)
                await asyncio.gather(*fc.tasks.values())
                assert fc.buffer == [] and "1. Ether bridge hacked" in asked[1]["messages"][0]["content"]
                assert len(sent) == 1 and "không vào lệnh" in sent[0]
                rows = nf.read_jsonl(Path(d) / "forecasts.jsonl")
                assert [r["coin"] for r in rows] == ["ETH"]
                await fc.settle(None)
                assert nf.load_trades(Path(d)) == []  # 24h not over yet
                (Path(d) / "forecasts.jsonl").write_text(json.dumps({**rows[0], "ts": t0 - 2 * 86400}) + "\n")
                await fc.settle(None)
                await fc.settle(None)
                done = nf.load_trades(Path(d))
                assert len(done) == 1 and done[0]["r24"] < 0 and len(sent) == 2 and "Bảng điểm" in sent[1]

            asyncio.run(run())
    finally:
        nf.Prices, nf.send_telegram = old


def test_overbought_short_strategy():
    try:
        import numpy as np
        import pandas as pd
        import OverboughtShortStrategy as om
    except ImportError as e:  # needs freqtrade (run inside the container)
        print("skip strategy test:", e)
        return
    n = 400
    dates = pd.date_range("2026-01-01", periods=n, freq="5min", tz="UTC")
    close = np.full(n, 100.0)
    close[-6:] = [101, 103, 106, 110, 115, 121]  # a spike at the end
    df = pd.DataFrame({"date": dates, "open": close, "high": close * 1.001, "low": close * 0.999,
                       "close": close, "volume": 1.0})
    hours = pd.date_range("2025-12-15", periods=600, freq="1h", tz="UTC")

    def btc(trend):
        c = np.linspace(100, 100 + 50 * trend, len(hours))
        return pd.DataFrame({"date": hours, "open": c, "high": c, "low": c, "close": c, "volume": 1.0})

    s = om.OverboughtShortStrategy.__new__(om.OverboughtShortStrategy)
    s.config = {}
    for trend, want in ((-1, 1), (1, 0)):
        s.dp = SimpleNamespace(get_pair_dataframe=lambda *a, t=trend: btc(t))
        d = s.populate_indicators(df.copy(), {"pair": "SOL/USDT:USDT"})
        d["enter_short"] = 0
        d = s.populate_entry_trend(d, {"pair": "SOL/USDT:USDT"})
        assert d["enter_short"].iloc[-1] == want, (trend, d.tail(3).to_dict())
        assert d["enter_long"].sum() == 0
    assert abs(s.minimal_roi["0"] - 0.06) < 1e-9 and abs(s.stoploss + 0.16) < 1e-9  # 3% / 8% price at 2x
    t = SimpleNamespace(open_date_utc=dates[0].to_pydatetime())
    assert s.custom_exit("SOL/USDT:USDT", t, (dates[0] + pd.Timedelta(hours=49)).to_pydatetime(), 1, 0)
    assert s.custom_exit("SOL/USDT:USDT", t, (dates[0] + pd.Timedelta(hours=47)).to_pydatetime(), 1, 0) is None


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok", t.__name__)
    print(f"{len(tests)} tests passed")
