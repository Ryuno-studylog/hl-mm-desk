import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Params
from live import LiveDesk, round_px, round_sz
from sim import Event, PaperDesk, compare_table, fills_path, run, synthetic_events
from strategy import (FlowToxicity, fill_intensity, lot_size, make_quote, optimal_spread_bp,
                      quote_sizes, reservation_offset_bp)

P = Params()


# ---- 元投稿の数値を再現 ----
def test_reservation_price_example():
    # q +3, σ 9.80 → ミッドより17.29bp下
    assert round(reservation_offset_bp(3, 0.02, 9.80, 3), 2) == -17.29


def test_spread_at_0934():
    # σ 20 → 24.00 + 30.08 = 54.08bp
    assert round(optimal_spread_bp(0.02, 20, 3, 0.057), 2) == 54.08


def test_fill_intensity():
    assert round(fill_intensity(0.63, 2.4, 0.057), 2) == 2.32


def test_ask_at_0444_is_063bp():
    # q +3, σ 9.80 のとき売り気配はミッド+0.63bp
    qt = make_quote(P, 100.0, 3, 9.80)
    assert round(qt.ask_bp, 2) == 0.63
    assert qt.bid_on                                   # 上限4なのでq+3ではまだ買える
    assert make_quote(P, 100.0, 4, 9.80).bid_on is False


def test_imbalance_at_0444_cancels_bid():
    tox = FlowToxicity(20, 0.70, 0.60)
    tox.add("B", 0.45)
    assert tox.add("S", 2.99) is True
    assert round(tox.imbalance(), 2) == 0.74
    assert tox.cancel_bid and not tox.cancel_ask


def test_imbalance_hysteresis():
    tox = FlowToxicity(4, 0.70, 0.60)
    for _ in range(4):
        tox.add("S", 1)
    assert tox.cancel_bid
    tox.add("B", 1)        # imb 0.5 < 0.6 → 復帰
    tox.add("B", 0.3)      # 0.65 は 0.60〜0.70 の間 → 状態維持
    assert not tox.cancel_bid


def test_size_example():
    # $466.34 × 20% × 50 ÷ 42.028 = 111 HYPE
    assert round(lot_size(466.34, 42.028, 0.20, 50)) == 111


def test_quote_sizes_close_fully():
    assert quote_sizes(1.2, 1.0) == (1.0, 1.2)
    assert quote_sizes(-0.8, 1.0) == (0.8, 1.0)
    assert quote_sizes(3.0, 1.0) == (1.0, 1.0)


# ---- 取引所の丸め ----
def test_round_px():
    assert round_px(42.0281, 2, up=False) == 42.028      # 有効数字5桁
    assert round_px(42.0281, 2, up=True) == 42.029
    assert round_px(95123.7, 5, up=False) == 95123
    assert round_px(0.381234, 0, up=True) == 0.38124
    assert round_sz(110.987, 0) == 110


# ---- シミュレーター ----
def test_paper_round_trip_profit():
    desk = PaperDesk(P, ["X"], 1000.0)
    desk.on_event(Event(0, "X", "mid", 100.0))
    bid = desk.c["X"].bid[0]
    desk.on_event(Event(1, "X", "trade", bid - 0.01, "S"))
    assert desk.c["X"].pos > 0
    ask = desk.c["X"].ask[0]
    desk.on_event(Event(2, "X", "trade", ask + 0.01, "B"))
    assert desk.c["X"].pos == 0
    r = desk.finish()
    assert len(r.trips) == 1 and r.trips[0].reason == "tp" and r.final_equity > 1000


def test_drawdown_halts():
    # レバレッジなしでは1ロットが暴落しても損失は資産の20%に届かないため、3倍で検証
    desk = PaperDesk(Params(leverage=3), ["X"], 1000.0)
    desk.on_event(Event(0, "X", "mid", 100.0))
    desk.on_event(Event(1, "X", "trade", 0, "S"))       # 買い気配が約定
    desk.on_event(Event(2, "X", "mid", 50.0))           # 暴落
    r = desk.finish()
    assert r.halted and desk.c["X"].pos == 0


def test_synthetic_runs():
    ev = synthetic_events({"A": 10.0, "B": 2.0}, 0.2, seed=1)
    r = run(ev, P, ["A", "B"], 200)
    assert r.final_equity > 0
    assert r.max_abs_q <= P.max_lots + 1e-6


