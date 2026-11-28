import json, time, urllib.request, urllib.parse
from datetime import datetime, timezone, timedelta
import m5

MAX_HOLD = 288          # сколько свечей M5 держим сделку в тесте (288 = 24 часа)
SPREAD_USD = 0.30       # спред/комиссия на 1 унцию на сделку (0.01 лота = 1 унция)
DEPOSITS = ((300, 0.01), (800, 0.03), (1500, 0.05), (2000, 0.07), (7000, 0.30))
WEEKS_SHOWN = 8         # сколько недель показывать в истории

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
    for b in future:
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
        res.update({"dir": sig["dir"], "score": sig["score"], "t": sig["t"], "risk": sig["risk"]})
        trades.append(res)
    return trades

# ---------- расчёты ----------
def is_closed(t):
    return t["sl"] or t["reached"][2]

def pnl_oz(t):
    """Результат сделки в $ на 1 унцию (0.01 лота). Позиция делится на 3 равные части:
    часть n закрывается на TPn, остальные по стопу. Стоп остаётся на месте. Минус спред."""
    r = t["risk"]
    total = 0.0
    for n in (1, 2, 3):
        if t["reached"][n - 1]:
            total += n * r
        else:
            total -= r
    return total / 3 - SPREAD_USD

def tp_stats(trades, idx):
    wins = sum(1 for t in trades if t["reached"][idx])
    losses = sum(1 for t in trades if t["sl"] and not t["reached"][idx])
    n = wins + losses
    if n == 0:
        return None
    p = wins / n
    return wins, n, p, p * (idx + 1) - (1 - p)

