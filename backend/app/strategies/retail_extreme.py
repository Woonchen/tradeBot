import math

from .base import INTERVAL_SECONDS, Candle, Param, Strategy, Target, register

LS5 = "long_short_5m"  # 每 5 分鐘的散戶多空比（Binance API 時間；見 services/sentiment.py）
MAX_AGE = 1800  # 最新一筆比收盤舊超過 30 分鐘就當作缺值


def align_at_close(points: list[tuple[int, float]], candles: list[Candle]) -> list[float | None]:
    """每根 K 棒取「收盤那一刻或之前」最後一筆。

    Binance 在每 5 分鐘結束後十幾秒內發布那一筆（API 時間 = 那 5 分鐘結束的時刻），
    策略執行前會等它出來（services/sentiment.py 的 long_short_5m_series），所以收盤那一刻的值可以用。
    """
    if not candles:
        return []
    sec = candles[1].time - candles[0].time if len(candles) > 1 else 300
    out: list[float | None] = []
    j = -1
    for c in candles:
        close = c.time + sec
        while j + 1 < len(points) and points[j + 1][0] <= close:
            j += 1
        out.append(None if j < 0 or close - points[j][0] > MAX_AGE else points[j][1])
    return out


@register
class RetailExtreme(Strategy):
    key = "retail_extreme"
    label = "散戶極度看空：多空比異常低（只做多）"
    description = (
        "散戶帳戶多空比（Binance 每 5 分鐘公布）比自己過去幾天的平均低很多個標準差時做多（散戶一面倒看空，反著做），"
        "持有固定根數後出場；持有中又出現訊號會重新計時。只能用在合約。"
        "研究（5m、9 個主流幣、7 天、z < −2.5、持有 48 根 = 4 小時、3 倍）：2021-12 起每一段都賺，"
        "2024-07 之後年化約 +30%、回撤約 20%；資料晚 5 分鐘以上效果會明顯變差。"
    )
    params = [
        Param("z_below", "z 分數低於（負幾個標準差）", "float", 2.5, min=0.5, max=10, step=0.1,
              help="多空比比過去 N 天平均低這麼多個標準差（z < −這個值）才進場"),
        Param("window_days", "跟過去幾天比", "float", 7, min=1, max=60, step=0.5,
              help="z 分數用最近這麼多天的多空比計算平均和標準差（研究：7 天穩定，1 天不行）"),
        Param("hold_bars", "持有幾根後出場", "int", 48, min=1, max=2000,
              help="5m 的 48 根 = 4 小時"),
    ]

    def external_needs(self) -> set[str]:
        return {LS5}

    def _window(self, candles: list[Candle]) -> int:
        sec = candles[1].time - candles[0].time if len(candles) > 1 else 300
        return max(2, int(self.p["window_days"] * 86400 / sec))

    @property
    def warmup(self) -> int:
        # 5m：7 天 = 2016 根，再加持有根數
        return int(self.p["window_days"] * 86400 / INTERVAL_SECONDS["5m"]) + self.p["hold_bars"] + 10

    def _z(self, candles: list[Candle]) -> tuple[list[float | None], list[float | None]]:
        """每根收盤時多空比的 z 分數（用最近 window 根有值的資料；缺值超過兩成就不算）。"""
        v = align_at_close(getattr(self, "ext", {}).get(LS5, []), candles)
        n = self._window(candles)
        z: list[float | None] = []
        s1 = s2 = 0.0
        cnt = 0
        for i, x in enumerate(v):
            if x is not None:
                s1, s2, cnt = s1 + x, s2 + x * x, cnt + 1
            if i >= n and v[i - n] is not None:
                old = v[i - n]
                s1, s2, cnt = s1 - old, s2 - old * old, cnt - 1
            if x is None or i < n - 1 or cnt < 0.8 * n:
                z.append(None)
                continue
            mean = s1 / cnt
            sd = math.sqrt(max(s2 / cnt - mean * mean, 0))
            z.append((x - mean) / sd if sd > 0 else None)
        return v, z

    def _run(self, candles: list[Candle]):
        p = self.p
        v, z = self._z(candles)
        out: list[Target] = []
        inpos, since = False, 0
        for i in range(len(candles)):
            signal = z[i] is not None and z[i] < -p["z_below"]
            if inpos:
                if signal:
                    since = i
                elif i - since >= p["hold_bars"]:
                    inpos = False
            elif signal:
                inpos, since = True, i
            out.append("long" if inpos else "flat")
        return out, v, z, (inpos, since)

    def targets(self, candles: list[Candle]) -> list[Target]:
        return self._run(candles)[0]

    def explain(self, candles: list[Candle]) -> dict:
        if not candles:
            return {"bar_time": None, "groups": {}}
        p = self.p
        _, v, z, (inpos, since) = self._run(candles)
        i = len(candles) - 1
        row = lambda left, lv, cmp, right, rv, ok: {  # noqa: E731
            "left": left, "cmp": cmp, "right": right, "left_value": lv, "right_value": rv, "ok": ok, "price_scale": False}
        entry = [row(f"散戶多空比 z 分數（現在 {v[i]:.3f}）" if v[i] is not None else "散戶多空比 z 分數（沒有資料）",
                     z[i], "<", f"−{p['z_below']:g}", -p["z_below"], z[i] is not None and z[i] < -p["z_below"])]
        groups = {"long_entry": {"logic": "and", "met": entry[0]["ok"], "conditions": entry}}
        if inpos:
            held = i - since
            groups["long_exit"] = {"logic": "or", "met": held >= p["hold_bars"], "conditions": [
                row("已持有根數", held, ">=", f"{p['hold_bars']} 根", p["hold_bars"], held >= p["hold_bars"])]}
        return {"bar_time": candles[i].time, "groups": groups}
