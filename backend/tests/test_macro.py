"""CPI／非農避開：公布日窗口、回測改寫判斷、策略執行（公布前平倉、窗口內不進場）。"""

from datetime import datetime, timezone

from sqlalchemy import select

from app.engine import macro
from app.engine.macro import POST, PRE, apply_blackout, blackout_event
from app.models import Position, Signal, StrategyConfig
from app.strategies import Candle
from app.strategies.backtest import run_backtest
from app.workers.strategy_runner import StrategyRunner

from .test_executor import env  # noqa: F401  (pytest fixture)
from .test_pyramid import scripted


def utc(*a) -> int:
    return int(datetime(*a, tzinfo=timezone.utc).timestamp())


CPI_DEC = utc(2026, 12, 10, 13, 30)  # 美東 08:30（冬令）= 13:30 UTC


def test_calendar_times_follow_us_daylight_saving():
    assert CPI_DEC in macro.EVENT_TIMES
    assert utc(2026, 7, 14, 12, 30) in macro.EVENT_TIMES  # 夏令 08:30 EDT = 12:30 UTC
    assert utc(2027, 12, 3, 13, 30) in macro.EVENT_TIMES  # 2027 年 12 月非農


def test_blackout_window_edges():
    assert blackout_event(CPI_DEC - PRE - 1) is None
    assert blackout_event(CPI_DEC - PRE) == (CPI_DEC, "CPI")
    assert blackout_event(CPI_DEC + POST - 1) == (CPI_DEC, "CPI")
    assert blackout_event(CPI_DEC + POST) is None


def test_apply_blackout_cuts_holding_and_skips_entries_in_window():
    sec = 4 * 3600
    t0 = utc(2026, 12, 9, 0)
    times = [t0 + i * sec for i in range(18)]  # 12/09 00:00 起的 4h K 棒
    # 第 i 根收盤的判斷在 times[i] + sec 執行。12/10 13:30 的窗口是 13:00～14:30
    tg = ["flat"] * 2 + ["long"] * 10 + ["flat"] * 6  # 12/09 08:00 進場，持有到 12/11 08:00
    out = apply_blackout(tg, times, sec)
    # 在 13:00 以前執行的最後一根 = 12/10 12:00 開盤（第 8 根收盤的判斷）→ 從那裡平倉，之後不再進場
    cut = next(i for i, x in enumerate(out) if i >= 2 and x == "flat")
    assert times[cut] + sec == utc(2026, 12, 10, 12)
    assert out[cut:12] == ["flat"] * (12 - cut) and out[2:cut] == ["long"] * (cut - 2)

    # 進場時間落在窗口裡：1h K 線，第 2 根（12:00）收盤的判斷在 13:00 執行，剛好是窗口開始
    sec = 3600
    times = [utc(2026, 12, 10, 10) + i * sec for i in range(10)]
    tg = ["flat"] * 2 + ["long"] * 5 + ["flat"] * 3
    assert apply_blackout(tg, times, sec) == ["flat"] * 10


class Fixed:
    warmup = 0

    def __init__(self, t):
        self.t = t

    def targets(self, candles):
        return self.t


def test_run_backtest_exits_before_release():
    sec = 3600
    times = [utc(2026, 12, 10, 6) + i * sec for i in range(16)]
    candles = [Candle(t, 100, 101, 99, 100, 1) for t in times]
    tg = ["long"] * 12 + ["flat"] * 4
    base = run_backtest(Fixed(tg), candles, market="futures").trades
    avoid = run_backtest(Fixed(tg), candles, market="futures", macro_blackout=True).trades
    assert base[0]["exit_time"] == utc(2026, 12, 10, 19)
    assert len(avoid) == 1 and avoid[0]["exit_time"] == utc(2026, 12, 10, 13)  # 13:00 開盤平倉


async def _cfg(sf, macro_blackout=True, **kw):
    async with sf() as s:
        cfg = StrategyConfig(name="t", strategy="ema_cross", symbols=["BTCUSDT"], market="futures", interval="1h",
                             params={}, enabled=True, size_mode="fixed", size_value=100, leverage=2,
                             macro_blackout=macro_blackout, **kw)
        s.add(cfg)
        await s.commit()
        return cfg.id


async def _drain(ex):
    while not ex.queue.empty():
        await ex.process(await ex.queue.get())


async def _open(sf):
    async with sf() as s:
        return await s.scalar(select(Position).where(Position.closed_at.is_(None)))


def _window(monkeypatch, on: dict):
    fake = lambda t: (CPI_DEC, "CPI") if on["v"] else None  # noqa: E731
    monkeypatch.setattr("app.workers.strategy_runner.blackout_event", fake)


async def test_runner_closes_before_release_and_does_not_reenter(env, monkeypatch):  # noqa: F811
    ex, sf, _ = env
    state = {"prices": [100.0] * 30, "target": "long"}
    scripted(monkeypatch, state)
    on = {"v": False}
    _window(monkeypatch, on)
    cid = await _cfg(sf, enter_on_enable=True)
    runner = StrategyRunner(ex)
    await runner.evaluate(cid)
    await _drain(ex)
    assert (await _open(sf)).side == "long"

    on["v"] = True  # 公布前 30 分鐘
    await runner.tick()
    await _drain(ex)
    assert await _open(sf) is None
    async with sf() as s:
        last = (await s.scalars(select(Signal).order_by(Signal.id.desc()))).first()
    assert last.target == "flat" and last.raw_payload["macro"] == "CPI" and last.status == "executed"
    await runner.tick()  # 已經沒有部位：不會再送
    await _drain(ex)
    async with sf() as s:
        assert len((await s.scalars(select(Signal))).all()) == 2

    on["v"] = False  # 窗口結束、新的一根判斷還是多：不會自己再進場
    state["bars"] = 1
    await runner.evaluate(cid)
    await runner.reconcile(cid)
    await _drain(ex)
    assert await _open(sf) is None


async def test_runner_skips_entry_signal_inside_window(env, monkeypatch):  # noqa: F811
    ex, sf, _ = env
    state = {"prices": [100.0] * 30, "target": "flat"}
    scripted(monkeypatch, state)
    on = {"v": False}
    _window(monkeypatch, on)
    cid = await _cfg(sf)
    runner = StrategyRunner(ex)
    await runner.evaluate(cid)  # 第一次判斷：空手，只記下來

    on["v"] = True
    state.update(target="long", bars=1)
    await runner.evaluate(cid)
    await _drain(ex)
    assert await _open(sf) is None

    on["v"] = False
    state["bars"] = 2
    await runner.evaluate(cid)  # 判斷一直是多：不追進場
    await _drain(ex)
    assert await _open(sf) is None

    state.update(target="flat", bars=3)
    await runner.evaluate(cid)
    state.update(target="long", bars=4)  # 判斷再改變才進場
    await runner.evaluate(cid)
    await _drain(ex)
    assert (await _open(sf)).side == "long"


async def test_runner_ignores_window_when_setting_is_off(env, monkeypatch):  # noqa: F811
    ex, sf, _ = env
    state = {"prices": [100.0] * 30, "target": "long"}
    scripted(monkeypatch, state)
    _window(monkeypatch, {"v": True})
    cid = await _cfg(sf, macro_blackout=False, enter_on_enable=True)
    runner = StrategyRunner(ex)
    await runner.evaluate(cid)
    await runner.tick()
    await _drain(ex)
    assert (await _open(sf)).side == "long"
