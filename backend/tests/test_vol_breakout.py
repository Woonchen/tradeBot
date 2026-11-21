import pytest

from app.strategies import Candle, build_strategy


def flat_then(spikes: dict[int, tuple[float, float]], n=320, base=100.0):
    """平穩的 K 棒（實體 0.2、量 10），spikes[i] = (這根漲多少, 量)；收盤之後維持在新價位。"""
    out, px = [], base
    for i in range(n):
        up, vol = spikes.get(i, (0.2, 10.0))
        o = px
        px = o + up
        out.append(Candle(i * 14400, o, max(o, px) + 0.1, min(o, px) - 0.1, px, vol))
        if i not in spikes:  # 平常是一根漲一根跌，價格不會一直漂
            px = o
    return out


P = {"body_atr": 2.0, "vol_mult": 2.0, "vol_len": 20, "atr_len": 14, "trend_len": 200, "hold_bars": 30, "trail_atr": 0}


def test_entry_needs_big_body_volume_and_trend():
    c = flat_then({300: (5.0, 50.0)})
    t = build_strategy("vol_breakout", P).targets(c)
    assert t[299] == "flat" and t[300] == "long"
    # 量不夠
    assert build_strategy("vol_breakout", P).targets(flat_then({300: (5.0, 15.0)}))[300] == "flat"
    # 實體不夠（ATR 大約 0.4）
    assert build_strategy("vol_breakout", P).targets(flat_then({300: (0.5, 50.0)}))[300] == "flat"
    # 在 SMA200 之下：先跌一大段，再出現同樣的大陽線
    down = flat_then({250: (-30.0, 10.0), 300: (5.0, 50.0)})  # SMA200 還有一大半是下跌前的價格
    assert build_strategy("vol_breakout", P).targets(down)[300] == "flat"
    assert build_strategy("vol_breakout", {**P, "trend_len": 0}).targets(down)[300] == "long"


def test_time_exit_after_hold_bars():
    c = flat_then({250: (5.0, 50.0)})
    t = build_strategy("vol_breakout", P).targets(c)
    assert t[250] == "long" and t[279] == "long" and t[280] == "flat"  # 進場後第 30 根收盤出場


def test_trailing_atr_exit():
    # 突破後先再漲，然後跌回去：最高收盤 − 3×ATR 被跌破就出場
    c = flat_then({250: (5.0, 50.0), 251: (3.0, 10.0), 260: (-4.0, 10.0)})
    t = build_strategy("vol_breakout", {**P, "hold_bars": 0, "trail_atr": 3}).targets(c)
    assert t[259] == "long" and t[260] == "flat"
    assert build_strategy("vol_breakout", {**P, "hold_bars": 0, "trail_atr": 20}).targets(c)[260] == "long"


def test_causal_and_explain():
    c = flat_then({250: (5.0, 50.0), 290: (6.0, 60.0)})
    s = build_strategy("vol_breakout", {**P, "trail_atr": 4})
    full = s.targets(c)
    assert all(s.targets(c[:k]) == full[:k] for k in (251, 270, 291, 310))
    ex = s.explain(c[:260])
    assert ex["groups"]["long_entry"]["met"] is False and len(ex["groups"]["long_exit"]["conditions"]) == 2
    assert ex["groups"]["long_exit"]["conditions"][0]["left_value"] == 9  # 第 250 根進場，到 259 持有 9 根


def test_needs_an_exit():
    with pytest.raises(ValueError, match="出場"):
        build_strategy("vol_breakout", {**P, "hold_bars": 0, "trail_atr": 0})


