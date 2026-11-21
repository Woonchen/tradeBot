import math

from .base import Candle, Param, Strategy, Target, plot, register


def regime_series(closes: list[float], window: int, z_enter: float, z_exit: float) -> tuple[list[float | None], list[int], list[float | None], list[float]]:
    """5m 趨勢局勢：z = 過去 window 根的 log 報酬 / (這段 5m 報酬標準差 × √window)。
    z > z_enter 進入上漲趨勢（1），z < −z_enter 進入下跌趨勢（−1）；回到 z_exit 以內才離開（遲滯，避免一直跳）。
    回傳 (z, 局勢, 標準差, 每根 log 報酬)。"""
    n = len(closes)
    lr = [0.0] + [math.log(closes[i] / closes[i - 1]) for i in range(1, n)]
    z: list[float | None] = [None] * n
    sd: list[float | None] = [None] * n
    s1 = s2 = 0.0
    for i in range(n):
        s1 += lr[i]
        s2 += lr[i] * lr[i]
        if i >= window:
            s1 -= lr[i - window]
            s2 -= lr[i - window] * lr[i - window]
        if i >= window - 1:
            m = s1 / window
            sd[i] = math.sqrt(max(s2 / window - m * m, 1e-12))
        if i >= window:
            z[i] = math.log(closes[i] / closes[i - window]) / (sd[i] * math.sqrt(window))
    state, out = 0, []
    for v in z:
        v = 0.0 if v is None else v
        if state == 0:
            state = 1 if v > z_enter else -1 if v < -z_enter else 0
        elif state == 1 and v < z_exit:
            state = -1 if v < -z_enter else 0
        elif state == -1 and v > -z_exit:
            state = 1 if v > z_enter else 0
        out.append(state)
    return z, out, sd, lr


@register
class TrendDip(Strategy):
    key = "trend_dip"
    label = "上漲趨勢搶急跌（5m，只做多）"
    description = (
        "用 5m K 線判斷這個幣是不是在強勢上漲趨勢（過去 1 天的漲幅除以波動 > 門檻，回落到離開門檻以下才算結束），"
        "趨勢中出現一根跌幅超過前一根波動幾倍的急跌 K 棒就買進，持有固定根數後出場；持有中又出現新訊號就從那根重新計時。"
        "研究（2026-11-22）：9 個幣、急跌 > 4 倍、持有 144 根（12 小時）、半倉，2020–2026 三個時期都比現行組合好一點，"
        "但參數是看過驗證期才選的，附近參數和 2026 年都比較差，屬於觀察用的小倉位策略。"
    )
    params = [
        Param("window", "趨勢判斷長度（根）", "int", 288, min=20, max=1000,
              help="用過去幾根 K 棒的漲跌幅判斷趨勢；5m 的 288 根 = 1 天"),
        Param("z_enter", "進入上漲趨勢門檻", "float", 1.5, min=0.1, max=10, step=0.1,
              help="過去 N 根的 log 報酬 /（5m 波動 × √N）大於這個值就算進入上漲趨勢"),
        Param("z_exit", "離開趨勢門檻", "float", 0.5, min=-5, max=10, step=0.1,
              help="上漲趨勢中，這個值跌回這個門檻以下才算趨勢結束"),
        Param("drop_sd", "急跌至少幾倍波動", "float", 4.0, min=0.5, max=30, step=0.1,
              help="這根的 log 報酬 < −(這個倍數 × 前一根算出的 5m 報酬標準差)"),
        Param("hold_bars", "持有幾根後出場", "int", 144, min=1, max=2000,
              help="進場後第幾根收盤時出場（5m 的 144 根 = 12 小時）"),
    ]

    def validate(self):
        if self.p["z_exit"] >= self.p["z_enter"]:
            raise ValueError("離開趨勢門檻要小於進入門檻")

    @property
    def warmup(self) -> int:
        return self.p["window"] * 5 + 1  # 遲滯需要一段歷史才會跟長期跑出來的局勢一致

    def _series(self, candles: list[Candle]) -> dict:
        p = self.p
        closes = [c.close for c in candles]
        z, reg, sd, lr = regime_series(closes, p["window"], p["z_enter"], p["z_exit"])
        need = [None] + [None if s is None else -p["drop_sd"] * s for s in sd[:-1]]
        return {"z": z, "reg": reg, "lr": lr, "need": need}

    def _signal(self, x: dict, i: int) -> bool:
        return x["reg"][i] == 1 and x["z"][i] is not None and x["need"][i] is not None and x["lr"][i] < x["need"][i]

    def _run(self, candles: list[Candle]):
        x = self._series(candles)
        out: list[Target] = []
        inpos, age = False, 0
        for i in range(len(candles)):
            sig = self._signal(x, i)
            if inpos:
                age += 1
                if sig:
                    age = 0  # 持有中又出現訊號：從這根重新計時（跟研究的回測一樣）
                elif age >= self.p["hold_bars"]:
                    inpos = False
            elif sig:
                inpos, age = True, 0
            out.append("long" if inpos else "flat")
        return out, x, (inpos, age)

    def targets(self, candles: list[Candle]) -> list[Target]:
        return self._run(candles)[0]

    def plots(self, candles: list[Candle]) -> list[dict]:
        x = self._series(candles)
        p = self.p
        return [plot("趨勢 z", x["z"], "sub", "趨勢 z", [p["z_enter"], p["z_exit"], -p["z_enter"]])]

    def explain(self, candles: list[Candle]) -> dict:
        if not candles:
            return {"bar_time": None, "groups": {}}
        p = self.p
        _, x, (inpos, age) = self._run(candles)
        i = len(candles) - 1

        def row(left, cmp, right, lv, rv, ok):
            return {"left": left, "cmp": cmp, "right": right, "left_value": lv, "right_value": rv, "ok": ok, "price_scale": False}

        entry = [
            row("局勢", "=", "上漲趨勢", {1: "上漲趨勢", -1: "下跌趨勢", 0: "沒有趨勢"}[x["reg"][i]], "上漲趨勢", x["reg"][i] == 1),
            row("這根 log 報酬", "<", f"−{p['drop_sd']:g} × 前一根 5m 波動", x["lr"][i], x["need"][i],
                x["need"][i] is not None and x["lr"][i] < x["need"][i]),
        ]
        groups = {"long_entry": {"logic": "and", "met": all(r["ok"] for r in entry), "conditions": entry}}
        if inpos:
            groups["long_exit"] = {"logic": "or", "met": age >= p["hold_bars"], "conditions": [
                row("已持有根數", ">=", f"{p['hold_bars']} 根", age, p["hold_bars"], age >= p["hold_bars"])]}
        return {"bar_time": candles[i].time, "groups": groups}
