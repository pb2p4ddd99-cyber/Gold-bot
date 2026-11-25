import os, json, re, time, urllib.request, urllib.parse, urllib.error
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone, timedelta

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()
GEMINI_KEY = os.environ["GEMINI_API_KEY"].strip()

MODEL = "gemini-flash-latest"
MIN_CONFIDENCE = 65   # присылать только если уверенность не ниже этого (в %)
WINDOW_MIN = 35       # брать новости за последние N минут

QUERIES = [
    "gold price",
    "Federal Reserve rates",
    "US inflation CPI",
    "US dollar index",
    "Treasury yields",
    "Middle East gold",
    "silver price",
    "EUR USD",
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
    return news[:40]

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

def analyze(news):
    lines = "\n".join(f"{i+1}. {t}" for i, (t, _) in enumerate(news))
    prompt = (
        "Ты аналитик рынка золота (XAUUSD). Ниже свежие заголовки новостей.\n"
        "Оцени, как они вероятнее всего повлияют на цену золота в ближайшие часы "
        "(внутри дня). Учитывай доллар, доходности облигаций, ставки ФРС, "
        "инфляцию, геополитику. Если новости незначительные или противоречат "
        "друг другу, ставь neutral и низкую уверенность. Не завышай уверенность.\n"
        "Ответь ТОЛЬКО JSON такого вида:\n"
        '{"bias": "up" | "down" | "neutral", "confidence": число 0-100, '
        '"reasons": ["короткая причина на русском", "..."] (до 4), '
        '"key_indices": [номера самых важных заголовков] (до 3)}\n\n'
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

def main():
    news = collect()
    if not news:
        print("Новых новостей нет")
        return
    try:
        res = analyze(news)
    except urllib.error.HTTPError as e:
        if e.code in (429, 500, 503):
            print("Gemini временно недоступен, пропускаю этот запуск:", e.code)
            return
        raise
    bias = res.get("bias", "neutral")
    conf = int(res.get("confidence", 0))
    print("Результат:", bias, conf)
    if bias == "neutral" or conf < MIN_CONFIDENCE:
        print("Сигнал слабый, сообщение не отправляю")
        return
    arrow = "Вверх ⬆️" if bias == "up" else "Вниз ⬇️"
    msg = f"🥇 XAUUSD: новостной уклон\n{arrow}, уверенность {conf}%\n\nПочему:\n"
    msg += "\n".join(f"• {r}" for r in res.get("reasons", []))
    links = []
    for i in res.get("key_indices", [])[:3]:
        if isinstance(i, int) and 1 <= i <= len(news):
            t, l = news[i - 1]
            links.append(f"• {t}\n{l}")
    if links:
        msg += "\n\nГлавные новости:\n" + "\n\n".join(links)
    msg += "\n\nЭто оценка новостей, а не прогноз цены и не совет."
    send(msg)

main()
