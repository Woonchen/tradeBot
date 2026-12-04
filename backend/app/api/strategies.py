import asyncio
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..engine.executor import Executor
from ..engine.risk import ORDER_FIELDS, load_bot_settings, order_rules
from ..engine.sizing import vol_weights
from ..exchange.base import UnknownSymbol, normalize_ticker
from ..engine.performance import OwnerStats, attribute, names_from_signals, owner_label
from ..models import Position, Signal, StrategyConfig, Trade, utcnow
from ..strategies import INTERVAL_SECONDS, REGISTRY, build_strategy
from ..strategies.backtest import run_backtest
from ..strategies.portfolio import Leg, run_portfolio
from ..strategies.history import fetch_candles
from ..strategies.market_filter import attach_btc
from .deps import get_executor, require_user

router = APIRouter(prefix="/api/strategies", tags=["strategies"], dependencies=[Depends(require_user)])


PYRAMID_FIELDS = ("pyramid_atr", "pyramid_max", "pyramid_frac")


class PyramidFields(BaseModel):
    """加碼：持倉中價格往有利方向每走 pyramid_atr 個 ATR 加一份（首筆 × pyramid_frac），最多 pyramid_max 次。
    三個一起填才啟用；全部留空 = 不加碼。"""
    pyramid_atr: float | None = Field(None, gt=0, le=50)
    pyramid_max: int | None = Field(None, ge=1, le=10)
    pyramid_frac: float | None = Field(None, gt=0, le=5)

    @model_validator(mode="after")
    def _all_or_none(self):
        filled = [getattr(self, f) is not None for f in PYRAMID_FIELDS]
        if any(filled) and not all(filled):
            raise ValueError("加碼的間距、次數、份量要一起填（全部留空 = 不加碼）")
        return self

    def pyramid_kwargs(self) -> dict:
        """給 run_backtest 的參數。"""
        if self.pyramid_atr is None:
            return {}
        return {"pyramid_atr": self.pyramid_atr, "pyramid_max": self.pyramid_max, "pyramid_frac": self.pyramid_frac}


class StrategyBody(PyramidFields):
    name: str = Field(min_length=1, max_length=64)
    strategy: str
    symbols: list[str] = Field(min_length=1, max_length=50)  # 套用到哪些幣，每個幣各自判斷、各自持倉
    market: Literal["spot", "futures"]
    interval: str
    params: dict = {}
    enabled: bool = False
    enter_on_enable: bool = False  # 啟用後第一次判斷就照目前判斷進場
    # CPI／非農公布前 30 分鐘平倉、公布後 1 小時內不進場（見 engine/macro.py）；沒送 = 新增時關、修改時維持原本的設定
    macro_blackout: bool | None = None
    # 這個策略自己的下單規則；None = 沿用「設定」頁（限制跟設定頁一樣）
    size_mode: Literal["fixed", "percent", "equity", "vol"] | None = None  # vol = 波動目標，size_value 是目標年化波動 %
    size_value: float | None = Field(None, gt=0)
    leverage: int | None = Field(None, ge=1, le=125)
    stop_loss_pct: float | None = Field(None, ge=0, lt=100)
    take_profit_pct: float | None = Field(None, ge=0, le=1000)

    @field_validator("symbols")
    @classmethod
    def _tickers(cls, v: list[str]) -> list[str]:
        out = []
        for raw in v:
            t = normalize_ticker(raw)
            if not 2 <= len(t) <= 40:
                raise ValueError(f"交易對格式不對：{raw}")
            if t not in out:  # 重複的只留一個，順序照輸入
                out.append(t)
        return out


