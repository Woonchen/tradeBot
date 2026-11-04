import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { api, type BotSettings, type Position, type StrategyConfig } from "../api/client";

/** 常見的主流幣，加在持倉、允許交易清單、策略用到的幣後面。 */
const COMMON = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT"];
const OTHER = "__other__";

/** BTC/USDT:USDT（部位用的 ccxt 格式）→ BTCUSDT */
export const toTicker = (s: string) => s.split(":")[0].replace("/", "").toUpperCase();

/**
 * 幣別下拉選單：持倉、允許交易清單、策略用到的幣優先，再來是常見主流幣；
 * 最後一項「其他（自行輸入）」可以輸入清單以外的交易對（按 Enter 或離開輸入框才套用）。
 */
/** 選單裡的幣：[持倉、允許交易清單、策略用到的幣, 其他常見主流幣] */
function useKnownSymbols(): [string[], string[]] {
  const positions = useQuery({ queryKey: ["positions", "open"], queryFn: () => api<Position[]>("/api/positions") });
  const bot = useQuery({ queryKey: ["bot"], queryFn: () => api<BotSettings>("/api/bot") });
  const strategies = useQuery({ queryKey: ["strategies", "configs"], queryFn: () => api<StrategyConfig[]>("/api/strategies") });
  const mine = [...new Set([
    ...(positions.data ?? []).map((p) => toTicker(p.symbol)),
    ...(bot.data?.symbols ?? []).map(toTicker),
    ...(strategies.data ?? []).flatMap((c) => c.symbols.map(toTicker)),
  ])];
  return [mine, COMMON.filter((s) => !mine.includes(s))];
}

export function SymbolSelect({ value, onChange, width = 170 }: { value: string; onChange: (s: string) => void; width?: number }) {
  const [mine, common] = useKnownSymbols();
  const current = toTicker(value);
  const listed = mine.includes(current) || common.includes(current);
  const [custom, setCustom] = useState(!listed);
  const [draft, setDraft] = useState(current);
  useEffect(() => setDraft(current), [current]);
  useEffect(() => { if (listed) setCustom(false); }, [listed]);

  const commit = () => {
    const v = toTicker(draft.trim());
    if (v && v !== current) onChange(v);
  };
  return (
    <span style={{ display: "inline-flex", gap: 6 }}>
      <select
        value={custom ? OTHER : current}
        style={{ width }}
        onChange={(e) => {
          if (e.target.value === OTHER) {
            setCustom(true);
            setDraft("");
          } else {
            setCustom(false);
            onChange(e.target.value);
          }
        }}
      >
        {mine.length > 0 && <optgroup label="持倉、交易清單、策略">{mine.map((s) => <option key={s} value={s}>{s}</option>)}</optgroup>}
        <optgroup label="常見幣種">{common.map((s) => <option key={s} value={s}>{s}</option>)}</optgroup>
        <option value={OTHER}>其他（自行輸入）…</option>
      </select>
      {custom && (
        <input
          autoFocus value={draft} placeholder="例如 PEPEUSDT" style={{ width: 130 }}
          onChange={(e) => setDraft(e.target.value.toUpperCase())}
          onBlur={commit}
          onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); commit(); } }}
        />
      )}
    </span>
  );
}


/** 多選幣種：已選的幣一個個列出來（× 拿掉），下拉選單加幣，也可以自行輸入清單以外的交易對。 */
export function SymbolsField({ value, onChange }: { value: string[]; onChange: (v: string[]) => void }) {
  const [mine, common] = useKnownSymbols();
  const [custom, setCustom] = useState(false);
  const [draft, setDraft] = useState("");
  const add = (list: string[]) => onChange([...value, ...list.map(toTicker).filter((s) => s && !value.includes(s))]);
  const left = (xs: string[]) => xs.filter((s) => !value.includes(s));
  const missing = left(COMMON);
  const commit = () => {
    add([draft.trim()]);
    setDraft("");
    setCustom(false);
  };
  return (
    <span className="symbols-field">
      {value.map((s) => (
        <span key={s} className="badge">
          {s.replace(/USDT$/, "")}
          <button type="button" className="chip-x" aria-label={`拿掉 ${s}`} disabled={value.length === 1}
            title={value.length === 1 ? "至少要有一個幣" : undefined} onClick={() => onChange(value.filter((x) => x !== s))}>×</button>
        </span>
      ))}
      <select value="" style={{ width: 130 }} onChange={(e) => (e.target.value === OTHER ? setCustom(true) : add([e.target.value]))}>
        <option value="">＋ 加幣種</option>
        {left(mine).length > 0 && <optgroup label="持倉、交易清單、策略">{left(mine).map((s) => <option key={s} value={s}>{s}</option>)}</optgroup>}
        {left(common).length > 0 && <optgroup label="常見幣種">{left(common).map((s) => <option key={s} value={s}>{s}</option>)}</optgroup>}
        <option value={OTHER}>其他（自行輸入）…</option>
      </select>
      {custom && (
        <input
          autoFocus value={draft} placeholder="例如 PEPEUSDT" style={{ width: 130 }}
          onChange={(e) => setDraft(e.target.value.toUpperCase())}
          onBlur={commit}
          onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); commit(); } }}
        />
      )}
      {missing.length > 0 && <button type="button" className="btn small" onClick={() => add(missing)}>加入全部主流幣</button>}
    </span>
  );
}
