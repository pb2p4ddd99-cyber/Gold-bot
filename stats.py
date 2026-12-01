import time
import backtest

MIN_BY_DIRECTION = 15   # если сделок в этом направлении меньше, берём статистику по всем

def get_stats(cfg, direction):
    now = time.time()
    src, bars = backtest.fetch_history(cfg, now)
    if not bars:
        return None
    closed = [t for t in backtest.run_backtest(bars) if backtest.is_closed(t)]
    by_dir = [t for t in closed if t["dir"] == direction]
    use, by = (by_dir, True) if len(by_dir) >= MIN_BY_DIRECTION else (closed, False)
    if len(use) < 5:
        return None
    probs = []
    for idx in range(3):
        st = backtest.tp_stats(use, idx)
        probs.append(st[2] if st else None)
    days = max(1, round((bars[-1]["t"] - bars[0]["t"]) / 86400))
    return {"n": len(use), "p": probs, "days": days, "by_dir": by}

def stats_text(cfg, direction):
    st = get_stats(cfg, direction)
    if not st:
        return ""
    fmt = lambda x: "—" if x is None else f"{x * 100:.0f}%"
    word = "ШОРТ" if direction == "SELL" else "ЛОНГ"
    scope = f"{word}, " if st["by_dir"] else ""
    p = st["p"]
    text = (f"📊 Как проходили такие сделки (~{st['days']} дн., {scope}{st['n']} шт.):\n"
            f"TP1 {fmt(p[0])} • TP2 {fmt(p[1])} • TP3 {fmt(p[2])}")
    if st["n"] < 30:
        text += "\n⚠️ Выборка мала"
    text += "\nЭто история, а не гарантия."
    return text
