from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from app import migrate
from app.models import Base


def head() -> str:
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", "app/migrations")
    return ScriptDirectory.from_config(cfg).get_current_head()


def current(conn) -> str | None:
    return MigrationContext.configure(conn).get_current_revision()


def diff(conn) -> list:
    ctx = MigrationContext.configure(conn, opts={"compare_type": True})
    return compare_metadata(ctx, Base.metadata)


async def test_migrations_match_models(tmp_path):
    """從空資料庫跑完所有 migration，結構要跟 models.py 完全一樣。

    改了 models.py 卻忘了產生 migration，這個測試會失敗。
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fresh.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(migrate.upgrade)
    async with engine.connect() as conn:
        assert await conn.run_sync(current) == head()
        assert await conn.run_sync(diff) == []
    await engine.dispose()


def build_pre_alembic_db(conn) -> None:
    """做出「導入 Alembic 前」的資料庫：baseline（0001）的結構、沒有 alembic_version 表。"""
    from alembic import command
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", "app/migrations")
    cfg.attributes["connection"] = conn
    command.upgrade(cfg, migrate.BASELINE)
    conn.execute(text("DROP TABLE alembic_version"))


async def test_existing_create_all_database_is_stamped_and_kept(tmp_path):
    """導入 Alembic 前用 create_all 建的資料庫：標記成 baseline 再升級到最新，資料不動。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(build_pre_alembic_db)
        await conn.execute(text(
            "INSERT INTO activity_logs (ts, level, category, message) VALUES ('2026-01-01', 'info', 'system', 'keep me')"
        ))
    async with engine.begin() as conn:
        await conn.run_sync(migrate.upgrade)
    async with engine.begin() as conn:  # 再啟動一次：已經是最新版，什麼都不做
        await conn.run_sync(migrate.upgrade)
    async with engine.connect() as conn:
        assert await conn.run_sync(current) == head()
        assert (await conn.execute(text("SELECT message FROM activity_logs"))).scalar_one() == "keep me"
        assert await conn.run_sync(diff) == []  # 升級後的結構跟 models.py 一致
        tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        assert "alembic_version" in tables
    await engine.dispose()


async def test_0002_backfills_enabled_at_for_enabled_strategies(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'b.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(build_pre_alembic_db)
        await conn.execute(text(
            "INSERT INTO strategy_configs (id, name, strategy, symbol, market, interval, params, enabled, created_at) VALUES "
            "(1, 'on', 'x', 'BTCUSDT', 'futures', '15m', '{}', 1, '2026-01-01 00:00:00'),"
            "(2, 'off', 'x', 'ETHUSDT', 'futures', '15m', '{}', 0, '2026-01-02 00:00:00')"
        ))
    async with engine.begin() as conn:
        await conn.run_sync(migrate.upgrade)
    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT id, enabled_at FROM strategy_configs ORDER BY id"))).all()
    assert [(i, str(v)[:10] if v else None) for i, v in rows] == [(1, "2026-01-01"), (2, None)]
    await engine.dispose()


async def test_0004_links_existing_trades_to_positions(tmp_path):
    from alembic import command
    from alembic.config import Config

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'p.db'}")

    def to_0003(conn):
        cfg = Config()
        cfg.set_main_option("script_location", "app/migrations")
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0003")

    async with engine.begin() as conn:
        await conn.run_sync(to_0003)
        await conn.execute(text(
            "INSERT INTO positions (id, symbol, market, side, qty, entry_price, unrealized_pnl, realized_pnl, leverage, "
            "native_protection, opened_at, closed_at) VALUES "
            "(1, 'BTC/USDT', 'spot', 'long', 0.0061, 100, 0, 0, 1, 0, '2026-10-22 09:12:55.393495', '2026-10-23 00:00:05.580000'),"
            # 反手：1 號平倉後立刻開 2 號
            "(2, 'ETH/USDT:USDT', 'futures', 'long', 1, 100, 0, 0, 1, 0, '2026-10-22 10:00:00.002', '2026-10-22 11:00:00.010'),"
            "(3, 'ETH/USDT:USDT', 'futures', 'short', 1, 100, 0, 0, 1, 0, '2026-10-22 11:00:00.030', NULL)"
        ))
        await conn.execute(text(
            "INSERT INTO trades (id, symbol, market, side, intent, price, qty, fee, fee_asset, fee_usdt, realized_pnl, executed_at) VALUES "
            "(1, 'BTC/USDT', 'spot', 'buy', 'open_long', 100, 0.00612, 0, 'BTC', 0.5, 0, '2026-10-22 09:12:55.392069'),"
            "(2, 'BTC/USDT', 'spot', 'sell', 'close_long', 100, 0.0061, 0, 'USDT', 0.5, -1, '2026-10-23 00:00:05.570114'),"
            "(3, 'ETH/USDT:USDT', 'futures', 'buy', 'open_long', 100, 1, 0, 'USDT', 0.1, 0, '2026-10-22 10:00:00.001'),"
            "(4, 'ETH/USDT:USDT', 'futures', 'sell', 'close_long', 100, 1, 0, 'USDT', 0.1, 2, '2026-10-22 11:00:00.005'),"
            "(5, 'ETH/USDT:USDT', 'futures', 'sell', 'open_short', 100, 1, 0, 'USDT', 0.1, 0, '2026-10-22 11:00:00.020')"
        ))
    async with engine.begin() as conn:
        await conn.run_sync(migrate.upgrade)
    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT id, position_id FROM trades ORDER BY id"))).all()
    assert [tuple(r) for r in rows] == [(1, 1), (2, 1), (3, 2), (4, 2), (5, 3)]
    await engine.dispose()