class BacktestBody(PyramidFields):
    strategy: str
    symbol: str
    market: Literal["spot", "futures"]
    interval: str
    params: dict = {}
    bars: int = Field(1000, ge=50, le=20000)
    enter_on_enable: bool = False  # 回測起點就照當下判斷進場（對應策略的同名設定）
    macro_blackout: bool = False  # 照策略的「總經避開」設定回測
    compare_earlier: bool = False  # 同時回測緊接在前、一樣長的期間（驗證策略不是只適合最近的行情）
    n_coins: int = Field(1, ge=1, le=50)  # 策略套用到幾個幣（波動目標的權重要除以幣數）
    size_mode: Literal["fixed", "percent", "equity", "vol"] | None = None
    size_value: float | None = Field(None, gt=0)
    leverage: int | None = Field(None, ge=1, le=125)
    start_equity: float = Field(10_000, gt=0)
    # 沒填就用「設定」頁的全域停損停利（實際下單也會套用）；0 = 不設
    stop_loss_pct: float | None = Field(None, ge=0, lt=100)
    take_profit_pct: float | None = Field(None, ge=0, le=1000)


async def _check_settings(body: StrategyBody | BacktestBody) -> None:
    if body.interval not in INTERVAL_SECONDS:
        raise HTTPException(422, f"週期必須是 {list(INTERVAL_SECONDS)} 之一")
    if body.size_mode == "vol":
        if body.size_value is None or not 1 <= body.size_value <= 1000:
            raise HTTPException(422, "波動目標要填目標年化波動 1～1000（%）")
        if getattr(body, "pyramid_atr", None) is not None:
            raise HTTPException(422, "波動目標會自己調整部位大小，不能同時設定加碼")
    try:
        build_strategy(body.strategy, body.params)
    except ValueError as e:
        raise HTTPException(422, str(e))


async def _resolve(ex: Executor, market: str, ticker: str) -> str:
    try:
        return await ex.market_data[market].resolve_symbol(ticker)
    except UnknownSymbol:
        raise HTTPException(422, f"找不到交易對 {ticker}（{market}）")


async def _validate(body: BacktestBody, ex: Executor) -> str:
    await _check_settings(body)
    return await _resolve(ex, body.market, body.symbol)


async def _validate_config(body: StrategyBody, ex: Executor) -> None:
    await _check_settings(body)
    for t in body.symbols:
        await _resolve(ex, body.market, t)


async def _check_shared_symbols(s: AsyncSession, body: StrategyBody, config_id: int | None = None):
    """好幾個啟用中的合約策略跑同一個幣時，槓桿要一樣。

    每個策略在同一個幣上有自己的部位，但交易所上同一個交易對只有一個槓桿設定，
    槓桿不同時後開的部位會被迫用先開的槓桿，跟回測不一樣。
    """
    if not body.enabled or body.market != "futures":
        return
    bot = await load_bot_settings(s)
    lev = body.leverage or bot.leverage
    q = select(StrategyConfig).where(StrategyConfig.enabled.is_(True), StrategyConfig.market == body.market)
    for other in (await s.scalars(q)).all():
        clash = [t for t in body.symbols if t in other.symbols]
        other_lev = other.leverage or bot.leverage
        if other.id != config_id and clash and other_lev != lev:
            raise HTTPException(
                409,
                f"「{other.name}」也在 {'、'.join(clash)} 上啟用，槓桿是 {other_lev} 倍，這個策略是 {lev} 倍。"
                "同一個幣在交易所上只有一個槓桿設定，跑同一個幣的策略槓桿要一樣",
            )


def _runner(request: Request):
    return request.app.state.strategy_runner


@router.get("/catalog")
async def catalog():
    return [cls.describe() for cls in REGISTRY.values()]


