import { useQuery } from "@tanstack/react-query";
import { lazy, Suspense, useEffect, useState } from "react";
import { NavLink, Navigate, Route, Routes } from "react-router-dom";
import { api, getToken, isLive, modeLabel, setToken, type BotSettings } from "./api/client";
import { useLiveEvents } from "./api/useLiveEvents";
import { setGameMode, useGameMode } from "./gameMode";
import { Login } from "./pages/Login";

// 各頁按需載入：打開哪一頁才下載那一頁的程式（策略頁、K 線圖頁比較大）
const Dashboard = lazy(() => import("./pages/Dashboard").then((m) => ({ default: m.Dashboard })));
const ChartPage = lazy(() => import("./pages/ChartPage").then((m) => ({ default: m.ChartPage })));
const Strategies = lazy(() => import("./pages/Strategies").then((m) => ({ default: m.Strategies })));
const PositionsPage = lazy(() => import("./pages/Positions").then((m) => ({ default: m.PositionsPage })));
const Wallet = lazy(() => import("./pages/Wallet").then((m) => ({ default: m.Wallet })));
const News = lazy(() => import("./pages/News").then((m) => ({ default: m.News })));
const Activity = lazy(() => import("./pages/Activity").then((m) => ({ default: m.Activity })));
const Settings = lazy(() => import("./pages/Settings").then((m) => ({ default: m.Settings })));

const NAV = [
  ["/", "總覽"], ["/chart", "K 線圖"], ["/strategies", "策略"], ["/positions", "倉位"], ["/wallet", "錢包"],
  ["/news", "新聞"], ["/activity", "操作軌跡"], ["/settings", "設定"],
];

/** 側邊欄常駐顯示目前的帳戶；正式帳戶用醒目的紅色，避免忘記正在用真錢。 */
function ModeBadge() {
  const bot = useQuery({ queryKey: ["bot"], queryFn: () => api<BotSettings>("/api/bot") });
  if (!bot.data) return null;
  const live = isLive(bot.data);
  return <div className={`mode-badge${live ? " live" : ""}`} title="在後端 .env 設定 EXECUTION_MODE / TESTNET">{live && "⚠ "}{modeLabel(bot.data)}</div>;
}

function Shell() {
  const connected = useLiveEvents();
  const game = useGameMode();
  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">📈 TradeBot</div>
        <ModeBadge />
        <button className="btn small game-toggle" aria-pressed={game} onClick={() => setGameMode(!game)}>{game ? "🎮 遊戲模式：開" : "🎮 遊戲模式"}</button>
        <nav className="nav">
          {NAV.map(([to, label]) => <NavLink key={to} to={to} end={to === "/"}>{label}</NavLink>)}
        </nav>
        <div className="sidebar-foot">
          <span><span className="dot" style={{ background: connected ? "var(--up)" : "var(--down)" }} /> {connected ? "即時連線中" : "連線中斷，重連中…"}</span>
          <button className="btn small" onClick={() => setToken(null)}>登出</button>
        </div>
      </aside>
      <main>
        <Suspense fallback={<div className="empty">載入中…</div>}>
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/chart" element={<ChartPage />} />
          <Route path="/strategies" element={<Strategies />} />
          <Route path="/positions" element={<PositionsPage />} />
          <Route path="/wallet" element={<Wallet />} />
          <Route path="/news" element={<News />} />
          <Route path="/activity" element={<Activity />} />
          <Route path="/settings" element={<Settings />} />
          <Route path="*" element={<Navigate to="/" />} />
        </Routes>
        </Suspense>
      </main>
    </div>
  );
}

export function App() {
  const [token, setTok] = useState(getToken);
  useEffect(() => {
    const onAuth = () => setTok(getToken());
    window.addEventListener("tradebot-auth", onAuth);
    return () => window.removeEventListener("tradebot-auth", onAuth);
  }, []);
  return token ? <Shell /> : <Login />;
}