async def test_0013_merges_coins_and_removes_shadows(tmp_path):
    """影子策略刪掉；設定完全相同、只有幣不同的策略合併成一個，舊訊號改指向合併後的策略。"""
    import json

    from alembic import command
    from alembic.config import Config

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'm.db'}")

    def to_0012(conn):
        cfg = Config()
        cfg.set_main_option("script_location", "app/migrations")
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0012")

    vp = json.dumps({"rules": {"x": 1}})
    async with engine.begin() as conn:
        await conn.run_sync(to_0012)
        await conn.execute(text(
            "INSERT INTO strategy_configs (id, name, strategy, symbol, market, interval, params, enabled, mode, "
            "leverage, last_target, last_bar_time, created_at, enabled_at) VALUES "
            f"(1, 'BTC 4h 均線｜+VP', 'rules', 'BTCUSDT', 'futures', '4h', '{vp}', 1, 'live', 5, 'long', 100, '2026-10-01', '2026-10-28'),"
            f"(2, 'ETH 4h 均線｜+VP', 'rules', 'ETHUSDT', 'futures', '4h', '{vp}', 1, 'live', 5, 'flat', 100, '2026-09-01', '2026-10-27'),"
            f"(3, 'BTC 4h 均線｜影子 原版', 'rules', 'BTCUSDT', 'futures', '4h', '{vp}', 1, 'shadow', 5, 'flat', 100, '2026-10-01', NULL),"
            f"(4, 'SOL 4h 均線｜+VP', 'rules', 'SOLUSDT', 'futures', '4h', '{vp}', 1, 'live', 3, NULL, NULL, '2026-10-01', NULL),"
            "(5, 'BTC 15m 急跌', 'vol_dip', 'BTCUSDT', 'futures', '15m', '{}', 0, 'live', 5, NULL, NULL, '2026-10-01', NULL)"
        ))
        await conn.execute(text(
            "INSERT INTO shadow_trades (strategy_id, symbol, market, side, qty, entry_price, entry_bar, entry_time, "
            "entry_fee, exit_fee, pnl) VALUES (3, 'BTCUSDT', 'futures', 'long', 1, 100, 0, '2026-10-01', 0, 0, 0)"
        ))
        await conn.execute(text(
            "INSERT INTO signals (id, received_at, source, strategy, ticker, market, action, target, dedupe_key, "
            "raw_payload, status) VALUES "
            "(1, '2026-10-29', 'strategy', 'ETH 4h 均線｜+VP', 'ETHUSDT', 'futures', 'long', 'long', 'a', '{\"strategy_id\": 2}', 'executed'),"
            "(2, '2026-10-29', 'manual', '', 'BTCUSDT', 'futures', 'long', 'long', 'b', '{}', 'executed')"
        ))
    async with engine.begin() as conn:
        await conn.run_sync(migrate.upgrade)
    async with engine.connect() as conn:
        rows = (await conn.execute(text(
            "SELECT id, name, symbols, states, created_at, enabled_at FROM strategy_configs ORDER BY id"))).all()
        raws = [json.loads(r[0]) for r in (await conn.execute(text("SELECT raw_payload FROM signals ORDER BY id"))).all()]
        tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
    out = {r[0]: (r[1], json.loads(r[2]), json.loads(r[3])) for r in rows}
    # 1、2 合併（槓桿一樣）；影子 3 刪掉；4 槓桿不同、5 策略不同，各自保留
    assert out == {
        1: ("4h 均線｜+VP", ["BTCUSDT", "ETHUSDT"],
            {"BTCUSDT": {"target": "long", "bar_time": 100}, "ETHUSDT": {"target": "flat", "bar_time": 100}}),
        4: ("SOL 4h 均線｜+VP", ["SOLUSDT"], {}),  # 沒有合併的保留原本名稱
        5: ("BTC 15m 急跌", ["BTCUSDT"], {}),
    }
    assert str(rows[0][4])[:10] == "2026-09-01" and str(rows[0][5])[:10] == "2026-10-27"  # 取最早的
    assert raws == [{"strategy_id": 1}, {}]  # 舊訊號改指向合併後的策略，績效不分家
    assert "shadow_trades" not in tables
    await engine.dispose()


