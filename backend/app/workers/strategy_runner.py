"""自動執行策略：每根 K 棒收盤後計算一次，策略判斷改變時送出訊號（跟 TradingView 警示同一條路）。

一個策略可以套用到好幾個幣：每個幣各自判斷、各自持倉，排程和執行狀態都以（策略, 幣）為單位。
"""

import asyncio
import logging
import time

from sqlalchemy import select

from ..engine.executor import Executor, get_open_position, open_positions
from ..engine.macro import blackout_event, calendar_ends_soon, event_label
from ..engine.performance import owner_of
from ..engine.risk import load_bot_settings
from ..engine.sizing import VOL_BAND, VOL_LOOKBACK, vol_weight
from ..exchange.base import UnknownSymbol, normalize_ticker
from ..models import Signal, StrategyConfig, Trade, utcnow
from ..strategies import INTERVAL_SECONDS, build_strategy, for_market
from ..strategies.history import fetch_candles
from ..strategies.market_filter import attach_btc
from ..strategies.indicators import atr

log = logging.getLogger(__name__)
SIDE_ZH = {"long": "多", "short": "空"}

CHECK_EVERY = 5  # 秒
CLOSE_DELAY = 3  # K 棒收盤後等幾秒再抓，讓交易所資料就緒
RETRY_AFTER_ERROR = 30
RECONCILE_EVERY = 60  # 秒：多久比對一次策略判斷和實際持倉
MAX_RETRIES = 3


