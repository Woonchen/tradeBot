"""用同一份策略程式回測。

- 第 i 根收盤時策略判斷改變 → 第 i+1 根「開盤價」成交（避免用收盤價成交的偷看）
- 每次成交扣 taker 手續費；不模擬滑價和強平
- 合約有提供 funding（Binance 的歷史資金費率）時，照實際持倉扣收資金費：每次結算時
  部位價值 × 當次費率，費率為正時多單付、空單收（負的反過來）。結算先於下單：剛好在結算時刻
  開倉不用付、剛好在結算時刻平倉要付。結算時間是 K 棒開盤就用開盤價，落在 K 棒中間（例如日 K）
  用收盤價近似
- 停損停利跟機器人一樣以開倉價的百分比算出觸發價，用每根 K 棒的最高／最低價判斷：
  觸及就以觸發價出場（開盤就跳空越過時以開盤價）；同一根同時碰到兩邊時當作先停損（保守估計）。
  停損停利出場後，策略判斷沒變就不會再進場，要等判斷改變（跟實際執行一樣）
  實際交易時合約用標記價格觸發，這裡用成交價的 K 棒近似
- 下單大小規則跟機器人一樣：固定保證金或可用資金 %，合約乘上槓桿
- 加碼（pyramid_atr > 0）：持倉中第 i 根收盤價比最後一次成交價往有利方向多走 pyramid_atr 個 ATR(14)，
  且判斷沒變，就在第 i+1 根開盤加一份（= 首筆金額 × pyramid_frac），最多 pyramid_max 次；
  平均成本重算，停損停利以平均成本重新計算；出場時全部一起平倉。每筆交易的 fills 記錄每一次成交
- 波動目標（size_mode="vol"，size_value = 目標年化波動 %）：部位價值 = 權益 × 權重（見 engine/sizing.py 的 vol_weight，
  n_coins = 策略的幣數）。持倉中每根開盤用前一根收盤的權重重算，目標數量跟目前差超過 VOL_BAND 就加碼／減碼
  （減碼的損益先入帳，算在這筆交易裡）
- 總經避開（macro_blackout=True，見 engine/macro.py）：CPI／非農公布前 30 分鐘平倉、公布後 1 小時內不進場不加碼，
  窗口裡出現的進場訊號直接略過（跟即時執行一樣）
- warmup > 0 時，前 warmup 根只用來計算指標，不交易也不計入結果；回測起點就像那一刻啟用策略：
  當下的判斷只記下來，要等判斷「改變」才進場（跟實際啟用一樣，不會一開始就追進既有的部位）；
  follow_initial=True 時（對應策略的「啟用時立即依目前判斷進場」）起點就照當下判斷進場
"""

from dataclasses import dataclass, field

from ..engine.macro import apply_blackout, blackout_event
from ..engine.sizing import VOL_BAND, protection_prices, vol_weights
from .indicators import atr
from .base import Candle, Strategy, for_market


@dataclass
class BacktestResult:
    trades: list[dict] = field(default_factory=list)
    equity: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=dict)


