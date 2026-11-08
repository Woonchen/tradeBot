from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import ActivityLog, Order, Signal, Trade
from .deps import require_user

router = APIRouter(prefix="/api", tags=["history"], dependencies=[Depends(require_user)])


def _utc(t: datetime) -> datetime:
    """換成 UTC；沒帶時區的時間當作 UTC。"""
    return t.astimezone(timezone.utc) if t.tzinfo else t.replace(tzinfo=timezone.utc)


@router.get("/signals")
async def list_signals(
    limit: int = Query(100, le=1000), status: str | None = None, s: AsyncSession = Depends(get_session)
):
    q = select(Signal).order_by(Signal.id.desc()).limit(limit)
    if status:
        q = q.where(Signal.status == status)
    return [x.to_dict() for x in (await s.scalars(q)).all()]


@router.get("/signals/{signal_id}")
async def signal_trace(signal_id: int, s: AsyncSession = Depends(get_session)):
    """單一訊號的完整軌跡：訊號 → 訂單 → 成交 → 日誌。"""
    sig = await s.get(Signal, signal_id)
    if not sig:
        raise HTTPException(404)
    orders = (await s.scalars(select(Order).where(Order.signal_id == signal_id).order_by(Order.id))).all()
    trades = (await s.scalars(select(Trade).where(Trade.signal_id == signal_id).order_by(Trade.id))).all()
    logs = (await s.scalars(
        select(ActivityLog).where(ActivityLog.signal_id == signal_id).order_by(ActivityLog.id)
    )).all()
    return {
        "signal": sig.to_dict(),
        "orders": [o.to_dict() for o in orders],
        "trades": [t.to_dict() for t in trades],
        "logs": [x.to_dict() for x in logs],
    }


@router.get("/orders")
async def list_orders(limit: int = Query(100, le=1000), s: AsyncSession = Depends(get_session)):
    q = select(Order).order_by(Order.id.desc()).limit(limit)
    return [x.to_dict() for x in (await s.scalars(q)).all()]


@router.get("/trades")
async def list_trades(
    symbol: str | None = None,
    market: str | None = None,
    limit: int = Query(500, le=5000),
    s: AsyncSession = Depends(get_session),
):
    q = select(Trade).order_by(Trade.id.desc()).limit(limit)
    if symbol:
        q = q.where(Trade.symbol == symbol)
    if market:
        q = q.where(Trade.market == market)
    return [x.to_dict() for x in (await s.scalars(q)).all()]


def _like(term: str) -> str:
    """關鍵字的 LIKE 樣式：% 和 _ 當一般字元。"""
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


@router.get("/activity")
async def activity(
    limit: int = Query(200, le=1000),
    level: str | None = None,
    category: str | None = None,
    before_id: int | None = None,
    q: str | None = Query(None, max_length=200, description="關鍵字；空白分開的每個字都要出現（不分大小寫）"),
    since: datetime | None = Query(None, description="從這個時間（含）開始，ISO 8601"),
    until: datetime | None = Query(None, description="到這個時間（不含）為止，ISO 8601"),
    s: AsyncSession = Depends(get_session),
):
    since, until = since and _utc(since), until and _utc(until)
    if since and until and since >= until:
        raise HTTPException(422, "開始時間要早於結束時間")
    stmt = select(ActivityLog).order_by(ActivityLog.id.desc()).limit(limit)
    if level:
        stmt = stmt.where(ActivityLog.level == level)
    if category:
        stmt = stmt.where(ActivityLog.category == category)
    if before_id:
        stmt = stmt.where(ActivityLog.id < before_id)
    for term in (q or "").split():
        stmt = stmt.where(ActivityLog.message.ilike(_like(term), escape="\\"))
    if since:
        stmt = stmt.where(ActivityLog.ts >= since)
    if until:
        stmt = stmt.where(ActivityLog.ts < until)
    return [x.to_dict() for x in (await s.scalars(stmt)).all()]