class StrategyRunner:
    def __init__(self, executor: Executor, sentiment=None):
        self.ex = executor
        self.sentiment = sentiment  # 規則用到恐懼貪婪、資金費率時，由它載入資料
        self.bus = executor.bus
        self._next_check: dict[tuple[int, str], float] = {}
        self._next_reconcile: dict[tuple[int, str], float] = {}
        self._retries: dict[tuple, int] = {}  # 同一件事補送了幾次（重啟後歸零）
        # 每個（策略, 幣）最後一根 K 棒各條件的狀態（給「策略狀態」顯示）
        self.checks: dict[tuple[int, str], dict] = {}
        self._calendar_warned: float = 0.0  # 上次提醒「CPI／非農行事曆快用完」的時間

    def reset(self, config_id: int):
        """設定改變後立刻重新評估；拿掉的幣不再顯示條件狀態。"""
        for key in [k for k in self._next_check if k[0] == config_id]:
            self._next_check.pop(key)
        for key in [k for k in self.checks if k[0] == config_id]:
            self.checks.pop(key)

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("strategy runner tick failed")
            await asyncio.sleep(CHECK_EVERY)

    async def tick(self):
        async with self.ex.sf() as s:
            configs = (await s.scalars(select(StrategyConfig).where(StrategyConfig.enabled.is_(True)))).all()
        now = time.time()
        if any(c.macro_blackout for c in configs) and calendar_ends_soon(now) and now - self._calendar_warned > 86400:
            self._calendar_warned = now
            await self.bus.emit(
                "strategy", None, level="warn", category="system", notify=True,
                message="CPI／非農公布日行事曆快用完了（engine/macro.py），請把 BLS 下一年的公布日加進去，"
                "否則「CPI／非農避開」之後不會生效",
            )
        in_blackout = blackout_event(now) is not None
        for cfg in configs:
            for ticker in cfg.symbols:
                key = (cfg.id, ticker)
                if cfg.macro_blackout and in_blackout:
                    try:
                        await self._macro_exit(cfg, ticker)
                    except Exception:
                        log.exception("strategy %s %s macro exit failed", cfg.id, ticker)
                if now >= self._next_check.get(key, 0):
                    await self.evaluate(cfg.id, ticker)
                if now >= self._next_reconcile.get(key, 0):
                    self._next_reconcile[key] = now + RECONCILE_EVERY
                    try:
                        await self.reconcile(cfg.id, ticker)
                    except Exception:
                        log.exception("strategy %s %s reconcile failed", cfg.id, ticker)

    async def evaluate(self, config_id: int, ticker: str | None = None):
        """判斷一個幣；沒指定就依序判斷這個策略的每個幣。"""
        if ticker is None:
            async with self.ex.sf() as s:
                cfg = await s.get(StrategyConfig, config_id)
                tickers = list(cfg.symbols) if cfg else []
            for t in tickers:
                await self.evaluate(config_id, t)
            return
        key = (config_id, ticker)
        async with self.ex.sf() as s:
            cfg = await s.get(StrategyConfig, config_id)
            if not cfg or not cfg.enabled or ticker not in cfg.symbols:
                return
            sec = INTERVAL_SECONDS[cfg.interval]
            try:
                strat = build_strategy(cfg.strategy, cfg.params)
                adapter = self.ex.market_data[cfg.market]  # 判斷用真實市場行情；下單仍走帳戶（executor）
                symbol = await adapter.resolve_symbol(ticker)
                # 波動目標要多抓一點，才算得出最近 VOL_LOOKBACK 根的波動
                need = max(strat.warmup, VOL_LOOKBACK + 2) if cfg.size_mode == "vol" else strat.warmup
                candles = await fetch_candles(adapter, symbol, cfg.interval, need)
                if self.sentiment:
                    await self.sentiment.attach(strat, ticker)
                if candles:
                    await attach_btc([strat], adapter, candles[0].time)
                if len(candles) < 2:
                    raise RuntimeError("K 線資料不足")
                bar = candles[-1]
                if hasattr(strat, "explain"):
                    self.checks[key] = strat.explain(candles)
                cfg.last_run_at = utcnow()
                self._clear_error(cfg, ticker)
                # 下一次檢查：下一根 K 棒收盤後
                self._next_check[key] = bar.time + 2 * sec + CLOSE_DELAY
                if bar.time == cfg.state(ticker).get("bar_time"):
                    await s.commit()
                    return

                target = for_market(strat.targets(candles)[-1], cfg.market)
                prev = cfg.target(ticker)
                cfg.set_state(ticker, target=target, bar_time=bar.time)
                await s.commit()
            except (ValueError, UnknownSymbol, RuntimeError) as e:
                self._set_error(cfg, ticker, str(e) or type(e).__name__)
                await s.commit()
                self._next_check[key] = time.time() + RETRY_AFTER_ERROR
                await self.bus.emit(
                    "strategy", cfg.to_dict(), level="error", category="system",
                    message=f"策略「{cfg.name}」{ticker} 執行失敗：{cfg.state(ticker).get('error')}",
                )
                return
            except Exception as e:  # 網路/交易所暫時錯誤：記錄後稍後重試
                log.warning("strategy %s %s evaluate failed: %r", config_id, ticker, e)
                self._set_error(cfg, ticker, repr(e))
                await s.commit()
                self._next_check[key] = time.time() + RETRY_AFTER_ERROR
                return

        if prev is None:
            # 啟用後第一次判斷：預設只記下來；設定了 enter_on_enable 就照目前判斷進場
            # （判斷是空手時不動作，不去平掉不是這個策略開的部位）
            enter = cfg.enter_on_enable and target != "flat"
            if enter:
                async with self.ex.sf() as s:
                    pos = await get_open_position(s, symbol, cfg.market, cfg.id)
                enter = pos is None or pos.side != target
            await self.bus.emit(
                "strategy", cfg.to_dict(), category="signal",
                message=f"策略「{cfg.name}」{ticker} 開始運作，目前判斷：{target}。"
                + ("依設定立即進場" if enter else "等判斷改變時才會下單"),
            )
            if not enter:
                return
        else:
            await self.bus.emit("strategy", cfg.to_dict())
            if target == prev:
                await self._maybe_add(cfg, ticker, symbol, candles, target)
                await self._maybe_resize(cfg, ticker, symbol, candles, target)
                return
        if target != prev:
            ev = blackout_event(time.time()) if cfg.macro_blackout and target != "flat" else None
            if ev is not None:
                # 窗口裡的進場訊號直接略過；判斷已經記下來，之後要等判斷再改變才會進場（跟回測一樣）
                await self.bus.emit(
                    "strategy", cfg.to_dict(), category="signal",
                    message=f"策略「{cfg.name}」{ticker} 判斷轉為 {target}，但在{event_label(ev)}公布前後的避開時段，"
                    "略過這次進場",
                )
                return
            if target == "flat":
                # 策略啟用時不會跟著進場，之後判斷轉回空手時帳上可能根本沒有部位，送出去也只會被拒絕
                async with self.ex.sf() as s:
                    pos = await get_open_position(s, symbol, cfg.market, cfg.id)
                if pos is None:
                    await self.bus.emit(
                        "strategy", cfg.to_dict(), category="signal",
                        message=f"策略「{cfg.name}」{ticker} 判斷轉為空手（原本 {prev}），目前沒有部位，略過不送訊號",
                    )
                    return
            await self.ex.submit(
                source="strategy", strategy=cfg.name, ticker=ticker, market=cfg.market,
                action=target, target=target, price=bar.close,
                raw={"strategy_id": cfg.id, "strategy": cfg.strategy, "symbol": ticker, "interval": cfg.interval,
                     "bar_time": bar.time, "from": prev, "to": target, "params": cfg.params,
                     **({"weight": w} if (w := vol_weight_of(cfg, candles)) else {})},
                dedupe_key=f"strategy:{cfg.id}:{ticker}:{bar.time}:{target}",
            )

    @staticmethod
    def _set_error(cfg: StrategyConfig, ticker: str, msg: str) -> None:
        cfg.set_state(ticker, error=msg)
        cfg.last_error = f"{ticker}：{msg}"

    @staticmethod
    def _clear_error(cfg: StrategyConfig, ticker: str) -> None:
        if cfg.state(ticker).get("error"):
            cfg.set_state(ticker, error=None)
        others = [f"{t}：{cfg.state(t)['error']}" for t in cfg.symbols if cfg.state(t).get("error")]
        cfg.last_error = others[0] if others else None

    async def _maybe_add(self, cfg: StrategyConfig, ticker: str, symbol: str, candles, target: str):
        """加碼：判斷沒變、這個策略的部位往有利方向比最後一次成交多走 pyramid_atr 個 ATR，就加一份。"""
        if cfg.pyramid_atr is None or target == "flat":
            return
        if cfg.macro_blackout and blackout_event(time.time()):
            return
        async with self.ex.sf() as s:
            pos = await get_open_position(s, symbol, cfg.market, cfg.id)
            if pos is None or pos.side != target or (pos.adds or 0) >= (cfg.pyramid_max or 0):
                return
            if owner_of(await opening_signal(s, pos.id)) != ("strategy", cfg.id):
                return
            ref = pos.last_fill_price or pos.entry_price
            adds = pos.adds or 0
        need = pyramid_due(candles, target, ref, cfg.pyramid_atr)
        if need is None:
            return
        bar = candles[-1]
        await self.bus.emit(
            "strategy", cfg.to_dict(), category="signal",
            message=f"策略「{cfg.name}」{ticker} 收盤 {bar.close:g} 比上次成交 {ref:g} 多走 {need:.1f} 個 ATR，加碼第 {adds + 1} 次",
        )
        await self.ex.submit(
            source="strategy", strategy=cfg.name, ticker=ticker, market=cfg.market, action="add", target=target,
            price=bar.close,
            raw={"strategy_id": cfg.id, "strategy": cfg.strategy, "symbol": ticker, "interval": cfg.interval,
                 "bar_time": bar.time, "from": target, "to": target, "add": adds + 1},
            dedupe_key=f"strategy:{cfg.id}:{ticker}:{bar.time}:add",
        )

    async def _maybe_resize(self, cfg: StrategyConfig, ticker: str, symbol: str, candles, target: str):
        """波動目標：判斷沒變、持倉中，目標數量（權益 × 權重 ÷ 價格）跟目前差超過 VOL_BAND 就調整。"""
        if cfg.size_mode != "vol" or target == "flat":
            return
        w = vol_weight_of(cfg, candles)
        if not w:
            return
        async with self.ex.sf() as s:
            pos = await get_open_position(s, symbol, cfg.market, cfg.id)
            if pos is None or pos.side != target or pos.qty <= 0:
                return
            qty = pos.qty
        adapter = self.ex.adapters.get(cfg.market)
        bar = candles[-1]
        equity = (await adapter.fetch_wallet()).equity_usdt
        want = equity * w / bar.close
        if abs(want / qty - 1) <= VOL_BAND:
            return
        await self.bus.emit(
            "strategy", cfg.to_dict(), category="signal",
            message=f"策略「{cfg.name}」{ticker} 波動目標：部位 {qty:g} → {want:.6g}（權重 {w:.2f}），"
            f"{'加碼' if want > qty else '減碼'}",
        )
        await self.ex.submit(
            source="strategy", strategy=cfg.name, ticker=ticker, market=cfg.market, action="resize", target=target,
            price=bar.close,
            raw={"strategy_id": cfg.id, "strategy": cfg.strategy, "symbol": ticker, "interval": cfg.interval,
                 "bar_time": bar.time, "from": target, "to": target, "weight": w},
            dedupe_key=f"strategy:{cfg.id}:{ticker}:{bar.time}:resize",
        )

    async def _macro_exit(self, cfg: StrategyConfig, ticker: str):
        """CPI／非農公布前 30 分鐘到公布後 1 小時：這個策略在這個幣有部位就平倉（失敗最多補 MAX_RETRIES 次）。

        策略的判斷不變，所以之後不會自己再進場：要等判斷改變（例如轉空手再轉多）才會進場，跟回測一樣。
        """
        ev = blackout_event(time.time())
        adapter = self.ex.adapters.get(cfg.market)
        if ev is None or adapter is None:
            return
        symbol = await adapter.resolve_symbol(ticker)
        async with self.ex.sf() as s:
            pos = await get_open_position(s, symbol, cfg.market, cfg.id)
            if pos is None or owner_of(await opening_signal(s, pos.id)) != ("strategy", cfg.id):
                return
            last = await last_signal(s, cfg.id, ticker)
            if last is not None and last.status == "accepted":  # 還在處理中
                return
            side = pos.side
        key = (cfg.id, "macro", ticker, ev[0])
        n = self._retries.get(key, 0) + 1
        self._retries[key] = n
        if n > MAX_RETRIES:
            if n == MAX_RETRIES + 1:
                await self.bus.emit(
                    "strategy", cfg.to_dict(), level="error", category="system", notify=True,
                    message=f"策略「{cfg.name}」{ticker} 在{event_label(ev)}公布前平倉，補送 {MAX_RETRIES} 次仍未成功，請手動處理",
                )
            return
        await self.bus.emit(
            "strategy", cfg.to_dict(), level="warn" if n > 1 else "info", category="signal",
            message=f"策略「{cfg.name}」{ticker} {event_label(ev)}即將公布，平掉 {side} 部位，公布後 1 小時內不進場"
            + (f"（第 {n} 次）" if n > 1 else ""),
        )
        await self.ex.submit(
            source="strategy", strategy=cfg.name, ticker=ticker, market=cfg.market, action="flat", target="flat",
            raw={"strategy_id": cfg.id, "strategy": cfg.strategy, "symbol": ticker, "interval": cfg.interval,
                 "bar_time": cfg.state(ticker).get("bar_time"), "from": side, "to": "flat",
                 "macro": ev[1], "event_time": ev[0]},
            dedupe_key=f"strategy:{cfg.id}:{ticker}:macro{ev[0]}:{n}",
        )

    # ------------------------------------------------------------ 判斷和持倉不一致時補救
    async def reconcile(self, config_id: int, ticker: str | None = None):
        """策略只在判斷「改變」時送一次訊號；那次沒成功時，在這裡補救：

        - 判斷是空手，帳上卻還有這個策略開的部位（平倉失敗、或當時被擋）：補送平倉。
        - 最近一次訊號因為系統錯誤（failed，例如網路、交易所暫時錯誤）沒開成：重試。
          被風控規則拒絕的（rejected，例如持倉上限、Bot 停用）不重試；停損停利出場後也不會重新進場。
        每件事最多補 MAX_RETRIES 次，之後只記錄錯誤，等人處理。
        """
        if ticker is None:
            async with self.ex.sf() as s:
                cfg = await s.get(StrategyConfig, config_id)
                tickers = list(cfg.symbols) if cfg else []
            for t in tickers:
                await self.reconcile(config_id, t)
            return
        async with self.ex.sf() as s:
            cfg = await s.get(StrategyConfig, config_id)
            if not cfg or not cfg.enabled or ticker not in cfg.symbols or cfg.target(ticker) is None:
                return
            adapter = self.ex.adapters.get(cfg.market)
            if adapter is None:
                return
            symbol = await adapter.resolve_symbol(ticker)
            last = await last_signal(s, cfg.id, ticker)
            if last is not None and last.status == "accepted":  # 還在處理中
                return
            pos = await get_open_position(s, symbol, cfg.market, cfg.id)
            target = cfg.target(ticker)

            if target == "flat":
                if pos is None or owner_of(await opening_signal(s, pos.id)) != ("strategy", cfg.id):
                    return
                key, why = (cfg.id, "close", pos.id), f"{ticker} 判斷是空手，但帳上還有它開的 {pos.symbol} {pos.side} 部位"
                raw = {"strategy_id": cfg.id, "strategy": cfg.strategy, "symbol": ticker, "interval": cfg.interval,
                       "bar_time": cfg.state(ticker).get("bar_time"), "from": pos.side, "to": "flat", "reconcile": True}
            else:
                if last is None or last.status != "failed" or last.target != target:
                    return
                if cfg.macro_blackout and blackout_event(time.time()):  # 避開時段不補開倉，等窗口過了再補
                    return
                if pos is not None and pos.side == target:
                    return
                if pos is None and await unrecorded_on_exchange(s, adapter, symbol):
                    # 上次可能其實有成交（例如逾時），只是帳本沒記到：不重試，避免開出第二個部位
                    key = (cfg.id, "held", last.id)
                    if key not in self._retries:
                        self._retries[key] = 1
                        await self.bus.emit(
                            "strategy", cfg.to_dict(), level="error", category="system", notify=True,
                            message=f"策略「{cfg.name}」上次開倉沒有成功，但交易所上 {symbol} 的部位比帳本記的多，"
                            "可能其實有成交。為避免重複開倉不自動重試，請到交易所確認",
                        )
                    return
                raw = dict(last.raw_payload or {})
                key, why = (cfg.id, "open", ticker, raw.get("bar_time"), target), f"{ticker} 上次{SIDE_ZH[target]}單沒有成功（{last.reject_reason}）"

        n = self._retries.get(key, 0) + 1
        self._retries[key] = n
        if n > MAX_RETRIES:
            if n == MAX_RETRIES + 1:
                await self.bus.emit(
                    "strategy", cfg.to_dict(), level="error", category="system", notify=True,
                    message=f"策略「{cfg.name}」{why}，已補送 {MAX_RETRIES} 次仍未成功，不再自動補送，請手動處理",
                )
            return
        await self.bus.emit(
            "strategy", cfg.to_dict(), level="warn", category="signal",
            message=f"策略「{cfg.name}」{why}，補送{'平倉' if target == 'flat' else '開倉'}（第 {n} 次）",
        )
        await self.ex.submit(
            source="strategy", strategy=cfg.name, ticker=ticker, market=cfg.market, action=target, target=target,
            raw=raw | {"retry": n}, dedupe_key=f"strategy:{cfg.id}:{'/'.join(map(str, key[1:]))}:retry{n}",
        )


