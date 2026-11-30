import json
import os
from bs4 import BeautifulSoup
import requests

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
STATE_FILE = "seen_links.json"

URLS = {
    "Yazılım Müh. Duyurular": "https://samsun.edu.tr",
    "Mühendislik Fak. Duyurular": "https://samsun.edu.tr",
    "SAMÜ Genel Duyurular": "https://samsun.edu.tr",
}

# Leave empty [] to get ALL new announcements, or filter by keywords
KEYWORDS = ["mazeret", "sınav", "sinav", "ara sınav", "yazılım"]


def send_telegram(message):
    url = f"https://telegram.org{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    resp = requests.post(url, json=payload, timeout=10)
    resp.raise_for_status()


def load_seen():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_seen(seen_set):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(list(seen_set)), f, ensure_ascii=False, indent=2)


def fetch_announcements(url):
    headers = {"User-Agent": "Mozilla/5.0"}
    resp = requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    items = []
    for a in soup.select("article a, .entry-title a, h2 a, h3 a"):
        title = a.get_text(strip=True)
        link = a.get("href")
        if title and link and link.startswith("http"):
            items.append((title, link))
    return items


def main():
    seen = load_seen()
    first_run = len(seen) == 0

    for site_name, url in URLS.items():
        try:
            for title, link in fetch_announcements(url):
                if link not in seen:
                    seen.add(link)
                    if not first_run:
                        if not KEYWORDS or any(k in title.lower() for k in KEYWORDS):
                            msg = f"📢 <b>{site_name}</b>\n{title}\n{link}"
                            send_telegram(msg)
                            print(f"Sent alert: {title}")
        except Exception as e:
            print(f"Error checking {site_name}: {e}")

    save_seen(seen)


if __name__ == "__main__":
    main()
