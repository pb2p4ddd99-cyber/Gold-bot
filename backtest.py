import time
from datetime import datetime, timezone, timedelta
import m5

MAX_HOLD = 288          # сколько свечей M5 держим сделку в тесте (288 = 24 часа)
DEPOSITS = ((300, 0.01), (800, 0.03), (1500, 0.05), (2000, 0.07), (7000, 0.30))  # для золота
WEEKS_SHOWN = 8         # сколько недель показывать в истории

def fetch_history(cfg, now):
    for rng in ("60d", "1mo"):
        src, bars = m5.get_bars(cfg, now, rng, closed_only=True, fresh=False)
        if bars and len(bars) > 2000:
            return src, bars
    return None, None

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
    for k in range(60, len(bars)):
        sig = m5.detect(bars[max(0, k + 1 - W):k + 1])
        if not sig or sig["key"] in seen:
            continue
        seen.add(sig["key"])
        start = k + 1 - sig["back"]
        res = simulate(sig, bars[start:start + MAX_HOLD])
        res.update({"dir": sig["dir"], "t": sig["t"], "risk": sig["risk"]})
        trades.append(res)
    return trades

# ---------- расчёты ----------
def is_closed(t):
    return t["sl"] or t["reached"][2]

def pnl(t, spread):
    """Результат сделки в $ на 1 единицу (1 унция золота или 1 BTC). Позиция делится на 3
    равные части: часть n закрывается на TPn, остальные по стопу. Минус спред."""
    r = t["risk"]
    total = 0.0
    for n in range(3):
        total += m5.TP_R[n] * r if t["reached"][n] else -r
    return total / 3 - spread

def tp_stats(trades, idx):
    wins = sum(1 for t in trades if t["reached"][idx])
    losses = sum(1 for t in trades if t["sl"] and not t["reached"][idx])
    n = wins + losses
    if n == 0:
        return None
    p = wins / n
    return wins, n, p, p * m5.TP_R[idx] - (1 - p)

