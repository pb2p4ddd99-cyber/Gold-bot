import os, json, re, time, urllib.request, urllib.parse, urllib.error
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone, timedelta

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()
GEMINI_KEY = os.environ["GEMINI_API_KEY"].strip()

MODEL = "gemini-flash-latest"
MIN_CONFIDENCE = 65   # присылать только если уверенность не ниже (в %)
WINDOW_MIN = 35       # брать новости за последние N минут
HORIZON_H = 4         # горизонт оценки в часах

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

def fetch(query):
    q = urllib.parse.quote(query + " when:1h")
    url = f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
    with urllib.request.urlopen(url, timeout=30) as r:
        root = ET.fromstring(r.read())
    for item in root.iter("item"):
        yield (
            item.findtext("title", ""),
            item.findtext("link", ""),
            item.findtext("pubDate", ""),
        )

def collect():
    since = datetime.now(timezone.utc) - timedelta(minutes=WINDOW_MIN)
    seen, news = set(), []
    for q in QUERIES:
        try:
            for title, link, pub in fetch(q):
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
    return news[:50]

def market_stats(symbol):
    """Цена, типичный ход за HORIZON_H часов и изменение за последние HORIZON_H часов."""
    try:
        url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
               + urllib.parse.quote(symbol) + "?interval=1h&range=7d")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        d = json.loads(urllib.request.urlopen(req, timeout=30).read())
        q = d["chart"]["result"][0]["indicators"]["quote"][0]
        bars = [(h, l, c) for h, l, c in zip(q["high"], q["low"], q["close"])
                if None not in (h, l, c)]
        n = HORIZON_H
        if len(bars) < n * 5:
            return None
        ranges = []
        for i in range(len(bars) - n + 1):
            w = bars[i:i + n]
            ranges.append((max(b[0] for b in w) - min(b[1] for b in w)) / w[-1][2])
        price = bars[-1][2]
        return {
            "price": price,
            "typical": sum(ranges) / len(ranges),
            "change": price / bars[-1 - n][2] - 1,
        }
    except Exception as e:
        print("Нет данных по цене", symbol, e)
        return None

def call_gemini(req):
    for attempt in range(4):
        try:
            return json.loads(urllib.request.urlopen(req, timeout=60).read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 503) and attempt < 3:
                print("Gemini занят, повтор через", 15 * (attempt + 1), "сек")
                time.sleep(15 * (attempt + 1))
                continue
            raise

def analyze(news, stats):
    lines = "\n".join(f"{i+1}. {t}" for i, (t, _) in enumerate(news))
    codes = ", ".join(ASSETS)
    ctx = ""
    for code, s in stats.items():
        if s:
            ctx += (f"{code}: цена {s['price']:.5g}, за последние {HORIZON_H} ч "
                    f"изменение {s['change']*100:+.2f}%, типичный ход за {HORIZON_H} ч "
                    f"{s['typical']*100:.2f}%\n")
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
        "ходом), снижай уверенность: возможно, это уже в цене.\n"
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

def main():
    news = collect()
    if not news:
        print("Новых новостей нет")
        return
    stats = {code: market_stats(info["yahoo"]) for code, info in ASSETS.items()}
    try:
        res = analyze(news, stats)
    except urllib.error.HTTPError as e:
        if e.code in (429, 500, 503):
            print("Gemini временно недоступен, пропускаю этот запуск:", e.code)
            return
        raise
    msg = build_message(res, news, stats)
    if not msg:
        print("Сильных сигналов нет, сообщение не отправляю")
        return
    send(msg)

main()
