import html
import json
import os
import sys
import time
import traceback
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
STATE_FILE = "seen_links.json"
API = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

URLS = {
    "Yazılım Müh. Duyurular": "https://yazilimmuhendisligi.samsun.edu.tr/k/duyurular/",
    "Mühendislik Fak. Duyurular": "https://mf.samsun.edu.tr/k/duyurular/",
    "SAMÜ Genel Duyurular": "https://samsun.edu.tr/k/duyurular/",
}

KEYWORDS = ["mazeret", "sınav", "sinav", "ara sınav", "yazılım"]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
}

MAX_SEEN = 5000


def make_session():
    s = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST"),
    )
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.headers.update(HEADERS)
    return s


def send_telegram(session, message):
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    r = session.post(API, json=payload, timeout=20)
    if r.status_code == 429:
        time.sleep(int(r.headers.get("Retry-After", 5)))
        r = session.post(API, json=payload, timeout=20)
    r.raise_for_status()
    return True


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):          # old format
        return {"warmed": True, "links": data}
    return {"warmed": data.get("warmed", True), "links": data.get("links", [])}


def save_state(seen, warmed):
    payload = {"warmed": warmed, "links": sorted(seen)[-MAX_SEEN:]}
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def fetch_announcements(session, page_url):
    r = session.get(page_url, timeout=25, headers={"Referer": page_url})
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    page_title = soup.title.get_text(strip=True) if soup.title else "?"
    host = urlparse(page_url).netloc
    items, seen_here = [], set()

    for a in soup.select("article.box .head > a[href]"):
        title = a.get_text(" ", strip=True)
        link = urljoin(page_url, a["href"].strip()).split("#")[0]
        if (
            len(title) >= 10
            and link.startswith("https://")
            and urlparse(link).netloc == host
            and "/k/" not in link
            and "/page/" not in link
            and link not in seen_here
        ):
            seen_here.add(link)
            items.append((title, link))

    print(f"[{page_url}] {r.status_code} | {len(r.text)} bytes | "
          f"title={page_title!r} | {len(items)} items")
    if not items:
        print(f"  !! 0 items — first 200 chars: {r.text[:200]!r}")
    return items


def main():
    state = load_state()
    warmed = bool(state and state["warmed"])
    seen = set(state["links"]) if state else set()

    session = make_session()
    new_alerts, failures = 0, 0

    for site_name, url in URLS.items():
        try:
            items = fetch_announcements(session, url)
        except Exception:
            failures += 1
            print(f"Error checking {site_name}:")
            traceback.print_exc()
            continue

        for title, link in items:
            if link in seen:
                continue

            matches = not KEYWORDS or any(k in title.lower() for k in KEYWORDS)
            if warmed and matches:
                msg = f"📢 <b>{html.escape(site_name)}</b>\n{html.escape(title)}\n{link}"
                try:
                    send_telegram(session, msg)
                except Exception:
                    print(f"  send failed, will retry next run: {link}")
                    traceback.print_exc()
                    continue          # not marked seen -> retried next run
                print(f"Sent: {title}")
                new_alerts += 1
                time.sleep(2)

            seen.add(link)            # non-matching links are just absorbed

    if warmed or seen:
        save_state(seen, True)
    print(f"Alerts: {new_alerts} | seen total: {len(seen)} | failed sources: {failures}")

    if failures == len(URLS):
        sys.exit(1)


if __name__ == "__main__":
    main()