def week_id(t):
    days = int(t // 86400)
    return days - (days + 3) % 7        # понедельник (по UTC)

def week_start_ts(wid):
    return wid * 86400

def max_drawdown(trades, spread):
    cum = peak = dd = 0.0
    for t in sorted(trades, key=lambda x: x["t"]):
        cum += pnl(t, spread)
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

def week_block(name, cfg, trades, now):
    sp = cfg["spread"]
    wid = week_id(now)
    wk = [t for t in trades if week_id(t["t"]) == wid]
    closed = [t for t in wk if is_closed(t)]
    opened = len(wk) - len(closed)
    title = cfg["title"]
    if not closed:
        return f"{title}\nЗакрытых сделок на этой неделе не было." + (f" Открыто сейчас: {opened}." if opened else "")
    n = len(closed)
    nb = sum(1 for t in closed if t["dir"] == "BUY")
    hits = sum(sum(t["reached"]) for t in closed)
    stops_pre = sum(1 for t in closed if t["sl"] and not t["reached"][0])
    stops_late = sum(1 for t in closed if t["sl"] and t["reached"][0])
    total = sum(pnl(t, sp) for t in closed)
    dd = max_drawdown(closed, sp)
    lines = [title,
             f"— {n} сделок (ЛОНГ {nb}, ШОРТ {n - nb})",
             f"— {hits} / {3 * n} тейк-профитов",
             f"— {stops_pre} стопов до TP1" + (f" (и {stops_late} после TP1)" if stops_late else ""),
             f"— {pct((n - stops_pre) / n)} винрейт (дошли до TP1)"]
    if name == "XAUUSD":
        lines.append(f"— {sgn(total * 100)} пунктов (1 пункт = 0,01 $, спред {num(sp, 2)} $ учтён)")
        lines.append("Расчёт на депозит (0.01 лота = 1 унция):")
        for dep, lot in DEPOSITS:
            f = lot / 0.01
            lines.append(f"Депозит ${num(dep)} · Лот {lot:.2f} → {sgn(total * f, 2)} $ ({sgn(total * f / dep * 100, 1)}%)"
                         f" • просадка −{num(dd * f / dep * 100, 1)}%")
    else:
        lines.append(f"— {sgn(total, 0)} $ на 1 BTC, на 0.01 BTC: {sgn(total * 0.01, 2)} $ (спред {num(sp)} $ на 1 BTC учтён)")
        lines.append(f"— макс. просадка за неделю: {num(dd * 0.01, 2)} $ на 0.01 BTC")
    if opened:
        lines.append(f"— ещё открыто: {opened} (в итоги не вошли)")
    return "\n".join(lines)

def week_report(results, now):
    wid = week_id(now)
    head = ("📊 Итоги недели по сигналам бота (M5)\n"
            f"Неделя с {day(week_start_ts(wid))}\n"
            "⚠️ Это расчёт по сигналам, а не реальные сделки.")
    blocks = [week_block(name, cfg, trades, now) for name, cfg, src, bars, trades in results]
    note = ("Допущения: вход в зоне уровня, позиция делится на 3 части (TP1, TP2, TP3), стоп не переносится, "
            "свеча со стопом и целью считается стопом. Реальные результаты будут хуже: задержки, "
            "проскальзывание, пропущенные сигналы.")
    return head + "\n\n" + "\n\n".join(blocks) + "\n\n" + note

def history_block(name, cfg, src, bars, trades):
    sp = cfg["spread"]
    closed = [t for t in trades if is_closed(t)]
    days = max(1, round((bars[-1]["t"] - bars[0]["t"]) / 86400))
    unit = "п." if name == "XAUUSD" else "$"
    mult = 100 if name == "XAUUSD" else 1
    head = (f"📈 {cfg['title']}\nИстория за ~{days} дн. ({day(bars[0]['t'])} — {day(bars[-1]['t'])}), источник: {src}")
    if not closed:
        return head + "\nЗакрытых сделок за период не было."
    lines = [head, "", f"По неделям (результат в {unit}, спред учтён):"]
    profitable, rows = 0, []
    for wid in sorted({week_id(t["t"]) for t in closed}):
        sub = [t for t in closed if week_id(t["t"]) == wid]
        p = sum(pnl(t, sp) for t in sub) * mult
        profitable += 1 if p > 0 else 0
        wr = sum(1 for t in sub if not (t["sl"] and not t["reached"][0])) / len(sub)
        part = " (неполная)" if wid == week_id(bars[0]["t"]) else ""
        rows.append(f"• {day(week_start_ts(wid))}: {len(sub)} сд., винрейт {pct(wr)}, {sgn(p)} {unit}{part}")
    lines += rows[-WEEKS_SHOWN:]
    total = sum(pnl(t, sp) for t in closed) * mult
    lines += ["", f"Прибыльных недель: {profitable} из {len(rows)}",
              f"Всего: {len(closed)} сделок, {sgn(total)} {unit}, "
              f"макс. просадка {num(max_drawdown(closed, sp) * mult)} {unit}", "",
              "До какой цели доходила цена раньше стопа:"]
    for idx in range(3):
        st = tp_stats(closed, idx)
        if st:
            w, n, p, e = st
            lines.append(f"• TP{idx + 1} ({m5.TP_R[idx]:g}R): {pct(p)} ({w} из {n}), ожидание {sgn(e, 2)} R")
    if len(closed) < 30:
        lines.append("⚠️ Сделок меньше 30: выборка мала, выводам доверять нельзя.")
    return "\n".join(lines)

def main():
    now = time.time()
    results = []
    for name, cfg in m5.INSTRUMENTS.items():
        try:
            src, bars = fetch_history(cfg, now)
            if not bars:
                print(name, ": нет истории")
                continue
            results.append((name, cfg, src, bars, run_backtest(bars)))
        except Exception as e:
            print("Ошибка", name, e)
    if not results:
        m5.send("📊 Отчёт недели: не удалось получить историю цен. Попробую в следующий раз.")
        return
    m5.send(week_report(results, now))
    for name, cfg, src, bars, trades in results:
        m5.send(history_block(name, cfg, src, bars, trades) +
                "\n\nПрошлые результаты не гарантируют будущих. Это не торговый совет, "
                "решения и риск остаются за тобой.")

if __name__ == "__main__":
    main()