async def test_0014_backfills_position_owner(tmp_path):
    """部位補上開倉的策略：開倉那筆成交是策略送的才有，手動開的留空。"""
    from alembic import command
    from alembic.config import Config

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'm.db'}")

    def to_0013(conn):
        cfg = Config()
        cfg.set_main_option("script_location", "app/migrations")
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0013")

    async with engine.begin() as conn:
        await conn.run_sync(to_0013)
        await conn.execute(text(
            "INSERT INTO signals (id, received_at, source, strategy, ticker, market, action, target, dedupe_key, "
            "raw_payload, status) VALUES "
            "(1, '2026-11-01', 'strategy', 's', 'BTCUSDT', 'futures', 'long', 'long', 'a', '{\"strategy_id\": 7}', 'executed'),"
            "(2, '2026-11-01', 'manual', '', 'BTCUSDT', 'futures', 'long', 'long', 'b', '{}', 'executed'),"
            "(3, '2026-11-02', 'manual', '', 'BTCUSDT', 'futures', 'close', 'flat', 'c', '{}', 'executed')"
        ))
        await conn.execute(text(
            "INSERT INTO positions (id, symbol, market, side, qty, entry_price, unrealized_pnl, realized_pnl, leverage, "
            "native_protection, adds, opened_at) VALUES "
            "(1, 'BTC/USDT:USDT', 'futures', 'long', 1, 100, 0, 0, 3, 0, 0, '2026-11-01'),"
            "(2, 'BTC/USDT:USDT', 'futures', 'long', 1, 100, 0, 0, 3, 0, 0, '2026-11-01')"
        ))
        await conn.execute(text(
            "INSERT INTO trades (signal_id, position_id, symbol, market, side, intent, price, qty, fee, fee_asset, "
            "fee_usdt, realized_pnl, executed_at) VALUES "
            "(1, 1, 'BTC/USDT:USDT', 'futures', 'buy', 'open_long', 100, 1, 0, 'USDT', 0, 0, '2026-11-01'),"
            "(3, 1, 'BTC/USDT:USDT', 'futures', 'sell', 'close_long', 100, 1, 0, 'USDT', 0, 0, '2026-11-02'),"
            "(2, 2, 'BTC/USDT:USDT', 'futures', 'buy', 'open_long', 100, 1, 0, 'USDT', 0, 0, '2026-11-01')"
        ))
    async with engine.begin() as conn:
        await conn.run_sync(migrate.upgrade)
    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT id, strategy_id FROM positions ORDER BY id"))).all()
    assert [tuple(r) for r in rows] == [(1, 7), (2, None)]
    await engine.dispose()
