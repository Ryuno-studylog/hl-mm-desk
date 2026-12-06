"""デスクのパラメータ。デフォルト値は元投稿の数値を使い、レバレッジだけ安全側に下げている。"""
from dataclasses import dataclass, field


LEVERAGE_HARD_CAP = 3.0         # コードで許すレバレッジ・合計建玉の上限


@dataclass
class Params:
    # --- Avellaneda-Stoikov（単位は bp と分） ---
    gamma: float = 0.02          # リスク回避度 (1/bp)
    kappa: float = 0.057         # 板の厚み (1/bp)。λ(d) = A·e^(−κd)
    horizon_min: float = 3.0     # T − t（分）
    A_per_min: float = 2.4       # 距離0での約定強度（回/分）

    # --- 有害フローの検知 ---
    imb_window: int = 20         # 直近N件の約定で判定
    imb_cancel: float = 0.70     # この値を超えたら叩かれている側の気配を取り消す
    imb_restore: float = 0.60    # この値を下回ったら気配を戻す

    # --- サイズとリスク ---
    equity_frac: float = 0.20    # 1ロット = 資産 × equity_frac × leverage ÷ ミッド
    leverage: float = 1.0        # レバレッジなし（元投稿は50倍）
    max_gross_x: float = 1.0     # 全銘柄合計の建玉（＋約定しうる新規注文）は資産のこの倍数まで
    max_account_usd: float = 0.0 # 口座資金の上限（失ってもいい額）。0=未設定。本番では必須
    max_lots: float = 4.0        # |q| の上限（ロット数）
    min_edge_bp: float = 0.5     # ミッドから最低この距離は離す（post-onlyの安全幅）

    # --- 銘柄ごとの調整（calibrate.py が作る calib.json で上書き） ---
    coin_kappa: dict = field(default_factory=dict)     # 銘柄ごとの κ
    coin_min_half: dict = field(default_factory=dict)  # 銘柄ごとの片側スプレッドの最小値 (bp)

    def kappa_for(self, coin: str) -> float:
        return self.coin_kappa.get(coin, self.kappa)

    def min_half_for(self, coin: str) -> float:
        return self.coin_min_half.get(coin, 0.0)

    # --- ボラティリティ推定 ---
    sigma_floor: float = 2.0     # σの下限 (bp/√min)
    sigma_halflife_s: float = 120.0

    # --- 手数料（Hyperliquidの基本ティア） ---
    maker_fee_bp: float = 1.5
    taker_fee_bp: float = 4.5
    taker_slip_bp: float = 2.0   # 強制決済時の想定スリッページ

    # --- 安全装置 ---
    max_hold_min: float = 30.0          # これより長く在庫を持ったら成行で決済
    stop_loss_equity_pct: float = 5.0   # 1銘柄の含み損が資産のこの%を超えたら決済
    max_drawdown_pct: float = 20.0      # 開始資産からこの%減ったら全停止

    # --- 気配の更新 ---
    requote_s: float = 5.0
    ws_stale_s: float = 60.0            # 相場データがこの秒数届かなければ接続切れとみなす
    requote_threshold_bp: float = 1.0   # 気配の変化がこれ未満なら出し直さない（レート制限対策）

    # --- 比較用の素朴な戦略（Jane Street大会の51行版相当） ---
    # 直近の約定価格を適正価格とみなし、固定幅で上下に置くだけ。在庫・ボラ・フローは見ない
    naive_half_spread_bp: float = 15.0


def load_calib(p: Params, path: str) -> Params:
    """calibrate.py が出力した calib.json を Params に反映する。"""
    import json
    with open(path) as f:
        c = json.load(f)
    p.coin_kappa.update({k: v["kappa"] for k, v in c["coins"].items()})
    p.coin_min_half.update({k: v["min_half_bp"] for k, v in c["coins"].items()})
    return p
