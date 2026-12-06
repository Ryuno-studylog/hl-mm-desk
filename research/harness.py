"""戦略研究の共通の土台（エージェント用）。

ルール：
- 使えるデータは 2014-12-31 まで（調整用）。load_train() は自動でそこまでに切る。
- 2015年以降のデータ（検証用）は見ない・取得しない・推測に使わない。
- 戦略は「f(hist, i) -> {銘柄: ウェイト}」の関数（hist[銘柄] はその日までの終値リスト）。
  ウェイトの合計は 1 以下（借金なし）。レバレッジはレバレッジETF（"SPYx2" など）で取る。
- 試した案はすべて candidates/<作者>.py の CANDIDATES に残す（捨てた案も TRIED に件数を記録）。

使い方：
  from harness import load_train, evaluate, baseline_report
  data = load_train()
  print(evaluate(my_strategy_factory, data))
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "swing"))

from backtest import backtest, sma, stats  # noqa: E402
from leveraged import synth  # noqa: E402
from stock_data import adj_closes  # noqa: E402

TRAIN_END = int(time.mktime((2015, 1, 1, 0, 0, 0, 0, 0, 0)) * 1000)
SUB = int(time.mktime((2003, 1, 1, 0, 0, 0, 0, 0, 0)) * 1000)
COST = 5.0 / 1e4
P = 252
# 使える銘柄：米国ETF（1倍）＋ そのレバレッジ版（毎日リセット、信託報酬・借入コスト込みで合成）
BASE = ["SPY", "QQQ", "IWM", "EFA", "EEM", "TLT", "IEF", "GLD", "DBC", "VNQ", "BIL"]
LEVERED = {"SPY": (2, 3), "QQQ": (2, 3), "TLT": (2, 3), "IEF": (2, 3), "GLD": (2,)}


def load_train(cut=TRAIN_END):
    closes = {}
    for s in BASE:
        closes[s] = {k: v for k, v in adj_closes(s).items() if k < cut}
    for s, levs in LEVERED.items():
        for L in levs:
            closes[f"{s}x{L}"] = synth(closes[s], L)
    days = sorted(set().union(*[set(v) for v in closes.values()]))
    return {"days": days, "closes": closes, "fund": {k: {} for k in closes}}


def _run(factory, data, start=None, end=None):
    return stats(*backtest(data["days"], data["closes"], data["fund"], factory(), start=start, end=end,
                           cost=COST, default_funding=0.0), periods=P)


def evaluate(factory, data=None) -> str:
    """調整用期間の全体と、前半（〜2002）・後半（2003〜2014）の成績。両方で良いことが大事。"""
    data = data or load_train()
    rows = [("全体 1993-2014", None, None), ("前半 1993-2002", None, SUB), ("後半 2003-2014", SUB, None)]
    out = []
    for name, a, b in rows:
        r = _run(factory, data, a, b)
        out.append(f"{name}: 年率 {r['年率']:+.1%}  最大DD {r['最大DD']:.1%}  シャープ {r['シャープ']:.2f}  "
                   f"年率/最大DD {r['年率'] / r['最大DD'] if r['最大DD'] else 0:.2f}  売買/年 {r['売買/年']:.1f}")
    return "\n".join(out)


def strat_baseline():
    """基準：SPYが200日平均より上なら SPYx2 を全額、下なら現金。"""
    def f(hist, i):
        h = hist["SPY"]
        m = sma(h, 200)
        return {"SPYx2": 1.0} if m and h[-1] > m and hist["SPYx2"] else {}
    return f


def baseline_report(data=None) -> str:
    return "基準（SPY 2倍＋200日平均）\n" + evaluate(strat_baseline, data)


if __name__ == "__main__":
    print(baseline_report())
