import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api, qs } from "../api/client";
import { fmtTime } from "../format";

interface NewsItem {
  id: number; source: string; category: string | null; title: string; url: string | null;
  published_at: string | null; received_at: string; backfill: boolean; coins: string[];
  /** 收到時間 − 來源發布時間（秒）；舊文章是 null */
  delay: number | null;
}
interface SourceStatus {
  source: string; label: string; ok_at: string | null; error: string | null; error_at: string | null;
  count: number; recent: number; median_delay: number | null;
}

const CATS = ["", "上幣", "下架", "新聞", "維護", "活動"];

/** 秒 → 「12 秒」「3.5 分」「2.1 小時」 */
const fmtDelay = (s: number | null) => {
  if (s === null) return "—";
  const a = Math.abs(s);
  const t = a < 90 ? `${Math.round(a)} 秒` : a < 5400 ? `${(a / 60).toFixed(1)} 分` : `${(a / 3600).toFixed(1)} 小時`;
  return s < 0 ? `早 ${t}` : t;
};

export function News() {
  const [source, setSource] = useState("");
  const [category, setCategory] = useState("");
  const [coin, setCoin] = useState("");
  const [text, setText] = useState("");
  const [q, setQ] = useState("");
  useEffect(() => {
    const t = setTimeout(() => setQ(text.trim()), 400);
    return () => clearTimeout(t);
  }, [text]);

  const sources = useQuery({ queryKey: ["news", "sources"], queryFn: () => api<SourceStatus[]>("/api/news/sources"), refetchInterval: 30_000 });
  const news = useQuery({
    queryKey: ["news", source, category, coin, q],
    queryFn: () => api<NewsItem[]>(`/api/news?${qs({ limit: 200, source, category, coin: coin.trim(), q })}`),
    refetchInterval: 30_000,
  });
  const label = (key: string) => sources.data?.find((x) => x.source === key)?.label ?? key;

  return (
    <>
      <h1>新聞</h1>
      <p className="muted" style={{ margin: "0 0 12px", fontSize: 13 }}>
        自動收集交易所公告與加密貨幣媒體（只收集、不下單），記下來源發布時間和我們收到的時間，之後用來研究哪類新聞對價格有穩定影響。
        「延遲」= 收到 − 發布；第一次抓到的舊文章不算延遲。
      </p>
      <div className="card table-wrap" style={{ marginBottom: 14 }}>
        <table>
          <thead><tr><th>來源</th><th className="num">總則數</th><th className="num">近 7 天</th><th className="num">延遲中位數</th><th>狀態</th></tr></thead>
          <tbody>
            {(sources.data ?? []).map((x) => (
              <tr key={x.source}>
                <td>{x.label}</td>
                <td className="num">{x.count}</td>
                <td className="num">{x.recent}</td>
                <td className="num">{fmtDelay(x.median_delay)}</td>
                <td>{x.error
                  ? <span className="error-text" title={x.error}>錯誤（{x.error_at ? fmtTime(x.error_at) : ""}）</span>
                  : x.ok_at ? <span className="muted">正常，{fmtTime(x.ok_at)}</span> : <span className="muted">尚未抓取</span>}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="toolbar">
        <select value={source} onChange={(e) => setSource(e.target.value)} aria-label="來源">
          <option value="">全部來源</option>
          {(sources.data ?? []).map((x) => <option key={x.source} value={x.source}>{x.label}</option>)}
        </select>
        <div className="seg">{CATS.map((c) => <button key={c} className={category === c ? "on" : ""} onClick={() => setCategory(c)}>{c || "全部"}</button>)}</div>
        <input value={coin} onChange={(e) => setCoin(e.target.value)} placeholder="幣，例如 BTC" style={{ width: 120 }} aria-label="幣" />
        <label className="search-box">
          <span aria-hidden>🔍</span>
          <input type="search" value={text} placeholder="搜尋標題" onChange={(e) => setText(e.target.value)} />
        </label>
      </div>
      {news.isError && <p className="error-text">{(news.error as Error).message}</p>}
      <div className="card table-wrap">
        {news.data && news.data.length === 0 ? <div className="empty">沒有符合條件的新聞</div> : (
          <table>
            <thead><tr><th>收到時間</th><th>來源</th><th>類別</th><th>標題</th><th>幣</th><th className="num">延遲</th></tr></thead>
            <tbody>
              {(news.data ?? []).map((n) => (
                <tr key={n.id}>
                  <td style={{ whiteSpace: "nowrap" }}>{fmtTime(n.received_at)}</td>
                  <td style={{ whiteSpace: "nowrap" }}>{label(n.source)}</td>
                  <td style={{ whiteSpace: "nowrap" }}>{n.category ?? "—"}</td>
                  <td style={{ whiteSpace: "normal", minWidth: 280, overflowWrap: "anywhere" }}>{n.url ? <a href={n.url} target="_blank" rel="noopener noreferrer">{n.title}</a> : n.title}</td>
                  <td>{n.coins.join("、") || <span className="muted">—</span>}</td>
                  <td className="num" style={{ whiteSpace: "nowrap" }}>{n.backfill ? <span className="muted">舊文章</span> : fmtDelay(n.delay)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </>
  );
}
