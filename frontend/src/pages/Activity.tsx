import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api, qs, type ActivityLog } from "../api/client";
import { ActivityTimeline } from "../components/ActivityTimeline";

const LEVELS = [["", "全部"], ["info", "一般"], ["warn", "警告"], ["error", "錯誤"]];
const CATEGORIES = [["", "全部"], ["signal", "訊號"], ["order", "下單"], ["trade", "成交"], ["risk", "風控"], ["system", "系統"]];
const HOUR = 3600_000;

/** 時間區間的快速選項：回傳 [起, 迄]（ISO；空字串 = 不限）。 */
const RANGES: [string, string, () => [string, string]][] = [
  ["all", "全部時間", () => ["", ""]],
  ["1h", "1 小時", () => [new Date(Date.now() - HOUR).toISOString(), ""]],
  ["today", "今天", () => { const d = new Date(); d.setHours(0, 0, 0, 0); return [d.toISOString(), ""]; }],
  ["24h", "24 小時", () => [new Date(Date.now() - 24 * HOUR).toISOString(), ""]],
  ["7d", "7 天", () => [new Date(Date.now() - 7 * 24 * HOUR).toISOString(), ""]],
  ["30d", "30 天", () => [new Date(Date.now() - 30 * 24 * HOUR).toISOString(), ""]],
];

/** ISO → <input type="datetime-local"> 的值（本地時間） */
const toLocal = (iso: string) => {
  if (!iso) return "";
  const d = new Date(iso);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
};
const fromLocal = (v: string) => (v ? new Date(v).toISOString() : "");

export function Activity() {
  const [level, setLevel] = useState("");
  const [category, setCategory] = useState("");
  const [limit, setLimit] = useState(200);
  const [text, setText] = useState(""); // 輸入框（打字中）
  const [q, setQ] = useState(""); // 實際查詢的關鍵字（停止打字 0.4 秒後才查）
  const [range, setRange] = useState("all");
  const [[since, until], setSpan] = useState<[string, string]>(["", ""]);

  useEffect(() => {
    const t = setTimeout(() => setQ(text.trim()), 400);
    return () => clearTimeout(t);
  }, [text]);
  useEffect(() => setLimit(200), [level, category, q, since, until]); // 換條件就從頭載入

  const { data = [], isFetching, isError, error } = useQuery({
    queryKey: ["activity", level, category, limit, q, since, until],
    queryFn: () => api<ActivityLog[]>(`/api/activity?${qs({ level, category, limit, q, since, until })}`),
  });
  const pick = (key: string) => {
    setRange(key);
    const r = RANGES.find(([k]) => k === key);
    if (r) setSpan(r[2]());
  };
  const filtered = q !== "" || since !== "" || until !== "" || level !== "" || category !== "";
  const clear = () => { setText(""); setQ(""); setLevel(""); setCategory(""); pick("all"); };

  return (
    <>
      <h1>操作軌跡</h1>
      <div className="toolbar">
        <div className="seg">{LEVELS.map(([v, l]) => <button key={v} className={level === v ? "on" : ""} onClick={() => setLevel(v)}>{l}</button>)}</div>
        <div className="seg">{CATEGORIES.map(([v, l]) => <button key={v} className={category === v ? "on" : ""} onClick={() => setCategory(v)}>{l}</button>)}</div>
      </div>
      <div className="toolbar activity-search">
        <label className="search-box">
          <span aria-hidden>🔍</span>
          <input
            type="search" value={text} placeholder="搜尋關鍵字，例如 BTC 強平（空白分開＝都要有）"
            onChange={(e) => setText(e.target.value)} onKeyDown={(e) => e.key === "Enter" && setQ(text.trim())}
          />
        </label>
        <div className="seg">
          {RANGES.map(([k, l]) => <button key={k} className={range === k ? "on" : ""} onClick={() => pick(k)}>{l}</button>)}
          <button className={range === "custom" ? "on" : ""} onClick={() => setRange("custom")}>自訂</button>
        </div>
        {range === "custom" && (
          <span className="date-range">
            <input type="datetime-local" value={toLocal(since)} onChange={(e) => setSpan([fromLocal(e.target.value), until])} aria-label="開始時間" />
            <span className="muted">～</span>
            <input type="datetime-local" value={toLocal(until)} onChange={(e) => setSpan([since, fromLocal(e.target.value)])} aria-label="結束時間" />
          </span>
        )}
        {filtered && <button className="btn small" onClick={clear}>清除條件</button>}
      </div>
      <p className="muted" style={{ margin: "0 0 10px", fontSize: 13 }}>
        {isFetching ? "查詢中…" : filtered ? `找到 ${data.length}${data.length >= limit ? "+" : ""} 筆` : "最新的事件在最上面"}
        ；點擊帶有訊號的事件，可展開「訊號 → 訂單 → 成交」完整鏈路
      </p>
      {isError && <p className="error-text">{(error as Error).message}</p>}
      <div className="card">
        <ActivityTimeline logs={data} highlight={q.split(/\s+/)} empty={filtered ? "沒有符合條件的事件" : undefined} />
        {data.length >= limit && limit < 1000 && (
          <div style={{ textAlign: "center", marginTop: 12 }}>
            <button className="btn" disabled={isFetching} onClick={() => setLimit(Math.min(limit + 200, 1000))}>載入更多</button>
          </div>
        )}
      </div>
    </>
  );
}
