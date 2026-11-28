import json, time, urllib.request, urllib.parse
from datetime import datetime, timezone, timedelta
import m5

MAX_HOLD = 288   # сколько свечей M5 держим сделку в тесте (288 = 24 часа)

def fetch_history(symbol, now):
    last_err = None
    for rng in ("60d", "1mo"):
        try:
            url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
                   + urllib.parse.quote(symbol) + f"?interval=5m&range={rng}")
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            d = json.loads(urllib.request.urlopen(req, timeout=60).read())
            r = d["chart"]["result"][0]
            q = r["indicators"]["quote"][0]
            bars = []
            for t, o, h, l, c in zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"]):
                if None in (o, h, l, c) or t + 300 > now:
                    continue
                bars.append({"t": t, "o": o, "h": h, "l": l, "c": c})
            return bars
        except Exception as e:
            last_err = e
    raise last_err

def simulate(sig, future):
    """Идём по свечам после входа. Если свеча задела и стоп, и цель, считаем, что был стоп."""
    sell = sig["dir"] == "SELL"
    reached = [False, False, False]
    for j, b in enumerate(future):
        hit_sl = b["h"] >= sig["sl"] if sell else b["l"] <= sig["sl"]
        if hit_sl:
            return {"reached": reached, "sl": True}
        for n, tp in enumerate(sig["tps"]):
            hit = b["l"] <= tp if sell else b["h"] >= tp
            if hit:
                reached[n] = True
        if reached[2]:
            return {"reached": reached, "sl": False}
    return {"reached": reached, "sl": False}

def run_backtest(bars):
    W = m5.WINDOW
    seen, trades = set(), []
    for k in range(W, len(bars)):
        sig = m5.detect(bars[k + 1 - W:k + 1])
        if not sig or sig["key"] in seen:
            continue
        seen.add(sig["key"])
        res = simulate(sig, bars[k + 1:k + 1 + MAX_HOLD])
        res.update({"dir": sig["dir"], "score": sig["score"], "t": sig["t"]})
        trades.append(res)
    return trades

def tp_stats(trades, idx):
    wins = sum(1 for t in trades if t["reached"][idx])
    losses = sum(1 for t in trades if t["sl"] and not t["reached"][idx])
    n = wins + losses
    if n == 0:
        return None
    p = wins / n
    return wins, n, p, p * (idx + 1) - (1 - p)

def pct(p):
    return f"{p * 100:.0f}%"

def rr(x):
    return f"{x:+.2f}".replace(".", ",") + " R"

def day(t):
    return (datetime.fromtimestamp(t, timezone.utc) + timedelta(hours=m5.TZ_OFFSET)).strftime("%d.%m")

def format_report(src, bars, trades, now):
    days = max(1, round((bars[-1]["t"] - bars[0]["t"]) / 86400))
    head = (f"📊 Бэктест XAUUSD M5 — итоги\n"
            f"Период: {day(bars[0]['t'])} — {day(bars[-1]['t'])} ({days} дн.) • источник: {src}\n")
    if not trades:
        return head + "\nЗа этот период сигналов по стратегии не было."
    nb = sum(1 for t in trades if t["dir"] == "BUY")
    ns = len(trades) - nb
    lines = [head + f"Сигналов: {len(trades)} (BUY {nb}, SELL {ns})", "",
             "Дошла ли цена до цели раньше стопа:"]
    for idx in range(3):
        st = tp_stats(trades, idx)
        if st:
            w, n, p, e = st
            lines.append(f"• TP{idx + 1} ({idx + 1}R): {pct(p)} ({w} из {n}) • ожидание {rr(e)}")
    lines.append("Ожидание: средний результат на сделку, если закрывать всё на этой цели (стоп = -1R).")
    lines += ["", "По качеству сетапа (дошли до TP1):"]
    for name, lo, hi in (("70+", 70, 101), ("50-69", 50, 70), ("до 50", 0, 50)):
        sub = [t for t in trades if lo <= t["score"] < hi]
        st = tp_stats(sub, 0) if sub else None
        lines.append(f"• {name}: {len(sub)} сигн." + (f", TP1 {pct(st[2])}" if st else ""))
    week = [t for t in trades if t["t"] >= now - 7 * 86400]
    w1 = sum(1 for t in week if t["reached"][0])
    l1 = sum(1 for t in week if t["sl"] and not t["reached"][0])
    lines += ["", f"За последние 7 дней: {len(week)} сигн., до TP1 дошли {w1}, стоп до TP1 {l1}"]
    if len(trades) < 30:
        lines.append("⚠️ Сигналов меньше 30: выборка мала, выводам доверять нельзя.")
    lines += ["", "Условия теста: вход по закрытию свечи пробоя, без спреда и комиссий, "
              "проверка каждой свечи без задержек (в жизни часть сигналов пропускается). "
              "Прошлые результаты не гарантируют будущих. Это не торговый совет."]
    return "\n".join(lines)

def main():
    now = time.time()
    src, bars = None, None
    for sym in m5.SYMBOLS:
        try:
            b = fetch_history(sym, now)
            if len(b) > 2000:
                src, bars = sym, b
                break
        except Exception as e:
            print("Нет истории", sym, e)
    if not bars:
        m5.send("📊 Бэктест: не удалось получить историю цен. Попробую в следующий раз.")
        return
    trades = run_backtest(bars)
    m5.send(format_report(src, bars, trades, now))

if __name__ == "__main__":
    main()