# ---- 実行部分（偽の取引所で検証） ----
class FakeInfo:
    def __init__(self):
        self.mid, self.szi, self.equity, self.orders = 42.0, 0.0, 200.0, []

    def meta(self):
        return {"universe": [{"name": "HYPE", "szDecimals": 2}]}

    def all_mids(self):
        return {"HYPE": str(self.mid)}

    def user_state(self, a):
        ap = [{"position": {"coin": "HYPE", "szi": str(self.szi), "unrealizedPnl": "0"}}] if self.szi else []
        return {"marginSummary": {"accountValue": str(self.equity)}, "assetPositions": ap}

    def open_orders(self, a):
        return self.orders


class FakeEx:
    def __init__(self, info):
        self.info, self.placed, self.cancelled, self.closed, self.oid = info, [], [], [], 0

    def update_leverage(self, *a):
        pass

    def bulk_cancel(self, reqs):
        self.cancelled += reqs
        ids = {r["oid"] for r in reqs}
        self.info.orders = [o for o in self.info.orders if o["oid"] not in ids]

    def bulk_orders(self, orders):
        st = []
        for o in orders:
            self.oid += 1
            self.placed.append(o)
            self.info.orders.append({"coin": o["coin"], "oid": self.oid, "side": "B" if o["is_buy"] else "A",
                                     "limitPx": str(o["limit_px"]), "sz": str(o["sz"])})
            st.append({"resting": {"oid": self.oid}})
        return {"status": "ok", "response": {"data": {"statuses": st}}}

    def market_close(self, c):
        self.closed.append(c)


def make_live():
    info = FakeInfo()
    ex = FakeEx(info)
    return LiveDesk(P, ["HYPE"], info, ex, "0x0", log=lambda *a: None), info, ex


def test_live_places_post_only_both_sides():
    d, info, ex = make_live()
    d.step(0)
    assert len(ex.placed) == 2
    bid, ask = sorted(ex.placed, key=lambda o: o["limit_px"])
    assert bid["is_buy"] and bid["limit_px"] < 42.0 < ask["limit_px"]
    assert all(o["order_type"] == {"limit": {"tif": "Alo"}} for o in ex.placed)


def test_live_no_requote_when_unchanged():
    d, info, ex = make_live()
    d.step(0)
    d.step(5)
    assert len(ex.placed) == 2 and not ex.cancelled


def test_live_cancels_bid_on_toxic_flow():
    d, info, ex = make_live()
    d.step(0)
    d.on_trades({"data": [{"coin": "HYPE", "side": "A", "px": "42", "sz": "10"}] * 20})
    d.step(5)
    sides = {o["side"] for o in info.orders}
    assert sides == {"A"}


def test_live_kill_switch():
    d, info, ex = make_live()
    d.step(0)
    info.equity = 100.0
    d.step(5)
    assert d.halted and ex.closed == ["HYPE"] and not info.orders


# ---- 約定記録と比較 ----
def test_fills_recorded_with_inventory(tmp_path):
    desk = PaperDesk(P, ["X"], 1000.0)
    desk.on_event(Event(0, "X", "mid", 100.0))
    bid = desk.c["X"].bid[0]
    desk.on_event(Event(1, "X", "trade", bid, "S"))
    ask = desk.c["X"].ask[0]
    desk.on_event(Event(2, "X", "trade", ask, "B"))
    r = desk.finish()
    assert [f.side for f in r.fills] == ["buy", "sell"]
    assert r.fills[0].q_after == 1 and r.fills[1].pos_after == 0
    assert r.fills[0].edge_bp > 0 and r.fills[0].spread_bp > 30
    assert r.fills[1].realized > 0
    path = tmp_path / "f.csv"
    r.write_fills(str(path))
    lines = path.read_text().splitlines()
    assert lines[0].startswith("t,coin,side,px,qty") and len(lines) == 3


def test_naive_quotes_around_last_trade_and_ignores_flow():
    desk = PaperDesk(P, ["X"], 1000.0, mode="naive")
    desk.on_event(Event(0, "X", "mid", 100.0))
    desk.on_event(Event(1, "X", "trade", 100.05, "B"))    # 直近約定 100.05 が適正価格（売り気配100.15には届かない）
    s = desk.c["X"]
    assert s.pos == 0
    assert math.isclose(s.bid[0], 100.05 * (1 - 0.0015)) and math.isclose(s.ask[0], 100.05 * 1.0015)
    for i in range(30):                                   # 一方的な売りでも気配を止めない
        desk.on_event(Event(2 + i, "X", "trade", s.bid[0], "S"))
        desk.on_event(Event(2.5 + i, "X", "mid", 100.0))
    assert s.bid is not None and desk.result.cancels == 0
    assert desk.finish().max_abs_q > P.max_lots           # 在庫上限もない


