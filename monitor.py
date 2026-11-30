#!/usr/bin/env python3
"""Samsun Üniversitesi duyuru izleyici -> Telegram."""

import html
import json
import os
import sys
import time
import traceback
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests as creq

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]
STATE_FILE = "seen_links.json"
PROXY_URL = os.environ.get("PROXY_URL")  # optional
API = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

URLS = {
    "Yazılım Müh. Duyurular": "https://yazilimmuhendisligi.samsun.edu.tr/k/duyurular/",
    "Mühendislik Fak. Duyurular": "https://mf.samsun.edu.tr/k/duyurular/",
    "SAMÜ Genel Duyurular": "https://samsun.edu.tr/k/duyurular/",
}

KEYWORDS = ["mazeret", "sınav", "sinav", "ara sınav", "yazılım"]
BLOCKLIST = ["vefat", "taziye"]

HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
}

MAX_SEEN = 5000
MIN_HTML = 2000
JINA = "https://r.jina.ai/"


# ---------------------------------------------------------------- transport

def _proxies():
    if not PROXY_URL:
        return None
    return {"https": PROXY_URL, "http": PROXY_URL}


def _direct(url):
    r = creq.get(url, impersonate="chrome", timeout=30, headers=HEADERS)
    return r.status_code, r.text


def _via_proxy(url):
    r = creq.get(url, impersonate="chrome", timeout=35, headers=HEADERS,
                 proxies=_proxies())
    return r.status_code, r.text


def _via_jina(url):
    r = creq.get(JINA + url, impersonate="chrome", timeout=45,
                 headers={"X-Return-Format": "html", "x-respond-with": "html"})
    return r.status_code, r.text


def get_html(url):
    """Try transports until one returns real HTML (not a challenge page)."""
    chain = [("direct", _direct)]
    if PROXY_URL:
        chain.append(("proxy", _via_proxy))
    chain.append(("jina", _via_jina))

    last = "n/a"
    for name, fn in chain:
        try:
            status, text = fn(url)
        except Exception as e:
            last = f"{name}: {type(e).__name__}"
            print(f"  {last}")
            continue
        if status == 200 and len(text) >= MIN_HTML and "<article" in text:
            print(f"  ok via {name} ({len(text)} bytes)")
            return text
        last = f"{name}: HTTP {status}, {len(text)} bytes"
        print(f"  {last}")

    raise RuntimeError(f"all transports failed ({last})")


# ---------------------------------------------------------------- telegram

def send_telegram(message):
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    r = creq.post(API, json=payload, timeout=20)
    if r.status_code == 429:
        time.sleep(int(r.headers.get("Retry-After", 5)))
        r = creq.post(API, json=payload, timeout=20)
    r.raise_for_status()


# ---------------------------------------------------------------- state

def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):  # legacy format
        return {"warmed": True, "blocked": False, "links": data}
    return {
        "warmed": data.get("warmed", True),
        "blocked": data.get("blocked", False),
        "links": data.get("links", []),
    }


def save_state(seen, warmed, blocked):
    payload = {
        "warmed": warmed,
        "blocked": blocked,
        "links": sorted(seen)[-MAX_SEEN:],
    }
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ---------------------------------------------------------------- scraping

def fetch_announcements(page_url):
    soup = BeautifulSoup(get_html(page_url), "html.parser")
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

    print(f"[{page_url}] {len(items)} items")
    return items


def is_interesting(title):
    low = title.lower()
    if any(b in low for b in BLOCKLIST):
        return False
    return not KEYWORDS or any(k in low for k in KEYWORDS)


# ---------------------------------------------------------------- main

def main():
    state = load_state()
    warmed = bool(state and state["warmed"])
    was_blocked = bool(state and state["blocked"])
    seen = set(state["links"]) if state else set()

    alerts, failures = 0, 0

    for site_name, url in URLS.items():
        try:
            items = fetch_announcements(url)
        except Exception:
            failures += 1
            print(f"Error checking {site_name}:")
            traceback.print_exc()
            continue

        for title, link in items:
            if link in seen:
                continue

            if warmed and is_interesting(title):
                msg = (
                    f"📢 <b>{html.escape(site_name)}</b>\n"
                    f"{html.escape(title)}\n{link}"
                )
                try:
                    send_telegram(msg)
                except Exception:
                    print(f"  send failed, retrying next run: {link}")
                    traceback.print_exc()
                    continue  # stay unseen so it is retried
                print(f"Sent: {title}")
                alerts += 1
                time.sleep(2)

            seen.add(link)

    all_failed = failures == len(URLS)

    if all_failed and not was_blocked:
        try:
            send_telegram("⚠️ <b>Monitor blind</b> — all sources blocked.")
        except Exception:
            traceback.print_exc()
    elif not all_failed and was_blocked:
        try:
            send_telegram("✅ <b>Monitor recovered</b> — scraping again.")
        except Exception:
            traceback.print_exc()

    save_state(seen, True, all_failed)
    print(f"alerts={alerts} seen={len(seen)} failed={failures}/{len(URLS)}")

    if all_failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
