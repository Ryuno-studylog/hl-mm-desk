"""ペーパートレード用シミュレーター。

イベント列（ミッド更新・市場の約定）を流し込み、気配が約定したかを判定する。
- 合成データ：`synthetic_events` が生成（有害フローや価格インパクト込み）
- 実データ：`recorder.py` が記録したCSVを `load_csv` で読み込む

注意：板の待ち行列の順番は再現していない。実データでも「価格に触れたら約定」と見なすので、
実際より成績が良く出やすい。
"""
import argparse
import csv
import os
import math
import random
from dataclasses import dataclass, field

from config import load_calib, Params
from strategy import FlowToxicity, VolEstimator, apply_exposure_cap, lot_size, make_quote, quote_sizes


@dataclass
class Event:
    t: float              # 秒
    coin: str
    kind: str             # 'mid' か 'trade'
    px: float
    side: str = ""        # trade: 'B'=成行買い, 'S'=成行売り
    sz: float = math.inf  # trade: サイズ（合成データでは無限＝全量約定）


@dataclass
class RoundTrip:
    coin: str
    t_open: float
    t_close: float
    pnl: float
    reason: str           # 'tp' / 'inventory' / 'stop'


@dataclass
class Fill:
    t: float
    coin: str
    side: str             # 'buy' / 'sell'
    px: float
    qty: float            # コイン数（正）
    mid: float
    edge_bp: float        # ミッドからの距離（買いは安いほど、売りは高いほど＋）
    spread_bp: float      # 約定した時の気配の全幅
    fee: float
    realized: float       # この約定で確定した損益（手数料抜き）
    pos_after: float
    q_after: float        # ロット数で見た在庫
    equity_after: float
    kind: str             # 'maker' / 'stop'


FILL_FIELDS = list(Fill.__dataclass_fields__)


@dataclass
class CoinState:
    vol: VolEstimator
    tox: FlowToxicity
    mid: float = 0.0
    pos: float = 0.0          # コイン数（+ロング）
    avg_px: float = 0.0
    lot: float = 0.0          # 最後に気配を出した時のロットサイズ
    bid: tuple | None = None  # (価格, サイズ)
    ask: tuple | None = None
    last_quote_t: float = -1e9
    last_trade_px: float = 0.0
    spread_bp: float = 0.0    # 現在の気配の全幅
    t_open: float | None = None
    rt_pnl: float = 0.0       # 進行中の往復の実現損益（手数料込み）
    pnl: float = 0.0
    max_abs_q: float = 0.0


