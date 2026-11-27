import os, json, re, time, urllib.request, urllib.parse, urllib.error
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone, timedelta

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()
GEMINI_KEY = os.environ["GEMINI_API_KEY"].strip()

MODEL = "gemini-flash-latest"
MIN_CONFIDENCE = 60   # срочный сигнал: уверенность не ниже (в %)
WINDOW_MIN = 20       # срочные сигналы: новости за последние N минут
HORIZON_H = 4         # горизонт оценки в часах
DIGEST_HOURS = (7, 12, 18)   # часы по UTC, когда приходит дайджест
DIGEST_NEWS_H = 6     # дайджест: новости за последние N часов

ASSETS = {
    "XAUUSD": {"name": "Золото", "emoji": "🥇", "yahoo": "GC=F", "pips": False},
    "XAGUSD": {"name": "Серебро", "emoji": "🥈", "yahoo": "SI=F", "pips": False},
    "BTCUSD": {"name": "Биткоин", "emoji": "₿", "yahoo": "BTC-USD", "pips": False},
    "EURUSD": {"name": "Евро/доллар", "emoji": "💶", "yahoo": "EURUSD=X", "pips": True},
}

QUERIES = [
    "gold price", "silver price", "Bitcoin price", "Bitcoin ETF",
    "crypto regulation", "EUR USD", "ECB interest rates",
    "Federal Reserve rates", "US inflation CPI", "US jobs report",
    "US dollar index", "Treasury yields", "Middle East oil gold",
]

def fetch(query, hours=1):
    q = urllib.parse.quote(query + f" when:{hours}h")
    url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
    with urllib.request.urlopen(url, timeout=30) as r:
        root = ET.fromstring(r.read())
    for item in root.iter("item"):
        yield (
            item.findtext("title", ""),
            item.findtext("link", ""),
            item.findtext("pubDate", ""),
        )

def collect(window_min=WINDOW_MIN, hours=1):
    since = datetime.now(timezone.utc) - timedelta(minutes=window_min)
    seen, news = set(), []
    for q in QUERIES:
        try:
            for title, link, pub in fetch(q, hours):
                try:
                    if parsedate_to_datetime(pub) < since:
                        continue
                except Exception:
                    pass
                if title in seen:
                    continue
                seen.add(title)
                news.append((title, link))
        except Exception as e:
            print("Ошибка по теме", q, e)
    return news[:60]

def ema(values, n):
    k = 2 / (n + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e

def rsi(closes, n=14):
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)

def market_stats(symbol):
    """Цена, типичный ход, тренд, RSI и уровни по часовым свечам."""
    try:
        url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
               + urllib.parse.quote(symbol) + "?interval=1h&range=10d")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        d = json.loads(urllib.request.urlopen(req, timeout=30).read())
        q = d["chart"]["result"][0]["indicators"]["quote"][0]
        bars = [(h, l, c) for h, l, c in zip(q["high"], q["low"], q["close"])
                if None not in (h, l, c)]
        n = HORIZON_H
        if len(bars) < 60:
            return None
        closes = [b[2] for b in bars]
        ranges = []
        for i in range(len(bars) - n + 1):
            w = bars[i:i + n]
            ranges.append((max(b[0] for b in w) - min(b[1] for b in w)) / w[-1][2])
        price = closes[-1]
        e20, e50 = ema(closes, 20), ema(closes, 50)
        if price > e20 > e50:
            trend = "вверх"
        elif price < e20 < e50:
            trend = "вниз"
        else:
            trend = "боковик"
        recent = bars[-48:]
        return {
            "price": price,
            "typical": sum(ranges) / len(ranges),
            "change": price / closes[-1 - n] - 1,
            "trend": trend,
            "rsi": rsi(closes),
            "high": max(b[0] for b in recent),
            "low": min(b[1] for b in recent),
        }
    except Exception as e:
        print("Нет данных по цене", symbol, e)
        return None

def fmt_price(x):
    if x >= 1000:
        t = f"{x:,.0f}".replace(",", " ")
    elif x >= 100:
        t = f"{x:.1f}"
    elif x >= 10:
        t = f"{x:.2f}"
    else:
        t = f"{x:.4f}"
    return t.replace(".", ",")

