"""Hyperliquidにつなぐ実行部分。

  python live.py                   # ペーパートレード：本物の相場データで仮想売買（注文は出さない）
  python live.py --record data.csv # 同時にデータを記録（後で sim.py --csv で再検証できる）
  python live.py --live --testnet  # テストネットで実際に注文
  python live.py --live            # 本番（実際のお金）

本番・テストネットでは環境変数 HL_PRIVATE_KEY（APIウォレットの秘密鍵）と
HL_ACCOUNT_ADDRESS（メインのアカウントのアドレス）が必要。
専用サブアカウントで動かす場合は HL_SUBACCOUNT_ADDRESS も設定する（推奨）。
本番では --max-account（失ってもいい額、USD）が必須。口座の資金がこれを超えていると起動しない。
"""
import argparse
import csv
import json
import math
import os
import queue
import sys
import time
from dataclasses import dataclass

from config import LEVERAGE_HARD_CAP, Params, load_calib
from sim import Event, PaperDesk, compare_table, fills_path
from strategy import FlowToxicity, VolEstimator, apply_exposure_cap, lot_size, make_quote, quote_sizes

# 公開約定の side は成行（テイカー）側："B"=買い、"A"=売り。
# 実データで確認済み：B の約78%がミッドより上、A の約64%がミッドより下で約定（ずれはミッド更新の遅れ）。
TAKER_SIDE = {"B": "B", "A": "S"}
MIN_NOTIONAL = 10.0   # Hyperliquidの最小注文額（USD）


def round_px(px: float, sz_decimals: int, up: bool) -> float:
    """Hyperliquidの価格ルール：有効数字5桁以内、小数は (6 − szDecimals) 桁以内。
    買いは切り下げ、売りは切り上げ（ミッドから遠ざける方向）に丸める。"""
    if px <= 0:
        return 0.0
    exp = math.floor(math.log10(px))
    dec = min(6 - sz_decimals, max(0, 4 - exp))
    step = 10.0 ** -dec
    n = math.ceil(px / step - 1e-9) if up else math.floor(px / step + 1e-9)
    return round(n * step, dec)


def round_sz(sz: float, sz_decimals: int) -> float:
    step = 10.0 ** -sz_decimals
    return round(math.floor(sz / step + 1e-9) * step, sz_decimals)


@dataclass
class Resting:
    oid: int
    px: float
    sz: float


LIVE_FILL_FIELDS = ["time", "coin", "side", "px", "sz", "dir", "start_position", "closed_pnl",
                    "fee", "fee_token", "crossed", "oid", "tid", "hash"]


class FillLogger:
    """本番の自分の約定（userFills）をCSVに追記する。分析と税金の計算用。"""

    def __init__(self, path: str):
        self.path = path
        self.seen: set = set()
        new = not os.path.exists(path) or os.path.getsize(path) == 0
        self.f = open(path, "a", newline="")
        self.w = csv.writer(self.f)
        if new:
            self.w.writerow(LIVE_FILL_FIELDS)
            self.f.flush()

    def on_user_fills(self, msg):
        data = msg.get("data", {})
        if data.get("isSnapshot"):      # 接続時に送られてくる過去分は記録しない
            return
        for x in data.get("fills", []):
            if x.get("tid") in self.seen:
                continue
            self.seen.add(x.get("tid"))
            self.w.writerow([x.get("time"), x.get("coin"), "buy" if x.get("side") == "B" else "sell",
                             x.get("px"), x.get("sz"), x.get("dir"), x.get("startPosition"),
                             x.get("closedPnl"), x.get("fee"), x.get("feeToken"), x.get("crossed"),
                             x.get("oid"), x.get("tid"), x.get("hash")])
        self.f.flush()


