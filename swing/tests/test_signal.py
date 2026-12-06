import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sso_signal import evaluate  # noqa: E402

DAY = 86_400_000
T0 = 1_700_000_000_000 // DAY * DAY


def series(prices, start=T0):
    return {"t": [start + i * DAY for i in range(len(prices))], "close": list(prices), "adj": list(prices)}


def market(spy, now_offset=1, sso=None, cross=None):
    n = len(spy)
    sso = sso or [100 * (1 + 2 * (spy[i] / spy[i - 1] - 1)) if i else 100 for i in range(n)]
    # SSO は 2倍で複利
    lev = [100.0]
    for i in range(1, n):
        lev.append(lev[-1] * (1 + 2 * (spy[i] / spy[i - 1] - 1)))
    data = {"SPY": series(spy), "SSO": series(lev)}
    for sym in ("IVV", "VOO", "^GSPC"):
        data[sym] = series([p * 0.9 for p in (cross or spy)])
    now = T0 + (n - 1 + now_offset) * DAY
    return data, now


def test_uptrend_holds_no_change():
    spy = [100 + i * 0.1 for i in range(260)]
    data, now = market(spy)
    r = evaluate(data, now)
    assert r.signal == "HOLD" and r.prev_signal == "HOLD" and r.status == "OK"
    assert r.action.startswith("変更なし")


def test_cross_below_gives_sell():
    spy = [100 + i * 0.1 for i in range(259)] + [100.0]   # 最終日に平均の下へ急落
    data, now = market(spy)
    r = evaluate(data, now)
    assert r.signal == "CASH" and r.prev_signal == "HOLD"
    assert r.action == "SSOを全部売る（現金へ）"


def test_stale_data_blocks_orders():
    spy = [100 + i * 0.1 for i in range(260)]
    data, now = market(spy, now_offset=7)
    r = evaluate(data, now)
    assert r.status == "ERROR" and r.action.startswith("注文保留")


def test_cross_source_mismatch_blocks_orders():
    spy = [100 + i * 0.1 for i in range(260)]
    bad = list(spy)
    bad[-1] *= 1.05                                         # 照合先だけ5%ずれている
    data, now = market(spy, cross=bad)
    r = evaluate(data, now)
    assert r.status == "ERROR" and "食い違って" in " ".join(r.issues)


def test_near_boundary_warns():
    spy = [100.0] * 259 + [100.3]
    data, now = market(spy)
    r = evaluate(data, now)
    assert r.status == "WARN" and "境界付近" in " ".join(r.issues)


def test_not_enough_data():
    data, now = market([100.0] * 50)
    assert evaluate(data, now).status == "ERROR"
