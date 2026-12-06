"""最終検証：検証用データ（2015年〜）で一度だけ実行する。条件は実行前に固定した：
- 売買コスト 片道25bp（日本の証券会社で米国ETFを売買する手数料＋為替を想定）
- レバレッジETFの借入コスト 年2.5% と 年5% の2通り
- 現金の利息はゼロ
- 対象：基準、A1、A2、B1（粗探し係が選んだ3候補）
"""
import sys
import time

sys.path.insert(0, ".")
from harness import backtest, stats, strat_baseline, load_train  # noqa: E402
import leveraged  # noqa: E402  （harness が swing/ をパスに追加した後に読む）
from candidates import agent_a, agent_b  # noqa: E402

COST = 25 / 1e4
FAR = int(time.mktime((2100, 1, 1, 0, 0, 0, 0, 0, 0)) * 1000)
S2015 = int(time.mktime((2015, 1, 1, 0, 0, 0, 0, 0, 0)) * 1000)
S2024 = int(time.mktime((2024, 1, 1, 0, 0, 0, 0, 0, 0)) * 1000)


def pick(cands, prefix):
    return next(f for n, f in cands.items() if n.startswith(prefix))


TARGETS = {
    "基準（2倍＋200日平均）": strat_baseline,
    "A1": pick(agent_a.CANDIDATES, "A1"),
    "A2": pick(agent_a.CANDIDATES, "A2"),
    "B1": pick(agent_b.CANDIDATES, "B1"),
}

for borrow in (0.025, 0.05):
    leveraged.BORROW = borrow
    data = load_train(cut=FAR)
    last = time.strftime("%Y-%m-%d", time.gmtime(data["days"][-1] / 1000))
    print(f"\n=== 借入コスト 年{borrow:.1%}・売買コスト 片道{COST * 1e4:.0f}bp（データ〜{last}） ===")
    print(f"{'戦略':22s} | {'2015〜':^34s} | {'2024〜':^34s}")
    for name, fac in TARGETS.items():
        row = f"{name:22s}"
        for s in (S2015, S2024):
            r = stats(*backtest(data["days"], data["closes"], data["fund"], fac(), start=s, cost=COST,
                                default_funding=0.0), periods=252)
            row += (f" | 年率{r['年率']:+6.1%} DD{r['最大DD']:5.1%} 年率/DD{r['年率'] / r['最大DD']:5.2f} "
                    f"売買{r['売買/年']:4.1f}")
        print(row)
