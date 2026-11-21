import math
import random

import pytest

from app.strategies import Candle, build_strategy

M5 = 300
P = {"window": 50, "z_enter": 1.5, "z_exit": 0.5, "drop_sd": 4.0, "hold_bars": 10}


def path(n, drift, crash_at=(), seed=1):
    """隨機漫步（每根波動 0.1%）+ 每根 drift；crash_at 那幾根跌 3%。"""
    random.seed(seed)
    px, out = 100.0, []
    for i in range(n):
        o = px
        px = o * math.exp(drift + random.gauss(0, 0.001) - (0.03 if i in crash_at else 0))
        out.append(Candle(i * M5, o, max(o, px), min(o, px), px, 1.0))
    return out


def test_buys_sharp_drop_only_in_uptrend_and_holds():
    up = path(300, 0.002, crash_at={250})  # 50 根累積 +10%，急跌 3% 後仍在上漲趨勢
    t = build_strategy("trend_dip", P).targets(up)
    assert t[249] == "flat" and t[250] == "long" and t[259] == "long" and t[260] == "flat"
    flat = path(300, 0.0, crash_at={250})
    assert "long" not in build_strategy("trend_dip", P).targets(flat)  # 沒有趨勢：不進場
    assert "long" not in build_strategy("trend_dip", P).targets(path(300, 0.002))  # 沒有急跌：不進場


def test_new_signal_while_holding_restarts_hold():
    t = build_strategy("trend_dip", P).targets(path(300, 0.002, crash_at={240, 245}))
    assert t[240] == "long" and t[254] == "long" and t[255] == "flat"


def test_hysteresis_keeps_trend_until_z_falls_below_exit():
    from app.strategies.trend_dip import regime_series

    closes = [100 * math.exp(0.001 * i) for i in range(100)] + [100 * math.exp(0.1)] * 100
    z, reg, *_ = regime_series(closes, 50, 1.5, 0.5)
    # 停止上漲後 z 一路下降：在 1.5 和 0.5 之間仍算上漲趨勢，跌破 0.5 才離開
    i_mid = next(i for i in range(100, 200) if z[i] is not None and 0.5 < z[i] < 1.5)
    assert reg[i_mid] == 1
    assert reg[-1] == 0


def test_causal_explain_and_validation():
    c = path(300, 0.002, crash_at={250})
    s = build_strategy("trend_dip", P)
    full = s.targets(c)
    assert all(s.targets(c[:k]) == full[:k] for k in (200, 251, 261, 300))
    ex = s.explain(c[:251])
    assert ex["groups"]["long_entry"]["met"] and "long_exit" in ex["groups"]
    with pytest.raises(ValueError):
        build_strategy("trend_dip", {**P, "z_exit": 2.0})