def test_compare_table_and_paths():
    ev = synthetic_events({"A": 10.0}, 0.2, seed=2)
    rs = [run(ev, P, ["A"], 200, m) for m in ("as", "naive")]
    t = compare_table(rs)
    assert "A-S" in t and "素朴" in t and "最大DD" in t
    assert fills_path("out/fills.csv", "A-S") == "out/fills_as.csv"
    assert fills_path("fills.csv", "素朴") == "fills_naive.csv"


def test_run_paper_with_fake_feed(tmp_path, monkeypatch, capsys):
    import hyperliquid.info
    import live

    class FakeWsInfo:
        def __init__(self, *a, **k):
            self.subs = []

        def subscribe(self, sub, cb):
            if sub["type"] == "allMids":
                for i in range(3):
                    cb({"channel": "allMids", "data": {"mids": {"HYPE": "42.0", "BTC": "95000"}}})
            else:
                cb({"channel": "trades", "data": [
                    {"coin": sub["coin"], "side": "A", "px": "1", "sz": "5", "time": 1_000}]})

        def disconnect_websocket(self):
            pass

    monkeypatch.setattr(hyperliquid.info, "Info", FakeWsInfo)
    rec, fills = tmp_path / "rec.csv", tmp_path / "fills.csv"
    live.run_paper(P, ["HYPE"], 200.0, str(rec), 0.02, str(fills))
    out = capsys.readouterr().out
    assert "最終結果" in out and "素朴" in out
    assert (tmp_path / "fills_as.csv").exists() and (tmp_path / "fills_naive.csv").exists()
    assert "HYPE,trade" in rec.read_text()


def test_paper_replay_of_recording(tmp_path):
    from sim import load_csv
    p = tmp_path / "r.csv"
    p.write_text("t,coin,kind,px,side,sz\n0,X,mid,100,,\n1,X,trade,99,S,1000\n2,X,mid,100,,\n")
    r = run(load_csv(str(p)), P, ["X"], 1000)
    assert len(r.fills) == 1 and r.fills[0].side == "buy"


# ---- レバレッジなし・合計建玉の上限 ----
def test_default_is_unleveraged():
    assert P.leverage == 1.0 and P.max_gross_x == 1.0


def test_exposure_cap_helper():
    from strategy import apply_exposure_cap
    # 枠が足りない：在庫ゼロなら両側止める、ロングなら買いだけ止めて売り（減らす側）は残す
    assert apply_exposure_cap(0, 100, 1, True, True, 50)[:2] == (False, False)
    assert apply_exposure_cap(2, 100, 1, True, True, 50)[:2] == (False, True)
    assert apply_exposure_cap(-2, 100, 1, True, True, 50)[:2] == (True, False)
    # 枠が足りる：在庫ゼロでも1ロット分だけ消費
    assert apply_exposure_cap(0, 100, 1, True, True, 500) == (True, True, 100)


def _gross_worst_case(desk):
    """全銘柄の建玉＋在庫を増やす側の注文が全部約定した場合の合計（USD）"""
    tot = 0.0
    for s in desk.c.values():
        tot += abs(s.pos) * s.mid
        op = []
        if s.bid and s.pos >= 0:
            op.append(s.bid[0] * s.bid[1])
        if s.ask and s.pos <= 0:
            op.append(s.ask[0] * s.ask[1])
        tot += max(op, default=0)
    return tot


def test_paper_never_exceeds_1x_gross():
    coins = {"A": 10.0, "B": 2.0, "C": 50.0, "D": 1.0, "E": 7.0, "F": 0.3}
    ev = synthetic_events(coins, 0.5, seed=3, impact=0.1)
    desk = PaperDesk(P, list(coins), 200.0)
    worst = 0.0
    for e in ev:
        desk.on_event(e)
        if all(s.mid for s in desk.c.values()):
            worst = max(worst, _gross_worst_case(desk) / desk.equity())
    assert worst <= 1.0 + 0.02   # 価格変動による誤差だけ許容


def test_live_respects_gross_cap():
    d, info, ex = make_live()
    info.szi = 4.0          # 4 HYPE × $42 = $168 を保有、資産$200 → 残り$32 < 1ロット$40
    d.step(0)
    assert [o["is_buy"] for o in ex.placed] == [False]   # 売り（減らす側）だけ


