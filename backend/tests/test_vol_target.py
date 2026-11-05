"""波動目標：部位價值 = 權益 × 權重；持倉中差超過 VOL_BAND 就加碼／減碼。"""
import math

import pytest
from sqlalchemy import select

from app.engine.sizing import VOL_LOOKBACK, vol_weight, vol_weights
from app.models import Position, StrategyConfig, Trade
from app.strategies import Candle
from app.strategies.backtest import run_backtest

from .test_executor import env, run  # noqa: F401  (pytest fixture)

H4 = 14400


def wavy(n, amp):
    """價格上下擺動，amp 越大波動越大。"""
    return [100 * (1 + amp * math.sin(i)) for i in range(n)]


def test_weight_scales_inverse_to_volatility_and_is_capped():
    calm, wild = wavy(400, 0.002), wavy(400, 0.02)
    a, b = vol_weight(calm, H4, 100, 9), vol_weight(wild, H4, 100, 9)
    assert a > b * 5  # 波動小 10 倍，權重大很多
    assert vol_weight(calm, H4, 100000, 1) == 1.0  # 每個幣最多權益的 100%
    assert vol_weight(calm[:VOL_LOOKBACK], H4, 100, 9) is None  # 資料不足
    assert vol_weights(wild, H4, 100, 9)[-1] == pytest.approx(b)


class Hold:
    warmup = 1

    def __init__(self, n):
        self.n = n

    def targets(self, candles):
        return ["long"] * len(candles)


def test_backtest_resizes_when_volatility_changes():
    # 前段平靜、後段劇烈：權重變小 → 減碼（損益先入帳），只有一筆交易
    closes = wavy(300, 0.002) + wavy(300, 0.03)
    cs = [Candle(i * H4, c, c * 1.001, c * 0.999, c, 1) for i, c in enumerate(closes)]
    res = run_backtest(Hold(len(cs)), cs, market="futures", size_mode="vol", size_value=30, leverage=3,
                       n_coins=1, warmup=250, follow_initial=True, fee_rate=0)
    assert len(res.trades) == 1
    w0 = vol_weights(closes, H4, 30, 1)[249]
    assert w0 == 1.0 and vol_weights(closes, H4, 30, 1)[-1] < 0.5  # 前段到上限、後段不到一半
    first = res.trades[0]["fills"][0]
    assert first["qty"] * first["price"] == pytest.approx(10_000 * w0, rel=1e-6)  # 部位價值 = 權益 × 權重
    assert res.trades[0]["qty"] < first["qty"] * 0.5  # 後段波動大很多：減碼了


def cfg(**kw):
    return StrategyConfig(id=1, name="vt", strategy="vol_breakout", symbols=["BTCUSDT"], market="futures",
                          interval="4h", params={}, enabled=True, leverage=3, size_mode="vol", size_value=100, **kw)


async def sig(ex, action, target, weight):
    return await run(ex, source="strategy", strategy="vt", ticker="BTCUSDT", market="futures", action=action,
                     target=target, raw={"strategy_id": 1, "weight": weight})


async def test_executor_opens_by_weight_and_resizes_both_ways(env):  # noqa: F811
    ex, sf, ad = env
    async with sf() as s:
        s.add(cfg())
        await s.commit()
    assert (await sig(ex, "long", "long", 0.2)).status == "executed"
    async with sf() as s:
        p = await s.scalar(select(Position))
    assert p.qty == pytest.approx(20.0)  # 權益 10,000 × 0.2 ÷ 100

    assert (await sig(ex, "resize", "long", 0.3)).status == "executed"  # 加碼到 30 顆（權益沒變）
    async with sf() as s:
        p = await s.scalar(select(Position))
    assert p.qty == pytest.approx(30.0, rel=1e-3)

    ad["futures"].price = 110
    assert (await sig(ex, "resize", "long", 0.1)).status == "executed"  # 減碼：reduce-only，部位還在
    async with sf() as s:
        p = await s.scalar(select(Position))
        trades = (await s.scalars(select(Trade).order_by(Trade.id))).all()
    assert p.closed_at is None and p.qty < 12
    assert trades[-1].intent == "reduce_long" and trades[-1].realized_pnl > 0
    assert ad["futures"].orders[-1][2] is True  # reduce-only

    assert (await sig(ex, "resize", "long", 0.0999)).status == "rejected"  # 差太少（低於最小下單金額）不調整


async def test_vol_target_needs_a_target_and_no_pyramid(env):  # noqa: F811
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import strategies as api
    from app.api.deps import get_executor, require_user
    from app.db import get_session

    ex, sf, _ = env

    async def session():
        async with sf() as s:
            yield s

    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides.update({require_user: lambda: "admin", get_executor: lambda: ex, get_session: session})
    app.state.strategy_runner = type("R", (), {"reset": lambda self, i: None})()
    c = TestClient(app)
    body = {"name": "v", "strategy": "ema_cross", "symbols": ["BTCUSDT"], "market": "futures", "interval": "4h",
            "params": {}, "enabled": False, "size_mode": "vol", "size_value": 200}
    assert c.post("/api/strategies", json=body).status_code == 200
    assert c.post("/api/strategies", json={**body, "size_value": 5000}).status_code == 422
    r = c.post("/api/strategies", json={**body, "pyramid_atr": 4, "pyramid_max": 2, "pyramid_frac": 0.5})
    assert r.status_code == 422 and "加碼" in r.json()["detail"]


async def test_runner_resizes_only_outside_the_band(env):  # noqa: F811
    from app.workers.strategy_runner import StrategyRunner, vol_weight_of

    ex, sf, ad = env
    async with sf() as s:
        s.add(cfg())
        await s.commit()
    closes = wavy(300, 0.004)
    cs = [Candle(i * H4, c, c, c, c, 1) for i, c in enumerate(closes)]
    async with sf() as s:
        c = await s.get(StrategyConfig, 1)
    w = vol_weight_of(c, cs)
    ad["futures"].price = cs[-1].close
    await sig(ex, "long", "long", w)  # 剛好在目標
    while not ex.queue.empty():  # run() 已經處理過了，清掉佇列
        ex.queue.get_nowait()
    runner = StrategyRunner(ex)
    await runner._maybe_resize(c, "BTCUSDT", "BTC/USDT:USDT", cs, "long")
    assert ex.queue.empty()  # 在容許範圍內：不動
    async with sf() as s:
        p = await s.scalar(select(Position))
        p.qty *= 2  # 部位變成目標的兩倍
        await s.commit()
    await runner._maybe_resize(c, "BTCUSDT", "BTC/USDT:USDT", cs, "long")
    sid = await ex.queue.get()
    await ex.process(sid)
    async with sf() as s:
        p = await s.scalar(select(Position))
    assert p.qty == pytest.approx(10_000 * w / cs[-1].close, rel=0.01)
