"""レバレッジ型ETF（指数の2倍・3倍、毎日リセット）＋トレンドフィルターのバックテスト。

実在のレバレッジETFは歴史が短いので、指数の日次リターンから合成して長期間で検証する。
  合成リターン = L × 指数の日次リターン − 信託報酬(年0.9%) − 借入コスト((L−1) × 年2.5%)
借金ではないので、最悪でも投資額がゼロになるだけ（追加の損やロスカットはない）。

シグナルは「指数そのもの」の移動平均で判断し、持つのはレバレッジETF。
  python leveraged.py
"""
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from backtest import backtest, sma, stats  # noqa: E402
from stock_data import adj_closes  # noqa: E402

COST = 5.0 / 1e4
P = 252
EXPENSE, BORROW = 0.009, 0.025


def synth(closes: dict, lev: float) -> dict:
    days = sorted(closes)
    out, v = {days[0]: 1.0}, 1.0
    for a, b in zip(days, days[1:]):
        r = closes[b] / closes[a] - 1
        gap = (b - a) / 86_400_000 / 365
        v *= max(0.0, 1 + lev * r - (EXPENSE + (lev - 1) * BORROW) * gap)
        out[b] = v
    return out


def strat_filtered(signal: str, hold: str, n: int, weight: float = 1.0):
    """signal の終値が n 日平均より上なら hold を持つ、下なら現金。"""
    def f(hist, i):
        h = hist[signal]
        m = sma(h, n)
        return {hold: weight} if m is not None and h[-1] > m and hist[hold] else {}
    return f


def strat_hold(sym):
    return lambda hist, i: {sym: 1.0} if hist[sym] else {}


def strat_split(parts):
    def f(hist, i):
        out = {}
        for p in parts:
            out.update(p(hist, i))
        return out
    return f


def ms(y, m, d):
    return int(time.mktime((y, m, d, 0, 0, 0, 0, 0, 0)) * 1000)


SETS = {
    "米国 S&P500（SPY）": ("SPY", (2015, 1, 1)),
    "米国 NASDAQ100（QQQ）": ("QQQ", (2015, 1, 1)),
    "日本 日経225（1321）": ("1321.T", (2017, 1, 1)),
    "日本 TOPIX（1306）": ("1306.T", (2017, 1, 1)),
}


def main():
    print("合成レバレッジETF（信託報酬0.9%＋借入2.5%×(L−1)）、売買コスト片道5bp、配当込み、税金なし\n")
    for name, (sym, split) in SETS.items():
        base = adj_closes(sym)
        closes = {sym: base, f"{sym}x2": synth(base, 2), f"{sym}x3": synth(base, 3)}
        fund = {k: {} for k in closes}
        days = sorted(base)
        s = ms(*split)
        cols = [("調整用", None, s), (f"検証用 {split[0]}〜", s, None), ("2024〜", ms(2024, 1, 1), None)]
        print(f"### {name}  データ {time.strftime('%Y-%m', time.gmtime(days[0] / 1000))}〜")
        print(f"{'戦略':28s}" + "".join(f" | {c[0]:^22s}" for c in cols) + " 売買/年")
        rows = {
            "1倍を持ち続ける": strat_hold(sym),
            "2倍を持ち続ける": strat_hold(f"{sym}x2"),
            "3倍を持ち続ける": strat_hold(f"{sym}x3"),
            "1倍＋200日平均": strat_filtered(sym, sym, 200),
            "2倍＋200日平均": strat_filtered(sym, f"{sym}x2", 200),
            "3倍＋200日平均": strat_filtered(sym, f"{sym}x3", 200),
            "2倍＋100日平均": strat_filtered(sym, f"{sym}x2", 100),
            "2倍＋50日平均": strat_filtered(sym, f"{sym}x2", 50),
        }
        for rn, st in rows.items():
            line = f"{rn:28s}"
            last = None
            for _, a, b in cols:
                r = stats(*backtest(days, closes, fund, st, start=a, end=b, cost=COST, default_funding=0.0),
                          periods=P)
                line += f" | {r['年率']:+7.1%} DD{r['最大DD']:5.1%} {r['シャープ']:4.2f}"
                last = r
            print(line + f" {last['売買/年']:5.1f}")
        print()


if __name__ == "__main__":
    main()
