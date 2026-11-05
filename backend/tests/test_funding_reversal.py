from app.strategies import Candle, build_strategy

H4 = 14400


def bars(n=40):
    return [Candle(i * H4, 100, 101, 99, 100, 10) for i in range(n)]


def strat(rates, **p):
    s = build_strategy("funding_reversal", {"funding_below": -0.05, "hold_bars": 5, **p})
    s.ext = {"funding_rate": rates}
    return s


def test_enters_when_funding_is_negative_and_close_breaks_prior_high():
    cs = bars()
    cs[20] = Candle(20 * H4, 100, 103, 99.5, 102, 10)  # 收盤 102 > 前一根最高 101
    # 結算剛好在第 20 根收盤那一刻：還不能用（收盤之前的才算）
    assert "long" not in strat([(21 * H4, -0.2)]).targets(cs)
    t = strat([(20 * H4 + 100, -0.2)]).targets(cs)
    assert t[19] == "flat" and t[20] == "long" and t[24] == "long" and t[25] == "flat"  # 持有 5 根
    assert "long" not in strat([(20 * H4 + 100, -0.01)]).targets(cs)  # 費率不夠負
    plain = bars()
    assert "long" not in strat([(20 * H4 + 100, -0.2)]).targets(plain)  # 沒突破


def test_needs_funding_data_and_explains():
    s = strat([])
    assert s.external_needs() == {"funding_rate"}
    ex = s.explain(bars())
    assert ex["groups"]["long_entry"]["conditions"][0]["left_value"] is None
