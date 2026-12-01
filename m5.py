import os
import json
import time
import threading
import urllib.request
import urllib.parse
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone, timedelta

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()
GOLD_USE_PAXG = os.environ.get("GOLD_USE_PAXG", "0").strip() == "1"
MIN_SIGNAL_SCORE = int(os.environ.get("MIN_SIGNAL_SCORE", "0"))
TV_WEBHOOK_SECRET = os.environ.get("TV_WEBHOOK_SECRET", "").strip()
WEBHOOK_PORT = int(os.environ.get("WEBHOOK_PORT") or os.environ.get("PORT") or "0")

INSTRUMENTS = {
    "XAUUSD": {
        "title": "GOLD | ЗОЛОТО | XAUUSD",
        "source": "bybit_paxg" if GOLD_USE_PAXG else "yahoo",
        "bybit_symbol": "PAXGUSDT",
        "yahoo": ["XAUUSD=X", "GC=F"],
        "spread": 0.30,
    },
    "BTCUSD": {
        "title": "BITCOIN | БИТКОИН | BTCUSD",
        "source": "bybit",
        "bybit_symbol": "BTCUSDT",
        "yahoo": ["BTC-USD"],
        "spread": 15.0,
    },
}

SWING_N = 3
PULLBACK_MIN = 0.2
PULLBACK_MAX = 0.6
ZONE = 0.1
SL_BUFFER = 0.1
TP_R = (0.5, 1.0, 1.5)
MAX_SWING_AGE = 72
MAX_SIGNAL_AGE_MIN = 15
TZ_OFFSET = 4
STATE_FILE = "state.json"
WINDOW = 240
SCAN_HOURS = 12
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "0"))

STATE_LOCK = threading.Lock()


def http_get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_bybit_bars(symbol, now, limit=350, closed_only=False, fresh=True):
    url = (
        "https://api.bybit.com/v5/market/kline"
        f"?category=linear&symbol={urllib.parse.quote(symbol)}&interval=5&limit={limit}"
    )
    d = http_get_json(url, timeout=15)
    if d.get("retCode") != 0:
        raise RuntimeError(f"Bybit error: {d.get('retMsg')}")
    rows = d["result"]["list"]
    bars = []
    for row in reversed(rows):
        t = int(row[0]) // 1000
        o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
        if closed_only and t + 300 > now:
            continue
        bars.append({"t": t, "o": o, "h": h, "l": l, "c": c})
    if len(bars) < 120:
        return None
    if fresh and bars[-1]["t"] < now - 10 * 60:
        return None
    return bars