def test_vol_dip_buys_big_red_candles_and_exits_on_time():
    D = {"body_atr": 3.0, "vol_mult": 2.0, "vol_len": 20, "atr_len": 14, "trend_len": 0, "hold_bars": 8, "trail_atr": 0}
    c = flat_then({250: (-5.0, 50.0)})
    t = build_strategy("vol_dip", D).targets(c)
    assert t[249] == "flat" and t[250] == "long" and t[257] == "long" and t[258] == "flat"
    # 大陽線不會觸發、量不夠也不會
    assert "long" not in build_strategy("vol_dip", D).targets(flat_then({250: (5.0, 50.0)}))
    assert "long" not in build_strategy("vol_dip", D).targets(flat_then({250: (-5.0, 15.0)}))
    # 動能突破反過來：大陰線不觸發
    assert "long" not in build_strategy("vol_breakout", {**P, "trend_len": 0}).targets(c)
    ex = build_strategy("vol_dip", D).explain(c[:251])
    assert ex["groups"]["long_entry"]["conditions"][0]["left"] == "K 棒實體（開盤 − 收盤）"


def btc_points(n, start_px, step):
    """n 根 BTC 4h：(收盤時間, 收盤)，每根變動 step。"""
    return [((i + 1) * 14400, start_px + i * step) for i in range(n)]


def test_btc_trend_gate_blocks_entry_in_bear_regime():
    from app.strategies.market_filter import EXT_KEY

    c = flat_then({300: (5.0, 50.0)})
    gated = {**P, "btc_trend_len": 200}
    up = build_strategy("vol_breakout", gated)
    up.ext = {EXT_KEY: btc_points(320, 50_000, 10)}  # 一路漲：收盤 > SMA200
    assert up.targets(c)[300] == "long"
    down = build_strategy("vol_breakout", gated)
    down.ext = {EXT_KEY: btc_points(320, 50_000, -10)}  # 一路跌：收盤 < SMA200
    assert down.targets(c)[300] == "flat"
    # 沒載入 BTC 資料：不進場
    assert build_strategy("vol_breakout", gated).targets(c)[300] == "flat"
    # 不開過濾就跟原本一樣
    assert build_strategy("vol_breakout", P).targets(c)[300] == "long"


def test_btc_trend_uses_only_closed_btc_bars():
    from app.strategies.market_filter import btc_trend_at

    c = [Candle(i * 300, 1, 1, 1, 1, 1) for i in range(5)]  # 5m K 棒，收盤在 300, 600, …
    pts = [(300, 10.0), (600, 20.0), (1200, 30.0)]
    got = btc_trend_at(pts, c, 1)
    assert [g and g[0] for g in got] == [10.0, 20.0, 20.0, 30.0, 30.0]  # 收盤 900 時只看得到 600 那根
    stale = btc_trend_at([(300, 10.0)], [Candle(40_000, 1, 1, 1, 1, 1), Candle(40_300, 1, 1, 1, 1, 1)], 1)
    assert stale == [None, None]  # BTC 資料舊超過 8 小時


def test_explain_shows_btc_condition():
    from app.strategies.market_filter import EXT_KEY

    s = build_strategy("vol_breakout", {**P, "btc_trend_len": 200})
    s.ext = {EXT_KEY: btc_points(320, 50_000, -10)}
    rows = s.explain(flat_then({300: (5.0, 50.0)})[:301])["groups"]["long_entry"]["conditions"]
    assert rows[-1]["left"] == "BTC 4h 收盤" and rows[-1]["ok"] is False


def test_attach_btc_resolves_btc_and_loads_closes():
    import asyncio

    from app.strategies.market_filter import EXT_KEY, attach_btc

    class FakeAdapter:
        async def resolve_symbol(self, raw):
            assert raw == "BTCUSDT"  # 跟策略的幣種寫法一樣，交易所才認得
            return "BTC/USDT:USDT"

        async def fetch_ohlcv(self, symbol, interval, limit, since=None):
            if since > 1_000_000 * 1000:
                return []
            return [[t * 1000, 1, 1, 1, 100 + t // 14400, 1] for t in range(0, 14400 * 5, 14400)]

    s = build_strategy("vol_breakout", {**P, "btc_trend_len": 200})
    asyncio.run(attach_btc([s, build_strategy("vol_breakout", P)], FakeAdapter(), 0))
    assert s.ext[EXT_KEY][:2] == [(14400, 100.0), (28800, 101.0)]  # (收盤時間, 收盤)