def call_gemini(req):
    for attempt in range(3):
        try:
            return json.loads(urllib.request.urlopen(req, timeout=40).read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 503) and attempt < 2:
                print("Gemini занят, повтор")
                time.sleep(10 * (attempt + 1))
                continue
            raise
        except (TimeoutError, OSError) as e:
            print("Gemini не ответил:", e)
            if attempt < 2:
                time.sleep(10)
                continue
            raise urllib.error.HTTPError(req.full_url, 503, "timeout", {}, None)

def analyze(news, stats, digest=False):
    lines = "\n".join(f"{i+1}. {t}" for i, (t, _) in enumerate(news))
    codes = ", ".join(ASSETS)
    ctx = ""
    for code, s in stats.items():
        if s:
            ctx += (f"{code}: цена {s['price']:.5g}, за последние {HORIZON_H} ч "
                    f"изменение {s['change']*100:+.2f}%, типичный ход за {HORIZON_H} ч "
                    f"{s['typical']*100:.2f}%, часовой тренд: {s['trend']}, "
                    f"RSI {s['rsi']:.0f}, максимум 2 дней {s['high']:.5g} "
                    f"({(s['high']/s['price']-1)*100:+.2f}%), минимум 2 дней "
                    f"{s['low']:.5g} ({(s['low']/s['price']-1)*100:+.2f}%)\n")
    prompt = (
        "Ты аналитик финансовых рынков. Ниже свежие заголовки новостей.\n"
        f"Для каждого актива из списка ({codes}) оцени, куда новости вероятнее всего "
        f"подвинут цену в ближайшие {HORIZON_H} часа. "
        "XAUUSD это золото, XAGUSD серебро, BTCUSD биткоин, EURUSD курс евро к доллару "
        "(up значит евро растёт к доллару). Учитывай доллар, доходности, ставки ФРС и ЕЦБ, "
        "инфляцию, занятость, геополитику, регуляторику крипты. "
        "Если для актива нет значимых новостей или они противоречат друг другу, "
        "ставь neutral и низкую уверенность. Не завышай уверенность. "
        "Если цена уже заметно подвинулась в сторону новости (сопоставимо с типичным "
        "ходом), снижай уверенность: возможно, это уже в цене. "
        "Если новости и график (тренд, RSI) противоречат друг другу, ставь neutral "
        "или заметно снижай уверенность. Если цена вплотную к максимуму или минимуму "
        "в сторону сигнала, или RSI в крайней зоне, упомяни это в поле against.\n"
        + ("Это обзорный дайджест: новости за последние несколько часов. Дай оценку "
           "по каждому активу, даже слабую, и коротко объясни.\n" if digest else "")
        + ("Рыночный контекст:\n" + ctx if ctx else "")
        + "Ответь ТОЛЬКО JSON, где ключи это коды активов:\n"
        '{"XAUUSD": {"bias": "up" | "down" | "neutral", "confidence": число 0-100, '
        '"reasons": ["короткая причина на русском"] (до 3), '
        '"against": "что может сломать идею, коротко на русском или пустая строка", '
        '"key_indices": [номера важных заголовков] (до 1)}, ...}\n\n'
        "Заголовки:\n" + lines
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }
    req = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_KEY},
    )
    data = call_gemini(req)
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
    result = json.loads(text)
    if isinstance(result, list):
        result = result[0]
    return result

def send(text):
    data = urllib.parse.urlencode(
        {"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": "true"}
    ).encode()
    urllib.request.urlopen(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage", data, timeout=30
    )

def pct_str(p):
    return f"{p:+.1f}%".replace(".", ",")

def fmt_move(info, s):
    pct = s["typical"] * 100
    absv = s["typical"] * s["price"]
    if info["pips"]:
        val = f"{absv * 10000:.0f} пипс"
    elif absv >= 10:
        val = f"{absv:,.0f} $".replace(",", " ")
    else:
        val = f"{absv:.2f} $".replace(".", ",")
    return f"≈ {str(round(pct, 2)).replace('.', ',')}% (≈ {val})"

