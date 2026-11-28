import os, json, time, urllib.request, urllib.parse, urllib.error
from datetime import datetime, timezone, timedelta

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()

# ---------- Настройки стратегии ----------
SYMBOLS = ["XAUUSD=X", "GC=F"]  # источники цен по порядку (спот, потом фьючерс)
SWING_N = 3             # свеч с каждой стороны для Swing High / Swing Low
MAX_SWING_AGE = 72      # уровень не старше N свечей M5 (72 = 6 часов)
MIN_PULLBACK_ATR = 0.5  # коррекция не меньше N * ATR
MAX_PULLBACK_ATR = 3.0  # и не больше N * ATR («небольшая коррекция»)
BREAK_BUFFER_ATR = 0.1  # пробой: закрытие за уровнем минимум на N * ATR
SL_BUFFER_ATR = 0.2     # запас стопа за экстремум коррекции, в долях ATR
MIN_RISK_ATR = 0.8      # минимальный размер стопа, в долях ATR
MAX_RISK_ATR = 4.5      # если стоп больше, сигнал пропускается
TP_R = (1, 2, 3)        # TP1, TP2, TP3 в множителях риска (R)
MAX_SIGNAL_AGE_MIN = 12 # не отправлять сигнал старше N минут
TZ_OFFSET = 4           # часовой пояс для времени в сообщении (Тбилиси = +4)
STATE_FILE = "state.json"
# -----------------------------------------

