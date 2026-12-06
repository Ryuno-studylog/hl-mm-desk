"""Hyperliquid から日足と資金調達料の履歴を取得してキャッシュする。"""
import json
import os
import time
import urllib.request

API = "https://api.hyperliquid.xyz/info"
CACHE = os.path.join(os.path.dirname(__file__), "data")
DAY_MS = 86_400_000


def _post(body):
    req = urllib.request.Request(API, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    for i in range(4):
        try:
            return json.load(urllib.request.urlopen(req, timeout=30))
        except Exception:
            if i == 3:
                raise
            time.sleep(2 ** i)


def daily_closes(coin: str, refresh: bool = False) -> dict:
    """{日付(UTC, ms): 終値}。当日の未確定の足は除く。"""
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"{coin}_1d.json")
    if os.path.exists(path) and not refresh:
        return {int(k): v for k, v in json.load(open(path)).items()}
    now = int(time.time() * 1000)
    rows = _post({"type": "candleSnapshot",
                  "req": {"coin": coin, "interval": "1d", "startTime": 0, "endTime": now}})
    out = {r["t"]: float(r["c"]) for r in rows if r["T"] < now}
    json.dump(out, open(path, "w"))
    return out


def daily_funding(coin: str, refresh: bool = False) -> dict:
    """{日付(UTC, ms): その日の資金調達料の合計（ロングが払う率）}"""
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, f"{coin}_funding.json")
    if os.path.exists(path) and not refresh:
        return {int(k): v for k, v in json.load(open(path)).items()}
    out: dict = {}
    start = 0
    while True:
        rows = _post({"type": "fundingHistory", "coin": coin, "startTime": start})
        if not rows:
            break
        for r in rows:
            day = r["time"] // DAY_MS * DAY_MS
            out[day] = out.get(day, 0.0) + float(r["fundingRate"])
        nxt = rows[-1]["time"] + 1
        if nxt <= start or len(rows) < 500:
            break
        start = nxt
        time.sleep(0.2)
    json.dump(out, open(path, "w"))
    return out