# ---- 失ってもいい額の上限 ----
def test_live_refuses_account_above_cap():
    import pytest
    info = FakeInfo()
    info.equity = 2000.0
    d = LiveDesk(Params(max_account_usd=650), ["HYPE"], info, FakeEx(info), "0x0", log=lambda *a: None)
    with pytest.raises(SystemExit):
        d.step(0)
    assert d.halted


def test_live_sizes_on_cap_after_profit():
    info = FakeInfo()
    info.equity = 600.0
    ex = FakeEx(info)
    d = LiveDesk(Params(max_account_usd=600), ["HYPE"], info, ex, "0x0", log=lambda *a: None)
    d.step(0)
    first = max(o["sz"] for o in ex.placed)
    info.equity, info.orders, ex.placed = 1200.0, [], []    # 利益で資金が倍に
    d.step(5)
    assert max(o["sz"] for o in ex.placed) == first          # サイズは上限額基準のまま


def test_cli_rejects_excess_leverage(monkeypatch):
    import pytest
    import live
    monkeypatch.setattr(sys, "argv", ["live.py", "--leverage", "5"])
    with pytest.raises(SystemExit):
        live.main()
    monkeypatch.setattr(sys, "argv", ["live.py", "--live"])
    with pytest.raises(SystemExit, match="max-account"):
        live.main()


def test_fill_logger_appends_and_skips_snapshot(tmp_path):
    from live import FillLogger
    p = tmp_path / "lf.csv"
    lg = FillLogger(str(p))
    fill = {"coin": "HYPE", "px": "42.0", "sz": "1", "side": "B", "time": 1, "dir": "Open Long",
            "startPosition": "0", "closedPnl": "0", "fee": "0.006", "feeToken": "USDC",
            "crossed": False, "oid": 7, "tid": 99, "hash": "0x"}
    lg.on_user_fills({"data": {"isSnapshot": True, "fills": [fill]}})
    lg.on_user_fills({"data": {"fills": [fill]}})
    lg.on_user_fills({"data": {"fills": [fill]}})          # 重複は無視
    lines = p.read_text().splitlines()
    assert len(lines) == 2 and lines[1].startswith("1,HYPE,buy,42.0")
    FillLogger(str(p)).on_user_fills({"data": {"fills": [dict(fill, tid=100)]}})
    assert len(p.read_text().splitlines()) == 3              # 再起動後も追記、ヘッダーは1回だけ


def test_live_start_equity_persists_across_restart(tmp_path):
    st = str(tmp_path / "state.json")
    info = FakeInfo()
    d = LiveDesk(P, ["HYPE"], info, FakeEx(info), "0x0", log=lambda *a: None, state_path=st)
    d.step(0)
    info.equity = 170.0                     # 再起動前に15%減っていた
    info2_ex = FakeEx(info)
    d2 = LiveDesk(P, ["HYPE"], info, info2_ex, "0x0", log=lambda *a: None, state_path=st)
    assert d2.start_equity == 200.0
    info.equity = 155.0                     # 開始から22.5%減 → 再起動後でも停止する
    d2.step(5)
    assert d2.halted


def test_live_exits_when_feed_goes_stale():
    import pytest
    d, info, ex = make_live()
    d.on_trades({"data": []})
    t = d.last_ws
    d.step(t + 1)
    assert info.orders                        # 正常時は注文が出ている
    with pytest.raises(SystemExit) as e:
        d.step(t + 120)                       # 2分データが来ない
    assert e.value.code == 3 and not info.orders and d.halted


def test_calibration_fits_kappa_and_applies(tmp_path):
    import json
    from calibrate import fit_kappa
    from config import load_calib
    ev = synthetic_events({"A": 10.0}, 0.5, seed=4, kappa=0.2, impact=0.0)
    fit = fit_kappa(ev)["A"]
    assert 0.12 < fit["kappa_fit"] < 0.3                 # 生成に使ったκ=0.2を大まかに復元
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"coins": {"A": {"kappa": 0.2, "min_half_bp": 3.0}}}))
    p = load_calib(Params(), str(path))
    qt = make_quote(p, 100.0, 0, 2.0, coin="A")
    assert qt.ask_bp >= 3.0 and qt.bid_bp <= -3.0
    assert make_quote(p, 100.0, 0, 2.0, coin="B").delta_bp == make_quote(P, 100.0, 0, 2.0).delta_bp
