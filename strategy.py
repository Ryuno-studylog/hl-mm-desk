"""戦略の中核。取引所に依存しない純粋なロジックだけを置く。"""
import math
from collections import deque
from dataclasses import dataclass

from config import Params


def reservation_offset_bp(q: float, gamma: float, sigma: float, tau: float) -> float:
    """r − s（bp）。r = s − q·γ·σ²·(T − t)"""
    return -q * gamma * sigma ** 2 * tau


def optimal_spread_bp(gamma: float, sigma: float, tau: float, kappa: float) -> float:
    """δ = γ·σ²·(T − t) + (2/γ)·ln(1 + γ/κ)"""
    return gamma * sigma ** 2 * tau + (2.0 / gamma) * math.log(1.0 + gamma / kappa)


def fill_intensity(d_bp: float, A: float, kappa: float) -> float:
    """λ(d) = A·e^(−κ·d)（回/分）"""
    return A * math.exp(-kappa * d_bp)


def lot_size(equity: float, mid: float, frac: float, leverage: float) -> float:
    """サイズ = 資産 × frac × leverage ÷ ミッド（コイン数）"""
    return equity * frac * leverage / mid


class VolEstimator:
    """ミッドの対数リターンから σ（bp/√min）をEWMAで推定する。"""

    def __init__(self, halflife_s: float, floor: float, init: float | None = None):
        self.halflife_s = halflife_s
        self.floor = floor
        self.var_per_min = (init or floor) ** 2
        self.last_px: float | None = None
        self.last_t: float | None = None

    def update(self, t: float, px: float) -> float:
        if self.last_px is not None and t > self.last_t:
            dt = t - self.last_t
            r_bp = math.log(px / self.last_px) * 1e4
            sample = r_bp ** 2 * 60.0 / dt
            alpha = 1.0 - math.exp(-dt * math.log(2) / self.halflife_s)
            self.var_per_min += alpha * (sample - self.var_per_min)
        self.last_px, self.last_t = px, t
        return self.sigma

    @property
    def sigma(self) -> float:
        return max(self.floor, math.sqrt(self.var_per_min))


class FlowToxicity:
    """直近N件の約定の売り買い不均衡。閾値を超えたら叩かれている側を止める（ヒステリシス付き）。"""

    def __init__(self, window: int, cancel: float, restore: float):
        self.trades: deque = deque(maxlen=window)
        self.cancel, self.restore = cancel, restore
        self.cancel_bid = False
        self.cancel_ask = False

    def add(self, side: str, size: float) -> bool:
        """side: 'B'=買い手が成行、'S'=売り手が成行。新たに気配を取り消したらTrueを返す。"""
        self.trades.append((side, size))
        return self._update()

    def volumes(self) -> tuple[float, float]:
        b = sum(s for side, s in self.trades if side == "B")
        sl = sum(s for side, s in self.trades if side == "S")
        return b, sl

    def imbalance(self) -> float:
        b, s = self.volumes()
        return abs(b - s) / (b + s) if b + s > 0 else 0.0

    def _update(self) -> bool:
        b, s = self.volumes()
        imb = self.imbalance()
        was = (self.cancel_bid, self.cancel_ask)
        if imb > self.cancel:
            # 売りが優勢なら買い気配が叩かれる → 買いを止める
            self.cancel_bid, self.cancel_ask = (s > b), (b > s)
        elif imb < self.restore:
            self.cancel_bid = self.cancel_ask = False
        return (self.cancel_bid and not was[0]) or (self.cancel_ask and not was[1])


@dataclass
class Quote:
    mid: float
    r_bp: float        # 予約価格のミッドからの距離
    delta_bp: float    # スプレッド全幅
    bid_bp: float      # 買い気配のミッドからの距離（負）
    ask_bp: float      # 売り気配のミッドからの距離（正）
    bid_on: bool
    ask_on: bool

    @property
    def bid_px(self) -> float:
        return self.mid * (1 + self.bid_bp / 1e4)

    @property
    def ask_px(self) -> float:
        return self.mid * (1 + self.ask_bp / 1e4)


def make_quote(p: Params, mid: float, q_lots: float, sigma: float,
               tox: FlowToxicity | None = None, coin: str | None = None) -> Quote:
    """気配を出す前の問い：在庫はどれだけか（q）、相場はさらに押し付けてくるか（tox）。"""
    kappa = p.kappa_for(coin) if coin else p.kappa
    r = reservation_offset_bp(q_lots, p.gamma, sigma, p.horizon_min)
    delta = optimal_spread_bp(p.gamma, sigma, p.horizon_min, kappa)
    if coin:
        delta = max(delta, 2 * p.min_half_for(coin))
    bid_bp = min(r - delta / 2, -p.min_edge_bp)
    ask_bp = max(r + delta / 2, p.min_edge_bp)
    eps = 1e-9
    bid_on = q_lots + 1 <= p.max_lots + eps
    ask_on = q_lots - 1 >= -p.max_lots - eps
    if tox is not None:
        bid_on = bid_on and not tox.cancel_bid
        ask_on = ask_on and not tox.cancel_ask
    return Quote(mid, r, delta, bid_bp, ask_bp, bid_on, ask_on)


def apply_exposure_cap(pos: float, mid: float, lot: float, bid_on: bool, ask_on: bool,
                       budget: float) -> tuple[bool, bool, float]:
    """全銘柄合計の建玉上限。在庫を増やす側の注文は、残りの枠（budget, USD）に収まる時だけ出す。
    戻り値：(買いを出すか, 売りを出すか, この銘柄で使った枠)。
    在庫ゼロの時は両側とも「増やす側」だが、同時に両方約定しても在庫は相殺されるので1ロット分だけ数える。"""
    need = lot * mid
    if need > budget + 1e-9:
        if pos >= 0:
            bid_on = False
        if pos <= 0:
            ask_on = False
    opening = (bid_on and pos >= 0) or (ask_on and pos <= 0)
    return bid_on, ask_on, (need if opening else 0.0)


def quote_sizes(pos: float, lot: float) -> tuple[float, float]:
    """(買いサイズ, 売りサイズ)。在庫を減らす側は端数を残さないよう残り全量に合わせる。"""
    bid_sz = ask_sz = lot
    if pos > 0 and pos < 1.5 * lot:
        ask_sz = pos
    elif pos < 0 and -pos < 1.5 * lot:
        bid_sz = -pos
    return bid_sz, ask_sz
