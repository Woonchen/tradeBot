import asyncio
import hashlib
import logging
import uuid

import ccxt.async_support as ccxt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..config import settings
from ..exchange.base import STABLES, ExchangeAdapter, OrderResult, UnknownSymbol, normalize_ticker
from ..models import Order, Position, Signal, StrategyConfig, Trade, utcnow
from ..services.event_bus import EventBus
from .ledger import LedgerState, apply_fill
from .risk import Reject, check_open_risk, daily_net_pnl, load_bot_settings, order_rules
from .sizing import compute_order_size, exit_reason_of, protection_prices

log = logging.getLogger(__name__)

SIDE_ZH = {"buy": "買入", "sell": "賣出"}
SOURCE_ZH = {"tradingview": "TradingView", "manual": "手動", "protection": "停損停利", "strategy": "策略"}
INTENT_ZH = {"open_long": "開多", "close_long": "平多", "open_short": "開空", "close_short": "平空",
             "add_long": "加碼多", "add_short": "加碼空", "reduce_long": "減碼多", "reduce_short": "減碼空"}


async def open_positions(s: AsyncSession, symbol: str, market: str) -> list[Position]:
    """這個交易對所有持倉中的部位（每個策略各一個；TradingView／手動的 strategy_id 是 None）。"""
    return list((await s.scalars(
        select(Position).where(Position.symbol == symbol, Position.market == market, Position.closed_at.is_(None))
        .order_by(Position.id)
    )).all())


async def get_open_position(s: AsyncSession, symbol: str, market: str, strategy_id: int | None) -> Position | None:
    """這個策略（None = TradingView／手動）在這個交易對持倉中的部位。"""
    return next((p for p in await open_positions(s, symbol, market) if p.strategy_id == strategy_id), None)


def signal_owner(sig: Signal | None) -> int | None:
    """訊號是哪個策略送的（部位的 strategy_id）；不是策略送的回傳 None。"""
    sid = (sig.raw_payload or {}).get("strategy_id") if sig and sig.source == "strategy" else None
    return sid if isinstance(sid, int) else None


async def signal_position(s: AsyncSession, sig: Signal | None, symbol: str, market: str) -> tuple[Position | None, int | None]:
    """訊號要處理的部位和它的擁有者：指定了 position_id（停損停利、手動平倉）就是那個部位，否則是送訊號的策略自己的部位。"""
    pid = (sig.raw_payload or {}).get("position_id") if sig else None
    if isinstance(pid, int):
        p = await s.get(Position, pid)
        if p and p.closed_at is None and p.symbol == symbol and p.market == market:
            return p, p.strategy_id
        return None, None
    owner = signal_owner(sig)
    return await get_open_position(s, symbol, market, owner), owner