def run_backtest(
    strategy: Strategy,
    candles: list[Candle],
    *,
    market: str,
    size_mode: str = "fixed",
    size_value: float = 100,
    leverage: int = 1,
    fee_rate: float | None = None,
    start_equity: float = 10_000,
    warmup: int = 0,
    stop_loss_pct: float = 0,
    take_profit_pct: float = 0,
    follow_initial: bool = False,
    funding: list[tuple[int, float]] | None = None,
    pyramid_atr: float = 0,
    pyramid_max: int = 0,
    pyramid_frac: float = 0.5,
    n_coins: int = 1,
    macro_blackout: bool = False,
) -> BacktestResult:
    """funding：[(結算時間秒, 每 8 小時費率 %)]，依時間排序；只用在合約。"""
    if fee_rate is None:
        fee_rate = 0.001 if market == "spot" else 0.0004
    lev = max(leverage, 1) if market == "futures" else 1
    targets = [for_market(t, market) for t in strategy.targets(candles)]
    sec0 = candles[1].time - candles[0].time if len(candles) > 1 else 0
    if macro_blackout and sec0:
        targets = apply_blackout(targets, [c.time for c in candles], sec0)
    atrs = atr([c.high for c in candles], [c.low for c in candles], [c.close for c in candles], 14) if pyramid_atr > 0 else []
    vol = size_mode == "vol"
    weights = vol_weights([c.close for c in candles], sec0, size_value, n_coins) if vol else []
    if warmup > 0:
        warmup = min(warmup, len(candles) - 1)
        observed = "flat" if follow_initial else targets[warmup - 1]  # 啟用那一刻的判斷
        window, changed = [], False
        for t in targets[warmup:]:
            changed = changed or t != observed
            window.append(t if changed else "flat")
        candles, targets, atrs, weights = candles[warmup:], window, atrs[warmup:], weights[warmup:]

    cash = start_equity  # 已實現的資金（含手續費）
    side: str = "flat"
    qty = entry = 0.0
    entry_time = 0
    entry_fee = 0.0
    stop = tp = None
    blocked = None  # 被停損停利出場時的策略判斷；判斷沒變之前不再進場
    trade_funding = 0.0  # 這筆交易付掉的資金費（收到為負）
    fills: list[dict] = []  # 這筆交易的每一次成交（首筆 + 加碼）
    used_margin = 0.0
    pending_add = False
    total_funding = 0.0
    partial_pnl = partial_fee = 0.0  # 波動目標減碼時先入帳的損益、手續費（算進這筆交易）
    rates = funding if market == "futures" and funding else []
    fi = 0  # 下一個還沒處理的結算
    while fi < len(rates) and candles and rates[fi][0] < candles[0].time:
        fi += 1
    sec = candles[1].time - candles[0].time if len(candles) > 1 else 0
    res = BacktestResult()

    def settle(until: int, price: float, inclusive: bool):
        """處理時間 <= until（或 < until）的結算；持倉中就付／收資金費。"""
        nonlocal fi, cash, trade_funding, total_funding
        while fi < len(rates) and (rates[fi][0] <= until if inclusive else rates[fi][0] < until):
            if side != "flat":
                paid = qty * price * rates[fi][1] / 100 * (1 if side == "long" else -1)
                cash -= paid
                trade_funding += paid
                total_funding += paid
                for f in fills:  # 分攤到每一次成交（組合回測要按每份的大小重算）
                    f["funding"] += paid * f["qty"] / qty
            fi += 1

    def close_at(price: float, t: int, reason: str):
        nonlocal cash, side, qty, entry, trade_funding, fills, used_margin, pending_add, partial_pnl, partial_fee
        d = 1 if side == "long" else -1
        pnl = (price - entry) * qty * d
        fee = price * qty * fee_rate
        cash += pnl - fee
        res.trades.append({
            "side": side, "entry_time": entry_time, "exit_time": t, "entry": entry, "exit": price, "qty": qty,
            "pnl": pnl + partial_pnl, "fees": entry_fee + fee + partial_fee, "funding": trade_funding,
            "net": pnl + partial_pnl - entry_fee - fee - partial_fee - trade_funding, "exit_reason": reason,
            "adds": len(fills) - 1, "exit_fee": fee + partial_fee, "fills": fills,
        })
        side, qty, entry, trade_funding, fills, used_margin, pending_add = "flat", 0.0, 0.0, 0.0, [], 0.0, False
        partial_pnl = partial_fee = 0.0

    for i, c in enumerate(candles):
        settle(c.time, c.open, inclusive=True)  # 開盤那一刻的結算先於這根開盤的下單
        want = targets[i - 1] if i > 0 else side  # 前一根收盤的判斷，在這一根開盤執行
        if blocked is not None and want != blocked:
            blocked = None
        if blocked is not None:
            want = side  # 停損停利後判斷還沒變：維持空手
        if want != side:
            if side != "flat":
                close_at(c.open, c.time, "signal")
            if want != "flat":
                # 單一策略的回測開倉時一定空手，權益就等於現金，所以 percent 和 equity 算法相同
                if vol:  # 部位價值 = 權益 × 前一根收盤的權重
                    w = weights[i - 1] if i > 0 else None
                    margin = cash * w / lev if w else 0.0
                else:
                    margin = size_value if size_mode == "fixed" else cash * size_value / 100
                margin = min(margin, cash)
                if margin > 0:
                    side, qty, entry, entry_time = want, margin * lev / c.open, c.open, c.time
                    entry_fee = entry * qty * fee_rate
                    cash -= entry_fee
                    used_margin = margin
                    fills = [{"time": c.time, "price": c.open, "qty": qty, "fee": entry_fee, "funding": 0.0}]
                    stop, tp = protection_prices(side, entry, stop_loss_pct, take_profit_pct)
        elif vol and side != "flat" and i > 0 and weights[i - 1]:
            # 波動目標：依前一根收盤的權重重算目標數量，差超過 VOL_BAND 才調整
            d = 1 if side == "long" else -1
            eq_now = cash + (c.open - entry) * qty * d
            want_qty = eq_now * weights[i - 1] / c.open
            if qty > 0 and abs(want_qty / qty - 1) > VOL_BAND:
                if want_qty > qty:
                    add_qty = min(want_qty - qty, max(0.0, eq_now - used_margin) * lev / c.open)
                    if add_qty > 0:
                        fee = c.open * add_qty * fee_rate
                        cash -= fee
                        entry_fee += fee
                        entry = (entry * qty + c.open * add_qty) / (qty + add_qty)
                        qty += add_qty
                        used_margin += add_qty * c.open / lev
                        fills.append({"time": c.time, "price": c.open, "qty": add_qty, "fee": fee, "funding": 0.0})
                else:
                    cut = qty - want_qty
                    realized = (c.open - entry) * cut * d
                    fee = c.open * cut * fee_rate
                    cash += realized - fee
                    partial_pnl += realized
                    partial_fee += fee
                    used_margin *= want_qty / qty
                    qty = want_qty
                stop, tp = protection_prices(side, entry, stop_loss_pct, take_profit_pct)
        elif pending_add and side != "flat":
            # 加碼：首筆的規則 × pyramid_frac，以當下權益（含未實現損益，跟實際一樣）計算，可用資金為上限
            eq_now = cash + (c.open - entry) * qty * (1 if side == "long" else -1)
            free = eq_now - used_margin
            base = {"fixed": None, "equity": eq_now}.get(size_mode, free)
            margin = (size_value if base is None else base * size_value / 100) * pyramid_frac
            margin = min(margin, max(0.0, free))
            if margin > 0:
                add_qty = margin * lev / c.open
                fee = c.open * add_qty * fee_rate
                cash -= fee
                entry_fee += fee
                entry = (entry * qty + c.open * add_qty) / (qty + add_qty)
                qty += add_qty
                used_margin += margin
                fills.append({"time": c.time, "price": c.open, "qty": add_qty, "fee": fee, "funding": 0.0})
                stop, tp = protection_prices(side, entry, stop_loss_pct, take_profit_pct)
        pending_add = False
        if side != "flat" and (stop or tp):
            long = side == "long"
            worst, best = (c.low, c.high) if long else (c.high, c.low)
            if stop and (worst <= stop if long else worst >= stop):
                # 開盤就已經越過觸發價（跳空）時，只能用開盤價出場
                held, reason = side, "stop"
                close_at(min(c.open, stop) if long else max(c.open, stop), c.time, reason)
                blocked = held
            elif tp and (best >= tp if long else best <= tp):
                held, reason = side, "take_profit"
                close_at(max(c.open, tp) if long else min(c.open, tp), c.time, reason)
                blocked = held
        settle(c.time + sec, c.close, inclusive=False)  # K 棒中間的結算（下一根開盤那次留給下一根）
        unreal = (c.close - entry) * qty * (1 if side == "long" else -1) if side != "flat" else 0.0
        res.equity.append({"time": c.time, "value": cash + unreal})
        if (pyramid_atr > 0 and side != "flat" and len(fills) - 1 < pyramid_max and targets[i] == side
                and atrs[i] is not None):
            d = 1 if side == "long" else -1
            pending_add = d * (c.close - fills[-1]["price"]) >= pyramid_atr * atrs[i]
            if pending_add and macro_blackout and blackout_event(c.time + sec):  # 加碼在下一根開盤執行
                pending_add = False

    if side != "flat":  # 最後一根收盤時強制平倉，方便統計
        close_at(candles[-1].close, candles[-1].time, "end")
        res.equity[-1]["value"] = cash

    final = res.equity[-1]["value"] if res.equity else start_equity
    peak, mdd = float("-inf"), 0.0
    for p in res.equity:
        peak = max(peak, p["value"])
        mdd = max(mdd, (peak - p["value"]) / peak if peak > 0 else 0)
    wins = [t for t in res.trades if t["net"] > 0]
    gross_win = sum(t["net"] for t in wins)
    gross_loss = -sum(t["net"] for t in res.trades if t["net"] <= 0)
    res.stats = {
        "start_equity": start_equity,
        "final_equity": final,
        "total_return": final / start_equity - 1,
        "max_drawdown": mdd,
        "trades": len(res.trades),
        "win_rate": len(wins) / len(res.trades) if res.trades else None,
        "profit_factor": gross_win / gross_loss if gross_loss > 0 else None,
        "fees": sum(t["fees"] for t in res.trades),
        "funding": total_funding,  # 正 = 付出、負 = 收到；沒有提供資金費率時是 0
        "funding_included": bool(rates),
        "buy_hold_return": candles[-1].close / candles[0].open - 1 if candles else 0,
        "bars": len(candles),
        "from": candles[0].time if candles else None,
        "to": candles[-1].time if candles else None,
    }
    return res