@router.get("/performance")
async def performance(s: AsyncSession = Depends(get_session), ex: Executor = Depends(get_executor)):
    """每個策略的實際成交績效（部位由誰開倉就算誰的，見 engine/performance.py）。"""
    trades = (await s.scalars(select(Trade).order_by(Trade.executed_at, Trade.id))).all()
    sig_ids = {t.signal_id for t in trades if t.signal_id}
    signals = {x.id: x for x in (await s.scalars(select(Signal).where(Signal.id.in_(sig_ids)))).all()} if sig_ids else {}
    pos_ids = {t.position_id for t in trades if t.position_id}
    positions = {p.id: p for p in (await s.scalars(select(Position).where(Position.id.in_(pos_ids)))).all()} if pos_ids else {}
    stats = attribute(list(trades), signals, positions)
    unrealized = {(p.symbol, p.market): p.unrealized_pnl
                  for p in (await s.scalars(select(Position).where(Position.closed_at.is_(None)))).all()}

    def summary(owner) -> dict:
        out = stats.pop(owner, OwnerStats()).summary()  # 還沒有成交的策略也列出來
        for o in out["open"]:
            o["unrealized"] = unrealized.get((o["symbol"], o["market"]))
        return out

    configs = (await s.scalars(select(StrategyConfig).order_by(StrategyConfig.id))).all()
    result = [{"config": c.to_dict(), **summary(("strategy", c.id))} for c in configs]
    old_names = names_from_signals(signals)
    others = [{"label": owner_label(owner, {}, old_names), **summary(owner)} for owner in sorted(stats, key=str)]
    return {"strategies": result, "others": others}


@router.get("/checks")
async def checks(request: Request):
    """啟用中策略最後一根 K 棒的各條件狀態，{策略 id: {幣: 狀態}}（策略執行時算好的；後端重啟後要等第一次判斷）。"""
    out: dict[str, dict] = {}
    for (cid, ticker), v in _runner(request).checks.items():
        out.setdefault(str(cid), {})[ticker] = v
    return out


@router.get("")
async def list_configs(s: AsyncSession = Depends(get_session)):
    return [c.to_dict() for c in (await s.scalars(select(StrategyConfig).order_by(StrategyConfig.id))).all()]


@router.post("")
async def create_config(body: StrategyBody, s: AsyncSession = Depends(get_session), ex: Executor = Depends(get_executor)):
    await _validate_config(body, ex)
    await _check_shared_symbols(s, body)
    if body.macro_blackout is None:
        body.macro_blackout = False
    cfg = StrategyConfig(**body.model_dump(), states={})
    if cfg.enabled:
        cfg.enabled_at = utcnow()
    s.add(cfg)
    await s.commit()
    await ex.bus.emit("strategy", cfg.to_dict(), category="system",
                      message=f"新增策略「{cfg.name}」（{cfg.strategy} {'、'.join(cfg.symbols)} {cfg.market} {cfg.interval}）"
                      + ("，已啟用" if cfg.enabled else ""))
    return cfg.to_dict()


@router.put("/{config_id}")
async def update_config(
    config_id: int, body: StrategyBody, request: Request,
    s: AsyncSession = Depends(get_session), ex: Executor = Depends(get_executor),
):
    cfg = await s.get(StrategyConfig, config_id)
    if not cfg:
        raise HTTPException(404)
    await _validate_config(body, ex)
    await _check_shared_symbols(s, body, config_id)
    if body.macro_blackout is None:
        body.macro_blackout = cfg.macro_blackout
    # 只改名稱、開關、幣種或下單金額不算改了判斷邏輯，不必重新開始觀察（新加的幣從頭觀察，其他幣照舊）
    changed_logic = any(
        getattr(cfg, k) != v
        for k, v in body.model_dump(exclude={"name", "enabled", "symbols", "macro_blackout", *ORDER_FIELDS, *PYRAMID_FIELDS}).items()
    )
    turned_on = body.enabled and not cfg.enabled
    changes = describe_changes(cfg, body)
    for k, v in body.model_dump().items():
        setattr(cfg, k, v)
    if changed_logic or turned_on:
        # 參數改了或重新啟用：重新觀察，等「之後」判斷改變才下單，不會立刻進場
        cfg.states = {}
        if cfg.enabled:  # 從現在開始觀察，「實際績效」的回測同期間從這裡算起
            cfg.enabled_at = utcnow()
    else:  # 拿掉的幣不再記狀態，錯誤訊息也一起清掉
        cfg.states = {t: {**st, "error": None} for t, st in (cfg.states or {}).items() if t in cfg.symbols}
    cfg.last_error = None
    await s.commit()
    _runner(request).reset(cfg.id)
    await ex.bus.emit("strategy", cfg.to_dict(), category="system",
                      message=f"策略「{cfg.name}」已更新" + ("（啟用中）" if cfg.enabled else "（已停用）")
                      + ("：" + "、".join(changes) if changes else "：沒有變更"))
    return cfg.to_dict()


