import time
import m5, backtest

# Наборы настроек для сравнения: название и что меняем относительно текущих правил
PRESETS = [
    ("Сейчас", {}),
    ("Мягче", {"PULLBACK_MIN": 0.15, "PULLBACK_MAX": 0.75, "ZONE": 0.15}),
    ("Ещё мягче", {"SWING_N": 2, "PULLBACK_MIN": 0.15, "PULLBACK_MAX": 0.8,
                   "ZONE": 0.2, "MAX_SWING_AGE": 120}),
    ("Свинги по 2", {"SWING_N": 2}),
    ("Уровень живёт дольше", {"MAX_SWING_AGE": 144}),
]

def run_preset(bars, overrides):
    saved = {k: getattr(m5, k) for k in overrides}
    for k, v in overrides.items():
        setattr(m5, k, v)
    try:
        trades = backtest.run_backtest(bars)
    finally:
        for k, v in saved.items():
            setattr(m5, k, v)
    return [t for t in trades if backtest.is_closed(t)]

def line(name, closed, days, spread, mult, unit):
    if not closed:
        return f"• {name}: сделок нет"
    n = len(closed)
    per_week = n / max(days / 7, 1)
    rates = []
    for idx in range(3):
        st = backtest.tp_stats(closed, idx)
        rates.append(backtest.pct(st[2]) if st else "-")
    total = sum(backtest.pnl(t, spread) for t in closed) * mult
    weeks = {}
    for t in closed:
        weeks.setdefault(backtest.week_id(t["t"]), []).append(backtest.pnl(t, spread))
    good = sum(1 for v in weeks.values() if sum(v) > 0)
    return (f"• {name}: {n} сд. (≈{per_week:.1f}/нед), TP1 {rates[0]} • TP2 {rates[1]} • TP3 {rates[2]}, "
            f"итог {backtest.sgn(total)} {unit}, прибыльных недель {good} из {len(weeks)}")

def main():
    now = time.time()
    blocks = []
    for name, cfg in m5.INSTRUMENTS.items():
        try:
            src, bars = backtest.fetch_history(cfg, now)
            if not bars:
                blocks.append(f"{cfg['title']}\nнет истории цен")
                continue
            days = max(1, (bars[-1]["t"] - bars[0]["t"]) / 86400)
            unit = "п." if name == "XAUUSD" else "$"
            mult = 100 if name == "XAUUSD" else 1
            lines = [f"{cfg['title']} (~{days:.0f} дн., {src})"]
            for pname, over in PRESETS:
                lines.append(line(pname, run_preset(bars, over), days, cfg["spread"], mult, unit))
            blocks.append("\n".join(lines))
        except Exception as e:
            print("Ошибка", name, e)
    head = "🧪 Сравнение настроек стратегии (расчёт по истории, спред учтён)"
    foot = ("Больше сделок не значит лучше: смотри на проценты целей и прибыльные недели. "
            "Правила проверяются на той же истории, на которой выбираются, поэтому в жизни результат "
            "будет хуже. Это не торговый совет.")
    m5.send(head + "\n\n" + "\n\n".join(blocks) + "\n\n" + foot)

if __name__ == "__main__":
    main()
