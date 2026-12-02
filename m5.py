import os, json, time, urllib.request, urllib.parse, urllib.error
from datetime import datetime, timezone, timedelta

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()

# ---------- Инструменты ----------
INSTRUMENTS = {
    "XAUUSD": {"title": "GOLD | ЗОЛОТО | XAUUSD", "yahoo": ["XAUUSD=X", "GC=F"], "spread": 0.30},
    "BTCUSD": {"title": "BITCOIN | БИТКОИН | BTCUSD", "yahoo": ["BTC-USD"], "spread": 15.0},
}

# ---------- Правила стратегии (только цена, без индикаторов) ----------
SWING_N = 3              # свеч с каждой стороны для Swing High / Swing Low
PULLBACK_MIN = 0.2       # откат не меньше 20% предыдущего движения
PULLBACK_MAX = 0.6       # и не больше 60% («небольшая коррекция»)
ZONE = 0.1               # «дошла до уровня»: в пределах 10% от размера отката
SL_BUFFER = 0.1          # запас стопа за экстремум отката: 10% от размера отката
TP_R = (0.5, 1.0, 1.5)   # TP1, TP2, TP3 в долях размера стопа (как в твоём образце)
MAX_SWING_AGE = 72       # уровень не старше N свечей M5 (72 = 6 часов)
MAX_SIGNAL_AGE_MIN = 30  # не отправлять сигнал старше N минут
CATCHUP_BARS = 6         # при опоздании запуска проверяем последние N свечей (6 = 30 минут)
TZ_OFFSET = 4            # часовой пояс для времени в разборе (Тбилиси = +4)
STATE_FILE = "state.json"
WINDOW = 240             # сколько последних свечей использовать
SCAN_HOURS = 12          # разбор: сколько часов назад искать сетапы
# -------------------------------------------------------------