# 操作紀錄裡顯示的欄位名稱，順序就是紀錄的順序
CHANGE_LABELS = {
    "name": "名稱", "enabled": "開關", "strategy": "策略", "symbols": "幣種", "market": "市場",
    "interval": "週期", "params": "參數", "enter_on_enable": "啟用時立即進場", "size_mode": "金額方式",
    "size_value": "金額", "leverage": "槓桿", "stop_loss_pct": "停損", "take_profit_pct": "停利",
    "pyramid_atr": "加碼間距", "pyramid_max": "加碼次數", "pyramid_frac": "加碼份量",
    "macro_blackout": "CPI／非農避開",
}
_WORDS = {
    "market": {"spot": "現貨", "futures": "合約"},
    "size_mode": {"fixed": "固定金額", "percent": "可用資金 %", "equity": "總權益 %", "vol": "波動目標"},
    "enabled": {True: "啟用", False: "停用"}, "enter_on_enable": {True: "開", False: "關"},
    "macro_blackout": {True: "開", False: "關"},
}


def _show(field: str, v) -> str:
    if v is None:
        return "不加碼" if field in PYRAMID_FIELDS else "照設定頁"
    if field == "symbols":
        return "、".join(t.removesuffix("USDT") for t in v)
    if field in _WORDS:
        return _WORDS[field].get(v, str(v))
    if isinstance(v, float):
        v = f"{v:g}"
    return {"leverage": f"{v} 倍", "stop_loss_pct": f"{v}%", "take_profit_pct": f"{v}%", "pyramid_atr": f"{v} ATR",
            "pyramid_max": f"{v} 次", "pyramid_frac": f"{v} 份"}.get(field, str(v))


def describe_changes(cfg: StrategyConfig, body: StrategyBody) -> list[str]:
    """這次修改了哪些欄位，例如「市場 現貨 → 合約」；參數太長，只寫「參數已修改」。"""
    new = body.model_dump()
    out = []
    for field, label in CHANGE_LABELS.items():
        old, val = getattr(cfg, field), new[field]
        if old == val:
            continue
        out.append(f"{label}已修改" if field == "params" else f"{label} {_show(field, old)} → {_show(field, val)}")
    return out


@router.delete("/{config_id}")
async def delete_config(config_id: int, s: AsyncSession = Depends(get_session), ex: Executor = Depends(get_executor)):
    cfg = await s.get(StrategyConfig, config_id)
    if not cfg:
        raise HTTPException(404)
    await s.delete(cfg)
    await s.commit()
    await ex.bus.emit("strategy", None, category="system", message=f"刪除策略「{cfg.name}」（既有持倉不會自動平倉）")
    return {"ok": True}


def _sizing(body: "BacktestBody", bot) -> dict:
    """回測的下單規則：沒填的用「設定」頁（實際下單也是用這些）。"""
    return {
        "market": body.market,
        "size_mode": body.size_mode or bot.size_mode,
        "size_value": body.size_value or bot.size_value,
        "n_coins": body.n_coins,
        "leverage": body.leverage or bot.leverage,
        "start_equity": body.start_equity,
        "stop_loss_pct": bot.stop_loss_pct if body.stop_loss_pct is None else body.stop_loss_pct,
        "take_profit_pct": bot.take_profit_pct if body.take_profit_pct is None else body.take_profit_pct,
    }


async def _attach(request: Request, strategies: list, symbol: str) -> None:
    """規則用到恐懼貪婪、資金費率時，先把資料載入策略（同一份資料只抓一次）。"""
    sentiment = getattr(request.app.state, "sentiment", None)
    if sentiment is None:
        return
    # 只有條件組合器有 external_needs；其他內建策略不用外部資料
    first = next((st for st in strategies if hasattr(st, "external_needs") and st.external_needs()), None)
    if first is None:
        return
    await sentiment.attach(first, symbol)
    for st in strategies:
        st.ext = first.ext


