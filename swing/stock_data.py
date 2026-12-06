"""Yahoo Finance から株・ETFの日足（配当・分割調整後の終値）を取得してキャッシュする。"""
import json
import os
import time
import urllib.request

CACHE = os.path.join(os.path.dirname(__file__), "data")


def _fetch(symbol: str) -> dict:
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"raw_{symbol}.json")
    if os.path.exists(path):
        return json.load(open(path))
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           f"?period1=0&period2={int(time.time())}&interval=1d&events=div%2Csplit")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for i in range(4):
        try:
            d = json.load(urllib.request.urlopen(req, timeout=30))["chart"]["result"][0]
            break
        except Exception:
            if i == 3:
                raise
            time.sleep(2 ** i)
    json.dump(d, open(path, "w"))
    return d


def _day(ts: int) -> int:
    return (ts + 12 * 3600) // 86400 * 86400 * 1000      # 日付（UTC 0時, ms）に丸める


def adj_closes(symbol: str, refresh: bool = False) -> dict:
    """{日付: 配当・分割調整後の終値}。
    米国は Yahoo の調整後終値をそのまま使う。日本（.T）は Yahoo の調整後終値が壊れているため、
    調整前の終値から自分で作る：異常値の除去 → 分割の検出・補正 → 分配金の再投資。"""
    if refresh:
        p = os.path.join(CACHE, f"raw_{symbol}.json")
        if os.path.exists(p):
            os.remove(p)
    d = _fetch(symbol)
    if not symbol.endswith(".T"):
        return {_day(ts): float(px) for ts, px in zip(d["timestamp"], d["indicators"]["adjclose"][0]["adjclose"])
                if px}
    raw = [(_day(ts), float(px)) for ts, px in zip(d["timestamp"], d["indicators"]["quote"][0]["close"])
           if px and px > 0]
    divs = {_day(int(k)): float(v["amount"]) for k, v in d.get("events", {}).get("dividends", {}).items()}
    return clean_jp(raw, divs)


def clean_jp(raw: list, divs: dict) -> dict:
    # 1) 異常値：前後10日の中央値から3倍以上離れた日を捨てる
    px = [p for _, p in raw]
    keep = []
    for i, (t, p) in enumerate(raw):
        win = sorted(px[max(0, i - 10):i] + px[i + 1:i + 11])
        med = win[len(win) // 2] if win else p
        if 1 / 3 < p / med < 3:
            keep.append((t, p))
    # 2) 分割：1日で1/2以下や2倍以上の変化が整数比に近ければ分割とみなし、それ以前の価格を補正
    adj = [p for _, p in keep]
    for i in range(1, len(keep)):
        r = keep[i - 1][1] / keep[i][1]
        for ratio in (r, 1 / r):
            n = round(ratio)
            if n >= 2 and abs(ratio / n - 1) < 0.08:
                f = 1 / n if ratio == r else n
                for j in range(i):
                    adj[j] *= f
                break
    # 3) 分配金を再投資したことにした指数（分配金/株価が10%超の怪しいデータは無視）
    out, idx = {}, 1.0
    for i, (t, _) in enumerate(keep):
        if i:
            div = divs.get(t, 0.0)
            yld = div / keep[i - 1][1] if keep[i - 1][1] else 0
            idx *= (adj[i] + (div * adj[i] / keep[i][1] if 0 < yld < 0.10 else 0)) / adj[i - 1]
        out[t] = idx
    return out
