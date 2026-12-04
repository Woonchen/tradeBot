from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, false
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    """SQLite 取回的是 naive datetime；所有時間一律以 UTC 儲存，輸出時補上時區。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


class Base(DeclarativeBase):
    def to_dict(self) -> dict:
        out = {}
        for col in self.__table__.columns:
            v = getattr(self, col.key)
            out[col.key] = iso(v) if isinstance(v, datetime) else v
        return out


class Signal(Base):
    """TradingView（或手動操作）送進來的每一個訊號。"""

    __tablename__ = "signals"

    id: Mapped[int] = mapped_column(primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    source: Mapped[str] = mapped_column(String(20), default="tradingview")  # tradingview / manual
    strategy: Mapped[str] = mapped_column(String(64), default="")
    ticker: Mapped[str] = mapped_column(String(40))  # 原始 ticker，例如 BTCUSDT.P
    symbol: Mapped[str | None] = mapped_column(String(40))  # 解析後的 ccxt symbol
    market: Mapped[str] = mapped_column(String(10))  # spot / futures
    action: Mapped[str] = mapped_column(String(10))  # buy/sell/long/short/close
    target: Mapped[str] = mapped_column(String(10))  # 目標部位 long/short/flat
    price: Mapped[float | None] = mapped_column(Float)
    dedupe_key: Mapped[str] = mapped_column(String(64), unique=True)
    raw_payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(12), default="accepted", index=True)
    reject_reason: Mapped[str | None] = mapped_column(Text)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    signal_id: Mapped[int | None] = mapped_column(ForeignKey("signals.id"), index=True)
    exchange_order_id: Mapped[str | None] = mapped_column(String(64))
    client_order_id: Mapped[str] = mapped_column(String(64), unique=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    market: Mapped[str] = mapped_column(String(10))
    side: Mapped[str] = mapped_column(String(4))  # buy / sell
    type: Mapped[str] = mapped_column(String(16), default="market")
    qty: Mapped[float] = mapped_column(Float)
    filled_qty: Mapped[float] = mapped_column(Float, default=0)
    avg_price: Mapped[float | None] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(12), default="new", index=True)  # new/open/filled/canceled/rejected
    reduce_only: Mapped[bool] = mapped_column(Boolean, default=False)
    intent: Mapped[str] = mapped_column(String(12))  # open_long / close_long / open_short / close_short
    leverage: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Trade(Base):
    """實際成交紀錄，K 線上的買賣點就是從這張表畫出來的。"""

    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(primary_key=True)
    # 交易所自行平倉（原生停損、強平、手動在交易所操作）時沒有對應的 order
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), index=True)
    signal_id: Mapped[int | None] = mapped_column(ForeignKey("signals.id"))
    # 這筆成交屬於哪個部位（開倉、加倉、平倉都記）；一個部位從開到關就是一筆完整交易。
    # 不能用成交數量相減來判斷是否平完：現貨買入手續費從幣扣、殘量直接結案時數量都對不起來
    position_id: Mapped[int | None] = mapped_column(ForeignKey("positions.id", name="fk_trades_position_id"), index=True)
    exchange_trade_id: Mapped[str | None] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    market: Mapped[str] = mapped_column(String(10), index=True)
    side: Mapped[str] = mapped_column(String(4))
    # open_long / close_long / open_short / close_short
    intent: Mapped[str] = mapped_column(String(12))
    price: Mapped[float] = mapped_column(Float)
    qty: Mapped[float] = mapped_column(Float)
    fee: Mapped[float] = mapped_column(Float, default=0)
    fee_asset: Mapped[str] = mapped_column(String(12), default="USDT")
    fee_usdt: Mapped[float] = mapped_column(Float, default=0)
    realized_pnl: Mapped[float] = mapped_column(Float, default=0)
    executed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class Position(Base):
    """機器人自己的部位帳本；closed_at 為空代表仍持倉。"""

    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    market: Mapped[str] = mapped_column(String(10))
    # 開這個部位的策略；None = TradingView、手動或外部。同一個幣可以有好幾個策略各自的部位，交易所上的部位是它們的合計
    strategy_id: Mapped[int | None] = mapped_column(Integer, index=True)
    side: Mapped[str] = mapped_column(String(5))  # long / short
    qty: Mapped[float] = mapped_column(Float)
    entry_price: Mapped[float] = mapped_column(Float)
    mark_price: Mapped[float | None] = mapped_column(Float)
    unrealized_pnl: Mapped[float] = mapped_column(Float, default=0)
    realized_pnl: Mapped[float] = mapped_column(Float, default=0)
    leverage: Mapped[int] = mapped_column(Integer, default=1)
    liquidation_price: Mapped[float | None] = mapped_column(Float)
    stop_price: Mapped[float | None] = mapped_column(Float)
    take_profit_price: Mapped[float | None] = mapped_column(Float)
    # True = 停損停利單掛在交易所；False = 由 position_sync 軟體監控
    native_protection: Mapped[bool] = mapped_column(Boolean, default=False)
    # 加碼：已經加了幾次、最後一次成交價（下一次加碼的距離從這裡算）
    adds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_fill_price: Mapped[float | None] = mapped_column(Float)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    # 為什麼平倉（見 engine/sizing.py 的 EXIT_REASONS）；持倉中、或這個欄位加上之前就平掉的部位是 None
    exit_reason: Mapped[str | None] = mapped_column(String(16))


class BalanceSnapshot(Base):
    __tablename__ = "balance_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    market: Mapped[str] = mapped_column(String(10))
    asset: Mapped[str] = mapped_column(String(16))
    free: Mapped[float] = mapped_column(Float)
    locked: Mapped[float] = mapped_column(Float)
    usdt_value: Mapped[float] = mapped_column(Float)


class EquitySnapshot(Base):
    """錢包總權益曲線（現貨資產市值 + 合約保證金餘額含未實現損益）。"""

    __tablename__ = "equity_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    spot_usdt: Mapped[float] = mapped_column(Float)
    futures_usdt: Mapped[float] = mapped_column(Float)
    total_usdt: Mapped[float] = mapped_column(Float)


class ActivityLog(Base):
    """機器人的操作軌跡。"""

    __tablename__ = "activity_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    level: Mapped[str] = mapped_column(String(8), default="info")  # info / warn / error
    category: Mapped[str] = mapped_column(String(12))  # signal / order / trade / risk / system
    message: Mapped[str] = mapped_column(Text)
    signal_id: Mapped[int | None] = mapped_column(Integer, index=True)
    order_id: Mapped[int | None] = mapped_column(Integer)


class BotSettings(Base):
    __tablename__ = "bot_settings"

    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # 允許交易的 ticker（例如 ["BTCUSDT","ETHUSDT"]）；空 = 全部允許
    symbols: Mapped[list] = mapped_column(JSON, default=list)
    # fixed：每筆固定 size_value USDT 保證金；percent：可用 USDT 的 size_value %；equity：帳戶總權益的 size_value %
    size_mode: Mapped[str] = mapped_column(String(8), default="fixed")
    size_value: Mapped[float] = mapped_column(Float, default=100)
    leverage: Mapped[int] = mapped_column(Integer, default=3)
    margin_mode: Mapped[str] = mapped_column(String(8), default="isolated")  # isolated / cross
    max_open_positions: Mapped[int] = mapped_column(Integer, default=5)
    max_daily_loss_usdt: Mapped[float] = mapped_column(Float, default=200)
    # 開倉後自動掛的保護單（%，0 = 不掛），僅合約
    stop_loss_pct: Mapped[float] = mapped_column(Float, default=0)
    take_profit_pct: Mapped[float] = mapped_column(Float, default=0)
    # 回撤熔斷：權益從最高點回撤超過這個 %，就平掉所有持倉並停用 Bot（0 = 不啟用）；現貨、合約各自計算
    max_drawdown_pct: Mapped[float] = mapped_column(Float, default=0, server_default="0")
    # 各市場的權益最高點，例如 {"futures": {"value": 5000.0, "ts": "..."}}；重新啟用 Bot 時清空、從當下重新記錄
    equity_peaks: Mapped[dict | None] = mapped_column(JSON)
    # 熔斷後降槓桿繼續：> 0 時，熔斷全部平倉後把槓桿高於這個值的合約策略（與設定頁）降到這個值，Bot 繼續運作；
    # 已經不高於這個值時再觸發，就照一般熔斷停用 Bot（只自動降一次，避免反覆觸發）。0 = 不使用
    breaker_fallback_leverage: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class StrategyConfig(Base):
    """一個正在（或可以）自動執行的策略：哪個策略、哪些幣、哪個週期、什麼參數。

    同一組設定可以套用到好幾個幣（symbols），每個幣各自判斷、各自持倉，執行狀態記在 states。
    """

    __tablename__ = "strategy_configs"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    strategy: Mapped[str] = mapped_column(String(32))  # REGISTRY 的 key
    symbols: Mapped[list] = mapped_column(JSON, default=list)  # 例如 ["BTCUSDT", "ETHUSDT"]
    market: Mapped[str] = mapped_column(String(10))
    interval: Mapped[str] = mapped_column(String(4))
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # 啟用後第一次判斷就照目前判斷進場；預設 False：只記下判斷，等判斷改變才下單
    enter_on_enable: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # 這個策略自己的下單規則；None = 沿用「設定」頁（保證金模式、持倉上限、每日虧損上限一律用設定頁）
    size_mode: Mapped[str | None] = mapped_column(String(8))  # fixed / percent / equity
    size_value: Mapped[float | None] = mapped_column(Float)
    leverage: Mapped[int | None] = mapped_column(Integer)
    stop_loss_pct: Mapped[float | None] = mapped_column(Float)
    take_profit_pct: Mapped[float | None] = mapped_column(Float)
    # 加碼：持倉中價格往有利方向每走 pyramid_atr 個 ATR(14) 就加一份（= 首筆 × pyramid_frac），
    # 最多 pyramid_max 次，出場時全部一起平倉。pyramid_atr 為空 = 不加碼
    pyramid_atr: Mapped[float | None] = mapped_column(Float)
    pyramid_max: Mapped[int | None] = mapped_column(Integer)
    pyramid_frac: Mapped[float | None] = mapped_column(Float)
    # 總經避開：CPI／非農公布前 30 分鐘平掉這個策略的部位、公布後 1 小時內不進場（見 engine/macro.py）
    macro_blackout: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # 每個幣的執行狀態：{"BTCUSDT": {"target": "long", "bar_time": 1700000000, "error": None}}
    # target = 最後一根處理過的 K 棒（bar_time）當時的判斷；沒有這個幣 = 還沒判斷過
    states: Mapped[dict] = mapped_column(JSON, default=dict)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)  # 最近一次執行有錯的幣和訊息
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 最近一次啟用的時間（停用後保留），「實際績效」用它決定回測同期間要從哪裡算起
    enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def state(self, symbol: str) -> dict:
        return (self.states or {}).get(symbol, {})

    def target(self, symbol: str) -> str | None:
        return self.state(symbol).get("target")

    def set_state(self, symbol: str, **kw) -> None:
        # JSON 欄位要整個換掉，SQLAlchemy 才知道有改
        self.states = {**(self.states or {}), symbol: {**self.state(symbol), **kw}}


# ---------------------------------------------------------------------------- 市場情緒
class FearGreed(Base):
    """Alternative.me 恐懼貪婪指數，每天一筆（ts = 當天 00:00 UTC，秒）。"""

    __tablename__ = "fear_greed"

    ts: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    value: Mapped[int] = mapped_column(Integer)
    classification: Mapped[str] = mapped_column(String(24))


class FundingRate(Base):
    """Binance 永續合約資金費率（ts = 結算時間，秒；rate 是每 8 小時的比例，0.0001 = 0.01%）。"""

    __tablename__ = "funding_rates"

    symbol: Mapped[str] = mapped_column(String(20), primary_key=True)  # BTCUSDT
    ts: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    rate: Mapped[float] = mapped_column(Float)


class MarketMetric(Base):
    """Binance 只保留 30 天的合約數據，每天記一筆累積成自己的歷史。

    metric：long_short（散戶帳戶多空比）、top_long_short（大戶持倉多空比）、
    open_interest（未平倉量，USDT）、taker_ratio（主動買 ÷ 主動賣）。ts = 當天 00:00 UTC（秒）。
    """

    __tablename__ = "market_metrics"

    symbol: Mapped[str] = mapped_column(String(20), primary_key=True)
    metric: Mapped[str] = mapped_column(String(20), primary_key=True)
    ts: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    value: Mapped[float] = mapped_column(Float)


# ---------------------------------------------------------------------------- 新聞
class NewsItem(Base):
    """新聞收集器（services/news.py）收到的每一則：交易所公告、加密貨幣媒體的 RSS。

    received_at 是我們第一次看到的時間，published_at 是來源標示的發布時間，兩者相減就是這個來源對我們的延遲。
    之後拿來做事件研究：哪一類新聞出現後幾分鐘到幾小時，價格反應是否穩定。
    """

    __tablename__ = "news_items"
    __table_args__ = (UniqueConstraint("source", "source_id", name="uq_news_source_item"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(20), index=True)  # binance / okx / bybit / coindesk / ...
    source_id: Mapped[str] = mapped_column(String(300))  # 來源裡的編號或網址（判斷是不是同一則）
    category: Mapped[str | None] = mapped_column(String(40))  # 上幣 / 下架 / 新聞 / 維護 / ...
    title: Mapped[str] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    # 第一次抓這個來源時就已經在的舊文章：收到時間不代表延遲，研究時要排除
    backfill: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    coins: Mapped[list] = mapped_column(JSON, default=list)  # 標題提到的幣，例如 ["BTC", "MON"]
