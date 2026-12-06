"""記録した相場データから、銘柄ごとのスプレッドを調整する。

1. κ（板の厚み）を実データから推定：成行注文がミッドからどこまで届くかの分布に λ(d)=A·e^(−κd) を当てはめる
2. 推定した κ を中心に、κ の倍率と片側スプレッドの最小値を格子探索し、学習データで一番成績のいい組を選ぶ
3. 結果を calib.json に保存。必ず別の時間帯のデータ（--test）で成績を確かめること

  python calibrate.py --train runs/run1.csv --test runs/run2.csv --out calib.json
"""
import argparse
import json
import math
from collections import defaultdict

from config import Params, load_calib
from sim import load_csv, run

FIT_RANGE_BP = (0.5, 15.0)


def fit_kappa(events) -> dict:
    """銘柄ごとに (A, κ) を推定。A は片側あたり毎分の成行回数、κ は 1/bp。"""
    mid, depth, t0, t1 = {}, defaultdict(list), {}, {}
    for e in events:
        t0.setdefault(e.coin, e.t)
        t1[e.coin] = e.t
        if e.kind == "mid":
            mid[e.coin] = e.px
        elif e.coin in mid:
            sgn = 1 if e.side == "B" else -1
            depth[e.coin].append(sgn * (e.px / mid[e.coin] - 1) * 1e4)
    out = {}
    for c, ds in depth.items():
        minutes = max((t1[c] - t0[c]) / 60, 1e-9)
        xs, ys = [], []
        d = FIT_RANGE_BP[0]
        while d <= FIT_RANGE_BP[1]:
            lam = sum(1 for x in ds if x >= d) / 2 / minutes
            if lam > 0:
                xs.append(d)
                ys.append(math.log(lam))
            d += 0.5
        if len(xs) < 3:
            continue
        n = len(xs)
        mx, my = sum(xs) / n, sum(ys) / n
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
        out[c] = {"A_per_min": math.exp(my - slope * mx), "kappa_fit": max(-slope, 0.01),
                  "trades_per_min": len(ds) / minutes}
    return out


def evaluate(events, p: Params, coins, equity: float):
    r = run(events, p, coins, equity)
    return r


def grid_search(events, coin: str, kappa_fit: float, base: Params, equity: float):
    """1銘柄ずつ、κ倍率 × 片側最小スプレッドを探す。成績＝損益 − 最大DDのペナルティ。"""
    ev = [e for e in events if e.coin == coin]
    fee = base.maker_fee_bp
    best = None
    for mult in (0.5, 0.75, 1.0, 1.5, 2.0):
        for min_half in (0.0, fee + 0.5, fee + 1.5, fee + 3.0, fee + 6.0):
            p = Params(**{**base.__dict__, "coin_kappa": {coin: kappa_fit * mult},
                          "coin_min_half": {coin: min_half}})
            r = run(ev, p, [coin], equity)
            pnl = r.final_equity - equity
            score = pnl - 0.5 * r.max_drawdown_pct / 100 * equity
            cand = (score, pnl, len(r.fills), kappa_fit * mult, min_half)
            if best is None or cand[0] > best[0]:
                best = cand
    return best


def main():
    ap = argparse.ArgumentParser(description="銘柄ごとのスプレッド調整")
    ap.add_argument("--train", required=True)
    ap.add_argument("--test")
    ap.add_argument("--out", default="calib.json")
    ap.add_argument("--equity", type=float, default=650.0)
    a = ap.parse_args()

    base = Params()
    train = load_csv(a.train)
    coins = sorted({e.coin for e in train})
    fits = fit_kappa(train)
    print("銘柄   成行/分  推定κ(1/bp)  →  採用κ  片側最小  学習データ損益  約定")
    calib = {"train": a.train, "coins": {}}
    for c in coins:
        if c not in fits:
            continue
        score, pnl, nfill, k, mh = grid_search(train, c, fits[c]["kappa_fit"], base, a.equity)
        calib["coins"][c] = {**fits[c], "kappa": k, "min_half_bp": mh}
        print(f"{c:5s} {fits[c]['trades_per_min']:8.1f} {fits[c]['kappa_fit']:11.3f}  → {k:6.3f} {mh:7.1f}bp "
              f"{pnl:+12.2f}$ {nfill:5d}")
    with open(a.out, "w") as f:
        json.dump(calib, f, indent=2)
    print(f"保存: {a.out}")

    for name, path in (("学習データ", a.train), ("検証データ（未使用の時間帯）", a.test)):
        if not path:
            continue
        ev = train if path == a.train else load_csv(path)
        cs = sorted({e.coin for e in ev})
        r0 = run(ev, Params(), cs, a.equity)
        r1 = run(ev, load_calib(Params(), a.out), cs, a.equity)
        print(f"\n=== {name} ===")
        for label, r in (("調整前（投稿の設定）", r0), ("調整後", r1)):
            m = r.metrics()
            print(f"{label:12s} 損益 {m['損益']:>7}  最大DD {m['最大DD']:>6}  約定 {m['約定回数']:>5}  "
                  f"往復 {m['往復']:>4}  勝率 {m['勝率']:>6}  手数料 {m['手数料']:>7}")


if __name__ == "__main__":
    main()
