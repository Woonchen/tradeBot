"""好幾個策略跑同一個幣：各自的部位、各自平倉、不能反向、停損保護在交易所和軟體監控之間切換。"""

from sqlalchemy import select

from app.models import Position, StrategyConfig

from .test_executor import env, run  # noqa: F401  (pytest fixture)


def strat(i, lev=3, sl=None):
    return StrategyConfig(id=i, name=f"s{i}", strategy="vol_breakout", symbols=["BTCUSDT"], market="futures",
                          interval="4h", params={}, enabled=True, leverage=lev, stop_loss_pct=sl)


async def signal(ex, sid, target, **raw):
    return await run(ex, source="strategy", strategy=f"s{sid}", ticker="BTCUSDT", market="futures",
                     action=target, target=target, raw={"strategy_id": sid, **raw})


async def open_rows(sf):
    async with sf() as s:
        return (await s.scalars(select(Position).where(Position.closed_at.is_(None)).order_by(Position.id))).all()


class Protecting:
    """記錄交易所保護單：掛了哪些、撤了幾次。"""

    def __init__(self, adapter):
        self.placed, self.cancels = [], 0
        adapter.place_protection = self.place
        adapter.cancel_protection = self.cancel

    async def place(self, symbol, side, qty, stop, tp):
        self.placed.append((qty, stop))
        return True

    async def cancel(self, symbol):
        self.cancels += 1
        self.placed = []


async def test_two_strategies_keep_their_own_positions(env):  # noqa: F811
    ex, sf, ad = env
    async with sf() as s:
        s.add_all([strat(1), strat(2)])
        await s.commit()
    assert (await signal(ex, 1, "long")).status == "executed"
    assert (await signal(ex, 2, "long")).status == "executed"  # 同一個幣、另一個策略：再開一個部位
    rows = await open_rows(sf)
    assert [(p.strategy_id, p.qty) for p in rows] == [(1, 3.0), (2, 3.0)]  # 100 USDT × 3 倍 / 100
    assert ad["futures"].base == 6.0  # 交易所上是合計

    ad["futures"].price = 110
    assert (await signal(ex, 1, "flat")).status == "executed"  # 只平自己的
    rows = await open_rows(sf)
    assert [(p.strategy_id, p.qty) for p in rows] == [(2, 3.0)]
    assert ad["futures"].orders[-1] == ("sell", 3.0, True)
    assert (await signal(ex, 1, "flat")).status == "rejected"  # 自己已經沒有部位


async def test_opposite_side_is_rejected_and_leverage_follows_the_open_position(env):  # noqa: F811
    ex, sf, ad = env
    async with sf() as s:
        s.add_all([strat(1, lev=3), strat(2, lev=5)])
        await s.commit()
    await signal(ex, 1, "long")
    sig = await signal(ex, 2, "short")
    assert sig.status == "rejected" and "反方向" in sig.reject_reason
    await signal(ex, 2, "long")
    rows = await open_rows(sf)
    assert [(p.strategy_id, p.leverage, p.qty) for p in rows] == [(1, 3, 3.0), (2, 3, 3.0)]  # 跟著 3 倍


async def test_protection_moves_to_software_while_shared(env):  # noqa: F811
    ex, sf, ad = env
    prot = Protecting(ad["futures"])
    async with sf() as s:
        s.add_all([strat(1, sl=5), strat(2, sl=10)])
        await s.commit()
    await signal(ex, 1, "long")
    assert prot.placed == [(3.0, 95.0)]  # 只有一個部位：掛在交易所
    assert [p.native_protection for p in await open_rows(sf)] == [True]

    await signal(ex, 2, "long")
    assert prot.placed == []  # 兩個部位：交易所的撤掉，改軟體監控
    rows = await open_rows(sf)
    assert [(p.stop_price, p.native_protection) for p in rows] == [(95.0, False), (90.0, False)]

    # 軟體停損觸發（帶 position_id）：只平那一個部位，剩下的那個改回掛在交易所
    sig = await run(ex, source="protection", strategy="stop", ticker="BTCUSDT", market="futures", action="close",
                    target="flat", raw={"position_id": rows[0].id})
    assert sig.status == "executed"
    rows = await open_rows(sf)
    assert [(p.strategy_id, p.native_protection) for p in rows] == [(2, True)]
    assert prot.placed == [(3.0, 90.0)]


async def test_manual_close_targets_one_position(env):  # noqa: F811
    ex, sf, ad = env
    async with sf() as s:
        s.add_all([strat(1), strat(2)])
        await s.commit()
    await signal(ex, 1, "long")
    await signal(ex, 2, "long")
    first = (await open_rows(sf))[0]
    sig = await run(ex, source="manual", ticker="BTCUSDT", market="futures", action="close", target="flat",
                    raw={"position_id": first.id})
    assert sig.status == "executed"
    assert [p.strategy_id for p in await open_rows(sf)] == [2]


async def test_sync_marks_each_position_and_closes_all_when_gone(env):  # noqa: F811
    from types import SimpleNamespace

    from app.exchange.base import ExchangePosition
    from app.workers.sync import SyncWorkers

    ex, sf, ad = env
    async with sf() as s:
        s.add_all([strat(1), strat(2)])
        await s.commit()
    await signal(ex, 1, "long")
    ad["futures"].price = 110
    await signal(ex, 2, "long")
    hub = SimpleNamespace(fresh_price=lambda m, s: None, on_price=lambda *a: None)

    async def remote():
        return [ExchangePosition(symbol="BTC/USDT:USDT", side="long", qty=5.727, entry_price=105, mark_price=120,
                                 unrealized_pnl=90, leverage=3, liquidation_price=70)]

    ad["futures"].fetch_positions = remote
    await SyncWorkers(ex, hub).sync_positions()
    rows = await open_rows(sf)
    # 各自照自己的成本（100 進 3 顆、110 進 2.727 顆），不是各記交易所的合計 90
    assert [round(p.unrealized_pnl, 2) for p in rows] == [60.0, 27.27]

    async def gone():
        return []

    ad["futures"].fetch_positions = gone
    await SyncWorkers(ex, hub).sync_positions()
    assert await open_rows(sf) == []