class LiveDesk:
    """実際に注文を出すデスク。info / exchange は hyperliquid SDK のオブジェクト（テストでは偽物を注入）。"""

    def __init__(self, p: Params, coins, info, exchange, address: str, log=print,
                 state_path: str | None = None):
        self.p, self.coins, self.info, self.ex, self.addr, self.log = p, coins, info, exchange, address, log
        self.sz_dec = {u["name"]: u["szDecimals"] for u in info.meta()["universe"]}
        missing = [c for c in coins if c not in self.sz_dec]
        if missing:
            raise ValueError(f"Hyperliquidに存在しない銘柄: {missing}")
        self.vol = {c: VolEstimator(p.sigma_halflife_s, p.sigma_floor) for c in coins}
        self.tox = {c: FlowToxicity(p.imb_window, p.imb_cancel, p.imb_restore) for c in coins}
        self.t_open = {c: None for c in coins}
        self.start_equity = None
        self.halted = False
        self.last_ws = None   # 最後に相場データ（約定）が届いた時刻
        # 開始資産をファイルに残す：再起動しても最大ドローダウンを最初の資産から測るため
        self.state_path = state_path
        if state_path and os.path.exists(state_path):
            with open(state_path) as f:
                self.start_equity = json.load(f)["start_equity"]

    def setup(self):
        for c in self.coins:
            self.ex.update_leverage(int(math.ceil(self.p.leverage)), c, True)

    def on_trades(self, msg):
        self.last_ws = time.time()
        for tr in msg.get("data", []):
            if tr["coin"] in self.tox and tr["side"] in TAKER_SIDE:
                self.tox[tr["coin"]].add(TAKER_SIDE[tr["side"]], float(tr["sz"]) * float(tr["px"]))

    def _open_orders(self):
        out = {c: {"bid": [], "ask": []} for c in self.coins}
        for o in self.info.open_orders(self.addr):
            if o["coin"] in out:
                side = "bid" if o["side"] == "B" else "ask"
                out[o["coin"]][side].append(Resting(int(o["oid"]), float(o["limitPx"]), float(o["sz"])))
        return out

    def _halt(self, reason: str, opens):
        self.log(f"[停止] {reason}：全注文を取り消し、ポジションを決済します")
        cancels = [{"coin": c, "oid": r.oid} for c in opens for s in opens[c].values() for r in s]
        if cancels:
            self.ex.bulk_cancel(cancels)
        for c in self.coins:
            self.ex.market_close(c)
        self.halted = True

    def step(self, now: float):
        if self.halted:
            return
        p = self.p
        if self.last_ws is None:
            self.last_ws = now
        if now - self.last_ws > p.ws_stale_s:
            # 接続が切れたまま注文を出し続けない：注文を取り消して異常終了 → systemdが再起動してつなぎ直す
            self.log(f"[接続切れ] 相場データが{now - self.last_ws:.0f}秒届いていません。注文を取り消して終了します")
            opens = self._open_orders()
            cancels = [{"coin": c, "oid": r.oid} for c in opens for s in opens[c].values() for r in s]
            if cancels:
                self.ex.bulk_cancel(cancels)
            self.halted = True
            raise SystemExit(3)
        mids = self.info.all_mids()
        st = self.info.user_state(self.addr)
        equity = float(st["marginSummary"]["accountValue"])
        pos = {a["position"]["coin"]: a["position"] for a in st["assetPositions"]}
        opens = self._open_orders()
        if self.start_equity is None:
            self.start_equity = equity
            if self.state_path:
                with open(self.state_path, "w") as f:
                    json.dump({"start_equity": equity, "started_at": now}, f)
            if p.max_account_usd and equity > p.max_account_usd * 1.05:
                self.halted = True
                raise SystemExit(
                    f"口座の資金 ${equity:,.2f} が上限 ${p.max_account_usd:,.2f} を超えています。\n"
                    "ロスカット時は口座の資金全体が失われうるので、専用のサブアカウントに上限以下だけ入れて動かしてください。")
        # 注文サイズは上限額を基準にする（利益で資金が増えても建玉は上限額基準のまま）
        sizing_equity = min(equity, p.max_account_usd) if p.max_account_usd else equity
        if equity < self.start_equity * (1 - p.max_drawdown_pct / 100):
            return self._halt(f"資産 ${equity:.2f} が最大ドローダウン {p.max_drawdown_pct}% を超えた", opens)

        cancels, orders = [], []
        # 全銘柄合計の建玉枠：今の建玉を引き、新規注文を出すたびに減らしていく
        budget = p.max_gross_x * sizing_equity - sum(abs(float(pos[c]["szi"])) * float(mids[c])
                                              for c in self.coins if c in pos)
        for c in self.coins:
            mid = float(mids[c])
            sigma = self.vol[c].update(now, mid)
            szi = float(pos[c]["szi"]) if c in pos else 0.0
            if szi == 0:
                self.t_open[c] = None
            elif self.t_open[c] is None:
                self.t_open[c] = now

            # 安全装置：長く持ちすぎ・含み損が大きすぎ → 成行で決済
            if szi:
                unreal = float(pos[c].get("unrealizedPnl", 0))
                held = (now - self.t_open[c]) / 60
                if held > p.max_hold_min or unreal < -equity * p.stop_loss_equity_pct / 100:
                    self.log(f"[強制決済] {c} szi={szi} 保有{held:.1f}分 含み損益${unreal:.2f}")
                    cancels += [{"coin": c, "oid": r.oid} for s in opens[c].values() for r in s]
                    self.ex.market_close(c)
                    continue

            lot = lot_size(sizing_equity, mid, p.equity_frac, p.leverage)
            qt = make_quote(p, mid, szi / lot, sigma, self.tox[c], coin=c)
            bid_on, ask_on, used = apply_exposure_cap(szi, mid, lot, qt.bid_on, qt.ask_on, budget)
            budget -= used
            bsz, asz = quote_sizes(szi, lot)
            dec = self.sz_dec[c]
            want = {
                "bid": (round_px(qt.bid_px, dec, up=False), round_sz(bsz, dec)) if bid_on else None,
                "ask": (round_px(qt.ask_px, dec, up=True), round_sz(asz, dec)) if ask_on else None,
            }
            for side, w in want.items():
                if w and (w[1] <= 0 or w[0] * w[1] < MIN_NOTIONAL):
                    w = None
                have = opens[c][side]
                if have and w and len(have) == 1 and not self._changed(have[0], w):
                    continue
                cancels += [{"coin": c, "oid": r.oid} for r in have]
                if w:
                    orders.append({"coin": c, "is_buy": side == "bid", "sz": w[1], "limit_px": w[0],
                                   "order_type": {"limit": {"tif": "Alo"}}, "reduce_only": False})
            self.log(f"{c:5s} mid={mid:<10g} σ={sigma:5.2f} q={szi / lot:+.2f} r={qt.r_bp:+6.2f}bp "
                     f"δ={qt.delta_bp:5.2f}bp imb={self.tox[c].imbalance():.2f} "
                     f"bid={want['bid'][0] if want['bid'] else '取消'} ask={want['ask'][0] if want['ask'] else '取消'}")

        if cancels:
            self.ex.bulk_cancel(cancels)
        if orders:
            resp = self.ex.bulk_orders(orders)
            for o, s in zip(orders, _statuses(resp)):
                if "error" in s:
                    self.log(f"[注文エラー] {o['coin']} {'買' if o['is_buy'] else '売'} {o['limit_px']}: {s['error']}")
        self.log(f"資産 ${equity:,.2f}  (開始 ${self.start_equity:,.2f})")

    def _changed(self, have: Resting, want) -> bool:
        px_bp = abs(want[0] / have.px - 1) * 1e4
        return px_bp >= self.p.requote_threshold_bp or abs(want[1] / have.sz - 1) > 0.1


