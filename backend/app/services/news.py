"""新聞收集器：定時抓交易所公告與加密貨幣媒體 RSS，每一則記下「來源發布時間」與「我們收到的時間」。

目的是先累積資料再研究（2026-12 起）：
- 免費來源對我們的實際延遲有多少（received_at − published_at）
- 哪一類新聞出現後 5 分鐘、1 小時、4 小時的價格反應是穩定的（價格之後用 K 線對時間補）
所以這裡只收集、不下單。

來源都不用帳號或 API key：
- Binance 公告（上幣、下架、新聞、維護、活動）：官網公告列表的公開 API，30 秒抓一次
- OKX、Bybit 公告：官方公開 API，60 秒一次
- CoinDesk、Cointelegraph、The Block、Decrypt：RSS，60 秒一次
第一次抓某個來源時，已經存在的舊文章標成 backfill（收到時間不代表延遲）。
"""

import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from ..models import NewsItem

log = logging.getLogger(__name__)

UA = "Mozilla/5.0 (compatible; tradebot-news/1.0)"
MAX_BYTES = 2_000_000  # 回應超過這個大小就不解析
TICK = 5  # 秒：多久檢查一次哪些來源該抓了


@dataclass
class Item:
    source_id: str
    title: str
    url: str | None
    published_at: datetime | None
    category: str | None = None


def _ms(v) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(v) / 1000, timezone.utc)
    except (TypeError, ValueError):
        return None


BINANCE_CATALOGS = {48: "上幣", 161: "下架", 49: "新聞", 157: "維護", 93: "活動", 51: "API"}


def parse_binance(data: dict) -> list[Item]:
    out = []
    for cat in (data.get("data") or {}).get("catalogs") or []:
        name = BINANCE_CATALOGS.get(cat.get("catalogId"), cat.get("catalogName"))
        for a in cat.get("articles") or []:
            if a.get("code") and a.get("title"):
                out.append(Item(a["code"], a["title"], f"https://www.binance.com/en/support/announcement/detail/{a['code']}",
                                _ms(a.get("releaseDate")), name))
    return out


OKX_TYPES = {"announcements-new-listings": "上幣", "announcements-delistings": "下架"}


def parse_okx(data: dict) -> list[Item]:
    out = []
    for block in data.get("data") or []:
        for a in block.get("details") or []:
            if a.get("url") and a.get("title"):
                out.append(Item(a["url"], a["title"], a["url"], _ms(a.get("pTime")),
                                OKX_TYPES.get(a.get("annType"), a.get("annType"))))
    return out


BYBIT_TYPES = {"new_crypto": "上幣", "delistings": "下架", "maintenance_updates": "維護", "latest_activities": "活動",
               "latest_bybit_news": "新聞"}


def parse_bybit(data: dict) -> list[Item]:
    out = []
    for a in (data.get("result") or {}).get("list") or []:
        if a.get("url") and a.get("title"):
            key = (a.get("type") or {}).get("key")
            out.append(Item(a["url"], a["title"], a["url"], _ms(a.get("publishTime") or a.get("dateTimestamp")),
                            BYBIT_TYPES.get(key, key)))
    return out


def parse_rss(text: str) -> list[Item]:
    root = ET.fromstring(text)
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip() or None
        guid = (it.findtext("guid") or "").strip() or link
        if not title or not guid:
            continue
        try:
            pub = parsedate_to_datetime(it.findtext("pubDate") or "")
            pub = pub.astimezone(timezone.utc) if pub.tzinfo else pub.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            pub = None
        out.append(Item(guid[:300], title, link, pub, "新聞"))
    return out


@dataclass
class Source:
    key: str
    label: str
    url: str
    every: int  # 秒
    parse: Callable
    json: bool = True


SOURCES = [
    Source("binance", "Binance 公告",
           "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query?type=1&pageNo=1&pageSize=10",
           30, parse_binance),
    Source("okx", "OKX 公告", "https://www.okx.com/api/v5/support/announcements?page=1", 60, parse_okx),
    Source("bybit", "Bybit 公告", "https://api.bybit.com/v5/announcements/index?locale=en-US&limit=20", 60, parse_bybit),
    Source("coindesk", "CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", 60, parse_rss, json=False),
    Source("cointelegraph", "Cointelegraph", "https://cointelegraph.com/rss", 60, parse_rss, json=False),
    Source("theblock", "The Block", "https://www.theblock.co/rss.xml", 60, parse_rss, json=False),
    Source("decrypt", "Decrypt", "https://decrypt.co/feed", 60, parse_rss, json=False),
]