def build_message(res, news, stats):
    signals, weak = [], []
    for code, info in ASSETS.items():
        a = res.get(code) or {}
        bias = a.get("bias", "neutral")
        try:
            conf = int(a.get("confidence", 0))
        except Exception:
            conf = 0
        print(code, bias, conf)
        if bias in ("up", "down") and conf >= MIN_CONFIDENCE:
            signals.append((conf, code, info, a, bias))
        else:
            weak.append(info["name"].lower())
    if not signals:
        return None
    signals.sort(key=lambda x: -x[0])
    blocks = []
    for conf, code, info, a, bias in signals:
        arrow = "⬆️ Вверх" if bias == "up" else "⬇️ Вниз"
        b = (f"{info['emoji']} {info['name']} ({code})\n"
             f"{arrow} • уверенность {conf}% • горизонт {HORIZON_H} ч\n")
        b += "\n".join(f"• {r}" for r in a.get("reasons", []))
        if a.get("against"):
            b += f"\n⚠️ Против: {a['against']}"
        s = stats.get(code)
        if s:
            b += (f"\n📈 График: тренд {s['trend']} • RSI {s['rsi']:.0f}"
                  f"\n   Сопротивление {fmt_price(s['high'])} "
                  f"({pct_str((s['high']/s['price']-1)*100)}) • "
                  f"поддержка {fmt_price(s['low'])} "
                  f"({pct_str((s['low']/s['price']-1)*100)})")
            b += f"\nТипичный ход за {HORIZON_H} ч: {fmt_move(info, s)}"
        for i in a.get("key_indices", [])[:1]:
            if isinstance(i, int) and 1 <= i <= len(news):
                t, l = news[i - 1]
                b += f"\n🔗 {t}\n{l}"
        blocks.append(b)
    msg = "🔔 Новостной сигнал\n\n" + "\n\n".join(blocks)
    if weak:
        msg += "\n\n⚪ Без сильных сигналов: " + ", ".join(weak)
    msg += (f"\n\nОценка новостей на ближайшие {HORIZON_H} ч, "
            "не прогноз цены и не совет.")
    return msg

def build_digest(res, news, stats):
    blocks = []
    for code, info in ASSETS.items():
        a = res.get(code) or {}
        bias = a.get("bias", "neutral")
        try:
            conf = int(a.get("confidence", 0))
        except Exception:
            conf = 0
        print(code, bias, conf)
        if bias == "up":
            head = f"⬆️ Вверх • {conf}%"
        elif bias == "down":
            head = f"⬇️ Вниз • {conf}%"
        else:
            head = f"⚪ Нейтрально • {conf}%"
        b = f"{info['emoji']} {info['name']} ({code})\n{head}"
        reasons = a.get("reasons", [])[:2]
        if reasons:
            b += "\n" + "\n".join(f"• {r}" for r in reasons)
        if a.get("against"):
            b += f"\n⚠️ Против: {a['against']}"
        s = stats.get(code)
        if s:
            b += (f"\n📈 Тренд {s['trend']} • RSI {s['rsi']:.0f}"
                  f"\n   Сопротивление {fmt_price(s['high'])} "
                  f"({pct_str((s['high']/s['price']-1)*100)}) • "
                  f"поддержка {fmt_price(s['low'])} "
                  f"({pct_str((s['low']/s['price']-1)*100)})")
            b += f"\nТипичный ход за {HORIZON_H} ч: {fmt_move(info, s)}"
        for i in a.get("key_indices", [])[:1]:
            if isinstance(i, int) and 1 <= i <= len(news):
                t, l = news[i - 1]
                b += f"\n🔗 {t}\n{l}"
        blocks.append(b)
    return ("📋 Дайджест рынков\n\n" + "\n\n".join(blocks)
            + f"\n\nОценка новостей на ближайшие {HORIZON_H} ч, "
            "не прогноз цены и не совет.")

def main():
    now = datetime.now(timezone.utc)
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    digest = manual or (now.hour in DIGEST_HOURS and now.minute < 15)
    print("Режим:", "дайджест" if digest else "срочные сигналы")
    if digest:
        news = collect(DIGEST_NEWS_H * 60, DIGEST_NEWS_H)
    else:
        news = collect()
    if not news:
        print("Новых новостей нет")
        return
    stats = {code: market_stats(info["yahoo"]) for code, info in ASSETS.items()}
    try:
        res = analyze(news, stats, digest)
    except urllib.error.HTTPError as e:
        if e.code in (429, 500, 503):
            print("Gemini временно недоступен, пропускаю этот запуск:", e.code)
            return
        raise
    if digest:
        send(build_digest(res, news, stats))
        return
    msg = build_message(res, news, stats)
    if not msg:
        print("Сильных сигналов нет, сообщение не отправляю")
        return
    send(msg)

main()