def _statuses(resp):
    try:
        return resp["response"]["data"]["statuses"]
    except (KeyError, TypeError):
        return []


def run_paper(p: Params, coins, equity: float, record: str | None, minutes: float | None,
              fills: str = "fills.csv"):
    from hyperliquid.info import Info
    from hyperliquid.utils import constants

    q: queue.Queue = queue.Queue()

    def connect():
        i = Info(constants.MAINNET_API_URL, skip_ws=False)
        i.subscribe({"type": "allMids"}, lambda m: q.put(("mids", m)))
        for c in coins:
            i.subscribe({"type": "trades", "coin": c}, lambda m: q.put(("trades", m)))
        return i

    info = connect()
    last_msg = time.time()
    reconnects = 0
    desks = [PaperDesk(p, coins, equity, "as"), PaperDesk(p, coins, equity, "naive")]
    writer = None
    if record:
        f = open(record, "w", newline="")
        writer = csv.writer(f)
        writer.writerow(["t", "coin", "kind", "px", "side", "sz"])
    t0 = time.time()
    last_report = t0
    print(f"ペーパートレード開始：{', '.join(coins)}  資産 ${equity}  (Ctrl+Cで終了)")
    try:
        while minutes is None or time.time() - t0 < minutes * 60:
            try:
                kind, m = q.get(timeout=1)
            except queue.Empty:
                if time.time() - last_msg > p.ws_stale_s:
                    reconnects += 1
                    print(f"[再接続] 相場データが{p.ws_stale_s:.0f}秒届かないので接続し直します（{reconnects}回目）")
                    try:
                        info.disconnect_websocket()
                    except Exception:
                        pass
                    try:
                        info = connect()
                    except Exception as ex:
                        print(f"[再接続失敗] {ex}")
                    last_msg = time.time()
                continue
            last_msg = time.time()
            events = []
            if kind == "mids":
                now = time.time()
                for c, px in m["data"]["mids"].items():
                    if c in coins:
                        events.append(Event(now, c, "mid", float(px)))
            else:
                now = time.time()   # ミッドと同じ時計（受信時刻）に揃える。取引所の時刻とはずれがある
                for tr in m["data"]:
                    if tr["side"] in TAKER_SIDE:
                        events.append(Event(now, tr["coin"], "trade", float(tr["px"]),
                                            TAKER_SIDE[tr["side"]], float(tr["sz"])))
            for e in events:
                for d in desks:
                    d.on_event(e)
                if writer:
                    writer.writerow([e.t, e.coin, e.kind, e.px, e.side, "" if math.isinf(e.sz) else e.sz])
            if time.time() - last_report > 60:
                last_report = time.time()
                _report(desks, fills, f"{(last_report - t0) / 60:.0f}分経過")
    except KeyboardInterrupt:
        pass
    finally:
        info.disconnect_websocket()
        if writer:
            f.close()
    _report(desks, fills, "最終結果")