def week_id(t):
    days = int(t // 86400)
    return days - (days + 3) % 7        # понедельник (по UTC)

def week_start_ts(wid):
    return wid * 86400

def max_drawdown(trades):
    cum = peak = dd = 0.0
    for t in sorted(trades, key=lambda x: x["t"]):
        cum += pnl_oz(t)
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return dd

# ---------- форматирование ----------
def num(x, dec=0):
    return f"{x:,.{dec}f}".replace(",", " ").replace(".", ",")

def sgn(x, dec=0):
    return ("+" if x >= 0 else "-") + num(abs(x), dec)

def pct(p):
    return f"{p * 100:.0f}%"

def day(t):
    return (datetime.fromtimestamp(t, timezone.utc) + timedelta(hours=m5.TZ_OFFSET)).strftime("%d.%m")

def week_report(src, trades, now):
    wid = week_id(now)
    wk = [t for t in trades if week_id(t["t"]) == wid]
    closed = [t for t in wk if is_closed(t)]
    opened = len(wk) - len(closed)
    head = ("📊 Итоги недели по сигналам бота (XAUUSD, M5)\n"
            f"Неделя с {day(week_start_ts(wid))}, источник цен: {src}\n"
            "⚠️ Это расчёт по сигналам, а не реальные сделки.\n\n")
    if not closed:
        return head + "На этой неделе закрытых сделок по стратегии не было." + (
            f"\nОткрыто на сейчас: {opened}" if opened else "")
    n = len(closed)
    nb = sum(1 for t in closed if t["dir"] == "BUY")
    hits = sum(sum(t["reached"]) for t in closed)
    stops_pre = sum(1 for t in closed if t["sl"] and not t["reached"][0])
    stops_late = sum(1 for t in closed if t["sl"] and t["reached"][0])
    wins = n - stops_pre
    pnl = sum(pnl_oz(t) for t in closed)
    avg_risk = sum(t["risk"] for t in closed) / n
    dd = max_drawdown(closed)
    lines = [head.rstrip("\n"), "",
             f"— {n} сделок (BUY {nb}, SELL {n - nb})",
             f"— {hits} / {3 * n} тейк-профитов",
             f"— {stops_pre} стопов до TP1" + (f" (и {stops_late} после TP1)" if stops_late else ""),
             f"— {pct(wins / n)} винрейт (дошли до TP1)",
             f"— {sgn(pnl * 100)} пунктов по золоту (1 пункт = 0,01 $, спред {num(SPREAD_USD, 2)} $ учтён)"]
    if opened:
        lines.append(f"— ещё открыто: {opened} (в итоги не вошли)")
    lines += ["", "Расчёт на разный депозит (лот в пересчёте, 0.01 лота = 1 унция):"]
    for dep, lot in DEPOSITS:
        f = lot / 0.01
        profit = pnl * f
        lines.append(f"Депозит ${num(dep)} · Лот {lot:.2f} → {sgn(profit, 2)} $ ({sgn(profit / dep * 100, 1)}%)"
                     f" • просадка −{num(dd * f / dep * 100, 1)}% • стоп ≈ {num(avg_risk * f / dep * 100, 1)}% депозита")
    lines += ["", "Допущения: вход по закрытию свечи пробоя, позиция делится на 3 части (TP1, TP2, TP3), "
              "стоп не переносится, свеча со стопом и целью считается стопом. Реальные результаты "
              "будут хуже: задержки GitHub, проскальзывание, пропущенные сигналы."]
    return "\n".join(lines)

def history_report(src, bars, trades, now):
    closed = [t for t in trades if is_closed(t)]
    days = max(1, round((bars[-1]["t"] - bars[0]["t"]) / 86400))
    head = (f"📈 История стратегии за ~{days} дн. ({day(bars[0]['t'])} — {day(bars[-1]['t'])})\n")
    if not closed:
        return head + "Закрытых сделок за период не было."
    lines = [head.rstrip("\n"), ""]
    profitable = 0
    week_rows = []
    for wid in sorted({week_id(t["t"]) for t in closed}):
        sub = [t for t in closed if week_id(t["t"]) == wid]
        p = sum(pnl_oz(t) for t in sub)
        profitable += 1 if p > 0 else 0
        wr = sum(1 for t in sub if not (t["sl"] and not t["reached"][0])) / len(sub)
        part = " (неполная)" if wid == week_id(bars[0]["t"]) else ""
        week_rows.append((wid, f"{day(week_start_ts(wid))}: {len(sub)} сд., винрейт {pct(wr)}, {sgn(p * 100)} п.{part}"))
    lines.append("По неделям (результат в пунктах, спред учтён):")
    for wid, row in week_rows[-WEEKS_SHOWN:]:
        lines.append("• " + row)
    total = sum(pnl_oz(t) for t in closed)
    lines += ["", f"Прибыльных недель: {profitable} из {len(week_rows)}",
              f"Всего: {len(closed)} сделок, {sgn(total * 100)} пунктов, "
              f"макс. просадка {num(max_drawdown(closed) * 100)} пунктов"]
    lines += ["", "До какой цели доходила цена раньше стопа:"]
    for idx in range(3):
        st = tp_stats(closed, idx)
        if st:
            w, n, p, e = st
            lines.append(f"• TP{idx + 1}: {pct(p)} ({w} из {n}), ожидание {sgn(e, 2)} R")
    lines += ["", "Качество сетапа 0-100 (дошли до TP1):"]
    for name, lo, hi in (("70+", 70, 101), ("50-69", 50, 70), ("до 50", 0, 50)):
        sub = [t for t in closed if lo <= t["score"] < hi]
        st = tp_stats(sub, 0) if sub else None
        lines.append(f"• {name}: {len(sub)} сигн." + (f", TP1 {pct(st[2])}" if st else ""))
    if len(closed) < 30:
        lines.append("⚠️ Сделок меньше 30: выборка мала, выводам доверять нельзя.")
    lines += ["", "Прошлые результаты не гарантируют будущих. Это не торговый совет, "
              "решения и риск остаются за тобой."]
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
        m5.send("📊 Отчёт недели: не удалось получить историю цен. Попробую в следующий раз.")
        return
    trades = run_backtest(bars)
    m5.send(week_report(src, trades, now))
    m5.send(history_report(src, bars, trades, now))

if __name__ == "__main__":
    main()
