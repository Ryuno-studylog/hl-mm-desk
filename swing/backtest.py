"""日足スイング戦略のバックテスト（ロングか現金のみ・レバレッジなし）。

- シグナルは当日の終値までで計算し、翌日の値動きから反映（先読みなし）
- コスト：売買ごとに手数料4.5bp＋スリッページ5bp、ロング中は実際の資金調達料
  （履歴のない2023年5月以前は1日0.03%＝年約11%と仮定）
- 期間を「調整用（〜2023年末）」と「検証用（2024年〜）」に分ける。
  パラメータは調整用で選び、検証用の成績で判断する

  python backtest.py
"""
import math
import sys
import time

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from data import daily_closes, daily_funding  # noqa: E402

COINS = ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "AVAX", "LINK", "LTC", "BCH", "ADA", "DOT"]
COST = (4.5 + 5.0) / 1e4          # 片道
DEFAULT_FUNDING = 0.0003          # 1日あたり（履歴がない期間）
SPLIT = int(time.mktime((2024, 1, 1, 0, 0, 0, 0, 0, 0)) * 1000)
DAY_MS = 86_400_000


def load(coins=COINS):
    closes = {c: daily_closes(c) for c in coins}
    fund = {c: daily_funding(c) for c in coins}
    days = sorted(set().union(*[set(v) for v in closes.values()]))
    return days, closes, fund


# ---------- 戦略：各日の目標ウェイト {銘柄: 比率} を返す ----------
def sma(xs, n):
    return sum(xs[-n:]) / n if len(xs) >= n else None


def strat_buy_hold(coins):
    def f(hist, i):
        avail = [c for c in coins if len(hist[c]) > 0]
        return {c: 1 / len(avail) for c in avail} if avail else {}
    return f


def strat_sma(coins, n):
    """終値がN日移動平均より上なら持つ、下なら現金。資金は銘柄数で等分。"""
    def f(hist, i):
        w = {}
        for c in coins:
            h = hist[c]
            m = sma(h, n)
            if m is not None and h[-1] > m:
                w[c] = 1 / len(coins)
        return w
    return f


def strat_sma_full(coins, n, max_w=0.5):
    """N日平均より上の銘柄だけに資金を全部回す（等分、1銘柄 max_w まで）。全部下なら現金。"""
    def f(hist, i):
        up = [c for c in coins if (m := sma(hist[c], n)) is not None and hist[c][-1] > m]
        if not up:
            return {}
        w = min(max_w, 1 / len(up))
        return {c: w for c in up}
    return f


def strat_donchian(coins, n_in, n_out):
    """N日高値を更新したら買い、M日安値を割ったら売り。資金は銘柄数で等分。"""
    state = {c: False for c in coins}

    def f(hist, i):
        for c in coins:
            h = hist[c]
            if len(h) <= n_in:
                continue
            if not state[c] and h[-1] >= max(h[-n_in - 1:-1]):
                state[c] = True
            elif state[c] and h[-1] <= min(h[-n_out - 1:-1]):
                state[c] = False
        return {c: 1 / len(coins) for c in coins if state[c]}
    return f


def strat_momentum(coins, lookback, top, rebalance=7):
    """週1回、過去L日の上昇率が高い上位K銘柄を持つ（上昇率がマイナスの銘柄は持たない）。"""
    cur: dict = {}

    def f(hist, i):
        nonlocal cur
        if i % rebalance:
            return cur
        rets = {c: hist[c][-1] / hist[c][-lookback - 1] - 1 for c in coins if len(hist[c]) > lookback}
        best = sorted((r, c) for c, r in rets.items() if r > 0)[-top:]
        cur = {c: 1 / top for _, c in best}
        return cur
    return f


def rsi(xs, n=2):
    """RSI（相対力指数）。直近n日の値上がり幅と値下がり幅の比。0〜100、低いほど売られすぎ。"""
    if len(xs) < n + 1:
        return None
    up = dn = 0.0
    for j in range(len(xs) - n, len(xs)):
        ch = xs[j] - xs[j - 1]
        up += max(ch, 0)
        dn += max(-ch, 0)
    return 100.0 if dn == 0 else 100 - 100 / (1 + up / dn)


def strat_pullback(coins, entry=10, exit_sma=5, trend=200, max_pos=3):
    """短期の押し目買い：上昇トレンド中（終値＞200日平均）にRSI(2)が entry 未満まで売られたら買い、
    終値が5日平均を上回ったら売る。同時に持つのは max_pos 銘柄まで（1銘柄＝資金の 1/max_pos）。"""
    held: set = set()

    def f(hist, i):
        for c in list(held):
            h = hist[c]
            if len(h) >= exit_sma and h[-1] > sma(h, exit_sma):
                held.discard(c)
        cands = []
        for c in coins:
            h = hist[c]
            if c in held or len(h) < trend:
                continue
            r = rsi(h, 2)
            if h[-1] > sma(h, trend) and r is not None and r < entry:
                cands.append((r, c))
        for _, c in sorted(cands):
            if len(held) < max_pos:
                held.add(c)
        return {c: 1 / max_pos for c in held}
    return f


def strat_blend(parts):
    """複数の戦略に資金を分ける。parts: [(比率, 戦略), ...]"""
    def f(hist, i):
        out: dict = {}
        for wt, s in parts:
            for c, x in s(hist, i).items():
                out[c] = out.get(c, 0) + wt * x
        return out
    return f


def with_cash(strategy, cash):
    """使っていない資金を短期国債ETFなど（cash）で持つ。現金の利息分を取り込む。"""
    def f(hist, i):
        w = strategy(hist, i)
        rest = 1 - sum(w.values())
        if rest > 1e-9 and hist.get(cash):
            w = {**w, cash: w.get(cash, 0) + rest}
        return w
    return f


