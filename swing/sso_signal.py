"""毎朝のシグナル判定：S&P500 2倍＋200日平均。

ルール：SPY（配当込み）の終値が200日平均より上なら SSO（S&P500 2倍ETF）を全額保有、下なら現金。
判定の前に、データの異常をチェックする。異常があれば「注文保留」を出す。

  python sso_signal.py          # 人が読む形式
  python sso_signal.py --json   # 機械が読む形式
終了コード：0=正常、1=注意（判定は有効だが確認推奨）、2=異常（注文保留）
"""
import argparse
import json
import sys
import time
import urllib.request
from dataclasses import asdict, dataclass, field

SIGNAL = "SPY"                      # 判定に使う銘柄
HOLD = "SSO"                        # 保有する銘柄
CROSS = ["IVV", "VOO", "^GSPC"]     # 照合用（同じS&P500に連動）
SMA_N = 200
NEAR_PCT = 1.0                      # 平均との差がこれ未満なら「境界付近」と注意
MAX_AGE_DAYS = 4                    # 最新データがこれより古ければ異常
CROSS_TOL = 0.006                   # 日次リターンの許容差（配当落ち日のずれを含む）
LEV_TOL = 0.01                      # SSO の日次リターンと 2×SPY の許容差
JUMP = 0.08                         # 1日8%超の値動きは要確認