# 標題裡的幣：代號要大寫整個字（避免 "link"、"sol" 這種一般英文字），名稱不分大小寫
COIN_NAMES = {
    "BTC": ["bitcoin"], "ETH": ["ethereum", "ether"], "BNB": [], "SOL": ["solana"], "XRP": ["ripple"],
    "DOGE": ["dogecoin"], "ADA": ["cardano"], "AVAX": ["avalanche"], "LINK": ["chainlink"],
}
_TICKER = re.compile(r"\b(" + "|".join(COIN_NAMES) + r")\b")
_NAME = re.compile(r"\b(" + "|".join(n for ns in COIN_NAMES.values() for n in ns) + r")\b", re.I)
_PAREN = re.compile(r"\(([A-Z][A-Z0-9]{1,9})\)")  # 公告常見的「Monad (MON)」
_NAME_TO = {n: c for c, ns in COIN_NAMES.items() for n in ns}


def coins_in(title: str) -> list[str]:
    found = set(_TICKER.findall(title)) | {_NAME_TO[m.lower()] for m in _NAME.findall(title)} | set(_PAREN.findall(title))
    return sorted(found)


class NewsCollector:
    def __init__(self, sf: async_sessionmaker, client: httpx.AsyncClient | None = None, bus=None,
                 sources: list[Source] | None = None):
        self.sf = sf
        self.bus = bus
        self.sources = sources or SOURCES
        self.client = client or httpx.AsyncClient(timeout=20, headers={"User-Agent": UA}, follow_redirects=True)
        self._next: dict[str, float] = {}
        self._cache: dict[str, dict] = {}  # ETag / Last-Modified，沒更新時來源回 304
        self._has_rows: set[str] = set()  # 資料庫裡已經有這個來源的資料（之後收到的都不是 backfill）
        # 每個來源最近一次抓取的狀態（給 /api/news/sources）
        self.status: dict[str, dict] = {s.key: {"label": s.label, "ok_at": None, "error": None, "error_at": None}
                                        for s in self.sources}

    async def close(self):
        await self.client.aclose()

    async def run(self):
        while True:
            now = time.time()
            for src in self.sources:
                if now >= self._next.get(src.key, 0):
                    self._next[src.key] = now + src.every
                    try:
                        await self.poll(src)
                    except Exception as e:  # 單一來源失敗不影響其他來源
                        log.warning("news %s failed: %r", src.key, e)
                        self.status[src.key].update(error=repr(e)[:300], error_at=datetime.now(timezone.utc).isoformat())
            await asyncio.sleep(TICK)

    async def poll(self, src: Source) -> int:
        """抓一次這個來源，存入新的幾則，回傳新增幾則。"""
        headers = {k: v for k, v in self._cache.get(src.key, {}).items() if v}
        r = await self.client.get(src.url, headers=headers)
        received = datetime.now(timezone.utc)
        if r.status_code == 304:
            self.status[src.key].update(ok_at=received.isoformat(), error=None)
            return 0
        r.raise_for_status()
        if len(r.content) > MAX_BYTES:
            raise RuntimeError(f"回應太大（{len(r.content)} bytes）")
        self._cache[src.key] = {"If-None-Match": r.headers.get("etag"), "If-Modified-Since": r.headers.get("last-modified")}
        items = src.parse(r.json() if src.json else r.text)
        new = await self.store(src.key, items, received)
        self.status[src.key].update(ok_at=received.isoformat(), error=None)
        return len(new)

    async def store(self, source: str, items: list[Item], received: datetime) -> list[NewsItem]:
        uniq: dict[str, Item] = {}
        for it in items:
            uniq.setdefault(it.source_id, it)  # 同一則出現在好幾個分類：留第一個
        if not uniq:
            return []
        async with self.sf() as s:
            backfill = False
            if source not in self._has_rows:
                backfill = not await s.scalar(select(func.count()).select_from(NewsItem).where(NewsItem.source == source))
                self._has_rows.add(source)
            seen = set((await s.scalars(select(NewsItem.source_id).where(
                NewsItem.source == source, NewsItem.source_id.in_(list(uniq))))).all())
            new = [NewsItem(source=source, source_id=k, category=it.category, title=it.title[:1000], url=it.url,
                            published_at=it.published_at, received_at=received, backfill=backfill,
                            coins=coins_in(it.title))
                   for k, it in uniq.items() if k not in seen]
            s.add_all(new)
            await s.commit()
        if self.bus and not backfill:
            for n in new:  # Binance 上幣、下架公告記進操作軌跡（下架另外通知）
                if source == "binance" and n.category in ("上幣", "下架"):
                    await self.bus.emit(
                        "news", n.to_dict(), level="warn" if n.category == "下架" else "info", category="system",
                        notify=n.category == "下架",
                        message=f"{self.status[source]['label']}【{n.category}】{n.title}",
                    )
        return new