def fetch_bars(symbol, now):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol) + "?interval=5m&range=2d")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    d = json.loads(urllib.request.urlopen(req, timeout=30).read())
    r = d["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    bars = []
    for t, o, h, l, c in zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"]):
        if None in (o, h, l, c):
            continue
        if t + 300 > now:          # свеча ещё не закрылась
            continue
        bars.append({"t": t, "o": o, "h": h, "l": l, "c": c})
    if len(bars) < 120 or bars[-1]["t"] < now - 20 * 60:
        return None                # мало данных или рынок закрыт
    return bars

def get_bars(now):
    for sym in SYMBOLS:
        try:
            bars = fetch_bars(sym, now)
            if bars:
                return sym, bars
        except Exception as e:
            print("Нет данных", sym, e)
    return None, None

def ema_series(values, n):
    k = 2 / (n + 1)
    out, e = [], values[0]
    for v in values:
        e = v * k + e * (1 - k)
        out.append(e)
    return out

def atr_last(bars, n=14):
    trs = []
    for i in range(1, len(bars)):
        h, l, pc = bars[i]["h"], bars[i]["l"], bars[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    a = sum(trs[:n]) / n
    for tr in trs[n:]:
        a = (a * (n - 1) + tr) / n
    return a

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

def trend_of(bars):
    closes = [b["c"] for b in bars]
    e20, e50 = ema_series(closes, 20), ema_series(closes, 50)
    last = len(bars) - 1
    if e20[last] < e50[last] and e50[last] < e50[last - 8]:
        return "вниз"
    if e20[last] > e50[last] and e50[last] > e50[last - 8]:
        return "вверх"
    return "флэт"

def detect(bars):
    """Возвращает сигнал или None. Работает только по закрытым свечам."""
    last = len(bars) - 1
    atr = atr_last(bars)
    trend = trend_of(bars)
    highs, lows = swings(bars, SWING_N)
    c = bars[last]["c"]
    buf = BREAK_BUFFER_ATR * atr

    if trend == "вниз" and lows:
        i, level = lows[-1]
        mid = bars[i + 1:last]
        if mid and last - i <= MAX_SWING_AGE:
            not_broken = all(b["c"] >= level - buf for b in mid)
            pull_high = max(b["h"] for b in mid)
            prev_highs = [p for (j, p) in highs if j < i]
            structure_ok = (not prev_highs) or pull_high < prev_highs[-1]
            if (not_broken and c < level - buf and structure_ok
                    and MIN_PULLBACK_ATR * atr <= pull_high - level <= MAX_PULLBACK_ATR * atr):
                sl = pull_high + SL_BUFFER_ATR * atr
                risk = max(sl - c, MIN_RISK_ATR * atr)
                if risk <= MAX_RISK_ATR * atr:
                    sl = c + risk
                    return {"dir": "SELL", "entry": c, "sl": sl,
                            "tps": [c - r * risk for r in TP_R], "risk": risk,
                            "level": level, "atr": atr, "t": bars[last]["t"],
                            "key": f"SELL:{bars[i]['t']}"}

    if trend == "вверх" and highs:
        i, level = highs[-1]
        mid = bars[i + 1:last]
        if mid and last - i <= MAX_SWING_AGE:
            not_broken = all(b["c"] <= level + buf for b in mid)
            pull_low = min(b["l"] for b in mid)
            prev_lows = [p for (j, p) in lows if j < i]
            structure_ok = (not prev_lows) or pull_low > prev_lows[-1]
            if (not_broken and c > level + buf and structure_ok
                    and MIN_PULLBACK_ATR * atr <= level - pull_low <= MAX_PULLBACK_ATR * atr):
                sl = pull_low - SL_BUFFER_ATR * atr
                risk = max(c - sl, MIN_RISK_ATR * atr)
                if risk <= MAX_RISK_ATR * atr:
                    sl = c - risk
                    return {"dir": "BUY", "entry": c, "sl": sl,
                            "tps": [c + r * risk for r in TP_R], "risk": risk,
                            "level": level, "atr": atr, "t": bars[last]["t"],
                            "key": f"BUY:{bars[i]['t']}"}
    return None

def fp(x):
    return f"{x:,.2f}".replace(",", " ").replace(".", ",")

def local_time(t):
    dt = datetime.fromtimestamp(t, timezone.utc) + timedelta(hours=TZ_OFFSET)
    return dt.strftime("%H:%M")

def src_note(src):
    if src == "XAUUSD=X":
        return "Источник цен: XAUUSD=X (у брокера цена может чуть отличаться)"
    return ("Источник цен: фьючерс GC=F, он отличается от спота у брокера. "
            "Ориентируйся на расстояния до SL и TP, а не на абсолютные цифры")

def format_signal(sig, src):
    buy = sig["dir"] == "BUY"
    icon = "📈" if buy else "📉"
    lvl = "Swing High" if buy else "Swing Low"
    t = sig["tps"]
    return (
        f"🥇 XAUUSD • M5\n"
        f"{icon} {sig['dir']} — Trend Continuation\n\n"
        f"Цена входа: {fp(sig['entry'])}\n"
        f"Stop Loss: {fp(sig['sl'])}\n"
        f"TP1: {fp(t[0])}\n"
        f"TP2: {fp(t[1])}\n"
        f"TP3: {fp(t[2])}\n"
        f"Таймфрейм: M5\n\n"
        f"Пробит {lvl} {fp(sig['level'])} (свеча {local_time(sig['t'] + 300)}, Тбилиси)\n"
        f"Риск: {fp(sig['risk'])} $ (≈ {str(round(sig['risk'] / sig['atr'], 1)).replace('.', ',')} ATR)\n"
        f"{src_note(src)}\n\n"
        f"Бот только анализирует рынок и не открывает сделки. "
        f"Это не торговый совет: решение и риск на тебе."
    )

def format_status(src, bars):
    highs, lows = swings(bars, SWING_N)
    hi = fp(highs[-1][1]) if highs else "нет"
    lo = fp(lows[-1][1]) if lows else "нет"
    return (
        f"🔧 Проверка M5 (ручной запуск)\n"
        f"Источник: {src}, последняя свеча {local_time(bars[-1]['t'] + 300)} (Тбилиси)\n"
        f"Цена: {fp(bars[-1]['c'])} • ATR(14): {fp(atr_last(bars))}\n"
        f"Тренд: {trend_of(bars)}\n"
        f"Последний Swing High: {hi} • Swing Low: {lo}"
    )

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

def main():
    now = time.time()
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    src, bars = get_bars(now)
    if not bars:
        print("Нет свежих данных (рынок закрыт или источник недоступен)")
        if manual:
            send("🔧 Проверка M5: свежих данных нет (рынок закрыт или источник недоступен).")
        return
    if manual:
        send(format_status(src, bars))
    sig = detect(bars)
    if not sig:
        print("Сигнала нет")
        return
    state = load_state()
    if sig["key"] in state["sent"]:
        print("Этот сигнал уже отправлялся:", sig["key"])
        return
    age = (now - (sig["t"] + 300)) / 60
    if age > MAX_SIGNAL_AGE_MIN:
        print(f"Сигнал устарел ({age:.0f} мин), не отправляю")
    else:
        send(format_signal(sig, src))
        print("Сигнал отправлен:", sig["key"])
    state["sent"] = (state["sent"] + [sig["key"]])[-50:]
    save_state(state)

main()
