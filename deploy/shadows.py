"""透過 API 批次管理影子策略（在自己的電腦執行，不用登入伺服器）。

用法（預設只預覽，不會改任何東西；確認後加 --apply）：
  python3 deploy/shadows.py --status [關鍵字]
        列出策略的執行狀態（最後執行時間、最後判斷的 K 棒、目前判斷、錯誤訊息），
        名稱含關鍵字的才列，例如 --status 15m
  python3 deploy/shadows.py --trades [關鍵字]
        列出策略記錄到的交易（影子策略是虛擬交易）：次數、淨損益、第一筆、最後平倉、持倉中
  python3 deploy/shadows.py --vp [--apply]
        把線上啟用中的 4h 條件組合器策略改成 +VP 版（進場加「收盤 > 上週 POC」、出場加「收盤 < 上週 POC」，
        名稱加「｜+VP」），並各建一個原版的影子策略「｜影子 原版」當對照組
  python3 deploy/shadows.py --breakout [--apply]
        替每個幣建一個「4h 動能突破」影子策略（vol_breakout 預設參數，有 SMA200 濾網，下跌趨勢不進場）
  python3 deploy/shadows.py --active [--apply]
        替每個幣建一個「4h 動能突破 積極版」影子策略：不用 SMA200 濾網、實體 > 1.5 倍 ATR、
        量 > 2 倍平均、持有 12 根（2 天）。下跌趨勢裡也會進場
  python3 deploy/shadows.py --go-active [--leverage 2] [--apply]
        每個幣的實盤改跑「4h 動能突破 積極版」：停用原本的 4h 實盤策略（保留紀錄）、建立實盤積極版
        （下單金額照抄原策略，槓桿預設 ×2，不加碼），並刪除所有影子策略
  python3 deploy/shadows.py --dip15 [--apply]
        替每個幣建一個 15m「急跌買進」影子策略（vol_dip 預設參數）
  python3 deploy/shadows.py --leverage 2 --group sma|breakout|active|dip [--apply]
        批次修改槓桿。槓桿是下單規則，改了不會重設策略的觀察狀態
  python3 deploy/shadows.py --check
        列出「帳上有部位、但 +VP 版判斷是空手」的幣（系統不會自動平掉改規則前開的倉）

新建的影子策略照抄線上 4h 合約策略的下單規則和槓桿，不加碼。重複執行會跳過已經存在的。

需要環境變數：TRADEBOT_URL=https://你的網域 TRADEBOT_TOKEN=<登入 token>
token：儀表板登入後，瀏覽器開發者工具 Console 執行 localStorage.getItem("tradebot.token")
"""
import copy, json, os, sys, urllib.error, urllib.request
from datetime import datetime, timezone

URL = os.environ["TRADEBOT_URL"].rstrip("/")
TOKEN = os.environ["TRADEBOT_TOKEN"]
APPLY = "--apply" in sys.argv

# 影子策略種類：(策略, 週期, 名稱, 參數)
KINDS = {
    "--breakout": ("vol_breakout", "4h", "4h 動能突破（大陽線＋爆量）", {}),
    "--active": ("vol_breakout", "4h", "4h 動能突破 積極版",
                 {"body_atr": 1.5, "vol_mult": 2.0, "trend_len": 0, "hold_bars": 12}),
    "--dip15": ("vol_dip", "15m", "15m 急跌買進（大陰線＋爆量）", {}),
}

CLOSE = {"kind": "price", "field": "close"}
POC = {"kind": "vp_poc", "period": "week", "rows": 60, "value_area": 70}
SUFFIX_VP, SUFFIX_SHADOW = "｜+VP", "｜影子 原版"
BODY = ["name", "strategy", "symbol", "market", "interval", "params", "enabled", "enter_on_enable", "mode",
        "size_mode", "size_value", "leverage", "stop_loss_pct", "take_profit_pct", "pyramid_atr", "pyramid_max", "pyramid_frac"]


