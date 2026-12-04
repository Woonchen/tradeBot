"""新聞收集器：各來源的解析、標題裡的幣、存檔（舊文章標 backfill、重複的不存）、ETag。"""

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base, NewsItem
from app.services.news import NewsCollector, Source, coins_in, parse_binance, parse_bybit, parse_okx, parse_rss

RSS = """<?xml version="1.0"?><rss><channel>
<item><title><![CDATA[Bitcoin slides as ETF outflows grow]]></title><link>https://x.test/a</link>
<guid>https://x.test/a</guid><pubDate>Fri, 04 Dec 2026 05:44:54 +0000</pubDate></item>
<item><title>No date here</title><link>https://x.test/b</link></item>
</channel></rss>"""


def test_parsers():
    b = parse_binance({"data": {"catalogs": [
        {"catalogId": 161, "catalogName": "Delisting", "articles": [{"code": "abc", "title": "Binance Will Delist FOO (FOO)", "releaseDate": 1796277604067}]},
        {"catalogId": 999, "catalogName": "Other", "articles": [{"code": "def", "title": "x", "releaseDate": None}]},
    ]}})
    assert [(i.source_id, i.category) for i in b] == [("abc", "下架"), ("def", "Other")]
    assert b[0].url.endswith("/abc") and b[0].published_at.year == 2026 and b[1].published_at is None
    o = parse_okx({"data": [{"details": [{"annType": "announcements-new-listings", "title": "OKX to list X", "url": "https://o.test/1", "pTime": "1796360418991"}]}]})
    assert o[0].category == "上幣" and o[0].source_id == "https://o.test/1"
    y = parse_bybit({"result": {"list": [{"title": "T", "url": "https://y.test/1", "type": {"key": "delistings"}, "publishTime": 1796302370000}]}})
    assert y[0].category == "下架"
    r = parse_rss(RSS)
    assert r[0].title == "Bitcoin slides as ETF outflows grow" and r[0].published_at.hour == 5 and r[1].published_at is None


def test_coins_in_title():
    assert coins_in("Binance Will Add Monad (MON) on Earn") == ["MON"]
    assert coins_in("Bitcoin and ETH rally; Solana lags") == ["BTC", "ETH", "SOL"]
    assert coins_in("Click the link to read more about the sol-gel process") == []  # 一般英文字不算
    assert coins_in("Chainlink (LINK) integrates") == ["LINK"]


async def _sf():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def test_poll_marks_backfill_then_new_items_and_uses_etag():
    engine, sf = await _sf()
    feed = {"body": RSS, "etag": "v1"}
    seen_headers = []

    def handler(req: httpx.Request):
        seen_headers.append(req.headers.get("if-none-match"))
        if req.headers.get("if-none-match") == feed["etag"]:
            return httpx.Response(304)
        return httpx.Response(200, text=feed["body"], headers={"etag": feed["etag"]})

    src = Source("t", "測試", "https://x.test/rss", 60, parse_rss, json=False)
    c = NewsCollector(sf, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), sources=[src])
    assert await c.poll(src) == 2  # 第一次：既有文章都是 backfill
    assert await c.poll(src) == 0  # 304：沒有更新
    feed["body"] = RSS.replace("<channel>", "<channel><item><title>New XRP news</title><link>https://x.test/c</link>"
                               "<pubDate>Fri, 04 Dec 2026 06:00:00 +0000</pubDate></item>")
    feed["etag"] = "v2"
    assert await c.poll(src) == 1  # 只有新的那則
    async with sf() as s:
        rows = (await s.scalars(select(NewsItem).order_by(NewsItem.id))).all()
    assert [r.backfill for r in rows] == [True, True, False]
    assert rows[2].coins == ["XRP"] and rows[2].source == "t"
    assert seen_headers == [None, "v1", "v1"]
    assert c.status["t"]["ok_at"] and c.status["t"]["error"] is None
    await c.close()
    await engine.dispose()