def fetch_yahoo_bars(symbol, now, rng="2d", closed_only=False, fresh=True):
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        + urllib.parse.quote(symbol)
        + f"?interval=5m&range={rng}"
    )
    d = http_get_json(url, timeout=30)
    r = d["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    bars = []
    for t, o, h, l, c in zip(r["timestamp"], q["open"], q["high"], q["low"], q["close"]):
        if None in (o, h, l, c):
            continue
        if closed_only and t + 300 > now:
            continue
        bars.append({"t": int(t), "o": float(o), "h": float(h), "l": float(l), "c": float(c)})
    if len(bars) < 120:
        return None
    if fresh and bars[-1]["t"] < now - 20 * 60:
        return None
    return bars


def get_bars(cfg, now, rng="2d", closed_only=False, fresh=True):
    if cfg.get("source") in ("bybit", "bybit_paxg") and cfg.get("bybit_symbol"):
        try:
            bars = fetch_bybit_bars(cfg["bybit_symbol"], now, limit=350, closed_only=closed_only, fresh=fresh)
            if bars:
                return f"bybit:{cfg['bybit_symbol']}", bars
        except Exception as e:
            print("Нет данных Bybit", cfg["bybit_symbol"], e)

    for sym in cfg.get("yahoo", []):
        try:
            bars = fetch_yahoo_bars(sym, now, rng, closed_only, fresh)
            if bars:
                return f"yahoo:{sym}", bars
        except Exception as e:
            print("Нет данных Yahoo", sym, e)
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


def calc_quality_score(pull_ratio, back, risk, tp1_dist, spread):
    score = 20

    if back == 0:
        score += 20
    elif back == 1:
        score += 10

    mid_diff = abs(pull_ratio - 0.40)
    if mid_diff <= 0.08:
        score += 20
    elif mid_diff <= 0.15:
        score += 12
    else:
        score += 6

    if spread > 0:
        ratio_to_spread = tp1_dist / spread
        if ratio_to_spread >= 5:
            score += 20
        elif ratio_to_spread >= 2.5:
            score += 12
        else:
            score += 4
    else:
        score += 15

    if risk > 0:
        score += 15

    return max(10, min(95, int(round(score))))


def check(bars, highs, lows, direction, spread=0.0):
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

    pull_ratio = pull / leg
    tp1_dist = abs(tps[0] - level)
    score = calc_quality_score(pull_ratio, back, risk, tp1_dist, spread)

    log.append((True, f"Цена дошла до уровня {pf(level)}: сигнал (качество {score}%)"))
    sig = {
        "dir": direction,
        "entry": level,
        "sl": sl,
        "tps": tps,
        "risk": risk,
        "level": level,
        "t": bars[f]["t"],
        "back": back,
        "pull_pct": round(pull_ratio * 100),
        "score": score,
        "key": f"{direction}:{bars[i]['t']}",
    }
    return sig, log


def detect(bars, spread=0.0):
    bars = bars[-WINDOW:]
    if len(bars) < 40:
        return None
    highs, lows = swings(bars, SWING_N)
    for d in ("SELL", "BUY"):
        sig, _ = check(bars, highs, lows, d, spread=spread)
        if sig:
            return sig
    return None


def format_signal(cfg, sig):
    word = "ЛОНГ" if sig["dir"] == "BUY" else "ШОРТ"
    t = sig["tps"]
    return (
        f"{word}\n\n{cfg['title']}\n"
        f"Оценка сетапа: {sig['score']}% (откат {sig['pull_pct']}%)\n\n"
        f"Зона входа: {pf(sig['entry'])}\n\n"
        f"Цели:\n→ TP1: {pf(t[0])}\n→ TP2: {pf(t[1])}\n→ TP3: {pf(t[2])}\n\n"
        f"Стоп: {pf(sig['sl'])}"
    )


def fmt_dt(t):
    dt = datetime.fromtimestamp(t, timezone.utc) + timedelta(hours=TZ_OFFSET)
    return dt.strftime("%d.%m %H:%M")


def parse_at(text, now):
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


def scan_setups(bars, spread=0.0, hours=SCAN_HOURS):
    seen, out = set(), []
    n = len(bars)
    for k in range(max(60, n - hours * 12), n):
        sig = detect(bars[:k + 1], spread=spread)
        if sig and sig["key"] not in seen:
            seen.add(sig["key"])
            out.append((bars[k]["t"], sig))
    return out


def format_status(name, cfg, src, bars):
    highs, lows = swings(bars[-WINDOW:], SWING_N)
    hi = pf(highs[-1][1]) if highs else "нет"
    lo = pf(lows[-1][1]) if lows else "нет"
    return (
        f"🔧 Проверка M5 • {name} (ручной запуск)\n"
        f"Источник: {src}, последняя свеча {fmt_dt(bars[-1]['t'])} (Тбилиси)\n"
        f"Цена: {pf(bars[-1]['c'])}\n"
        f"Последний Swing High: {hi} • Swing Low: {lo}"
    )


def format_explain(name, cfg, bars):
    bw = bars[-WINDOW:]
    highs, lows = swings(bw, SWING_N)
    spread = cfg.get("spread", 0.0)
    lines = [
        f"🔍 Разбор M5 • {name} (до {fmt_dt(bars[-1]['t'])}, Тбилиси)",
        "",
        f"Сетапы за последние {SCAN_HOURS} ч:",
    ]
    found = scan_setups(bars, spread=spread)
    if not found:
        lines.append("• сетапов не было")
    for t, sig in found:
        lines.append(
            f"• {fmt_dt(t)} {'ШОРТ' if sig['dir'] == 'SELL' else 'ЛОНГ'}: "
            f"уровень {pf(sig['level'])} ({sig['score']}%)"
        )
    lines += ["", "Сейчас:"]
    for d in ("SELL", "BUY"):
        _, log = check(bw, highs, lows, d, spread=spread)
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


def handle(name, cfg, now, manual, at_text, target, quiet_errors=False):
    src, bars = get_bars(cfg, now, "5d" if at_text else "2d", closed_only=bool(target))
    if not bars:
        if not quiet_errors:
            print(name, ": нет свежих данных (рынок закрыт или источник недоступен)")
        if manual:
            send(f"🔧 {name}: свежих данных нет (рынок закрыт или источник недоступен).")
        return
    if target:
        bars = [b for b in bars if b["t"] + 300 <= target]
        if len(bars) < 120:
            send(f"🔧 {name}: на это время данных не хватает (мало истории M5).")
            return
    if manual:
        send(format_status(name, cfg, src, bars))
        send(format_explain(name, cfg, bars))
        if target:
            return
    sig = detect(bars, spread=cfg.get("spread", 0.0))
    if not sig:
        return
    if sig["score"] < MIN_SIGNAL_SCORE:
        if not quiet_errors:
            print(f"{name}: оценка {sig['score']}% ниже порога {MIN_SIGNAL_SCORE}%, пропускаю")
        return

    key = f"{name}:{sig['key']}"
    with STATE_LOCK:
        state = load_state()
        if key in state["sent"]:
            return
        age = (now - sig["t"]) / 60
        if age > MAX_SIGNAL_AGE_MIN:
            if not quiet_errors:
                print(f"{name}: сигнал устарел ({age:.0f} мин), не отправляю")
        else:
            send(format_signal(cfg, sig))
            print(name, ": сигнал отправлен:", key)
        state["sent"] = (state["sent"] + [key])[-100:]
        save_state(state)


class WebhookHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", "/health"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"OK")
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path != "/tv-webhook":
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8", errors="replace").strip()
        msg_text = raw
        secret = ""
        try:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                secret = str(payload.get("secret", "")).strip()
                msg_text = str(payload.get("text") or payload.get("message") or raw).strip()
        except Exception:
            pass

        if TV_WEBHOOK_SECRET and secret != TV_WEBHOOK_SECRET:
            self.send_response(403)
            self.end_headers()
            self.wfile.write(b"Forbidden")
            return

        if not msg_text:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"Empty message")
            return

        try:
            send(f"⚡ TradingView:\n\n{msg_text}")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Sent")
        except Exception as e:
            print("Ошибка отправки вебхука:", e)
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"Error")

    def log_message(self, format, *args):
        return