class Executor:
    """從 queue 取出訊號，依序執行：風控 → 計算數量 → 下單 → 記錄成交 → 更新部位帳本。

    只有一個 worker 依序處理，避免同一個交易對的訊號互相競爭。
    """

    def __init__(self, adapters: dict[str, ExchangeAdapter], bus: EventBus, session_factory: async_sessionmaker):
        self.adapters = adapters  # 下單、餘額、持倉
        self.market_data = adapters  # 分析用的行情；Demo 模式下由 main 換成真實市場（見 exchange/factory.py）
        self.bus = bus
        self.sf = session_factory
        self.queue: asyncio.Queue[int] = asyncio.Queue()
        # 處理訊號（下單 → 寫入成交/帳本）期間持有；同步程序也要拿這把鎖才能比對交易所部位，
        # 否則會在「交易所已成交、帳本還沒寫入」的空檔誤判部位不一致
        self.ledger_lock = asyncio.Lock()
        # 開倉／加碼用限價單（見 config.py 的 entry_order_type）
        self.entry_order_type = settings.entry_order_type
        self.entry_limit_slip_bps = settings.entry_limit_slip_bps
        self.entry_limit_wait_seconds = settings.entry_limit_wait_seconds
        self.limit_poll_seconds = 2.0

    # ------------------------------------------------------------------ 進件
    async def submit(
        self,
        *,
        source: str,
        ticker: str,
        market: str,
        action: str,
        target: str,
        strategy: str = "",
        price: float | None = None,
        raw: dict | None = None,
        dedupe_key: str | None = None,
    ) -> tuple[Signal, bool]:
        """建立訊號並排入佇列。回傳 (signal, 是否為新訊號)。"""
        key = dedupe_key or hashlib.sha256(uuid.uuid4().bytes).hexdigest()
        async with self.sf() as s:
            existing = await s.scalar(select(Signal).where(Signal.dedupe_key == key))
            if existing:
                return existing, False
            sig = Signal(
                source=source, strategy=strategy, ticker=ticker, market=market, action=action,
                target=target, price=price, raw_payload=raw or {}, dedupe_key=key,
            )
            s.add(sig)
            await s.commit()
        await self.bus.emit(
            "signal", sig.to_dict(), category="signal", signal_id=sig.id,
            message=f"收到{SOURCE_ZH.get(source, source)}訊號 #{sig.id}："
            f"{ticker} {market} {action} → 目標 {target}",
        )
        await self.queue.put(sig.id)
        return sig, True

    async def requeue_pending(self):
        async with self.sf() as s:
            ids = (await s.scalars(select(Signal.id).where(Signal.status == "accepted").order_by(Signal.id))).all()
        for sid in ids:
            await self.queue.put(sid)

    async def run(self):
        while True:
            sid = await self.queue.get()
            try:
                await self.process(sid)
            except Exception:
                log.exception("signal %s crashed", sid)
            finally:
                self.queue.task_done()

    # ------------------------------------------------------------------ 處理
    async def process(self, sid: int):
        async with self.ledger_lock:
            await self._process(sid)

    async def _process(self, sid: int):
        async with self.sf() as s:
            sig = await s.get(Signal, sid)
            if not sig or sig.status != "accepted":
                return
            try:
                await self._handle(s, sig)
                sig.status = "executed"
                await s.commit()
                await self.bus.emit("signal", sig.to_dict())
            except Reject as e:
                sig.status, sig.reject_reason = "rejected", str(e)
                await s.commit()
                await self.bus.emit(
                    "signal", sig.to_dict(), level="warn", category="risk", signal_id=sig.id,
                    message=f"訊號 #{sig.id} 未執行：{e}",
                )
            except Exception as e:
                log.exception("signal %s failed", sid)
                await s.rollback()
                sig = await s.get(Signal, sid)
                sig.status, sig.reject_reason = "failed", repr(e)
                await s.commit()
                await self.bus.emit(
                    "signal", sig.to_dict(), level="error", category="system", signal_id=sig.id,
                    message=f"訊號 #{sig.id} 執行失敗：{e!r}",
                )

    async def _handle(self, s: AsyncSession, sig: Signal):
        adapter = self.adapters.get(sig.market)
        if adapter is None:
            raise Reject(f"不支援的市場：{sig.market}")
        cfg = await load_bot_settings(s)

        # 自動訊號的開倉受 Bot 開關與白名單限制；平倉一律放行，
        # 否則 Bot 停用（手動或觸發每日虧損上限）後，已經開的部位會沒人能平
        blocked = None
        if sig.source in ("tradingview", "strategy"):
            allowed = {normalize_ticker(x) for x in cfg.symbols or []}
            if not cfg.enabled:
                blocked = "Bot 已停用"
            elif allowed and normalize_ticker(sig.ticker) not in allowed:
                blocked = f"{sig.ticker} 不在允許交易清單內"

        try:
            symbol = await adapter.resolve_symbol(sig.ticker)
        except UnknownSymbol:
            raise Reject(f"找不到交易對 {sig.ticker}（{sig.market}）")
        sig.symbol = symbol

        if sig.market == "spot" and sig.target == "short":
            raise Reject("現貨無法做空")

        pos, owner = await signal_position(s, sig, symbol, sig.market)
        others = [p for p in await open_positions(s, symbol, sig.market) if p is not pos]
        current = pos.side if pos else "flat"
        if sig.action == "resize":  # 波動目標：把這個策略自己的部位調整到目標大小
            if pos is None or pos.side != sig.target:
                raise Reject(f"沒有{sig.target}部位可以調整（目前 {current}）")
            await self._resize_position(s, sig, adapter, cfg, symbol, pos, blocked)
            return
        if sig.action == "add":  # 加碼：對同方向的既有部位加一份（只加這個策略自己的部位）
            if pos is None or pos.side != sig.target:
                raise Reject(f"沒有{sig.target}部位可以加碼（目前 {current}）")
            if blocked:
                raise Reject(blocked)
            await check_open_risk(s, cfg, closing_one=False, adding=True)
            await self._add_position(s, sig, adapter, cfg, symbol, pos)
            return
        if current == sig.target:
            raise Reject(f"目前部位已經是 {current}，不需動作")

        opening = sig.target != "flat"
        if opening and (clash := next((p for p in others if p.side != sig.target), None)):
            # 交易所上同一個幣只有一個淨部位：一邊多一邊空會互相抵銷，停損和帳本都會亂掉
            raise Reject(f"{symbol} 已經有另一個策略的 {clash.side} 部位，不能同時開反方向的部位")
        if opening and blocked:
            if pos is None:
                raise Reject(blocked)
            await self._close_position(s, sig, adapter, pos)  # 反手：只平倉，不開新倉
            raise Reject(f"已平倉，但{blocked}，不開新倉")
        if opening:
            # 先檢查開倉風控，避免「平倉成功但反手被擋」的半套狀態
            await check_open_risk(s, cfg, closing_one=pos is not None)

        if pos:
            await self._close_position(s, sig, adapter, pos)
            if await self._kill_switch(s, cfg):
                if opening:
                    raise Reject("已平倉，但觸發每日虧損上限，不再反手開倉")
                return
        if opening:
            await self._open_position(s, sig, adapter, cfg, symbol)

    async def _kill_switch(self, s: AsyncSession, cfg) -> bool:
        pnl = await daily_net_pnl(s)
        if pnl > -cfg.max_daily_loss_usdt:
            return False
        if cfg.enabled:
            cfg.enabled = False
            await s.commit()
            await self.bus.emit(
                "bot", cfg.to_dict(), level="error", category="risk",
                message=f"今日淨損益 {pnl:.2f} USDT 達到上限，Bot 已自動停用（Kill switch）",
            )
        return True

    async def close_all(self, s: AsyncSession, cfg, message: str, level: str = "warn", disable: bool = True,
                        reason: str = "manual") -> list[int]:
        """把所有持倉送出平倉訊號（手動來源，不受 Bot 開關限制）；disable=True 時同時停用 Bot。
        reason="risk" 是熔斷觸發的，部位的平倉原因會記成 risk 而不是 manual。"""
        if disable:
            cfg.enabled = False
        await s.commit()
        positions = (await s.scalars(select(Position).where(Position.closed_at.is_(None)))).all()
        await self.bus.emit("bot", cfg.to_dict(), level=level, category="risk", notify=True,
                            message=message.format(n=len(positions)))
        ids = []
        for p in positions:
            sig, _ = await self.submit(source="manual", ticker=p.symbol, market=p.market, action="close", target="flat",
                                       raw={"reason": reason, "position_id": p.id})
            ids.append(sig.id)
        return ids

    async def _close_position(self, s: AsyncSession, sig: Signal, adapter: ExchangeAdapter, pos: Position):
        qty = pos.qty
        if adapter.market == "spot":
            wallet = await adapter.fetch_wallet()
            base = adapter.base_asset(pos.symbol)
            free = next((a.free for a in wallet.assets if a.asset == base), 0.0)
            qty = min(qty, free)
        qty = adapter.amount_to_precision(pos.symbol, qty)
        if qty <= 0:
            pos.closed_at = utcnow()
            pos.exit_reason = exit_reason_of(sig.source, sig.strategy, sig.raw_payload)
            await s.commit()
            await self.bus.emit(
                "position_update", pos.to_dict(), level="warn", category="order", signal_id=sig.id,
                message=f"{pos.symbol} 剩餘數量低於最小下單單位，直接標記為已平倉",
            )
            return
        await adapter.cancel_protection(pos.symbol)  # 交易所的保護單是整個交易對的：先全部撤掉，平倉後再替剩下的部位重掛
        try:
            await self._place(
                s, sig, adapter, pos.symbol, "sell" if pos.side == "long" else "buy", qty,
                intent=f"close_{pos.side}", reduce_only=adapter.market == "futures", leverage=pos.leverage,
            )
        finally:
            await self._protect(s, sig, adapter, pos.symbol)

    async def _strategy_of(self, s: AsyncSession, sig: Signal) -> StrategyConfig | None:
        strategy_id = signal_owner(sig)
        return await s.get(StrategyConfig, strategy_id) if strategy_id is not None else None

    async def _protect(self, s: AsyncSession, sig: Signal, adapter: ExchangeAdapter, symbol: str):
        """依這個交易對目前的部位重掛停損停利。

        交易所的條件單是整個交易對共用的（撤單只能全部撤），所以：
        - 只有一個部位：照它的停損停利價掛在交易所（掛不上時改軟體監控）
        - 好幾個策略各有部位：撤掉交易所的保護單，全部改軟體監控（每個部位照自己的停損停利價平自己的數量）
        """
        positions = [p for p in await open_positions(s, symbol, adapter.market) if p.stop_price or p.take_profit_price]
        if not positions:
            return
        await adapter.cancel_protection(symbol)
        if len(await open_positions(s, symbol, adapter.market)) == 1:
            p = positions[0]
            p.native_protection = await adapter.place_protection(symbol, p.side, p.qty, p.stop_price, p.take_profit_price)
            where = "交易所" if p.native_protection else "軟體監控"
        else:
            for p in positions:
                p.native_protection = False
            where = "軟體監控（同一個幣有好幾個策略的部位）"
        await s.commit()
        for p in positions:
            await self.bus.emit(
                "position_update", p.to_dict(), category="order", signal_id=sig.id,
                message=f"{symbol} 設定保護（{where}）：停損 {p.stop_price and round(p.stop_price, 6)} / "
                f"停利 {p.take_profit_price and round(p.take_profit_price, 6)}",
            )

    async def _size(self, adapter: ExchangeAdapter, cfg, lev: int, symbol: str, frac: float = 1.0,
                    weight: float | None = None) -> tuple[float, float]:
        """依下單規則算 (價格, 數量)；frac = 這次是首筆的幾份（加碼用）；weight = 波動目標的部位價值 ÷ 權益。"""
        price = await adapter.fetch_price(symbol)
        wallet = await adapter.fetch_wallet()
        if cfg.size_mode == "vol":
            if not weight:
                raise Reject("波動目標：沒有部位權重（K 線不足以計算波動）")
            margin, raw_qty = wallet.equity_usdt * weight / lev, wallet.equity_usdt * weight / price
        else:
            value = cfg.size_value * frac
            margin, raw_qty = compute_order_size(cfg.size_mode, value, lev, wallet.free_usdt, price, wallet.equity_usdt)
        if cfg.size_mode in ("equity", "vol") and margin > wallet.free_usdt * 0.99:
            # 權益 % 加總接近 100% 時，最後一個可能差一點點（手續費、未實現獲利不算可用）：用剩下的進場，不要整筆錯過
            margin = wallet.free_usdt * 0.99
            raw_qty = margin * lev / price
        if margin > wallet.free_usdt:
            raise Reject(f"可用餘額不足：需要 {margin:.2f} USDT，可用 {wallet.free_usdt:.2f}")
        qty = adapter.amount_to_precision(symbol, raw_qty)
        if qty * price < adapter.min_notional(symbol):
            raise Reject(f"下單金額 {qty * price:.2f} 低於交易所最小值 {adapter.min_notional(symbol)}")
        return price, qty

    async def _add_position(self, s: AsyncSession, sig: Signal, adapter: ExchangeAdapter, bot, symbol: str, pos: Position):
        strategy = await self._strategy_of(s, sig)
        cfg = order_rules(bot, strategy)
        frac = (strategy.pyramid_frac if strategy and strategy.pyramid_frac else 0.5)
        lev = pos.leverage if adapter.market == "futures" else 1  # 跟原本的部位用同樣的槓桿
        _, qty = await self._size(adapter, cfg, lev, symbol, frac)
        side = "buy" if pos.side == "long" else "sell"
        filled = await self._place(s, sig, adapter, symbol, side, qty, intent=f"add_{pos.side}", leverage=lev)
        if not filled:
            return
        await s.refresh(pos)
        if pos.closed_at is None and (pos.stop_price or pos.take_profit_price):
            # 平均成本變了、數量變多：停損停利以新的平均成本重算，保護單換成整個部位的數量
            pos.stop_price, pos.take_profit_price = protection_prices(
                pos.side, pos.entry_price, cfg.stop_loss_pct, cfg.take_profit_pct)
            await self._protect(s, sig, adapter, symbol)

    async def _resize_position(self, s: AsyncSession, sig: Signal, adapter: ExchangeAdapter, bot, symbol: str,
                               pos: Position, blocked: str | None):
        """波動目標：目標數量 = 權益 × 權重 ÷ 價格；比目前多就加碼（受 Bot 開關限制），少就 reduce-only 減碼。"""
        strategy = await self._strategy_of(s, sig)
        cfg = order_rules(bot, strategy)
        weight = (sig.raw_payload or {}).get("weight")
        if cfg.size_mode != "vol" or not weight:
            raise Reject("這個策略不是用波動目標，不需要調整部位")
        price = await adapter.fetch_price(symbol)
        wallet = await adapter.fetch_wallet()
        want = adapter.amount_to_precision(symbol, wallet.equity_usdt * weight / price)
        delta = want - pos.qty
        if abs(delta) * price < adapter.min_notional(symbol):
            raise Reject(f"調整幅度 {abs(delta) * price:.2f} USDT 低於交易所最小值，不調整")
        long = pos.side == "long"
        if delta > 0:
            if blocked:
                raise Reject(blocked)
            await check_open_risk(s, bot, closing_one=False, adding=True)
            lev = pos.leverage if adapter.market == "futures" else 1
            free = wallet.free_usdt * 0.99
            if delta * price / lev > free:
                delta = adapter.amount_to_precision(symbol, free * lev / price)
                if delta * price < adapter.min_notional(symbol):
                    raise Reject(f"可用餘額不足以加碼：可用 {wallet.free_usdt:.2f} USDT")
            await adapter.cancel_protection(symbol)
            try:
                await self._place(s, sig, adapter, symbol, "buy" if long else "sell", delta,
                                  intent=f"add_{pos.side}", leverage=lev)
            finally:
                await s.refresh(pos)
                if pos.closed_at is None and (pos.stop_price or pos.take_profit_price):  # 平均成本變了
                    pos.stop_price, pos.take_profit_price = protection_prices(
                        pos.side, pos.entry_price, cfg.stop_loss_pct, cfg.take_profit_pct)
                await self._protect(s, sig, adapter, symbol)
        else:
            cut = adapter.amount_to_precision(symbol, min(-delta, pos.qty))
            await adapter.cancel_protection(symbol)
            try:
                await self._place(s, sig, adapter, symbol, "sell" if long else "buy", cut,
                                  intent=f"reduce_{pos.side}", reduce_only=adapter.market == "futures",
                                  leverage=pos.leverage)
            finally:
                await self._protect(s, sig, adapter, symbol)

    async def _open_position(self, s: AsyncSession, sig: Signal, adapter: ExchangeAdapter, bot, symbol: str):
        # 策略送來的訊號用策略自己的下單規則（沒填的沿用設定頁）
        strategy = await self._strategy_of(s, sig)
        cfg = order_rules(bot, strategy)
        lev = cfg.leverage if adapter.market == "futures" else 1
        others = await open_positions(s, symbol, adapter.market)
        if others and adapter.market == "futures":
            lev = others[0].leverage  # 交易所上同一個幣只有一個槓桿：跟已經在持倉的部位一樣
        price, qty = await self._size(adapter, cfg, lev, symbol, weight=(sig.raw_payload or {}).get("weight"))
        if adapter.market == "futures":
            await adapter.prepare_futures(symbol, lev, cfg.margin_mode)

        side = "buy" if sig.target == "long" else "sell"
        filled = await self._place(s, sig, adapter, symbol, side, qty, intent=f"open_{sig.target}", leverage=lev)
        if not filled:
            return

        pos, _ = await signal_position(s, sig, symbol, adapter.market)
        if pos is None:
            return
        stop, tp = protection_prices(pos.side, pos.entry_price, cfg.stop_loss_pct, cfg.take_profit_pct)
        if stop or tp:
            pos.stop_price, pos.take_profit_price = stop, tp
            await self._protect(s, sig, adapter, symbol)

    # ------------------------------------------------------------------ 下單與成交
    async def _place(
        self, s: AsyncSession, sig: Signal, adapter: ExchangeAdapter, symbol: str, side: str, qty: float,
        *, intent: str, reduce_only: bool = False, leverage: int | None = None,
    ) -> Trade | None:
        # 開倉／加碼用限價單：急跌後的市價買單在 Demo 盤平均比真實市場貴 14～41 bp（2026-11-30 的成交分析），
        # 改成以真實市場價格掛限價、等一段時間沒成交就撤單不追價。平倉、減碼一律市價，確保出得去
        limit = ref = None
        if (self.entry_order_type == "limit" and adapter.supports_limit and not reduce_only
                and intent.startswith(("open", "add"))):
            ref = await self.market_data.get(adapter.market, adapter).fetch_price(symbol)
            slip = self.entry_limit_slip_bps / 1e4
            limit = ref * (1 + slip) if side == "buy" else ref * (1 - slip)
        order = Order(
            signal_id=sig.id, client_order_id=f"tb{sig.id}x{uuid.uuid4().hex[:16]}", symbol=symbol,
            market=adapter.market, side=side, qty=qty, reduce_only=reduce_only, intent=intent, leverage=leverage,
            type="limit" if limit else "market",
        )
        s.add(order)
        await s.commit()
        kind = f"限價單（{limit:.6g}，真實市場 {ref:.6g}）" if limit else "市價單"
        await self.bus.emit(
            "order_update", order.to_dict(), category="order", signal_id=sig.id, order_id=order.id,
            message=f"送出{kind} #{order.id}：{INTENT_ZH[intent]} {SIDE_ZH[side]} {qty} {symbol}",
        )
        try:
            if limit:
                res = await adapter.create_limit_order(symbol, side, qty, limit, order.client_order_id)
            else:
                res = await adapter.create_market_order(symbol, side, qty, order.client_order_id, reduce_only)
        except ccxt.NetworkError as e:
            # 連線問題（逾時、交易所暫時無法服務）：單子可能其實有送到。標成 unknown、訊號記為 failed，
            # 策略的補救程序會先確認交易所上沒有部位才重試（見 workers/strategy_runner.py 的 reconcile）
            order.status, order.error = "unknown", str(e)
            await s.commit()
            await self.bus.emit(
                "order_update", order.to_dict(), level="error", category="order", signal_id=sig.id,
                order_id=order.id, message=f"訂單 #{order.id} 送出時連線失敗，不確定是否成交：{e}",
            )
            raise
        except ccxt.BaseError as e:
            order.status, order.error = "rejected", str(e)
            await s.commit()
            await self.bus.emit(
                "order_update", order.to_dict(), level="error", category="order", signal_id=sig.id,
                order_id=order.id, message=f"訂單 #{order.id} 被交易所拒絕：{e}",
            )
            raise Reject(f"交易所拒絕下單：{e}")

        order.exchange_order_id = res.exchange_order_id
        if limit:
            # 先記下交易所訂單編號：等待途中出錯時，訂單同步程序還找得到這張單
            order.status = "open"
            await s.commit()
            res = await self._wait_limit(adapter, symbol, res)
            if res.filled_qty <= 0:
                order.status, order.filled_qty = "canceled", 0
                await s.commit()
                msg = (f"限價單 #{order.id} {self.entry_limit_wait_seconds} 秒內沒有成交（限價 {limit:.6g}，"
                       f"真實市場 {ref:.6g}），已撤單，不追價")
                await self.bus.emit("order_update", order.to_dict(), level="warn", category="order",
                                    signal_id=sig.id, order_id=order.id, message=msg)
                raise Reject(msg)
        else:
            res = await self._wait_fill(adapter, symbol, res)
        return await self.record_fill(s, adapter, order, res)

    async def _wait_limit(self, adapter: ExchangeAdapter, symbol: str, res: OrderResult) -> OrderResult:
        """等限價單成交；時間到還掛著就撤單（已成交的部分照樣入帳）。"""
        polls = max(1, round(self.entry_limit_wait_seconds / self.limit_poll_seconds))
        try:
            for _ in range(polls):
                if res.status != "open":
                    break
                await asyncio.sleep(self.limit_poll_seconds)
                res = await adapter.fetch_order(symbol, res.exchange_order_id)
        except ccxt.BaseError:
            # 查單失敗也要撤單，不能留一張掛著的單在交易所之後才成交
            log.warning("limit order %s poll failed, cancelling", res.exchange_order_id, exc_info=True)
            return await adapter.cancel_order(symbol, res.exchange_order_id)
        if res.status == "open":
            res = await adapter.cancel_order(symbol, res.exchange_order_id)
        return res

    async def _wait_fill(self, adapter: ExchangeAdapter, symbol: str, res: OrderResult) -> OrderResult:
        for _ in range(5):
            if res.status != "open" and res.avg_price:
                return res
            await asyncio.sleep(1)
            res = await adapter.fetch_order(symbol, res.exchange_order_id)
        return res

    async def record_fill(self, s: AsyncSession, adapter: ExchangeAdapter, order: Order, res: OrderResult) -> Trade | None:
        """把訂單結果寫進 DB；有成交就建立 Trade 並更新部位帳本。order_sync worker 也會呼叫。"""
        order.status, order.filled_qty, order.avg_price = res.status, res.filled_qty, res.avg_price
        if res.filled_qty <= 0 or not res.avg_price:
            await s.commit()
            await self.bus.emit(
                "order_update", order.to_dict(), level="warn", category="order", signal_id=order.signal_id,
                order_id=order.id, message=f"訂單 #{order.id} 狀態 {res.status}，尚未成交，交由同步程序追蹤",
            )
            return None

        price, qty = res.avg_price, res.filled_qty
        base = adapter.base_asset(order.symbol)
        if res.fee_asset in STABLES:
            fee_usdt = res.fee
        elif res.fee_asset == base:
            fee_usdt = res.fee * price
        else:  # 例如用 BNB 抵扣手續費：用 taker 費率估算
            fee_usdt = qty * price * adapter.taker_fee(order.symbol)
        ledger_qty = qty
        if order.market == "spot" and order.side == "buy" and res.fee_asset == base:
            ledger_qty = qty - res.fee  # 現貨買入時手續費從收到的幣扣

        sig = await s.get(Signal, order.signal_id) if order.signal_id else None
        pos, owner = await signal_position(s, sig, order.symbol, order.market)
        state = LedgerState(pos.side, pos.qty, pos.entry_price) if pos else LedgerState(None)
        new, realized = apply_fill(state, order.side, ledger_qty, price)

        trade = Trade(
            order_id=order.id, signal_id=order.signal_id, symbol=order.symbol, market=order.market,
            side=order.side, intent=order.intent, price=price, qty=qty, fee=res.fee, fee_asset=res.fee_asset,
            fee_usdt=fee_usdt, realized_pnl=realized, executed_at=utcnow(),
        )
        s.add(trade)

        is_dust = new.side is not None and new.qty * price < adapter.min_notional(order.symbol) and order.intent.startswith("close")
        closed = None
        if pos and (new.side != pos.side or is_dust):
            pos.qty = new.qty if is_dust else pos.qty
            pos.realized_pnl += realized
            pos.unrealized_pnl = 0
            pos.closed_at = utcnow()
            pos.exit_reason = exit_reason_of(sig.source, sig.strategy, sig.raw_payload) if sig else "external"
            closed, pos = pos, None
        if new.side and not is_dust:
            if pos is None:
                pos = Position(symbol=order.symbol, market=order.market, leverage=order.leverage or 1, strategy_id=owner)
                s.add(pos)
            pos.side, pos.qty, pos.entry_price, pos.mark_price = new.side, new.qty, new.entry, price
            pos.realized_pnl = (pos.realized_pnl or 0) + realized
            if order.intent.startswith("open"):
                pos.adds, pos.last_fill_price = 0, price
            elif order.intent.startswith("add"):
                pos.adds, pos.last_fill_price = (pos.adds or 0) + 1, price
        await s.flush()  # 新部位要先寫入才有 id
        owner = closed or pos  # 平倉（含一次成交就反手）算給被平掉的部位
        trade.position_id = owner.id if owner else None
        await s.commit()

        pnl = f"，已實現損益 {realized:+.4f} USDT" if order.intent.startswith(("close", "reduce")) else ""
        await self.bus.emit(
            "trade", trade.to_dict(), category="trade", signal_id=order.signal_id, order_id=order.id, notify=True,
            message=f"成交：{INTENT_ZH[order.intent]} {SIDE_ZH[order.side]} {qty} {order.symbol} @ {price}{pnl}",
        )
        await self.bus.emit("position_update", {"symbol": order.symbol, "market": order.market})
        return trade