async def _funding(request: Request, market: str, symbol: str) -> dict:
    """合約回測要扣的歷史資金費率；現貨或拿不到資料時不扣（結果會標示 funding_included）。"""
    sentiment = getattr(request.app.state, "sentiment", None)
    if market != "futures" or sentiment is None:
        return {}
    return {"funding": await sentiment.funding_series(symbol)}


@router.post("/backtest")
async def backtest(
    body: BacktestBody, request: Request, s: AsyncSession = Depends(get_session), ex: Executor = Depends(get_executor),
):
    symbol = await _validate(body, ex)
    bot = await load_bot_settings(s)
    strat = build_strategy(body.strategy, body.params)
    await _attach(request, [strat], body.symbol)
    n, warm = body.bars, strat.warmup  # 每段前面多抓 warm 根讓指標穩定，不計入結果
    candles = await fetch_candles(
        ex.market_data[body.market], symbol, body.interval, n * (2 if body.compare_earlier else 1) + warm,
    )
    recent = candles[-(n + warm):]
    recent_warm = max(0, len(recent) - n)  # 上市不久的幣，歷史不夠就少暖一點
    if candles:
        await attach_btc([strat], ex.market_data[body.market], candles[0].time)
    if len(recent) - recent_warm < 50:
        raise HTTPException(422, "歷史 K 線不足")
    sizing = _sizing(body, bot)
    follow = {"follow_initial": body.enter_on_enable, "macro_blackout": body.macro_blackout,
              **await _funding(request, body.market, body.symbol)}
    res = run_backtest(strat, recent, warmup=recent_warm, **sizing, **follow, **body.pyramid_kwargs())
    earlier = None
    if body.compare_earlier and len(candles) >= 2 * n + warm:
        earlier = run_backtest(strat, candles[-(2 * n + warm):-n], warmup=warm, **sizing, **follow,
                               **body.pyramid_kwargs()).stats
    return {
        "symbol": symbol,
        "params": strat.p,
        "sizing": sizing,
        "warmup": recent_warm,
        "candles": [c.__dict__ for c in recent[recent_warm:]],
        # 策略用到的指標（跟判斷同一份計算），跟 candles 對齊
        "plots": [{**p, "values": p["values"][recent_warm:]} for p in strat.plots(recent)],
        "trades": res.trades,
        "equity": res.equity,
        "stats": res.stats,
        # 要求了但歷史不夠時是 None，前端會說明
        "earlier": earlier,
    }


# ---------------------------------------------------------------------------- 投資組合回測
class PortfolioBody(BaseModel):
    ids: list[int] | None = None  # 沒給 = 所有啟用中的策略
    bars: int = Field(3000, ge=100, le=20000)  # 每個策略各自週期的 K 棒數
    start_equity: float = Field(10_000, gt=0)
    breaker: bool = True  # 照「設定」頁的回撤熔斷
    # 只用在這次回測、統一套到所有策略（不改策略本身）；沒填的照各策略自己的下單規則
    size_mode: Literal["fixed", "percent", "equity"] | None = None
    size_value: float | None = Field(None, gt=0)
    leverage: int | None = Field(None, ge=1, le=125)


_portfolio_lock = asyncio.Lock()


def _pyramid(cfg: StrategyConfig) -> dict:
    if cfg.pyramid_atr is None:
        return {}
    return {"pyramid_atr": cfg.pyramid_atr, "pyramid_max": cfg.pyramid_max or 0, "pyramid_frac": cfg.pyramid_frac or 0.5}


