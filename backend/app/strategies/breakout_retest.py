from .base import Candle, Param, Strategy, Target, plot, register
from .indicators import atr, sma


@register
class BreakoutRetest(Strategy):
    key = "breakout_retest"
    label = "突破後第一次回測（只做多）"
    description = (
        "收盤突破前 N 根的最高價、而且帶量時記下突破價；之後幾根內價格第一次回到突破價附近、收盤又守在突破價之上就做多。"
        "持有固定根數，或從持倉期間最高收盤回落幾倍 ATR 就出場（先到先出）；停損用下單規則的停損 %。"
        "研究（4h、9 個主流幣、突破 120 根、量 1.5 倍、24 根內回測、持有 30 根、追蹤 4 倍 ATR、停損 8%）："
        "2024-07 之後 3 倍槓桿年化約 +48%、最大回撤約 52%，比突破策略原版回撤大。"
    )
    params = [
        Param("lookback", "突破前幾根的最高價", "int", 120, min=5, max=1000,
              help="收盤 > 前 N 根（不含這根）的最高價才算突破；4h 的 120 根 = 20 天"),
        Param("vol_mult", "突破時成交量至少幾倍平均", "float", 1.5, min=0, max=20, step=0.1,
              help="突破那根的成交量 > 這個倍數 × 前 20 根（不含這根）的平均量；0 = 不看量"),
        Param("window", "突破後幾根內等回測", "int", 24, min=1, max=500),
        Param("tolerance_pct", "回測容許高於突破價幾 %", "float", 1.0, min=0, max=10, step=0.1,
              help="這根最低價 ≤ 突破價 × (1 + 這個 %) 就算碰到；收盤還要在突破價之上"),
        Param("fail_pct", "跌破突破價幾 % 就放棄", "float", 2.0, min=0, max=50, step=0.5,
              help="等回測期間收盤 < 突破價 × (1 − 這個 %) 就當突破失敗，不再等"),
        Param("hold_bars", "持有幾根後出場", "int", 30, min=0, max=1000,
              help="進場後第幾根收盤時出場；持有中又出現回測訊號會重新計時；0 = 不用時間出場"),
        Param("trail_atr", "追蹤停損（幾倍 ATR）", "float", 4.0, min=0, max=50, step=0.5,
              help="收盤價比持倉期間最高收盤低這麼多倍 ATR14 就出場；0 = 不用"),
    ]

    def validate(self):
        if not self.p["hold_bars"] and not self.p["trail_atr"]:
            raise ValueError("至少要設定一種出場方式：持有根數或追蹤停損")

    @property
    def warmup(self) -> int:
        return max(300, self.p["lookback"] + self.p["window"] + 100)

    def _run(self, candles: list[Candle]):
        """逐根跑：突破 → 等回測 → 進場 → 出場。回傳每根的部位、序列、最後的狀態（給 explain）。"""
        p = self.p
        n = len(candles)
        highs = [c.high for c in candles]
        closes = [c.close for c in candles]
        a = atr(highs, [c.low for c in candles], closes, 14)
        vma = sma([c.volume for c in candles], 20)
        tol, fail = p["tolerance_pct"] / 100, p["fail_pct"] / 100
        out: list[Target] = []
        level, left = None, 0  # 等回測中的突破價、剩幾根
        inpos, since, peak = False, 0, 0.0
        prior_high: list[float | None] = []
        for i, c in enumerate(candles):
            hh = max(highs[i - p["lookback"]:i]) if i >= p["lookback"] else None
            prior_high.append(hh)
            signal = False
            if left > 0:
                left -= 1
                if c.low <= level * (1 + tol) and c.close > level:
                    signal, left = True, 0
                elif c.close < level * (1 - fail):
                    left = 0
            pv = vma[i - 1] if i > 0 else None
            if hh is not None and c.close > hh and (not p["vol_mult"] or (pv is not None and c.volume > p["vol_mult"] * pv)):
                level, left = hh, p["window"]
            if inpos:
                peak = max(peak, c.close)
                if signal:
                    since = i  # 持有中又出現回測：重新計時
                else:
                    timed = p["hold_bars"] and i - since >= p["hold_bars"]
                    trailed = p["trail_atr"] and a[i] is not None and c.close < peak - p["trail_atr"] * a[i]
                    if timed or trailed:
                        inpos = False
            elif signal:
                inpos, since, peak = True, i, c.close
            out.append("long" if inpos else "flat")
        return out, {"atr": a, "prior_high": prior_high}, (inpos, since, peak, level, left)

    def targets(self, candles: list[Candle]) -> list[Target]:
        return self._run(candles)[0]

    def plots(self, candles: list[Candle]) -> list[dict]:
        _, x, _ = self._run(candles)
        return [plot(f"前 {self.p['lookback']} 根最高", x["prior_high"]), plot("ATR14", x["atr"], "sub", "ATR")]

    def explain(self, candles: list[Candle]) -> dict:
        if not candles:
            return {"bar_time": None, "groups": {}}
        p = self.p
        _, x, (inpos, since, peak, level, left) = self._run(candles)
        i = len(candles) - 1
        c = candles[i]
        row = lambda left_, lv, cmp, right, rv, ok, price=True: {  # noqa: E731
            "left": left_, "cmp": cmp, "right": right, "left_value": lv, "right_value": rv, "ok": ok, "price_scale": price}
        hh = x["prior_high"][i]
        if left > 0 and level is not None:
            entry = [row("最低", c.low, "<=", f"突破價 × (1 + {p['tolerance_pct']:g}%)（還等 {left} 根）",
                         level * (1 + p["tolerance_pct"] / 100), c.low <= level * (1 + p["tolerance_pct"] / 100)),
                     row("收盤", c.close, ">", "突破價", level, c.close > level)]
        else:
            entry = [row("收盤", c.close, ">", f"前 {p['lookback']} 根最高（先等突破）", hh, hh is not None and c.close > hh)]
        groups = {"long_entry": {"logic": "and", "met": False, "conditions": entry}}
        if inpos:
            exits = []
            if p["hold_bars"]:
                exits.append(row("已持有根數", i - since, ">=", f"{p['hold_bars']} 根", p["hold_bars"],
                                 i - since >= p["hold_bars"], False))
            a = x["atr"][i]
            if p["trail_atr"] and a is not None:
                stop = peak - p["trail_atr"] * a
                exits.append(row("收盤", c.close, "<", f"最高收盤 − {p['trail_atr']:g} × ATR", stop, c.close < stop))
            groups["long_exit"] = {"logic": "or", "met": any(r["ok"] for r in exits), "conditions": exits}
        return {"bar_time": c.time, "groups": groups}
