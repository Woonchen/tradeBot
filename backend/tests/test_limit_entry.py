"""開倉／加碼改用限價單：以真實市場價格 ± 滑價上限掛單，時間到沒成交就撤單不追價；平倉仍用市價。"""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.engine.executor import Executor
from app.exchange.base import OrderResult
from app.models import Base, BotSettings, Order, Position, Trade
from app.services.event_bus import EventBus

from .test_executor import FakeAdapter, run


class LimitAdapter(FakeAdapter):
    """fill = 每次查單時成交的數量（依序）；None = 跟市價單一樣立刻全部成交。"""

    supports_limit = True

    def __init__(self, market, fills=None, **kw):
        super().__init__(market, **kw)
        self.fills = list(fills or [])
        self.limits = []  # (side, qty, price)
        self.canceled = []
        self._open: dict[str, list] = {}

    def _book(self, side, qty, price):
        d = 1 if side == "buy" else -1
        self.base += d * qty
        self.usdt -= d * qty * price

    async def create_limit_order(self, symbol, side, qty, price, client_order_id):
        self.limits.append((side, qty, price))
        oid = f"L{len(self.limits)}"
        if not self.fills:
            self._book(side, qty, self.price)
            return OrderResult(oid, "filled", qty, self.price, 0.0, "USDT")
        self._open[oid] = [side, qty, 0.0]
        return OrderResult(oid, "open", 0.0, price)

    def _state(self, oid, status):
        side, qty, filled = self._open[oid]
        return OrderResult(oid, status, filled, self.price if filled else None, 0.0, "USDT")

    async def fetch_order(self, symbol, oid):
        o = self._open[oid]
        add = min(self.fills.pop(0) if self.fills else 0.0, o[1] - o[2])
        if add:
            o[2] += add
            self._book(o[0], add, self.price)
        return self._state(oid, "filled" if o[2] >= o[1] else "open")

    async def cancel_order(self, symbol, oid):
        self.canceled.append(oid)
        return self._state(oid, "canceled")


@pytest.fixture
async def make_env():
    engines = []

    async def make(fills=None, market_price=100.0, account_price=100.0):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        engines.append(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sf = async_sessionmaker(engine, expire_on_commit=False)
        async with sf() as s:
            s.add(BotSettings(id=1, size_mode="fixed", size_value=100, leverage=2, max_daily_loss_usdt=50))
            await s.commit()
        acct = LimitAdapter("futures", fills=fills, price=account_price)
        ex = Executor({"futures": acct}, EventBus(sf), sf)
        ex.market_data = {"futures": FakeAdapter("futures", price=market_price)}  # 真實市場行情
        ex.entry_order_type, ex.entry_limit_slip_bps, ex.entry_limit_wait_seconds = "limit", 15, 0.004
        ex.limit_poll_seconds = 0.001  # 最多查 4 次
        return ex, sf, acct

    yield make
    for e in engines:
        await e.dispose()


async def test_open_uses_limit_at_market_price_and_close_stays_market(make_env):
    ex, sf, acct = await make_env(market_price=100.0, account_price=100.0)
    sig = await run(ex, ticker="BTCUSDT.P", market="futures", action="buy", target="long")
    assert sig.status == "executed"
    (side, qty, price), = acct.limits
    assert (side, qty) == ("buy", 2.0) and price == pytest.approx(100.15)  # 真實市場價 + 15 bp
    sig = await run(ex, ticker="BTCUSDT.P", market="futures", action="close", target="flat")
    assert sig.status == "executed"
    assert acct.orders == [("sell", 2.0, True)]  # 平倉走市價、reduce-only
    async with sf() as s:
        assert [o.type for o in (await s.scalars(select(Order).order_by(Order.id))).all()] == ["limit", "market"]


async def test_short_limit_is_below_market(make_env):
    ex, sf, acct = await make_env(market_price=200.0, account_price=200.0)
    await run(ex, ticker="BTCUSDT.P", market="futures", action="sell", target="short")
    assert acct.limits[0][0] == "sell" and acct.limits[0][2] == pytest.approx(200 * (1 - 0.0015))


async def test_unfilled_limit_is_cancelled_and_signal_rejected(make_env):
    ex, sf, acct = await make_env(fills=[0.0, 0.0, 0.0, 0.0])  # 一直沒成交
    sig = await run(ex, ticker="BTCUSDT.P", market="futures", action="buy", target="long")
    assert sig.status == "rejected" and "不追價" in sig.reject_reason
    assert acct.canceled == ["L1"]
    async with sf() as s:
        assert (await s.scalars(select(Position))).all() == []
        assert (await s.scalars(select(Trade))).all() == []
        assert (await s.scalars(select(Order))).one().status == "canceled"


async def test_partial_fill_keeps_the_filled_part(make_env):
    ex, sf, acct = await make_env(fills=[0.5, 0.0, 0.0, 0.0])
    sig = await run(ex, ticker="BTCUSDT.P", market="futures", action="buy", target="long")
    assert sig.status == "executed" and acct.canceled == ["L1"]
    async with sf() as s:
        p = (await s.scalars(select(Position))).one()
        assert (p.side, p.qty) == ("long", 0.5)


async def test_fill_while_waiting(make_env):
    ex, sf, acct = await make_env(fills=[1.0, 1.0])
    sig = await run(ex, ticker="BTCUSDT.P", market="futures", action="buy", target="long")
    assert sig.status == "executed" and acct.canceled == []
    async with sf() as s:
        assert (await s.scalars(select(Position))).one().qty == 2.0


async def test_market_mode_and_adapters_without_limit_keep_market_orders(make_env):
    ex, sf, acct = await make_env()
    ex.entry_order_type = "market"
    await run(ex, ticker="BTCUSDT.P", market="futures", action="buy", target="long")
    assert acct.limits == [] and acct.orders == [("buy", 2.0, False)]
