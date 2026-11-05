import pytest

from app.strategies import Candle, build_strategy

P = {"lookback": 20, "vol_mult": 1.5, "window": 6, "tolerance_pct": 1.0, "fail_pct": 2.0, "hold_bars": 5, "trail_atr": 0}


def bars(path, vols=None):
    """path：每根 (最低, 收盤)；開盤 = 前一根收盤、最高 = max(開, 收) + 0.2。"""
    out, prev = [], path[0][1]
    for i, (low, close) in enumerate(path):
        out.append(Candle(i * 14400, prev, max(prev, close) + 0.2, min(low, prev, close), close, (vols or {}).get(i, 10.0)))
        prev = close
    return out


BASE = [(99.5, 100.0)] * 300  # 前 N 根最高 = 100.2


def test_enters_on_first_retest_after_volume_breakout():
    path = BASE + [(100, 103), (102, 104), (100.5, 101.5), (101, 102)] + [(101, 102)] * 10
    t = build_strategy("breakout_retest", P).targets(bars(path, {300: 30.0}))
    assert t[300] == t[301] == "flat"  # 突破當下不追
    assert t[302] == "long"  # 回到突破價 100.2 × 1.01 以內、收盤守住
    assert t[302 + 5] == "flat"  # 持有 5 根


def test_no_entry_without_volume_or_after_failed_breakout():
    path = BASE + [(100, 103), (102, 104), (100.5, 101.5)] + [(101, 102)] * 10
    assert "long" not in build_strategy("breakout_retest", P).targets(bars(path))  # 量不夠：不算突破
    failed = BASE + [(100, 103), (96, 97), (100.5, 101.5)] + [(101, 102)] * 10
    assert "long" not in build_strategy("breakout_retest", P).targets(bars(failed, {300: 30.0}))  # 跌破 2%：放棄


def test_explain_and_validation():
    path = BASE + [(100, 103), (102, 104)]
    ex = build_strategy("breakout_retest", P).explain(bars(path, {300: 30.0}))
    assert "還等" in ex["groups"]["long_entry"]["conditions"][0]["right"]
    with pytest.raises(ValueError):
        build_strategy("breakout_retest", {**P, "hold_bars": 0, "trail_atr": 0})
