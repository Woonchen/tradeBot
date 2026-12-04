import statistics
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import NewsItem
from .deps import require_user

router = APIRouter(prefix="/api/news", tags=["news"], dependencies=[Depends(require_user)])


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _row(n: NewsItem) -> dict:
    d = n.to_dict()
    # 延遲（秒）：我們收到的時間 − 來源標示的發布時間；舊文章（backfill）沒有意義
    d["delay"] = (None if n.backfill or n.published_at is None
                  else (_utc(n.received_at) - _utc(n.published_at)).total_seconds())
    return d


@router.get("")
async def list_news(
    limit: int = Query(100, ge=1, le=1000),
    source: str | None = None,
    category: str | None = None,
    coin: str | None = None,
    q: str | None = Query(None, max_length=100),
    s: AsyncSession = Depends(get_session),
):
    """最新的新聞（依收到時間由新到舊）；coin 例如 BTC，q 比對標題。"""
    stmt = select(NewsItem).order_by(NewsItem.received_at.desc(), NewsItem.id.desc())
    if source:
        stmt = stmt.where(NewsItem.source == source)
    if category:
        stmt = stmt.where(NewsItem.category == category)
    if q:
        stmt = stmt.where(NewsItem.title.ilike(f"%{q}%"))
    rows = (await s.scalars(stmt.limit(limit if not coin else limit * 20))).all()
    if coin:  # coins 是 JSON 陣列，各資料庫的查詢語法不同，在這裡過濾
        c = coin.upper().removesuffix("USDT")
        rows = [r for r in rows if c in (r.coins or [])][:limit]
    return [_row(r) for r in rows]


@router.get("/sources")
async def sources(request: Request, s: AsyncSession = Depends(get_session)):
    """每個來源：抓取狀態、總則數、最近 7 天的延遲中位數（秒）。"""
    collector = getattr(request.app.state, "news", None)
    status = collector.status if collector else {}
    counts = dict((await s.execute(select(NewsItem.source, func.count()).group_by(NewsItem.source))).all())
    since = datetime.now(timezone.utc) - timedelta(days=7)
    recent = (await s.execute(select(NewsItem.source, NewsItem.received_at, NewsItem.published_at).where(
        NewsItem.received_at >= since, NewsItem.backfill.is_(False), NewsItem.published_at.is_not(None)))).all()
    delays: dict[str, list[float]] = {}
    for src, rec, pub in recent:
        delays.setdefault(src, []).append((_utc(rec) - _utc(pub)).total_seconds())
    out = []
    for key in {*status, *counts}:
        d = delays.get(key, [])
        out.append({"source": key, **status.get(key, {"label": key}), "count": counts.get(key, 0),
                    "recent": len(d), "median_delay": statistics.median(d) if d else None})
    return sorted(out, key=lambda x: x["source"])