def fetch(symbol: str, days: int = 400) -> dict:
    """Yahoo から直近の日足を取得（キャッシュしない）。{"t": [日付ms], "close": [...], "adj": [...]}"""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(symbol)}"
           f"?period1={int(time.time()) - days * 86400}&period2={int(time.time())}&interval=1d")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    for i in range(4):
        try:
            d = json.load(urllib.request.urlopen(req, timeout=30))["chart"]["result"][0]
            break
        except Exception:
            if i == 3:
                raise
            time.sleep(2 ** i)
    q = d["indicators"]["quote"][0]["close"]
    adj = d["indicators"].get("adjclose", [{"adjclose": q}])[0]["adjclose"]
    # Yahoo の日足の時刻は取引開始時刻（米国なら UTC 14:30）なので、そのまま UTC の日付に切り捨てる
    rows = [(ts // 86400 * 86400 * 1000, c, a)
            for ts, c, a in zip(d["timestamp"], q, adj) if c and a]
    return {"t": [r[0] for r in rows], "close": [r[1] for r in rows], "adj": [r[2] for r in rows]}


@dataclass
class Report:
    date: str = ""
    signal: str = ""            # "HOLD" か "CASH"
    prev_signal: str = ""
    action: str = ""
    close: float = 0.0
    sma: float = 0.0
    distance_pct: float = 0.0
    status: str = "OK"          # OK / WARN / ERROR
    issues: list = field(default_factory=list)

    def add(self, level: str, msg: str):
        self.issues.append(f"[{level}] {msg}")
        order = {"OK": 0, "WARN": 1, "ERROR": 2}
        if order[level] > order[self.status]:
            self.status = level


def _rets(xs):
    return [xs[i] / xs[i - 1] - 1 for i in range(1, len(xs))]


def evaluate(data: dict, now_ms: int | None = None) -> Report:
    """data: {銘柄: fetch() の結果}。ネットワークを使わない純粋な判定（テスト可能）。"""
    rep = Report()
    now_ms = now_ms or int(time.time() * 1000)
    s = data.get(SIGNAL)
    if not s or len(s["adj"]) < SMA_N + 2:
        rep.add("ERROR", f"{SIGNAL} のデータが足りません（{len(s['adj']) if s else 0}日分）")
        rep.action = "注文保留（データ不足）"
        return rep

    # 1) 鮮度
    age = (now_ms - s["t"][-1]) / 86_400_000
    rep.date = time.strftime("%Y-%m-%d", time.gmtime(s["t"][-1] / 1000))
    if age > MAX_AGE_DAYS:
        rep.add("ERROR", f"最新データが {age:.1f} 日前（{rep.date}）で古すぎます")

    # 2) シグナル（今日と前日）
    adj = s["adj"]
    sma = sum(adj[-SMA_N:]) / SMA_N
    prev_sma = sum(adj[-SMA_N - 1:-1]) / SMA_N
    rep.close, rep.sma = adj[-1], sma
    rep.distance_pct = (adj[-1] / sma - 1) * 100
    rep.signal = "HOLD" if adj[-1] > sma else "CASH"
    rep.prev_signal = "HOLD" if adj[-2] > prev_sma else "CASH"
    if abs(rep.distance_pct) < NEAR_PCT:
        rep.add("WARN", f"200日平均との差が {rep.distance_pct:+.2f}% で境界付近です（翌日に反転しやすい）")

    # 3) 急な値動き
    for i, r in enumerate(_rets(s["close"][-6:])):
        if abs(r) > JUMP:
            rep.add("WARN", f"{SIGNAL} が1日で {r:+.1%} 動いています（分割・データ誤り・暴落のどれか要確認）")

    # 4) 照合：同じ日の日次リターンが、他のS&P500連動銘柄・指数と合っているか
    sdays = dict(zip(s["t"], s["close"]))
    for sym in CROSS:
        c = data.get(sym)
        if not c:
            rep.add("WARN", f"照合用の {sym} を取得できませんでした")
            continue
        if c["t"][-1] != s["t"][-1]:
            rep.add("WARN", f"{sym} の最新日（{time.strftime('%Y-%m-%d', time.gmtime(c['t'][-1] / 1000))}）が"
                            f" {SIGNAL} と違います")
        cdays = dict(zip(c["t"], c["close"]))
        common = [t for t in s["t"][-6:] if t in cdays]
        bad = 0
        for a, b in zip(common, common[1:]):
            r1 = sdays[b] / sdays[a] - 1
            r2 = cdays[b] / cdays[a] - 1
            if abs(r1 - r2) > CROSS_TOL:
                bad += 1
                rep.add("ERROR", f"{time.strftime('%m/%d', time.gmtime(b / 1000))} の値動きが {SIGNAL} {r1:+.2%} と"
                                 f" {sym} {r2:+.2%} で食い違っています")
        # 指数でも同じシグナルになるか（配当の差はあるが、方向が逆なら注意）
        if sym == "^GSPC" and len(c["close"]) >= SMA_N:
            g_sig = "HOLD" if c["close"][-1] > sum(c["close"][-SMA_N:]) / SMA_N else "CASH"
            if g_sig != rep.signal:
                rep.add("WARN", f"S&P500指数で判定すると {g_sig} になります（境界付近の可能性）")

    # 5) 保有銘柄 SSO が 2×SPY で動いているか
    h = data.get(HOLD)
    if not h:
        rep.add("WARN", f"{HOLD} を取得できませんでした")
    else:
        hdays = dict(zip(h["t"], h["close"]))
        common = [t for t in s["t"][-6:] if t in hdays]
        for a, b in zip(common, common[1:]):
            r1 = 2 * (sdays[b] / sdays[a] - 1)
            r2 = hdays[b] / hdays[a] - 1
            if abs(r1 - r2) > LEV_TOL:
                rep.add("WARN", f"{time.strftime('%m/%d', time.gmtime(b / 1000))} の {HOLD} {r2:+.2%} が"
                                f" 2×{SIGNAL} {r1:+.2%} と離れています（分割・データ誤りの可能性）")

    # 6) 行動
    if rep.status == "ERROR":
        rep.action = "注文保留（データに異常。人が確認するまで売買しない）"
    elif rep.signal == rep.prev_signal:
        rep.action = f"変更なし（{'SSOを保有' if rep.signal == 'HOLD' else '現金のまま'}）"
    elif rep.signal == "HOLD":
        rep.action = "SSOを買う（資金の全額）"
    else:
        rep.action = "SSOを全部売る（現金へ）"
    return rep


def format_report(r: Report) -> str:
    mark = {"OK": "✅", "WARN": "⚠️", "ERROR": "🛑"}[r.status]
    lines = [
        f"{mark} {r.date} の判定：{r.action}",
        f"SPY {r.close:,.2f} / 200日平均 {r.sma:,.2f}（差 {r.distance_pct:+.2f}%）  "
        f"シグナル {r.signal}（前日 {r.prev_signal}）",
    ]
    lines += r.issues or ["データチェック：問題なし"]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="S&P500 2倍＋200日平均のシグナル判定")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    data = {}
    for sym in [SIGNAL, HOLD, *CROSS]:
        try:
            data[sym] = fetch(sym)
        except Exception as e:
            print(f"{sym} の取得に失敗: {e}", file=sys.stderr)
    rep = evaluate(data)
    print(json.dumps(asdict(rep), ensure_ascii=False, indent=2) if a.json else format_report(rep))
    sys.exit({"OK": 0, "WARN": 1, "ERROR": 2}[rep.status])


if __name__ == "__main__":
    main()
