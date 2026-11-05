"""散戶極度看空：每 5 分鐘的多空比（等最新一筆發布、補歷史）、z 分數、進出場。"""

import asyncio
import random
import time
from datetime import date

from sqlalchemy import select

from app.models import MarketMetric, StrategyConfig
from app.services.sentiment import LS5_METRIC, Sentiment, parse_vision_metrics
from app.strategies import Candle, build_strategy
from app.strategies.retail_extreme import align_at_close

from .test_executor import env  # noqa: F401  (pytest fixture)
from .test_long_short import ts, vision_zip

M5 = 300


def test_vision_file_keeps_every_five_minutes():
    rows = parse_vision_metrics("BTCUSDT", vision_zip("2024-01-05", {"00:45": 1.0, "00:50": 2.0}), LS5_METRIC)
    assert sorted((r["ts"], r["value"]) for r in rows) == [(ts("2024-01-05 00:50:00"), 1.0), (ts("2024-01-05 00:55:00"), 2.0)]


def test_align_uses_value_published_at_close_and_drops_stale():
    candles = [Candle(i * M5, 1, 1, 1, 1, 1) for i in range(4)]
    pts = [(M5, 1.0), (2 * M5, 2.0)]  # 第 0 根收盤（300）那一刻的值可以用
    assert align_at_close(pts, candles) == [1.0, 2.0, 2.0, 2.0]
    far = [Candle(10_000 + i * M5, 1, 1, 1, 1, 1) for i in range(2)]
    assert align_at_close(pts, far) == [None, None]  # 超過 30 分鐘沒新資料


def series(n, crash_at=None):
    random.seed(3)
    pts = [(i * M5 + M5, 1.5 + random.gauss(0, 0.02)) for i in range(n)]
    if crash_at is not None:
        pts[crash_at] = (pts[crash_at][0], 1.0)  # 散戶突然一面倒看空（約 −25 個標準差）
    return pts


def strat(pts, **p):
    s = build_strategy("retail_extreme", {"z_below": 5, "window_days": 1, "hold_bars": 6, **p})
    s.ext = {"long_short_5m": pts}
    return s


def test_enters_when_ratio_far_below_its_recent_average():
    n = 600
    cs = [Candle(i * M5, 100, 100, 100, 100, 1) for i in range(n)]
    t = strat(series(n, crash_at=400)).targets(cs)
    assert t[399] == "flat" and t[400] == "long" and t[405] == "long" and t[406] == "flat"  # 持有 6 根
    assert "long" not in strat(series(n)).targets(cs)  # 平常的波動不會觸發
    assert "long" not in strat(series(n, crash_at=200)).targets(cs[:250])  # 還不滿一天：不算
    ex = strat(series(n, crash_at=400)).explain(cs[:401])
    assert ex["groups"]["long_entry"]["met"] and "long_exit" in ex["groups"]


def capped_api(calls: list, cap: list):
    """假 API：globalLongShortAccountRatio 只回到 cap[0] 為止（模擬最新一筆還沒發布）。"""
    import httpx

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        p = req.url.params
        if req.url.path == "/futures/data/globalLongShortAccountRatio":
            a, b = int(p["startTime"]) // 1000, min(int(p["endTime"]) // 1000, cap[0])
            pts = list(range((a + 299) // 300 * 300, b + 1, 300))[:int(p["limit"])]
            return httpx.Response(200, json=[{"timestamp": t * 1000, "longShortRatio": "1.5"} for t in pts])
        if "data.binance.vision" in req.url.host:
            day = req.url.path.rsplit("-metrics-", 1)[1][:10]
            return httpx.Response(200, content=vision_zip(day, {f"{h:02d}:50": 2.5 for h in range(24)}))
        return httpx.Response(404)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_service_waits_for_latest_and_backfills_enabled_coins(env, monkeypatch):  # noqa: F811
    _, sf, _ = env
    now = [ts("2024-01-10 12:05:02")]  # 12:05 那一筆還沒發布
    cap = [ts("2024-01-10 12:00:00")]
    monkeypatch.setattr(time, "time", lambda: now[0])
    sleeps = []

    async def fake_sleep(sec):
        sleeps.append(sec)
        now[0] += sec
        cap[0] = ts("2024-01-10 12:05:00")  # 等了之後就發布了

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    calls: list = []
    svc = Sentiment(sf, capped_api(calls, cap))
    pts = await svc.long_short_5m_series("BTCUSDT.P")
    assert sleeps == [5] and pts[-1][0] == ts("2024-01-10 12:05:00")
    assert all(t % M5 == 0 for t, _ in pts) and len(pts) >= 29 * 288  # 每 5 分鐘一筆、最近 29 天
    n_api = len(calls)
    await svc.long_short_5m_series("BTCUSDT")  # 已經是最新：不再向外抓
    assert len(calls) == n_api

    # 背景排程：只有啟用中、用到這份資料的策略的幣才補歷史
    async with sf() as s:
        s.add(StrategyConfig(id=1, name="r", strategy="retail_extreme", symbols=["BTCUSDT"], market="futures",
                             interval="5m", params={}, enabled=True))
        await s.commit()
    assert await svc._ls5_tickers() == ["BTCUSDT"]
    n = await svc.backfill_long_short("BTCUSDT", metric=LS5_METRIC, days=3, until=date(2023, 12, 12))
    assert n == 3
    async with sf() as s:
        old = (await s.scalars(select(MarketMetric).where(MarketMetric.metric == LS5_METRIC,
                                                          MarketMetric.ts < ts("2023-12-12 00:00:00")))).all()
    assert len(old) == 3 * 24  # 假的每日檔每小時一筆
    await svc.close()
