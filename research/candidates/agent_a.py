"""エージェントA：S&P500 自体のタイミング／エクスポージャー調整の候補。

基準（SPY終値＞200日平均なら SPYx2 全額、下なら現金）に対して、
(1) 200日平均の上下に ±3% の帯（ヒステリシス）を設けてダマシ売買を減らす、
(2) 直近20日の実現ボラティリティでレバレッジを調整する、の2つを組み合わせた。
"""
import math
import os
import sys

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import harness  # noqa: E402,F401  （backtest.py のある swing ディレクトリを sys.path に追加するため）
from backtest import sma  # noqa: E402


def _rvol(h, n=20):
    """直近 n 日の日次リターンの標準偏差（年率換算）。"""
    if len(h) < n + 1:
        return None
    r = [h[j] / h[j - 1] - 1 for j in range(len(h) - n, len(h))]
    m = sum(r) / n
    return math.sqrt(sum((x - m) ** 2 for x in r) / n * 252)


def _alloc(L):
    """目標レバレッジ L（0〜3倍）を SPY / SPYx2 / SPYx3 の組み合わせ（合計≦1）に変換。"""
    L = max(0.0, min(3.0, L))
    if L <= 1e-9:
        return {}
    if L <= 1:
        return {"SPY": L}
    if L <= 2:
        out = {"SPYx2": L - 1, "SPY": 2 - L}
    else:
        out = {"SPYx3": L - 2, "SPYx2": 3 - L}
    return {k: v for k, v in out.items() if v > 1e-9}


def band_trend(n=200, band=0.03, vol_target=None, lev_min=1.0, lev_max=2.0, vol_n=20, step=0.5):
    """SPYの終値が n日平均×(1+band) を上回ったら「強気」、n日平均×(1-band) を下回ったら「弱気」。
    その間は前の状態を維持（ヒステリシス）。強気中は SPYx2（vol_target 指定時は
    目標ボラ÷実現ボラ で lev_min〜lev_max 倍に調整、step 単位に丸めて細かい売買を抑える）。弱気は現金。"""
    def factory():
        st = {"on": False}

        def f(hist, i):
            h = hist["SPY"]
            m = sma(h, n)
            if m is None:
                return {}
            if st["on"] and h[-1] < m * (1 - band):
                st["on"] = False
            elif not st["on"] and h[-1] > m * (1 + band):
                st["on"] = True
            if not st["on"]:
                return {}
            if vol_target is None:
                return {"SPYx2": 1.0}
            v = _rvol(h, vol_n)
            L = lev_max if not v else max(lev_min, min(lev_max, vol_target / v))
            if step:
                L = round(L / step) * step
            return _alloc(L)
        return f
    return factory


CANDIDATES = {
    "A1_200日±3%帯_SPYx2": band_trend(),
    "A2_200日±3%帯_ボラ調整1-2倍": band_trend(vol_target=0.40, lev_min=1.0, lev_max=2.0),
    "A3_200日±3%帯_ボラ調整1-3倍": band_trend(vol_target=0.40, lev_min=1.0, lev_max=3.0),
}

TRIED = 180

NOTES = """
【考え方】
基準の弱点を調べると、最大DD 53.6% のほとんどは 1999-2003年に200日平均の前後で売買を繰り返した「ダマシ」の損失の積み重ね。
そこで (1) 200日平均の ±3% に帯を設け、上の線を超えたら買い・下の線を割ったら売る（帯の中では前の状態を維持）ことでダマシを減らした。
売買は年7回→年0.8回程度に減る。残るDDは 1998年・2010-2011年のような「平均より上での急落」なので、
(2) 直近20日の実現ボラ（年率）で レバレッジ = 0.40 ÷ 実現ボラ を計算し、1〜2倍（A3は1〜3倍）に制限、0.5倍刻みに丸めた
（荒れた相場ではSPY 1倍に落とし、静かな相場ではレバを上げる）。

【調整用期間の成績】（年率 / 最大DD / 年率÷最大DD）
基準        全体 +10.9%/53.6%/0.20  前半 +12.2%/47.7%/0.26  後半 +9.9%/39.8%/0.25
A1 帯のみ    全体 +16.1%/36.6%/0.44  前半 +15.2%/36.6%/0.42  後半 +16.8%/29.8%/0.56
A2 帯+ボラ1-2倍 全体 +16.0%/32.0%/0.50  前半 +14.6%/32.0%/0.46  後半 +17.2%/29.8%/0.58
A3 帯+ボラ1-3倍 全体 +17.8%/37.0%/0.48  前半 +15.6%/37.0%/0.42  後半 +19.6%/36.8%/0.53

【近いパラメータでの頑健性】
・帯の幅：200日平均で帯 1%〜6% のどれでも、前半・後半とも年率÷最大DD が基準を上回った（前半0.40〜0.46、後半0.34〜0.73）。
  ただし平均の日数を150日・250日に変えると帯の幅による結果のばらつきが大きく（150日＋帯1〜2%は前半で基準より悪い）、200日±3%が特に良いわけではなく「200日＋数%の帯」が効くと理解すべき。
・A2：帯2〜5%×目標ボラ0.35〜0.45 の12通りすべてで両期間とも基準超え（前半0.32〜0.50、後半0.40〜0.63）。ボラ計算期間10〜60日、丸め幅0.25〜1倍でも同程度。
・A3：同じく両期間で基準超えだが余裕は小さい（前半の最悪0.28）。帯2%や目標ボラ0.5ではDDが45〜57%に達するので、DD許容40%を超えうる攻めの案。
・効かなかった案：50日・100日平均での確認、複数の移動平均の平均でレバ配分（短い平均はダマシが増え悪化）、帯なしの単純ボラターゲット（年率が下がる）、k日連続確認（中程度）。
  月末だけ判定する方法は帯と似た効果があった（全体0.48）が、平均日数への感度が大きかった。

【注意】
売買回数が年1回前後と少なく、改善は1998年・2000-2002年・2008年・2011年など数回の局面の扱いに大きく依存している（標本が少ない）。
現金部分の金利はゼロ扱い。合成レバETF（特にSPYx3）は実際のETFと乖離しうる。
"""
