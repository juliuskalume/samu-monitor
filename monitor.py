#!/usr/bin/env python3
"""Samsun Üniversitesi duyuru izleyici -> Telegram.

Transport order: direct -> proxy (if set) -> Cloudflare Worker relay -> Scrapling.

The relay is the primary path on GitHub Actions. Datacenter IPs are blocked
by Cloudflare at the network layer, so pure-HTTP tricks cannot succeed; only
a request originating from an IP Cloudflare trusts (Worker egress or a
residential proxy) will get through.
"""

import html
import json
import os
import re
import sys
import time
import traceback
from urllib.parse import quote, urljoin, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests as creq

# ---------------------------------------------------------------- config

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = os.environ["CHAT_ID"]

STATE_FILE = "seen_links.json"
API = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

PROXY_URL = os.environ.get("PROXY_URL") or None
RELAY_URL = os.environ.get("RELAY_URL") or None
RELAY_SECRET = os.environ.get("RELAY_SECRET") or None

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

IMPERSONATE_POOL = ["chrome136", "chrome133a", "chrome131", "chrome124"]
EXTRA_FP = {
    "tls_permute_extensions": True,
    "tls_grease": True,
    "tls_cert_compression": "brotli",
}

MAX_SEEN = 5000
MIN_TITLE = 15

DIRECT_DEAD = set()   # hosts that 403'd direct; skip for the rest of the run
RELAY_DEAD = False    # relay failed hard (missing config / 5xx)


# ---------------------------------------------------------------- helpers

def _is_cloudflare_challenge(text: str) -> bool:
    if not text:
        return False
    head = text[:3000].lower()
    return (
        "just a moment" in head
        or "checking your browser" in head
        or "cf_chl_opt" in head
        or "cf-challenge" in head
        or "<title>attention required" in head
    )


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

    DIRECT_DEAD.add(host)
    raise last_exc or RuntimeError("all impersonations returned 403")


def _via_proxy(url):
    if not PROXY_URL:
        raise RuntimeError("proxy not configured")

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
    raise last_exc or RuntimeError("proxy: all impersonations returned 403")


def _via_relay(url):
    global RELAY_DEAD
    if RELAY_DEAD:
        raise RuntimeError("relay disabled for this run")
    if not RELAY_URL or not RELAY_SECRET:
        RELAY_DEAD = True
        raise RuntimeError("relay not configured (RELAY_URL / RELAY_SECRET)")

    endpoint = f"{RELAY_URL.rstrip('/')}/?url={quote(url, safe='')}"
    r = creq.get(
        endpoint,
        headers={"x-relay-secret": RELAY_SECRET, **HEADERS},
        timeout=35,
    )

    # The Worker tells us when upstream was a Cloudflare challenge page.
    if r.headers.get("x-relay-challenge") == "1":
        raise RuntimeError("relay: upstream returned Cloudflare challenge")

    if r.status_code >= 500:
        RELAY_DEAD = True
        raise RuntimeError(f"relay: HTTP {r.status_code} (relay unhealthy)")

    return r.status_code, r.text


def _via_scrapling(url):
    """Last-resort browser fallback. Heavier (~200MB download on first use)."""
    try:
        from scrapling.fetchers import StealthyFetcher
    except ImportError as e:
        raise RuntimeError(f"scrapling not installed: {e}") from e

    try:
        page = StealthyFetcher.fetch(
            url,
            solve_cloudflare=True,
            network_idle=True,
            timeout=90_000,
            headless=True,
        )
    except Exception as e:
        raise RuntimeError(f"scrapling fetch: {type(e).__name__}: {e}") from e

    html_content = getattr(page, "html_content", None) or str(page)
    return 200, html_content


def transports():
    chain = [("direct", _direct)]
    if PROXY_URL:
        chain.append(("proxy", _via_proxy))
    chain.append(("relay", _via_relay))
    chain.append(("scrapling", _via_scrapling))
    return chain


# ---------------------------------------------------------------- parsing

def _slug_ok(link, page_url):
    p = urlparse(link)
    if p.netloc != urlparse(page_url).netloc:
        return False
    if "/k/" in p.path or "/page/" in p.path or "/tag/" in p.path:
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
        "article h2 a[href]",
        "article h3 a[href]",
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
    try:
        sample = text[:800].replace("\n", " ")
    except Exception:
        sample = "<unprintable>"
    print(f"  [{name}] sample: {sample!r}")


def _preflight_relay():
    if not RELAY_URL or not RELAY_SECRET:
        print("relay: not configured (RELAY_URL / RELAY_SECRET missing)")
        return
    try:
        r = creq.get(
            f"{RELAY_URL.rstrip('/')}/?url={quote(next(iter(URLS.values())), safe='')}",
            headers={"x-relay-secret": RELAY_SECRET, **HEADERS},
            timeout=20,
        )
        marker = r.headers.get("x-relay-challenge", "?")
        print(f"relay: HTTP {r.status_code}, {len(r.text)} bytes, challenge={marker}")
    except Exception as e:
        print(f"relay: {type(e).__name__}: {e}")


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

        if _is_cloudflare_challenge(text):
            last = f"{name}: cloudflare challenge page"
            print(f"  {last}")
            continue

        items = parse_items(text, page_url)
        print(f"  {name}: HTTP 200, {len(text)} bytes, {len(items)} items")
        if items:
            return items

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

    _preflight_relay()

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