def call(method, path, body=None):
    req = urllib.request.Request(URL + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{method} {path} 失敗：{e.code} {e.read().decode()[:300]}")


def has_vp(rules):
    return any(c["right"].get("kind") == "vp_poc" or c["left"].get("kind") == "vp_poc"
               for g in ("long_entry", "long_exit") for c in rules[g]["conditions"])


def with_vp(rules):
    r = copy.deepcopy(rules)
    if r["long_entry"]["logic"] != "and" or (len(r["long_exit"]["conditions"]) > 1 and r["long_exit"]["logic"] != "or"):
        return None, "進場不是「全部成立」或出場不是「任一成立」，沒辦法直接加條件"
    if len(r["long_entry"]["conditions"]) >= 10 or len(r["long_exit"]["conditions"]) >= 10:
        return None, "條件已經 10 個（上限）"
    r["long_entry"]["conditions"].append({"left": CLOSE, "cmp": ">", "right": POC})
    r["long_exit"]["logic"] = "or"
    r["long_exit"]["conditions"].append({"left": CLOSE, "cmp": "<", "right": POC})
    return r, None


def ticker(sym):  # "BTC/USDT:USDT" → "BTCUSDT"
    return sym.split(":")[0].replace("/", "").upper()


def done(n, verb, unit="個"):
    print(f"\n已{verb} {n} {unit}" if APPLY else f"\n以上只是預覽（會{verb} {n} {unit}）；確認沒問題後加 --apply")
    sys.exit()


configs = call("GET", "/api/strategies")
names = {c["name"] for c in configs}
live4h = [c for c in configs if c["mode"] == "live" and c["enabled"] and c["market"] == "futures" and c["interval"] == "4h"]

if "--status" in sys.argv:
    i = sys.argv.index("--status")
    kw = sys.argv[i + 1] if i + 1 < len(sys.argv) and not sys.argv[i + 1].startswith("--") else ""
    rows = [c for c in configs if kw in c["name"]]
    print(f"現在 UTC {datetime.now(timezone.utc):%m-%d %H:%M}；{len(rows)} 個策略\n")
    for c in rows:
        bar = datetime.fromtimestamp(c["last_bar_time"], timezone.utc).strftime("%m-%d %H:%M") if c.get("last_bar_time") else "—"
        ran = (c.get("last_run_at") or "—")[5:16].replace("T", " ")
        state = "啟用" if c["enabled"] else "停用"
        err = f"  錯誤：{c['last_error'][:80]}" if c.get("last_error") else ""
        print(f"  {c['name'][:40]:<40} {state} {c['mode']:<6} 最後執行 {ran}  K 棒 {bar}  判斷 {c.get('last_target') or '—'}{err}")
    sys.exit()

if "--trades" in sys.argv:
    i = sys.argv.index("--trades")
    kw = sys.argv[i + 1] if i + 1 < len(sys.argv) and not sys.argv[i + 1].startswith("--") else ""
    rows = [r for r in call("GET", "/api/strategies/performance")["strategies"] if kw in r["config"]["name"]]
    print(f"{len(rows)} 個策略（交易次數＝已平倉，持倉中另列）\n")
    for r in rows:
        c = r["config"]
        last = (r.get("last_trade") or "—")[5:16].replace("T", " ")
        first = (r.get("first_trade") or "—")[5:16].replace("T", " ")
        held = "；持倉中 " + "、".join(f"{o['side']} 開於 {o['opened_at'][5:16].replace('T', ' ')}" for o in r["open"]) if r["open"] else ""
        print(f"  {c['name'][:40]:<40} 建立 {(c.get('created_at') or '—')[5:16].replace('T', ' ')}  "
              f"交易 {r['trades']} 次  淨損益 {r['net']:+.2f}  第一筆 {first}  最後平倉 {last}{held}")
    sys.exit()

if "--check" in sys.argv:
    positions = {(ticker(p["symbol"]), p["market"]): p for p in call("GET", "/api/positions")}
    vp = [c for c in configs if c["mode"] == "live" and c["enabled"] and c["name"].endswith(SUFFIX_VP)]
    print(f"+VP 策略 {len(vp)} 個：")
    stuck = 0
    for c in vp:
        p = positions.get((ticker(c["symbol"]), c["market"]))
        hold = p["side"] if p else "空手"
        target = c["last_target"] or "（還沒判斷，等下一根 4h 收盤）"
        mark = ""
        if p and c["last_target"] and c["last_target"] != p["side"]:
            mark = "  ← 帳上有部位但判斷不同，不會自動平倉"
            stuck += 1
        print(f"  {c['symbol']:<10} 判斷 {target:<8} 帳上 {hold}{mark}")
    print(f"\n需要你決定是否手動平倉：{stuck} 個" if stuck else "\n沒有需要處理的部位")
    sys.exit()

if "--leverage" in sys.argv and "--go-active" not in sys.argv:
    lev = int(sys.argv[sys.argv.index("--leverage") + 1])
    group = sys.argv[sys.argv.index("--group") + 1] if "--group" in sys.argv else ""
    groups = {
        "sma": lambda c: c["strategy"] == "rules" and (c["name"].endswith(SUFFIX_VP) or c["name"].endswith(SUFFIX_SHADOW)),
        "breakout": lambda c: c["strategy"] == "vol_breakout" and KINDS["--active"][2] not in c["name"],
        "active": lambda c: c["strategy"] == "vol_breakout" and KINDS["--active"][2] in c["name"],
        "dip": lambda c: c["strategy"] == "vol_dip",
    }
    if group not in groups:
        raise SystemExit("--group 要指定 " + "、".join(groups))
    pick = [c for c in configs if groups[group](c)]
    print(f"{group} 組：{len(pick)} 個策略，槓桿改成 ×{lev}\n")
    n = 0
    for c in pick:
        if c.get("leverage") == lev:
            print(f"  已經是 ×{lev}：{c['name']}")
            continue
        print(f"  {'修改' if APPLY else '將修改'}：{c['name']}  ×{c.get('leverage')} → ×{lev}")
        if APPLY:
            call("PUT", f"/api/strategies/{c['id']}", {**{k: c.get(k) for k in BODY}, "leverage": lev})
        n += 1
    done(n, "修改")

if "--go-active" in sys.argv:
    # 每個幣的實盤改跑積極版突破：停用原本的實盤策略（保留紀錄）→ 建立實盤積極版 → 刪除所有影子策略
    strategy, interval, label, params = KINDS["--active"]
    lev = int(sys.argv[sys.argv.index("--leverage") + 1]) if "--leverage" in sys.argv else 2
    positions = {(ticker(p["symbol"]), p["market"]): p for p in call("GET", "/api/positions")}
    print(f"線上啟用中的 4h 合約實盤策略：{len(live4h)} 個；積極版槓桿 ×{lev}\n")
    for c in live4h:
        coin = ticker(c["symbol"]).removesuffix("USDT")
        name = f"{coin} {label}"
        print(f"  {c['symbol']}")
        if c["strategy"] == strategy and c["params"] == params:
            print(f"    已經是積極版：{c['name']}")
            continue
        p = positions.get((ticker(c["symbol"]), "futures"))
        if p:
            print(f"    ⚠ 帳上有 {p['side']} 部位，停用原策略後不會自動平倉，請自己決定要不要手動平")
        print(f"    {'停用' if APPLY else '將停用'}：{c['name']}")
        new = {
            "name": name, "strategy": strategy, "symbol": c["symbol"], "market": "futures", "interval": interval,
            "params": params, "enabled": True, "enter_on_enable": True, "mode": "live",
            "size_mode": c.get("size_mode"), "size_value": c.get("size_value"), "leverage": lev,
            "stop_loss_pct": c.get("stop_loss_pct"), "take_profit_pct": c.get("take_profit_pct"),
            "pyramid_atr": None, "pyramid_max": None, "pyramid_frac": None,
        }
        size = f"{c['size_mode']} {c['size_value']}" if c.get("size_mode") else "設定頁規則"
        print(f"    {'建立' if APPLY else '將建立'}實盤：{name}（{size} ×{lev}，不加碼）")
        if APPLY:
            call("PUT", f"/api/strategies/{c['id']}", {**{k: c.get(k) for k in BODY}, "enabled": False})
            call("POST", "/api/strategies", new)
    shadows = [c for c in configs if c["mode"] == "shadow"]
    print(f"\n影子策略 {len(shadows)} 個，{'刪除' if APPLY else '將刪除'}（連同虛擬交易紀錄）")
    for c in shadows:
        if APPLY:
            call("DELETE", f"/api/strategies/{c['id']}")
    print("\n完成" if APPLY else "\n以上只是預覽；確認沒問題後加 --apply")
    sys.exit()

kind = next((KINDS[a] for a in KINDS if a in sys.argv), None)
if kind:
    strategy, interval, label, params = kind
    print(f"線上啟用中的 4h 合約策略：{len(live4h)} 個\n")
    n = 0
    for c in live4h:
        coin = ticker(c["symbol"]).removesuffix("USDT")
        name = f"{coin} {label}｜影子"
        size = f"{c['size_mode']} {c['size_value']} ×{c['leverage']}" if c.get("size_mode") else "設定頁規則"
        if name in names:
            print(f"  已存在：{name}")
            continue
        print(f"  {'建立' if APPLY else '將建立'}：{name}（{c['symbol']} {interval}，{size}，不加碼）")
        if APPLY:
            call("POST", "/api/strategies", {
                "name": name, "strategy": strategy, "symbol": c["symbol"], "market": "futures", "interval": interval,
                "params": params, "enabled": True, "enter_on_enable": True, "mode": "shadow",
                "size_mode": c.get("size_mode"), "size_value": c.get("size_value"), "leverage": c.get("leverage"),
                "stop_loss_pct": c.get("stop_loss_pct"), "take_profit_pct": c.get("take_profit_pct"),
                "pyramid_atr": None, "pyramid_max": None, "pyramid_frac": None,
            })
        n += 1
    done(n, "建立", "個影子策略")

if "--vp" not in sys.argv:
    raise SystemExit(__doc__)

print(f"線上啟用中的 4h 合約策略：{len(live4h)} 個\n")
n_shadow = n_update = 0
for c in live4h:
    if c["strategy"] != "rules":
        print(f"  跳過「{c['name']}」：不是條件組合器策略（{c['strategy']}）")
        continue
    if has_vp(c["params"]["rules"]):
        print(f"  已經是 +VP 版：{c['name']}")
        continue
    vp_rules, why = with_vp(c["params"]["rules"])
    if why:
        print(f"  跳過「{c['name']}」：{why}")
        continue
    base = {k: c.get(k) for k in BODY}
    pyr = f"加碼 {c['pyramid_atr']}×ATR ×{c['pyramid_max']}" if c.get("pyramid_atr") else "不加碼"
    size = f"{c['size_mode']} {c['size_value']} ×{c['leverage']}" if c.get("size_mode") else "設定頁規則"
    print(f"  {c['symbol']}（{size}，{pyr}）")

    shadow_name = c["name"][:64 - len(SUFFIX_SHADOW)] + SUFFIX_SHADOW
    if shadow_name in names:
        print(f"    影子已存在：{shadow_name}")
    else:
        print(f"    {'建立' if APPLY else '將建立'}影子：{shadow_name}")
        if APPLY:
            call("POST", "/api/strategies", {**base, "name": shadow_name, "mode": "shadow", "enabled": True, "enter_on_enable": True})
        n_shadow += 1

    new_name = c["name"][:64 - len(SUFFIX_VP)] + SUFFIX_VP
    print(f"    {'修改' if APPLY else '將修改'}：{c['name']} → {new_name}（加上上週 POC 進出場條件）")
    if APPLY:
        call("PUT", f"/api/strategies/{c['id']}", {**base, "name": new_name, "params": {"rules": vp_rules}, "enter_on_enable": True})
    n_update += 1

if APPLY:
    print(f"\n已建立 {n_shadow} 個影子、修改 {n_update} 個策略。下一根 4h 收盤後執行 --check 檢查部位")
else:
    print(f"\n以上只是預覽（會建立 {n_shadow} 個影子、修改 {n_update} 個策略）；確認沒問題後加 --apply")