def vol_weight_of(cfg: StrategyConfig, candles) -> float | None:
    """波動目標的策略：最後一根收盤時這個幣的權重；其他下單方式回傳 None。"""
    if cfg.size_mode != "vol" or not cfg.size_value:
        return None
    return vol_weight([c.close for c in candles], INTERVAL_SECONDS[cfg.interval], cfg.size_value, len(cfg.symbols))


async def last_signal(s, strategy_id: int, ticker: str) -> Signal | None:
    """這個策略在這個幣最近送出的訊號。"""
    recent = (await s.scalars(
        select(Signal).where(Signal.source == "strategy").order_by(Signal.id.desc()).limit(500)
    )).all()
    return next((x for x in recent if (x.raw_payload or {}).get("strategy_id") == strategy_id
                 and normalize_ticker(x.ticker) == ticker), None)


async def opening_signal(s, position_id: int) -> Signal | None:
    """開這個部位的那筆成交，是哪個訊號送的。"""
    t = await s.scalar(
        select(Trade).where(Trade.position_id == position_id).order_by(Trade.executed_at, Trade.id).limit(1)
    )
    return await s.get(Signal, t.signal_id) if t and t.signal_id else None


async def unrecorded_on_exchange(s, adapter, symbol: str) -> bool:
    """交易所上這個交易對的部位是否比帳本記的（所有策略的部位合計）多出至少最小下單金額。
    合約看持倉數量；現貨看幣的數量。同一個幣有其他策略在持倉時，只看多出來的部分。"""
    recorded = sum(p.qty for p in await open_positions(s, symbol, adapter.market))
    price = await adapter.fetch_price(symbol)
    remote = await adapter.fetch_positions()
    if remote is not None:
        held = sum(p.qty for p in remote if p.symbol == symbol)
    else:
        wallet = await adapter.fetch_wallet()
        base = adapter.base_asset(symbol)
        held = sum(a.free + a.locked for a in wallet.assets if a.asset == base)
    return (held - recorded) * price >= adapter.min_notional(symbol)


def pyramid_due(candles, side: str, ref: float, k: float) -> float | None:
    """最後一根收盤比 ref 往有利方向多走了幾個 ATR(14)；達到 k 才回傳，否則 None。"""
    a = atr([c.high for c in candles], [c.low for c in candles], [c.close for c in candles], 14)[-1]
    if not a:
        return None
    moved = (candles[-1].close - ref) * (1 if side == "long" else -1) / a
    return moved if moved >= k else None
