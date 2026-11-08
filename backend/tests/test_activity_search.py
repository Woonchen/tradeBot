"""操作軌跡查詢：關鍵字（每個字都要出現、不分大小寫、% _ 當一般字元）、時間區間。"""
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import history
from app.api.deps import require_user
from app.db import get_session
from app.models import ActivityLog

from .test_executor import env  # noqa: F401  (pytest fixture)


def at(day, hour=0):
    return datetime(2026, 11, day, hour, tzinfo=timezone.utc)


async def test_activity_search_by_keyword_and_time(env):  # noqa: F811
    _, sf, _ = env
    async with sf() as s:
        s.add_all([
            ActivityLog(ts=at(1), level="info", category="trade", message="成交：開多 買入 0.01 BTC/USDT:USDT"),
            ActivityLog(ts=at(2), level="warn", category="risk", message="策略「5m 急殺搶反彈」ETHUSDT 未執行：持倉數已達上限"),
            ActivityLog(ts=at(3), level="info", category="trade", message="成交：平多 賣出 0.5 ETH/USDT:USDT，已實現損益 +1.2"),
            ActivityLog(ts=at(4), level="info", category="system", message="回撤 100% 測試"),
        ])
        await s.commit()

    async def session():
        async with sf() as s:
            yield s

    app = FastAPI()
    app.include_router(history.router)
    app.dependency_overrides.update({require_user: lambda: "admin", get_session: session})
    c = TestClient(app)
    msgs = lambda **p: [x["message"] for x in c.get("/api/activity", params=p).json()]  # noqa: E731

    assert len(msgs(q="ethusdt")) == 1 and len(msgs(q="ETH")) == 2  # 不分大小寫
    assert msgs(q="成交 ETH") == ["成交：平多 賣出 0.5 ETH/USDT:USDT，已實現損益 +1.2"]  # 每個字都要出現
    assert msgs(q="100%") == ["回撤 100% 測試"] and msgs(q="1%") == []  # % 不是萬用字元（否則會配對到含「1」的訊息）
    assert len(msgs(since="2026-11-02T00:00:00Z", until="2026-11-04T00:00:00Z")) == 2  # 含開始、不含結束
    assert len(msgs(since="2026-11-03T08:00:00+08:00")) == 2  # 台灣時間 11/3 08:00 = UTC 11/3 00:00
    assert len(msgs(q="成交", since="2026-11-02T00:00:00")) == 1  # 沒帶時區當 UTC，可以跟其他條件一起用
    r = c.get("/api/activity", params={"since": "2026-11-05T00:00:00Z", "until": "2026-11-01T00:00:00Z"})
    assert r.status_code == 422
