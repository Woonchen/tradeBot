"""大盤過濾：BTC 的 4h 收盤在 SMA 之上（多頭局勢）才進場。

策略的 btc_trend_len() > 0 時，執行或回測前用 attach_btc() 抓 BTC 4h K 線，放進 strategy.ext[EXT_KEY]；
策略計算時用 btc_trend_at() 對齊到自己的每根 K 棒：只看「這根收盤那一刻已經收盤」的 BTC 4h K 棒。
研究（2026-11，9 個主流幣）：4h 積極版突破只在 BTC > SMA200 時開，2024-07 之後回撤從 56% 降到 30%，
報酬反而更高；SMA 150～400 都差不多。
"""

import time

from ..exchange.base import ExchangeAdapter
from .base import INTERVAL_SECONDS, Candle
from .history import fetch_candles
from .indicators import sma

BTC = "BTCUSDT"
BTC_TF = "4h"
EXT_KEY = "btc_4h"  # [(收盤時間, 收盤價)]
MAX_AGE = 2 * INTERVAL_SECONDS[BTC_TF]  # 最新一根 BTC 比這根收盤舊超過 8 小時就當作沒有資料


def btc_trend_at(points: list[tuple[int, float]], candles: list[Candle], n: int) -> list[tuple[float, float] | None]:
    """每根 K 棒收盤時，最近一根已收盤 BTC 4h 的 (收盤, SMA n)；沒有資料或 SMA 還沒算出來是 None。"""
    if not candles:
        return []
    closes = [p[1] for p in points]
    avg = sma(closes, n)
    sec = candles[1].time - candles[0].time if len(candles) > 1 else INTERVAL_SECONDS[BTC_TF]
    out: list[tuple[float, float] | None] = []
    j = -1
    for c in candles:
        close = c.time + sec
        while j + 1 < len(points) and points[j + 1][0] <= close:
            j += 1
        if j < 0 or avg[j] is None or close - points[j][0] > MAX_AGE:
            out.append(None)
        else:
            out.append((closes[j], avg[j]))
    return out


async def attach_btc(strategies: list, adapter: ExchangeAdapter, since: int) -> None:
    """有策略要用大盤過濾時，抓從 since（秒）往前多 n 根起的 BTC 4h K 線，放進每個策略的 ext。"""
    n = max((s.btc_trend_len() for s in strategies if hasattr(s, "btc_trend_len")), default=0)
    if not n:
        return
    sec = INTERVAL_SECONDS[BTC_TF]
    bars = (int(time.time()) - since) // sec + n + 5
    symbol = await adapter.resolve_symbol(BTC)
    btc = await fetch_candles(adapter, symbol, BTC_TF, bars)
    points = [(c.time + sec, c.close) for c in btc]
    for s in strategies:
        s.ext = {**getattr(s, "ext", {}), EXT_KEY: points}
