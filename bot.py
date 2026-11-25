import os, json, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone, timedelta

TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()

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

def tr(text):
    try:
        url = ("https://translate.googleapis.com/translate_a/single"
               "?client=gtx&sl=auto&tl=ru&dt=t&q=" + urllib.parse.quote(text))
        with urllib.request.urlopen(url, timeout=20) as r:
            return "".join(p[0] for p in json.loads(r.read())[0])
    except Exception:
        return text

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

def main():
    since = datetime.now(timezone.utc) - timedelta(minutes=65)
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
                news.append(f"• {tr(title)}\n{link}")
        except Exception as e:
            print("Ошибка по теме", q, e)
    if not news:
        print("Новых новостей нет")
        return
    text = "🥇 Новости для золота (XAUUSD)\n\n" + "\n\n".join(news[:10])
    data = urllib.parse.urlencode(
        {"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": "true"}
    ).encode()
    urllib.request.urlopen(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage", data, timeout=30
    )

main()