def fetch_bars(symbol, now, rng="2d", closed_only=False, fresh=True):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol) + f"?interval=5m&range={rng}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    d = json.loads(urllib.request.urlopen(req, timeout=60).read())
    r = d["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    bars = []
    for t, o, h, l, c in zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"]):
        if None in (o, h, l, c):
            continue
        if closed_only and t + 300 > now:
            continue
        bars.append({"t": t, "o": o, "h": h, "l": l, "c": c})
    if len(bars) < 120:
        return None
    if fresh and bars[-1]["t"] < now - 20 * 60:
        return None                # рынок закрыт или данные устарели
    return bars

def get_bars(cfg, now, rng="2d", closed_only=False, fresh=True):
    for sym in cfg["yahoo"]:
        try:
            bars = fetch_bars(sym, now, rng, closed_only, fresh)
            if bars:
                return sym, bars
        except Exception as e:
            print("Нет данных", sym, e)
    return None, None

def swings(bars, n):
    highs, lows = [], []
    for i in range(n, len(bars) - n):
        h, l = bars[i]["h"], bars[i]["l"]
        left_h = max(b["h"] for b in bars[i - n:i])
        right_h = max(b["h"] for b in bars[i + 1:i + n + 1])
        left_l = min(b["l"] for b in bars[i - n:i])
        right_l = min(b["l"] for b in bars[i + 1:i + n + 1])
        if h >= left_h and h > right_h:
            highs.append((i, h))
        if l <= left_l and l < right_l:
            lows.append((i, l))
    return highs, lows

def pf(x):
    return f"{x:.2f}"

def check(bars, highs, lows, direction):
    """Проверка сетапа. Возвращает (сигнал или None, список (ok, текст) для разбора)."""
    last = len(bars) - 1
    sell = direction == "SELL"
    pts, opp = (lows, highs) if sell else (highs, lows)
    nm = "Swing Low" if sell else "Swing High"
    log = []
    if len(pts) < 2:
        return None, [(False, "мало данных: нет двух уровней")]
    i, level = pts[-1]
    prev_level = pts[-2][1]
    trend_ok = level < prev_level if sell else level > prev_level
    if trend_ok:
        log.append((True, f"Тренд {'вниз' if sell else 'вверх'}: {nm} {pf(level)} "
                          f"{'ниже' if sell else 'выше'} предыдущего {pf(prev_level)}"))
    else:
        log.append((False, f"Нет тренда {'вниз' if sell else 'вверх'}: {nm} {pf(level)} "
                           f"не {'ниже' if sell else 'выше'} предыдущего {pf(prev_level)}"))
        return None, log
    age = last - i
    if age > MAX_SWING_AGE:
        log.append((False, f"Уровень слишком старый ({age} свечей, допустимо {MAX_SWING_AGE})"))
        return None, log
    before = [p for (j, p) in opp if j < i]
    if not before:
        log.append((False, "Нет предыдущего движения для оценки отката"))
        return None, log
    ref = before[-1]
    leg = (ref - level) if sell else (level - ref)
    if leg <= 0:
        log.append((False, "Предыдущее движение не определено"))
        return None, log
    extreme, f = None, None
    for j in range(i + 1, last + 1):
        b = bars[j]
        if extreme is not None:
            pull = (extreme - level) if sell else (level - extreme)
            tol = ZONE * pull
            if pull > PULLBACK_MAX * leg:
                log.append((False, f"Откат слишком большой: {round(pull / leg * 100)}% предыдущего хода "
                                   f"(допустимо до {round(PULLBACK_MAX * 100)}%)"))
                return None, log
            if pull >= PULLBACK_MIN * leg:
                touched = b["l"] <= level + tol if sell else b["h"] >= level - tol
                if touched:
                    f = j
                    break
            if (b["l"] < level - tol) if sell else (b["h"] > level + tol):
                log.append((False, "Цена ушла за уровень без нормального отката"))
                return None, log
        if extreme is None:
            extreme = b["h"] if sell else b["l"]
        else:
            extreme = max(extreme, b["h"]) if sell else min(extreme, b["l"])
    if extreme is None:
        log.append((False, "После уровня ещё нет свечей"))
        return None, log
    pull = (extreme - level) if sell else (level - extreme)
    if f is None:
        c = bars[last]["c"]
        gap = (c - level) if sell else (level - c)
        if pull < PULLBACK_MIN * leg:
            log.append((False, f"Откат мал: {round(pull / leg * 100)}% предыдущего хода "
                               f"(нужно от {round(PULLBACK_MIN * 100)}%)"))
        else:
            log.append((True, f"Откат {round(pull / leg * 100)}% предыдущего хода (допустимо "
                              f"{round(PULLBACK_MIN * 100)}-{round(PULLBACK_MAX * 100)}%)"))
            log.append((False, f"Цена ещё не дошла до уровня {pf(level)}: сейчас {pf(c)}, "
                               f"до уровня {pf(abs(gap))}"))
        return None, log
    log.append((True, f"Откат {round(pull / leg * 100)}% предыдущего хода"))
    back = last - f
    if back > 1:
        log.append((False, f"Цена дошла до уровня {back} свечей назад, сигнал уже не свежий"))
        return None, log
    sl = extreme + SL_BUFFER * pull if sell else extreme - SL_BUFFER * pull
    risk = abs(sl - level)
    tps = [level - k * risk for k in TP_R] if sell else [level + k * risk for k in TP_R]
    c = bars[last]["c"]
    if (c <= tps[0]) if sell else (c >= tps[0]):
        log.append((False, f"Цена уже ушла дальше TP1 (сейчас {pf(c)})"))
        return None, log
    log.append((True, f"Цена дошла до уровня {pf(level)}: сигнал"))
    sig = {"dir": direction, "entry": level, "sl": sl, "tps": tps, "risk": risk,
           "level": level, "t": bars[f]["t"], "back": back,
           "key": f"{direction}:{bars[i]['t']}"}
    return sig, log

def detect(bars):
    bars = bars[-WINDOW:]
    if len(bars) < 40:
        return None
    highs, lows = swings(bars, SWING_N)
    for d in ("SELL", "BUY"):
        sig, _ = check(bars, highs, lows, d)
        if sig:
            return sig
    return None

def format_signal(cfg, sig):
    word = "ЛОНГ" if sig["dir"] == "BUY" else "ШОРТ"
    t = sig["tps"]
    return (f"{word}\n\n{cfg['title']}\n\nЗона входа: {pf(sig['entry'])}\n\n"
            f"Цели:\n→ TP1: {pf(t[0])}\n→ TP2: {pf(t[1])}\n→ TP3: {pf(t[2])}\n\n"
            f"Стоп: {pf(sig['sl'])}")

def fmt_dt(t):
    dt = datetime.fromtimestamp(t, timezone.utc) + timedelta(hours=TZ_OFFSET)
    return dt.strftime("%d.%m %H:%M")

def parse_at(text, now):
    """'ЧЧ:ММ' или 'ДД.ММ ЧЧ:ММ' по времени Тбилиси -> секунды UTC, либо None."""
    text = text.strip()
    if not text:
        return None
    try:
        local_now = datetime.fromtimestamp(now, timezone.utc) + timedelta(hours=TZ_OFFSET)
        if "." in text:
            d, hm = text.split()
            day, mon = d.split(".")
            hh, mm = hm.split(":")
            dt = local_now.replace(month=int(mon), day=int(day), hour=int(hh), minute=int(mm),
                                   second=0, microsecond=0)
        else:
            hh, mm = text.split(":")
            dt = local_now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            if dt > local_now:
                dt -= timedelta(days=1)
        return dt.timestamp() - TZ_OFFSET * 3600
    except Exception:
        return None

def scan_setups(bars, hours=SCAN_HOURS):
    seen, out = set(), []
    n = len(bars)
    for k in range(max(60, n - hours * 12), n):
        sig = detect(bars[:k + 1])
        if sig and sig["key"] not in seen:
            seen.add(sig["key"])
            out.append((bars[k]["t"], sig))
    return out

def format_status(name, cfg, src, bars):
    highs, lows = swings(bars[-WINDOW:], SWING_N)
    hi = pf(highs[-1][1]) if highs else "нет"
    lo = pf(lows[-1][1]) if lows else "нет"
    return (f"🔧 Проверка M5 • {name} (ручной запуск)\n"
            f"Источник: {src}, последняя свеча {fmt_dt(bars[-1]['t'])} (Тбилиси)\n"
            f"Цена: {pf(bars[-1]['c'])}\n"
            f"Последний Swing High: {hi} • Swing Low: {lo}")

def format_explain(name, bars):
    bw = bars[-WINDOW:]
    highs, lows = swings(bw, SWING_N)
    lines = [f"🔍 Разбор M5 • {name} (до {fmt_dt(bars[-1]['t'])}, Тбилиси)", "",
             f"Сетапы за последние {SCAN_HOURS} ч:"]
    found = scan_setups(bars)
    if not found:
        lines.append("• сетапов не было")
    for t, sig in found:
        lines.append(f"• {fmt_dt(t)} {'ШОРТ' if sig['dir'] == 'SELL' else 'ЛОНГ'}: цена дошла до уровня {pf(sig['level'])}")
    lines += ["", "Сейчас:"]
    for d in ("SELL", "BUY"):
        _, log = check(bw, highs, lows, d)
        lines.append("ШОРТ:" if d == "SELL" else "ЛОНГ:")
        for ok, text in log:
            lines.append(("✅ " if ok else "❌ ") + text)
    return "\n".join(lines)

def send(text):
    data = urllib.parse.urlencode(
        {"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": "true"}
    ).encode()
    urllib.request.urlopen(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage", data, timeout=30
    )

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"sent": []}