def _report(desks, fills: str, title: str):
    """成績を表示し、約定記録を保存する（途中で止まっても記録が残るよう毎回上書き）。"""
    results = [d.finish() for d in desks]
    print(f"\n=== {title} ===\n{results[0].summary()}\n\n{compare_table(results)}")
    for r in results:
        r.write_fills(fills_path(fills, r.name))


def run_live(p: Params, coins, testnet: bool, interval: float, fills_log: str = "live_fills.csv",
             state_path: str = "live_state.json"):
    import eth_account
    from hyperliquid.exchange import Exchange
    from hyperliquid.info import Info
    from hyperliquid.utils import constants

    key, addr = os.environ.get("HL_PRIVATE_KEY"), os.environ.get("HL_ACCOUNT_ADDRESS")
    sub_addr = os.environ.get("HL_SUBACCOUNT_ADDRESS")   # 専用サブアカウントで動かす場合
    if not key or not addr:
        sys.exit("環境変数 HL_PRIVATE_KEY と HL_ACCOUNT_ADDRESS を設定してください")
    url = constants.TESTNET_API_URL if testnet else constants.MAINNET_API_URL
    wallet = eth_account.Account.from_key(key)
    info = Info(url, skip_ws=False)
    if sub_addr:
        ex = Exchange(wallet, url, vault_address=sub_addr)
        trade_addr = sub_addr
    else:
        ex = Exchange(wallet, url, account_address=addr)
        trade_addr = addr
    desk = LiveDesk(p, coins, info, ex, trade_addr, state_path=state_path)
    if desk.start_equity:
        print(f"前回の開始資産 ${desk.start_equity:,.2f} を引き継ぎます（リセットするには {state_path} を削除）")
    for c in coins:
        info.subscribe({"type": "trades", "coin": c}, desk.on_trades)
    logger = FillLogger(fills_log)
    info.subscribe({"type": "userFills", "user": trade_addr}, logger.on_user_fills)
    desk.setup()
    print(f"{'テストネット' if testnet else '【本番】'}で稼働開始：{', '.join(coins)}  "
          f"レバレッジ{p.leverage}倍  合計建玉{p.max_gross_x}倍  資金上限${p.max_account_usd:,.0f}"
          f"{'  サブアカウント' if sub_addr else ''}")
    try:
        while not desk.halted:
            desk.step(time.time())
            time.sleep(interval)
    except KeyboardInterrupt:
        print("終了します：注文を取り消し、ポジションを決済します")
        desk._halt("手動停止", desk._open_orders())
    finally:
        info.disconnect_websocket()


