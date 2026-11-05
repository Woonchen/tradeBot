from .base import Candle, Param, Strategy, Target, register
from .external import align


@register
class FundingReversal(Strategy):
    key = "funding_reversal"
    label = "資金費率逆向：費率很負＋突破前高（只做多）"
    description = (
        "最近一次結算的資金費率低於門檻（空單很擁擠、在付錢給多單），而且收盤突破前一根的最高價時做多，"
        "賭空單被軋；持有固定根數後出場，停損用下單規則的停損 %。只能用在合約（要有資金費率）。"
        "研究（4h、9 個主流幣、費率 < −0.05%、持有 30 根、停損 5%）：2020–2024 年賺，"
        "2024-07 之後小虧（年化約 −4%、回撤約 11%），交易次數少。"
    )
    params = [
        Param("funding_below", "資金費率低於（%）", "float", -0.05, min=-5, max=5, step=0.01,
              help="最近一次結算的費率（每 8 小時，例如 −0.05 = −0.05%）低於這個值才進場"),
        Param("hold_bars", "持有幾根後出場", "int", 30, min=1, max=1000,
              help="進場後第幾根收盤時出場；持有中又出現進場訊號會重新計時"),
    ]

    def external_needs(self) -> set[str]:
        return {"funding_rate"}

    def _run(self, candles: list[Candle]):
        p = self.p
        rate = align(getattr(self, "ext", {}).get("funding_rate", []), candles)
        out: list[Target] = []
        inpos, since = False, 0
        for i, c in enumerate(candles):
            signal = (i > 0 and rate[i] is not None and rate[i] < p["funding_below"]
                      and c.close > candles[i - 1].high)
            if inpos:
                if signal:
                    since = i
                elif i - since >= p["hold_bars"]:
                    inpos = False
            elif signal:
                inpos, since = True, i
            out.append("long" if inpos else "flat")
        return out, rate, (inpos, since)

    def targets(self, candles: list[Candle]) -> list[Target]:
        return self._run(candles)[0]

    def explain(self, candles: list[Candle]) -> dict:
        if not candles:
            return {"bar_time": None, "groups": {}}
        p = self.p
        _, rate, (inpos, since) = self._run(candles)
        i = len(candles) - 1
        c = candles[i]
        prev_high = candles[i - 1].high if i > 0 else None
        row = lambda left, lv, cmp, right, rv, ok, price: {  # noqa: E731
            "left": left, "cmp": cmp, "right": right, "left_value": lv, "right_value": rv, "ok": ok, "price_scale": price}
        entry = [
            row("資金費率 %", rate[i], "<", "門檻", p["funding_below"], rate[i] is not None and rate[i] < p["funding_below"], False),
            row("收盤", c.close, ">", "前一根最高", prev_high, prev_high is not None and c.close > prev_high, True),
        ]
        groups = {"long_entry": {"logic": "and", "met": all(r["ok"] for r in entry), "conditions": entry}}
        if inpos:
            held = i - since
            groups["long_exit"] = {"logic": "or", "met": held >= p["hold_bars"], "conditions": [
                row("已持有根數", held, ">=", f"{p['hold_bars']} 根", p["hold_bars"], held >= p["hold_bars"], False)]}
        return {"bar_time": c.time, "groups": groups}