@router.post("/portfolio-backtest")
async def portfolio_backtest(
    body: PortfolioBody, request: Request, s: AsyncSession = Depends(get_session), ex: Executor = Depends(get_executor),
):
    """多個策略共用一個帳戶一起回測：部位大小照各自的下單規則、以當下的共用權益計算（見 strategies/portfolio.py）。"""
    q = select(StrategyConfig).order_by(StrategyConfig.id)
    q = q.where(StrategyConfig.id.in_(body.ids)) if body.ids else q.where(StrategyConfig.enabled.is_(True))
    configs = (await s.scalars(q)).all()
    if not configs:
        raise HTTPException(422, "沒有可以回測的策略")
    if sum(len(c.symbols) for c in configs) > 40:
        raise HTTPException(422, "一次最多 40 個（策略 × 幣）")
    bot = await load_bot_settings(s)
    async with _portfolio_lock:
        legs = []
        for cfg, ticker in [(c, t) for c in configs for t in c.symbols]:
            strat = build_strategy(cfg.strategy, cfg.params)
            await _attach(request, [strat], ticker)
            symbol = await ex.market_data[cfg.market].resolve_symbol(ticker)
            candles = await fetch_candles(ex.market_data[cfg.market], symbol, cfg.interval, body.bars + strat.warmup)
            if candles:
                await attach_btc([strat], ex.market_data[cfg.market], candles[0].time)
            warm = max(0, len(candles) - body.bars)
            if len(candles) - warm < 50:
                raise HTTPException(422, f"「{cfg.name}」{ticker} 歷史 K 線不足")
            rules = order_rules(bot, cfg)
            for f in ("size_mode", "size_value", "leverage"):
                if getattr(body, f) is not None:
                    setattr(rules, f, getattr(body, f))
            # 每筆部位價值固定 1 USDT：得到「每 1 USDT」的淨損益，部位大小交給 run_portfolio 依共用帳戶計算
            res = run_backtest(
                strat, candles, market=cfg.market, size_mode="fixed", size_value=1, leverage=1, start_equity=1e9,
                warmup=warm, stop_loss_pct=rules.stop_loss_pct, take_profit_pct=rules.take_profit_pct,
                follow_initial=cfg.enter_on_enable, macro_blackout=cfg.macro_blackout,
                **await _funding(request, cfg.market, ticker),
                **_pyramid(cfg),
            )
            weights = None
            if rules.size_mode == "vol":  # 進場那根開盤用前一根收盤的權重
                ws = vol_weights([c.close for c in candles], INTERVAL_SECONDS[cfg.interval], rules.size_value, len(cfg.symbols))
                weights = {candles[i].time: ws[i - 1] for i in range(1, len(candles)) if ws[i - 1]}
            legs.append(Leg(cfg.id, cfg.name, ticker, cfg.market, rules.size_mode, rules.size_value,
                            rules.leverage, candles[warm:], res.trades, cfg.pyramid_frac or 0.5, weights))
        out = run_portfolio(legs, start_equity=body.start_equity, max_open=bot.max_open_positions,
                            max_drawdown_pct=bot.max_drawdown_pct if body.breaker else 0)
    return {"stats": out.stats, "equity": out.equity,
            "legs": [{**x, "size_mode": lg.size_mode, "size_value": lg.size_value, "leverage": lg.leverage}
                     for x, lg in zip(out.legs, legs)],
            "rules": {"max_open_positions": bot.max_open_positions,
                      "max_drawdown_pct": bot.max_drawdown_pct if body.breaker else 0}}


# ---------------------------------------------------------------------------- 參數掃描
MAX_SWEEP_CELLS = 100
_sweep_lock = asyncio.Lock()  # 一次只跑一個掃描，避免同時吃滿 CPU


class SweepAxis(BaseModel):
    param: str
    values: list[float] = Field(min_length=1, max_length=25)


class SweepBody(BacktestBody):
    bars: int = Field(5000, ge=50, le=20000)
    compare_earlier: bool = True
    x: SweepAxis
    y: SweepAxis | None = None


def _brief(st: dict) -> dict:
    keys = ("total_return", "profit_factor", "max_drawdown", "trades", "win_rate", "buy_hold_return", "from", "to",
            "funding", "funding_included")
    return {k: st[k] for k in keys}