def vol_target(strategy, target=0.20, window=30, periods=365):
    """各銘柄のウェイトを「直近の年率ボラ」が target になるよう縮める（増やしはしない）。
    荒れている時ほど持つ量が減るので、ドローダウンが小さくなる。"""
    def f(hist, i):
        w = strategy(hist, i)
        out = {}
        for c, wt in w.items():
            h = hist[c][-window - 1:]
            if len(h) < window + 1:
                continue
            rets = [math.log(h[j] / h[j - 1]) for j in range(1, len(h))]
            vol = math.sqrt(sum(r * r for r in rets) / len(rets) * periods)
            out[c] = wt * min(1.0, target / vol) if vol > 0 else wt
        return out
    return f


# ---------- 実行 ----------
def backtest(days, closes, fund, strategy, start=None, end=None, cost=COST,
             default_funding=DEFAULT_FUNDING):
    hist = {c: [] for c in closes}
    w: dict = {}
    eq, curve, turnover = 1.0, [], 0.0
    for i, d in enumerate(days):
        # 前日のウェイトで今日の値動きを受ける
        if w and hist:
            r = 0.0
            for c, wt in w.items():
                if d in closes[c] and hist[c]:
                    r += wt * (closes[c][d] / hist[c][-1] - 1)
                    if default_funding or fund.get(c):
                        fc = fund.get(c) or {}
                        r -= wt * fc.get(d, default_funding if not fc or d < min(fc) else 0.0)
            if (start is None or d >= start) and (end is None or d < end):
                eq *= 1 + r
        for c in closes:
            if d in closes[c]:
                hist[c].append(closes[c][d])
        new = strategy(hist, i)
        chg = sum(abs(new.get(c, 0) - w.get(c, 0)) for c in set(new) | set(w))
        if (start is None or d >= start) and (end is None or d < end):
            eq *= 1 - chg * cost
            turnover += chg
            curve.append((d, eq))
        w = new
    return curve, turnover


def stats(curve, turnover, periods=365):
    if len(curve) < 2:
        return {}
    eqs = [e for _, e in curve]
    yrs = (curve[-1][0] - curve[0][0]) / DAY_MS / 365
    rets = [eqs[i] / eqs[i - 1] - 1 for i in range(1, len(eqs))]
    mu = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / len(rets))
    peak, mdd = eqs[0], 0.0
    for e in eqs:
        peak = max(peak, e)
        mdd = max(mdd, 1 - e / peak)
    cagr = eqs[-1] ** (1 / yrs) - 1 if yrs > 0 else 0
    return {"年率": cagr, "最大DD": mdd, "シャープ": mu / sd * math.sqrt(periods) if sd else 0,
            "合計": eqs[-1] - 1, "売買/年": turnover / yrs if yrs else 0}


STRATEGIES = {
    "保有し続ける（12銘柄等分）": lambda: strat_buy_hold(COINS),
    "BTCを保有し続ける": lambda: strat_buy_hold(["BTC"]),
    **{f"移動平均{n}日（12銘柄）": (lambda n=n: strat_sma(COINS, n)) for n in (20, 50, 100, 200)},
    **{f"BTCのみ 移動平均{n}日": (lambda n=n: strat_sma(["BTC"], n)) for n in (50, 100, 200)},
    **{f"ブレイクアウト{a}/{b}日": (lambda a=a, b=b: strat_donchian(COINS, a, b)) for a, b in ((20, 10), (55, 20))},
    **{f"モメンタム{l}日 上位{k}": (lambda l=l, k=k: strat_momentum(COINS, l, k))
       for l in (14, 28, 56) for k in (3,)},
    "BTCのみ 移動平均50日＋ボラ20%": lambda: vol_target(strat_sma(["BTC"], 50)),
    "BTCのみ 移動平均100日＋ボラ20%": lambda: vol_target(strat_sma(["BTC"], 100)),
    "移動平均50日（12銘柄）＋ボラ20%": lambda: vol_target(strat_sma(COINS, 50)),
    "ブレイクアウト55/20日＋ボラ20%": lambda: vol_target(strat_donchian(COINS, 55, 20)),
    "ブレイクアウト20/10日＋ボラ20%": lambda: vol_target(strat_donchian(COINS, 20, 10)),
}


def main():
    days, closes, fund = load()
    print(f"データ: {time.strftime('%Y-%m-%d', time.gmtime(days[0] / 1000))} 〜 "
          f"{time.strftime('%Y-%m-%d', time.gmtime(days[-1] / 1000))}  手数料＋滑り {COST * 1e4:.1f}bp/片道、資金調達料込み\n")
    hdr = f"{'戦略':26s} | {'調整用 〜2023':^30s} | {'検証用 2024〜':^30s}"
    print(hdr)
    print(f"{'':26s} | {'年率':>8s} {'最大DD':>7s} {'シャープ':>6s} | {'年率':>8s} {'最大DD':>7s} {'シャープ':>6s} {'売買/年':>6s}")
    for name, mk in STRATEGIES.items():
        a = stats(*backtest(days, closes, fund, mk(), end=SPLIT))
        b = stats(*backtest(days, closes, fund, mk(), start=SPLIT))
        print(f"{name:26s} | {a['年率']:+8.1%} {a['最大DD']:7.1%} {a['シャープ']:6.2f} | "
              f"{b['年率']:+8.1%} {b['最大DD']:7.1%} {b['シャープ']:6.2f} {b['売買/年']:6.1f}")


if __name__ == "__main__":
    main()
