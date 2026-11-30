import json
import os
from urllib.parse import urljoin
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

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
}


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


def fetch_announcements(base_url):
    resp = requests.get(base_url, headers=HEADERS, timeout=20)
    print(f"[{base_url}] HTTP Status: {resp.status_code}")
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    items = []
    seen_in_page = set()

    # Broadly scan main content links and filter out navigation/category links
    container = soup.select_one("main, #content, .site-main, .content-area") or soup
    for a in container.find_all("a", href=True):
        title = a.get_text(" ", strip=True)
        link = urljoin(base_url, a["href"]).split("#")[0]

        if (
            len(title) >= 12
            and link.startswith("https://")
            and "samsun.edu.tr/" in link
            and "/k/" not in link
            and "/page/" not in link
            and link != base_url
            and link not in seen_in_page
        ):
            seen_in_page.add(link)
            items.append((title, link))

    print(f"[{base_url}] Found {len(items)} announcement links")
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
    print(f"Total saved links in {STATE_FILE}: {len(seen)}")


if __name__ == "__main__":
    main()
