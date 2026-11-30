#!/usr/bin/env python3
"""Samsun Üniversitesi duyuru izleyici -> Telegram."""

import html
import json
import os
import re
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

# Rotate Chrome fingerprints. Cloudflare updates its allowlist frequently,
# so a single version is fragile. First one that returns non-403 wins.
IMPERSONATE_POOL = ["chrome136", "chrome133a", "chrome131", "chrome124"]

# Fill some TLS gaps curl_cffi leaves by default.
EXTRA_FP = {
    "tls_permute_extensions": True,
    "tls_grease": True,
    "tls_cert_compression": "brotli",
}

MAX_SEEN = 5000
JINA = "https://r.jina.ai/"
MIN_TITLE = 15

DIRECT_DEAD = set()  # hosts that 403'd direct; skip for the rest of the run


# ---------------------------------------------------------------- transport

def _direct(url):
    host = urlparse(url).netloc
    if host in DIRECT_DEAD:
        raise RuntimeError("direct disabled for host")

    last_exc = None
    for imp in IMPERSONATE_POOL:
        try:
            r = creq.get(
                url,
                impersonate=imp,
                timeout=30,
                headers=HEADERS,
                extra_fp=EXTRA_FP,
            )
            if r.status_code == 403:
                continue
            return r.status_code, r.text
        except Exception as e:
            last_exc = e
            continue

    DIRECT_DEAD.add(host)
    raise last_exc or RuntimeError("all impersonations returned 403")


def _via_proxy(url):
    proxies = {"https": PROXY_URL, "http": PROXY_URL}
    last_exc = None
    for imp in IMPERSONATE_POOL:
        try:
            r = creq.get(
                url,
                impersonate=imp,
                timeout=35,
                headers=HEADERS,
                proxies=proxies,
                extra_fp=EXTRA_FP,
            )
            if r.status_code == 403:
                continue
            return r.status_code, r.text
        except Exception as e:
            last_exc = e
            continue
    raise last_exc or RuntimeError("proxy: all impersonations returned 403")


def _via_playwright(url):
    # Last-resort: real headless Chromium renders JS and passes most bot checks.
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="tr-TR",
                viewport={"width": 1366, "height": 900},
            )
            page = ctx.new_page()
            resp = page.goto(url, wait_until="networkidle", timeout=45000)
            status = resp.status if resp else 0
            html_text = page.content()
            return status, html_text
        finally:
            browser.close()


def _via_jina(url):
    r = creq.get(
        JINA + url,
        impersonate="chrome",
        timeout=45,
        headers={"X-Return-Format": "html", "x-respond-with": "html"},
    )
    return r.status_code, r.text


def transports():
    # Order matters: cheapest / most reliable first.
    chain = [("direct", _direct)]
    if PROXY_URL:
        chain.append(("proxy", _via_proxy))
    chain.append(("playwright", _via_playwright))
    chain.append(("jina", _via_jina))
    return chain


# ---------------------------------------------------------------- parsing

def _slug_ok(link, page_url):
    p = urlparse(link)
    if p.netloc != urlparse(page_url).netloc:
        return False
    if "/k/" in p.path or "/page/" in p.path:
        return False
    slug = p.path.strip("/")
    return bool(slug) and "-" in slug and "/" not in slug


def _clean(title):
    title = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", title)
    return re.sub(r"\s+", " ", title).strip()


def parse_markdown(text, page_url):
    out, seen = [], set()
    for m in re.finditer(r"\]\((https://[^)\s]+)\)", text):
        link = m.group(1).split("#")[0]
        if not _slug_ok(link, page_url) or link in seen:
            continue
        start = text.rfind("\n", 0, m.start()) + 1
        seg = text[start:m.start()]
        titles = re.findall(r"\[([^\[\]]+)\]", seg)
        title = _clean(titles[-1]) if titles else ""
        if len(title) < MIN_TITLE:
            continue
        seen.add(link)
        out.append((title, link))
    return out


def parse_html(text, page_url):
    soup = BeautifulSoup(text, "html.parser")
    out, seen = [], set()

    candidates = []
    for sel in (
        "article.box .head > a[href]",
        ".widget .box .title a[href]",
        "article a[href]",
    ):
        candidates.extend(soup.select(sel))
    if not candidates:
        candidates = soup.find_all("a", href=True)

    for a in candidates:
        title = _clean(a.get_text(" ", strip=True))
        link = urljoin(page_url, a["href"].strip()).split("#")[0]
        if len(title) < MIN_TITLE or not _slug_ok(link, page_url) or link in seen:
            continue
        seen.add(link)
        out.append((title, link))
    return out


def parse_items(text, page_url):
    if "](http" in text and "<a " not in text[:5000].lower():
        items = parse_markdown(text, page_url)
        if items:
            return items
    items = parse_html(text, page_url)
    if items:
        return items
    return parse_markdown(text, page_url)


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
    if isinstance(data, list):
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

def _debug_dump(name, text):
    """Dump a small sample so CI logs reveal what the transport actually sent."""
    try:
        sample = text[:800].replace("\n", " ")
    except Exception:
        sample = "<unprintable>"
    print(f"  [{name}] sample: {sample!r}")


def fetch_announcements(page_url):
    last = "n/a"
    for name, fn in transports():
        try:
            status, text = fn(page_url)
        except Exception as e:
            last = f"{name}: {type(e).__name__}: {e}"
            print(f"  {last}")
            continue
        if status != 200:
            last = f"{name}: HTTP {status}"
            print(f"  {last}")
            continue
        items = parse_items(text, page_url)
        print(f"  {name}: HTTP 200, {len(text)} bytes, {len(items)} items")
        if items:
            return items
        # 200 but nothing parsed — dump a sample to see why.
        _debug_dump(name, text)
        last = f"{name}: 200 but 0 items"
    raise RuntimeError(f"all transports failed ({last})")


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
        print(f"[{site_name}]")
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
                    continue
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