def main():
    ap = argparse.ArgumentParser(description="Hyperliquid マーケットメイク・デスク")
    ap.add_argument("--coins", default="BTC,ETH,SOL,HYPE,SUI,DOGE")
    ap.add_argument("--leverage", type=float, default=Params.leverage)
    ap.add_argument("--max-gross", type=float, default=Params.max_gross_x,
                    help="全銘柄合計の建玉上限（資産の何倍か）")
    ap.add_argument("--max-account", type=float, default=0.0,
                    help="口座資金の上限（USD、失ってもいい額）。本番では必須")
    ap.add_argument("--calib", help="calibrate.py の出力（銘柄ごとのスプレッド）")
    ap.add_argument("--live", action="store_true", help="実際に注文を出す")
    ap.add_argument("--testnet", action="store_true")
    ap.add_argument("--interval", type=float, default=Params.requote_s)
    ap.add_argument("--equity", type=float, default=200.0, help="ペーパートレードの初期資産")
    ap.add_argument("--record", help="ペーパートレード中のデータをCSVに保存")
    ap.add_argument("--minutes", type=float, help="ペーパートレードの実行時間")
    ap.add_argument("--live-fills", default="live_fills.csv", help="本番の約定記録（追記）")
    ap.add_argument("--fills", default="fills.csv",
                    help="ペーパートレードの約定記録（fills_as.csv / fills_naive.csv に保存）")
    a = ap.parse_args()
    if a.leverage > LEVERAGE_HARD_CAP or a.max_gross > LEVERAGE_HARD_CAP:
        sys.exit(f"レバレッジ・合計建玉は {LEVERAGE_HARD_CAP} 倍までです")
    if a.live and not a.testnet and a.max_account <= 0:
        sys.exit("本番では --max-account（失ってもいい額、USD）を指定してください")
    p = Params(leverage=a.leverage, max_gross_x=a.max_gross, max_account_usd=a.max_account,
               requote_s=a.interval)
    if a.calib:
        load_calib(p, a.calib)
    coins = [c.strip() for c in a.coins.split(",") if c.strip()]
    if a.live:
        if not a.testnet and os.environ.get("HL_CONFIRM_LIVE") != "yes":
            ans = input(f"本番で実際のお金を使います（レバレッジ{p.leverage}倍）。続けるなら yes と入力: ")
            if ans.strip() != "yes":
                sys.exit("中止しました")
        run_live(p, coins, a.testnet, a.interval, a.live_fills)
    else:
        run_paper(p, coins, a.equity, a.record, a.minutes, a.fills)


if __name__ == "__main__":
    main()