def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f)

def handle(name, cfg, now, manual, at_text, target):
    src, bars = get_bars(cfg, now, "5d" if at_text else "2d", closed_only=bool(target))
    if not bars:
        print(name, ": нет свежих данных (рынок закрыт или источник недоступен)")
        if manual:
            send(f"🔧 {name}: свежих данных нет (рынок закрыт или источник недоступен).")
        return
    if target:
        bars = [b for b in bars if b["t"] + 300 <= target]
        if len(bars) < 120:
            send(f"🔧 {name}: на это время данных не хватает (Yahoo отдаёт M5 за последние дни).")
            return
    if manual:
        send(format_status(name, cfg, src, bars))
        send(format_explain(name, bars))
        if target:
            return          # разбор прошлого момента: сигналы не шлём
    state = load_state()
    n = len(bars)
    found = None
    for k in range(max(60, n - CATCHUP_BARS), n):
        sig = detect(bars[:k + 1])
        if sig and f"{name}:{sig['key']}" not in state["sent"]:
            found = sig                      # берём самый свежий неотправленный сетап
    if not found:
        print(name, ": сигнала нет")
        return
    sig = found
    key = f"{name}:{sig['key']}"
    sell = sig["dir"] == "SELL"
    cur = bars[-1]["c"]
    age = (now - sig["t"]) / 60
    gone = (cur <= sig["tps"][0]) if sell else (cur >= sig["tps"][0])
    if age > MAX_SIGNAL_AGE_MIN:
        print(f"{name}: сигнал устарел ({age:.0f} мин), не отправляю")
    elif gone:
        print(f"{name}: цена уже ушла дальше TP1 (сейчас {pf(cur)}), не отправляю")
    else:
        text = format_signal(cfg, sig)
        if age > 7:
            text += f"\n\n⏱ Касание было {age:.0f} мин назад, сейчас цена {pf(cur)}"
        try:
            import stats
            extra = stats.stats_text(cfg, sig["dir"])
            if extra:
                text += "\n\n" + extra
        except Exception as e:
            print("Статистика недоступна:", e)
        send(text)
        print(name, ": сигнал отправлен:", key)
    state["sent"] = (state["sent"] + [key])[-100:]
    save_state(state)

def main():
    now = time.time()
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    at_text = os.environ.get("CHECK_AT", "").strip() if manual else ""
    target = None
    if at_text:
        target = parse_at(at_text, now)
        if target is None:
            send("🔧 Не понял время. Пиши так: 17:58 или 30.11 17:58 (время Тбилиси).")
            return
    errors = []
    for name, cfg in INSTRUMENTS.items():
        try:
            handle(name, cfg, now, manual, at_text, target)
        except Exception as e:
            print("Ошибка", name, e)
            errors.append(name)
    if errors:
        raise SystemExit("Ошибки по инструментам: " + ", ".join(errors))

if __name__ == "__main__":
    main()