@router.post("/sweep")
async def sweep(
    body: SweepBody, request: Request, s: AsyncSession = Depends(get_session), ex: Executor = Depends(get_executor),
):
    """參數穩健性：一個或兩個數字參數的每個組合，在最近與更早兩段期間各回測一次。

    好的參數應該落在一片「附近也都不錯」的區域；只有單一數值特別好、旁邊都差，多半是運氣。
    """
    symbol = await _validate(body, ex)
    specs = {p.name: p for p in REGISTRY[body.strategy].params}
    axes = [a for a in (body.x, body.y) if a]
    for a in axes:
        spec = specs.get(a.param)
        if spec is None or spec.type not in ("int", "float"):
            raise HTTPException(422, f"「{a.param}」不是可以掃描的數字參數")
    if body.y and body.y.param == body.x.param:
        raise HTTPException(422, "兩個軸不能是同一個參數")
    ys = body.y.values if body.y else [None]
    if len(body.x.values) * len(ys) > MAX_SWEEP_CELLS:
        raise HTTPException(422, f"組合太多（最多 {MAX_SWEEP_CELLS} 個），請縮小範圍或加大間距")

    def cast(name: str, v: float):
        return int(round(v)) if specs[name].type == "int" else v

    # 先建出每一格的策略；參數彼此衝突（例如快線 ≥ 慢線）的格子標成錯誤
    grid: list[list[tuple]] = []
    for yv in ys:
        row = []
        for xv in body.x.values:
            params = {**body.params, body.x.param: cast(body.x.param, xv)}
            if body.y:
                params[body.y.param] = cast(body.y.param, yv)
            try:
                row.append((build_strategy(body.strategy, params), None))
            except ValueError as e:
                row.append((None, str(e)))
        grid.append(row)
    valid = [st for row in grid for st, _ in row if st]
    if not valid:
        raise HTTPException(422, "所有組合的參數都不合法")
    await _attach(request, valid, body.symbol)

    if _sweep_lock.locked():
        raise HTTPException(429, "已經有一個參數掃描在跑，請等它完成")
    async with _sweep_lock:
        bot = await load_bot_settings(s)
        sizing = _sizing(body, bot)
        follow = {"follow_initial": body.enter_on_enable, "macro_blackout": body.macro_blackout,
              **await _funding(request, body.market, body.symbol)}
        n, warm = body.bars, max(st.warmup for st in valid)
        candles = await fetch_candles(ex.market_data[body.market], symbol, body.interval, n * (2 if body.compare_earlier else 1) + warm)
        recent = candles[-(n + warm):]
        recent_warm = max(0, len(recent) - n)
        if len(recent) - recent_warm < 50:
            raise HTTPException(422, "歷史 K 線不足")
        earlier = candles[-(2 * n + warm):-n] if body.compare_earlier and len(candles) >= 2 * n + warm else None
        if candles:
            await attach_btc(valid, ex.market_data[body.market], candles[0].time)

        def run_all():  # 在另一個執行緒跑，回測期間即時行情與策略執行不會卡住
            out = []
            for row in grid:
                cells = []
                for st, err in row:
                    if st is None:
                        cells.append({"error": err})
                        continue
                    r = run_backtest(st, recent, warmup=recent_warm, **sizing, **follow, **body.pyramid_kwargs()).stats
                    e = run_backtest(st, earlier, warmup=warm, **sizing, **follow, **body.pyramid_kwargs()).stats if earlier else None
                    cells.append({"recent": _brief(r), "earlier": _brief(e) if e else None})
                out.append(cells)
            return out

        cells = await asyncio.to_thread(run_all)
    return {
        "symbol": symbol,
        "x": {"param": body.x.param, "label": specs[body.x.param].label, "values": [cast(body.x.param, v) for v in body.x.values]},
        "y": ({"param": body.y.param, "label": specs[body.y.param].label, "values": [cast(body.y.param, v) for v in body.y.values]}
              if body.y else None),
        "cells": cells,
        "sizing": sizing,
        "bars": n,
        # 要求了但歷史不夠時，每格的 earlier 都是 None
        "earlier_available": earlier is not None,
    }