def start_webhook_server(port):
    server = ThreadingHTTPServer(("0.0.0.0", port), WebhookHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    print(f"Webhook-сервер запущен на порту {port} (путь /tv-webhook, health /health)")


def run_once(manual, at_text, target, quiet_errors=False):
    now = time.time()
    errors = []
    for name, cfg in INSTRUMENTS.items():
        try:
            handle(name, cfg, now, manual, at_text, target, quiet_errors=quiet_errors)
        except Exception as e:
            print("Ошибка", name, e)
            errors.append(name)
    if errors and not quiet_errors:
        raise SystemExit("Ошибки по инструментам: " + ", ".join(errors))


def main():
    if WEBHOOK_PORT > 0:
        start_webhook_server(WEBHOOK_PORT)

    now = time.time()
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    at_text = os.environ.get("CHECK_AT", "").strip() if manual else ""
    target = None
    if at_text:
        target = parse_at(at_text, now)
        if target is None:
            send("🔧 Не понял время. Пиши так: 17:58 или 30.11 17:58 (время Тбилиси).")
            return

    if POLL_INTERVAL > 0 and not manual:
        print(f"Запуск постоянного цикла проверки каждые {POLL_INTERVAL} сек...")
        while True:
            run_once(manual=False, at_text="", target=None, quiet_errors=True)
            time.sleep(POLL_INTERVAL)
    else:
        run_once(manual=manual, at_text=at_text, target=target, quiet_errors=False)


if __name__ == "__main__":
    main()
