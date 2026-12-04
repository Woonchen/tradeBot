import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, type BotSettings, type StrategyConfig, type StrategyInfo } from "../api/client";
import { PortfolioBacktest } from "../components/PortfolioBacktest";
import { fmtTime, INTERVAL_SEC } from "../format";
import { TARGET_ZH, NO_ORDER, NO_PYRAMID, orderSummary, type Draft, autoName, defaults, draftOf, coin } from "./strategies/shared";
import { Editor } from "./strategies/Editor";
import { Performance } from "./strategies/Performance";

export function Strategies() {
  const qc = useQueryClient();
  const catalog = useQuery({ queryKey: ["strategies", "catalog"], queryFn: () => api<StrategyInfo[]>("/api/strategies/catalog") });
  const configs = useQuery({ queryKey: ["strategies", "configs"], queryFn: () => api<StrategyConfig[]>("/api/strategies"), refetchInterval: 30_000 });
  const [editing, setEditing] = useState<Draft | null>(null);
  const bot = useQuery({ queryKey: ["bot"], queryFn: () => api<BotSettings>("/api/bot") });

  const toggle = useMutation({
    mutationFn: (c: StrategyConfig) => api(`/api/strategies/${c.id}`, {
      method: "PUT",
      body: JSON.stringify({ ...draftOf(c), enabled: !c.enabled }),
    }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["strategies"] }),
  });
  const remove = useMutation({
    mutationFn: (id: number) => api(`/api/strategies/${id}`, { method: "DELETE" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["strategies"] }),
  });

  if (!catalog.data) return null;
  const labelOf = (key: string) => catalog.data.find((c) => c.key === key)?.label ?? key;
  const newDraft = (): Draft => {
    const first = catalog.data[0];
    return { name: autoName(first.label, "1h"), strategy: first.key, symbols: ["BTCUSDT"], market: "futures", interval: "1h", params: defaults(first), enabled: false, enter_on_enable: false, macro_blackout: false, ...NO_ORDER, ...NO_PYRAMID };
  };

  return (
    <>
      <div className="toolbar" style={{ justifyContent: "space-between" }}>
        <h1 style={{ margin: 0 }}>策略</h1>
        {!editing && <button className="btn primary" onClick={() => setEditing(newDraft())}>＋ 新增策略</button>}
      </div>
      {editing && <Editor key={editing.id ?? "new"} catalog={catalog.data} initial={editing} onDone={() => setEditing(null)} />}
      <div className="card">
        {(configs.data ?? []).length === 0 ? (
          <div className="empty">還沒有策略。按「新增策略」，先回測，再啟用。</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>名稱</th><th>策略</th><th>幣種</th><th>週期</th><th>狀態</th><th>目前判斷</th><th>最後判斷</th><th /></tr></thead>
              <tbody>{configs.data!.map((c) => {
                // bar_time 是 K 棒的開盤時間；判斷發生在這根收盤之後，所以顯示收盤時間
                const last = Math.max(0, ...c.symbols.map((s) => c.states[s]?.bar_time ?? 0));
                return (
                <tr key={c.id}>
                  <td>
                    {c.name}
                    <div className="muted" style={{ fontSize: 12 }}>{orderSummary(c, bot.data)}</div>
                  </td>
                  <td className="muted">{labelOf(c.strategy)}</td>
                  <td style={{ whiteSpace: "normal", minWidth: 140, maxWidth: 220 }}>
                    {c.symbols.map(coin).join("、")}
                    <div className="muted" style={{ fontSize: 12 }}>{c.market === "futures" ? "合約" : "現貨"} · {c.symbols.length} 個幣</div>
                  </td>
                  <td>{c.interval}</td>
                  <td>
                    <span className="badge"><span className="dot" style={{ background: c.enabled ? "var(--up)" : "var(--text-3)" }} />{c.enabled ? "運行中" : "停用"}</span>
                    {c.last_error && <div className="error-text" title={c.last_error}>⚠ {c.last_error.slice(0, 40)}</div>}
                  </td>
                  <td>
                    {/* 依判斷分組：持倉方向列出幣名，空手只寫個數（滑過看幣名） */}
                    <div className="coin-targets">{(["long", "short", "flat", null] as const).map((t) => {
                      const coins = c.symbols.filter((s) => (c.states[s]?.target ?? null) === t).map(coin);
                      if (coins.length === 0) return null;
                      const label = t ? TARGET_ZH[t] : "還沒判斷";
                      return (
                        <span key={t ?? "none"} className={`badge ${t ?? ""}`} title={coins.join("、")}>
                          {label} {t === "flat" || t === null ? `${coins.length} 個` : coins.join("、")}
                        </span>
                      );
                    })}</div>
                  </td>
                  <td className="muted">{last ? `${fmtTime(new Date((last + INTERVAL_SEC[c.interval]) * 1000).toISOString())} 收盤` : "—"}</td>
                  <td style={{ display: "flex", gap: 6 }}>
                    <button className="btn small" disabled={toggle.isPending} onClick={() => toggle.mutate(c)}>{c.enabled ? "停用" : "啟用"}</button>
                    <button className="btn small" onClick={() => setEditing(draftOf(c))}>編輯／回測</button>
                    <button className="btn small danger" disabled={remove.isPending} onClick={() => confirm(`刪除策略「${c.name}」？既有持倉不會自動平倉。`) && remove.mutate(c.id)}>刪除</button>
                  </td>
                </tr>
                );
              })}</tbody>
            </table>
          </div>
        )}
        <p className="muted" style={{ fontSize: 12, marginBottom: 0 }}>
          一個策略可以套用到好幾個幣，每個幣各自判斷、各自持倉；好幾個策略也可以跑同一個幣，各自有自己的部位（槓桿要一樣、不能一多一空）。
          「目前判斷」是每個幣最後一根收盤 K 棒的計算結果，判斷改變時才會下單。策略下單同樣受 Bot 啟用開關、每日虧損上限、停損停利等設定控制。
          自己寫新策略：在 backend/app/strategies/ 新增 Python 檔（參考 ema_cross.py），重新部署後會自動出現在這裡。
        </p>
        {toggle.isError && <p className="error-text">{(toggle.error as Error).message}</p>}
      </div>
      <PortfolioBacktest configs={configs.data ?? []} />
      <Performance labelOf={labelOf} />
    </>
  );
}
