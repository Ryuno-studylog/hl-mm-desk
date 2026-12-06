"""株・ETFのスイング戦略バックテスト。仮想通貨（backtest.py）と同じ考え方の戦略を、
米国ETFと日本ETF（東証）で検証する。ロングか現金のみ・レバレッジなし・現金の利息はゼロと仮定。

- コスト：売買ごとに片道5bp（手数料ゼロの証券会社＋売買の価格差を想定）
- 期間を「調整用」と「検証用」に分ける（米国は2015年、日本は2017年で区切る）

  python stocks.py
"""
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from backtest import (backtest, stats, strat_blend, strat_buy_hold, strat_donchian,  # noqa: E402
                      strat_momentum, strat_pullback, strat_sma, strat_sma_full, vol_target,
                      with_cash)
from stock_data import adj_closes  # noqa: E402

COST = 5.0 / 1e4
P = 252   # 株は1年＝約252営業日

UNIVERSES = {
    "米国ETF": {
        "index": "SPY",
        "symbols": ["SPY", "QQQ", "IWM", "EFA", "EEM", "TLT", "IEF", "GLD", "DBC", "VNQ"],
        "cash": "BIL",
        "split": (2015, 1, 1),
        "names": "S&P500, NASDAQ100, 小型株, 先進国株, 新興国株, 長期国債, 中期国債, 金, 商品, 不動産",
    },
    "日本ETF（東証）": {
        "index": "1306.T",
        "symbols": ["1306.T", "1321.T", "1343.T", "1328.T", "1557.T", "1677.T"],
        "split": (2017, 1, 1),
        "names": "TOPIX, 日経225, J-REIT, 金, S&P500, 海外債券",
    },
}


def ms(y, m, d):
    return int(time.mktime((y, m, d, 0, 0, 0, 0, 0, 0)) * 1000)


def strategies(u):
    syms, idx = u["symbols"], u["index"]
    cash = u.get("cash")
    extra = {}
    if cash:
        extra = {
            "全ETF：200日平均（余った資金は短期国債）": lambda: with_cash(strat_sma(syms, 200), cash),
            "指数：200日平均（余った資金は短期国債）": lambda: with_cash(strat_sma([idx], 200), cash),
            "モメンタム6か月 上位3（余りは短期国債）": lambda: with_cash(strat_momentum(syms, 126, 3, 21), cash),
        }
    return {
        **extra,
        "全ETF：200日移動平均＋ボラ15%": lambda: vol_target(strat_sma(syms, 200), 0.15, 30, P),
        "上昇中のETFに全額（200日）": lambda: strat_sma_full(syms, 200),
        "上昇中のETFに全額（200日）＋ボラ10%": lambda: vol_target(strat_sma_full(syms, 200), 0.10, 30, P),
        "上昇中のETFに全額（200日）＋ボラ15%": lambda: vol_target(strat_sma_full(syms, 200), 0.15, 30, P),
        "上昇中のETFに全額（100日）": lambda: strat_sma_full(syms, 100),
        f"指数を持ち続ける（{idx}）": lambda: strat_buy_hold([idx]),
        "全ETFを等分で持ち続ける": lambda: strat_buy_hold(syms),
        "指数：200日移動平均": lambda: strat_sma([idx], 200),
        "指数：200日移動平均＋ボラ10%": lambda: vol_target(strat_sma([idx], 200), 0.10, 30, P),
        "全ETF：200日移動平均": lambda: strat_sma(syms, 200),
        "全ETF：100日移動平均": lambda: strat_sma(syms, 100),
        "全ETF：200日移動平均＋ボラ10%": lambda: vol_target(strat_sma(syms, 200), 0.10, 30, P),
        "全ETF：ブレイクアウト55/20＋ボラ10%": lambda: vol_target(strat_donchian(syms, 55, 20), 0.10, 30, P),
        "モメンタム6か月 上位3（月1回）": lambda: strat_momentum(syms, 126, 3, 21),
        "モメンタム12か月 上位3（月1回）": lambda: strat_momentum(syms, 252, 3, 21),
        # --- 頻度を上げた戦略（短期の押し目買い） ---
        "指数：押し目買い（RSI2<10）": lambda: strat_pullback([idx], 10, 5, 200, 1),
        "指数：押し目買い（RSI2<5）": lambda: strat_pullback([idx], 5, 5, 200, 1),
        "全ETF：押し目買い 最大3銘柄": lambda: strat_pullback(syms, 10, 5, 200, 3),
        "全ETF：押し目買い 最大2銘柄": lambda: strat_pullback(syms, 10, 5, 200, 2),
        "半分200日平均＋半分押し目買い": lambda: strat_blend([(0.5, strat_sma(syms, 200)),
                                                       (0.5, strat_pullback(syms, 10, 5, 200, 3))]),
        "指数200日平均＋押し目買い（指数）": lambda: strat_blend([(0.5, strat_sma([idx], 200)),
                                                         (0.5, strat_pullback([idx], 10, 5, 200, 1))]),
    }


def run_universe(name, u, extra_start=None):
    allsyms = u["symbols"] + ([u["cash"]] if u.get("cash") else [])
    closes = {s: adj_closes(s) for s in allsyms}
    fund = {s: {} for s in allsyms}
    days = sorted(set().union(*[set(v) for v in closes.values()]))
    split = ms(*u["split"])
    first = time.strftime("%Y-%m", time.gmtime(days[0] / 1000))
    print(f"\n### {name}（{u['names']}）  データ {first}〜")
    cols = [("調整用", None, split), (f"検証用 {u['split'][0]}〜", split, None)]
    if extra_start:
        cols.append(("2024〜", ms(2024, 1, 1), None))
    head = f"{'戦略':30s}" + "".join(f" | {c[0]:^24s}" for c in cols)
    print(head)
    print(f"{'':30s}" + " | " .join([""] + [f"{'年率':>7s} {'最大DD':>6s} {'シャープ':>5s}"] * len(cols)) + "  売買/年")
    for sname, mk in strategies(u).items():
        row = f"{sname:30s}"
        last = None
        for _, a, b in cols:
            st = stats(*backtest(days, closes, fund, mk(), start=a, end=b, cost=COST, default_funding=0.0),
                       periods=P)
            row += f" | {st['年率']:+7.1%} {st['最大DD']:6.1%} {st['シャープ']:5.2f}"
            last = st
        print(row + f"  {last['売買/年']:6.1f}")


def main():
    print(f"コスト 片道{COST * 1e4:.0f}bp、配当込み（調整後終値）、税金は含まない")
    for name, u in UNIVERSES.items():
        run_universe(name, u, extra_start=True)


if __name__ == "__main__":
    main()