@dataclass
class Result:
    start_equity: float
    final_equity: float
    trips: list = field(default_factory=list)
    cancels: int = 0
    max_drawdown_pct: float = 0.0
    coin_pnl: dict = field(default_factory=dict)
    max_abs_q: float = 0.0
    halted: str = ""
    fills: list = field(default_factory=list)
    q_samples: list = field(default_factory=list)   # ミッド更新ごとの |q|
    name: str = "A-S"

    def metrics(self) -> dict:
        wins = sum(1 for t in self.trips if t.pnl > 0)
        n = len(self.trips)
        return {
            "最終資産": f"${self.final_equity:,.2f}",
            "損益": f"{(self.final_equity / self.start_equity - 1) * 100:+.1f}%",
            "最大DD": f"{self.max_drawdown_pct:.1f}%",
            "約定回数": f"{len(self.fills)}",
            "往復": f"{n}",
            "勝率": f"{wins / n * 100 if n else 0:.1f}%",
            "強制決済": f"{sum(1 for t in self.trips if t.reason == 'stop')}",
            "平均在庫|q|": f"{sum(self.q_samples) / len(self.q_samples) if self.q_samples else 0:.2f}",
            "最大在庫|q|": f"{self.max_abs_q:.2f}",
            "手数料": f"${sum(f.fee for f in self.fills):,.2f}",
            "停止": self.halted or "-",
        }

    def write_fills(self, path: str):
        with open(path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(FILL_FIELDS)
            for x in self.fills:
                w.writerow([getattr(x, k) if not isinstance(getattr(x, k), float) else f"{getattr(x, k):.10g}"
                            for k in FILL_FIELDS])

    def summary(self) -> str:
        wins = [t for t in self.trips if t.pnl > 0]
        n = len(self.trips)
        by = lambda r: sum(1 for t in self.trips if t.reason == r)
        best = max(self.coin_pnl.items(), key=lambda kv: kv[1]) if self.coin_pnl else ("-", 0)
        lines = [
            f"資産: ${self.start_equity:,.2f} → ${self.final_equity:,.2f} "
            f"({(self.final_equity / self.start_equity - 1) * 100:+.1f}%)",
            f"往復 {n} 回  勝ち {len(wins)} / 負け {n - len(wins)}  "
            f"勝率 {len(wins) / n * 100 if n else 0:.1f}%",
            f"利益確定 {by('tp')}  在庫偏りによる決済 {by('inventory')}  "
            f"強制決済 {by('stop')}  気配の取り消し {self.cancels}",
            f"最大ドローダウン {self.max_drawdown_pct:.1f}%  最大在庫 |q| {self.max_abs_q:.2f}",
            f"最高の銘柄 {best[0]} ${best[1]:+,.2f}",
            "銘柄別: " + "  ".join(f"{c} ${v:+,.2f}" for c, v in sorted(self.coin_pnl.items())),
        ]
        if self.halted:
            lines.append(f"停止: {self.halted}")
        return "\n".join(lines)


class PaperDesk:
    """mode='as'：Avellaneda-Stoikov＋有害フロー検知（本命）
    mode='naive'：直近約定価格±固定幅、約定のたびに出し直し（比較用）"""

    def __init__(self, p: Params, coins: list[str], equity: float, mode: str = "as"):
        assert mode in ("as", "naive")
        self.p = p
        self.mode = mode
        self.start = equity
        self.cash = equity          # 実現損益と手数料を反映した資産
        self.peak = equity
        self.result = Result(equity, equity, name="A-S" if mode == "as" else "素朴")
        self.halted = False
        self.c = {
            k: CoinState(VolEstimator(p.sigma_halflife_s, p.sigma_floor),
                         FlowToxicity(p.imb_window, p.imb_cancel, p.imb_restore))
            for k in coins
        }

    # ---------- 会計 ----------
    def equity(self) -> float:
        return self.cash + sum(s.pos * (s.mid - s.avg_px) for s in self.c.values() if s.pos)

    def _fill(self, coin: str, t: float, qty: float, px: float, fee_bp: float, reason: str):
        s = self.c[coin]
        fee = abs(qty) * px * fee_bp / 1e4
        realized = 0.0
        spread_at_fill = s.spread_bp
        if s.pos == 0 or (s.pos > 0) == (qty > 0):          # 建て増し
            new = s.pos + qty
            s.avg_px = (s.avg_px * s.pos + px * qty) / new
            s.pos = new
            if s.t_open is None:
                s.t_open = t
        else:                                                # 減らす（反転もあり）
            close = min(abs(qty), abs(s.pos)) * (1 if s.pos > 0 else -1)
            realized = close * (px - s.avg_px)
            s.pos -= close
            rest = qty + close
            if abs(s.pos) < 1e-12:
                s.pos = 0.0
            if rest and s.pos == 0:
                s.pos, s.avg_px = rest, px
        self.cash += realized - fee
        s.pnl += realized - fee
        s.rt_pnl += realized - fee
        if s.pos == 0 and s.t_open is not None:
            r = reason if reason == "stop" else ("tp" if s.rt_pnl > 0 else "inventory")
            self.result.trips.append(RoundTrip(coin, s.t_open, t, s.rt_pnl, r))
            s.t_open, s.rt_pnl = None, 0.0
        elif s.pos != 0 and s.t_open is None:
            s.t_open = t
        q = abs(s.pos) / s.lot if s.lot else 0
        s.max_abs_q = max(s.max_abs_q, q)
        edge = (s.mid - px) / s.mid * 1e4 * (1 if qty > 0 else -1) if s.mid else 0.0
        self.result.fills.append(Fill(
            t, coin, "buy" if qty > 0 else "sell", px, abs(qty), s.mid, edge, spread_at_fill, fee,
            realized, s.pos, (s.pos / s.lot if s.lot else 0.0), self.equity(),
            "stop" if reason == "stop" else "maker"))

    def _flatten(self, coin: str, t: float):
        s = self.c[coin]
        if s.pos == 0:
            return
        slip = self.p.taker_slip_bp / 1e4
        px = s.mid * (1 - slip) if s.pos > 0 else s.mid * (1 + slip)
        self._fill(coin, t, -s.pos, px, self.p.taker_fee_bp, "stop")
        s.bid = s.ask = None

    # ---------- 気配 ----------
    def _requote(self, coin: str, t: float):
        s = self.c[coin]
        eq = self.equity()
        lot = lot_size(eq, s.mid, self.p.equity_frac, self.p.leverage)
        if lot <= 0:
            s.bid = s.ask = None
            return
        s.lot = lot
        bsz, asz = quote_sizes(s.pos, lot)
        if self.mode == "naive":
            fair = s.last_trade_px or s.mid
            h = self.p.naive_half_spread_bp / 1e4
            s.bid = (min(fair * (1 - h), s.mid * (1 - self.p.min_edge_bp / 1e4)), bsz)
            s.ask = (max(fair * (1 + h), s.mid * (1 + self.p.min_edge_bp / 1e4)), asz)
            s.spread_bp = (s.ask[0] - s.bid[0]) / s.mid * 1e4
        else:
            qt = make_quote(self.p, s.mid, s.pos / lot, s.vol.sigma, s.tox, coin=coin)
            bid_on, ask_on, _ = apply_exposure_cap(s.pos, s.mid, lot, qt.bid_on, qt.ask_on,
                                                   self._exposure_budget(coin, eq))
            s.bid = (qt.bid_px, bsz) if bid_on else None
            s.ask = (qt.ask_px, asz) if ask_on else None
            s.spread_bp = qt.delta_bp
        s.last_quote_t = t

    def _exposure_budget(self, coin: str, eq: float) -> float:
        """資産×max_gross_x から、全銘柄の建玉と他銘柄の新規注文（最悪全部約定）を引いた残り。"""
        used = 0.0
        for k, s2 in self.c.items():
            used += abs(s2.pos) * s2.mid
            if k == coin:
                continue
            opening = []
            if s2.bid and s2.pos >= 0:
                opening.append(s2.bid[0] * s2.bid[1])
            if s2.ask and s2.pos <= 0:
                opening.append(s2.ask[0] * s2.ask[1])
            used += max(opening, default=0.0)
        return self.p.max_gross_x * eq - used

    # ---------- イベント処理 ----------
    def on_event(self, e: Event):
        if self.halted or e.coin not in self.c:
            return
        s = self.c[e.coin]
        if e.kind == "mid":
            s.mid = e.px
            s.vol.update(e.t, e.px)
            self._risk_checks(e.coin, e.t)
            if s.lot:
                self.result.q_samples.append(abs(s.pos) / s.lot)
            if not self.halted and t_due(s, e.t, self.p.requote_s):
                self._requote(e.coin, e.t)
        else:
            newly_cancelled = s.tox.add(e.side, e.sz if math.isfinite(e.sz) else 1.0)
            if self.mode == "naive":
                newly_cancelled = False
            elif newly_cancelled:
                self.result.cancels += 1
            filled = False
            if e.side == "S" and s.bid and e.px <= s.bid[0]:
                self._fill(e.coin, e.t, min(s.bid[1], e.sz), s.bid[0], self.p.maker_fee_bp, "")
                s.bid, filled = None, True
            elif e.side == "B" and s.ask and e.px >= s.ask[0]:
                self._fill(e.coin, e.t, -min(s.ask[1], e.sz), s.ask[0], self.p.maker_fee_bp, "")
                s.ask, filled = None, True
            if self.mode == "naive":
                s.last_trade_px = e.px
                if s.mid:
                    self._requote(e.coin, e.t)   # 新しい約定のたびに出し直す
            elif (filled or newly_cancelled) and s.mid:
                self._requote(e.coin, e.t)   # 約定・取り消し直後は即座に寄せる
        self._track_drawdown()

    def _risk_checks(self, coin: str, t: float):
        p, s = self.p, self.c[coin]
        eq = self.equity()
        if eq <= 0:
            self.halted, self.result.halted = True, "資産がゼロ以下（清算）"
            return
        if eq < self.start * (1 - p.max_drawdown_pct / 100):
            for k in self.c:
                self._flatten(k, t)
            self.halted, self.result.halted = True, f"最大ドローダウン{p.max_drawdown_pct}%に到達"
            return
        if s.pos:
            held_min = (t - s.t_open) / 60 if s.t_open is not None else 0
            unreal = s.pos * (s.mid - s.avg_px)
            if held_min > p.max_hold_min or unreal < -eq * p.stop_loss_equity_pct / 100:
                self._flatten(coin, t)

    def _track_drawdown(self):
        eq = self.equity()
        self.peak = max(self.peak, eq)
        dd = (1 - eq / self.peak) * 100 if self.peak > 0 else 0
        self.result.max_drawdown_pct = max(self.result.max_drawdown_pct, dd)

    def finish(self) -> Result:
        r = self.result
        r.final_equity = self.equity()
        r.coin_pnl = {k: s.pnl + (s.pos * (s.mid - s.avg_px) if s.pos else 0) for k, s in self.c.items()}
        r.max_abs_q = max(s.max_abs_q for s in self.c.values())
        return r


def t_due(s: CoinState, t: float, every: float) -> bool:
    return t - s.last_quote_t >= every


def run(events, p: Params, coins: list[str], equity: float, mode: str = "as") -> Result:
    desk = PaperDesk(p, coins, equity, mode)
    for e in events:
        desk.on_event(e)
    return desk.finish()


def compare_table(results: list) -> str:
    """複数の戦略の成績を横に並べる。"""
    ms = [r.metrics() for r in results]
    keys = list(ms[0])
    w = max(14, *(len(m[k]) + 2 for m in ms for k in keys))
    lines = ["指標".ljust(10) + "".join(r.name.rjust(w) for r in results)]
    for k in keys:
        lines.append(k.ljust(10) + "".join(m[k].rjust(w) for m in ms))
    return "\n".join(lines)


def fills_path(base: str, name: str) -> str:
    root, ext = os.path.splitext(base)
    return f"{root}_{'as' if name == 'A-S' else 'naive'}{ext or '.csv'}"


# ---------- 合成データ ----------
DEFAULT_COINS = {"BTC": 95000.0, "ETH": 3500.0, "SOL": 239.0, "HYPE": 42.0, "SUI": 4.2, "DOGE": 0.38}


def synthetic_events(coins: dict, hours: float, seed: int = 0, sigma: float = 8.0,
                     A: float = 2.4, kappa: float = 0.057, impact: float = 0.4,
                     toxic_per_hour: float = 2.0):
    """1秒刻みの合成市場。

    - 成行注文は片側あたり毎分A回、ミッドからの到達距離 ~ Exp(κ)（λ(d)=A·e^(−κd) と同じ形）
    - impact: 成行が到達距離の何割だけミッドを動かすか（情報を持つフロー＝逆選択）
    - toxic_per_hour: 一方向に売り/買いが偏り、価格が流れる局面の頻度
    """
    rng = random.Random(seed)
    state = {c: {"mid": px, "toxic_until": -1, "dir": 0} for c, px in coins.items()}
    events = []
    dt = 1.0
    for i in range(int(hours * 3600)):
        t = i * dt
        for c, st in state.items():
            if t >= st["toxic_until"] and rng.random() < toxic_per_hour / 3600:
                st["toxic_until"] = t + rng.uniform(120, 600)
                st["dir"] = rng.choice([-1, 1])
            toxic = t < st["toxic_until"]
            vol = sigma * (2.0 if toxic else 1.0)
            k_eff = kappa * sigma / vol                     # 荒れると成行が深く刺さる
            move_bp = rng.gauss(0, vol * math.sqrt(dt / 60))
            for side in ("B", "S"):
                rate = A
                if toxic:
                    sgn = 1 if side == "B" else -1
                    rate = A * (1 + 2.0 * sgn * st["dir"])
                    rate = max(rate, A * 0.2)
                n = _poisson(rng, rate * dt / 60)
                for _ in range(n):
                    d = rng.expovariate(k_eff)
                    sgn = 1 if side == "B" else -1
                    px = st["mid"] * (1 + sgn * d / 1e4)
                    events.append(Event(t + rng.random() * 0.5, c, "trade", px, side))
                    move_bp += sgn * impact * d
            st["mid"] *= math.exp(move_bp / 1e4)
            events.append(Event(t + dt, c, "mid", st["mid"]))
    events.sort(key=lambda e: e.t)
    return events


def _poisson(rng: random.Random, lam: float) -> int:
    L, k, p = math.exp(-lam), 0, 1.0
    while True:
        p *= rng.random()
        if p <= L:
            return k
        k += 1


# ---------- 実データ（recorder.py の出力） ----------
def load_csv(path: str):
    events = []
    with open(path) as f:
        for row in csv.DictReader(f):
            events.append(Event(float(row["t"]), row["coin"], row["kind"], float(row["px"]),
                                row.get("side", ""), float(row["sz"]) if row.get("sz") else math.inf))
    events.sort(key=lambda e: e.t)
    return events


def main():
    ap = argparse.ArgumentParser(description="Avellaneda-Stoikov マーケットメイクのペーパートレード")
    ap.add_argument("--csv", help="recorder.py で記録したCSV。省略時は合成データ")
    ap.add_argument("--hours", type=float, default=14.5)
    ap.add_argument("--equity", type=float, default=200.0)
    ap.add_argument("--leverage", type=float, default=Params.leverage)
    ap.add_argument("--max-gross", type=float, default=Params.max_gross_x,
                    help="全銘柄合計の建玉上限（資産の何倍か）")
    ap.add_argument("--impact", type=float, default=0.4, help="合成データの逆選択の強さ")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--calib", help="calibrate.py の出力（銘柄ごとのスプレッド）")
    ap.add_argument("--compare", action="store_true", help="素朴な戦略と並べて比較")
    ap.add_argument("--fills", help="約定記録のCSV（--compare時は _as / _naive が付く）")
    a = ap.parse_args()
    p = Params(leverage=a.leverage, max_gross_x=a.max_gross)
    if a.calib:
        load_calib(p, a.calib)
    if a.csv:
        events = load_csv(a.csv)
        coins = sorted({e.coin for e in events})
    else:
        events = synthetic_events(DEFAULT_COINS, a.hours, seed=a.seed, impact=a.impact)
        coins = list(DEFAULT_COINS)
    modes = ["as", "naive"] if a.compare else ["as"]
    results = [run(events, p, coins, a.equity, m) for m in modes]
    print(results[0].summary())
    if a.compare:
        print("\n=== 比較（同じデータ・同じ安全装置） ===")
        print(compare_table(results))
    if a.fills:
        for r in results:
            path = fills_path(a.fills, r.name) if a.compare else a.fills
            r.write_fills(path)
            print(f"約定記録: {path}（{len(r.fills)}件）")


if __name__ == "__main__":
    main()
