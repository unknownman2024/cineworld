#!/usr/bin/env python3
"""
Merged Cineworld + Vue + Showcase + ODEON UK scraper.

Modes:
  --mode full      : end-to-end single-process run (discover → scan → enrich → output)
  --mode discover  : find top-N movie list, write movies.json, exit
  --mode shard     : process ONE movie (index from --shard), write partial shard file
  --mode combine   : merge N shard JSONs (+ optional --merge-from dirs) into final output

Target date:
  • Default: UK "tomorrow" (Europe/London clock +1 day)
  • Override with TARGET_DATE=YYYY-MM-DD env var (used by boxoffice / custom workflows)

Chain enrichment:
  • Cineworld  → OCAPI seat-availability   (needs gasToken, 3-phase throttling)
  • Vue        → myvue.com microservice    (needs Byparr / Patchright bootstrap)
  • Showcase   → Peach seatpreview API     (no auth, per-UUID, retry on 429/5xx)
  • ODEON UK   → Vista OCAPI v1            (Patchright Turnstile JWT + GB/IE proxy pool, runs once in combine/full)

Showcase is discovered strictly from the Flicks session scan — any booking
URL that points at *.showcasecinemas.co.uk (direct or redirect-wrapped) and
carries a UUID is registered and then enriched via the Peach endpoint.
"""

import argparse
import base64
import concurrent.futures
import datetime as dt
import glob
import json
import os
import random
import re
import select
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import html
import http.cookiejar
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_CFFI_PROXY_CURL_OPTIONS: Dict[Any, Any] = {}
try:
    from curl_cffi import requests as cffi_requests  # type: ignore

    try:
        from curl_cffi.curl import CurlOpt as _CffiCurlOpt  # type: ignore
    except ImportError:
        from curl_cffi import CurlOpt as _CffiCurlOpt  # type: ignore

    for _opt_name in ('PROXY_SSL_VERIFYPEER', 'PROXY_SSL_VERIFYHOST', 'SSL_VERIFYPEER', 'SSL_VERIFYHOST'):
        if hasattr(_CffiCurlOpt, _opt_name):
            _CFFI_PROXY_CURL_OPTIONS[getattr(_CffiCurlOpt, _opt_name)] = 0
except ImportError:
    cffi_requests = None

# ─── config ────────────────────────────────────────────────────────────────
_UK_NOW = datetime.now(ZoneInfo("Europe/London"))
TARGET_DATE = os.environ.get("TARGET_DATE") or (
    _UK_NOW + timedelta(days=1)
).strftime("%Y-%m-%d")

OUTPUT_DIR = "data/advance"
TOP_N_MOVIES = 1000

FLICKS_BASE = "https://www.flicks.co.uk"
FLICKS_GENRE = f"{FLICKS_BASE}/genre/bollywood-indian-cinema/"
VUE_API = "https://www.myvue.com/api/microservice"
CINEWORLD_WEB_BASE = "https://web.cineworld.co.uk"
CINEWORLD_API_BASE = "https://digital-api.cineworld.co.uk"

# ══ SHOWCASE ───────────────────────────────────────────────────────────────
# Real live-booking API is Showcase's Peach/Vista seatpreview endpoint. It is
# not Cloudflare-gated, needs no cookies, and returns the full auditorium
# row/seat grid for a given ticketing UUID.
SHOWCASE_TICKETS_BASE = "https://tickets.showcasecinemas.co.uk"
SHOWCASE_BOXOFFICE_CIRCUIT_ID = 100577   # Showcase UK
SHOWCASE_VISTA_CIRCUIT_ID = 202
SHOWCASE_ENRICH_WORKERS = 4
SHOWCASE_MAX_RETRIES = 3
SHOWCASE_COOLDOWN_SECONDS = 20.0
SHOWCASE_HOST_RE = re.compile(r"showcasecinemas\.co\.uk", re.I)
SHOWCASE_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)

BYPARR_URL = os.environ.get("BYPARR_URL", "http://localhost:8191/v1")

FLICKS_WORKERS = 15
FLICKS_MAX_PAGES = 3
FLICKS_DELAY = 0.3
FLICKS_MAX_PROXY_ATTEMPTS = 4
FLICKS_PROXY_TIMEOUT = 12
FLICKS_DIRECT_TIMEOUT = 15
FLICKS_DIRECT_RETRIES = 2
FLICKS_LAST_RESORT_BACKOFF = 30.0

CW_ENRICH_WORKERS = 6
CW_COOLDOWN_SECONDS = 20.0
CW_SLOW_GAP_SECONDS = 3.0
CW_SLOW_MAX_ATTEMPTS = 2
CW_MAX_BACKOFF = 30.0
CW_LONG_COOLDOWN = 60.0
CW_429_STREAK_LIMIT = 5

VUE_ENRICH_WORKERS = 8

VUE_SESSION_PAT = re.compile(r"/book-tickets/summary/(\d+)/(HO\d+)/(\d+)")
CINEWORLD_SESSION_PAT = re.compile(r"/order/showtimes/(\d+-\d+)/")

NON_MOVIE_SLUGS = {"coming-soon", "in-cinemas", "now-showing",
                   "streaming", "popular", "top-rated"}

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

UK_PROXY_SOURCES = [
    "https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/by-country/gb/http.txt",
    "https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/by-country/gb/socks4.txt",
    "https://raw.githubusercontent.com/stormsia/proxy-list/main/data/proxies.json",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies.json",
    "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/countries/GB/http/data.txt",
    "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/countries/GB/socks5/data.txt",
    "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/countries/GB/data.txt",
]

REGIONS_TO_TRY = [
    "london-central", "london-south-east", "london-west", "london-north",
    "london-south-west", "london-east", "london-north-west",
    "outer-london-south", "outer-london-north", "outer-london-west",
    "outer-london-north-east",
    "manchester", "birmingham", "leeds", "glasgow", "cardiff",
    "liverpool", "merseyside", "sheffield", "edinburgh-and-lothians",
    "newcastle", "tyne-and-wear", "bristol", "nottingham", "leicester",
    "coventry", "bradford",
    "west-yorkshire", "south-yorkshire", "north-yorkshire", "east-yorkshire",
    "lancashire", "cheshire", "cumbria", "county-durham", "northumberland",
    "kent", "surrey", "essex", "hertfordshire", "berkshire",
    "hampshire", "oxfordshire", "buckinghamshire",
    "west-sussex", "east-sussex", "isle-of-wight",
    "devon", "somerset", "gloucestershire", "wiltshire",
    "staffordshire", "warwickshire", "shropshire", "worcestershire",
    "derbyshire", "nottinghamshire", "leicestershire", "northamptonshire",
    "norfolk", "suffolk", "cambridgeshire", "bedfordshire",
    "central-scotland", "tayside", "aberdeenshire",
    "gwent", "clwyd", "gwynedd", "belfast",
    "guernsey", "jersey", "isle-of-man",
]

VUE_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-GB,en;q=0.9",
    "Origin": "https://www.myvue.com",
    "Referer": "https://www.myvue.com/",
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

CINEWORLD_HEADERS = {
    "Accept": "application/json",
    "Connect-Region-Code": "GB",
    "Origin": CINEWORLD_WEB_BASE,
    "Referer": f"{CINEWORLD_WEB_BASE}/",
}

FLICKS_COOKIES: Dict[str, str] = {}
FLICKS_UA: str = USER_AGENT
_FLICKS_BOOTSTRAP_HTML: str = ""
_FLICKS_GOOD_PROXIES: List[str] = []
_FLICKS_BYPARR_DIRECT_DEAD: bool = False
_FLICKS_DIRECT_DEAD: bool = False
_FLICKS_ALL_DEAD: bool = False
_FLICKS_BROWSER = None
VUE_SESSION = None
CW_GUEST_TOKEN = ""

# ─── Watchdog ───────────────────────────────────────────────────────────
_WATCHDOG_STOP = threading.Event()
_WATCHDOG_STATE = {"label": "", "done": 0, "total": 0, "t0": 0.0}


def _start_watchdog():
    if _WATCHDOG_STATE["t0"] <= 0:
        _WATCHDOG_STATE["t0"] = time.time()
    def loop():
        last_done, last_t = 0, time.time()
        while not _WATCHDOG_STOP.wait(15):
            now = time.time()
            label = _WATCHDOG_STATE["label"]
            done = _WATCHDOG_STATE["done"]
            total = _WATCHDOG_STATE["total"]
            rate = (done - last_done) / max(1e-9, now - last_t)
            elapsed = max(0.0, now - (_WATCHDOG_STATE["t0"] or now))
            eta = (total - done) / rate if rate > 0 else -1
            print(f"  ⏱ [{label}] {done}/{total} "
                  f"({rate:.1f}/s, elapsed={elapsed:.0f}s, "
                  f"ETA={eta:.0f}s) pool={_PROXY_POOL.summary()}", flush=True)
            last_done, last_t = done, now
    threading.Thread(target=loop, daemon=True).start()


def _update_watchdog(label=None, done=None, total=None):
    if label is not None:
        _WATCHDOG_STATE["label"] = label
        _WATCHDOG_STATE["t0"] = time.time()
    if done is not None:
        _WATCHDOG_STATE["done"] = done
    if total is not None:
        _WATCHDOG_STATE["total"] = total


# ─── Proxy pool ─────────────────────────────────────────────────────────
@dataclass
class ProxyEntry:
    host: str
    port: int
    protocol: str
    attempts: int = 0
    failures: int = 0
    successes: int = 0

    def url(self) -> str:
        proto = (self.protocol or "http").lower()
        if proto in ("socks", "socks4"):
            return f"socks4://{self.host}:{self.port}"
        if proto == "socks5":
            return f"socks5://{self.host}:{self.port}"
        if proto == "https":
            return f"https://{self.host}:{self.port}"
        return f"http://{self.host}:{self.port}"


class UKProxyPool:
    FAILURE_THRESHOLD = 8

    def __init__(self):
        self._proxies: List[ProxyEntry] = []
        self._loaded = False
        self._cursor = 0
        self._lock = threading.Lock()
        self._resets = 0

    def _parse_ip_port(self, line):
        line = line.strip()
        if not line or line.startswith("#"):
            return None
        proto_hint = None
        pm = re.match(r"^(https?|socks[45])://(.*)$", line, flags=re.I)
        if pm:
            proto_hint = pm.group(1).lower()
            line = pm.group(2)
        parts = re.split(r"[:,]", line)
        if len(parts) < 2:
            return None
        host, port_s = parts[0].strip(), parts[1].strip()
        if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", host):
            return None
        try:
            port = int(port_s)
            if 1 <= port <= 65535:
                return host, port, proto_hint
        except ValueError:
            pass
        return None

    def _fetch_text(self, url):
        req = requests.Request("GET", url, headers={"User-Agent": USER_AGENT})
        with requests.Session().send(req.prepare(), timeout=15) as r:
            return r.text

    def _load(self):
        if self._loaded:
            return
        self._loaded = True
        seen: Set[Tuple[str, int, str]] = set()
        entries: List[ProxyEntry] = []

        def add(host, port, proto):
            norm_p = (proto or "http").lower()
            if norm_p == "socks":
                norm_p = "socks4"
            if norm_p not in ("http", "https", "socks5", "socks4"):
                norm_p = "http"
            key = (host, port, norm_p)
            if key in seen:
                return
            seen.add(key)
            entries.append(ProxyEntry(host=host, port=port, protocol=norm_p))

        for url in UK_PROXY_SOURCES:
            try:
                text = self._fetch_text(url)
            except Exception as exc:
                print(f"  ⚠ proxy src {url.split('/')[-1]}: {exc}")
                continue
            if url.endswith(".json"):
                try:
                    data = json.loads(text)
                except Exception:
                    continue
                items = data if isinstance(data, list) else data.get("proxies", [])
                for item in items:
                    geo = item.get("geolocation", {}) or {}
                    country = (geo.get("country", {}) or {}).get("iso_code", "")
                    if country.upper() != "GB":
                        continue
                    host = item.get("ip") or item.get("host") or ""
                    port = item.get("port")
                    proto = (item.get("protocol") or "http").lower()
                    if host and port:
                        add(str(host), int(port), proto)
            else:
                url_low = url.lower()
                default_proto = (
                    "socks5" if "socks5" in url_low
                    else "socks4" if "socks4" in url_low
                    else "https" if "/https" in url_low
                    else "http"
                )
                for line in text.splitlines():
                    parsed = self._parse_ip_port(line)
                    if parsed:
                        h, p, hint = parsed
                        inferred = hint or ("socks5" if p == 1080 else default_proto)
                        add(h, p, inferred)

        random.shuffle(entries)
        self._proxies = entries
        print(f"  ✓ Proxy pool: {len(entries)} candidate(s)")

    def _is_alive(self, e):
        if e.successes > 0:
            return e.failures < self.FAILURE_THRESHOLD
        return e.failures < 1

    def next(self):
        self._load()
        with self._lock:
            n = len(self._proxies)
            for _ in range(n * 2):
                if not self._proxies:
                    break
                self._cursor %= len(self._proxies)
                e = self._proxies[self._cursor]
                self._cursor += 1
                if self._is_alive(e):
                    return e
        with self._lock:
            self._resets += 1
            self._loaded = False
            self._proxies = []
            self._cursor = 0
        self._load()
        with self._lock:
            if self._proxies:
                return self._proxies[0]
        return None

    def mark_success(self, e):
        with self._lock:
            e.successes += 1
            e.attempts += 1

    def mark_failure(self, e):
        with self._lock:
            e.failures += 1
            e.attempts += 1

    def summary(self):
        self._load()
        total = len(self._proxies)
        alive = sum(1 for p in self._proxies if self._is_alive(p))
        return f"{alive}/{total} alive (resets={self._resets})"


_PROXY_POOL = UKProxyPool()


# ─── Flicks HTTP ────────────────────────────────────────────────────────
def _do_get(url, headers, proxy=None, timeout=15):
    session = cffi_requests.Session(impersonate="chrome124")
    try:
        kw = {"headers": headers, "timeout": timeout, "allow_redirects": True}
        if proxy is not None:
            px_url = proxy if isinstance(proxy, str) else proxy.url()
            if px_url.startswith("socks5://"):
                px_url = "socks5h://" + px_url[len("socks5://"):]
            elif px_url.startswith("socks4://"):
                px_url = "socks4a://" + px_url[len("socks4://"):]
            kw["proxies"] = {"http": px_url, "https": px_url}
        return session.get(url, **kw)
    finally:
        try:
            session.close()
        except Exception:
            pass


def flicks_get(url, is_ajax=False, geo_region=None, referer=None,
               byparr_fallback=False):
    headers = {
        "User-Agent": FLICKS_UA,
        "Accept": "*/*",
        "Referer": referer or f"{FLICKS_BASE}/",
    }
    if is_ajax:
        headers["is-ajax-call"] = "yes"
        headers["X-Requested-With"] = "XMLHttpRequest"

    cookies = dict(FLICKS_COOKIES)
    if geo_region:
        geo_json = json.dumps({"gps": None, "region": geo_region, "choice": "region"},
                              separators=(",", ":"))
        cookies["geo"] = urllib.parse.quote(geo_json)
    headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())

    # 0. If a live Patchright browser already cleared Flicks CF, fetch inside its
    #    exact TLS/IP/cf_clearance context (zero fingerprint mismatch, works for AJAX + geo).
    if _FLICKS_BROWSER is not None and _FLICKS_BROWSER.is_alive():
        b_html = _FLICKS_BROWSER.fetch(
            url,
            is_ajax=is_ajax,
            geo_region=geo_region,
            referer=referer or f"{FLICKS_BASE}/",
            timeout_ms=15000,
        )
        if b_html is not None and not _is_cf_challenge(200, b_html):
            return b_html

    # 1. Direct (skipped if bootstrap already confirmed direct IP is CF-blocked)
    if not _FLICKS_DIRECT_DEAD:
        for attempt in range(FLICKS_DIRECT_RETRIES):
            try:
                r = _do_get(url, headers, None, timeout=FLICKS_DIRECT_TIMEOUT)
                if r.status_code in (403, 429) or _is_cf_challenge(r.status_code, r.text):
                    break
                if r.status_code >= 500:
                    if attempt < FLICKS_DIRECT_RETRIES - 1:
                        time.sleep(1.2 * (2 ** attempt))
                        continue
                    break
                r.raise_for_status()
                return r.text
            except Exception:
                if attempt < FLICKS_DIRECT_RETRIES - 1:
                    time.sleep(1.2 * (2 ** attempt))
                    continue
                break

    # 2. Try verified working proxies first
    for good_px in list(_FLICKS_GOOD_PROXIES)[:4]:
        try:
            r = _do_get(url, headers, good_px, timeout=FLICKS_PROXY_TIMEOUT)
            if r.status_code == 200 and not _is_cf_challenge(r.status_code, r.text):
                return r.text
        except Exception:
            continue

    # 3. Try rotating pool proxies
    tried: Set[Tuple[str, int]] = set()
    for _ in range(FLICKS_MAX_PROXY_ATTEMPTS):
        proxy = _PROXY_POOL.next()
        if proxy is None:
            break
        key = (proxy.host, proxy.port)
        if key in tried:
            continue
        tried.add(key)
        try:
            r = _do_get(url, headers, proxy, timeout=FLICKS_PROXY_TIMEOUT)
            if r.status_code in (403, 429) or r.status_code >= 500 or _is_cf_challenge(r.status_code, r.text):
                _PROXY_POOL.mark_failure(proxy)
                continue
            r.raise_for_status()
            _PROXY_POOL.mark_success(proxy)
            return r.text
        except Exception:
            _PROXY_POOL.mark_failure(proxy)
            continue

    # 4. Optional Byparr fallback (only if running and not already proven dead)
    if byparr_fallback and _byparr_available():
        if _FLICKS_GOOD_PROXIES:
            for good_px in list(_FLICKS_GOOD_PROXIES)[:2]:
                if good_px.lower().startswith("socks4"):
                    continue
                try:
                    sol = byparr_solve(url, max_timeout_ms=35000, proxy_url=good_px)
                    html = sol.get("response", "")
                    if html and not _is_cf_challenge(200, html):
                        return html
                except Exception:
                    pass
        if not _FLICKS_BYPARR_DIRECT_DEAD:
            try:
                sol = byparr_solve(url, max_timeout_ms=35000)
                html = sol.get("response", "")
                if html and not _is_cf_challenge(200, html):
                    return html
            except Exception:
                pass

    if _FLICKS_DIRECT_DEAD:
        return None

    for attempt in range(2):
        try:
            r = _do_get(url, headers, None, timeout=20)
            if r.status_code in (403, 429):
                time.sleep(FLICKS_LAST_RESORT_BACKOFF * (attempt + 1))
                continue
            r.raise_for_status()
            return r.text
        except Exception:
            if attempt < 1:
                time.sleep(5)
                continue
            break
    return None


def safe_price(raw):
    if raw is None or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str):
        return 0.0
    c = re.sub(r"[^0-9.]", "", raw)
    if not c or c == ".":
        return 0.0
    try:
        return float(c)
    except ValueError:
        return 0.0


def date_to_filename(date):
    yyyy, mm, dd = date.split("-")
    return f"{dd}{mm}{yyyy}.json"


def filter_movies_by_match(movies: List[Dict[str, str]], match: str) -> List[Dict[str, str]]:
    m = (match or "").strip().lower()
    if not m:
        return movies
    return [x for x in movies
            if m in x["slug"].lower() or m in x["title"].lower()]


# ─── Byparr (Camoufox CF bypass) ────────────────────────────────────────
def _is_cf_challenge(status_code, text):
    if status_code in (403, 429, 503):
        return True
    low = (text or "")[:8000].lower()
    return any(tok in low for tok in (
        "just a moment",
        "cf-challenge",
        "__cf_chl_",
        "attention required",
        "checking your browser",
        "verify you are human",
    ))


def _fs_proxy_candidates(limit=6):
    out = []
    for env_k in ("UK_PROXY_URL", "ODEON_PROXY_URL", "NORDIC_PROXY_URL"):
        v = os.environ.get(env_k, "").strip()
        if v and v not in out and not v.lower().startswith("socks4"):
            out.append(v)
    try:
        _PROXY_POOL._load()
        with _PROXY_POOL._lock:
            pool_copy = list(_PROXY_POOL._proxies)
        # Prefer HTTP/HTTPS proxies first because Byparr/Firefox/Chrome handle them reliably.
        http_first = [p.url() for p in pool_copy if p.protocol != "socks"]
        for u in http_first:
            if u not in out:
                out.append(u)
            if len(out) >= limit:
                break
    except Exception:
        pass
    return out[:limit]


def _extract_cffi_cookies(session):
    cookies = {}
    try:
        jar = session.cookies
        if hasattr(jar, "items"):
            for k, v in jar.items():
                cookies[str(k)] = str(v)
        else:
            for c in jar:
                cookies[str(c.name)] = str(c.value)
    except Exception:
        pass
    return cookies


def _fetch_clean_via_cffi(url, proxy_url=None, timeout=15, min_len=2000):
    if cffi_requests is None:
        return None
    sess = cffi_requests.Session(impersonate="chrome124")
    try:
        hdrs = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.9",
        }
        kw = {"headers": hdrs, "timeout": timeout, "allow_redirects": True}
        if proxy_url:
            px_eff = proxy_url
            if px_eff.startswith("socks5://"):
                px_eff = "socks5h://" + px_eff[len("socks5://"):]
            elif px_eff.startswith("socks4://"):
                px_eff = "socks4a://" + px_eff[len("socks4://"):]
            kw["proxies"] = {"http": px_eff, "https": px_eff}
        r = sess.get(url, **kw)
        body = r.text or ""
        if r.status_code == 200 and not _is_cf_challenge(r.status_code, body) and len(body) >= min_len:
            return {
                "response": body,
                "cookies": _extract_cffi_cookies(sess),
                "userAgent": USER_AGENT,
                "raw_cookies": sess.cookies,
            }
    except Exception:
        return None
    finally:
        try:
            sess.close()
        except Exception:
            pass
    return None


def _collect_and_probe_cf_proxies(target_url, require_movies=False, min_len=2000, max_tunnel_ok=12, label="Flicks"):
    """Collect GB/IE/EU proxies (preserving real protocols), TCP-probe, and probe target_url via curl_cffi.

    Returns (clean_hit_dict_or_None, verified_tunnel_proxy_urls).
    """
    good_cc = {"GB", "UK", "IE", "DE", "NL", "FR", "SE", "FI", "NO", "DK", "PL", "CH", "AT", "BE", "ES", "IT", "PT", "CZ", "US", "CA"}
    by_hp: Dict[str, Tuple[str, int]] = {}
    hp_lock = threading.Lock()

    def add_px(raw_url: str, prio: int = 2) -> None:
        m = re.match(r"^(https?|socks[45])://(\d+\.\d+\.\d+\.\d+:\d+)$", (raw_url or "").strip(), re.I)
        if not m:
            return
        proto = m.group(1).lower()
        if proto == "socks4":
            return  # Byparr/Camoufox/Chrome rarely tunnel HTTPS cleanly via socks4
        hp = m.group(2)
        clean = f"{proto}://{hp}"
        rank = prio * 10 + (0 if proto == "https" else 1 if proto == "http" else 2)
        with hp_lock:
            prev = by_hp.get(hp)
            if not prev or rank < prev[1]:
                by_hp[hp] = (clean, rank)

    # 1. Env proxies first
    for env_k in ("UK_PROXY_URL", "ODEON_PROXY_URL", "NORDIC_PROXY_URL"):
        v = os.environ.get(env_k, "").strip()
        if v:
            add_px(v, 0)

    # 2. Existing UKProxyPool (protocols now preserved)
    try:
        _PROXY_POOL._load()
        with _PROXY_POOL._lock:
            for e in _PROXY_POOL._proxies:
                add_px(e.url(), 1)
    except Exception:
        pass

    # 3. Fast parallel multi-source GB/IE/EU proxy fetch
    specs = [
        *[
            (f"https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/countries/{cc}/data.json", "pf", 0 if cc in ("GB", "IE") else 2)
            for cc in ("GB", "IE", "DE", "NL", "FR", "SE", "FI", "US", "CA")
        ],
        ("https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/https/data.json", "pf_proto", 2),
        ("https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&proxy_format=protocolipport&format=json&timeout=5000&country=gb,ie,de,nl,fr,se,fi,us,ca", "ps4", 1),
        ("https://proxylist.geonode.com/api/proxy-list?limit=300&page=1&sort_by=lastChecked&sort_type=desc&protocols=http%2Chttps%2Csocks5", "gn", 2),
        ("https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/https.txt", "https_txt", 2),
        ("https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/https.txt", "https_txt", 2),
        ("https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/https.txt", "https_txt", 2),
    ]

    def fetch_spec(spec):
        u, kind, prio = spec
        try:
            r = requests.get(u, headers={"User-Agent": "Mozilla/5.0"}, timeout=4.5)
            if not r.ok:
                return
            if kind == "pf":
                for row in r.json():
                    if row.get("proxy"):
                        add_px(row["proxy"], prio)
            elif kind == "pf_proto":
                for row in r.json():
                    cc = str((row.get("geolocation") or {}).get("country") or "").upper()
                    if row.get("proxy"):
                        add_px(row["proxy"], 1 if cc in good_cc else 3)
            elif kind == "ps4":
                for row in (r.json().get("proxies") or []):
                    if row.get("proxy"):
                        add_px(row["proxy"], prio)
            elif kind == "gn":
                for g in (r.json().get("data") or []):
                    cc = str(g.get("country") or "").upper()
                    if g.get("ip") and g.get("port") and cc in good_cc:
                        for pr in (g.get("protocols") or ["http"]):
                            add_px(f"{pr}://{g['ip']}:{g['port']}", 1 if cc in ("GB", "IE") else prio)
            elif kind == "https_txt":
                for line in r.text.splitlines():
                    hp = re.sub(r"^https?://", "", line.strip(), flags=re.I)
                    if hp:
                        add_px(f"https://{hp}", prio)
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=12) as sp:
        list(sp.map(fetch_spec, specs))

    ranked = sorted(by_hp.items(), key=lambda kv: kv[1][1])[:700]
    if not ranked:
        return None, []

    # 4. Parallel TCP pre-check (drops dead IPs in ~1.5s)
    tcp_alive: List[str] = []
    tcp_lock = threading.Lock()

    def tcp_one(item):
        with tcp_lock:
            if len(tcp_alive) >= 90:
                return
        hp, (px_url, _) = item
        host, _, port_s = hp.partition(":")
        try:
            with socket.create_connection((host, int(port_s)), timeout=1.2):
                with tcp_lock:
                    if len(tcp_alive) < 90:
                        tcp_alive.append(px_url)
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=40) as tp:
        list(tp.map(tcp_one, ranked))

    if not tcp_alive:
        print(f"  ⚠ {label} proxy probe: {len(by_hp)} collected, 0 TCP alive")
        return None, []

    # 5. Parallel curl_cffi reachability probe against target_url
    clean_hit: Dict[str, Any] = {"sol": None}
    tunnel_ok: List[str] = []
    probe_lock = threading.Lock()

    def probe_one(px_url: str) -> None:
        with probe_lock:
            if clean_hit["sol"] is not None or len(tunnel_ok) >= max_tunnel_ok:
                return
        if cffi_requests is None:
            with probe_lock:
                if px_url not in tunnel_ok and len(tunnel_ok) < max_tunnel_ok:
                    tunnel_ok.append(px_url)
            return
        sess = cffi_requests.Session(impersonate="chrome124")
        try:
            px_eff = px_url
            if px_eff.startswith("socks5://"):
                px_eff = "socks5h://" + px_eff[len("socks5://"):]
            hdrs = {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-GB,en;q=0.9",
            }
            r = sess.get(target_url, proxies={"http": px_eff, "https": px_eff}, headers=hdrs, timeout=5.5, allow_redirects=True)
            body = r.text or ""
            if r.status_code == 200 and not _is_cf_challenge(r.status_code, body) and len(body) >= min_len:
                if (not require_movies) or ("/movie/" in body):
                    with probe_lock:
                        if clean_hit["sol"] is None:
                            clean_hit["sol"] = {
                                "response": body,
                                "cookies": _extract_cffi_cookies(sess),
                                "userAgent": USER_AGENT,
                                "proxy_url": px_url,
                            }
                    return
            # 403/503 with Cloudflare HTML proves tunnel connects cleanly end-to-end!
            if r.status_code in (200, 403, 503) and ("cloudflare" in body.lower() or "just a moment" in body.lower() or "cf-" in body.lower() or len(body) > 500):
                with probe_lock:
                    if px_url not in tunnel_ok and len(tunnel_ok) < max_tunnel_ok:
                        tunnel_ok.append(px_url)
        except Exception:
            pass
        finally:
            try:
                sess.close()
            except Exception:
                pass

    with ThreadPoolExecutor(max_workers=20) as pp:
        list(pp.map(probe_one, tcp_alive))

    if clean_hit["sol"] is not None:
        win_px = clean_hit["sol"]["proxy_url"]
        if win_px not in tunnel_ok:
            tunnel_ok.insert(0, win_px)
    print(f"  ✓ {label} proxy probe: {len(by_hp)} collected, {len(tcp_alive)} TCP alive -> {len(tunnel_ok)} live tunnel(s)" + (f" (clean hit via {clean_hit['sol']['proxy_url']})" if clean_hit["sol"] else ""))
    return clean_hit["sol"], tunnel_ok


def _byparr_base_url() -> str:
    return re.sub(r"/v1/?$", "", (BYPARR_URL or "http://localhost:8191/v1").strip().rstrip("/"))


def _byparr_proxy_headers(proxy_url: Optional[str]) -> Dict[str, str]:
    """Translate a proxy URL into Byparr per-request headers (Byparr ignores JSON body 'proxy')."""
    if not proxy_url:
        return {}
    raw = str(proxy_url).strip()
    if not raw:
        return {}
    if "://" not in raw:
        raw = "http://" + raw
    parts = urllib.parse.urlsplit(raw)
    scheme = (parts.scheme or "http").lower()
    if scheme == "socks5h":
        scheme = "socks5"
    elif scheme == "socks4a":
        scheme = "socks4"
    if not parts.hostname or not parts.port:
        return {}
    hdrs: Dict[str, str] = {
        "X-Proxy-Server": f"{scheme}://{parts.hostname}:{parts.port}",
    }
    if parts.username:
        hdrs["X-Proxy-Username"] = urllib.parse.unquote(parts.username)
    if parts.password:
        hdrs["X-Proxy-Password"] = urllib.parse.unquote(parts.password)
    return hdrs


def byparr_solve(url, max_timeout_ms=90000, proxy_url=None):
    payload = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": max_timeout_ms,
        "returnOnlyCookies": False,
    }
    headers = _byparr_proxy_headers(proxy_url) if proxy_url else None
    r = requests.post(BYPARR_URL, json=payload, headers=headers,
                      timeout=max_timeout_ms / 1000 + 25)
    data = None
    try:
        data = r.json()
    except Exception:
        data = None
    if isinstance(data, dict) and data.get("status") != "ok":
        msg = str(data.get("message") or "").strip() or f"HTTP {r.status_code}"
        raise RuntimeError(f"Byparr HTTP {r.status_code}: {msg[:240]}")
    r.raise_for_status()
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise RuntimeError(f"Byparr invalid response (HTTP {r.status_code})")
    return data["solution"]


def _is_valid_flicks_html(html_text, require_movies=False):
    if not html_text or _is_cf_challenge(200, html_text):
        return False
    if require_movies:
        return "/movie/" in html_text
    return len(html_text) > 5000


_BYPARR_AVAIL_CACHE: Dict[str, Any] = {"checked": 0.0, "ok": False}


def _byparr_available(timeout: float = 1.5) -> bool:
    """Quickly check if Byparr is reachable WITHOUT hitting /health (which launches a browser)."""
    now = time.time()
    if now - _BYPARR_AVAIL_CACHE["checked"] < 30.0:
        return bool(_BYPARR_AVAIL_CACHE["ok"])
    _BYPARR_AVAIL_CACHE["checked"] = now
    base = _byparr_base_url()
    ok = False
    for path in ("/", "/docs"):
        try:
            r = requests.get(f"{base}{path}", timeout=timeout)
            if r.status_code < 500:
                ok = True
                break
        except Exception:
            continue
    _BYPARR_AVAIL_CACHE["ok"] = ok
    return ok


def _import_patchright_sync():
    try:
        from patchright.sync_api import sync_playwright as _pr_sync  # type: ignore
        return _pr_sync, "patchright"
    except ImportError:
        try:
            from playwright.sync_api import sync_playwright as _pw_sync  # type: ignore
            return _pw_sync, "playwright"
        except ImportError:
            return None, "none"


def _click_turnstile_if_present(page) -> bool:
    for fr in page.frames:
        if "challenges.cloudflare.com" in (fr.url or ""):
            try:
                box = fr.locator("input[type=checkbox], label, body").first.bounding_box()
                if box:
                    cx = box["x"] + (28 if box["width"] > 100 else box["width"] / 2)
                    cy = box["y"] + box["height"] / 2
                    page.mouse.move(cx, cy, steps=6)
                    page.mouse.click(cx, cy)
                    return True
            except Exception:
                pass
    return False


def _launch_cf_browser_ctx(p, prof_dir: str, proxy_cfg: Optional[dict], exec_path: Optional[str]):
    has_display = bool(os.environ.get("DISPLAY", "").strip())
    base_args = [
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
    ]
    attempts: List[Tuple[bool, Optional[str]]] = []
    if has_display:
        attempts.append((True, exec_path))
        if exec_path:
            attempts.append((True, None))
    attempts.append((False, exec_path))
    if exec_path:
        attempts.append((False, None))

    last_err = None
    for use_disp, ep in attempts:
        args = ([] if use_disp else ["--headless=new"]) + base_args
        kw: Dict[str, Any] = {
            "headless": False,
            "args": args,
            "locale": "en-GB",
            "timezone_id": "Europe/London",
            "viewport": {"width": 1366, "height": 768},
        }
        if ep:
            kw["executable_path"] = ep
        if proxy_cfg:
            kw["proxy"] = proxy_cfg
        try:
            return p.chromium.launch_persistent_context(prof_dir, **kw), use_disp
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"Browser launch failed: {type(last_err).__name__}: {str(last_err)[:180]}")


class _FlicksBrowserClient:
    """Thread-safe persistent Patchright Chromium client for Flicks UK.

    Runs all Patchright calls on a single dedicated worker thread so worker pools
    in scan_all_movies() can safely fetch /movie/sessions/.../region/ INSIDE the
    exact TLS/IP/cf_clearance browser context that solved Turnstile.
    """

    def __init__(self, proxy_url: Optional[str] = None, max_wait_s: int = 38):
        import queue as _q
        self.proxy_url = proxy_url
        self.max_wait_s = max_wait_s
        self._q = _q.Queue()
        self._ready = threading.Event()
        self._alive = False
        self._cf_streak = 0
        self.boot_sol: Optional[Dict[str, Any]] = None
        self.boot_err: Optional[str] = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def wait_ready(self, target_url: str, require_movies: bool = True) -> Optional[Dict[str, Any]]:
        self._ready.wait(timeout=self.max_wait_s + 25)
        return self.boot_sol

    def is_alive(self) -> bool:
        return self._alive and self._thread.is_alive()

    def fetch(self, url: str, is_ajax: bool = False, geo_region: Optional[str] = None,
              referer: Optional[str] = None, timeout_ms: int = 15000) -> Optional[str]:
        if not self.is_alive():
            return None
        ev = threading.Event()
        box: Dict[str, Any] = {"html": None}
        self._q.put(("fetch", url, is_ajax, geo_region, referer, timeout_ms, ev, box))
        ev.wait(timeout=timeout_ms / 1000.0 + 10.0)
        return box["html"]

    def close(self) -> None:
        if not self._thread.is_alive():
            self._alive = False
            return
        try:
            self._q.put(("stop",))
            self._thread.join(timeout=5)
        except Exception:
            pass
        self._alive = False

    def _run(self) -> None:
        sync_pw, engine = _import_patchright_sync()
        if sync_pw is None:
            self.boot_err = "patchright/playwright not installed"
            self._ready.set()
            return

        srv = None
        proxy_cfg = None
        if self.proxy_url:
            try:
                srv, lport, _fwd = _start_connect_forwarder(self.proxy_url)
                proxy_cfg = {"server": f"http://127.0.0.1:{lport}"}
            except Exception as exc:
                self.boot_err = f"forwarder failed: {exc}"
                self._ready.set()
                return

        prof_dir = f"/tmp/flicks_uk_pr_{int(time.time() * 1000)}_{os.getpid()}_{threading.get_ident()}"
        os.makedirs(prof_dir, exist_ok=True)
        exec_path = _ensure_patchright_chrome_path()
        ctx = None
        try:
            with sync_pw() as p:
                try:
                    ctx, use_disp = _launch_cf_browser_ctx(p, prof_dir, proxy_cfg, exec_path)
                except Exception as exc:
                    self.boot_err = str(exc)
                    self._ready.set()
                    return

                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                try:
                    page.goto(FLICKS_GENRE, wait_until="domcontentloaded", timeout=28000)
                except Exception:
                    pass

                last_click = -10
                solved = False
                last_title = ""
                for step in range(max(10, self.max_wait_s)):
                    try:
                        title = page.title() or ""
                    except Exception:
                        title = ""
                    try:
                        cur_url = page.url or ""
                    except Exception:
                        cur_url = ""
                    last_title = title

                    if "Attention Required" in title:
                        self.boot_err = "Cloudflare Attention Required (IP blocked)"
                        break
                    if cur_url.startswith("chrome-error://"):
                        self.boot_err = f"browser proxy/network error ({cur_url[:60]})"
                        break

                    try:
                        html = page.content() or ""
                    except Exception:
                        html = ""

                    has_cf = any("challenges.cloudflare.com" in (fr.url or "") for fr in page.frames)
                    on_challenge = ("Just a moment" in title) or has_cf or _is_cf_challenge(200, html)
                    if not on_challenge and _is_valid_flicks_html(html, require_movies=True):
                        try:
                            cookies = ctx.cookies()
                        except Exception:
                            cookies = []
                        try:
                            ua = page.evaluate("() => navigator.userAgent") or USER_AGENT
                        except Exception:
                            ua = USER_AGENT
                        self.boot_sol = {
                            "response": html,
                            "cookies": cookies,
                            "userAgent": ua,
                            "proxy_url": self.proxy_url,
                            "engine": engine,
                            "display": use_disp,
                        }
                        solved = True
                        break

                    if step >= 2 and step - last_click >= 4:
                        if _click_turnstile_if_present(page):
                            last_click = step
                    page.wait_for_timeout(1000)

                if not solved:
                    if not self.boot_err:
                        self.boot_err = f"Turnstile timeout ({self.max_wait_s}s, title={last_title[:45]!r})"
                    self._ready.set()
                    return

                self._alive = True
                self._ready.set()

                # Serve authenticated in-browser fetch() calls until stopped
                while True:
                    try:
                        msg = self._q.get(timeout=1.0)
                    except Exception:
                        continue
                    if not msg or msg[0] == "stop":
                        break
                    _, f_url, f_ajax, f_geo, f_ref, f_tmo, ev, box = msg
                    try:
                        if f_geo:
                            geo_json = json.dumps(
                                {"gps": None, "region": f_geo, "choice": "region"},
                                separators=(",", ":"),
                            )
                            ctx.add_cookies([{
                                "name": "geo",
                                "value": urllib.parse.quote(geo_json),
                                "domain": ".flicks.co.uk",
                                "path": "/",
                            }])
                        hdrs: Dict[str, str] = {"Accept": "*/*"}
                        if f_ajax:
                            hdrs["is-ajax-call"] = "yes"
                            hdrs["X-Requested-With"] = "XMLHttpRequest"
                        res = page.evaluate(
                            """async ({url, headers, timeoutMs}) => {
                                const ctrl = new AbortController();
                                const tid = setTimeout(() => ctrl.abort(), timeoutMs);
                                try {
                                    const r = await fetch(url, {
                                        method: 'GET',
                                        headers,
                                        credentials: 'include',
                                        signal: ctrl.signal,
                                    });
                                    const text = await r.text();
                                    return {status: r.status, text};
                                } catch (e) {
                                    return {status: 0, text: '', err: String(e)};
                                } finally {
                                    clearTimeout(tid);
                                }
                            }""",
                            {"url": f_url, "headers": hdrs, "timeoutMs": int(f_tmo)},
                        )
                        st = int((res or {}).get("status") or 0)
                        txt = (res or {}).get("text") or ""
                        if st == 200 and not _is_cf_challenge(st, txt):
                            box["html"] = txt
                            self._cf_streak = 0
                        elif st in (403, 503) or _is_cf_challenge(st, txt):
                            self._cf_streak += 1
                            if self._cf_streak >= 6:
                                print("  ⚠ Flicks Patchright session hit repeated CF challenges — closing")
                                break
                    except Exception:
                        pass
                    finally:
                        ev.set()
        except Exception as exc:
            if not self._ready.is_set():
                self.boot_err = f"{type(exc).__name__}: {str(exc)[:180]}"
                self._ready.set()
        finally:
            self._alive = False
            if ctx is not None:
                try:
                    ctx.close()
                except Exception:
                    pass
            # Drain any pending waiters so no thread hangs
            while not self._q.empty():
                try:
                    msg = self._q.get_nowait()
                    if msg and msg[0] == "fetch":
                        msg[6].set()
                except Exception:
                    break
            shutil.rmtree(prof_dir, ignore_errors=True)
            if srv is not None:
                try:
                    srv.shutdown()
                    srv.server_close()
                except Exception:
                    pass


def _close_flicks_browser() -> None:
    global _FLICKS_BROWSER
    br = _FLICKS_BROWSER
    _FLICKS_BROWSER = None
    if br is not None:
        try:
            br.close()
        except Exception:
            pass


try:
    import atexit as _atexit
    _atexit.register(_close_flicks_browser)
except Exception:
    pass


def _patchright_solve_cf(url: str, proxy_url: Optional[str] = None, max_wait_s: int = 35,
                         min_len: int = 2000) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """One-shot Patchright Chromium Cloudflare/Turnstile solver (fallback alongside Byparr)."""
    sync_pw, engine = _import_patchright_sync()
    if sync_pw is None:
        return None, "patchright/playwright not installed"

    srv = None
    proxy_cfg = None
    if proxy_url:
        try:
            srv, lport, _fwd = _start_connect_forwarder(proxy_url)
            proxy_cfg = {"server": f"http://127.0.0.1:{lport}"}
        except Exception as exc:
            return None, f"forwarder failed: {exc}"

    prof_dir = f"/tmp/cf_pr_{int(time.time() * 1000)}_{os.getpid()}_{threading.get_ident()}"
    os.makedirs(prof_dir, exist_ok=True)
    exec_path = _ensure_patchright_chrome_path()
    try:
        with sync_pw() as p:
            ctx, use_disp = _launch_cf_browser_ctx(p, prof_dir, proxy_cfg, exec_path)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=28000)
                except Exception:
                    pass
                last_click = -10
                last_title = ""
                for step in range(max(10, max_wait_s)):
                    try:
                        title = page.title() or ""
                    except Exception:
                        title = ""
                    try:
                        cur_url = page.url or ""
                    except Exception:
                        cur_url = ""
                    last_title = title
                    if "Attention Required" in title:
                        return None, "Cloudflare Attention Required (IP blocked)"
                    if cur_url.startswith("chrome-error://"):
                        return None, f"browser proxy/network error ({cur_url[:60]})"
                    try:
                        html = page.content() or ""
                    except Exception:
                        html = ""
                    has_cf = any("challenges.cloudflare.com" in (fr.url or "") for fr in page.frames)
                    on_challenge = ("Just a moment" in title) or has_cf or _is_cf_challenge(200, html)
                    if not on_challenge and len(html) >= min_len:
                        cookies = ctx.cookies()
                        ua = page.evaluate("() => navigator.userAgent") or USER_AGENT
                        return {
                            "response": html,
                            "cookies": cookies,
                            "userAgent": ua,
                            "proxy_url": proxy_url,
                            "engine": engine,
                            "display": use_disp,
                        }, None
                    if step >= 2 and step - last_click >= 4:
                        if _click_turnstile_if_present(page):
                            last_click = step
                    page.wait_for_timeout(1000)
                return None, f"Turnstile timeout ({max_wait_s}s, title={last_title[:45]!r})"
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass
    except Exception as exc:
        return None, f"{type(exc).__name__}: {str(exc)[:180]}"
    finally:
        shutil.rmtree(prof_dir, ignore_errors=True)
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass


def bootstrap_flicks():
    global FLICKS_COOKIES, FLICKS_UA, _FLICKS_BOOTSTRAP_HTML, _FLICKS_GOOD_PROXIES
    global _FLICKS_BYPARR_DIRECT_DEAD, _FLICKS_DIRECT_DEAD, _FLICKS_ALL_DEAD, _FLICKS_BROWSER
    print("▸ bootstrapping Flicks (Patchright Chromium + fallback chain) …")
    _close_flicks_browser()
    _FLICKS_BOOTSTRAP_HTML = ""
    _FLICKS_BYPARR_DIRECT_DEAD = False
    _FLICKS_DIRECT_DEAD = False
    _FLICKS_ALL_DEAD = False
    last_err = None

    # 1. Fast direct curl_cffi check (~2s; instant if unblocked)
    for try_url, req_movies in ((FLICKS_GENRE, True), (f"{FLICKS_BASE}/", False)):
        res = _fetch_clean_via_cffi(try_url, proxy_url=None, timeout=12, min_len=4000)
        if res and _is_valid_flicks_html(res["response"], require_movies=req_movies):
            FLICKS_COOKIES = dict(res["cookies"])
            FLICKS_UA = res["userAgent"]
            if req_movies:
                _FLICKS_BOOTSTRAP_HTML = res["response"]
            print(f"  ✓ {len(FLICKS_COOKIES)} cookies (curl_cffi direct on {try_url})")
            return True
    _FLICKS_DIRECT_DEAD = True

    # 2. Byparr direct (Camoufox anti-detect browser in Docker — preferred when running)
    if _byparr_available():
        try:
            bsol = byparr_solve(FLICKS_GENRE, max_timeout_ms=45000, proxy_url=None)
            html = bsol.get("response") or ""
            if _is_valid_flicks_html(html, require_movies=True):
                FLICKS_COOKIES = {c["name"]: c["value"] for c in bsol.get("cookies", [])}
                FLICKS_UA = bsol.get("userAgent") or USER_AGENT
                _FLICKS_BOOTSTRAP_HTML = html
                print(f"  ✓ {len(FLICKS_COOKIES)} cookies (Byparr direct)")
                return True
        except Exception as exc:
            last_err = str(exc)
            _FLICKS_BYPARR_DIRECT_DEAD = True
            print(f"  ⚠ Flicks Byparr direct failed: {last_err[:140]}")
    else:
        _FLICKS_BYPARR_DIRECT_DEAD = True

    # 3. Patchright direct (real Chromium + Xvfb + Turnstile click)
    br = _FlicksBrowserClient(proxy_url=None, max_wait_s=38)
    sol = br.wait_ready(FLICKS_GENRE, require_movies=True)
    if sol:
        _FLICKS_BROWSER = br
        FLICKS_COOKIES = {c["name"]: c["value"] for c in sol.get("cookies", [])}
        FLICKS_UA = sol.get("userAgent") or USER_AGENT
        _FLICKS_BOOTSTRAP_HTML = sol.get("response") or ""
        print(f"  ✓ {len(FLICKS_COOKIES)} cookies ({sol.get('engine', 'patchright')} direct, display={sol.get('display')})")
        return True
    last_err = br.boot_err or "Patchright direct failed"
    br.close()
    print(f"  ⚠ Flicks Patchright direct failed: {last_err}")

    # 3. Fast parallel GB/IE/EU proxy collect + TCP + curl_cffi reachability probe
    clean_sol, tunnel_proxies = _collect_and_probe_cf_proxies(
        FLICKS_GENRE, require_movies=True, min_len=4000, max_tunnel_ok=12, label="Flicks"
    )
    if clean_sol:
        FLICKS_COOKIES = dict(clean_sol["cookies"])
        FLICKS_UA = clean_sol["userAgent"]
        _FLICKS_BOOTSTRAP_HTML = clean_sol["response"]
        win_px = clean_sol["proxy_url"]
        _FLICKS_GOOD_PROXIES = list(dict.fromkeys([win_px, *tunnel_proxies]))
        print(f"  ✓ {len(FLICKS_COOKIES)} cookies (curl_cffi via verified proxy {win_px})")
        return True

    # 4. Patchright ONLY on verified live-tunnel proxies (keeps winning browser alive for scans!)
    if tunnel_proxies:
        print(f"  ▸ Trying Flicks via Patchright + {min(6, len(tunnel_proxies))} verified tunnel proxy route(s)…")
        for px in tunnel_proxies[:6]:
            br_p = _FlicksBrowserClient(proxy_url=px, max_wait_s=35)
            sol_p = br_p.wait_ready(FLICKS_GENRE, require_movies=True)
            if sol_p:
                _FLICKS_BROWSER = br_p
                FLICKS_COOKIES = {c["name"]: c["value"] for c in sol_p.get("cookies", [])}
                FLICKS_UA = sol_p.get("userAgent") or USER_AGENT
                _FLICKS_BOOTSTRAP_HTML = sol_p.get("response") or ""
                _FLICKS_GOOD_PROXIES = list(dict.fromkeys([px, *tunnel_proxies]))
                print(f"  ✓ {len(FLICKS_COOKIES)} cookies ({sol_p.get('engine', 'patchright')} via {px})")
                return True
            last_err = br_p.boot_err or f"Patchright proxy {px} failed"
            br_p.close()
            print(f"  ⚠ Patchright proxy {px} failed: {last_err[:140]}")

    # 5. Optional Byparr on verified tunnel proxies (if running)
    if _byparr_available() and tunnel_proxies:
        bp_proxies = [p for p in tunnel_proxies if not p.lower().startswith("socks4")][:4]
        if bp_proxies:
            print(f"  ▸ Trying Flicks via Byparr + {len(bp_proxies)} verified tunnel proxy route(s)…")
            for px in bp_proxies:
                try:
                    bsol = byparr_solve(FLICKS_GENRE, max_timeout_ms=40000, proxy_url=px)
                    html = bsol.get("response") or ""
                    if _is_valid_flicks_html(html, require_movies=True):
                        FLICKS_COOKIES = {c["name"]: c["value"] for c in bsol.get("cookies", [])}
                        FLICKS_UA = bsol.get("userAgent") or USER_AGENT
                        _FLICKS_BOOTSTRAP_HTML = html
                        _FLICKS_GOOD_PROXIES = list(dict.fromkeys([px, *tunnel_proxies]))
                        print(f"  ✓ {len(FLICKS_COOKIES)} cookies (Byparr via {px})")
                        return True
                except Exception as exc:
                    last_err = str(exc)
                    print(f"  ⚠ Byparr ({px}) failed: {last_err[:140]}")

    _FLICKS_ALL_DEAD = True
    print(f"  ⚠ Flicks bootstrap unavailable across all routes ({last_err or 'unknown'})")
    return False


def bootstrap_vue():
    global VUE_SESSION
    print("\n▸ bootstrapping Vue (Patchright Chromium + fallback chain) …")
    last_err = None

    def _apply_browser_sol(sol, label):
        global VUE_SESSION
        VUE_SESSION = cffi_requests.Session(impersonate="chrome124")
        for c in sol.get("cookies", []):
            VUE_SESSION.cookies.set(c["name"], c["value"],
                                    domain=c.get("domain", ".myvue.com"),
                                    path=c.get("path", "/"))
        ua = sol.get("userAgent")
        if ua:
            VUE_SESSION.headers["User-Agent"] = ua
        print(f"  ✓ {len(sol.get('cookies', []))} cookies ({label})")

    def _apply_cffi_sol(res, label):
        global VUE_SESSION
        VUE_SESSION = cffi_requests.Session(impersonate="chrome124")
        for k, v in res["cookies"].items():
            VUE_SESSION.cookies.set(k, v, domain=".myvue.com", path="/")
        VUE_SESSION.headers["User-Agent"] = res["userAgent"]
        print(f"  ✓ {len(res['cookies'])} cookies ({label})")

    # 1. Fast direct curl_cffi bypass
    res = _fetch_clean_via_cffi("https://www.myvue.com/", proxy_url=None, timeout=12, min_len=2000)
    if res:
        _apply_cffi_sol(res, "curl_cffi direct")
        return

    # 2. Byparr direct (Camoufox anti-detect browser in Docker — preferred when running)
    if _byparr_available():
        try:
            bsol = byparr_solve("https://www.myvue.com/", max_timeout_ms=45000, proxy_url=None)
            if not _is_cf_challenge(200, bsol.get("response") or ""):
                _apply_browser_sol(bsol, "Byparr direct")
                return
        except Exception as exc:
            last_err = str(exc)
            print(f"  ⚠ Vue Byparr direct failed: {str(last_err)[:140]}")

    # 3. Patchright direct
    sol, err = _patchright_solve_cf("https://www.myvue.com/", proxy_url=None, max_wait_s=35, min_len=2000)
    if sol:
        _apply_browser_sol(sol, f"{sol.get('engine', 'patchright')} direct")
        return
    last_err = err
    print(f"  ⚠ Vue Patchright direct failed: {last_err}")

    # 3. Fast parallel proxy probe for myvue.com
    clean_sol, tunnel_proxies = _collect_and_probe_cf_proxies(
        "https://www.myvue.com/", require_movies=False, min_len=2000, max_tunnel_ok=10, label="Vue"
    )
    if clean_sol:
        _apply_cffi_sol(clean_sol, f"curl_cffi via {clean_sol['proxy_url']}")
        return

    # 4. Patchright on verified tunnel proxies only
    if tunnel_proxies:
        for px in tunnel_proxies[:5]:
            sol_p, err_p = _patchright_solve_cf("https://www.myvue.com/", proxy_url=px, max_wait_s=32, min_len=2000)
            if sol_p:
                _apply_browser_sol(sol_p, f"{sol_p.get('engine', 'patchright')} via {px}")
                return
            last_err = err_p
            print(f"  ⚠ Vue Patchright proxy {px} failed: {str(last_err)[:140]}")

    # 5. Optional Byparr on verified tunnel proxies (if running)
    if _byparr_available() and tunnel_proxies:
        for px in [p for p in tunnel_proxies if not p.lower().startswith("socks4")][:3]:
            try:
                bsol = byparr_solve("https://www.myvue.com/", max_timeout_ms=40000, proxy_url=px)
                if not _is_cf_challenge(200, bsol.get("response") or ""):
                    _apply_browser_sol(bsol, f"Byparr via {px}")
                    return
            except Exception as exc:
                last_err = str(exc)

    raise RuntimeError(f"Vue bootstrap failed across all routes: {last_err or 'unknown'}")


# ─── Sessions HTML parser ───────────────────────────────────────────────
class SessionsHTMLParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cinemas = []
        self._in_article = False
        self._depth = 0
        self._cur = None
        self._in_h4 = self._in_addr = False
        self._in_link = self._in_time = self._in_lbl = self._in_lbl_in = False
        self._cur_sess = None
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        cls = a.get("class", "")
        if tag == "article" and "timetable__article" in cls:
            self._in_article = True
            self._depth = 1
            self._cur = {"name": "", "slug": "", "flicks_url": "",
                         "address": "", "sessions": []}
            return
        if not self._in_article or self._cur is None:
            return
        if tag == "article":
            self._depth += 1
        if tag == "a" and not self._cur["flicks_url"]:
            href = a.get("href", "")
            if href.startswith("/cinema/"):
                self._cur["flicks_url"] = FLICKS_BASE + href
                self._cur["slug"] = href.strip("/").split("/")[-1]
        if tag == "h4":
            self._in_h4 = True
            self._buf = []
        elif tag == "small" and "cinema-address" in cls:
            self._in_addr = True
            self._buf = []
        elif tag == "a" and "times-calendar-times__button" in cls:
            self._in_link = True
            t24 = ""
            m = re.search(r"(\d{2}:\d{2}(?::\d{2})?)$", a.get("data-optlabel", ""))
            if m:
                t24 = m.group(1)[:5]
            self._cur_sess = {"booking_url": a.get("href", ""),
                              "time_display": "", "time_24h": t24, "formats": []}
        elif self._in_link and tag == "span":
            if "times-calendar-times__el__time" in cls:
                self._in_time = True
                self._buf = []
            elif "times-calendar-times__el__label" in cls:
                self._in_lbl = True
            elif self._in_lbl:
                self._in_lbl_in = True
                self._buf = []

    def handle_endtag(self, tag):
        if not self._in_article or self._cur is None:
            return
        if tag == "h4" and self._in_h4:
            self._cur["name"] = "".join(self._buf).strip()
            self._in_h4 = False
        elif tag == "small" and self._in_addr:
            self._cur["address"] = "".join(self._buf).strip()
            self._in_addr = False
        elif tag == "span" and self._in_time:
            if self._cur_sess is not None:
                self._cur_sess["time_display"] = "".join(self._buf).strip()
            self._in_time = False
        elif tag == "span" and self._in_lbl_in:
            v = "".join(self._buf).strip()
            if v and self._cur_sess is not None:
                self._cur_sess["formats"].append(v)
            self._in_lbl_in = False
        elif tag == "span" and self._in_lbl:
            self._in_lbl = False
        elif tag == "a" and self._in_link:
            if self._cur_sess is not None:
                self._cur["sessions"].append(self._cur_sess)
            self._cur_sess = None
            self._in_link = False
        elif tag == "article":
            self._depth -= 1
            if self._depth <= 0:
                self.cinemas.append(self._cur)
                self._cur = None
                self._in_article = False

    def handle_data(self, data):
        if self._in_h4 or self._in_addr or self._in_time or self._in_lbl_in:
            self._buf.append(data)


# ─── Genre discovery ───────────────────────────────────────────────────
FLICKS_MIRROR_GENRES = [
    ("flicks.com.au", "https://www.flicks.com.au/genre/bollywood-indian-cinema/"),
    ("flicks.co.nz", "https://www.flicks.co.nz/genre/bollywood-indian-cinema/"),
]
SHOWCASE_SITEMAP_URL = "https://www.showcasecinemas.co.uk/sitemap-0.xml"
_LAST_DISCOVERY_SOURCE = "flicks_uk"


def _norm_movie_key(text: str) -> str:
    s = re.sub(r"\(\s*(?:19|20)\d{2}\s*\)", "", text or "")
    s = re.sub(r"\b(?:19|20)\d{2}\b", "", s)
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _fetch_showcase_uk_sitemap_movies() -> List[Dict[str, str]]:
    """Fetch live UK movies from Showcase's public Cloudflare-free sitemap."""
    movies: List[Dict[str, str]] = []
    seen: Set[str] = set()
    try:
        r = requests.get(
            SHOWCASE_SITEMAP_URL,
            headers={"User-Agent": USER_AGENT, "Accept": "application/xml,text/xml,*/*"},
            timeout=12,
        )
        if r.status_code != 200 or not r.text:
            return []
        for m in re.finditer(r"https?://(?:www\.)?showcasecinemas\.co\.uk/movies/\d+-([a-z0-9-]+)/?", r.text, re.I):
            slug = m.group(1).strip("-").lower()
            if not slug or slug in seen:
                continue
            if any(x in slug for x in ("sensory-friendly", "royal-ballet", "met-opera", "national-theatre", "nt-live", "opera-de-paris", "secret-screening")):
                continue
            seen.add(slug)
            title = slug.replace("-", " ").title()
            movies.append({"slug": slug, "title": title[:120]})
    except Exception as exc:
        print(f"  ⚠ Showcase UK sitemap fallback error: {exc}")
    return movies


def _parse_flicks_mirror_cinema_sections(page_html: str) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """Extract only theatrical ('Now playing' / 'Coming Soon' to Cinemas) entries from Flicks AU/NZ."""
    now_playing: List[Dict[str, str]] = []
    coming_soon: List[Dict[str, str]] = []
    seen: Set[str] = set()
    headings = list(re.finditer(r"<h([1-3])[^>]*>(.*?)</h\1>", page_html, re.S | re.I))
    section = None
    for i, m in enumerate(headings):
        level = int(m.group(1))
        txt = _html_mod.unescape(" ".join(re.sub(r"<[^>]+>", " ", m.group(2)).split())).strip()
        if not txt:
            continue
        low = txt.lower()
        if "now playing" in low and "cinema" in low:
            section = "now"
            continue
        if "coming soon" in low and "cinema" in low:
            section = "soon"
            continue
        if level <= 2:
            section = None
            continue
        if section is None:
            continue
        seg_end = headings[i + 1].start() if i + 1 < len(headings) else min(len(page_html), m.end() + 2000)
        seg = page_html[max(0, m.start() - 600):seg_end]
        mm = re.search(r"/movie/([a-z0-9-]+)/?", seg)
        if not mm:
            continue
        slug = mm.group(1).lower()
        if slug in NON_MOVIE_SLUGS or slug in seen:
            continue
        seen.add(slug)
        entry = {"slug": slug, "title": txt[:120]}
        if section == "now":
            now_playing.append(entry)
        else:
            coming_soon.append(entry)
    return now_playing, coming_soon


def _discover_from_flicks_mirrors_and_showcase(limit: int) -> Tuple[List[Dict[str, str]], str]:
    """Cloudflare-free Indian movie discovery using Flicks AU/NZ mirrors + Showcase UK sitemap."""
    import html as _h
    global _html_mod
    _html_mod = _h

    mirror_now: List[Dict[str, str]] = []
    mirror_soon: List[Dict[str, str]] = []
    mirror_seen: Set[str] = set()
    used_sources: List[str] = []

    for label, url in FLICKS_MIRROR_GENRES:
        try:
            r = requests.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*"},
                timeout=12,
            )
            if r.status_code != 200 or _is_cf_challenge(r.status_code, r.text):
                print(f"  ⚠ Mirror {label} unavailable (HTTP {r.status_code})")
                continue
            now_list, soon_list = _parse_flicks_mirror_cinema_sections(r.text)
            added = 0
            for item in now_list:
                nk = _norm_movie_key(item["slug"])
                if nk not in mirror_seen:
                    mirror_seen.add(nk)
                    mirror_now.append(item)
                    added += 1
            for item in soon_list:
                nk = _norm_movie_key(item["slug"])
                if nk not in mirror_seen:
                    mirror_seen.add(nk)
                    mirror_soon.append(item)
                    added += 1
            if added or now_list or soon_list:
                used_sources.append(label)
                print(f"  ✓ Mirror {label}: {len(now_list)} now playing, {len(soon_list)} coming soon")
        except Exception as exc:
            print(f"  ⚠ Mirror {label} error: {exc}")

    showcase_movies = _fetch_showcase_uk_sitemap_movies()
    showcase_by_norm: Dict[str, Dict[str, str]] = {}
    for sm in showcase_movies:
        nk = _norm_movie_key(sm["slug"])
        if nk and nk not in showcase_by_norm:
            showcase_by_norm[nk] = sm
    if showcase_movies:
        used_sources.append("showcase_uk_sitemap")
        print(f"  ✓ Showcase UK sitemap: {len(showcase_movies)} live UK title(s)")

    ordered: List[Dict[str, str]] = []
    seen_norm: Set[str] = set()

    def push(item: Dict[str, str], prefer_title: Optional[str] = None) -> None:
        nk = _norm_movie_key(item["slug"]) or _norm_movie_key(item["title"])
        if not nk or nk in seen_norm:
            return
        seen_norm.add(nk)
        ordered.append({"slug": item["slug"], "title": (prefer_title or item["title"])[:120]})

    # 1. Highest priority: mirror Indian theatrical movies confirmed on Showcase UK right now
    for item in [*mirror_now, *mirror_soon]:
        nk = _norm_movie_key(item["slug"])
        if nk in showcase_by_norm:
            push(item)

    # 2. Showcase UK movies matching KNOWN_INDIAN_TITLES (catches UK-only releases e.g. Ramayana)
    known_norms = [re.sub(r"[^a-z0-9]+", " ", kw).strip() for kw in KNOWN_INDIAN_TITLES if kw]
    for sm in showcase_movies:
        sm_norm = re.sub(r"[^a-z0-9]+", " ", sm["title"].lower()).strip()
        if any(kw and kw in sm_norm for kw in known_norms):
            push(sm)

    # 3. Remaining Flicks mirror Indian theatrical movies (now playing first, then coming soon)
    for item in [*mirror_now, *mirror_soon]:
        push(item)

    ordered = [
        it for it in ordered
        if not NON_INDIAN_EVENT_RE.search(f"{it['slug'].replace('-', ' ')} {it['title']}")
    ]
    src = "+".join(used_sources) if used_sources else "none"
    return ordered[:limit], src


NON_INDIAN_EVENT_RE = re.compile(
    r"\b("
    r"dune|avengers|hunger\s+games|hexed|behemoth|focker|ebenezer|how\s+to\s+rob\s+a\s+bank|"
    r"you\s+can\s+see\s+everything|ray\s+gunn|zootropolis|zootopia|jumanji|wicked|moana|mufasa|"
    r"avatar|toy\s+story|frozen|shrek|spider-?man|jurassic\s+world|superman|fantastic\s+four|"
    r"thunderbolts|captain\s+america|snow\s+white|minecraft|lilo\s*&\s*stitch|how\s+to\s+train\s+your\s+dragon|"
    r"met\s+opera|royal\s+opera|royal\s+ballet|nt\s+live|national\s+theatre|andre\s+rieu|"
    r"peppa|baby\s+shark|cbeebies|panto|polar\s+express|home\s+alone|die\s+hard|elf|"
    r"muppet\s+christmas|grinch|it'?s\s+a\s+wonderful\s+life|bollywoof|la\s+bayad|"
    r"billy\s+bragg|bts\s+world\s+tour|live\s+viewing|secret\s+screaming|gladiator|paddington|"
    r"nosferatu|kraven|sonic|wild\s+robot|conjuring|exorcist|evil\s+dead|scream\s+\d"
    r")\b",
    re.I,
)


def _extract_flicks_main_soup(html: str) -> BeautifulSoup:
    """Scope Flicks genre HTML to <main> and strip footer/aside/nav/header/trending search modal."""
    soup = BeautifulSoup(html, "html.parser")
    main_el = soup.find("main")
    root = main_el if main_el is not None else soup
    for tag in root.select(
        "footer, aside, nav, header, script, style, noscript, "
        ".modal, .search-nav, .search-nav__trending, .footer, .footer-v6"
    ):
        tag.decompose()
    return root


def discover_top_movies(max_movies: Optional[int] = None,
                        max_pages: Optional[int] = None):
    global _FLICKS_BOOTSTRAP_HTML, _LAST_DISCOVERY_SOURCE
    limit = max_movies if max_movies is not None else TOP_N_MOVIES
    pages_limit = max_pages if max_pages is not None else FLICKS_MAX_PAGES
    _LAST_DISCOVERY_SOURCE = "flicks_uk"

    movies_ordered: List[Dict[str, str]] = []
    seen_idx: Dict[str, int] = {}

    if _FLICKS_ALL_DEAD and not _FLICKS_BOOTSTRAP_HTML:
        print("▸ Flicks UK blocked across all routes — skipping dead genre retries")
    else:
        queue = [FLICKS_GENRE]
        visited: Set[str] = set()
        while queue and len(visited) < pages_limit:
            url = queue.pop(0)
            if url in visited:
                continue
            visited.add(url)
            print(f"▸ Flicks genre {len(visited)}/{pages_limit}")
            if url == FLICKS_GENRE and _FLICKS_BOOTSTRAP_HTML:
                html = _FLICKS_BOOTSTRAP_HTML
                _FLICKS_BOOTSTRAP_HTML = ""
                print("  ✓ Reusing bootstrapped Flicks genre HTML")
            else:
                html = flicks_get(url, byparr_fallback=True)
            if not html:
                if _FLICKS_DIRECT_DEAD and _FLICKS_BYPARR_DIRECT_DEAD and not _FLICKS_GOOD_PROXIES:
                    break
                continue
            root = _extract_flicks_main_soup(html)
            for a in root.select("a[href]"):
                href = urljoin(FLICKS_BASE, a["href"].strip())
                m = re.match(r"^https?://(?:www\.)?flicks\.co\.uk/movie/([a-z0-9-]+)/?$", href)
                if not m:
                    continue
                slug = m.group(1)
                if slug in NON_MOVIE_SLUGS:
                    continue
                raw_text = " ".join(a.get_text(" ", strip=True).split())
                if slug in seen_idx:
                    if raw_text and len(raw_text) > 1:
                        movies_ordered[seen_idx[slug]]["title"] = raw_text[:120]
                    continue
                if len(movies_ordered) >= limit:
                    continue
                title = raw_text or slug.replace("-", " ").title()
                if NON_INDIAN_EVENT_RE.search(f"{slug.replace('-', ' ')} {title}"):
                    continue
                seen_idx[slug] = len(movies_ordered)
                movies_ordered.append({"slug": slug, "title": title[:120]})
            if len(movies_ordered) >= limit:
                break
            for a in root.select('a[href*="page="]'):
                nxt = urljoin(FLICKS_BASE, a["href"])
                if nxt not in visited and nxt not in queue:
                    queue.append(nxt)
                    break
            time.sleep(FLICKS_DELAY)

    if not movies_ordered:
        print("▸ Trying Cloudflare-free fallback discovery (Flicks AU/NZ mirrors + Showcase UK sitemap)…")
        fallback_movies, fallback_src = _discover_from_flicks_mirrors_and_showcase(limit)
        if fallback_movies:
            movies_ordered = fallback_movies
            _LAST_DISCOVERY_SOURCE = fallback_src

    print(f"\n▸ Discovered {len(movies_ordered)} Indian movie(s) [source={_LAST_DISCOVERY_SOURCE}]:")
    for i, m in enumerate(movies_ordered, 1):
        print(f"  {i:>2}. {m['title'][:50]:<50s}  ({m['slug']})")
    return movies_ordered


# ─── Showcase URL helpers ──────────────────────────────────────────────
def extract_showcase_uuid(url: str) -> Optional[str]:
    """Return the first UUID on any *.showcasecinemas.co.uk URL.

    Handles both direct ticketing URLs
      https://tickets.showcasecinemas.co.uk/launch/ticketing/<uuid>
    and Flicks redirect-wrapped ones:
      https://www.flicks.co.uk/redirect/?url=https%3A%2F%2F…%2F<uuid>
    by URL-unquoting first, then scanning for the UUID pattern.
    """
    if not url:
        return None
    raw = urllib.parse.unquote(url)
    if not SHOWCASE_HOST_RE.search(raw):
        return None
    m = SHOWCASE_UUID_RE.search(raw)
    return m.group(0).lower() if m else None


# ─── Session scan ──────────────────────────────────────────────────────
def fetch_region_sessions(movie_slug, region):
    html = flicks_get(
        f"{FLICKS_BASE}/movie/sessions/{movie_slug}/{TARGET_DATE}/region/",
        is_ajax=True, geo_region=region,
        referer=f"{FLICKS_BASE}/movie/{movie_slug}/",
        byparr_fallback=True,
    )
    if not html:
        return []
    parser = SessionsHTMLParser()
    parser.feed(html)
    return parser.cinemas



# ─── CinemaGuide UK API + Fuzzy Movie Name Matching ────────────────────
CINEMAGUIDE_VENUES_URL = "https://europe-west2-cinema-viewer1.cloudfunctions.net/getAllVenues"
CINEMAGUIDE_SCREENINGS_URL = "https://europe-west2-cinema-viewer1.cloudfunctions.net/api/getScreenings"
CINEMAGUIDE_UA = "DesiScreenUK-PythonFetcher/1.0 (https://cinemaguide.co.uk)"
CINEMAGUIDE_CHUNK_SIZE = 20
CINEMAGUIDE_CONCURRENCY = 2
CINEMAGUIDE_DELAY_SEC = 0.35
CINEMAGUIDE_MAX_RETRIES = 3
CINEMAGUIDE_TIMEOUT_SEC = 20

_FUZZY_LANG_TOKENS = {
    "hindi", "tamil", "telugu", "malayalam", "punjabi", "kannada",
    "bengali", "bangla", "marathi", "gujarati", "urdu", "english",
    "indian", "dubbed", "subtitled", "sub", "subs", "eng", "original",
    "language", "version", "edition", "uncut", "extended",
}
_FUZZY_FORMAT_TOKENS = {
    "imax", "4dx", "screenx", "dolby", "isense", "3d", "2d", "atmos",
    "superscreen", "vip", "reissue", "rerelease", "release", "classic",
    "special", "event", "preview", "early", "access", "live", "theatrical",
    "cinema", "screening", "show", "qna", "qa", "in", "with", "the",
}
_FUZZY_STRIP_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_FUZZY_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
_FUZZY_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _canonical_movie_core(text: str) -> str:
    """Normalize a movie title/slug for fuzzy matching.

    Treats 'king-2026' == 'king' == 'king hindi' == 'king (language)' == 'king YYYY'.
    """
    import html as _h_mod
    s = _h_mod.unescape(str(text or "")).lower().strip()
    s = s.replace("&", " and ")
    # Remove parenthetical/bracketed tags like (Hindi), (2026), (Subtitled), [IMAX]
    s = _FUZZY_STRIP_RE.sub(" ", s)
    s = _FUZZY_NON_ALNUM_RE.sub(" ", s)
    s = _FUZZY_YEAR_RE.sub(" ", s)
    raw_tokens = [t for t in s.split() if t]
    # Strip language & format noise tokens (keep at least 1 token if all would be dropped)
    core_tokens = [
        t for t in raw_tokens
        if t not in _FUZZY_LANG_TOKENS and t not in _FUZZY_FORMAT_TOKENS
    ]
    if not core_tokens:
        core_tokens = [t for t in raw_tokens if t not in _FUZZY_FORMAT_TOKENS] or raw_tokens
    return " ".join(core_tokens).strip()


def _squash_movie_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", _canonical_movie_core(text))


def _fuzzy_title_score(cand_a: str, cand_b: str) -> float:
    """Score similarity between two movie titles/slugs (0.0..1.0)."""
    import difflib as _difflib
    core_a = _canonical_movie_core(cand_a)
    core_b = _canonical_movie_core(cand_b)
    if not core_a or not core_b:
        return 0.0
    if core_a == core_b:
        return 1.0
    sq_a = re.sub(r"\s+", "", core_a)
    sq_b = re.sub(r"\s+", "", core_b)
    if sq_a and sq_a == sq_b:
        return 1.0

    # Strip leading "the " for comparison
    ta = re.sub(r"^the\s+", "", core_a)
    tb = re.sub(r"^the\s+", "", core_b)
    if ta and tb and ta == tb:
        return 0.98

    toks_a = set(core_a.split())
    toks_b = set(core_b.split())
    # Guard against short single-word titles falsely matching unrelated films
    # e.g. 'king' must NOT match 'lion king', 'king kong', or 'king lear'.
    if len(toks_a) == 1 or len(toks_b) == 1:
        # Still allow exact squashed prefix when a movie has a trailing language glued on
        # (CinemaGuide keys look like 'kinghindi', 'kingtelugu', 'king2026').
        shorter, longer = (sq_a, sq_b) if len(sq_a) <= len(sq_b) else (sq_b, sq_a)
        if shorter and longer.startswith(shorter):
            tail = longer[len(shorter):]
            if re.fullmatch(r"(19|20)\d{2}", tail) or tail in _FUZZY_LANG_TOKENS or tail in _FUZZY_FORMAT_TOKENS:
                return 0.97
        # Allow concatenated Hindi/language variants e.g. 'dhurandhar' vs 'dhurandharhindi2026'
        if shorter and longer.startswith(shorter):
            tail_clean = re.sub(r"(19|20)\d{2}", "", longer[len(shorter):])
            if tail_clean in _FUZZY_LANG_TOKENS or tail_clean == "":
                return 0.96
        if len(shorter) >= 6:
            r = _difflib.SequenceMatcher(None, sq_a, sq_b).ratio()
            if r >= 0.88:
                return r
        return 0.0

    # Multi-word fuzzy match: token containment + SequenceMatcher
    inter = toks_a & toks_b
    min_len = min(len(toks_a), len(toks_b))
    max_len = max(len(toks_a), len(toks_b))
    if inter and len(inter) == min_len and (min_len / max_len) >= 0.65:
        return 0.91
    r_core = _difflib.SequenceMatcher(None, core_a, core_b).ratio()
    r_sq = _difflib.SequenceMatcher(None, sq_a, sq_b).ratio()
    best = max(r_core, r_sq)
    return best if best >= 0.85 else 0.0


def _match_movie_fuzzy(
    cg_title: str,
    cg_key: str,
    movies: List[Dict[str, Any]],
    threshold: float = 0.85,
) -> Optional[Dict[str, Any]]:
    """Return the best-matching movie dict from `movies` for a CinemaGuide title/key."""
    if NON_INDIAN_EVENT_RE.search(f"{cg_title} {cg_key}"):
        return None
    best_movie = None
    best_score = 0.0
    for m in movies:
        s1 = _fuzzy_title_score(cg_title, m.get("title", ""))
        s2 = _fuzzy_title_score(cg_title, m.get("slug", ""))
        s3 = _fuzzy_title_score(cg_key, m.get("title", ""))
        s4 = _fuzzy_title_score(cg_key, m.get("slug", ""))
        sc = max(s1, s2, s3, s4)
        if sc > best_score:
            best_score = sc
            best_movie = m
    if best_movie is not None and best_score >= threshold:
        return best_movie
    return None


def _cg_polite_post_json(url: str, payload: Dict[str, Any], label: str) -> Dict[str, Any]:
    import email.utils as _eu
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": CINEMAGUIDE_UA,
    }
    last_err = None
    for attempt in range(1, CINEMAGUIDE_MAX_RETRIES + 1):
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=CINEMAGUIDE_TIMEOUT_SEC)
            if r.status_code == 429 or r.status_code in (500, 502, 503, 504):
                if attempt < CINEMAGUIDE_MAX_RETRIES:
                    ra = r.headers.get("Retry-After")
                    wait = None
                    if ra:
                        try:
                            wait = min(max(float(ra), 0.0), 30.0)
                        except ValueError:
                            try:
                                parsed = _eu.parsedate_to_datetime(ra)
                                wait = min(max(parsed.timestamp() - time.time(), 0.0), 30.0)
                            except Exception:
                                wait = None
                    if wait is None:
                        wait = 0.8 * (2 ** (attempt - 1)) + random.uniform(0, 0.25)
                    print(f"  [retry {attempt}/{CINEMAGUIDE_MAX_RETRIES}] {label}: HTTP {r.status_code}, waiting {wait:.2f}s")
                    time.sleep(wait)
                    continue
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            last_err = exc
            if attempt < CINEMAGUIDE_MAX_RETRIES:
                wait = 0.8 * (2 ** (attempt - 1)) + random.uniform(0, 0.25)
                time.sleep(wait)
                continue
            raise RuntimeError(f"{label} failed: {exc}") from exc
    raise RuntimeError(f"{label} failed: {last_err}")


def _cg_normalize_url(raw_url: str) -> str:
    return re.sub(r"^(https?://[^/]+)//+", r"\1/", (raw_url or "").strip(), flags=re.I)


def _cg_iso_to_local(iso_utc: str, tz_name: str = "Europe/London") -> Tuple[str, str, str]:
    """Return (YYYY-MM-DD, HH:MM, display_12h) in local UK/IE timezone."""
    from datetime import timezone as _tz_utc
    try:
        from zoneinfo import ZoneInfo as _ZI
        tz = _ZI(tz_name)
    except Exception:
        tz = _tz_utc.utc
    try:
        parsed = datetime.fromisoformat(str(iso_utc).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_tz_utc.utc)
        local = parsed.astimezone(tz)
        d_str = local.strftime("%Y-%m-%d")
        t24 = local.strftime("%H:%M")
        h = local.hour
        ampm = "AM" if h < 12 else "PM"
        h12 = h % 12 or 12
        tdisp = f"{h12}:{local.minute:02d} {ampm}"
        return d_str, t24, tdisp
    except Exception:
        m_d = re.match(r"^(\d{4}-\d{2}-\d{2})", str(iso_utc or ""))
        m_t = re.search(r"T(\d{2}:\d{2})", str(iso_utc or ""))
        t24 = m_t.group(1) if m_t else ""
        return (m_d.group(1) if m_d else ""), t24, t24


def _cg_detect_formats(title: str) -> List[str]:
    low = (title or "").lower()
    fmts: List[str] = []
    for kw, label in (
        ("imax", "IMAX"),
        ("4dx", "4DX"),
        ("screenx", "ScreenX"),
        ("dolby", "Dolby"),
        ("isense", "iSense"),
        ("3d", "3D"),
        ("subtitled", "Subtitled"),
    ):
        if kw in low:
            fmts.append(label)
    return fmts


def scan_movies_via_cinemaguide(movies: List[Dict[str, Any]], target_date: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Fetch UK showtimes from CinemaGuide UK public API and fuzzy-match against Flicks movie names.

    Populates Cineworld, Vue, and Showcase booking IDs in one polite pass (NO Flicks session scraping,
    NO shards needed!). Returns (movies_data_list, stats_dict).
    """
    print(f"\n▸ CinemaGuide UK API scan for {len(movies)} movie(s) on {target_date} …")
    try:
        venues_json = _cg_polite_post_json(CINEMAGUIDE_VENUES_URL, {"data": {}}, "getAllVenues")
    except Exception as exc:
        print(f"  ⚠ CinemaGuide UK directory failed: {exc}")
        return [], {"ok": False, "error": str(exc)}

    all_venues = venues_json.get("result") or []
    # Keep Cineworld + Vue + Showcase (plus The Light, Reel, Omniplex for complete coverage)
    target_kws = ("cineworld", "vue", "showcase", "the light", "reel", "omniplex")
    slugs = [
        v["venue_slug"] for v in all_venues
        if v.get("venue_slug") and any(kw in (v.get("venue_name") or "").lower() for kw in target_kws)
    ]
    if not slugs:
        print("  ⚠ CinemaGuide UK returned 0 matching UK chain venues")
        return [], {"ok": False, "error": "no matching venues"}

    chunks = [slugs[i : i + CINEMAGUIDE_CHUNK_SIZE] for i in range(0, len(slugs), CINEMAGUIDE_CHUNK_SIZE)]
    print(f"  ▸ Scanning {len(slugs)} UK chain venues across {len(chunks)} polite batch(es) (concurrency={CINEMAGUIDE_CONCURRENCY}) …")

    def _fetch_batch(idx: int, chunk: List[str]) -> Dict[str, Any]:
        try:
            return _cg_polite_post_json(
                CINEMAGUIDE_SCREENINGS_URL,
                {"venues": chunk, "page": 0, "initial_view": False},
                f"getScreenings[{idx}/{len(chunks)}]",
            )
        finally:
            time.sleep(CINEMAGUIDE_DELAY_SEC)

    movie_data = {
        m["slug"]: {
            "slug": m["slug"],
            "title": m["title"],
            "cineworld_sessions": {},
            "vue_sessions": {},
            "showcase_sessions": {},
            "regions_found": set(),
            "cinemaguide_matched_titles": set(),
        }
        for m in movies
    }
    chunks_ok = chunks_fail = 0
    films_seen = 0
    matched_films: Dict[str, str] = {}

    with ThreadPoolExecutor(max_workers=CINEMAGUIDE_CONCURRENCY) as pool:
        futs = {pool.submit(_fetch_batch, i + 1, ch): i + 1 for i, ch in enumerate(chunks)}
        for fut in as_completed(futs):
            try:
                res = fut.result()
                chunks_ok += 1
            except Exception as exc:
                chunks_fail += 1
                print(f"  ⚠ Batch {futs[fut]}/{len(chunks)} skipped: {exc}")
                continue
            meta_map = res.get("film_meta_data_map") or {}
            film_data = (res.get("all_screenings_on_all_dates") or {}).get("film_data") or []
            for f in film_data:
                fkey = str(f.get("title") or "").strip()
                if not fkey:
                    continue
                meta = meta_map.get(fkey) or {}
                display_title = str(meta.get("display_film_title") or fkey).strip()
                films_seen += 1
                matched = _match_movie_fuzzy(display_title, fkey, movies)
                if not matched:
                    continue
                mslug = matched["slug"]
                matched_films[fkey] = matched["title"]
                bucket = movie_data[mslug]
                bucket["cinemaguide_matched_titles"].add(display_title)
                fmts = _cg_detect_formats(display_title)

                for d_obj in f.get("screenings_data") or []:
                    for s in d_obj.get("screenings") or []:
                        v_name = str(s.get("venue_name") or "").strip()
                        iso_t = str(s.get("time") or "").strip()
                        url = _cg_normalize_url(str(s.get("link") or ""))
                        if not v_name or not iso_t or not url:
                            continue
                        d_str, t24, tdisp = _cg_iso_to_local(iso_t, "Europe/London")
                        if d_str != target_date:
                            continue
                        bucket["regions_found"].add("cinemaguide-uk")

                        cw = CINEWORLD_SESSION_PAT.search(url)
                        if cw:
                            bucket["cineworld_sessions"][cw.group(1)] = {
                                "cinema": v_name,
                                "time_24h": t24,
                                "time_display": tdisp,
                                "formats": fmts,
                                "region": "cinemaguide-uk",
                            }
                            continue

                        vue = VUE_SESSION_PAT.search(url)
                        if vue:
                            cid, fid, sid = vue.groups()
                            bucket["vue_sessions"][sid] = {
                                "cinema_id": cid,
                                "cinema": v_name,
                                "film_id": fid,
                                "time_24h": t24,
                                "time_display": tdisp,
                                "formats": fmts,
                                "region": "cinemaguide-uk",
                            }
                            continue

                        sc_uuid = extract_showcase_uuid(url)
                        if sc_uuid:
                            bucket["showcase_sessions"][sc_uuid] = {
                                "cinema": v_name,
                                "time_24h": t24,
                                "time_display": tdisp,
                                "formats": fmts,
                                "region": "cinemaguide-uk",
                                "booking_url": url,
                            }
                            continue

    print(f"  ✓ CinemaGuide UK: {chunks_ok}/{len(chunks)} batches OK ({chunks_fail} failed), {len(matched_films)} fuzzy title match(es)")
    result = []
    for m in movies:
        d = movie_data[m["slug"]]
        cw_n = len(d["cineworld_sessions"])
        vue_n = len(d["vue_sessions"])
        sc_n = len(d["showcase_sessions"])
        if cw_n or vue_n or sc_n:
            matched_lbl = ", ".join(sorted(d["cinemaguide_matched_titles"]))
            print(f"    • {m['title'][:36]:<36s} ← [{matched_lbl[:34]}]  CW={cw_n:>3d} VUE={vue_n:>3d} SH={sc_n:>3d}")
            d["regions_found"] = sorted(d["regions_found"])
            d["cinemaguide_matched_titles"] = sorted(d["cinemaguide_matched_titles"])
            result.append(d)

    return result, {
        "ok": chunks_ok > 0,
        "venues": len(slugs),
        "batches_ok": chunks_ok,
        "batches_fail": chunks_fail,
        "matched_movies": len(result),
    }


def scan_all_movies(movies):
    cg_data, _ = scan_movies_via_cinemaguide(movies, TARGET_DATE)
    if cg_data:
        return cg_data
    if _FLICKS_ALL_DEAD:
        print(f"\n▸ Skipping Flicks region scan (Flicks UK blocked across all routes)")
        return []
    total_tasks = len(movies) * len(REGIONS_TO_TRY)
    print(f"\n▸ Session scan: {len(movies)} movies × {len(REGIONS_TO_TRY)} regions = "
          f"{total_tasks} requests")
    print(f"  Proxy pool: {_PROXY_POOL.summary()}")

    movie_data = {
        m["slug"]: {"slug": m["slug"], "title": m["title"],
                    "cineworld_sessions": {}, "vue_sessions": {},
                    "showcase_sessions": {},
                    "regions_found": set()}
        for m in movies
    }
    tasks = [(m, r) for m in movies for r in REGIONS_TO_TRY]
    done = empty = 0
    _update_watchdog(label="scan", done=0, total=total_tasks)

    with ThreadPoolExecutor(max_workers=FLICKS_WORKERS) as pool:
        futures = {pool.submit(fetch_region_sessions, m["slug"], r): (m, r)
                   for m, r in tasks}
        for fut in as_completed(futures):
            movie, region = futures[fut]
            done += 1
            _update_watchdog(done=done)
            try:
                cinemas = fut.result()
            except Exception:
                cinemas = []
            if not cinemas:
                empty += 1
            else:
                movie_data[movie["slug"]]["regions_found"].add(region)
                for cinema in cinemas:
                    for sess in cinema.get("sessions", []):
                        url = sess.get("booking_url", "")

                        cw = CINEWORLD_SESSION_PAT.search(url)
                        if cw:
                            movie_data[movie["slug"]]["cineworld_sessions"][cw.group(1)] = {
                                "cinema": cinema.get("name", ""),
                                "time_24h": sess.get("time_24h") or "",
                                "time_display": sess.get("time_display") or "",
                                "formats": sess.get("formats", []),
                                "region": region,
                            }
                            continue

                        vue = VUE_SESSION_PAT.search(url)
                        if vue:
                            cid, fid, sid = vue.groups()
                            movie_data[movie["slug"]]["vue_sessions"][sid] = {
                                "cinema_id": cid, "cinema": cinema.get("name", ""),
                                "film_id": fid,
                                "time_24h": sess.get("time_24h") or "",
                                "time_display": sess.get("time_display") or "",
                                "formats": sess.get("formats", []),
                                "region": region,
                            }
                            continue

                        # ══ SHOWCASE ═════════════════════════════════════
                        sc_uuid = extract_showcase_uuid(url)
                        if sc_uuid:
                            movie_data[movie["slug"]]["showcase_sessions"][sc_uuid] = {
                                "cinema": cinema.get("name", ""),
                                "time_24h": sess.get("time_24h") or "",
                                "time_display": sess.get("time_display") or "",
                                "formats": sess.get("formats", []),
                                "region": region,
                                "booking_url": url,
                            }
                            continue

            if done % 50 == 0:
                print(f"  … {done}/{total_tasks} "
                      f"(empty={empty}, {_PROXY_POOL.summary()})")

    print(f"\n▸ Scan results:")
    result = []
    for movie in movies:
        data = movie_data[movie["slug"]]
        cw_count = len(data["cineworld_sessions"])
        vue_count = len(data["vue_sessions"])
        sh_count = len(data["showcase_sessions"])
        regions = len(data["regions_found"])
        if cw_count or vue_count or sh_count:
            result.append(data)
            print(f"  ✓ {movie['title'][:40]:<40s}  CW={cw_count:>3d}  VUE={vue_count:>3d}  "
                  f"SH={sh_count:>3d}  ({regions} region(s))")
        else:
            print(f"  · {movie['title'][:40]:<40s}  (no sessions on {TARGET_DATE})")
    return result


# ─── Cineworld OCAPI ────────────────────────────────────────────────────
def fetch_cineworld_guest_token():
    print("  ▸ Cineworld guest token …")
    page = f"{CINEWORLD_WEB_BASE}/order/showtimes/103-123223/seats"
    r = requests.get(page, headers={
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "User-Agent": USER_AGENT,
        "Accept-Language": "en-GB,en;q=0.9",
    }, timeout=20)
    r.raise_for_status()
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
    if not m:
        raise RuntimeError("No __NEXT_DATA__ on Cineworld seat page")
    data = json.loads(m.group(1))
    token = (data.get("props", {}).get("pageProps", {})
             .get("environment", {}).get("gasToken", ""))
    if not token:
        raise RuntimeError("No gasToken in Cineworld __NEXT_DATA__")
    print("  ✓ Cineworld token obtained")
    return token


def cineworld_ocapi_get(path, token):
    r = requests.get(f"{CINEWORLD_API_BASE}{path}",
                     headers={**CINEWORLD_HEADERS,
                              "Authorization": f"Bearer {token}"},
                     timeout=25)
    r.raise_for_status()
    return r.json()


def fetch_cineworld_seat_stats_direct(sid, token):
    data = cineworld_ocapi_get(f"/ocapi/v1/showtimes/{sid}/seat-availability", token)
    summary = data.get("summary") or {}
    seats = data.get("seatAvailabilities") or []
    sold = sum(1 for s in seats if (s.get("status") or "").lower() == "sold")
    total = int(summary.get("totalCount") or len(seats))
    return {"sold": sold, "total": total}


def _retry_after_seconds(exc) -> Optional[float]:
    if not isinstance(exc, requests.exceptions.HTTPError) or exc.response is None:
        return None
    ra = exc.response.headers.get("Retry-After")
    if not ra:
        return None
    try:
        return float(ra)
    except ValueError:
        return None


def enrich_cineworld_three_phase(movies_data):
    global CW_GUEST_TOKEN

    tasks: List[Tuple[Dict[str, Any], str]] = []
    seen_sids: Set[str] = set()
    for info in movies_data:
        for sid in info["cineworld_sessions"]:
            if sid in seen_sids:
                continue
            seen_sids.add(sid)
            tasks.append((info, sid))
    if not tasks:
        print("  · no Cineworld sessions to enrich")
        return
    print(f"  ▸ Cineworld enrichment: {len(tasks)} session(s)")

    def apply_result(info, sid, stats):
        entry = info["cineworld_sessions"][sid]
        entry["seats"] = stats
        entry["cinema_ocapi"] = entry.get("cinema", "")
        entry["time_ocapi"] = entry.get("time_24h", "")
        entry["formats_ocapi"] = entry.get("formats", [])

    def is_429(exc):
        return (isinstance(exc, requests.exceptions.HTTPError)
                and exc.response is not None
                and exc.response.status_code == 429)

    def status_code(exc):
        if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None:
            return exc.response.status_code
        return None

    phase1_failed: List[Tuple[Dict[str, Any], str]] = []
    phase2_failed: List[Tuple[Dict[str, Any], str]] = []
    phase3_failed: List[Tuple[Dict[str, Any], str]] = []
    loaded = 0

    # ── PHASE 1 ────────────────────────────────────────────────────
    workers_p1 = min(CW_ENRICH_WORKERS, 6)
    _update_watchdog(label="cw-phase1", done=0, total=len(tasks))
    hit_429_p1 = False

    with ThreadPoolExecutor(max_workers=workers_p1) as pool:
        futures = {pool.submit(fetch_cineworld_seat_stats_direct, sid, CW_GUEST_TOKEN): (info, sid)
                   for info, sid in tasks}
        done = 0
        for fut in as_completed(futures):
            info, sid = futures[fut]
            done += 1
            _update_watchdog(done=done)
            try:
                stats = fut.result()
                apply_result(info, sid, stats)
                loaded += 1
            except requests.exceptions.HTTPError as exc:
                if is_429(exc):
                    hit_429_p1 = True
                phase1_failed.append((info, sid))
            except Exception:
                phase1_failed.append((info, sid))

    print(f"  [phase 1] {loaded}/{len(tasks)} OK · {len(phase1_failed)} failed")
    if not phase1_failed:
        print(f"  ✓ All {loaded} sessions enriched")
        return

    if hit_429_p1:
        wait = max(5.0, CW_COOLDOWN_SECONDS)
        print(f"  ⏸ 429 in phase 1 — cooling {wait:.0f}s before slow retry")
        time.sleep(wait)

    # ── PHASE 2 ────────────────────────────────────────────────────
    print(f"  [phase 2] slow retry: {len(phase1_failed)} show(s), "
          f"circuit-breaker after {CW_429_STREAK_LIMIT} consecutive 429s")
    _update_watchdog(label="cw-phase2", done=0, total=len(phase1_failed))

    consecutive_429 = 0
    for idx, (info, sid) in enumerate(phase1_failed):
        _update_watchdog(done=idx + 1)
        success = False

        for attempt in range(1, CW_SLOW_MAX_ATTEMPTS + 1):
            try:
                stats = fetch_cineworld_seat_stats_direct(sid, CW_GUEST_TOKEN)
                apply_result(info, sid, stats)
                loaded += 1
                success = True
                consecutive_429 = 0
                break
            except requests.exceptions.HTTPError as exc:
                code = status_code(exc)
                if code == 429:
                    consecutive_429 += 1
                    if consecutive_429 >= CW_429_STREAK_LIMIT:
                        print(f"  ⏸ {consecutive_429} consecutive 429s → "
                              f"long cooldown {CW_LONG_COOLDOWN:.0f}s")
                        time.sleep(CW_LONG_COOLDOWN)
                        consecutive_429 = 0
                        try:
                            stats = fetch_cineworld_seat_stats_direct(sid, CW_GUEST_TOKEN)
                            apply_result(info, sid, stats)
                            loaded += 1
                            success = True
                            break
                        except Exception:
                            break
                    wait = _retry_after_seconds(exc) or min(
                        CW_MAX_BACKOFF, 2.0 * (2 ** (attempt - 1))
                    )
                    if wait > 0.1:
                        time.sleep(wait)
                    continue
                if code in (500, 502, 503, 504) and attempt < CW_SLOW_MAX_ATTEMPTS:
                    time.sleep(2.0)
                    continue
                break
            except Exception:
                if attempt < CW_SLOW_MAX_ATTEMPTS:
                    time.sleep(2.0)
                    continue
                break

        if not success:
            phase2_failed.append((info, sid))
        if idx < len(phase1_failed) - 1:
            time.sleep(CW_SLOW_GAP_SECONDS)

    recovered_p2 = len(phase1_failed) - len(phase2_failed)
    print(f"  [phase 2] {recovered_p2} recovered · {len(phase2_failed)} still failing")
    if not phase2_failed:
        print(f"  ✓ Enrichment complete: {loaded}/{len(tasks)} sessions")
        return

    # ── PHASE 3 ────────────────────────────────────────────────────
    print(f"  [phase 3] final retry: {len(phase2_failed)} show(s)")
    _update_watchdog(label="cw-phase3", done=0, total=len(phase2_failed))
    for idx, (info, sid) in enumerate(phase2_failed):
        _update_watchdog(done=idx + 1)
        try:
            stats = fetch_cineworld_seat_stats_direct(sid, CW_GUEST_TOKEN)
            apply_result(info, sid, stats)
            loaded += 1
        except requests.exceptions.HTTPError as exc:
            if status_code(exc) == 429:
                wait = _retry_after_seconds(exc) or CW_LONG_COOLDOWN
                print(f"  ⏸ {sid} 429 in final retry — cooling {wait:.0f}s")
                time.sleep(wait)
                try:
                    stats = fetch_cineworld_seat_stats_direct(sid, CW_GUEST_TOKEN)
                    apply_result(info, sid, stats)
                    loaded += 1
                except Exception:
                    phase3_failed.append((info, sid))
            else:
                phase3_failed.append((info, sid))
        except Exception:
            phase3_failed.append((info, sid))

        if idx < len(phase2_failed) - 1:
            time.sleep(CW_SLOW_GAP_SECONDS)

    recovered_p3 = len(phase2_failed) - len(phase3_failed)
    print(f"  [phase 3] {recovered_p3} recovered · "
          f"{len(phase3_failed)} permanently failed")
    if phase3_failed:
        ids = [sid for _, sid in phase3_failed[:8]]
        suffix = " …" if len(phase3_failed) > 8 else ""
        print(f"  Failed IDs: {', '.join(ids)}{suffix}")
    print(f"  ✓ Final: {loaded}/{len(tasks)} sessions enriched")


# ─── Vue enrichment ────────────────────────────────────────────────────
def vue_api_get(path):
    r = VUE_SESSION.get(f"{VUE_API}{path}", headers=VUE_HEADERS, timeout=20)
    r.raise_for_status()
    return r.json()


def parse_seat_totals(seats):
    total = sold = 0
    for row in seats.get("seatRows", []) or []:
        for col in row.get("columns", []) or []:
            if not col or not isinstance(col.get("seatStatus"), int):
                continue
            if col["seatStatus"] == 3:
                continue
            total += 1
            if col["seatStatus"] == 1:
                sold += 1
    return total, sold


def enrich_vue_parallel(movies_data):
    print(f"  ▸ Fetching Vue prices per (cinema, film) pair …")
    price_map_global: Dict[str, Any] = {}
    pairs: Set[Tuple[str, str]] = set()
    for info in movies_data:
        for v in info["vue_sessions"].values():
            pairs.add((v["cinema_id"], v["film_id"]))

    def fetch_prices(pair):
        cid, fid = pair
        try:
            data = vue_api_get(
                f"/showings/cinemas/{cid}/films?filmId={fid}&includesSession=true"
            )
            for film in data.get("result", []):
                for group in film.get("showingGroups", []):
                    if (group.get("date") or "")[:10] != TARGET_DATE:
                        continue
                    for s in group.get("sessions", []):
                        price_map_global[str(s["sessionId"])] = s.get("formattedPrice")
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=VUE_ENRICH_WORKERS) as pool:
        list(pool.map(fetch_prices, pairs))

    tasks = [(info, sid) for info in movies_data for sid in info["vue_sessions"]]
    print(f"  ▸ Enriching {len(tasks)} Vue session(s) …")
    done = failed = 0
    _update_watchdog(label="vue-enrich", done=0, total=len(tasks))

    def do_one(info, sid):
        v = info["vue_sessions"][sid]
        data = vue_api_get(f"/booking/Session/{v['cinema_id']}/{sid}/seats")
        total, sold = parse_seat_totals(data.get("result", {}))
        v["seats"] = {"sold": sold, "total": total}
        v["price"] = safe_price(price_map_global.get(sid))

    with ThreadPoolExecutor(max_workers=VUE_ENRICH_WORKERS) as pool:
        futures = {pool.submit(do_one, info, sid): (info, sid)
                   for info, sid in tasks}
        for fut in as_completed(futures):
            done += 1
            _update_watchdog(done=done)
            try:
                fut.result()
            except Exception as exc:
                failed += 1
                if failed <= 5:
                    print(f"  ✗ Vue {futures[fut][1]}: {exc}")


# ══ SHOWCASE enrichment (Peach seatpreview) ═════════════════════════════
def _showcase_post(path: str, uuid: str) -> requests.Response:
    """Single POST to tickets.showcasecinemas.co.uk. No auth, no cookies."""
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-GB,en;q=0.9",
        "Content-Type": "application/json",
        "Origin": SHOWCASE_TICKETS_BASE,
        "Referer": f"{SHOWCASE_TICKETS_BASE}/launch/ticketing/{uuid}",
        "User-Agent": USER_AGENT,
    }
    return requests.post(
        f"{SHOWCASE_TICKETS_BASE}{path}",
        json={
            "circuitId": SHOWCASE_VISTA_CIRCUIT_ID,
            "boxofficeCircuitId": SHOWCASE_BOXOFFICE_CIRCUIT_ID,
            "selectedLanguageCulture": "en-GB",
        },
        headers=headers,
        timeout=18,
    )


def parse_showcase_seat_totals(data: Dict[str, Any]) -> Dict[str, int]:
    """Parse a Peach seatpreview payload into {sold, total, available, ...}.

    Showcase's Peach backend collapses Sold + permanent house/broken seats
    under `isUnavailable=True`/`status=1`. We follow the same code mapping
    used by the standalone extractor so counts stay consistent.
    """
    rows = (
        (data.get("selectSeatsModel") or {})
        .get("seatsLayoutModel", {})
        .get("rows")
        or []
    )
    total = available = sold = house = broken = reserved = 0
    for raw_row in rows:
        for s in raw_row.get("seats") or []:
            if not s or not s.get("isASeat"):
                continue
            code = int(s.get("status") or 0)
            is_unavail = bool(s.get("isUnavailable"))
            total += 1
            if code == 0 and not is_unavail:
                available += 1
            elif code == 2:
                house += 1
            elif code == 4:
                broken += 1
            elif code in (3, 5):
                reserved += 1
            else:
                sold += 1
    return {
        "sold": sold,
        "total": total,
        "available": available,
        "house": house,
        "broken": broken,
        "reserved": reserved,
    }


def fetch_showcase_seat_stats(uuid: str) -> Dict[str, int]:
    """Fetch a single Showcase session's live seat availability."""
    r = _showcase_post(f"/api/launch/seatpreview/{uuid}", uuid)
    r.raise_for_status()
    data = r.json() if r.text.lstrip().startswith("{") else {}
    return parse_showcase_seat_totals(data)


def _fetch_showcase_with_retry(uuid: str) -> Dict[str, int]:
    for attempt in range(SHOWCASE_MAX_RETRIES + 1):
        try:
            return fetch_showcase_seat_stats(uuid)
        except requests.exceptions.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else None
            if code in (429, 500, 502, 503, 504) and attempt < SHOWCASE_MAX_RETRIES:
                wait = (SHOWCASE_COOLDOWN_SECONDS if code == 429
                        else min(SHOWCASE_COOLDOWN_SECONDS, 3.0 * (attempt + 1)))
                print(f"  [showcase retry] HTTP {code} {uuid[:8]}… cooling {wait:.0f}s")
                time.sleep(wait)
                continue
            raise
    raise RuntimeError(f"Showcase max retries for {uuid}")


def enrich_showcase_parallel(movies_data):
    tasks: List[Tuple[Dict[str, Any], str]] = []
    seen: Set[str] = set()
    for info in movies_data:
        for sid in info.get("showcase_sessions", {}):
            if sid in seen:
                continue
            seen.add(sid)
            tasks.append((info, sid))
    if not tasks:
        print("  · no Showcase sessions to enrich")
        return

    print(f"  ▸ Showcase enrichment: {len(tasks)} session(s)")
    done = failed = 0
    _update_watchdog(label="showcase-enrich", done=0, total=len(tasks))

    def do_one(info, sid):
        stats = _fetch_showcase_with_retry(sid)
        entry = info["showcase_sessions"][sid]
        entry["seats"] = stats
        entry["cinema_sc"] = entry.get("cinema", "")
        entry["time_sc"] = entry.get("time_24h", "")
        entry["formats_sc"] = entry.get("formats", [])

    with ThreadPoolExecutor(max_workers=SHOWCASE_ENRICH_WORKERS) as pool:
        futures = {pool.submit(do_one, info, sid): (info, sid)
                   for info, sid in tasks}
        for fut in as_completed(futures):
            done += 1
            _update_watchdog(done=done)
            try:
                fut.result()
            except Exception as exc:
                failed += 1
                if failed <= 5:
                    print(f"  ✗ Showcase {futures[fut][1][:8]}…: {exc}")

    print(f"  ✓ Showcase: {done - failed}/{done} session(s) enriched")



# ══ ODEON UK (Vista OCAPI v1 + Patchright Turnstile JWT + Proxy Pool) ════
_ODEON_SESSION = requests.Session()
_ODEON_SESSION.headers.update({"User-Agent": USER_AGENT})

def _odeon_log(level: str, category: str, msg: str) -> None:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] [{level.upper():5s}] [{category:8s}] {msg}", flush=True)

INDIAN_LANGUAGES = {
    "hindi",
    "tamil",
    "tamili",
    "telugu",
    "malayalam",
    "malajalam",
    "punjabi",
    "panjabi",
    "pandžabi",
    "pundžabi",
    "kannada",
    "bengali",
    "marathi",
    "gujarati",
    "urdu",
    "bhojpuri",
    "odia",
    "assamese",
    "hi",
    "ta",
    "te",
    "ml",
    "pa",
    "kn",
}

KNOWN_INDIAN_TITLES = [
    "eetha",
    "dhurandhar",
    "drishyam",
    "maatrubhumi",
    "manmadhan",
    "ramayana: rise of a legend",
    "awarapan",
    "parasakthi",
    "bhoot bhangla",
    "border 2",
    "mirzapur",
    "hanuman ansh",
    "operation mole",
    "cocktail 2",
    "welcome to the jungle",
    "bethlehem kudumba unit",
    "o romeo",
    "toxic",
    "carry on jatta",
    "dhamaal 4",
    "raja shivaji",
    "aadu 3",
    "rab da radio",
    "jailer 2",
    "jana nayagan",
    "chhaava",
    "coolie",
    "saiyaara",
    "kantara",
    "empuraan",
    "sitaare zameen par",
    "thudarum",
    "housefull 5",
    "sikandar",
    "thug life",
    "good bad ugly",
    "vidaamuyarchi",
    "game changer",
    "mardaani 3",
    "peddi",
    "sardar 2",
    "udta teer",
    "athiradi",
    "pallichattambi",
    "mr bhaarath",
    "kabhi khushi kabhie gham",
    "makkal kaavalan",
    "idupu kayitham",
    "gursheed mohamad singh",
    "tamilfilm",
    "bollywood",
]


def is_indian_movie(
    title: str = "",
    original_title: str = "",
    nationalities: Optional[list[str]] = None,
    languages: Optional[list[str]] = None,
) -> bool:
    nats = [n.lower().strip() for n in (nationalities or [])]
    langs = [l.lower().strip() for l in (languages or [])]
    combo = f"{title or ''} {original_title or ''}".lower()
    if any(n in ("india", "in") for n in nats):
        return True
    if any(l in INDIAN_LANGUAGES for l in langs):
        return True
    if any(kw in combo for kw in KNOWN_INDIAN_TITLES):
        return True
    return False


# ---------------------------------------------------------------------------
# PROXY TRANSPORT & LOCAL BROWSER CONNECT FORWARDER
# ---------------------------------------------------------------------------


def _normalize_proxy_url_for_cffi(proxy_url: str) -> str:
    if proxy_url.startswith("socks5://"):
        return "socks5h://" + proxy_url[len("socks5://") :]
    if proxy_url.startswith("socks4://"):
        return "socks4a://" + proxy_url[len("socks4://") :]
    return proxy_url


def _cffi_request_via_proxy(
    url: str,
    proxy_url: str,
    headers: Optional[dict[str, str]] = None,
    timeout: int = 8,
) -> Any:
    norm_px = _normalize_proxy_url_for_cffi(proxy_url)
    proxies = {"http": norm_px, "https": norm_px}
    sess_kwargs: dict[str, Any] = {"impersonate": "chrome"}
    use_curl_opts_kw = bool(_CFFI_PROXY_CURL_OPTIONS)
    if use_curl_opts_kw:
        sess_kwargs["curl_options"] = dict(_CFFI_PROXY_CURL_OPTIONS)
    try:
        sess_ctx = cffi_requests.Session(**sess_kwargs)
    except TypeError:
        use_curl_opts_kw = False
        sess_ctx = cffi_requests.Session(impersonate="chrome")
    with sess_ctx as s:
        if _CFFI_PROXY_CURL_OPTIONS and not use_curl_opts_kw and getattr(s, "curl", None) is not None:
            for opt_k, opt_v in _CFFI_PROXY_CURL_OPTIONS.items():
                try:
                    s.curl.setopt(opt_k, opt_v)
                except Exception:
                    pass
        return s.get(
            url,
            proxies=proxies,
            headers=headers,
            verify=False,
            timeout=timeout,
        )


def _http_via_proxy(
    url: str,
    proxy_url: str,
    headers: Optional[dict[str, str]] = None,
    timeout: int = 8,
) -> tuple[int, str, str]:
    if cffi_requests is not None:
        r = _cffi_request_via_proxy(url, proxy_url, headers=headers, timeout=timeout)
        return r.status_code, str(r.url), r.text
    proxies = {"http": proxy_url, "https": proxy_url}
    r = _ODEON_SESSION.get(url, proxies=proxies, headers=headers, verify=False, timeout=timeout)
    return r.status_code, str(r.url), r.text


def _http_via_proxy_ex(
    url: str,
    proxy_url: str,
    headers: Optional[dict[str, str]] = None,
    timeout: int = 8,
) -> tuple[int, str, str, Optional[int]]:
    if cffi_requests is not None:
        r = _cffi_request_via_proxy(url, proxy_url, headers=headers, timeout=timeout)
    else:
        proxies = {"http": proxy_url, "https": proxy_url}
        r = _ODEON_SESSION.get(url, proxies=proxies, headers=headers, verify=False, timeout=timeout)
    raw_ra = r.headers.get("retry-after") if getattr(r, "headers", None) else None
    ra_sec = int(raw_ra.strip()) if (raw_ra and raw_ra.strip().isdigit()) else None
    return r.status_code, str(r.url), r.text, ra_sec


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _start_connect_forwarder(proxy_url: str) -> tuple[_ThreadedHTTPServer, int, dict[str, int]]:
    u = urllib.parse.urlparse(proxy_url)
    proto = (u.scheme or "http").lower()
    up_host = u.hostname or ""
    up_port = u.port or (443 if proto == "https" else 1080 if proto.startswith("socks") else 80)
    use_tls = proto == "https"
    is_ip_literal = bool(re.match(r"^\d+\.\d+\.\d+\.\d+$", up_host))
    stats: dict[str, int] = {"ok": 0, "err": 0}
    stats_lock = threading.Lock()

    def _recv_exact(sock_obj: socket.socket, n: int) -> bytes:
        out = b""
        while len(out) < n:
            chunk = sock_obj.recv(n - len(out))
            if not chunk:
                raise EOFError("unexpected EOF")
            out += chunk
        return out

    def _relay_loop(client_sock: socket.socket, up_sock: socket.socket) -> None:
        is_tls = isinstance(up_sock, ssl.SSLSocket)
        conns = [client_sock, up_sock]
        last_io = time.monotonic()
        while True:
            if is_tls:
                while up_sock.pending() > 0:
                    data = up_sock.recv(65536)
                    if not data:
                        return
                    client_sock.sendall(data)
                    last_io = time.monotonic()
            rlist, _, _ = select.select(conns, [], [], 0.1 if is_tls else 20.0)
            if not rlist:
                if time.monotonic() - last_io > 25.0:
                    return
                continue
            for s in rlist:
                other = up_sock if s is client_sock else client_sock
                data = s.recv(65536)
                if not data:
                    return
                other.sendall(data)
                last_io = time.monotonic()
                if s is up_sock and is_tls:
                    while up_sock.pending() > 0:
                        more = up_sock.recv(65536)
                        if not more:
                            return
                        client_sock.sendall(more)

    class ConnectHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_CONNECT(self) -> None:
            target = self.path
            raw_h, _, raw_p = target.rpartition(":")
            host_only = (raw_h or target).strip("[]").lower()
            try:
                port_num = int(raw_p) if raw_p.isdigit() else 443
            except Exception:
                port_num = 443
            if re.search(
                r"gvt1\.com|googleapis\.com|gstatic\.com|googletagmanager|google-analytics|facebook|doubleclick|cookielaw|onetrust|sentry",
                host_only,
            ):
                self.send_error(403)
                return
            up_sock: Optional[socket.socket] = None
            try:
                raw_sock = socket.create_connection((up_host, up_port), timeout=12)
                raw_sock.settimeout(20)
                rest = b""
                if proto == "socks5":
                    up_sock = raw_sock
                    up_sock.sendall(b"\x05\x01\x00")
                    ver_rep = _recv_exact(up_sock, 2)
                    if ver_rep[0] != 5 or ver_rep[1] == 0xFF:
                        raise RuntimeError("SOCKS5 auth rejected")
                    host_b = host_only.encode("utf-8")
                    req = bytes([5, 1, 0, 3, len(host_b)]) + host_b + port_num.to_bytes(2, "big")
                    up_sock.sendall(req)
                    hdr4 = _recv_exact(up_sock, 4)
                    if hdr4[1] != 0:
                        raise RuntimeError("SOCKS5 connect failed")
                    atyp = hdr4[3]
                    if atyp == 1:
                        _recv_exact(up_sock, 6)
                    elif atyp == 4:
                        _recv_exact(up_sock, 18)
                    elif atyp == 3:
                        dlen = _recv_exact(up_sock, 1)[0]
                        _recv_exact(up_sock, dlen + 2)
                    else:
                        raise RuntimeError("SOCKS5 bad atyp")
                elif proto == "socks4":
                    up_sock = raw_sock
                    if re.match(r"^\d+\.\d+\.\d+\.\d+$", host_only):
                        ip_bytes = bytes(int(x) for x in host_only.split("."))
                        up_sock.sendall(bytes([4, 1]) + port_num.to_bytes(2, "big") + ip_bytes + b"\x00")
                    else:
                        up_sock.sendall(
                            bytes([4, 1]) + port_num.to_bytes(2, "big") + b"\x00\x00\x00\x01\x00" + host_only.encode("utf-8") + b"\x00"
                        )
                    rep8 = _recv_exact(up_sock, 8)
                    if rep8[1] != 0x5A:
                        raise RuntimeError("SOCKS4 connect rejected")
                else:
                    if use_tls:
                        ctx = ssl.create_default_context()
                        ctx.check_hostname = False
                        ctx.verify_mode = ssl.CERT_NONE
                        up_sock = ctx.wrap_socket(
                            raw_sock,
                            server_hostname=None if is_ip_literal else up_host,
                        )
                    else:
                        up_sock = raw_sock
                    up_sock.sendall(f"CONNECT {host_only}:{port_num} HTTP/1.1\r\nHost: {host_only}:{port_num}\r\n\r\n".encode("latin1"))
                    buf = b""
                    while b"\r\n\r\n" not in buf:
                        chunk = up_sock.recv(4096)
                        if not chunk:
                            raise RuntimeError("upstream EOF on CONNECT")
                        buf += chunk
                    hdr, rest = buf.split(b"\r\n\r\n", 1)
                    first_line = hdr.decode("latin1", errors="ignore").split("\r\n", 1)[0]
                    if "200" not in first_line:
                        raise RuntimeError(f"upstream CONNECT rejected: {first_line[:60]}")

                with stats_lock:
                    stats["ok"] += 1
                self.connection.settimeout(20)
                self.connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    self.connection.sendall(rest)
                try:
                    _relay_loop(self.connection, up_sock)
                except Exception:
                    pass
                return
            except Exception:
                with stats_lock:
                    stats["err"] += 1
                try:
                    self.send_error(502)
                except Exception:
                    pass
            finally:
                if up_sock is not None:
                    try:
                        up_sock.close()
                    except Exception:
                        pass

    srv = _ThreadedHTTPServer(("127.0.0.1", 0), ConnectHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, stats


# ---------------------------------------------------------------------------
# ODEON UK VISTA OCAPI v1 + PATCHRIGHT TURNSTILE + GB/IE PROXY POOL + RETRY
# ---------------------------------------------------------------------------

ODEON_UK_OCAPI_BASE = "https://vwc.odeon.co.uk/WSVistaWebClient/ocapi/v1"
ODEON_IE_OCAPI_BASE = "https://vwc.odeoncinemas.ie/WSVistaWebClient/ocapi/v1"
ODEON_OCAPI_HOSTS = (ODEON_UK_OCAPI_BASE, ODEON_IE_OCAPI_BASE)
ODEON_JWT_MIN_REMAINING_SEC = 3600  # Refresh/revoke when <= 60 min left
ODEON_UK_JWT_DISK_CACHE = Path(os.environ.get("ODEON_JWT_FILE", "").strip() or "data/jwttoken.json")
_ODEON_JWT_DIRTY = False
ODEON_UK_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36"
)
ODEON_IE_SITE_IDS = {"031", "033", "061", "071", "072", "073", "074", "075", "076", "077", "078"}
ODEON_IE_CITIES = {
    "coolock",
    "blanchardstown",
    "newbridge",
    "cavan",
    "limerick",
    "portlaoise",
    "naas",
    "waterford",
    "stillorgan",
    "dublin",
    "charlestown",
}

_ODEON_UK_JWT_LOCK = threading.Lock()
_ODEON_UK_SESSION_MEM: dict[str, Any] = {"token": None, "exp": 0.0, "proxy_url": None, "source": None}


def set_odeon_jwt_cache_path(path: Path) -> None:
    """Redirect ODEON jwttoken.json cache path (used by --jwt-file / ODEON_JWT_FILE)."""
    global ODEON_UK_JWT_DISK_CACHE
    ODEON_UK_JWT_DISK_CACHE = Path(path)


def _format_utc_iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _save_odeon_jwt_file(sess: dict[str, Any], source: str) -> None:
    """Persist jwttoken.json with expiry metadata."""
    global _ODEON_JWT_DIRTY
    tok = (sess.get("token") or "").strip()
    if not tok:
        return
    exp = float(sess.get("exp") or _decode_odeon_uk_jwt_exp(tok) or (time.time() + 10.5 * 3600))
    now_ts = time.time()
    payload = {
        "token": tok,
        "expires_at": int(exp),
        "expires_at_iso": _format_utc_iso(exp),
        "proxy_url": sess.get("proxy_url"),
        "source": source,
        "updated_at": _format_utc_iso(now_ts),
    }
    try:
        ODEON_UK_JWT_DISK_CACHE.parent.mkdir(parents=True, exist_ok=True)
        ODEON_UK_JWT_DISK_CACHE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        _ODEON_JWT_DIRTY = True
        rem_m = max(1, int((exp - now_ts) / 60))
        _odeon_log("info", "system", f"Saved jwttoken.json -> {ODEON_UK_JWT_DISK_CACHE} (~{rem_m}m valid, source={source})")
    except Exception as exc:
        _odeon_log("warn", "system", f"Could not write jwttoken.json ({ODEON_UK_JWT_DISK_CACHE}): {exc}")


def _revoke_odeon_jwt(reason: str) -> None:
    """Clear in-memory token so next lookup forces a fresh harvest."""
    _ODEON_UK_SESSION_MEM.update({"token": None, "exp": 0.0, "proxy_url": None, "source": None})
    _odeon_log("warn", "system", f"Revoking cached ODEON JWT ({reason}) — refreshing...")
_ODEON_UK_SITES_CACHE: dict[str, Any] = {"expires": 0.0, "uk_sites": []}
_ODEON_UK_GEN_PROXIES_CACHE: dict[str, Any] = {"expires": 0.0, "proxies": []}
_ODEON_UK_SEAT_PROXIES_CACHE: dict[str, Any] = {"expires": 0.0, "proxies": [], "empty_until": 0.0}
ODEON_UK_SEAT_PROXIES_DISK_CACHE = Path("/tmp/odeon_uk_seat_proxies_v2.json")
ODEON_UK_AVAIL_DISK_CACHE = Path("/tmp/odeon_uk_avail_cache.json")
ODEON_UK_CIDR_DISK_CACHE = Path("/tmp/odeon_uk_ie_cidrs.json")
ODEON_AVAIL_FRESH_SEC = 1200.0
ODEON_AVAIL_STALE_FALLBACK_SEC = 4 * 3600.0
_ODEON_UK_CIDR_RANGES: Optional[list[tuple[int, int]]] = None
_ODEON_UK_PROXY_COOLDOWN_UNTIL: dict[str, float] = {}
_ODEON_UK_KNOWN_SEAT_PROXIES: set[str] = set()
_ODEON_UK_AVAIL_CACHE: dict[str, tuple[float, float, dict[str, Any]]] = {}
_ODEON_UK_AVAIL_DISK_LOADED = False
_ODEON_UK_PRICE_CACHE: dict[str, tuple[float, Optional[float]]] = {}
_ODEON_UK_LAYOUT_CAP_CACHE: dict[str, tuple[float, Optional[int]]] = {}
ODEON_USE_CACHE = True


def clear_caches(target: str = "all") -> None:
    global _ODEON_UK_CIDR_RANGES, _ODEON_UK_AVAIL_DISK_LOADED
    if target in ("data", "all"):
        _ODEON_UK_AVAIL_CACHE.clear()
        _ODEON_UK_PRICE_CACHE.clear()
        _ODEON_UK_LAYOUT_CAP_CACHE.clear()
        _ODEON_UK_SITES_CACHE.update({"expires": 0.0, "uk_sites": []})
        _ODEON_UK_AVAIL_DISK_LOADED = True
        try:
            ODEON_UK_AVAIL_DISK_CACHE.unlink(missing_ok=True)
        except Exception:
            pass
    if target in ("proxies", "all"):
        _ODEON_UK_GEN_PROXIES_CACHE.update({"expires": 0.0, "proxies": []})
        _ODEON_UK_SEAT_PROXIES_CACHE.update({"expires": 0.0, "proxies": [], "empty_until": 0.0})
        _ODEON_UK_PROXY_COOLDOWN_UNTIL.clear()
        _ODEON_UK_KNOWN_SEAT_PROXIES.clear()
        _ODEON_UK_CIDR_RANGES = None
        _ODEON_UK_SESSION_MEM.update({"token": None, "exp": 0.0, "proxy_url": None})
        for p in (
            ODEON_UK_SEAT_PROXIES_DISK_CACHE,
            Path("/tmp/odeon_uk_seat_proxies.json"),
            ODEON_UK_CIDR_DISK_CACHE,
            Path("/tmp/odeon_uk_ocapi_jwt.json"),
        ):
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass
    _odeon_log("info", "cache", f"Cleared {target} caches")

_ODEON_ROTATING_PROFILES: tuple[dict[str, str], ...] = (
    {
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
        "sec_ch_ua": '"Not(A:Brand";v="99", "Google Chrome";v="133", "Chromium";v="133"',
        "sec_ch_platform": '"Windows"',
    },
    {
        "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36",
        "sec_ch_ua": '"Not A(Brand";v="8", "Chromium";v="132", "Google Chrome";v="132"',
        "sec_ch_platform": '"macOS"',
    },
    {
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36 Edg/132.0.0.0",
        "sec_ch_ua": '"Not A(Brand";v="8", "Chromium";v="132", "Microsoft Edge";v="132"',
        "sec_ch_platform": '"Windows"',
    },
    {
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:135.0) Gecko/20100101 Firefox/135.0",
    },
    {
        "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14.7; rv:134.0) Gecko/20100101 Firefox/134.0",
    },
    {
        "ua": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "sec_ch_ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "sec_ch_platform": '"Linux"',
    },
)
_ODEON_HEADER_SEQ = 0
_ODEON_SEAT_RUN_SEQ = 0


def _is_odeon_ie_site(s: dict[str, Any]) -> bool:
    if s.get("id") in ODEON_IE_SITE_IDS:
        return True
    c_det = s.get("contactDetails") or {}
    city_val = (
        ((c_det.get("address") or {}).get("city"))
        or (((c_det.get("addressV2") or {}).get("line3") or {}).get("text"))
        or ""
    ).lower().strip()
    return city_val in ODEON_IE_CITIES


def _odeon_origin_for_host(host_base: str) -> tuple[str, str]:
    if "odeoncinemas.ie" in host_base:
        return "https://www.odeoncinemas.ie", "https://www.odeoncinemas.ie/"
    return "https://www.odeon.co.uk", "https://www.odeon.co.uk/"


def _odeon_rotating_headers(
    host_base: str, token: Optional[str] = None, seed: Optional[int] = None
) -> dict[str, str]:
    global _ODEON_HEADER_SEQ
    if seed is None:
        _ODEON_HEADER_SEQ = (_ODEON_HEADER_SEQ + 1) % len(_ODEON_ROTATING_PROFILES)
        idx = _ODEON_HEADER_SEQ
    else:
        idx = seed % len(_ODEON_ROTATING_PROFILES)
    prof = _ODEON_ROTATING_PROFILES[idx]
    origin, referer = _odeon_origin_for_host(host_base)
    accept_lang = "en-IE,en-GB;q=0.9,en;q=0.8" if "odeoncinemas.ie" in host_base else "en-GB,en;q=0.9,en-US;q=0.8"
    hdrs: dict[str, str] = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": accept_lang,
        "User-Agent": prof["ua"],
        "Origin": origin,
        "Referer": referer,
        "Sec-Fetch-Site": "same-site",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Connection": "close",
    }
    if "sec_ch_ua" in prof:
        hdrs["sec-ch-ua"] = prof["sec_ch_ua"]
        hdrs["sec-ch-ua-mobile"] = "?0"
        hdrs["sec-ch-ua-platform"] = prof.get("sec_ch_platform", '"Windows"')
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    return hdrs


def _odeon_seat_avail_url(host_base: str, showtime_id: str, seed: int = 0) -> str:
    enc_id = urllib.parse.quote(showtime_id)
    root = re.sub(r"/WSVistaWebClient/ocapi/v1/?$", "", host_base, flags=re.I)
    idx = abs(seed) % 5
    if idx == 0:
        return f"{root}/WSVistaWebClient/ocapi/v1/Showtimes/{enc_id}/Seat-Availability"
    if idx == 1:
        return f"{root}/WSVistaWebClient/OCAPI/v1/Showtimes/{enc_id}/Seat-Availability"
    if idx == 2:
        return f"{root}/WSVistaWebClient/ocapi/v1/Showtimes/{enc_id}/seat-Availability"
    if idx == 3:
        return f"{root}/WSVistaWebClient/ocapi/v1/ShowTimes/{enc_id}/Seat-availability"
    return f"{root}/wsvistawebclient/ocapi/v1/Showtimes/{enc_id}/Seat-Availability"


def _extract_odeon_proxy_ip(px: str) -> str:
    m = re.search(r"@?(\d+\.\d+\.\d+\.\d+):\d+", px or "")
    return m.group(1) if m else (px or "")


def _odeon_cooldown_key(host_base: str, px: str) -> str:
    return f"{host_base}|{_extract_odeon_proxy_ip(px)}"


def _is_odeon_uk_proxy_cooled(px: str, host_base: str = ODEON_UK_OCAPI_BASE) -> bool:
    now_s = time.time()
    by_ip = _ODEON_UK_PROXY_COOLDOWN_UNTIL.get(_odeon_cooldown_key(host_base, px), 0.0)
    by_raw = _ODEON_UK_PROXY_COOLDOWN_UNTIL.get(f"{host_base}|{px}", 0.0)
    return now_s < by_ip or now_s < by_raw


def _has_any_uncooled_odeon_host(px: str) -> bool:
    return any(not _is_odeon_uk_proxy_cooled(px, h) for h in ODEON_OCAPI_HOSTS)


def _cool_odeon_uk_proxy(
    px: str, seconds: int, host_base: str = ODEON_UK_OCAPI_BASE, scope: str = "ip"
) -> None:
    capped_sec = min(3600, max(15, seconds))
    nxt = time.time() + capped_sec
    key = f"{host_base}|{px}" if scope == "url" else _odeon_cooldown_key(host_base, px)
    if nxt > _ODEON_UK_PROXY_COOLDOWN_UNTIL.get(key, 0.0):
        _ODEON_UK_PROXY_COOLDOWN_UNTIL[key] = nxt


def _load_odeon_uk_avail_disk() -> None:
    global _ODEON_UK_AVAIL_DISK_LOADED
    if _ODEON_UK_AVAIL_DISK_LOADED:
        return
    _ODEON_UK_AVAIL_DISK_LOADED = True
    try:
        if not ODEON_UK_AVAIL_DISK_CACHE.exists():
            return
        raw = json.loads(ODEON_UK_AVAIL_DISK_CACHE.read_text(encoding="utf-8"))
        cutoff_ms = (time.time() - ODEON_AVAIL_STALE_FALLBACK_SEC) * 1000.0
        for sid, entry in (raw or {}).items():
            if not isinstance(entry, dict):
                continue
            fetched_ms = float(entry.get("fetchedAt") or 0.0)
            payload = entry.get("payload")
            if fetched_ms > cutoff_ms and isinstance(payload, dict) and payload.get("seatAvailabilities"):
                fetched_s = fetched_ms / 1000.0
                _ODEON_UK_AVAIL_CACHE[sid] = (fetched_s + ODEON_AVAIL_FRESH_SEC, fetched_s, payload)
    except Exception:
        pass


def _write_odeon_uk_avail_disk() -> None:
    try:
        cutoff_s = time.time() - ODEON_AVAIL_STALE_FALLBACK_SEC
        items = sorted(
            [
                (sid, val)
                for sid, val in _ODEON_UK_AVAIL_CACHE.items()
                if val[1] > cutoff_s and (val[2].get("seatAvailabilities") or [])
            ],
            key=lambda kv: kv[1][1],
            reverse=True,
        )[:800]
        out = {sid: {"fetchedAt": int(val[1] * 1000), "payload": val[2]} for sid, val in items}
        ODEON_UK_AVAIL_DISK_CACHE.write_text(json.dumps(out), encoding="utf-8")
    except Exception:
        pass


def _read_odeon_uk_seat_proxy_disk() -> list[str]:
    try:
        if not ODEON_UK_SEAT_PROXIES_DISK_CACHE.exists():
            return []
        raw = json.loads(ODEON_UK_SEAT_PROXIES_DISK_CACHE.read_text(encoding="utf-8"))
        now_s = time.time()
        for key, until_val in (raw.get("cooldowns") or {}).items():
            until_sec = float(until_val) / 1000.0 if float(until_val) > 1e12 else float(until_val)
            if until_sec > now_s:
                if "|" in key:
                    hb, px_part = key.split("|", 1)
                    norm_key = _odeon_cooldown_key(hb, px_part)
                    if until_sec > _ODEON_UK_PROXY_COOLDOWN_UNTIL.get(norm_key, 0.0):
                        _ODEON_UK_PROXY_COOLDOWN_UNTIL[norm_key] = until_sec
                else:
                    _ODEON_UK_PROXY_COOLDOWN_UNTIL[_odeon_cooldown_key(ODEON_UK_OCAPI_BASE, key)] = until_sec
        found = [
            p
            for p in (raw.get("proxies") or [])
            if isinstance(p, str) and p.startswith(("http://", "https://", "socks5://", "socks4://"))
        ]
        _ODEON_UK_KNOWN_SEAT_PROXIES.update(found)
        return found
    except Exception:
        return []


def _write_odeon_uk_seat_proxy_disk(proxies: list[str]) -> None:
    try:
        now_ms = int(time.time() * 1000)
        cooldowns = {
            key: int(until * 1000)
            for key, until in _ODEON_UK_PROXY_COOLDOWN_UNTIL.items()
            if int(until * 1000) > now_ms
        }
        all_known = list(dict.fromkeys([*proxies, *sorted(_ODEON_UK_KNOWN_SEAT_PROXIES)]))[:150]
        ODEON_UK_SEAT_PROXIES_DISK_CACHE.write_text(
            json.dumps({"proxies": all_known, "cooldowns": cooldowns}), encoding="utf-8"
        )
    except Exception:
        pass


def _decode_odeon_uk_jwt_exp(token: str) -> Optional[float]:
    try:
        parts = token.strip().split(".")
        if len(parts) != 3:
            return None
        b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(b64).decode("utf-8"))
        exp = payload.get("exp")
        return float(exp) if exp else None
    except Exception:
        return None


def _resolve_patchright_chrome_path() -> Optional[str]:
    try:
        candidates = [
            Path("/ms-playwright"),
            Path.home() / ".cache" / "ms-playwright",
        ]
        env_pw = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
        if env_pw and env_pw != "0":
            candidates.insert(0, Path(env_pw))
        for ms_dir in candidates:
            if not ms_dir.exists():
                continue
            for entry in sorted(ms_dir.iterdir(), reverse=True):
                if entry.name.startswith("chromium") or "chrome" in entry.name:
                    for rel in ("chrome-linux64/chrome", "chrome-linux/chrome"):
                        cand = entry / rel
                        if cand.exists():
                            return str(cand)
    except Exception:
        pass
    return None


def _ensure_patchright_chrome_path() -> Optional[str]:
    existing = _resolve_patchright_chrome_path()
    if existing:
        return existing
    try:
        subprocess.run(
            [sys.executable, "-m", "patchright", "install", "chromium"],
            timeout=120,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass
    existing = _resolve_patchright_chrome_path()
    if existing:
        return existing
    fallback = "/ms-playwright/chrome-headless-shell-linux64/chrome-headless-shell"
    return fallback if os.path.exists(fallback) else None


_ODEON_BROWSER_UA_CACHE: Optional[str] = None


def _resolve_odeon_browser_ua(exec_path: Optional[str]) -> str:
    global _ODEON_BROWSER_UA_CACHE
    if _ODEON_BROWSER_UA_CACHE:
        return _ODEON_BROWSER_UA_CACHE
    if exec_path:
        try:
            out = subprocess.check_output([exec_path, "--version"], text=True, timeout=4, stderr=subprocess.DEVNULL).strip()
            m = re.search(r"(\d+)\.\d+\.\d+", out)
            if m:
                _ODEON_BROWSER_UA_CACHE = (
                    f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{m.group(1)}.0.0.0 Safari/537.36"
                )
                return _ODEON_BROWSER_UA_CACHE
        except Exception:
            pass
    return ODEON_UK_UA


def _is_valid_odeon_sites_probe(status: int, text: str) -> bool:
    if not text or "Attention Required" in text or "Just a moment" in text:
        return False
    if status == 200:
        return '"sites"' in text or '"correlationId"' in text
    if status == 401:
        return '"correlationId"' in text or "Vista" in text
    return False


def _is_byparr_alive(timeout: float = 2.5) -> bool:
    """Check if Byparr is listening WITHOUT calling /health (which launches a browser)."""
    base = _byparr_base_url()
    for path in ("/", "/docs"):
        try:
            r = requests.get(f"{base}{path}", timeout=timeout)
            if r.status_code < 500:
                return True
        except Exception:
            continue
    return False


def _extract_valid_odeon_jwt_from_text(text: str) -> Optional[str]:
    if not text:
        return None
    for tok in re.findall(r"eyJ[A-Za-z0-9_-]{30,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}", text):
        exp = _decode_odeon_uk_jwt_exp(tok)
        if exp and (exp - time.time()) > 1800:
            return tok
    return None


def _extract_valid_odeon_jwt_from_cookies(cookies: list[dict[str, Any]]) -> Optional[str]:
    for c in cookies or []:
        raw_val = str(c.get("value") or "")
        if not raw_val:
            continue
        for cand in (raw_val, urllib.parse.unquote(raw_val)):
            tok = _extract_valid_odeon_jwt_from_text(cand)
            if tok:
                return tok
    return None


def _harvest_odeon_uk_jwt_with_byparr(
    proxy_url: Optional[str],
    target_origin: str = "https://www.odeon.co.uk",
    max_timeout_ms: int = 45000,
) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """Use Byparr (Camoufox) to clear Cloudflare 'Just a moment...' and extract ODEON JWT or cf_clearance cookies."""
    route_label = proxy_url or "direct"
    endpoint = BYPARR_URL or "http://localhost:8191/v1"
    urls_to_try = [f"{target_origin}/", f"{target_origin}/cinemas/"]
    solved_seed: Optional[dict[str, Any]] = None
    headers = _byparr_proxy_headers(proxy_url) if proxy_url else None

    for url in urls_to_try:
        payload: dict[str, Any] = {
            "cmd": "request.get",
            "url": url,
            "maxTimeout": max_timeout_ms,
            "returnOnlyCookies": False,
        }
        try:
            r = requests.post(endpoint, json=payload, headers=headers, timeout=(max_timeout_ms / 1000.0) + 15)
            data = r.json() if r.text else {}
            if data.get("status") != "ok":
                msg = str(data.get("message") or f"HTTP {r.status_code}")[:140]
                _odeon_log("warn", "system", f"Byparr ODEON route failed ({route_label} on {url}): {msg}")
                return None, solved_seed
            sol = data.get("solution") or {}
            html = str(sol.get("response") or "")
            cookies = list(sol.get("cookies") or [])
            ua = str(sol.get("userAgent") or "").strip() or None

            tok = _extract_valid_odeon_jwt_from_text(html) or _extract_valid_odeon_jwt_from_cookies(cookies)
            if tok:
                return tok, solved_seed

            if "Attention Required" in html:
                _odeon_log("warn", "system", f"Byparr blocked by Cloudflare ({route_label} on {target_origin})")
                return None, None

            cleared = ("Just a moment" not in html) and ("cf-challenge" not in html.lower()) and len(html) > 15000
            has_cf_clearance = any(str(c.get("name") or "") == "cf_clearance" for c in cookies)
            if cleared or has_cf_clearance:
                solved_seed = {
                    "cookies": cookies,
                    "user_agent": ua,
                    "origin": target_origin,
                }
                _odeon_log(
                    "info",
                    "system",
                    f"Byparr cleared Cloudflare ({route_label} on {url}, len={len(html)}, cf_clearance={has_cf_clearance}); checking for JWT...",
                )
            else:
                _odeon_log(
                    "warn",
                    "system",
                    f"Byparr stayed on challenge ({route_label} on {url}, len={len(html)})",
                )
                return None, solved_seed
        except Exception as exc:
            _odeon_log("warn", "system", f"Byparr ODEON error ({route_label} on {url}): {type(exc).__name__}: {str(exc)[:140]}")
            return None, solved_seed

    return None, solved_seed


def _harvest_odeon_uk_jwt_with_browser(
    proxy_url: Optional[str],
    target_origin: str = "https://www.odeon.co.uk",
    seed_cookies: Optional[list[dict[str, Any]]] = None,
    seed_user_agent: Optional[str] = None,
) -> Optional[str]:
    sync_pw = None
    try:
        from patchright.sync_api import sync_playwright as _patchright_sync  # type: ignore

        sync_pw = _patchright_sync
    except ImportError:
        try:
            from playwright.sync_api import sync_playwright as _pw_sync  # type: ignore

            sync_pw = _pw_sync
        except ImportError:
            _odeon_log("error", "system", "Neither patchright nor playwright is installed for Turnstile JWT harvest")
            return None

    srv: Optional[_ThreadedHTTPServer] = None
    fwd_stats: dict[str, int] = {"ok": 0, "err": 0}
    proxy_cfg = None
    if proxy_url:
        try:
            srv, lport, fwd_stats = _start_connect_forwarder(proxy_url)
            proxy_cfg = {"server": f"http://127.0.0.1:{lport}"}
        except Exception:
            srv = None
            proxy_cfg = None

    prof_dir = f"/tmp/odeon_uk_py_prof_{int(time.time() * 1000)}_{os.getpid()}_{threading.get_ident()}"
    os.makedirs(prof_dir, exist_ok=True)
    exec_path = _ensure_patchright_chrome_path()
    has_display = bool(os.environ.get("DISPLAY", "").strip())
    is_ie_target = "odeoncinemas.ie" in target_origin
    captured: dict[str, Optional[str]] = {"token": None}

    def consider_tok(cand: Optional[str]) -> None:
        if not cand or captured["token"]:
            return
        clean = re.sub(r"^Bearer\s+", "", cand, flags=re.I).strip()
        if not re.match(r"^eyJ[A-Za-z0-9_-]{30,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}$", clean):
            return
        exp = _decode_odeon_uk_jwt_exp(clean)
        if exp and (exp - time.time()) > 1800:
            captured["token"] = clean

    def on_response(resp: Any) -> None:
        if captured["token"]:
            return
        try:
            rurl = str(resp.url or "").lower()
            if not any(h in rurl for h in ("odeon.co.uk", "odeoncinemas.ie")):
                return
            ctype = str(resp.headers.get("content-type") or "").lower()
            if "json" in ctype or "javascript" in ctype or "token" in rurl or "auth" in rurl:
                body = resp.text()
                tok = _extract_valid_odeon_jwt_from_text(body)
                if tok:
                    consider_tok(tok)
        except Exception:
            pass

    route_label = proxy_url or "direct"
    try:
        with sync_pw() as p:
            # Do NOT force a mismatched --user-agent unless matching a Byparr cf_clearance cookie.
            base_args = [
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
            ]
            if seed_user_agent:
                base_args.append(f"--user-agent={seed_user_agent}")
            attempts: list[tuple[bool, Optional[str]]] = []
            if has_display:
                attempts.append((True, exec_path))
                if exec_path:
                    attempts.append((True, None))
            attempts.append((False, exec_path))
            if exec_path:
                attempts.append((False, None))

            ctx = None
            last_launch_err: Optional[Exception] = None
            for use_disp, ep in attempts:
                args = ([] if use_disp else ["--headless=new"]) + base_args
                launch_kwargs: dict[str, Any] = {
                    "headless": False,
                    "args": args,
                    "locale": "en-IE" if is_ie_target else "en-GB",
                    "timezone_id": "Europe/Dublin" if is_ie_target else "Europe/London",
                    "viewport": {"width": 1366, "height": 768},
                }
                if ep:
                    launch_kwargs["executable_path"] = ep
                if proxy_cfg:
                    launch_kwargs["proxy"] = proxy_cfg
                try:
                    ctx = p.chromium.launch_persistent_context(prof_dir, **launch_kwargs)
                    break
                except Exception as lexc:
                    last_launch_err = lexc

            if ctx is None:
                _odeon_log("warn", "system", f"JWT browser launch failed ({route_label}): {type(last_launch_err).__name__}: {str(last_launch_err)[:180]}")
                return None

            try:
                if seed_cookies:
                    norm_cookies = []
                    for c in seed_cookies:
                        cname = c.get("name")
                        cval = c.get("value")
                        cdom = c.get("domain")
                        if not cname or cval is None or not cdom:
                            continue
                        nc: dict[str, Any] = {
                            "name": str(cname),
                            "value": str(cval),
                            "domain": str(cdom),
                            "path": str(c.get("path") or "/"),
                        }
                        if c.get("secure") is not None:
                            nc["secure"] = bool(c.get("secure"))
                        if c.get("httpOnly") is not None:
                            nc["httpOnly"] = bool(c.get("httpOnly"))
                        norm_cookies.append(nc)
                    if norm_cookies:
                        try:
                            ctx.add_cookies(norm_cookies)
                        except Exception:
                            pass

                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.on("request", lambda req: consider_tok(req.headers.get("authorization")))
                page.on("response", on_response)
                try:
                    page.goto(f"{target_origin}/", wait_until="domcontentloaded", timeout=28000)
                except Exception:
                    pass

                last_click_step = -10
                tried_cinemas = False
                last_title = ""
                last_url = ""
                last_len = 0
                last_cf = False
                for step in range(45):
                    if captured["token"]:
                        return captured["token"]
                    try:
                        title = page.title()
                    except Exception:
                        title = ""
                    try:
                        cur_url = page.url or ""
                    except Exception:
                        cur_url = ""
                    last_title = title
                    last_url = cur_url
                    if "Attention Required" in title:
                        _odeon_log("warn", "system", f"JWT route blocked by Cloudflare ({route_label} on {target_origin})")
                        return None
                    if cur_url.startswith("chrome-error://"):
                        _odeon_log("warn", "system", f"JWT route proxy error page ({route_label} · fwd ok={fwd_stats['ok']} err={fwd_stats['err']})")
                        return None

                    try:
                        html = page.content()
                    except Exception:
                        html = ""
                    last_len = len(html)
                    tok_html = _extract_valid_odeon_jwt_from_text(html)
                    if tok_html:
                        consider_tok(tok_html)
                    if captured["token"]:
                        return captured["token"]

                    try:
                        ck_tok = _extract_valid_odeon_jwt_from_cookies(ctx.cookies())
                        if ck_tok:
                            consider_tok(ck_tok)
                    except Exception:
                        pass
                    if captured["token"]:
                        return captured["token"]

                    try:
                        storage_toks = page.evaluate(
                            """() => {
                                const out = [];
                                for (const s of [window.localStorage, window.sessionStorage]) {
                                    for (let k = 0; k < s.length; k++) {
                                        const v = s.getItem(s.key(k)) || '';
                                        const ms = v.match(/eyJ[A-Za-z0-9_-]{30,}\\.[A-Za-z0-9_-]{20,}\\.[A-Za-z0-9_-]{20,}/g);
                                        if (ms) out.push(...ms);
                                    }
                                }
                                return out;
                            }"""
                        )
                        for tok in storage_toks or []:
                            consider_tok(tok)
                    except Exception:
                        pass
                    if captured["token"]:
                        return captured["token"]

                    has_cf = any("challenges.cloudflare.com" in fr.url for fr in page.frames)
                    last_cf = has_cf
                    on_challenge = ("Just a moment" in title) or has_cf
                    if step >= 10 and not on_challenge and not title and len(html) < 300:
                        _odeon_log("warn", "system", f"JWT route empty page ({route_label} · fwd ok={fwd_stats['ok']} err={fwd_stats['err']})")
                        return None

                    if step >= 3 and step - last_click_step >= 4:
                        for fr in page.frames:
                            if "challenges.cloudflare.com" in fr.url:
                                try:
                                    box = fr.locator("input[type=checkbox], label, body").first.bounding_box()
                                    if box:
                                        cx = box["x"] + (28 if box["width"] > 100 else box["width"] / 2)
                                        cy = box["y"] + box["height"] / 2
                                        page.mouse.move(cx, cy, steps=6)
                                        page.mouse.click(cx, cy)
                                        last_click_step = step
                                        break
                                except Exception:
                                    pass

                    if not tried_cinemas and step >= 16 and not on_challenge and not captured["token"]:
                        tried_cinemas = True
                        try:
                            page.goto(f"{target_origin}/cinemas/", wait_until="domcontentloaded", timeout=18000)
                        except Exception:
                            pass
                    page.wait_for_timeout(1000)
                if not captured["token"]:
                    _odeon_log(
                        "warn",
                        "system",
                        f"JWT route timed out ({route_label} on {target_origin}): title={last_title[:50]!r} url={last_url[:60]!r} len={last_len} cf={last_cf} fwd={fwd_stats['ok']}/{fwd_stats['err']}",
                    )
            finally:
                ctx.close()
    except Exception as exc:
        _odeon_log("warn", "system", f"JWT browser route error ({route_label}): {type(exc).__name__}: {str(exc)[:180]}")
        return None
    finally:
        shutil.rmtree(prof_dir, ignore_errors=True)
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
    return captured["token"]


def _get_odeon_uk_general_proxies() -> list[str]:
    if _ODEON_UK_GEN_PROXIES_CACHE["proxies"] and time.time() < _ODEON_UK_GEN_PROXIES_CACHE["expires"]:
        return list(_ODEON_UK_GEN_PROXIES_CACHE["proxies"])

    _read_odeon_uk_seat_proxy_disk()
    good_cc = {
        "GB", "UK", "IE", "DE", "NL", "FR", "ES", "IT", "PL", "SE", "FI", "NO", "DK", "CH", "AT", "BE", "PT", "CZ", "US", "CA",
    }
    by_hp: dict[str, tuple[str, int]] = {}
    hp_lock = threading.Lock()

    def add_gen(p: str, prio: int = 2) -> None:
        m = re.match(r"^(https?|socks[45])://(\d+\.\d+\.\d+\.\d+:\d+)$", (p or "").strip(), re.I)
        if not m:
            return
        proto = m.group(1).lower()
        hp = m.group(2)
        clean = f"{proto}://{hp}"
        if clean in _ODEON_UK_KNOWN_SEAT_PROXIES:
            return
        adj = prio + (0 if proto == "https" else 1 if proto == "socks5" else 2)
        with hp_lock:
            prev = by_hp.get(hp)
            if not prev or adj < prev[1]:
                by_hp[hp] = (clean, adj)

    v = os.environ.get("NORDIC_PROXY_URL", "").strip()
    if v:
        add_gen(v, 0)

    pf_countries = ["GB", "IE", "DE", "NL", "FR", "ES", "IT", "PL", "SE", "FI", "NO", "DK", "CH", "AT", "US", "CA"]
    fetch_specs: list[tuple[str, str, int]] = [
        *[
            (
                f"https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/countries/{cc}/data.json",
                "pf",
                0 if cc in ("GB", "IE") else 1,
            )
            for cc in pf_countries
        ],
        ("https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/https/data.json", "pf_proto", 1),
        ("https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/socks5/data.json", "pf_proto", 1),
        (
            "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&proxy_format=protocolipport&format=json&timeout=6000&country=gb,ie,de,nl,fr,es,it,pl,se,fi,no,dk,us,ca",
            "ps4",
            1,
        ),
        (
            "https://proxylist.geonode.com/api/proxy-list?limit=400&page=1&sort_by=lastChecked&sort_type=desc&protocols=http%2Chttps%2Csocks5",
            "gn",
            1,
        ),
        (
            "https://proxylist.geonode.com/api/proxy-list?limit=400&page=2&sort_by=lastChecked&sort_type=desc&protocols=http%2Chttps%2Csocks5",
            "gn",
            1,
        ),
        ("https://api.lumiproxy.com/web_v1/free-proxy/list?page_size=200&page=1", "lumi", 1),
        ("https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/https.txt", "ipl_https", 1),
        ("https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/https.txt", "ipl_https", 1),
        ("https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/https.txt", "ipl_https", 1),
        ("https://raw.githubusercontent.com/r00tee/Proxy-List/main/Https.txt", "ipl_https", 1),
        ("https://free-proxy-list.net/uk-proxy.html", "html_tbl", 1),
    ]

    def fetch_gen_spec(spec: tuple[str, str, int]) -> None:
        u, kind, prio = spec
        try:
            r = _ODEON_SESSION.get(u, headers={"User-Agent": "Mozilla/5.0"}, timeout=5, allow_redirects=True)
            if not r.ok:
                return
            if kind == "pf":
                for row in r.json():
                    if row.get("proxy"):
                        add_gen(row["proxy"], prio)
            elif kind == "pf_proto":
                for row in r.json():
                    cc = str((row.get("geolocation") or {}).get("country") or "").upper()
                    if row.get("proxy"):
                        add_gen(row["proxy"], 0 if cc in good_cc else 2)
            elif kind == "ps4":
                for row in (r.json().get("proxies") or []):
                    if row.get("proxy"):
                        add_gen(row["proxy"], prio)
            elif kind == "gn":
                for g in (r.json().get("data") or []):
                    cc = str(g.get("country") or "").upper()
                    if g.get("ip") and g.get("port") and cc in good_cc:
                        for pr in (g.get("protocols") or ["http"]):
                            add_gen(f"{pr}://{g['ip']}:{g['port']}", prio)
            elif kind == "lumi":
                for row in ((r.json().get("data") or {}).get("list") or []):
                    ip = str(row.get("ip") or "").strip()
                    port = row.get("port")
                    cc = str(row.get("country") or "").upper()
                    if ip and port and (not cc or cc in good_cc):
                        pr_code = int(row.get("protocol") or 1)
                        pr = "https" if pr_code == 2 else "socks5" if pr_code == 8 else "http"
                        add_gen(f"{pr}://{ip}:{port}", prio)
            elif kind == "ipl_https":
                for line in r.text.splitlines():
                    hp = re.sub(r"^https?://", "", line.strip(), flags=re.I)
                    if hp:
                        add_gen(f"https://{hp}", prio)
            elif kind == "html_tbl":
                tb = r.text[max(0, r.text.rfind("<tbody>")) :]
                for m in re.finditer(
                    r"<tr><td[^>]*>(\d+\.\d+\.\d+\.\d+)</td><td>(\d+)</td><td>([A-Z]{2})</td>.*?<td[^>]*>(yes|no)</td>",
                    tb,
                    re.I,
                ):
                    if m.group(3).upper() in good_cc:
                        pr = "https" if m.group(4).lower() == "yes" else "http"
                        add_gen(f"{pr}://{m.group(1)}:{m.group(2)}", prio)
        except Exception:
            pass

    with concurrent.futures.ThreadPoolExecutor(max_workers=14) as gp:
        list(gp.map(fetch_gen_spec, fetch_specs))

    ranked = sorted(by_hp.items(), key=lambda kv: kv[1][1])[:1800]
    healthy: list[str] = []
    healthy_set: set[str] = set()
    h_lock = threading.Lock()
    total_tcp_alive = 0
    sample_err: list[str] = []

    def probe_px(px: str) -> None:
        with h_lock:
            if len(healthy) >= 20:
                return
        last_exc: Optional[str] = None
        for host_base in (ODEON_UK_OCAPI_BASE, ODEON_IE_OCAPI_BASE):
            try:
                hdrs = _odeon_rotating_headers(host_base)
                st, _, txt = _http_via_proxy(f"{host_base}/sites", px, headers=hdrs, timeout=4.5)
                if _is_valid_odeon_sites_probe(st, txt):
                    with h_lock:
                        if px not in healthy_set and len(healthy) < 20:
                            healthy_set.add(px)
                            healthy.append(px)
                    return
                last_exc = f"HTTP {st}"
            except Exception as exc:
                last_exc = f"{type(exc).__name__}: {str(exc)[:90]}"
        if last_exc:
            with h_lock:
                if len(sample_err) < 2:
                    sample_err.append(f"{px} -> {last_exc}")

    waves = [(0, 800, 100), (800, 1800, 120)]
    for start_i, end_i, tcp_cap in waves:
        if len(healthy) >= 8:
            break
        slice_items = ranked[start_i:end_i]
        if not slice_items:
            continue
        tcp_alive_urls: list[str] = []
        tcp_lock = threading.Lock()

        def tcp_check(item: tuple[str, tuple[str, int]]) -> None:
            with tcp_lock:
                if len(tcp_alive_urls) >= tcp_cap:
                    return
            hp, (u, _) = item
            if _tcp_probe_host_port(hp, 1.4):
                with tcp_lock:
                    if len(tcp_alive_urls) < tcp_cap:
                        tcp_alive_urls.append(u)

        with concurrent.futures.ThreadPoolExecutor(max_workers=42) as tcp_pool:
            list(tcp_pool.map(tcp_check, slice_items))
        total_tcp_alive += len(tcp_alive_urls)

        if tcp_alive_urls:
            with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
                list(pool.map(probe_px, tcp_alive_urls))

    diag_suffix = f" · sample={'; '.join(sample_err)}" if (not healthy and sample_err) else ""
    _odeon_log(
        "info",
        "proxy",
        f"JWT/OCAPI general proxy probe: {len(by_hp)} collected, {total_tcp_alive} TCP alive -> {len(healthy)} healthy{diag_suffix}",
    )
    _ODEON_UK_GEN_PROXIES_CACHE["proxies"] = healthy
    _ODEON_UK_GEN_PROXIES_CACHE["expires"] = time.time() + (720 if healthy else 60)
    return healthy


def get_odeon_uk_session(force_refresh: bool = False) -> Optional[dict[str, Any]]:
    env_tok = os.environ.get("ODEON_UK_OCAPI_TOKEN", "").strip()
    if not force_refresh and env_tok:
        exp = _decode_odeon_uk_jwt_exp(env_tok)
        rem_env = (exp - time.time()) if exp else 0.0
        if exp and rem_env > ODEON_JWT_MIN_REMAINING_SEC:
            return {
                "token": env_tok,
                "exp": exp,
                "proxy_url": os.environ.get("UK_PROXY_URL", "").strip() or None,
                "source": "env",
            }
        if env_tok:
            _odeon_log("warn", "system", f"ODEON_UK_OCAPI_TOKEN env expired/expiring ({int(rem_env / 60)}m left <= 60m) — checking jwttoken.json/refresh...")

    with _ODEON_UK_JWT_LOCK:
        if not force_refresh and _ODEON_UK_SESSION_MEM["token"] and (_ODEON_UK_SESSION_MEM["exp"] - time.time()) > ODEON_JWT_MIN_REMAINING_SEC:
            return dict(_ODEON_UK_SESSION_MEM)

        if force_refresh:
            _revoke_odeon_jwt("401 / forced refresh")
        elif ODEON_UK_JWT_DISK_CACHE.exists():
            try:
                cached = json.loads(ODEON_UK_JWT_DISK_CACHE.read_text(encoding="utf-8"))
                tok = (cached.get("token") or "").strip()
                exp = _decode_odeon_uk_jwt_exp(tok) if tok else None
                if exp is None and cached.get("expires_at"):
                    try:
                        exp = float(cached["expires_at"])
                    except Exception:
                        exp = None
                rem_disk = (exp - time.time()) if exp else 0.0
                if tok and exp and rem_disk > ODEON_JWT_MIN_REMAINING_SEC:
                    _ODEON_UK_SESSION_MEM.update({
                        "token": tok,
                        "exp": exp,
                        "proxy_url": cached.get("proxy_url") or cached.get("proxyUrl"),
                        "source": cached.get("source") or "cache",
                    })
                    rem_m = max(1, int(rem_disk / 60))
                    _odeon_log("ok", "system", f"Reusing cached jwttoken.json ({rem_m}m remaining, threshold=60m)")
                    return dict(_ODEON_UK_SESSION_MEM)
                if tok:
                    _revoke_odeon_jwt(f"jwttoken.json has {max(0, int(rem_disk / 60))}m left <= 60m threshold")
            except Exception as exc:
                _odeon_log("warn", "system", f"Invalid jwttoken.json ({exc}) — harvesting fresh token...")

        disk_known = _read_odeon_uk_seat_proxy_disk()
        healthy = _get_odeon_uk_general_proxies()
        seat_fallback = [
            p
            for p in dict.fromkeys([*(_ODEON_UK_SEAT_PROXIES_CACHE.get("proxies") or []), *disk_known, *sorted(_ODEON_UK_KNOWN_SEAT_PROXIES)])
            if isinstance(p, str) and p.startswith(("http://", "https://", "socks5://", "socks4://")) and _has_any_uncooled_odeon_host(p)
        ]
        candidates: list[Optional[str]] = [None]
        for c in [*healthy[:14], *seat_fallback[:5]]:
            if c not in candidates:
                candidates.append(c)
        candidates = candidates[:18]

        winner: dict[str, Optional[dict[str, Any]]] = {"sess": None}
        fs_seeds: dict[tuple[Optional[str], str], dict[str, Any]] = {}

        # Phase 1: Byparr first (Camoufox solves Cloudflare 'Just a moment...' cleanly when running in Docker)
        if _is_byparr_alive():
            bp_routes: list[tuple[Optional[str], str]] = [
                (None, "https://www.odeon.co.uk"),
                (None, "https://www.odeoncinemas.ie"),
            ]
            bp_proxies = sorted(
                [p for p in candidates if p and not p.lower().startswith("socks4")],
                key=lambda p: 0 if p.startswith("http://") else 1 if p.startswith("socks5://") else 2,
            )
            for idx_p, px in enumerate(bp_proxies[:6]):
                bp_routes.append((px, "https://www.odeoncinemas.ie" if idx_p % 2 == 1 else "https://www.odeon.co.uk"))

            _odeon_log("info", "system", f"Trying Byparr for ODEON JWT across {len(bp_routes)} route(s)...")
            for px, site in bp_routes:
                if winner["sess"] is not None:
                    break
                tok, seed = _harvest_odeon_uk_jwt_with_byparr(px, site, max_timeout_ms=45000)
                if tok:
                    exp = _decode_odeon_uk_jwt_exp(tok) or (time.time() + 10.5 * 3600)
                    rem_m = max(1, int((exp - time.time()) / 60))
                    winner["sess"] = {"token": tok, "exp": exp, "proxy_url": px, "source": "byparr"}
                    _odeon_log("ok", "system", f"ODEON JWT harvested via Byparr ({px or 'direct'} on {site}, ~{rem_m}m valid)")
                    break
                if seed:
                    fs_seeds[(px, site)] = seed
                    tok_b = _harvest_odeon_uk_jwt_with_browser(
                        px,
                        site,
                        seed_cookies=seed.get("cookies"),
                        seed_user_agent=seed.get("user_agent"),
                    )
                    if tok_b:
                        exp = _decode_odeon_uk_jwt_exp(tok_b) or (time.time() + 10.5 * 3600)
                        rem_m = max(1, int((exp - time.time()) / 60))
                        winner["sess"] = {"token": tok_b, "exp": exp, "proxy_url": px, "source": "byparr+patchright"}
                        _odeon_log("ok", "system", f"ODEON JWT harvested via Byparr+Patchright ({px or 'direct'} on {site}, ~{rem_m}m valid)")
                        break
        else:
            _odeon_log("info", "system", "Byparr not reachable; falling back to Patchright browser harvester...")

        # Phase 2: Improved Patchright fallback (native UA, 45s challenge wait, response+cookie JWT capture)
        if winner["sess"] is None:
            _odeon_log("info", "system", f"Harvesting fresh ODEON Turnstile JWT with Patchright across {len(candidates)} route candidate(s)...")
            next_idx = [0]
            idx_lock = threading.Lock()

            def worker(worker_id: int) -> None:
                while True:
                    with idx_lock:
                        if winner["sess"] is not None or next_idx[0] >= len(candidates):
                            return
                        idx = next_idx[0]
                        next_idx[0] += 1
                    px = candidates[idx]
                    site = "https://www.odeoncinemas.ie" if (worker_id % 2 == 1 and idx > 1) else "https://www.odeon.co.uk"
                    seed = fs_seeds.get((px, site))
                    tok = _harvest_odeon_uk_jwt_with_browser(
                        px,
                        site,
                        seed_cookies=seed.get("cookies") if seed else None,
                        seed_user_agent=seed.get("user_agent") if seed else None,
                    )
                    if tok:
                        exp = _decode_odeon_uk_jwt_exp(tok) or (time.time() + 10.5 * 3600)
                        rem_m = max(1, int((exp - time.time()) / 60))
                        with idx_lock:
                            if winner["sess"] is None:
                                winner["sess"] = {"token": tok, "exp": exp, "proxy_url": px, "source": "patchright"}
                                _odeon_log("ok", "system", f"ODEON JWT harvested via {px or 'direct'} on {site} (~{rem_m}m valid)")
                        return

            workers = [0, 1] if len(candidates) > 1 else [0]
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(workers)) as wp:
                list(wp.map(worker, workers))

        if winner["sess"]:
            _ODEON_UK_SESSION_MEM.update(winner["sess"])
            _save_odeon_jwt_file(winner["sess"], winner["sess"].get("source") or "harvest")
            return dict(_ODEON_UK_SESSION_MEM)
    return None


def _odeon_uk_ocapi_get(
    endpoint_path: str, timeout: int = 12, preferred_host: str = ODEON_UK_OCAPI_BASE
) -> Any:
    sess = get_odeon_uk_session(force_refresh=False)
    if not sess:
        raise RuntimeError("ODEON UK OCAPI JWT unavailable")

    alt_host = ODEON_IE_OCAPI_BASE if preferred_host == ODEON_UK_OCAPI_BASE else ODEON_UK_OCAPI_BASE

    for attempt in range(2):
        general = _get_odeon_uk_general_proxies()
        pref_sess_px = sess.get("proxy_url")
        if pref_sess_px and (pref_sess_px in _ODEON_UK_KNOWN_SEAT_PROXIES or not _has_any_uncooled_odeon_host(pref_sess_px)):
            pref_sess_px = None
        proxy_list: list[Optional[str]] = []
        for cand in [pref_sess_px, *general[:10], None]:
            if cand not in proxy_list:
                proxy_list.append(cand)

        need_refresh = False
        last_exc: Optional[Exception] = None

        for px_idx, px in enumerate(proxy_list):
            host_to_use = (
                alt_host
                if (px and _is_odeon_uk_proxy_cooled(px, preferred_host) and not _is_odeon_uk_proxy_cooled(px, alt_host))
                else preferred_host
            )
            hdrs = _odeon_rotating_headers(host_to_use, sess["token"], px_idx + attempt)
            url = f"{host_to_use}{endpoint_path}"
            try:
                if px:
                    st, _, text = _http_via_proxy(url, px, headers=hdrs, timeout=timeout)
                else:
                    r = _ODEON_SESSION.get(url, headers=hdrs, timeout=timeout)
                    st, text = r.status_code, r.text
                if st == 401 and attempt == 0:
                    need_refresh = True
                    break
                if st in (403, 407, 429) or "Attention Required" in text:
                    if px and st == 429:
                        _cool_odeon_uk_proxy(px, 180, host_to_use)
                    elif px:
                        _ODEON_UK_GEN_PROXIES_CACHE["proxies"] = [
                            p for p in _ODEON_UK_GEN_PROXIES_CACHE["proxies"] if p != px
                        ]
                    last_exc = RuntimeError(f"ODEON OCAPI proxy {px or 'direct'} returned HTTP {st}")
                    continue
                if st >= 400:
                    raise RuntimeError(f"ODEON OCAPI HTTP {st}")
                if px and px != sess.get("proxy_url"):
                    _ODEON_UK_SESSION_MEM["proxy_url"] = px
                return json.loads(text)
            except Exception as exc:
                last_exc = exc

        if need_refresh:
            sess = get_odeon_uk_session(force_refresh=True)
            if not sess:
                break
            continue
        raise last_exc or RuntimeError("ODEON OCAPI request failed")
    raise RuntimeError("ODEON OCAPI auth retry failed")


def _ipv4_to_int(ip_str: str) -> int:
    parts = ip_str.split(".")
    if len(parts) != 4:
        return -1
    acc = 0
    for p in parts:
        if not p.isdigit():
            return -1
        v = int(p)
        if v < 0 or v > 255:
            return -1
        acc = (acc << 8) + v
    return acc


def _get_odeon_gb_ie_cidr_ranges() -> list[tuple[int, int]]:
    global _ODEON_UK_CIDR_RANGES
    if _ODEON_UK_CIDR_RANGES:
        return _ODEON_UK_CIDR_RANGES
    try:
        if ODEON_UK_CIDR_DISK_CACHE.exists() and (time.time() - ODEON_UK_CIDR_DISK_CACHE.stat().st_mtime) < 86400:
            parsed = json.loads(ODEON_UK_CIDR_DISK_CACHE.read_text(encoding="utf-8"))
            if isinstance(parsed, list) and len(parsed) > 100:
                _ODEON_UK_CIDR_RANGES = [(int(a), int(b)) for a, b in parsed]
                return _ODEON_UK_CIDR_RANGES
    except Exception:
        pass

    def fetch_cidr(urls: list[str]) -> str:
        for u in urls:
            try:
                r = _ODEON_SESSION.get(u, timeout=5)
                if r.ok and "/" in r.text:
                    return r.text
            except Exception:
                continue
        return ""

    gb_txt = fetch_cidr([
        "https://cdn.jsdelivr.net/gh/ipverse/country-ip-blocks@master/country/gb/ipv4-aggregated.txt",
        "https://raw.githubusercontent.com/ipverse/country-ip-blocks/master/country/gb/ipv4-aggregated.txt",
    ])
    ie_txt = fetch_cidr([
        "https://cdn.jsdelivr.net/gh/ipverse/country-ip-blocks@master/country/ie/ipv4-aggregated.txt",
        "https://raw.githubusercontent.com/ipverse/country-ip-blocks/master/country/ie/ipv4-aggregated.txt",
    ])
    ranges: list[tuple[int, int]] = []
    for txt in (gb_txt, ie_txt):
        for line in txt.splitlines():
            l = line.strip()
            if not l or l.startswith("#") or "/" not in l:
                continue
            base, _, bits_s = l.partition("/")
            if not bits_s.isdigit():
                continue
            bits = int(bits_s)
            base_num = _ipv4_to_int(base)
            if base_num < 0 or bits < 0 or bits > 32:
                continue
            size = 1 << (32 - bits)
            start = (base_num // size) * size
            ranges.append((start, start + size - 1))
    ranges.sort(key=lambda x: x[0])
    if len(ranges) > 100:
        _ODEON_UK_CIDR_RANGES = ranges
        try:
            ODEON_UK_CIDR_DISK_CACHE.write_text(json.dumps(ranges), encoding="utf-8")
        except Exception:
            pass
    return ranges


def _is_ip_in_ranges(ip_str: str, ranges: list[tuple[int, int]]) -> bool:
    if not ranges:
        return False
    n = _ipv4_to_int(ip_str)
    if n < 0:
        return False
    lo, hi = 0, len(ranges) - 1
    while lo <= hi:
        mid = (lo + hi) >> 1
        s, e = ranges[mid]
        if n < s:
            hi = mid - 1
        elif n > e:
            lo = mid + 1
        else:
            return True
    return False


def _tcp_probe_host_port(hp: str, timeout_sec: float = 1.5) -> Optional[str]:
    host, _, port_s = hp.partition(":")
    try:
        port = int(port_s)
        with socket.create_connection((host, port), timeout=timeout_sec):
            return hp
    except Exception:
        return None


def _get_odeon_uk_seat_avail_proxies(
    token: str,
    sample_showtime_id: str,
    preferred_host: str = ODEON_UK_OCAPI_BASE,
    bypass_empty_cooldown: bool = False,
) -> tuple[list[str], Optional[dict[str, Any]]]:
    def dedupe_by_exit_ip(px_list: list[str]) -> list[str]:
        seen_ip: set[str] = set()
        out: list[str] = []
        for p in px_list:
            if not _has_any_uncooled_odeon_host(p):
                continue
            ip = _extract_odeon_proxy_ip(p)
            if ip in seen_ip:
                continue
            seen_ip.add(ip)
            out.append(p)
        return out

    if bypass_empty_cooldown:
        _ODEON_UK_SEAT_PROXIES_CACHE["empty_until"] = 0.0

    cached_healthy = dedupe_by_exit_ip(_ODEON_UK_SEAT_PROXIES_CACHE["proxies"])
    if time.time() < _ODEON_UK_SEAT_PROXIES_CACHE["expires"] and cached_healthy:
        _odeon_log("info", "proxy", f"Reusing {len(cached_healthy)} active GB/IE exit IPs")
        return cached_healthy, None
    if not cached_healthy and time.time() < _ODEON_UK_SEAT_PROXIES_CACHE.get("empty_until", 0.0):
        _odeon_log("warn", "proxy", "Proxy discovery cooling down (0 clean exit IPs in recent scan)")
        return [], None

    disk_known = _read_odeon_uk_seat_proxy_disk()
    alt_host = ODEON_IE_OCAPI_BASE if preferred_host == ODEON_UK_OCAPI_BASE else ODEON_UK_OCAPI_BASE
    sample_payload: dict[str, Optional[dict[str, Any]]] = {"data": None}
    sample_lock = threading.Lock()

    def test_proxy_on_host(px: str, host_base: str) -> str:
        if _is_odeon_uk_proxy_cooled(px, host_base):
            return "blocked"
        sample_url = _odeon_seat_avail_url(host_base, sample_showtime_id, 0)
        hdrs = _odeon_rotating_headers(host_base, token)
        try:
            st, _, text, ra = _http_via_proxy_ex(sample_url, px, headers=hdrs, timeout=4.2)
            if st == 200 and "seatAvailabilities" in text:
                with sample_lock:
                    if sample_payload["data"] is None:
                        sample_payload["data"] = json.loads(text)
                    _ODEON_UK_KNOWN_SEAT_PROXIES.add(px)
                return "ok"
            if st == 429:
                _cool_odeon_uk_proxy(px, ra or 300, host_base, "ip")
                with sample_lock:
                    _ODEON_UK_KNOWN_SEAT_PROXIES.add(px)
                return "blocked"
            if st == 403:
                _cool_odeon_uk_proxy(px, 600, host_base, "ip")
                return "blocked"
            if st == 407:
                _cool_odeon_uk_proxy(px, 600, host_base, "url")
                return "blocked"
        except Exception:
            return "dead"
        return "dead"

    def probe_both_hosts(px: str) -> Optional[str]:
        for h in (preferred_host, alt_host):
            if _is_odeon_uk_proxy_cooled(px, h):
                continue
            res = test_proxy_on_host(px, h)
            if res == "ok":
                return px
            if res == "dead":
                _cool_odeon_uk_proxy(px, 120, h, "url")
                break
        return None

    env_extra: list[str] = []
    for env_key in ("UK_PROXY_URL", "ODEON_PROXY_URL"):
        v = os.environ.get(env_key, "").strip()
        if v:
            env_extra.append(v)
    if os.environ.get("ODEON_PROXY_POOL", "").strip():
        env_extra.extend([s.strip() for s in os.environ.get("ODEON_PROXY_POOL", "").split(",") if s.strip()])
    gen_cached = list(_ODEON_UK_GEN_PROXIES_CACHE.get("proxies") or [])

    known_uncooled: list[str] = []
    for k in [*env_extra, *disk_known, *sorted(_ODEON_UK_KNOWN_SEAT_PROXIES), *gen_cached]:
        if (
            k
            and k.startswith(("http://", "https://", "socks5://", "socks4://"))
            and k not in known_uncooled
            and _has_any_uncooled_odeon_host(k)
        ):
            known_uncooled.append(k)

    quick_healthy: list[str] = []
    if known_uncooled:
        _odeon_log("info", "proxy", f"Fast-checking {len(known_uncooled)} cached & general proxies...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as qp:
            quick_healthy = dedupe_by_exit_ip([p for p in qp.map(probe_both_hosts, known_uncooled) if p])
        if len(quick_healthy) >= 3:
            _odeon_log(
                "ok",
                "proxy",
                f"Fast path ready: {len(quick_healthy)} healthy exit IPs ({', '.join(_extract_odeon_proxy_ip(p) for p in quick_healthy)})",
            )
            _ODEON_UK_SEAT_PROXIES_CACHE["empty_until"] = 0.0
            _ODEON_UK_SEAT_PROXIES_CACHE["proxies"] = quick_healthy
            _ODEON_UK_SEAT_PROXIES_CACHE["expires"] = time.time() + 600
            _write_odeon_uk_seat_proxy_disk(quick_healthy)
            return quick_healthy, sample_payload["data"]

    _odeon_log("info", "proxy", "Scanning Tier 1 GB/IE proxy sources...")
    by_hp: dict[str, set[str]] = {}
    hp_tier: dict[str, int] = {}
    hp_lock = threading.Lock()
    cidr_ranges = _get_odeon_gb_ie_cidr_ranges()

    def add_proto_hp(proto: str, hp: str, tier: int = 2) -> None:
        m = re.match(r"^(\d+\.\d+\.\d+\.\d+):(\d+)$", (hp or "").strip())
        if not m:
            return
        port = int(m.group(2))
        pr = proto.lower()
        if port < 1 or port > 65535 or pr not in ("http", "https", "socks5", "socks4"):
            return
        clean_hp = f"{m.group(1)}:{port}"
        with hp_lock:
            by_hp.setdefault(clean_hp, set()).add(pr)
            if clean_hp not in hp_tier or tier < hp_tier[clean_hp]:
                hp_tier[clean_hp] = tier

    def add_px_url(p: str, tier: int = 2) -> None:
        m = re.match(r"^(https?|socks[45])://(\d+\.\d+\.\d+\.\d+:\d+)$", (p or "").strip(), re.I)
        if m:
            add_proto_hp(m.group(1), m.group(2), tier)

    for k in [*env_extra, *disk_known, *sorted(_ODEON_UK_KNOWN_SEAT_PROXIES)]:
        add_px_url(k, 0)

    eu_na_au_cc = {
        "GB", "UK", "IE", "DE", "NL", "FR", "ES", "IT", "PL", "SE", "FI", "NO", "DK",
        "CH", "AT", "BE", "PT", "CZ", "RO", "BG", "HU", "GR", "LU", "IS", "US", "CA", "AU",
    }
    eu_na_au_re = re.compile(
        r"united kingdom|ireland|germany|netherlands|france|spain|italy|poland|sweden|finland|norway|denmark|switzerland|austria|belgium|portugal|czech|romania|bulgaria|hungary|greece|united states|canada|australia",
        re.I,
    )

    def fetch_src(url: str, mode: str, tier: int = 1) -> None:
        try:
            r = _ODEON_SESSION.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=4.5)
            if not r.ok:
                return
            if mode == "proxifly_json":
                for row in r.json():
                    add_px_url(row.get("proxy") or "", tier)
            elif mode == "proxifly_proto_gb_ie":
                for row in r.json():
                    cc = str((row.get("geolocation") or {}).get("country") or "").upper()
                    px = row.get("proxy") or ""
                    if cc in ("GB", "UK", "IE"):
                        add_px_url(px, tier)
                    elif (not cc or cc in eu_na_au_cc) and (px.startswith("https://") or cc in eu_na_au_cc):
                        add_px_url(px, 2)
            elif mode == "vakhov_json":
                for row in r.json():
                    cc = str(row.get("country_code") or row.get("country") or "").upper()
                    if cc in eu_na_au_cc and row.get("ip") and row.get("port"):
                        t_eff = tier if cc in ("GB", "UK", "IE") else 2
                        proto = "https" if (str(row.get("ssl")) == "1" or row.get("https")) else "http"
                        add_proto_hp(proto, f"{row['ip']}:{row['port']}", t_eff)
                        if row.get("socks5"):
                            add_proto_hp("socks5", f"{row['ip']}:{row['port']}", t_eff)
            elif mode == "monosans_json":
                data = r.json()
                if isinstance(data, list):
                    for row in data:
                        cc = str(((row.get("geolocation") or {}).get("country") or {}).get("iso_code") or "").upper()
                        if cc in eu_na_au_cc and row.get("host") and row.get("port"):
                            t_eff = tier if cc in ("GB", "UK", "IE") else 2
                            add_proto_hp(row.get("protocol") or "http", f"{row['host']}:{row['port']}", t_eff)
            elif mode == "proxyfree_json":
                for row in (r.json().get("proxies") or []):
                    cc = str(row.get("country_code") or "").upper()
                    if cc in eu_na_au_cc and row.get("ip") and row.get("port"):
                        t_eff = tier if cc in ("GB", "UK", "IE") else 2
                        add_proto_hp(str(row.get("protocol") or "http").lower(), f"{row['ip']}:{row['port']}", t_eff)
            elif mode == "stormsia_json":
                payload = r.json()
                rows = payload if isinstance(payload, list) else (payload.get("proxies") or [])
                for row in rows:
                    if isinstance(row, dict):
                        if row.get("proxy"):
                            add_px_url(row["proxy"], tier)
                        elif row.get("ip") and row.get("port"):
                            add_proto_hp(str(row.get("protocol") or "http"), f"{row['ip']}:{row['port']}", tier)
            elif mode == "ps_v4_json":
                for row in (r.json().get("proxies") or []):
                    if row.get("proxy"):
                        add_px_url(row["proxy"], tier)
                    elif row.get("ip") and row.get("port"):
                        add_proto_hp(str(row.get("protocol") or "http"), f"{row['ip']}:{row['port']}", tier)
            elif mode == "ps_v3":
                for line in r.text.splitlines():
                    hp = line.strip()
                    if re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", hp):
                        add_proto_hp("http", hp, tier)
                        add_proto_hp("socks5", hp, tier)
            elif mode == "lumiproxy_json":
                for row in ((r.json().get("data") or {}).get("list") or []):
                    ip, port = row.get("ip"), row.get("port")
                    cc = str(row.get("country_code") or "").upper()
                    if ip and port:
                        pcode = row.get("protocol")
                        proto = "https" if pcode == 2 else "socks4" if pcode == 4 else "socks5" if pcode in (5, 8) else "http"
                        t_eff = tier if (not cc or cc in eu_na_au_cc) else 3
                        add_proto_hp(proto, f"{ip}:{port}", t_eff)
                        if proto == "http":
                            add_proto_hp("https", f"{ip}:{port}", t_eff)
            elif mode.startswith("zloi_"):
                def_proto = "http" if mode == "zloi_connect" else mode.replace("zloi_", "")
                for line in r.text.splitlines():
                    if not eu_na_au_re.search(line):
                        continue
                    m = re.match(r"^(\d+\.\d+\.\d+\.\d+:\d+)", line.strip())
                    if m:
                        t_eff = tier if re.search(r"united kingdom|ireland", line, re.I) else 2
                        add_proto_hp(def_proto, m.group(1), t_eff)
            elif mode == "fpu_html":
                for tr in r.text.split("<tr")[1:]:
                    ip_pm = re.search(r"<td>\s*(\d+\.\d+\.\d+\.\d+)\s*</td>\s*<td>\s*(\d{2,5})\s*</td>", tr, re.I)
                    if ip_pm:
                        pm = re.search(r"/(?:http|https|socks[45])-proxy|>\s*(https?|socks[45])\s*<", tr, re.I)
                        pr = (pm.group(1) if pm else "http").lower()
                        add_proto_hp(pr, f"{ip_pm.group(1)}:{ip_pm.group(2)}", tier)
            elif mode == "geonode":
                for g in r.json().get("data") or []:
                    ip, port = g.get("ip"), g.get("port")
                    cc = str(g.get("country") or "").upper()
                    if ip and port and (not cc or cc in eu_na_au_cc):
                        for pr in g.get("protocols") or ["http"]:
                            add_proto_hp(pr, f"{ip}:{port}", tier)
            elif mode == "html_table_eu":
                tb = r.text[max(0, r.text.rfind("<tbody>")) :]
                for m in re.finditer(
                    r"<tr><td>(\d+\.\d+\.\d+\.\d+)</td><td>(\d+)</td><td>([A-Z]{2})</td>.*?<td[^>]*>(yes|no)</td>",
                    tb,
                    re.I,
                ):
                    if m.group(3).upper() in eu_na_au_cc:
                        pr = "https" if m.group(4).lower() == "yes" else "http"
                        add_proto_hp(pr, f"{m.group(1)}:{m.group(2)}", tier)
            elif mode == "txt":
                for line in r.text.splitlines():
                    add_px_url(line, tier)
            elif mode == "country_multi_txt":
                for line in r.text.splitlines():
                    m = re.match(r"^(?:(https?|socks[45])://)?(\d+\.\d+\.\d+\.\d+):(\d+)$", line.strip(), re.I)
                    if m:
                        hp = f"{m.group(2)}:{m.group(3)}"
                        if m.group(1):
                            add_proto_hp(m.group(1), hp, tier)
                        else:
                            add_proto_hp("socks5", hp, tier)
                            add_proto_hp("http", hp, tier)
                            if m.group(3) == "443":
                                add_proto_hp("https", hp, tier)
            elif mode.startswith("raw_proto_"):
                def_proto = mode.replace("raw_proto_", "")
                is_https_global = def_proto == "https" and tier == 2
                for line in r.text.splitlines():
                    m = re.match(r"^(?:(https?|socks[45])://)?(\d+\.\d+\.\d+\.\d+):(\d+)$", line.strip(), re.I)
                    if m:
                        ip, port = m.group(2), m.group(3)
                        if (cidr_ranges and _is_ip_in_ranges(ip, cidr_ranges)) or is_https_global:
                            add_proto_hp(m.group(1) or def_proto, f"{ip}:{port}", tier)
            elif mode in ("txt_http", "txt_https", "txt_socks5", "txt_socks4"):
                pr = mode.replace("txt_", "")
                for line in r.text.splitlines():
                    add_proto_hp(pr, re.sub(r"^https?://", "", line.strip(), flags=re.I), tier)
            elif mode == "spys":
                for line in r.text.splitlines():
                    m = re.match(r"^(\d+\.\d+\.\d+\.\d+:\d+)\s+([A-Z]{2})\b(.*)$", line, re.I)
                    if m and m.group(2).upper() in eu_na_au_cc:
                        cc = m.group(2).upper()
                        proto = "https" if "-S" in m.group(3) else "http"
                        add_proto_hp(proto, m.group(1), tier if cc in ("GB", "UK", "IE") else 2)
            elif mode == "spys_socks":
                for line in r.text.splitlines():
                    m = re.match(r"^(\d+\.\d+\.\d+\.\d+:\d+)\s+([A-Z]{2})\b", line, re.I)
                    if m and m.group(2).upper() in eu_na_au_cc:
                        cc = m.group(2).upper()
                        add_proto_hp("socks5", m.group(1), tier if cc in ("GB", "UK", "IE") else 2)
            elif mode == "proxynova":
                for row in r.text.split("<tr ")[1:]:
                    m = re.search(
                        r'document\.write\("([^"]+)"\.split\(""\)\.reverse\(\)\.join\(""\)\.concat\("([^"]+)"\.split\(""\)\.reverse\(\)\.join\(""\)\)\)',
                        row,
                    )
                    pm = re.search(r"</script>[\s\S]*?<td[^>]*>\s*(\d{2,5})\s*</td>", row, re.I)
                    if m and pm:
                        ip = m.group(1)[::-1] + m.group(2)[::-1]
                        if re.match(r"^\d+\.\d+\.\d+\.\d+$", ip):
                            add_proto_hp("http", f"{ip}:{pm.group(1)}", tier)
                            add_proto_hp("socks5", f"{ip}:{pm.group(1)}", tier)
            elif mode == "fpl_uk":
                tbody_idx = r.text.rfind("<tbody>")
                body_html = r.text[tbody_idx:] if tbody_idx >= 0 else r.text
                for m in re.finditer(
                    r"<td[^>]*class=['\"]hd-ip['\"][^>]*>(\d+\.\d+\.\d+\.\d+:\d+)</td>\s*<td>(HTTP|HTTPS)</td>",
                    body_html,
                    re.I,
                ):
                    add_proto_hp(m.group(2).lower(), m.group(1), tier)
            elif mode.startswith("fpw_"):
                proto = "https" if mode.endswith("_https") else "http"
                for tr in r.text.split("<tr")[1:]:
                    ip_m = re.search(r"(\d+\.\d+\.\d+\.\d+)", tr)
                    pm = re.search(r"port=(\d+)", tr, re.I) or re.search(r"<td[^>]*>\s*(\d{2,5})\s*</td>", tr)
                    if ip_m and pm:
                        add_proto_hp(proto, f"{ip_m.group(1)}:{pm.group(1)}", tier)
        except Exception:
            pass

    tier1_sources = [
        ("https://raw.githubusercontent.com/hproxy-com/free-proxy-list/main/by-country/GB.txt", "country_multi_txt"),
        ("https://raw.githubusercontent.com/hproxy-com/free-proxy-list/main/by-country/IE.txt", "country_multi_txt"),
        ("https://raw.githubusercontent.com/ClearProxy/checked-proxy-list/main/http/raw/country/GB.txt", "txt_http"),
        ("https://raw.githubusercontent.com/ClearProxy/checked-proxy-list/main/http/raw/country/IE.txt", "txt_http"),
        ("https://raw.githubusercontent.com/ClearProxy/checked-proxy-list/main/socks5/raw/country/GB.txt", "txt_socks5"),
        ("https://raw.githubusercontent.com/ClearProxy/checked-proxy-list/main/socks5/raw/country/IE.txt", "txt_socks5"),
        ("https://raw.githubusercontent.com/ClearProxy/checked-proxy-list/main/socks4/raw/country/GB.txt", "txt_socks4"),
        ("https://raw.githubusercontent.com/ClearProxy/checked-proxy-list/main/socks4/raw/country/IE.txt", "txt_socks4"),
        ("https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/countries/GB/data.json", "proxifly_json"),
        ("https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/GB/data.txt", "txt"),
        ("https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/countries/IE/data.json", "proxifly_json"),
        ("https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/countries/IE/data.txt", "txt"),
        ("https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/https/data.json", "proxifly_proto_gb_ie"),
        ("https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/http/data.json", "proxifly_proto_gb_ie"),
        ("https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/socks5/data.json", "proxifly_proto_gb_ie"),
        ("https://proxylist.geonode.com/api/proxy-list?limit=300&page=1&sort_by=lastChecked&sort_type=desc&country=GB&protocols=http%2Chttps%2Csocks5", "geonode"),
        ("https://proxylist.geonode.com/api/proxy-list?limit=150&page=1&sort_by=lastChecked&sort_type=desc&country=IE&protocols=http%2Chttps%2Csocks5", "geonode"),
        ("https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&country=gb,ie&proxy_format=protocolipport&format=text&timeout=8000", "txt"),
        ("https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&country=gb,ie&format=json", "ps_v4_json"),
        ("https://api.proxyscrape.com/v3/free-proxy-list/get?request=displayproxies&country=gb,ie", "ps_v3"),
        ("https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=10000&country=GB,IE", "txt_http"),
        ("https://api.proxyscrape.com/v2/?request=displayproxies&protocol=socks5&timeout=10000&country=GB,IE", "txt_socks5"),
        ("https://raw.githubusercontent.com/iplocate/free-proxy-list/main/countries/GB/proxies.txt", "txt"),
        ("https://raw.githubusercontent.com/iplocate/free-proxy-list/main/countries/IE/proxies.txt", "txt"),
        ("https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/proxylist.json", "vakhov_json"),
        ("https://raw.githubusercontent.com/monosans/proxy-list/main/proxies.json", "monosans_json"),
        ("https://raw.githubusercontent.com/proxy-free/free-proxy-list/main/proxies.json", "proxyfree_json"),
        ("https://api.lumiproxy.com/web_v1/free-proxy/list?page_size=60&page=1&country_code=GB", "lumiproxy_json"),
        ("https://api.lumiproxy.com/web_v1/free-proxy/list?page_size=60&page=1&country_code=IE", "lumiproxy_json"),
        ("https://raw.githubusercontent.com/zloi-user/hideip.me/main/http.txt", "zloi_http"),
        ("https://raw.githubusercontent.com/zloi-user/hideip.me/main/https.txt", "zloi_https"),
        ("https://raw.githubusercontent.com/zloi-user/hideip.me/main/socks5.txt", "zloi_socks5"),
        ("https://raw.githubusercontent.com/zloi-user/hideip.me/main/connect.txt", "zloi_connect"),
        ("https://spys.me/proxy.txt", "spys"),
        ("https://spys.me/socks.txt", "spys_socks"),
        ("https://www.proxynova.com/proxy-server-list/country-gb/", "proxynova"),
        ("https://www.proxynova.com/proxy-server-list/country-ie/", "proxynova"),
        ("https://free-proxy-list.net/uk-proxy.html", "fpl_uk"),
        ("https://freeproxyupdate.com/united-kingdom-uk", "fpu_html"),
        ("https://freeproxyupdate.com/ireland-ie", "fpu_html"),
        ("https://www.freeproxy.world/?type=http&country=GB&page=1", "fpw_http"),
        ("https://www.freeproxy.world/?type=https&country=GB&page=1", "fpw_https"),
        ("https://www.freeproxy.world/?type=http&country=IE&page=1", "fpw_http"),
        ("https://www.proxy-list.download/api/v1/get?type=http&country=GB", "txt_http"),
        ("https://www.proxy-list.download/api/v1/get?type=https&country=GB", "txt_https"),
        ("https://www.proxy-list.download/api/v1/get?type=http&country=IE", "txt_http"),
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=18) as src_pool:
        list(src_pool.map(lambda s: fetch_src(s[0], s[1], 1), tier1_sources))

    def interleave_by_ip(hps: list[str], max_per_ip: int) -> list[str]:
        by_ip: dict[str, list[str]] = {}
        for hp in hps:
            ip = hp.split(":")[0]
            arr = by_ip.setdefault(ip, [])
            if len(arr) < max_per_ip:
                arr.append(hp)
        out: list[str] = []
        for rnd in range(max_per_ip):
            for arr in by_ip.values():
                if rnd < len(arr):
                    out.append(arr[rnd])
        return out

    def probe_tier_and_score(hps: list[str], tcp_workers: int, tcp_to: float, url_lim: int) -> list[str]:
        with concurrent.futures.ThreadPoolExecutor(max_workers=tcp_workers) as tcp_pool:
            tcp_alive = [hp for hp in tcp_pool.map(lambda hp: _tcp_probe_host_port(hp, tcp_to), hps) if hp]
        ordered: list[str] = []
        for hp in tcp_alive:
            protos = by_hp.get(hp) or set()
            for pr in ("https", "http", "socks5", "socks4"):
                if pr in protos:
                    u = f"{pr}://{hp}"
                    if _has_any_uncooled_odeon_host(u):
                        ordered.append(u)
        ordered = ordered[:url_lim]
        with concurrent.futures.ThreadPoolExecutor(max_workers=45) as pool:
            return [p for p in pool.map(probe_both_hosts, ordered) if p]

    tier1_all_hps = sorted(
        [
            hp
            for hp in list(by_hp.keys())
            if hp_tier.get(hp, 2) <= 1 and _has_any_uncooled_odeon_host(f"{next(iter(by_hp[hp]), 'http')}://{hp}")
        ],
        key=lambda hp: 0 if "https" in (by_hp.get(hp) or set()) else 1,
    )
    tier1_hps = interleave_by_ip(tier1_all_hps, 3)[:750]
    tier1_healthy = probe_tier_and_score(tier1_hps, 42, 1.5, 360)
    combined_healthy = dedupe_by_exit_ip([*quick_healthy, *tier1_healthy])
    _odeon_log("info", "proxy", f"Tier 1 ({len(tier1_hps)} candidates) yielded {len(combined_healthy)} healthy exit IPs")

    if len(combined_healthy) < 12:
        _odeon_log("info", "proxy", "Expanding to Tier 2 European/NA CDN, API & CIDR-filtered proxy lists...")
        eu_sources = [
            (f"https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/countries/{cc}/data.json", "proxifly_json", 2)
            for cc in ("DE", "SE", "FI", "NL", "FR", "NO", "DK", "PL", "CH", "AT", "IT", "ES", "BE", "PT", "CZ", "RO", "HU", "GR", "US", "CA")
        ]
        tier2_sources = [
            *eu_sources,
            ("https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&proxy_format=protocolipport&format=json&timeout=6000&country=de,nl,fr,es,it,pl,se,fi,no,dk,ch,at,be,cz,pt,us,ca", "ps_v4_json", 2),
            ("https://proxylist.geonode.com/api/proxy-list?limit=500&page=1&sort_by=lastChecked&sort_type=desc&protocols=http%2Chttps%2Csocks5", "geonode", 2),
            ("https://proxylist.geonode.com/api/proxy-list?limit=500&page=2&sort_by=lastChecked&sort_type=desc&protocols=http%2Chttps%2Csocks5", "geonode", 2),
            ("https://api.lumiproxy.com/web_v1/free-proxy/list?page_size=100&page=1", "lumiproxy_json", 2),
            ("https://api.lumiproxy.com/web_v1/free-proxy/list?page_size=100&page=2", "lumiproxy_json", 2),
            ("https://raw.githubusercontent.com/stormsia/proxy-list/main/proxies.json", "stormsia_json", 2),
            ("https://www.sslproxies.org/", "html_table_eu", 2),
            ("https://free-proxy-list.net/", "html_table_eu", 2),
            ("https://www.us-proxy.org/", "html_table_eu", 2),
            ("https://raw.githubusercontent.com/iplocate/free-proxy-list/main/protocols/https.txt", "raw_proto_https", 2),
            ("https://raw.githubusercontent.com/stormsia/proxy-list/main/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/stormsia/proxy-list/main/socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/r00tee/Proxy-List/main/Https.txt", "raw_proto_https", 2),
            ("https://raw.githubusercontent.com/r00tee/Proxy-List/main/Socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/fyvri/fresh-proxy-list/archive/storage/classic/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/fyvri/fresh-proxy-list/archive/storage/classic/https.txt", "raw_proto_https", 2),
            ("https://raw.githubusercontent.com/fyvri/fresh-proxy-list/archive/storage/classic/socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/Skillter/ProxyGather/master/proxies/working-proxies-http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/Skillter/ProxyGather/master/proxies/working-proxies-socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/prxchk/proxy-list/main/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/prxchk/proxy-list/main/socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/proxy-free/free-proxy-list/main/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/proxy-free/free-proxy-list/main/socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/https.txt", "raw_proto_https", 2),
            ("https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/dpangestuw/Free-Proxy/main/http_proxies.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/dpangestuw/Free-Proxy/main/socks5_proxies.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/komutan234/Proxy-List-Free/main/proxies/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/komutan234/Proxy-List-Free/main/proxies/socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/elliottophellia/yakumo/master/results/http/global/http_checked.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/elliottophellia/yakumo/master/results/socks5/global/socks5_checked.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/rdavydov/proxy-list/main/proxies/socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/TheSpeedX/SOCKS-List/master/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/TheSpeedX/SOCKS-List/master/socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-https.txt", "raw_proto_https", 2),
            ("https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/ProxyScraper/ProxyScraper/main/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/ProxyScraper/ProxyScraper/main/socks5.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/sunny9577/proxy-scraper/master/generated/http_proxies.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/databay-labs/free-proxy-list/master/https.txt", "raw_proto_https", 2),
            ("https://raw.githubusercontent.com/ErcinDedeoglu/proxies/main/proxies/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/ErcinDedeoglu/proxies/main/proxies/https.txt", "raw_proto_https", 2),
            ("https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/master/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/Zaeem20/FREE_PROXIES_LIST/master/https.txt", "raw_proto_https", 2),
            ("https://raw.githubusercontent.com/hookzof/socks5_list/master/proxy.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/MuRongPIG/Proxy-Master/main/http.txt", "raw_proto_http", 2),
            ("https://raw.githubusercontent.com/roosterkid/openproxylist/main/HTTPS_RAW.txt", "raw_proto_https", 2),
            ("https://raw.githubusercontent.com/roosterkid/openproxylist/main/SOCKS5_RAW.txt", "raw_proto_socks5", 2),
            ("https://raw.githubusercontent.com/wiki/gfpcom/free-proxy-list/lists/http.txt", "raw_proto_http", 3),
            ("https://raw.githubusercontent.com/wiki/gfpcom/free-proxy-list/lists/https.txt", "raw_proto_https", 3),
            ("https://raw.githubusercontent.com/wiki/gfpcom/free-proxy-list/lists/socks5.txt", "raw_proto_socks5", 3),
        ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as src_pool:
            list(src_pool.map(lambda s: fetch_src(s[0], s[1], s[2]), tier2_sources))

        seen_tier1 = set(tier1_hps)
        tier2_sorted = sorted(
            [hp for hp in by_hp if hp not in seen_tier1],
            key=lambda hp: hp_tier.get(hp, 2) * 2 + (0 if "https" in (by_hp.get(hp) or set()) else 1),
        )
        subnet_cnt: dict[str, int] = {}
        diverse_tier2: list[str] = []
        for hp in tier2_sorted:
            sub = ".".join(hp.split(".")[:3])
            if subnet_cnt.get(sub, 0) < 6:
                subnet_cnt[sub] = subnet_cnt.get(sub, 0) + 1
                diverse_tier2.append(hp)
        tier2_healthy = probe_tier_and_score(interleave_by_ip(diverse_tier2, 2)[:1500], 42, 1.5, 520)
        combined_healthy = dedupe_by_exit_ip([*combined_healthy, *tier2_healthy])
        _odeon_log("info", "proxy", f"Tier 2 scan complete: {len(combined_healthy)} total unique exit IPs ready")

    _ODEON_UK_SEAT_PROXIES_CACHE["empty_until"] = 0.0 if combined_healthy else (time.time() + 45.0)
    _ODEON_UK_SEAT_PROXIES_CACHE["proxies"] = combined_healthy
    _ODEON_UK_SEAT_PROXIES_CACHE["expires"] = time.time() + 600
    _write_odeon_uk_seat_proxy_disk(combined_healthy)
    return combined_healthy, sample_payload["data"]


def _extract_odeon_uk_spoken_langs(
    attr_ids: list[str], attr_by_id: dict[str, Any], film_title: str
) -> list[str]:
    langs: list[str] = []
    for aid in attr_ids:
        a = attr_by_id.get(aid)
        if not a:
            continue
        short_n = ((a.get("shortName") or {}).get("text") or "").strip()
        name_obj = a.get("name") or {}
        raw_name = (
            next(
                (t.get("text") for t in (name_obj.get("translations") or []) if (t.get("languageTag") or "").startswith("en") and t.get("text")),
                None,
            )
            or name_obj.get("text")
            or ""
        )
        is_audio = bool(
            re.search(r"\((?:audio|sub)\)", raw_name, re.I)
            or (short_n.endswith("A") and short_n[:-1].lower() in INDIAN_LANGUAGES)
        )
        if not is_audio and raw_name.lower().strip() not in INDIAN_LANGUAGES:
            continue
        cleaned = re.sub(r"\s*\((?:audio|sub|subtitles?)\)\s*", "", raw_name, flags=re.I).strip()
        if cleaned and cleaned not in langs:
            langs.append(cleaned)

    for m in re.findall(r"\b(Hindi|Tamil|Telugu|Malayalam|Punjabi|Kannada|Bengali|Marathi|Gujarati|Urdu)\b", film_title, re.I):
        cap = m.capitalize()
        if cap not in langs:
            langs.append(cap)
    return langs




# ─── ODEON UK title matching & format extraction ───────────────────────────
_ODN_LANG_WORD_RE = re.compile(
    r"\b(hindi|tamil|telugu|malayalam|punjabi|panjabi|kannada|bengali|marathi|gujarati|urdu|bhojpuri|odia|assamese)\b",
    re.I,
)
_ODN_TAG_PARENS_RE = re.compile(
    r"\s*[\(\[]\s*(?:hindi|tamil|telugu|malayalam|punjabi|panjabi|kannada|bengali|marathi|gujarati|urdu|"
    r"2d|3d|imax|isense|dolby|4dx|sub|subbed|subtitled|dub|dubbed|u|pg|12a|12|15|18|luxe|recliner|original|"
    r"h|t|te|ml|pa|eng|english)(?:\s*[/,-]?\s*(?:sub|subbed|subtitled|dub|dubbed|2d|3d|imax|isense|dolby|atmos|4dx))*\s*[\)\]]",
    re.I,
)
_ODN_FMT_WORDS_RE = re.compile(r"\b(IMAX|iSense|Dolby|Atmos|4DX|3D|2D|LUXE|Subtitled|Subtitles|Dubbed)\b", re.I)


def _odn_norm_lang(lang: str) -> str:
    l = (lang or "").strip().lower()
    if l == "panjabi":
        return "punjabi"
    if l == "tamili":
        return "tamil"
    if l == "malajalam":
        return "malayalam"
    return l


def _odn_extract_langs_from_text(text: str) -> Set[str]:
    return {_odn_norm_lang(m) for m in _ODN_LANG_WORD_RE.findall(text or "")}


def _odn_normalize_title(raw: str) -> str:
    t = (raw or "").strip()
    t = _ODN_TAG_PARENS_RE.sub(" ", t)
    t = t.replace("&", " and ")
    t = re.sub(r"\b(imax|isense|dolby\s*atmos|dolby\s*cinema|4dx|3d|2d)\b", " ", t, flags=re.I)
    t = re.sub(r"['’`]", "", t)
    t = re.sub(r"[^a-zA-Z0-9\s:]", " ", t)
    t = re.sub(r"\s+", " ", t).strip().lower()
    return t


def _odn_base_title(norm_title: str) -> str:
    parts = re.split(r"\s*[:\-]\s*", norm_title, maxsplit=1)
    return parts[0].strip() if parts else norm_title


def _odn_clean_cmp(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", (s or "").lower())).strip()


def _build_flicks_match_index(all_movies: Dict[str, Any]) -> List[Dict[str, Any]]:
    idx: List[Dict[str, Any]] = []
    for key, entry in all_movies.items():
        title = entry.get("title") or key
        slug = entry.get("slug") or ""
        slug_text = slug.replace("-", " ")
        norm = _odn_clean_cmp(_odn_normalize_title(title))
        base = _odn_clean_cmp(_odn_base_title(_odn_normalize_title(title)))
        slug_norm = _odn_clean_cmp(re.sub(r"\b(19|20)\d{2}\b$", "", slug_text))
        langs = _odn_extract_langs_from_text(f"{title} {slug_text}")
        # Remove trailing year tokens for loose compare
        norm_no_yr = re.sub(r"\s+(?:19|20)\d{2}$", "", norm).strip()
        idx.append({
            "key": key,
            "norm": norm_no_yr or norm,
            "base": base,
            "slug_norm": slug_norm,
            "langs": langs,
            "words": set((norm_no_yr or norm).split()),
        })
    return idx


def _match_odeon_film_to_movie_key(
    odeon_title: str,
    odeon_orig_title: str,
    odeon_langs: List[str],
    index_rows: List[Dict[str, Any]],
) -> Optional[str]:
    cand_langs = {_odn_norm_lang(l) for l in odeon_langs if _odn_norm_lang(l) in INDIAN_LANGUAGES}
    cand_langs |= _odn_extract_langs_from_text(f"{odeon_title} {odeon_orig_title}")

    cand_norms: List[str] = []
    cand_bases: List[str] = []
    for raw in (odeon_title, odeon_orig_title):
        if not raw:
            continue
        n = _odn_clean_cmp(_odn_normalize_title(raw))
        n = re.sub(r"\s+(?:19|20)\d{2}$", "", n).strip()
        b = _odn_clean_cmp(_odn_base_title(_odn_normalize_title(raw)))
        if n and n not in cand_norms:
            cand_norms.append(n)
        if b and b not in cand_bases:
            cand_bases.append(b)
    if not cand_norms:
        return None

    best_key: Optional[str] = None
    best_score = 0

    for row in index_rows:
        r_langs = row["langs"]
        # Prevent cross-language contamination (e.g. Hindi vs Tamil of same title)
        if r_langs and cand_langs and not (r_langs & cand_langs):
            continue
        lang_bonus = 10 if (r_langs and cand_langs and (r_langs & cand_langs)) else 0

        score = 0
        for cn in cand_norms:
            if cn == row["norm"] or (row["slug_norm"] and cn == row["slug_norm"]):
                score = max(score, 100 + lang_bonus)
        if score == 0:
            for cb in cand_bases:
                if len(cb) >= 4 and row["base"] and cb == row["base"]:
                    score = max(score, 85 + lang_bonus)
                elif len(cb) >= 4 and row["norm"] and cb == row["norm"]:
                    score = max(score, 85 + lang_bonus)
        if score == 0:
            for cn in cand_norms:
                rn = row["norm"]
                if not rn:
                    continue
                shorter, longer = (cn, rn) if len(cn) <= len(rn) else (rn, cn)
                s_words = shorter.split()
                if ((len(s_words) >= 2 and len(shorter) >= 6) or (len(s_words) == 1 and len(shorter) >= 7)):
                    if re.search(rf"(?:^|\s){re.escape(shorter)}(?:\s|$)", longer):
                        score = max(score, 70 + lang_bonus)

        if score > best_score:
            best_score = score
            best_key = row["key"]

    return best_key if best_score >= 70 else None


def _extract_odeon_uk_formats(
    attr_ids: List[str], attr_by_id: Dict[str, Any], langs: List[str], film_title: str
) -> List[str]:
    fmts: List[str] = []
    for l in langs:
        if l and l not in fmts:
            fmts.append(l)
    for aid in attr_ids:
        a = attr_by_id.get(aid)
        if not a:
            continue
        name_obj = a.get("name") or {}
        raw_name = (
            next(
                (t.get("text") for t in (name_obj.get("translations") or []) if (t.get("languageTag") or "").startswith("en") and t.get("text")),
                None,
            )
            or name_obj.get("text")
            or ""
        )
        for m in _ODN_FMT_WORDS_RE.findall(raw_name):
            lbl = "iSense" if m.lower() == "isense" else m.upper() if m.lower() in ("imax", "4dx", "3d", "2d", "luxe") else m.capitalize()
            if lbl not in fmts:
                fmts.append(lbl)
    for m in _ODN_FMT_WORDS_RE.findall(film_title or ""):
        lbl = "iSense" if m.lower() == "isense" else m.upper() if m.lower() in ("imax", "4dx", "3d", "2d", "luxe") else m.capitalize()
        if lbl not in fmts:
            fmts.append(lbl)
    return fmts


def _odn_slugify(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return s or "odeon-movie"


def enrich_odeon_into_movies(
    all_movies: Dict[str, Any],
    target_date: str,
    match_filter: Optional[str] = None,
    max_passes: int = 2,
    include_extra: bool = False,
) -> Dict[str, Any]:
    """Fetch ODEON UK live showtimes/seatmaps/prices once for target_date and merge into all_movies."""
    if not all_movies and not include_extra:
        return all_movies

    _odeon_log("info", "system", f"Loading ODEON UK OCAPI Turnstile session for {target_date}...")
    sess = get_odeon_uk_session(force_refresh=False)
    if not sess:
        _odeon_log("error", "system", "ODEON UK Turnstile auto-JWT unavailable — keeping existing Vue/CW/SH data")
        return all_movies

    rem_min = max(1, round((sess["exp"] - time.time()) / 60.0))
    _odeon_log("info", "system", f"OCAPI JWT ready ({rem_min}m remaining)")

    if _ODEON_UK_SITES_CACHE["uk_sites"] and time.time() < _ODEON_UK_SITES_CACHE["expires"]:
        uk_sites = _ODEON_UK_SITES_CACHE["uk_sites"]
    else:
        sites_resp = _odeon_uk_ocapi_get("/sites", timeout=10, preferred_host=ODEON_UK_OCAPI_BASE)
        all_sites = sites_resp.get("sites") or []
        uk_sites = [s for s in all_sites if not _is_odeon_ie_site(s)]
        if uk_sites:
            _ODEON_UK_SITES_CACHE["uk_sites"] = uk_sites
            _ODEON_UK_SITES_CACHE["expires"] = time.time() + 6 * 3600

    if not uk_sites:
        _odeon_log("warn", "schedule", "No ODEON UK sites returned")
        return all_movies

    site_query = "&".join(f"siteIds={urllib.parse.quote(s['id'])}" for s in uk_sites)
    st_resp = _odeon_uk_ocapi_get(f"/showtimes/by-business-date/{target_date}?{site_query}", timeout=15, preferred_host=ODEON_UK_OCAPI_BASE)
    raw_showtimes = st_resp.get("showtimes") or []
    rel = st_resp.get("relatedData") or {}

    uk_site_by_id: Dict[str, Dict[str, Any]] = {}
    for s in [*uk_sites, *(rel.get("sites") or [])]:
        if not _is_odeon_ie_site(s):
            uk_site_by_id[s["id"]] = s

    film_by_id = {f["id"]: f for f in (rel.get("films") or [])}
    attr_by_id = {a["id"]: a for a in (rel.get("attributes") or [])}

    index_rows = _build_flicks_match_index(all_movies)
    mf_low = (match_filter or "").strip().lower()

    # Track already-mapped ODEON showtime IDs from prior merged files so Retry Left never loses or re-fetches them
    prior_mapped_ids: Set[str] = set()
    for m_entry in all_movies.values():
        for sh in ((m_entry.get("odeon") or {}).get("showtimes") or []):
            sid = _show_key(sh)
            if sid and ((sh.get("seats") or {}).get("total", 0) > 0):
                prior_mapped_ids.add(sid)

    matched_items: List[Tuple[Dict[str, Any], str, str, List[str], List[str], bool]] = []
    # tuple: (st_dict, movie_key, odeon_title, langs, formats, is_extra_indian)
    for st in raw_showtimes:
        site_id = st.get("siteId")
        if site_id not in uk_site_by_id:
            continue
        film = film_by_id.get(st.get("filmId")) or {}
        title_obj = film.get("title") or {}
        title = title_obj.get("text") or st.get("filmId") or ""
        orig_title = next(
            (t.get("text") for t in (title_obj.get("translations") or []) if (t.get("languageTag") or "").startswith("en") and t.get("text")),
            title,
        ) or title
        langs = _extract_odeon_uk_spoken_langs(st.get("attributeIds") or [], attr_by_id, title)
        indian = is_indian_movie(title=title, original_title=orig_title, languages=langs)
        if mf_low and mf_low not in title.lower():
            # still check matched movie_key below
            pass
        m_key = _match_odeon_film_to_movie_key(title, orig_title, langs, index_rows)
        is_extra = False
        if m_key is None:
            if include_extra and indian and (not mf_low or mf_low in title.lower()):
                m_key = title
                is_extra = True
            else:
                continue
        elif mf_low and mf_low not in m_key.lower() and mf_low not in (all_movies[m_key].get("slug") or "").lower() and mf_low not in title.lower():
            continue
        fmts = _extract_odeon_uk_formats(st.get("attributeIds") or [], attr_by_id, langs, title)
        matched_items.append((st, m_key, title, langs, fmts, is_extra))

    # Interleave across movies so every matched title gets coverage even under proxy pacing
    by_movie: Dict[str, List[Tuple[Dict[str, Any], str, str, List[str], List[str], bool]]] = {}
    for it in matched_items:
        by_movie.setdefault(it[1], []).append(it)
    queues = list(by_movie.values())
    ordered: List[Tuple[Dict[str, Any], str, str, List[str], List[str], bool]] = []
    q_idx = 0
    while True:
        added = False
        for q in queues:
            if q_idx < len(q):
                ordered.append(q[q_idx])
                added = True
        if not added:
            break
        q_idx += 1

    uk_raw_cnt = sum(1 for st in raw_showtimes if st.get("siteId") in uk_site_by_id)
    _odeon_log(
        "info",
        "schedule",
        f"ODEON UK {target_date}: {uk_raw_cnt} total shows across {len(uk_sites)} cinemas -> {len(ordered)} matched across {len(by_movie)} movie(s) ({len(prior_mapped_ids)} previously mapped)",
    )
    if not ordered:
        return all_movies

    to_process = ordered[:240]

    # 1. Fetch live GBP ticket prices via general proxies
    price_map: Dict[str, Optional[float]] = {}
    price_misses = []
    now_s = time.time()
    for it in to_process:
        sid = it[0]["id"]
        hit = _ODEON_UK_PRICE_CACHE.get(sid)
        if hit and ODEON_USE_CACHE and now_s < hit[0]:
            price_map[sid] = hit[1]
        elif sid not in prior_mapped_ids:
            price_misses.append(it)

    def _fetch_price_one(item):
        sid = item[0]["id"]
        tprice: Optional[float] = None
        try:
            tp_resp = _odeon_uk_ocapi_get(f"/showtimes/{urllib.parse.quote(sid)}/ticket-prices", timeout=7, preferred_host=ODEON_UK_OCAPI_BASE)
            type_by_id = {t["id"]: t for t in ((tp_resp.get("relatedData") or {}).get("ticketTypes") or [])}
            adult_cands: List[Tuple[int, float]] = []
            fallback_price: Optional[float] = None
            for p in tp_resp.get("ticketPrices") or []:
                val = (p.get("price") or {}).get("valueIncludingTax")
                if not isinstance(val, (int, float)) or val <= 0:
                    continue
                if (p.get("restrictions") or []) or p.get("discountId"):
                    continue
                tt = type_by_id.get(p.get("ticketTypeId")) or {}
                if tt.get("isRestrictedToMembers"):
                    continue
                if fallback_price is None:
                    fallback_price = float(val)
                if not tt.get("isChildTicket"):
                    desc = (tt.get("description") or {}).get("text") or ""
                    is_adult = bool(re.search(r"\badult\b|standard|regular|saver", desc, re.I))
                    prio = (0 if is_adult else 100) + int(p.get("displayPriority") or 50)
                    adult_cands.append((prio, float(val)))
            if adult_cands:
                adult_cands.sort(key=lambda x: x[0])
                tprice = adult_cands[0][1]
            else:
                tprice = fallback_price
            if tprice is not None:
                _ODEON_UK_PRICE_CACHE[sid] = (time.time() + 1800, tprice)
        except Exception:
            pass
        return sid, tprice

    if price_misses:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as price_pool:
            for sid, tp in price_pool.map(_fetch_price_one, price_misses):
                price_map[sid] = tp

    # 2. Multi-pass seatmap enrichment with Retry Left
    if ODEON_USE_CACHE:
        _load_odeon_uk_avail_disk()
    avail_map: Dict[str, Tuple[Dict[str, Any], bool, int]] = {}
    stale_fallback_map: Dict[str, Tuple[Dict[str, Any], int]] = {}
    avail_updated_disk = False

    def _show_label(it) -> str:
        st, m_key, _, _, _, _ = it
        site = uk_site_by_id.get(st.get("siteId") or "") or {}
        sname = (site.get("name") or {}).get("text") or "ODEON UK"
        t_str = ((st.get("schedule") or {}).get("startsAt") or "")[11:16] or "00:00"
        return f"{sname if sname.startswith('ODEON') else 'ODEON ' + sname} · {m_key} ({t_str})"

    total_passes = max(1, min(4, int(max_passes)))
    for pass_num in range(1, total_passes + 1):
        now_s = time.time()
        avail_misses = []
        preserved_cnt = 0
        for it in to_process:
            sid = it[0]["id"]
            if sid in avail_map:
                preserved_cnt += 1
                continue
            if sid in prior_mapped_ids:
                preserved_cnt += 1
                continue
            if ODEON_USE_CACHE:
                hit = _ODEON_UK_AVAIL_CACHE.get(sid)
                if hit and (now_s - hit[1]) < ODEON_AVAIL_STALE_FALLBACK_SEC:
                    age_min = max(0, round((now_s - hit[1]) / 60.0))
                    if now_s < hit[0]:
                        avail_map[sid] = (hit[2], False, age_min)
                        preserved_cnt += 1
                        continue
                    stale_fallback_map[sid] = (hit[2], age_min)
            avail_misses.append(it)

        if not avail_misses:
            _odeon_log("ok", "retry", f"All {len(to_process)} matched ODEON UK shows mapped or preserved")
            break

        if pass_num > 1:
            _odeon_log("info", "retry", f"ODEON Pass {pass_num}/{total_passes}: retrying {len(avail_misses)} unmapped show(s) ({preserved_cnt} preserved)")
            time.sleep(2.0)
        else:
            _odeon_log("info", "seatmap", f"ODEON seatmap queue: {len(avail_misses)} to fetch · {preserved_cnt} preserved")

        sample_item = avail_misses[0]
        sample_id = sample_item[0]["id"]
        seat_proxies, sample_data = _get_odeon_uk_seat_avail_proxies(
            sess["token"], sample_id, ODEON_UK_OCAPI_BASE, bypass_empty_cooldown=(pass_num > 1 or bool(prior_mapped_ids))
        )
        seat_proxies = [p for p in seat_proxies if _has_any_uncooled_odeon_host(p)]
        if sample_data:
            now_s = time.time()
            avail_map[sample_id] = (sample_data, False, 0)
            _ODEON_UK_AVAIL_CACHE[sample_id] = (now_s + ODEON_AVAIL_FRESH_SEC, now_s, sample_data)
            avail_updated_disk = True
            entries = sample_data.get("seatAvailabilities") or []
            av_c = sum(1 for e in entries if e.get("status") == "Available")
            sd_c = sum(1 for e in entries if e.get("status") in ("Sold", "Unavailable", "Reserved", "Occupied"))
            _odeon_log("ok", "seatmap", f"{_show_label(sample_item)} -> Mapped {sd_c}/{av_c + sd_c} seats (proxy probe)")

        remaining_misses = [it for it in avail_misses if it[0]["id"] not in avail_map]
        if remaining_misses and not seat_proxies:
            _odeon_log("error", "proxy", f"0 uncooled exit IPs ready ({len(remaining_misses)} ODEON shows left)")
            continue

        if remaining_misses and seat_proxies:
            global _ODEON_SEAT_RUN_SEQ
            run_offset = _ODEON_SEAT_RUN_SEQ
            _ODEON_SEAT_RUN_SEQ += 1
            active_proxies = list(seat_proxies)
            proxy_lock = threading.Lock()
            active_lane_count = sum(
                sum(1 for h in ODEON_OCAPI_HOSTS if not _is_odeon_uk_proxy_cooled(p, h))
                for p in active_proxies
            )
            max_probes = min(35, len(remaining_misses)) if active_lane_count <= 1 else min(len(remaining_misses), max(60, active_lane_count * 16))
            probes_to_run = remaining_misses[:max_probes]
            workers_cnt = 2 if active_lane_count <= 1 else min(8, max(2, len(active_proxies)))
            gap_sec = 0.24 if len(active_proxies) <= 1 else 0.09
            cursor_idx = {"i": 0}

            _odeon_log("info", "seatmap", f"Probing {len(probes_to_run)} ODEON seatmaps across {len(active_proxies)} IPs ({active_lane_count} Cloudflare lanes)...")

            def _seat_worker(w_idx: int) -> None:
                nonlocal avail_updated_disk
                if w_idx > 0:
                    time.sleep(w_idx * 0.08)
                while True:
                    with proxy_lock:
                        if cursor_idx["i"] >= len(probes_to_run) or not active_proxies:
                            return
                        my_idx = cursor_idx["i"]
                        cursor_idx["i"] += 1
                        cur_len = len(active_proxies)
                    item = probes_to_run[my_idx]
                    st_id = item[0]["id"]
                    prefer_ie = ((my_idx + run_offset) % 2 == 1)
                    hosts_for_show = (
                        (ODEON_IE_OCAPI_BASE, ODEON_UK_OCAPI_BASE)
                        if prefer_ie
                        else (ODEON_UK_OCAPI_BASE, ODEON_IE_OCAPI_BASE)
                    )
                    fetched = False
                    last_reason = "All proxies cooled/timeout"
                    for tries in range(6):
                        if fetched:
                            break
                        with proxy_lock:
                            if not active_proxies:
                                break
                            px = active_proxies[(my_idx + run_offset + w_idx + tries) % len(active_proxies)]
                            if not _has_any_uncooled_odeon_host(px):
                                active_proxies[:] = [p for p in active_proxies if p != px]
                                continue
                        for host_base in hosts_for_show:
                            if _is_odeon_uk_proxy_cooled(px, host_base):
                                continue
                            av_url = _odeon_seat_avail_url(host_base, st_id, my_idx + tries)
                            hdrs = _odeon_rotating_headers(host_base, sess["token"], my_idx + tries)
                            h_short = ".ie" if ".ie" in host_base else ".co.uk"
                            px_ip = _extract_odeon_proxy_ip(px)
                            t0 = time.time()
                            try:
                                code, _, text, ra = _http_via_proxy_ex(av_url, px, headers=hdrs, timeout=7)
                                if code == 200 and "seatAvailabilities" in text:
                                    parsed = json.loads(text)
                                    with proxy_lock:
                                        now_in = time.time()
                                        avail_map[st_id] = (parsed, False, 0)
                                        _ODEON_UK_AVAIL_CACHE[st_id] = (now_in + ODEON_AVAIL_FRESH_SEC, now_in, parsed)
                                        avail_updated_disk = True
                                    fetched = True
                                    entries = parsed.get("seatAvailabilities") or []
                                    av_c = sum(1 for e in entries if e.get("status") == "Available")
                                    sd_c = sum(1 for e in entries if e.get("status") in ("Sold", "Unavailable", "Reserved", "Occupied"))
                                    pr_val = price_map.get(st_id)
                                    pr_txt = f" (£{pr_val:.2f})" if pr_val is not None else ""
                                    _odeon_log("ok", "seatmap", f"{_show_label(item)} -> {sd_c}/{av_c + sd_c} sold{pr_txt} via {h_short} [{px_ip}] {int((time.time() - t0) * 1000)}ms")
                                    break
                                if code == 429:
                                    sec = ra or 300
                                    last_reason = f"HTTP 429 on {h_short} [{px_ip}]"
                                    _cool_odeon_uk_proxy(px, sec, host_base, "ip")
                                elif code == 403:
                                    last_reason = f"HTTP 403 on {h_short} [{px_ip}]"
                                    _cool_odeon_uk_proxy(px, 600, host_base, "ip")
                                else:
                                    last_reason = f"HTTP {code} on {h_short} [{px_ip}]"
                                    _cool_odeon_uk_proxy(px, 120, host_base, "url")
                            except Exception as exc:
                                last_reason = f"{type(exc).__name__} on {h_short} [{px_ip}]"
                                _cool_odeon_uk_proxy(px, 120, host_base, "url")
                            if not _has_any_uncooled_odeon_host(px):
                                with proxy_lock:
                                    active_proxies[:] = [p for p in active_proxies if p != px]
                                    _ODEON_UK_SEAT_PROXIES_CACHE["proxies"] = [
                                        p for p in _ODEON_UK_SEAT_PROXIES_CACHE["proxies"] if p != px
                                    ]
                                    if not _ODEON_UK_SEAT_PROXIES_CACHE["proxies"]:
                                        _ODEON_UK_SEAT_PROXIES_CACHE["expires"] = 0.0
                                break
                    if not fetched:
                        _odeon_log("error", "seatmap", f"{_show_label(item)} -> failed ({last_reason})")
                    if fetched and cur_len > 0:
                        time.sleep(gap_sec)

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers_cnt) as sp:
                list(sp.map(_seat_worker, range(workers_cnt)))
            _write_odeon_uk_seat_proxy_disk(active_proxies)

    if avail_updated_disk:
        _write_odeon_uk_avail_disk()

    for it in to_process:
        sid = it[0]["id"]
        if sid not in avail_map and sid not in prior_mapped_ids and sid in stale_fallback_map:
            pl, age_m = stale_fallback_map[sid]
            avail_map[sid] = (pl, True, age_m)

    # 3. Build ODEON showtime dicts matching exact Vue/CW/Showcase schema and merge into all_movies
    fresh_by_movie: Dict[str, List[Dict[str, Any]]] = {}
    for it in to_process:
        st, m_key, _odeon_title, _langs, fmts, is_extra = it
        sid = st["id"]
        av_entry = avail_map.get(sid)
        av_resp = av_entry[0] if av_entry else None
        if not av_resp or not av_resp.get("seatAvailabilities"):
            continue
        avail = sold = 0
        for entry in av_resp.get("seatAvailabilities") or []:
            s_val = str(entry.get("status") or "")
            if s_val == "Available":
                avail += 1
            elif s_val in ("Sold", "Unavailable", "Reserved", "Occupied"):
                sold += 1
        total = avail + sold
        if total <= 0:
            continue

        site = uk_site_by_id.get(st.get("siteId") or "") or {}
        site_label = (site.get("name") or {}).get("text") or "ODEON UK"
        theater_name = site_label if site_label.startswith("ODEON") else f"ODEON {site_label}"
        starts_at = ((st.get("schedule") or {}).get("startsAt")) or f"{target_date}T00:00:00"
        time_local = starts_at[11:16] or "00:00"

        existing_movie = all_movies.get(m_key) or {}
        vue_atp = (existing_movie.get("vue") or {}).get("atp", 0.0) or 0.0
        est_odn_atp = (vue_atp * 1.15) if vue_atp > 0 else 8.50

        sh_dict: Dict[str, Any] = {
            "cinema": theater_name,
            "cinema_id": str(st.get("siteId") or ""),
            "time": time_local,
            "formats": fmts,
            "showtime_id": sid,
            "seats": {"sold": sold, "total": total, "available": avail},
            "source": "fresh",
        }
        tp = price_map.get(sid)
        if tp is not None and tp > 0:
            sh_dict["price"] = round(float(tp), 2)
        else:
            sh_dict["estimated_price"] = round(est_odn_atp, 2)

        fresh_by_movie.setdefault(m_key, []).append(sh_dict)

    total_fresh_shows = sum(len(v) for v in fresh_by_movie.values())
    for m_key, fresh_shows in fresh_by_movie.items():
        if m_key not in all_movies:
            if not include_extra:
                continue
            empty_chain = _recompute_chain([])
            all_movies[m_key] = {
                "slug": _odn_slugify(m_key),
                "title": m_key,
                "vue": empty_chain,
                "cineworld": _recompute_chain([]),
                "showcase": _recompute_chain([]),
                "odeon": _recompute_chain([]),
                "thelight": _recompute_chain([]),
                "reel": _recompute_chain([]),
                "omniplex": _recompute_chain([]),
                "combined": _combine_chain_totals(empty_chain),
            }
        m_obj = all_movies[m_key]
        v = m_obj.get("vue") or _recompute_chain([])
        c = m_obj.get("cineworld") or _recompute_chain([])
        s = m_obj.get("showcase") or _recompute_chain([])
        o_prev = m_obj.get("odeon") or _recompute_chain([])
        o_fresh = _recompute_chain(fresh_shows)
        o_merged = _merge_chain(o_prev, o_fresh)
        tl = m_obj.get("thelight") or _recompute_chain([])
        rl = m_obj.get("reel") or _recompute_chain([])
        om = m_obj.get("omniplex") or _recompute_chain([])
        m_obj["vue"] = v
        m_obj["cineworld"] = c
        m_obj["showcase"] = s
        m_obj["odeon"] = o_merged
        m_obj["thelight"] = tl
        m_obj["reel"] = rl
        m_obj["omniplex"] = om
        m_obj["combined"] = _combine_chain_totals(v, c, s, o_merged, tl, rl, om)

    _odeon_log("ok", "summary", f"ODEON UK merged: {total_fresh_shows} fresh seatmap(s) across {len(fresh_by_movie)} movie(s) ({len(prior_mapped_ids)} prior preserved)")
    return all_movies



# ---------------------------------------------------------------------------
# THE LIGHT (14) + REEL (16) + OMNIPLEX UK (22) — PURE STDLIB ENGINE
# Proven scraper engine reused from standalone uk_trio (no Cloudflare/proxies).
# ---------------------------------------------------------------------------

ALL_CHAIN_KEYS = ("cineworld", "vue", "showcase", "odeon", "thelight", "reel", "omniplex")
ALL_CHAIN_NAMES = ["Cineworld", "Vue", "Showcase", "ODEON", "The Light", "Reel", "Omniplex"]

_trio_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_trio_DEFAULT_HEADERS = {
    "User-Agent": _trio_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "en-GB,en;q=0.9",
}

_trio_PRINT_LOCK = threading.Lock()


def _trio_log(level: str, tag: str, message: str) -> None:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S")
    lvl = f"{level:<5}"
    t = f"{tag:<9}"
    with _trio_PRINT_LOCK:
        print(f"[{ts}] [{lvl}] [{t}] {message}", flush=True)


class _trio_HttpResponse:
    def __init__(self, status_code: int, url: str, body: bytes) -> None:
        self.status_code = status_code
        self.url = url
        self._body = body
        self.text = body.decode("utf-8", "ignore")

    def json(self) -> Any:
        return json.loads(self.text)


class _trio_CookieBag:
    def __init__(self, jar: http.cookiejar.CookieJar) -> None:
        self._jar = jar

    def get(self, name: str, default: str = "") -> str:
        for c in self._jar:
            if c.name == name:
                return c.value
        return default

    def set(self, name: str, value: str, domain: str = "") -> None:
        cookie = http.cookiejar.Cookie(
            version=0,
            name=name,
            value=value,
            port=None,
            port_specified=False,
            domain=domain,
            domain_specified=bool(domain),
            domain_initial_dot=domain.startswith("."),
            path="/",
            path_specified=True,
            secure=True,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
        self._jar.set_cookie(cookie)


class _trio_HttpSession:
    """Zero-dependency HTTP session with cookie jar and transient retries."""

    def __init__(self, timeout: int = 20, retries: int = 2) -> None:
        self.timeout = timeout
        self.retries = retries
        self._jar = http.cookiejar.CookieJar()
        self.cookies = _trio_CookieBag(self._jar)
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._jar))
        self.headers: Dict[str, str] = dict(_trio_DEFAULT_HEADERS)

    def _request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
    ) -> _trio_HttpResponse:
        hdrs = dict(self.headers)
        if headers:
            hdrs.update(headers)
        payload_bytes: Optional[bytes] = None
        if json_body is not None:
            payload_bytes = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json; charset=UTF-8")
        elif data is not None:
            payload_bytes = urllib.parse.urlencode(data).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")

        last_exc: Optional[Exception] = None
        eff_timeout = timeout or self.timeout
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, data=payload_bytes, headers=hdrs, method=method)
            try:
                with self._opener.open(req, timeout=eff_timeout) as resp:
                    return _trio_HttpResponse(resp.status, resp.geturl(), resp.read())
            except urllib.error.HTTPError as e:
                body = e.read() if e.fp else b""
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                return _trio_HttpResponse(e.code, e.geturl(), body)
            except Exception as e:
                last_exc = e
                if attempt < self.retries:
                    time.sleep(0.6 * (attempt + 1))
                    continue
        if last_exc:
            raise last_exc
        raise RuntimeError(f"Request failed: {url}")

    def get(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
    ) -> _trio_HttpResponse:
        return self._request("GET", url, headers=headers, timeout=timeout)

    def post(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Dict[str, Any]] = None,
        json: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
    ) -> _trio_HttpResponse:
        return self._request("POST", url, headers=headers, data=data, json_body=json, timeout=timeout)


def _trio_make_session(timeout: int = 20) -> _trio_HttpSession:
    return _trio_HttpSession(timeout=timeout, retries=2)


# ---------------------------------------------------------------------------
# Indian Movie Detection
# ---------------------------------------------------------------------------

_trio_INDIAN_LANG_KEYWORDS = (
    "hindi",
    "tamil",
    "telugu",
    "malayalam",
    "punjabi",
    "kannada",
    "bengali",
    "marathi",
    "gujarati",
    "urdu",
    "bhojpuri",
    "odia",
    "assamese",
    "hindustani",
    "tollywood",
    "bollywood",
    "kollywood",
    "mollywood",
    "sandalwood",
    "indian cinema",
)

_trio_INDIAN_LANG_PAT = re.compile(
    r"\b("
    + "|".join(re.escape(k) for k in _trio_INDIAN_LANG_KEYWORDS)
    + r")\b|\((?:hin|tam|tel|mal|pun|kan|ben|mar|guj|urd)\)",
    re.I,
)

# Curated fallback keywords for untagged Indian titles in UK cinemas
_trio_INDIAN_TITLE_PAT = re.compile(
    r"\b("
    r"athimanoharam|dhurandhar|chhaava|pushpa|baahubali|bahubali|drishyam|"
    r"kantara|kalki|stree|sikandar|peddi|ramayana|jailer|coolie|devara|"
    r"salaar|jawan|pathaan|dunki|animal|fighter|singham|bhool bhulaiyaa|"
    r"laapataa|munjya|thandel|game changer|daaku|vidaamuyarchi|good bad ugly|"
    r"empuraan|thudarum|retro|kubera|war 2|alpha|bhooth bangla|border 2|"
    r"housefull 5|jolly llb|raid 2|sitaare zameen|kesari|jaat|thamma|"
    r"king\s*\(\s*hindi|king\s+hindi|raja saab|spirit|fauzi|akhanda|"
    r"jana nayagan|mandaadi|idli kadai|madharasi|parasakthi|mirai|"
    r"dragon\s*\(\s*tamil|hit\s*:\s*the\s*third|og\s*\(\s*telugu|"
    r"toxic\s*\(\s*kannada|mahavatar|sankranthiki|dacoit|vishwambhara|"
    r"hanu-?man|jai hanuman|vettaiyan|amaran|lucky baskhar|goat\s*\("
    r")\b",
    re.I,
)

_trio_EXCLUDED_NON_INDIAN_PAT = re.compile(
    r"\b(the comeback king|lion king|king richard|king arthur|kingsman|kong)\b",
    re.I,
)


def _trio_detect_language(title: str) -> str:
    t = title or ""
    for lang in (
        "Hindi",
        "Tamil",
        "Telugu",
        "Malayalam",
        "Punjabi",
        "Kannada",
        "Bengali",
        "Marathi",
        "Gujarati",
        "Urdu",
    ):
        if re.search(rf"\b{lang}\b", t, re.I):
            return lang
    return ""


def _trio_is_indian_movie(title: str, extra_text: str = "") -> bool:
    combined = f"{title} {extra_text}".strip()
    if not combined:
        return False
    if _trio_EXCLUDED_NON_INDIAN_PAT.search(title) and not _trio_INDIAN_LANG_PAT.search(combined):
        return False
    if _trio_INDIAN_LANG_PAT.search(combined):
        return True
    if _trio_INDIAN_TITLE_PAT.search(title):
        return True
    return False


def _trio_matches_scope(title: str, scope: str, movie_filter: str = "", extra_text: str = "") -> bool:
    t = (title or "").strip()
    if not t:
        return False
    if movie_filter:
        if movie_filter.lower() not in t.lower():
            return False
    if scope == "indian":
        return _trio_is_indian_movie(t, extra_text)
    return True


def _trio_clean_text(raw: str) -> str:
    s = re.sub(r"<[^>]+>", " ", raw or "")
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _trio_normalize_time_hhmm(raw: str) -> str:
    s = (raw or "").strip().replace(".", ":")
    m = re.search(r"(\d{1,2}):(\d{2})", s)
    if not m:
        return s
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _trio_parse_uk_date_to_iso(raw: str) -> str:
    """Parse e.g. 'THURSDAY 24th DECEMBER 2026' or '24 Dec 2026' -> '2026-12-24'."""
    s = re.sub(r"(\d+)(?:st|nd|rd|th)\b", r"\1", raw or "", flags=re.I)
    s = re.sub(r"^(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+", "", s.strip(), flags=re.I)
    s = re.sub(r"\s+", " ", s).strip()
    for fmt in ("%d %B %Y", "%d %b %Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def _trio_parse_gbp(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return round(float(raw), 2)
    s = html.unescape(str(raw))
    m = re.search(r"(\d+(?:\.\d{1,2})?)", s)
    return round(float(m.group(1)), 2) if m else None


def _trio_show_id_key(chain: str, cinema_code: str, show_date: str, show_time: str, perf_id: str) -> str:
    return f"{chain}:{cinema_code}:{show_date}:{show_time}:{perf_id}"


def _trio_build_record(
    *,
    chain: str,
    cinema_name: str,
    cinema_code: str,
    region: str,
    movie: str,
    language: str,
    show_date: str,
    show_time: str,
    screen: str,
    fmt: str,
    perf_id: str,
    booking_url: str,
    total_seats: int = 0,
    sold_seats: int = 0,
    available_seats: int = 0,
    avg_price: float = 0.0,
    gross_gbp: float = 0.0,
    price_tiers: Optional[List[Dict[str, Any]]] = None,
    status: str = "mapped",
    source_note: str = "",
) -> Dict[str, Any]:
    occ = round((sold_seats / total_seats) * 100.0, 2) if total_seats > 0 else 0.0
    if status == "mapped" and total_seats > 0 and gross_gbp <= 0 and avg_price > 0:
        gross_gbp = round(sold_seats * avg_price, 2)
    if status == "mapped" and sold_seats > 0 and avg_price <= 0 and gross_gbp > 0:
        avg_price = round(gross_gbp / sold_seats, 2)
    return {
        "show_key": _trio_show_id_key(chain, cinema_code, show_date, show_time, perf_id),
        "chain": chain,
        "cinema": cinema_name,
        "cinema_code": cinema_code,
        "region": region,
        "movie": movie,
        "language": language or _trio_detect_language(movie) or "Unknown",
        "date": show_date,
        "time": show_time,
        "screen": screen,
        "format": fmt or "2D",
        "perf_id": str(perf_id),
        "booking_url": booking_url,
        "total_seats": int(total_seats),
        "sold_seats": int(sold_seats),
        "available_seats": int(available_seats),
        "occupancy_pct": occ,
        "avg_ticket_gbp": round(float(avg_price or 0.0), 2),
        "gross_gbp": round(float(gross_gbp or 0.0), 2),
        "price_tiers": price_tiers or [],
        "status": status,
        "source_note": source_note,
        "updated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


# ---------------------------------------------------------------------------
# 1. THE LIGHT CINEMAS UK (14 venues — Glitterfish JSON API)
# ---------------------------------------------------------------------------

_trio_THE_LIGHT_VENUES: List[Tuple[str, str]] = [
    ("Addlestone", "addlestone"),
    ("Banbury", "banbury"),
    ("Bolton", "bolton"),
    ("Bradford", "bradford"),
    ("Cambridge", "cambridge"),
    ("Huddersfield", "huddersfield"),
    ("New Brighton", "newbrighton"),
    ("Redhill", "redhill"),
    ("Sheffield", "sheffield"),
    ("Sittingbourne", "sittingbourne"),
    ("Stockport", "stockport"),
    ("Thetford", "thetford"),
    ("Walsall", "walsall"),
    ("Wisbech", "wisbech"),
]


def _trio_thelight_extract_token(sess: _trio_HttpSession, film_url: str, fallback_url: str) -> str:
    for url in (film_url, fallback_url):
        if not url:
            continue
        try:
            r = sess.get(url, timeout=18)
            if r.status_code == 200:
                m = re.search(r"Token:\s*'([^']+)'", r.text)
                if m:
                    return m.group(1)
        except Exception:
            continue
    return ""


def _trio_thelight_pick_price(tickets_by_area: Dict[str, Any], area_code: str) -> Tuple[float, List[Dict[str, Any]]]:
    items = tickets_by_area.get(area_code) or []
    if not items and tickets_by_area:
        items = next(iter(tickets_by_area.values()))
    tiers: List[Dict[str, Any]] = []
    adult_price: Optional[float] = None
    paid_prices: List[float] = []
    for t in items:
        if not isinstance(t, dict):
            continue
        if t.get("IsRedemptionTicket") or t.get("IsThirdPartyMemberTicket") or t.get("ShowAsSoldOut"):
            continue
        title = str(t.get("Title") or "").strip()
        price = _trio_parse_gbp(t.get("Price"))
        if price is None or price <= 0:
            continue
        tiers.append({"label": title, "price_gbp": price})
        paid_prices.append(price)
        if adult_price is None and re.search(r"\badult\b|\bstandard\b", title, re.I):
            adult_price = price
    chosen = adult_price if adult_price is not None else (paid_prices[0] if paid_prices else 0.0)
    return round(chosen, 2), tiers


def _trio_thelight_scrape_venue(
    name: str,
    slug: str,
    target_date: str,
    scope: str,
    movie_filter: str,
) -> List[Dict[str, Any]]:
    sess = _trio_make_session()
    base = f"https://{slug}.thelight.co.uk"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M")
    date_key = target_date.replace("-", "")
    results: List[Dict[str, Any]] = []

    try:
        r = sess.get(f"{base}/resource/services/miniguide/data.ashx?d={stamp}", timeout=20)
        if r.status_code != 200:
            _trio_log("WARN", "thelight", f"{name}: miniguide HTTP {r.status_code}")
            return []
        m = re.search(r"(\{.*\})", r.text, re.S)
        if not m:
            _trio_log("WARN", "thelight", f"{name}: miniguide JSON missing")
            return []
        data = json.loads(m.group(1))
    except Exception as exc:
        _trio_log("WARN", "thelight", f"{name}: schedule error: {exc}")
        return []

    schedule = data.get("Schedule") or []
    candidate_shows: List[Dict[str, Any]] = []
    for prog in schedule:
        title = _trio_clean_text(str(prog.get("Title") or ""))
        if not _trio_matches_scope(title, scope, movie_filter):
            continue
        prog_url = str(prog.get("Url") or "")
        if prog_url and not prog_url.startswith("http"):
            prog_url = base + ("" if prog_url.startswith("/") else "/") + prog_url
        for day in prog.get("Dates") or []:
            if str(day.get("Key") or "") != date_key:
                continue
            for s in day.get("Sessions") or []:
                boid = str(s.get("BOID") or "").strip()
                if not boid:
                    continue
                candidate_shows.append(
                    {
                        "title": title,
                        "prog_url": prog_url,
                        "boid": boid,
                        "time": _trio_normalize_time_hhmm(str(s.get("Display") or "")),
                        "format": _trio_clean_text(str(s.get("FormatDisplay") or "2D")),
                        "css_class": str(s.get("CssClass") or ""),
                    }
                )

    if not candidate_shows:
        return []

    token = _trio_thelight_extract_token(sess, candidate_shows[0]["prog_url"], f"{base}/")
    for sh in candidate_shows:
        boid = sh["boid"]
        ref_url = sh["prog_url"] or f"{base}/"
        booking_url = ref_url
        api_hdrs = {
            "Content-Type": "application/json; charset=UTF-8",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Referer": ref_url,
            "Origin": base,
            "X-Requested-With": "XMLHttpRequest",
        }
        try:
            if not token:
                token = _trio_thelight_extract_token(sess, ref_url, f"{base}/")
            if not token:
                raise RuntimeError("Missing Glitterfish Token")

            resp_s = sess.post(
                f"{base}/api/book/cinema/session",
                headers=api_hdrs,
                json={"SessionId": boid, "ShowWarnings": False, "Token": token},
                timeout=20,
            )
            js = resp_s.json()
            if not js.get("Success") or not js.get("Data"):
                # Refresh token once and retry
                token = _trio_thelight_extract_token(sess, ref_url, f"{base}/")
                resp_s = sess.post(
                    f"{base}/api/book/cinema/session",
                    headers=api_hdrs,
                    json={"SessionId": boid, "ShowWarnings": False, "Token": token},
                    timeout=20,
                )
                js = resp_s.json()
            if not js.get("Success") or not js.get("Data"):
                msg = str(js.get("Message") or "session unavailable")
                results.append(
                    _trio_build_record(
                        chain="The Light",
                        cinema_name=f"The Light {name}",
                        cinema_code=slug,
                        region="UK",
                        movie=sh["title"],
                        language=_trio_detect_language(sh["title"]),
                        show_date=target_date,
                        show_time=sh["time"],
                        screen="",
                        fmt=sh["format"],
                        perf_id=boid,
                        booking_url=booking_url,
                        status="schedule_only",
                        source_note=msg[:120],
                    )
                )
                continue

            d = js["Data"]
            token = d.get("Token") or token
            screen = _trio_clean_text(str(d.get("ScreenName") or ""))
            seat_plan = d.get("SeatPlan") or {}
            areas = seat_plan.get("Areas") or []
            area_id_to_code: Dict[Any, str] = {}
            for a in areas:
                if isinstance(a, dict):
                    area_id_to_code[a.get("Id")] = str(a.get("AreaCategoryCode") or "")

            # Fetch live GBP ticket prices per area
            tickets_by_area: Dict[str, Any] = {}
            try:
                resp_t = sess.post(
                    f"{base}/api/book/cinema/tickets",
                    headers=api_hdrs,
                    json={"SessionId": int(boid) if boid.isdigit() else boid, "SeatCount": 1, "Token": token},
                    timeout=20,
                )
                jt = resp_t.json()
                if jt.get("Success") and jt.get("Data"):
                    token = jt["Data"].get("Token") or token
                    tickets_by_area = jt["Data"].get("Tickets") or {}
            except Exception:
                pass

            # Count exact seat occupancy (Status: 0 = Available, 1 = Sold)
            total_seats = 0
            avail_seats = 0
            sold_seats = 0
            gross_gbp = 0.0
            area_price_cache: Dict[str, float] = {}
            all_tiers: List[Dict[str, Any]] = []
            seen_tier_labels = set()

            for row in seat_plan.get("Seats") or []:
                if not isinstance(row, list):
                    continue
                for seat in row:
                    if not isinstance(seat, dict):
                        continue
                    total_seats += 1
                    st_code = seat.get("Status")
                    area_code = area_id_to_code.get(seat.get("Area"), "")
                    if area_code not in area_price_cache:
                        p, tiers = _trio_thelight_pick_price(tickets_by_area, area_code)
                        area_price_cache[area_code] = p
                        for t in tiers:
                            if t["label"] not in seen_tier_labels:
                                seen_tier_labels.add(t["label"])
                                all_tiers.append(t)
                    seat_price = area_price_cache[area_code]
                    if st_code == 0:
                        avail_seats += 1
                    else:
                        sold_seats += 1
                        gross_gbp += seat_price

            avg_p = (gross_gbp / sold_seats) if sold_seats > 0 else (next((v for v in area_price_cache.values() if v > 0), 0.0))
            results.append(
                _trio_build_record(
                    chain="The Light",
                    cinema_name=f"The Light {name}",
                    cinema_code=slug,
                    region="UK",
                    movie=sh["title"],
                    language=_trio_detect_language(sh["title"]),
                    show_date=target_date,
                    show_time=sh["time"],
                    screen=screen,
                    fmt=sh["format"],
                    perf_id=boid,
                    booking_url=booking_url,
                    total_seats=total_seats,
                    sold_seats=sold_seats,
                    available_seats=avail_seats,
                    avg_price=avg_p,
                    gross_gbp=round(gross_gbp, 2),
                    price_tiers=all_tiers,
                    status="mapped" if total_seats > 0 else "schedule_only",
                    source_note="glitterfish_live_seatplan",
                )
            )
        except Exception as exc:
            _trio_log("WARN", "thelight", f"{name} {sh['title']} {sh['time']}: {exc}")
            results.append(
                _trio_build_record(
                    chain="The Light",
                    cinema_name=f"The Light {name}",
                    cinema_code=slug,
                    region="UK",
                    movie=sh["title"],
                    language=_trio_detect_language(sh["title"]),
                    show_date=target_date,
                    show_time=sh["time"],
                    screen="",
                    fmt=sh["format"],
                    perf_id=boid,
                    booking_url=booking_url,
                    status="schedule_only",
                    source_note=str(exc)[:120],
                )
            )

    if results:
        mapped_c = sum(1 for r in results if r["status"] == "mapped")
        _trio_log("OK", "thelight", f"{name}: {mapped_c}/{len(results)} mapped")
    return results


def _trio_scrape_thelight(target_date: str, scope: str, movie_filter: str) -> List[Dict[str, Any]]:
    _trio_log("INFO", "thelight", f"Scanning {len(_trio_THE_LIGHT_VENUES)} The Light UK venue(s) for {target_date}...")
    out: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        futs = [
            ex.submit(_trio_thelight_scrape_venue, name, slug, target_date, scope, movie_filter)
            for name, slug in _trio_THE_LIGHT_VENUES
        ]
        for fut in concurrent.futures.as_completed(futs):
            try:
                out.extend(fut.result())
            except Exception as exc:
                _trio_log("WARN", "thelight", f"Worker error: {exc}")
    return out


# ---------------------------------------------------------------------------
# 2. REEL CINEMAS UK (16 venues: 13 Jacro/TaPoS + 3 Admit-One)
# ---------------------------------------------------------------------------

_trio_REEL_TAPOS_VENUES: List[Tuple[str, str, str]] = [
    ("Bishop Auckland", "bishop-auckland", "REEBIS"),
    ("Blackburn", "blackburn", "REEBLA"),
    ("Borehamwood", "borehamwood", "REEBOR"),
    ("Bridgnorth", "bridgnorth", "REEBRI"),
    ("Burnley", "burnley", "REEBUR"),
    ("Chippenham", "chippenham", "REECHI"),
    ("Chorley", "chorley", "REECHO"),
    ("Fareham", "fareham-hampshire", "REEFAR"),
    ("Farnham", "farnham-surrey", "REEFAR1"),
    ("Port Talbot", "port-talbot", "REEPOR"),
    ("Rochdale", "rochdale", "REEROC"),
    ("Wakefield", "wakefield", "REEWAK"),
    ("Widnes", "widnes", "REEWID"),
]

_trio_REEL_ADMITONE_VENUES: List[Tuple[str, str, str]] = [
    ("Hull", "hull", "https://reelhull.admit-one.co.uk"),
    ("Morecambe", "morecambe", "https://reelmorecambe.admit-one.co.uk"),
    ("Quinton", "quinton", "https://reelquinton.admit-one.co.uk"),
]


def _trio_js_object_to_python(raw: str) -> Optional[Dict[str, Any]]:
    """Safely convert a simple JS object literal (single quotes, trailing commas) into a dict."""
    s = raw.strip()
    # Replace JS single-quoted string literals with JSON double-quoted strings safely
    # Handle escaped characters inside quotes
    token_re = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')

    def _repl(m: re.Match[str]) -> str:
        val = m.group(0)
        if val.startswith('"'):
            return val
        inner = val[1:-1].replace('\\"', '"').replace('"', '\\"').replace("\\'", "'")
        return f'"{inner}"'

    s = token_re.sub(_repl, s)
    # Quote unquoted keys: e.g. foo: -> "foo":
    s = re.sub(r'([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:', r'\1"\2":', s)
    # Strip trailing commas before } or ]
    s = re.sub(r",\s*([}\]])", r"\1", s)
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _trio_reel_tapos_parse_tickets(bk_html: str) -> Tuple[List[Dict[str, Any]], str]:
    """Extract all ticket_data JS objects and sessionid_websales from actual_book HTML."""
    sm = re.search(r'sessionid_websales.*?encodeURIComponent\("([^"]+)"\)', bk_html, re.S)
    sess_id = sm.group(1) if sm else ""
    tickets: List[Dict[str, Any]] = []
    for m in re.finditer(r"ticket_data\[\d+\]\s*=\s*(\{.*?\});", bk_html, re.S):
        obj = _trio_js_object_to_python(m.group(1))
        if obj:
            tickets.append(obj)
    return tickets, sess_id


def _trio_reel_tapos_scrape_venue(
    name: str,
    slug: str,
    code: str,
    target_date: str,
    scope: str,
    movie_filter: str,
) -> List[Dict[str, Any]]:
    sess = _trio_make_session()
    films_url = f"https://reelcinemas.co.uk/{slug}/films/"
    results: List[Dict[str, Any]] = []

    try:
        r = sess.get(films_url, timeout=22)
        if r.status_code != 200:
            _trio_log("WARN", "reel", f"{name}: /films/ HTTP {r.status_code}")
            return []
        films_html = r.text
    except Exception as exc:
        _trio_log("WARN", "reel", f"{name}: /films/ error: {exc}")
        return []

    # Collect unique film pages matching scope
    film_urls: Dict[str, str] = {}
    for m in re.finditer(
        rf'href=["\'](https://reelcinemas\.co\.uk/{re.escape(slug)}/film/(\d+)/([a-z0-9-]+)/?)["\']',
        films_html,
        re.I,
    ):
        furl = m.group(1).rstrip("/") + "/"
        fslug = m.group(3)
        approx_title = fslug.replace("-", " ").title()
        if not _trio_matches_scope(approx_title, scope, movie_filter):
            continue
        film_urls[furl] = approx_title

    if not film_urls:
        return []

    # Check each matching film page for booknow/{perfcode}
    for furl, approx_title in film_urls.items():
        try:
            rf = sess.get(furl, timeout=20)
            if rf.status_code != 200:
                continue
            fhtml = rf.text
        except Exception as exc:
            _trio_log("WARN", "reel", f"{name}: film page error {furl}: {exc}")
            continue

        # Exact film title from hidden input or <h1>
        tm = re.search(r'class=["\']conf_screen_film["\']\s+value=["\']([^"\']+)["\']', fhtml)
        if tm:
            movie_title = _trio_clean_text(tm.group(1))
        else:
            hm = re.search(r"<h1[^>]*>(.*?)</h1>", fhtml, re.S | re.I)
            movie_title = _trio_clean_text(hm.group(1)) if hm else approx_title
        if not _trio_matches_scope(movie_title, scope, movie_filter):
            continue

        # Extract unique perf codes + fallback time from film page
        perfs: Dict[str, str] = {}
        for pm in re.finditer(
            rf"booknow/(\d+)/?[\"'][^>]*>\s*([0-2]\d:[0-5]\d)\s*<",
            fhtml,
            re.I,
        ):
            perfs[pm.group(1)] = pm.group(2)
        for pm in re.finditer(r"booknow/(\d+)/?", fhtml, re.I):
            perfs.setdefault(pm.group(1), "")

        for perfcode, fallback_time in perfs.items():
            bk_sess = _trio_make_session()
            book_url = f"https://booking.reelcinemas.co.uk/sales/{code}/book?perfcode={perfcode}&nodecorators=1"
            actual_url = f"https://booking.reelcinemas.co.uk/sales/{code}/actual_book?perfcode={perfcode}&nodecorators=1"
            try:
                bk_sess.get(book_url, timeout=20)
                ra = bk_sess.get(actual_url, timeout=22)
                if ra.status_code != 200:
                    continue
                ah = ra.text

                # Exact date & time from actual_book header: "THURSDAY 24th DECEMBER 2026 at 16:30"
                dm = re.search(
                    r"(?:MONDAY|TUESDAY|WEDNESDAY|THURSDAY|FRIDAY|SATURDAY|SUNDAY)\s+(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})\s+at\s+(\d{1,2}:\d{2})",
                    ah,
                    re.I,
                )
                perf_date = _trio_parse_uk_date_to_iso(dm.group(1)) if dm else ""
                perf_time = _trio_normalize_time_hhmm(dm.group(2)) if dm else fallback_time

                # Strictly keep only target_date!
                if perf_date and perf_date != target_date:
                    continue
                if not perf_date:
                    continue

                scr_m = re.search(r"<strong>\s*(Screen\s*[^<]+?)\s*</strong>", ah, re.I)
                screen = _trio_clean_text(scr_m.group(1)) if scr_m else ""

                tickets, sess_id = _trio_reel_tapos_parse_tickets(ah)
                tiers: List[Dict[str, Any]] = []
                chosen_ticket: Optional[Dict[str, Any]] = None
                adult_price = 0.0
                for t in tickets:
                    desc = str(t.get("description") or "").strip()
                    price = _trio_parse_gbp(t.get("price")) or 0.0
                    if price > 0 and not t.get("cea_required") and not t.get("requires_membership"):
                        tiers.append({"label": desc, "price_gbp": price})
                        if chosen_ticket is None and re.search(r"\badult\b|\bstandard\b", desc, re.I):
                            chosen_ticket = dict(t)
                            adult_price = price
                if chosen_ticket is None:
                    for t in tickets:
                        price = _trio_parse_gbp(t.get("price")) or 0.0
                        if price > 0 and not t.get("cea_required"):
                            chosen_ticket = dict(t)
                            adult_price = price
                            break

                total_seats = 0
                sold_seats = 0
                avail_seats = 0
                source_note = "tapos_prices_only"
                status = "schedule_only"

                csrf = bk_sess.cookies.get("csrftoken_websales", "")
                if chosen_ticket and sess_id:
                    chosen_ticket["qty"] = 1
                    payload = {
                        "performance": int(perfcode),
                        "ticket_data": [chosen_ticket],
                        "back_to": 0,
                        "glass_3d_selections": {},
                        "member": "",
                        "member_surname": "",
                        "qty_car_spaces": 0,
                        "unlock_code": "",
                        "inline_next_page": False,
                    }
                    r_aj = bk_sess.post(
                        f"https://booking.reelcinemas.co.uk/sales/{code}/ajax_book/?nodecorators=true",
                        data={"sessionid_websales": sess_id, "json_data": json.dumps(payload)},
                        headers={
                            "X-CSRFToken": csrf,
                            "X-Requested-With": "XMLHttpRequest",
                            "Referer": actual_url,
                            "Origin": "https://booking.reelcinemas.co.uk",
                            "Accept": "application/json, text/javascript, */*; q=0.01",
                        },
                        timeout=22,
                    )
                    try:
                        rj = r_aj.json()
                    except Exception:
                        rj = {}
                    if rj.get("ok") and isinstance(rj.get("data"), str):
                        seat_url = rj["data"]
                        if seat_url.startswith("/"):
                            seat_url = "https://booking.reelcinemas.co.uk" + seat_url
                        r_seat = bk_sess.get(seat_url, timeout=22)
                        if r_seat.status_code == 200:
                            sh = r_seat.text
                            avail_seats = len(re.findall(r"seat-square\s+seat-available\b", sh))
                            sold_seats = len(re.findall(r"seat-square\s+seat-sold\b", sh))
                            total_seats = avail_seats + sold_seats
                            if total_seats > 0:
                                status = "mapped"
                                source_note = "tapos_live_seatplan"

                results.append(
                    _trio_build_record(
                        chain="Reel",
                        cinema_name=f"Reel {name}",
                        cinema_code=code,
                        region="UK",
                        movie=movie_title,
                        language=_trio_detect_language(movie_title),
                        show_date=perf_date,
                        show_time=perf_time,
                        screen=screen,
                        fmt="3D" if "3d" in movie_title.lower() else "2D",
                        perf_id=perfcode,
                        booking_url=actual_url,
                        total_seats=total_seats,
                        sold_seats=sold_seats,
                        available_seats=avail_seats,
                        avg_price=adult_price,
                        gross_gbp=round(sold_seats * adult_price, 2) if status == "mapped" else 0.0,
                        price_tiers=tiers,
                        status=status,
                        source_note=source_note,
                    )
                )
            except Exception as exc:
                _trio_log("WARN", "reel", f"{name} perf {perfcode}: {exc}")

    if results:
        mapped_c = sum(1 for r in results if r["status"] == "mapped")
        _trio_log("OK", "reel", f"{name}: {mapped_c}/{len(results)} mapped")
    return results


def _trio_parse_admitone_column_data(html_text: str, var_name: str) -> Tuple[int, int, int, Dict[str, int]]:
    """Parse Admit-One columnData / GlobalColumnData JS array into seat counts."""
    m = re.search(rf"var\s+{re.escape(var_name)}\s*=\s*(\[.*?\]);", html_text, re.S)
    if not m:
        return 0, 0, 0, {}
    raw = m.group(1).replace("'", '"')
    try:
        rows = json.loads(raw)
    except Exception:
        return 0, 0, 0, {}
    total = 0
    avail = 0
    sold = 0
    sold_by_type: Dict[str, int] = {}
    for row in rows:
        if not isinstance(row, list):
            continue
        for cell in row:
            if not isinstance(cell, list) or len(cell) < 5:
                continue
            idx = cell[0]
            if idx == -1 or idx == "-1":
                continue
            st = str(cell[2]).upper()
            stype = str(cell[4])
            total += 1
            if st == "O":
                avail += 1
            else:
                sold += 1
                sold_by_type[stype] = sold_by_type.get(stype, 0) + 1
    return total, sold, avail, sold_by_type


def _trio_reel_admitone_scrape_venue(
    name: str,
    slug: str,
    ao_base: str,
    target_date: str,
    scope: str,
    movie_filter: str,
) -> List[Dict[str, Any]]:
    sess = _trio_make_session()
    site_base = f"https://{slug}.reelcinemas.co.uk"
    results: List[Dict[str, Any]] = []

    seen_perfs: Dict[str, Tuple[str, str, str]] = {}
    for path in (f"/{slug}/whatson", f"/{slug}/advancebookings"):
        try:
            r = sess.get(f"{site_base}{path}", timeout=20)
            if r.status_code != 200:
                continue
            h = r.text
            for m in re.finditer(rf'href=["\'](/{re.escape(slug)}/booking/(\d+)/([a-z0-9-]+))["\']', h, re.I):
                bpath, perf_id, fslug = m.group(1), m.group(2), m.group(3)
                approx_title = fslug.replace("-", " ").title()
                if not _trio_matches_scope(approx_title, scope, movie_filter):
                    continue
                seen_perfs.setdefault(perf_id, (f"{site_base}{bpath}", approx_title, fslug))
        except Exception as exc:
            _trio_log("WARN", "reel", f"{name} ({path}): {exc}")

    for perf_id, (burl, approx_title, _fslug) in seen_perfs.items():
        try:
            rb = sess.get(burl, timeout=20)
            if rb.status_code != 200:
                continue
            bh = rb.text
            sm = re.search(rf"({re.escape(ao_base)}/seats/[^\"']+)", bh.replace("\\/", "/"))
            if not sm:
                continue
            seat_url = sm.group(1)
            rs = sess.get(seat_url, timeout=20)
            if rs.status_code != 200:
                continue
            sh = rs.text

            # Parse date & time from Admit-One seats page
            dm = re.search(
                r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)[,\s]+(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})",
                sh,
                re.I,
            )
            perf_date = _trio_parse_uk_date_to_iso(dm.group(1)) if dm else ""
            if perf_date and perf_date != target_date:
                continue
            if not perf_date:
                continue

            tm = re.search(r"\b([0-2]\d:[0-5]\d)\b", re.sub(r"<script.*?</script>|<style.*?</style>", "", sh, flags=re.S | re.I))
            perf_time = tm.group(1) if tm else ""
            title_m = re.search(r"<title>\s*Reel Cinemas [^ (]+(?:\s+[^ (]+)*\s*\(([^)]+)\)\s*</title>", sh, re.I)
            movie_title = _trio_clean_text(title_m.group(1)) if title_m else approx_title
            if not _trio_matches_scope(movie_title, scope, movie_filter):
                continue

            total, sold, avail, _ = _trio_parse_admitone_column_data(sh, "GlobalColumnData")
            if total == 0:
                total, sold, avail, _ = _trio_parse_admitone_column_data(sh, "columnData")
            scr_m = re.search(r"\b(Screen\s*\d+[A-Za-z]?)\b", re.sub(r"<script.*?</script>", "", sh, flags=re.S | re.I), re.I)
            screen = scr_m.group(1) if scr_m else ""

            results.append(
                _trio_build_record(
                    chain="Reel",
                    cinema_name=f"Reel {name}",
                    cinema_code=f"AO_{slug.upper()}",
                    region="UK",
                    movie=movie_title,
                    language=_trio_detect_language(movie_title),
                    show_date=perf_date,
                    show_time=perf_time,
                    screen=screen,
                    fmt="3D" if "3d" in movie_title.lower() else "2D",
                    perf_id=perf_id,
                    booking_url=burl,
                    total_seats=total,
                    sold_seats=sold,
                    available_seats=avail,
                    avg_price=0.0,
                    gross_gbp=0.0,
                    status="mapped" if total > 0 else "schedule_only",
                    source_note="admitone_live_seatplan" if total > 0 else "admitone_schedule",
                )
            )
        except Exception as exc:
            _trio_log("WARN", "reel", f"{name} perf {perf_id}: {exc}")

    if results:
        mapped_c = sum(1 for r in results if r["status"] == "mapped")
        _trio_log("OK", "reel", f"{name} (Admit-One): {mapped_c}/{len(results)} mapped")
    return results


def _trio_scrape_reel(target_date: str, scope: str, movie_filter: str) -> List[Dict[str, Any]]:
    _trio_log(
        "INFO",
        "reel",
        f"Scanning {len(_trio_REEL_TAPOS_VENUES)} TaPoS + {len(_trio_REEL_ADMITONE_VENUES)} Admit-One Reel UK venue(s) for {target_date}...",
    )
    out: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        futs = [
            ex.submit(_trio_reel_tapos_scrape_venue, name, slug, code, target_date, scope, movie_filter)
            for name, slug, code in _trio_REEL_TAPOS_VENUES
        ]
        futs += [
            ex.submit(_trio_reel_admitone_scrape_venue, name, slug, ao_base, target_date, scope, movie_filter)
            for name, slug, ao_base in _trio_REEL_ADMITONE_VENUES
        ]
        for fut in concurrent.futures.as_completed(futs):
            try:
                out.extend(fut.result())
            except Exception as exc:
                _trio_log("WARN", "reel", f"Worker error: {exc}")
    return out


# ---------------------------------------------------------------------------
# 3. OMNIPLEX CINEMAS UK (22 UK venues — England, Scotland, Northern Ireland)
# ---------------------------------------------------------------------------

_trio_OMNIPLEX_UK_FALLBACK: List[Tuple[str, str, str]] = [
    ("OMP_BIRM", "Birmingham - Great Park", "England"),
    ("OMP_HIWY", "High Wycombe", "England"),
    ("OMP_IPSW", "Ipswich", "England"),
    ("OMP_SUND", "Sunderland", "England"),
    ("OMP_SUTT", "Sutton Surrey", "England"),
    ("OMP_WIGA", "Wigan", "England"),
    ("OMP_CLYD", "Clydebank", "Scotland"),
    ("OMP_GLAS", "Glasgow - Renfrew Street", "Scotland"),
    ("OMP_ANTR", "Antrim", "Northern Ireland"),
    ("OMP_BANB", "Banbridge", "Northern Ireland"),
    ("OMP_BANG", "Bangor", "Northern Ireland"),
    ("OMP_DUDO", "Belfast - Dundonald", "Northern Ireland"),
    ("OMP_KENN", "Belfast - Kennedy Centre", "Northern Ireland"),
    ("OMP_CARR", "Carrickfergus", "Northern Ireland"),
    ("OMP_CRAI", "Craigavon", "Northern Ireland"),
    ("OMP_DERR", "Derry", "Northern Ireland"),
    ("OMP_DOWN", "Downpatrick", "Northern Ireland"),
    ("OMP_DUGA", "Dungannon", "Northern Ireland"),
    ("OMP_LARN", "Larne", "Northern Ireland"),
    ("OMP_LISB", "Lisburn", "Northern Ireland"),
    ("OMP_NEWR", "Newry", "Northern Ireland"),
    ("OMP_OMAG", "Omagh", "Northern Ireland"),
]

_trio_OMNIPLEX_UK_REGIONS = {"england", "scotland", "wales", "northern ireland"}


def _trio_discover_omniplex_uk_sites() -> List[Tuple[str, str, str]]:
    """Dynamically fetch UK Omniplex sites (excluding Rep. of Ireland)."""
    sess = _trio_make_session()
    try:
        r = sess.get("https://www.omniplexcinemas.co.uk/cinema/site", timeout=20)
        if r.status_code != 200:
            return _trio_OMNIPLEX_UK_FALLBACK
        sites: List[Tuple[str, str, str]] = []
        regions = re.split(r'<div class="region-group[^>]*>', r.text)[1:]
        for grp in regions:
            rm = re.search(r'<div class="region-header[^>]*>.*?<p[^>]*>(.*?)</p>', grp, re.S)
            region = _trio_clean_text(rm.group(1)) if rm else ""
            if region.lower() not in _trio_OMNIPLEX_UK_REGIONS:
                continue
            for item in re.split(r'<div class="site-selection-item[^>]*>', grp)[1:]:
                nm = re.search(r"<p[^>]*>(.*?)</p>", item, re.S)
                cm = re.search(r'value="(OMP_[A-Z0-9]+)"', item)
                if nm and cm:
                    sites.append((cm.group(1), _trio_clean_text(nm.group(1)), region))
        if len(sites) >= 15:
            return sites
    except Exception as exc:
        _trio_log("WARN", "omniplex", f"Site discovery fallback: {exc}")
    return _trio_OMNIPLEX_UK_FALLBACK


def _trio_omniplex_parse_legend_prices(legend_html: str) -> Dict[str, float]:
    prices: Dict[str, float] = {}
    for item in re.split(r'<div[^>]*class="seatItem[^>]*>', legend_html)[1:]:
        nm = re.search(r'<div class="font-semibold"[^>]*>(.*?)</div>', item, re.S)
        pm = re.search(r'<div class="seatPrice"[^>]*>(.*?)</div>', item, re.S)
        if nm and pm:
            label = _trio_clean_text(nm.group(1)).lower()
            val = _trio_parse_gbp(pm.group(1))
            if val is not None and val > 0:
                prices[label] = val
    return prices


def _trio_omniplex_scrape_venue(
    code: str,
    name: str,
    region: str,
    target_date: str,
    scope: str,
    movie_filter: str,
) -> List[Dict[str, Any]]:
    sess = _trio_make_session()
    sess.cookies.set("sitecode", code, domain="www.omniplexcinemas.co.uk")
    results: List[Dict[str, Any]] = []

    try:
        r = sess.get(
            f"https://www.omniplexcinemas.co.uk/cinema/showtimes?action=processFilters&filterDate={urllib.parse.quote(target_date)}",
            timeout=22,
        )
        if r.status_code != 200:
            _trio_log("WARN", "omniplex", f"{name} ({code}): showtimes HTTP {r.status_code}")
            return []
        sh_html = r.text
    except Exception as exc:
        _trio_log("WARN", "omniplex", f"{name} ({code}): showtimes error: {exc}")
        return []

    # Verify active date header matches target_date (avoid silently pulling today's shows for future dates!)
    active_m = re.search(
        r'class="[^"]*date-nav-item[^"]*active[^"]*"[^>]*data-date="(\d{4}-\d{2}-\d{2})"|data-date="(\d{4}-\d{2}-\d{2})"[^>]*class="[^"]*active',
        sh_html,
    )
    active_date = (active_m.group(1) or active_m.group(2)) if active_m else ""
    if active_date and active_date != target_date:
        return []

    # Parse showtime anchors: aria-label="Movie Title at HH:MM in Screen X"
    show_re = re.compile(
        r'<a\s+([^>]*href="(https://www\.omniplexcinemas\.co\.uk/booking/seats/([^/"]+)/(\d+))"[^>]*)>',
        re.I | re.S,
    )
    seen_perfs = set()
    for m in show_re.finditer(sh_html):
        attrs, booking_url, site_slug, perf_id = m.group(1), m.group(2), m.group(3), m.group(4)
        if perf_id in seen_perfs:
            continue
        seen_perfs.add(perf_id)

        aria_m = re.search(r'aria-label="([^"]+)"', attrs)
        aria = html.unescape(aria_m.group(1)) if aria_m else ""
        am = re.match(r"^(.*?)\s+at\s+(\d{1,2}:\d{2})\s+in\s+(.*)$", aria.strip(), re.I)
        if am:
            movie_title = _trio_clean_text(am.group(1))
            show_time = _trio_normalize_time_hhmm(am.group(2))
            screen = _trio_clean_text(am.group(3))
        else:
            continue

        if not _trio_matches_scope(movie_title, scope, movie_filter):
            continue

        is_sold_out = "issoldout" in attrs.lower()
        fmt = "3D" if "3d" in movie_title.lower() else ("MAXX" if "maxx" in screen.lower() else "2D")

        if is_sold_out:
            results.append(
                _trio_build_record(
                    chain="Omniplex",
                    cinema_name=f"Omniplex {name}",
                    cinema_code=code,
                    region=region,
                    movie=movie_title,
                    language=_trio_detect_language(movie_title),
                    show_date=target_date,
                    show_time=show_time,
                    screen=screen,
                    fmt=fmt,
                    perf_id=perf_id,
                    booking_url=booking_url,
                    status="sold_out",
                    source_note="omniplex_sold_out_badge",
                )
            )
            continue

        # Fetch live seatmap + tier-by-tier GBP pricing!
        try:
            rb = sess.get(booking_url, timeout=22)
            if rb.status_code != 200 or "/general/error/" in rb.url:
                results.append(
                    _trio_build_record(
                        chain="Omniplex",
                        cinema_name=f"Omniplex {name}",
                        cinema_code=code,
                        region=region,
                        movie=movie_title,
                        language=_trio_detect_language(movie_title),
                        show_date=target_date,
                        show_time=show_time,
                        screen=screen,
                        fmt=fmt,
                        perf_id=perf_id,
                        booking_url=booking_url,
                        status="sold_out" if "sold out" in rb.url.lower() else "schedule_only",
                        source_note=rb.url[:120],
                    )
                )
                continue

            bh = rb.text
            total_seats, sold_seats, avail_seats, sold_by_type = _trio_parse_admitone_column_data(bh, "columnData")
            scr_m = re.search(r"var\s+screen\s*=\s*'([^']+)'", bh)
            if scr_m:
                screen = _trio_clean_text(scr_m.group(1))

            # Map seat type IDs -> names
            type_id_to_name: Dict[str, str] = {}
            stm = re.search(r"var\s+seatTypes\s*=\s*(\[.*?\]);", bh, re.S)
            if stm:
                try:
                    for entry in json.loads(stm.group(1)):
                        if isinstance(entry, list) and len(entry) >= 3:
                            type_id_to_name[str(entry[0])] = _trio_clean_text(str(entry[2]))
                except Exception:
                    pass

            # Fetch exact per-seat-tier GBP prices
            tier_prices: Dict[str, float] = {}
            try:
                rl = sess.get(
                    f"https://www.omniplexcinemas.co.uk/api/internalapi/?action=getSeatLegend&perfCode={perf_id}&siteCode={code}&seats=&myOmniPass=0",
                    timeout=18,
                )
                if rl.status_code == 200:
                    tier_prices = _trio_omniplex_parse_legend_prices(rl.text)
            except Exception:
                pass

            gross_gbp = 0.0
            price_tiers: List[Dict[str, Any]] = []
            for label_lower, pval in tier_prices.items():
                price_tiers.append({"label": label_lower.title(), "price_gbp": pval})

            default_price = min(tier_prices.values()) if tier_prices else 0.0
            if sold_by_type and tier_prices:
                for type_id, count in sold_by_type.items():
                    tname = type_id_to_name.get(type_id, "").lower()
                    matched_p = tier_prices.get(tname)
                    if matched_p is None:
                        for lk, lv in tier_prices.items():
                            if lk in tname or tname in lk:
                                matched_p = lv
                                break
                    gross_gbp += count * (matched_p if matched_p is not None else default_price)
            elif sold_seats > 0 and default_price > 0:
                gross_gbp = sold_seats * default_price

            avg_p = (gross_gbp / sold_seats) if sold_seats > 0 and gross_gbp > 0 else default_price

            results.append(
                _trio_build_record(
                    chain="Omniplex",
                    cinema_name=f"Omniplex {name}",
                    cinema_code=code,
                    region=region,
                    movie=movie_title,
                    language=_trio_detect_language(movie_title),
                    show_date=target_date,
                    show_time=show_time,
                    screen=screen,
                    fmt=fmt,
                    perf_id=perf_id,
                    booking_url=booking_url,
                    total_seats=total_seats,
                    sold_seats=sold_seats,
                    available_seats=avail_seats,
                    avg_price=avg_p,
                    gross_gbp=round(gross_gbp, 2),
                    price_tiers=price_tiers,
                    status="mapped" if total_seats > 0 else "schedule_only",
                    source_note="omniplex_live_seatplan",
                )
            )
        except Exception as exc:
            _trio_log("WARN", "omniplex", f"{name} {movie_title} {show_time}: {exc}")
            results.append(
                _trio_build_record(
                    chain="Omniplex",
                    cinema_name=f"Omniplex {name}",
                    cinema_code=code,
                    region=region,
                    movie=movie_title,
                    language=_trio_detect_language(movie_title),
                    show_date=target_date,
                    show_time=show_time,
                    screen=screen,
                    fmt=fmt,
                    perf_id=perf_id,
                    booking_url=booking_url,
                    status="schedule_only",
                    source_note=str(exc)[:120],
                )
            )

    if results:
        mapped_c = sum(1 for r in results if r["status"] == "mapped")
        _trio_log("OK", "omniplex", f"{name}: {mapped_c}/{len(results)} mapped")
    return results


def _trio_scrape_omniplex(target_date: str, scope: str, movie_filter: str) -> List[Dict[str, Any]]:
    sites = _trio_discover_omniplex_uk_sites()
    _trio_log("INFO", "omniplex", f"Scanning {len(sites)} Omniplex UK venue(s) for {target_date}...")
    out: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [
            ex.submit(_trio_omniplex_scrape_venue, code, name, region, target_date, scope, movie_filter)
            for code, name, region in sites
        ]
        for fut in concurrent.futures.as_completed(futs):
            try:
                out.extend(fut.result())
            except Exception as exc:
                _trio_log("WARN", "omniplex", f"Worker error: {exc}")
    return out


def enrich_trio_into_movies(
    all_movies: Dict[str, Any],
    target_date: str,
    match_filter: Optional[str] = None,
    include_extra: bool = False,
    skip_thelight: bool = False,
    skip_reel: bool = False,
    skip_omniplex: bool = False,
) -> Dict[str, Any]:
    """Scan The Light (14), Reel (16), and Omniplex UK (22) and merge into all_movies."""
    if not all_movies and not include_extra:
        return all_movies

    mf = (match_filter or "").strip()
    mf_low = mf.lower()

    chain_tasks = [
        ("thelight", "The Light", _trio_scrape_thelight, skip_thelight),
        ("reel", "Reel", _trio_scrape_reel, skip_reel),
        ("omniplex", "Omniplex", _trio_scrape_omniplex, skip_omniplex),
    ]

    all_records: List[Dict[str, Any]] = []
    for key, label, fn, skip in chain_tasks:
        if skip:
            _trio_log("INFO", key, f"Skipping {label} (--skip-{key})")
            continue
        try:
            recs = fn(target_date, "indian", mf)
            mapped_n = sum(1 for r in recs if r.get("status") == "mapped")
            _trio_log("OK", key, f"{label}: {mapped_n}/{len(recs)} show(s) mapped for {target_date}")
            all_records.extend(recs)
        except Exception as exc:
            _trio_log("WARN", key, f"{label} scrape failed (keeping other chains): {exc}")

    # Ensure every existing movie carries all 7 chain keys
    for m_obj in all_movies.values():
        for ck in ALL_CHAIN_KEYS:
            if ck not in m_obj or not isinstance(m_obj.get(ck), dict):
                m_obj[ck] = _recompute_chain([])

    index_rows = _build_flicks_match_index(all_movies)
    fresh_by_movie_chain: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    unmatched_titles: Dict[str, int] = {}
    chain_key_map = {
        "The Light": "thelight",
        "Reel": "reel",
        "Omniplex": "omniplex",
    }

    for rec in all_records:
        if rec.get("status") != "mapped" or int(rec.get("total_seats") or 0) <= 0:
            continue
        chain_key = chain_key_map.get(rec.get("chain") or "")
        if not chain_key:
            continue
        title = str(rec.get("movie") or "").strip()
        lang = str(rec.get("language") or "").strip()
        langs = [lang] if lang and lang.lower() != "unknown" else []
        m_key = _match_odeon_film_to_movie_key(title, title, langs, index_rows)

        if m_key is None:
            if include_extra and _trio_is_indian_movie(title):
                if mf_low and mf_low not in title.lower():
                    continue
                m_key = title
                if m_key not in all_movies:
                    new_m: Dict[str, Any] = {
                        "slug": _odn_slugify(m_key),
                        "title": m_key,
                    }
                    for ck in ALL_CHAIN_KEYS:
                        new_m[ck] = _recompute_chain([])
                    new_m["combined"] = _combine_chain_totals(*(new_m[ck] for ck in ALL_CHAIN_KEYS))
                    all_movies[m_key] = new_m
                    index_rows = _build_flicks_match_index(all_movies)
            else:
                unmatched_titles[title] = unmatched_titles.get(title, 0) + 1
                continue
        elif mf_low and mf_low not in m_key.lower() and mf_low not in (all_movies[m_key].get("slug") or "").lower() and mf_low not in title.lower():
            continue

        existing_movie = all_movies.get(m_key) or {}
        vue_atp = (existing_movie.get("vue") or {}).get("atp", 0.0) or 0.0
        est_atp = vue_atp if vue_atp > 0 else 8.50

        sh_dict: Dict[str, Any] = {
            "cinema": str(rec.get("cinema") or ""),
            "cinema_id": str(rec.get("cinema_code") or ""),
            "time": str(rec.get("time") or ""),
            "formats": [str(rec.get("format") or "2D")],
            "showtime_id": str(rec.get("show_key") or ""),
            "seats": {
                "sold": int(rec.get("sold_seats") or 0),
                "total": int(rec.get("total_seats") or 0),
                "available": int(rec.get("available_seats") or 0),
            },
            "source": "fresh",
        }
        avg_price = float(rec.get("avg_ticket_gbp") or 0.0)
        if avg_price > 0:
            sh_dict["price"] = round(avg_price, 2)
        else:
            sh_dict["estimated_price"] = round(est_atp, 2)

        fresh_by_movie_chain.setdefault((m_key, chain_key), []).append(sh_dict)

    merged_count = 0
    touched_movies = set()
    for (m_key, chain_key), fresh_shows in fresh_by_movie_chain.items():
        m_obj = all_movies[m_key]
        prev = m_obj.get(chain_key) or _recompute_chain([])
        fresh = _recompute_chain(fresh_shows)
        m_obj[chain_key] = _merge_chain(prev, fresh)
        merged_count += len(fresh_shows)
        touched_movies.add(m_key)

    for m_obj in all_movies.values():
        for ck in ALL_CHAIN_KEYS:
            if ck not in m_obj or not isinstance(m_obj.get(ck), dict):
                m_obj[ck] = _recompute_chain([])
        m_obj["combined"] = _combine_chain_totals(*(m_obj[ck] for ck in ALL_CHAIN_KEYS))

    if unmatched_titles:
        sample = ", ".join(f"{t} ({c})" for t, c in sorted(unmatched_titles.items())[:6])
        _trio_log("INFO", "trio", f"Unmatched Indian shows (use --odeon-include-extra to include): {sample}")
    _trio_log("OK", "trio", f"The Light + Reel + Omniplex merged: {merged_count} mapped show(s) across {len(touched_movies)} movie(s)")
    return all_movies


# ─── Summary + merge helpers ────────────────────────────────────────────
def _recompute_chain(showtimes: List[Dict[str, Any]]) -> Dict[str, Any]:
    tickets = sum((s.get("seats") or {}).get("sold", 0) for s in showtimes)
    capacity = sum((s.get("seats") or {}).get("total", 0) for s in showtimes)
    gross = 0.0
    for s in showtimes:
        sold = (s.get("seats") or {}).get("sold", 0)
        price = s.get("price") or s.get("estimated_price") or 0
        gross += sold * price
    atp = gross / tickets if tickets > 0 else 0.0
    fresh = sum(1 for s in showtimes if s.get("source") == "fresh")
    adv_only = sum(1 for s in showtimes if s.get("source") == "advance")
    return {
        "shows": len(showtimes),
        "tickets": tickets,
        "capacity": capacity,
        "atp": round(atp, 2),
        "gross": round(gross, 2),
        "source_breakdown": {"fresh": fresh, "advance_only": adv_only},
        "showtimes": showtimes,
    }


def _combine_chain_totals(*chains: Dict[str, Any]) -> Dict[str, Any]:
    """Variadic — works with 2 or 3 (or more) chain dicts."""
    shows = sum(c.get("shows", 0) for c in chains)
    tickets = sum(c.get("tickets", 0) for c in chains)
    capacity = sum(c.get("capacity", 0) for c in chains)
    gross = sum(c.get("gross", 0.0) for c in chains)
    atp = gross / tickets if tickets > 0 else 0.0
    fresh = sum((c.get("source_breakdown") or {}).get("fresh", 0) for c in chains)
    adv = sum((c.get("source_breakdown") or {}).get("advance_only", 0) for c in chains)
    return {
        "shows": shows,
        "tickets": tickets,
        "capacity": capacity,
        "gross": round(gross, 2),
        "atp": round(atp, 2),
        "source_breakdown": {"fresh": fresh, "advance_only": adv},
    }


def _show_key(s: Dict[str, Any]) -> str:
    return str(s.get("session_id") or s.get("showtime_id") or "")


def _merge_chain(adv: Dict[str, Any], fresh: Dict[str, Any]) -> Dict[str, Any]:
    adv_shows = {_show_key(s): s for s in (adv.get("showtimes") or []) if _show_key(s)}
    fresh_shows = {_show_key(s): s for s in (fresh.get("showtimes") or []) if _show_key(s)}

    merged: List[Dict[str, Any]] = []
    for sid in set(adv_shows) | set(fresh_shows):
        a = adv_shows.get(sid)
        f = fresh_shows.get(sid)
        if f is None:
            e = dict(a)
            e["source"] = "advance"
            merged.append(e)
        elif a is None:
            e = dict(f)
            e["source"] = "fresh"
            merged.append(e)
        else:
            a_sold = (a.get("seats") or {}).get("sold", 0)
            f_sold = (f.get("seats") or {}).get("sold", 0)
            base = f if f_sold >= a_sold else a
            e = dict(base)
            e["source"] = "fresh" if f_sold >= a_sold else "advance"
            e["merged_from_both"] = True
            merged.append(e)

    merged.sort(key=lambda s: (s.get("cinema", ""), s.get("time", "")))
    return _recompute_chain(merged)


def merge_movie_dicts(adv_movies: Dict[str, Any],
                      fresh_movies: Dict[str, Any]) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    for title in set(adv_movies) | set(fresh_movies):
        adv = adv_movies.get(title)
        fresh = fresh_movies.get(title)
        if adv is None:
            merged[title] = fresh
            continue
        if fresh is None:
            merged[title] = adv
            continue
        v = _merge_chain(adv.get("vue", {}), fresh.get("vue", {}))
        c = _merge_chain(adv.get("cineworld", {}), fresh.get("cineworld", {}))
        s = _merge_chain(adv.get("showcase", {}), fresh.get("showcase", {}))
        o = _merge_chain(adv.get("odeon", {}), fresh.get("odeon", {}))
        tl = _merge_chain(adv.get("thelight", {}), fresh.get("thelight", {}))
        rl = _merge_chain(adv.get("reel", {}), fresh.get("reel", {}))
        om = _merge_chain(adv.get("omniplex", {}), fresh.get("omniplex", {}))
        merged[title] = {
            "slug": fresh.get("slug") or adv.get("slug"),
            "title": fresh.get("title") or adv.get("title"),
            "vue": v,
            "cineworld": c,
            "showcase": s,
            "odeon": o,
            "thelight": tl,
            "reel": rl,
            "omniplex": om,
            "combined": _combine_chain_totals(v, c, s, o, tl, rl, om),
        }
    return merged


def compute_summary(movie_info):
    # ── Vue ────────────────────────────────────────────────────────────
    vue_showtimes = []
    for sid, info in sorted(movie_info["vue_sessions"].items(),
                            key=lambda x: (x[1].get("cinema", ""),
                                           x[1].get("time_24h", ""))):
        seat = info.get("seats")
        if not seat or seat["total"] == 0:
            continue
        price = info.get("price") or 7.0
        vue_showtimes.append({
            "cinema": info.get("cinema", ""),
            "cinema_id": info["cinema_id"],
            "time": info.get("time_24h", ""),
            "formats": info.get("formats", []),
            "session_id": sid,
            "seats": seat,
            "price": round(price, 2),
            "source": "fresh",
        })
    vue = _recompute_chain(vue_showtimes)

    # Estimated ATPs for chains without live pricing
    vue_atp = vue["atp"]
    cw_atp = (vue_atp * 1.20) if vue_atp > 0 else 8.0
    sh_atp = (vue_atp * 1.10) if vue_atp > 0 else 7.50

    # ── Cineworld ──────────────────────────────────────────────────────
    cw_showtimes = []
    for sid, info in sorted(movie_info["cineworld_sessions"].items(),
                            key=lambda x: (x[1].get("cinema", ""),
                                           x[1].get("time_24h", ""))):
        seat = info.get("seats")
        if not seat or seat["total"] == 0:
            continue
        cw_showtimes.append({
            "cinema": info.get("cinema_ocapi") or info.get("cinema", ""),
            "time": info.get("time_ocapi") or info.get("time_24h", ""),
            "formats": info.get("formats_ocapi") or info.get("formats", []),
            "showtime_id": sid,
            "seats": seat,
            "estimated_price": round(cw_atp, 2),
            "source": "fresh",
        })
    cw = _recompute_chain(cw_showtimes)

    # ── Showcase ───────────────────────────────────────────────────────
    sh_showtimes = []
    for sid, info in sorted(movie_info.get("showcase_sessions", {}).items(),
                            key=lambda x: (x[1].get("cinema", ""),
                                           x[1].get("time_24h", ""))):
        seat = info.get("seats")
        if not seat or seat["total"] == 0:
            continue
        sh_showtimes.append({
            "cinema": info.get("cinema_sc") or info.get("cinema", ""),
            "time": info.get("time_sc") or info.get("time_24h", ""),
            "formats": info.get("formats_sc") or info.get("formats", []),
            "session_id": sid,
            "seats": seat,
            "estimated_price": round(sh_atp, 2),
            "source": "fresh",
        })
    showcase = _recompute_chain(sh_showtimes)

    odeon = _recompute_chain([])
    thelight = _recompute_chain([])
    reel = _recompute_chain([])
    omniplex = _recompute_chain([])
    combined = _combine_chain_totals(vue, cw, showcase, odeon, thelight, reel, omniplex)

    return {
        "slug": movie_info["slug"],
        "title": movie_info["title"],
        "vue": vue,
        "cineworld": cw,
        "showcase": showcase,
        "odeon": odeon,
        "thelight": thelight,
        "reel": reel,
        "omniplex": omniplex,
        "combined": combined,
    }


# ─── Pipeline pieces ───────────────────────────────────────────────────
def run_discovery_only(args):
    _start_watchdog()
    boot_ok = bootstrap_flicks()

    discover_max = args.discover_max if args.discover_max is not None else TOP_N_MOVIES
    max_pages = args.max_pages if args.max_pages is not None else (
        8 if args.match else FLICKS_MAX_PAGES
    )
    movies = discover_top_movies(max_movies=discover_max, max_pages=max_pages)

    if not movies and not boot_ok:
        print("✗ Flicks discovery failed: Byparr, Patchright, and all fallback routes (including AU/NZ mirrors & Showcase sitemap) were unavailable")
        _WATCHDOG_STOP.set()
        return 1

    if args.match:
        movies = filter_movies_by_match(movies, args.match)
        if not movies:
            print(f"✗ No movies matched '{args.match}'")
            _WATCHDOG_STOP.set()
            return 1
        print(f"▸ Filtered to {len(movies)} movie(s) matching '{args.match}'")

    # Run CinemaGuide UK ONCE in discovery and embed matched sessions per movie
    # so parallel shard runners don't duplicate CinemaGuide/Flicks calls.
    cg_movies_data, cg_stats = scan_movies_via_cinemaguide(movies, TARGET_DATE)
    showtimes_source = "cinemaguide_uk" if cg_movies_data else "flicks_fallback"
    if cg_movies_data:
        out_movies: List[Dict[str, Any]] = []
        for md in cg_movies_data:
            out_movies.append({
                "slug": md["slug"],
                "title": md["title"],
                "cinemaguide_prefetched": True,
                "cineworld_sessions": md.get("cineworld_sessions") or {},
                "vue_sessions": md.get("vue_sessions") or {},
                "showcase_sessions": md.get("showcase_sessions") or {},
                "regions_found": md.get("regions_found") or ["cinemaguide-uk"],
                "cinemaguide_matched_titles": md.get("cinemaguide_matched_titles") or [],
            })
        print(f"▸ Prepared {len(out_movies)} CinemaGuide-matched Indian shard(s) (1 movie per shard)")
    else:
        out_movies = movies
        print(f"  ⚠ CinemaGuide UK matched 0 movies — keeping {len(out_movies)} discovered Indian title(s) for fallback/Trio/ODEON")

    payload = {
        "schema_version": 3,
        "target_date": TARGET_DATE,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "discovery_source": _LAST_DISCOVERY_SOURCE,
        "showtimes_source": showtimes_source,
        "cinemaguide_stats": cg_stats,
        "match": args.match,
        "movies": out_movies,
    }
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(json.dumps(payload, indent=2, ensure_ascii=False))
        print(f"\n  → movie list written to {args.output}")

    compact_payload = {
        **payload,
        "movies": [{"slug": m["slug"], "title": m["title"]} for m in out_movies],
    }
    print(f"\nMOVIES_JSON={json.dumps(compact_payload)}")
    _WATCHDOG_STOP.set()
    return 0


def run_shard(args):
    _start_watchdog()

    movies: Optional[List[Dict[str, Any]]] = None
    if args.movies_file:
        raw = json.loads(Path(args.movies_file).read_text())
        movies = raw.get("movies", []) if isinstance(raw, dict) else raw
    elif args.movies_json:
        movies = json.loads(args.movies_json)
        if isinstance(movies, dict):
            movies = movies.get("movies", [])
    elif os.environ.get("MOVIES_JSON"):
        movies = json.loads(os.environ["MOVIES_JSON"])
        if isinstance(movies, dict):
            movies = movies.get("movies", [])
    if movies is None:
        bootstrap_flicks()
        movies = discover_top_movies()

    out_path = args.shard_output or f"shard-{args.shard}.json"
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)

    if args.shard >= len(movies):
        print(f"▸ Shard {args.shard}/{args.total_shards}: no movie assigned "
              f"(only {len(movies)} discovered)")
        Path(out_path).write_text(json.dumps({
            "schema_version": 3,
            "target_date": TARGET_DATE,
            "shard": args.shard,
            "total_shards": args.total_shards,
            "movies": {},
        }, indent=2))
        print(f"  → {out_path} (empty)")
        _WATCHDOG_STOP.set()
        return 0

    movie = movies[args.shard]
    print(f"▸ Shard {args.shard}/{args.total_shards}: "
          f"{movie['title']} ({movie['slug']})")

    if movie.get("cinemaguide_prefetched"):
        cw_n = len(movie.get("cineworld_sessions") or {})
        vue_n = len(movie.get("vue_sessions") or {})
        sh_n = len(movie.get("showcase_sessions") or {})
        print(f"  ✓ Using pre-fetched CinemaGuide UK sessions (CW={cw_n}, VUE={vue_n}, SH={sh_n}) — skipping Flicks/CG rescan")
        movies_data = [{
            "slug": movie["slug"],
            "title": movie["title"],
            "cineworld_sessions": dict(movie.get("cineworld_sessions") or {}),
            "vue_sessions": dict(movie.get("vue_sessions") or {}),
            "showcase_sessions": dict(movie.get("showcase_sessions") or {}),
            "regions_found": list(movie.get("regions_found") or ["cinemaguide-uk"]),
            "cinemaguide_matched_titles": list(movie.get("cinemaguide_matched_titles") or []),
        }]
    else:
        bootstrap_flicks()
        movies_data = scan_all_movies([movie])

    summaries = []
    if movies_data:
        if any((info.get("cineworld_sessions") or {}) for info in movies_data):
            try:
                global CW_GUEST_TOKEN
                CW_GUEST_TOKEN = fetch_cineworld_guest_token()
                enrich_cineworld_three_phase(movies_data)
            except Exception as exc:
                print(f"  ⚠ Cineworld enrichment failed: {exc}")
        if any((info.get("showcase_sessions") or {}) for info in movies_data):
            try:
                enrich_showcase_parallel(movies_data)
            except Exception as exc:
                print(f"  ⚠ Showcase enrichment failed: {exc}")
        if any((info.get("vue_sessions") or {}) for info in movies_data):
            try:
                bootstrap_vue()
                enrich_vue_parallel(movies_data)
            except Exception as exc:
                print(f"  ⚠ Vue enrichment failed (Byparr): {exc}")
        summaries = [compute_summary(info) for info in movies_data]

    payload = {
        "schema_version": 3,
        "target_date": TARGET_DATE,
        "shard": args.shard,
        "total_shards": args.total_shards,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "movies": {s["title"]: s for s in summaries},
    }
    Path(out_path).write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    print(f"  → {out_path}  ({len(summaries)} movie(s))")

    _WATCHDOG_STOP.set()
    return 0


def run_combine(args):
    paths = sorted(glob.glob(args.shards_glob))
    print(f"▸ Combining {len(paths)} shard file(s)")

    fresh_movies: Dict[str, Any] = {}
    for p in paths:
        try:
            data = json.loads(Path(p).read_text())
        except Exception as exc:
            print(f"  ⚠ {p}: {exc}")
            continue
        for title, m in data.get("movies", {}).items():
            fresh_movies[title] = m
    print(f"  Fresh shards contributed: {len(fresh_movies)} movie(s)")

    merge_dirs = [d.strip() for d in (args.merge_from or "").split(",") if d.strip()]
    merge_stats: Dict[str, int] = {}
    all_movies: Dict[str, Any] = fresh_movies

    for mdir in merge_dirs:
        mp = Path(mdir) / date_to_filename(TARGET_DATE)
        if not mp.exists():
            print(f"  · no existing {mp} (skip)")
            continue
        try:
            old = json.loads(mp.read_text()).get("movies", {})
        except Exception as exc:
            print(f"  ⚠ {mp}: {exc}")
            continue
        before = len(all_movies)
        all_movies = merge_movie_dicts(old, all_movies)
        merge_stats[mdir] = len(old)
        print(f"  ✓ merged {len(old)} movie(s) from {mp} "
              f"({before} fresh → {len(all_movies)} total)")

    if args.output_filter_match:
        m = args.output_filter_match.strip().lower()
        all_movies = {t: d for t, d in all_movies.items()
                      if m in t.lower() or m in (d.get("slug") or "").lower()}
        print(f"▸ Filtered output → {len(all_movies)} movie(s) "
              f"matching '{args.output_filter_match}'")

    seeded_keys: Set[str] = set()
    no_fresh_shards = (len(fresh_movies) == 0)
    if no_fresh_shards:
        seed_path = Path("data/movies.json")
        if seed_path.exists():
            try:
                seed_data = json.loads(seed_path.read_text())
                seed_list = seed_data.get("movies", []) if isinstance(seed_data, dict) else []
                for sm in seed_list:
                    stitle = str(sm.get("title") or "").strip()
                    sslug = str(sm.get("slug") or "").strip()
                    if not stitle:
                        continue
                    if stitle not in all_movies:
                        new_m = {"slug": sslug or _odn_slugify(stitle), "title": stitle}
                        for _ck in ALL_CHAIN_KEYS:
                            new_m[_ck] = _recompute_chain([])
                        new_m["combined"] = _combine_chain_totals(*(new_m[_ck] for _ck in ALL_CHAIN_KEYS))
                        all_movies[stitle] = new_m
                        seeded_keys.add(stitle)
                if seeded_keys:
                    print(f"  ✓ Seeded {len(seeded_keys)} discovered movie(s) from {seed_path} for ODEON/Trio")
            except Exception as exc:
                print(f"  ⚠ Could not seed from {seed_path}: {exc}")

    # Ensure every movie dict has all 7 chain keys for uniform output
    for _m in all_movies.values():
        for _ck in ALL_CHAIN_KEYS:
            if _ck not in _m:
                _m[_ck] = _recompute_chain([])

    effective_include_extra = bool(args.odeon_include_extra or no_fresh_shards)

    if not args.skip_trio:
        try:
            print(f"\n▸ The Light + Reel + Omniplex UK enrichment (single combine pass) …")
            all_movies = enrich_trio_into_movies(
                all_movies,
                TARGET_DATE,
                match_filter=args.output_filter_match,
                include_extra=effective_include_extra,
                skip_thelight=args.skip_thelight,
                skip_reel=args.skip_reel,
                skip_omniplex=args.skip_omniplex,
            )
        except Exception as exc:
            print(f"  ⚠ Trio (Light/Reel/Omniplex) enrichment failed (keeping other chains): {exc}")

    if not args.skip_odeon:
        try:
            print(f"\n▸ ODEON UK enrichment (last, single combine pass) …")
            all_movies = enrich_odeon_into_movies(
                all_movies,
                TARGET_DATE,
                match_filter=args.output_filter_match,
                max_passes=args.odeon_retries,
                include_extra=effective_include_extra,
            )
        except Exception as exc:
            print(f"  ⚠ ODEON UK enrichment failed (keeping other chains): {exc}")

    if seeded_keys:
        pruned = [
            k for k in list(seeded_keys)
            if k in all_movies and sum(
                len((all_movies[k].get(_ck) or {}).get("showtimes") or [])
                for _ck in ALL_CHAIN_KEYS
            ) == 0
        ]
        for k in pruned:
            del all_movies[k]
        if pruned:
            print(f"  · Pruned {len(pruned)} seeded movie(s) with 0 showtimes across all 7 chains")

    if not all_movies:
        print("  ⚠ No data to combine (no shards, no prior data) — skipping write")
        return 0

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = date_to_filename(TARGET_DATE)
    out_path = out_dir / fname

    payload = {
        "schema_version": 3,
        "target_date": TARGET_DATE,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": args.mode_label,
        "cinema_chains": list(ALL_CHAIN_NAMES),
        "top_n_movies": TOP_N_MOVIES,
        "data_sources": {
            "fresh_shards": len(paths),
            "merged_from": merge_stats,
            "movie_count": len(all_movies),
        },
        "movies": all_movies,
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    print(f"  → {out_path}  ({len(all_movies)} movie(s))")

    index_path = out_dir / "index.json"
    dates: Dict[str, Dict[str, str]] = {}
    if index_path.exists():
        try:
            dates = {d["date"]: d for d in json.loads(index_path.read_text()).get("dates", [])
                     if isinstance(d, dict) and "date" in d}
        except Exception:
            dates = {}
    dates[TARGET_DATE] = {"date": TARGET_DATE, "file": fname, "mode": args.mode_label}
    index_path.write_text(json.dumps({
        "schema_version": 3,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "cinema_chains": list(ALL_CHAIN_NAMES),
        "dates": sorted(dates.values(), key=lambda d: d["date"]),
    }, indent=2))
    print(f"  → {index_path} updated")

    if all_movies:
        print("\n" + "═" * 150)
        print(f"  {args.mode_label.upper()} — {TARGET_DATE} (7 UK chains)")
        print("═" * 150)
        print(f"  {'Movie':<26s} | {'CW':>3s} {'Tix':>4s} | "
              f"{'VUE':>3s} {'Tix':>5s} | {'SH':>3s} {'Tix':>4s} | "
              f"{'ODN':>3s} {'Tix':>4s} | {'LGT':>3s} {'Tix':>4s} | "
              f"{'REL':>3s} {'Tix':>4s} | {'OMP':>3s} {'Tix':>4s} | {'Tot':>5s} {'Gross':>11s}")
        print("  " + "─" * 146)
        for title in sorted(all_movies,
                            key=lambda t: -all_movies[t]["combined"]["tickets"]):
            s = all_movies[title]
            cw = s.get("cineworld") or {"shows": 0, "tickets": 0}
            vue = s.get("vue") or {"shows": 0, "tickets": 0}
            sh = s.get("showcase") or {"shows": 0, "tickets": 0}
            odn = s.get("odeon") or {"shows": 0, "tickets": 0}
            lgt = s.get("thelight") or {"shows": 0, "tickets": 0}
            rel = s.get("reel") or {"shows": 0, "tickets": 0}
            omp = s.get("omniplex") or {"shows": 0, "tickets": 0}
            cb = s["combined"]
            print(f"  {title[:26]:<26s} | {cw['shows']:>3d} {cw['tickets']:>4d} | "
                  f"{vue['shows']:>3d} {vue['tickets']:>5d} | "
                  f"{sh['shows']:>3d} {sh['tickets']:>4d} | "
                  f"{odn['shows']:>3d} {odn['tickets']:>4d} | "
                  f"{lgt['shows']:>3d} {lgt['tickets']:>4d} | "
                  f"{rel['shows']:>3d} {rel['tickets']:>4d} | "
                  f"{omp['shows']:>3d} {omp['tickets']:>4d} | "
                  f"{cb['tickets']:>5d} £{cb['gross']:>10,.0f}")
        print("═" * 150)
    return 0


def run_full(args):
    global CW_GUEST_TOKEN
    print(f"▸ Merged 7-Chain UK Scraper (Cineworld+Vue+Showcase+ODEON+The Light+Reel+Omniplex) — {TARGET_DATE}")
    t_start = time.time()
    _start_watchdog()

    bootstrap_flicks()
    movies = discover_top_movies(max_movies=args.discover_max,
                                 max_pages=args.max_pages)
    if args.match:
        movies = filter_movies_by_match(movies, args.match)
    if not movies:
        print("✗ no Indian movies discovered")
        _WATCHDOG_STOP.set()
        return 1

    movies_data = scan_all_movies(movies)
    if not movies_data:
        print("  ⚠ No CinemaGuide/Flicks sessions matched — seeding discovered titles for Trio/ODEON")
        movies_data = []

    if movies_data:
        print(f"\n▸ Cineworld enrichment …")
        try:
            CW_GUEST_TOKEN = fetch_cineworld_guest_token()
            enrich_cineworld_three_phase(movies_data)
        except Exception as exc:
            print(f"  ⚠ Cineworld enrichment failed (keeping other chains): {exc}")

        print(f"\n▸ Showcase enrichment …")
        try:
            enrich_showcase_parallel(movies_data)
        except Exception as exc:
            print(f"  ⚠ Showcase enrichment failed (keeping other chains): {exc}")

    summaries = [compute_summary(info) for info in movies_data]
    fresh_movies = {s["title"]: s for s in summaries}

    # Merge prior advance/boxoffice data when --merge-from is supplied (matches combine output!)
    all_movies = dict(fresh_movies)
    merge_stats = {}
    if getattr(args, "merge_from", None):
        fname = date_to_filename(TARGET_DATE)
        for d_str in [x.strip() for x in args.merge_from.split(",") if x.strip()]:
            p = Path(d_str) / fname
            if not p.exists():
                continue
            try:
                prior = json.loads(p.read_text(encoding="utf-8")).get("movies") or {}
                if prior:
                    merge_stats[str(p)] = len(prior)
                    all_movies = merge_movie_dicts(prior, all_movies)
            except Exception as exc:
                print(f"  ⚠ Merge skipped ({p}): {exc}")

    if not all_movies:
        for m in movies:
            all_movies[m["title"]] = {
                "title": m["title"],
                "slug": m["slug"],
                **{ck: _recompute_chain([]) for ck in ALL_CHAIN_KEYS},
                "combined": _recompute_chain([]),
            }

    if not args.skip_trio:
        try:
            print(f"\n▸ The Light + Reel + Omniplex UK enrichment …")
            all_movies = enrich_trio_into_movies(
                all_movies,
                TARGET_DATE,
                match_filter=args.match,
                include_extra=bool(args.odeon_include_extra or not movies_data),
                skip_thelight=args.skip_thelight,
                skip_reel=args.skip_reel,
                skip_omniplex=args.skip_omniplex,
            )
        except Exception as exc:
            print(f"  ⚠ Trio (Light/Reel/Omniplex) enrichment failed (keeping other chains): {exc}")

    # Vue via Byparr (uses CinemaGuide UK Vue cinema_id/film_id/session_id!)
    if any((info.get("vue_sessions") or {}) for info in movies_data):
        try:
            bootstrap_vue()
            print(f"\n▸ Vue enrichment (Byparr) …")
            enrich_vue_parallel(movies_data)
            vue_summaries = {s["title"]: s for s in (compute_summary(info) for info in movies_data)}
            for title, vs in vue_summaries.items():
                if title in all_movies and vs.get("vue", {}).get("shows", 0) > 0:
                    all_movies[title]["vue"] = _merge_chain(all_movies[title].get("vue") or _recompute_chain([]), vs["vue"])
                    all_movies[title]["combined"] = _combine_chain_totals(*(all_movies[title].get(ck) or _recompute_chain([]) for ck in ALL_CHAIN_KEYS))
        except Exception as exc:
            print(f"  ⚠ Vue enrichment failed (keeping other chains): {exc}")

    # ODEON UK LAST (Byparr / Patchright Turnstile JWT)
    if not args.skip_odeon:
        try:
            print(f"\n▸ ODEON UK enrichment (last) …")
            all_movies = enrich_odeon_into_movies(
                all_movies,
                TARGET_DATE,
                match_filter=args.match,
                max_passes=args.odeon_retries,
                include_extra=bool(args.odeon_include_extra or not movies_data),
            )
        except Exception as exc:
            print(f"  ⚠ ODEON UK enrichment failed (keeping other chains): {exc}")

    # Filter if --output-filter-match set (custom workflow)
    if getattr(args, "output_filter_match", None):
        all_movies = {
            t: m for t, m in all_movies.items()
            if _fuzzy_title_score(t, args.output_filter_match) >= 0.85
            or args.output_filter_match.lower() in t.lower()
            or args.output_filter_match.lower() in (m.get("slug") or "").lower()
        }

    # Prune empty placeholder movies with 0 shows across all 7 chains
    all_movies = {t: m for t, m in all_movies.items() if (m.get("combined") or {}).get("shows", 0) > 0}

    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    fname = date_to_filename(TARGET_DATE)
    out_path = out_dir / fname
    payload = {
        "schema_version": 3,
        "target_date": TARGET_DATE,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": args.mode_label,
        "cinema_chains": list(ALL_CHAIN_NAMES),
        "top_n_movies": TOP_N_MOVIES,
        "data_sources": {
            "discovery": _LAST_DISCOVERY_SOURCE,
            "showtimes": "cinemaguide_uk",
            "merged_from": merge_stats,
            "movie_count": len(all_movies),
        },
        "movies": all_movies,
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    print(f"\n  → {out_path} written ({len(all_movies)} movie(s))")

    index_path = out_dir / "index.json"
    dates: Dict[str, Dict[str, str]] = {}
    if index_path.exists():
        try:
            dates = {d["date"]: d for d in json.loads(index_path.read_text()).get("dates", [])
                     if isinstance(d, dict) and "date" in d}
        except Exception:
            dates = {}
    dates[TARGET_DATE] = {"date": TARGET_DATE, "file": fname, "mode": args.mode_label}
    index_path.write_text(json.dumps({
        "schema_version": 3,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "cinema_chains": list(ALL_CHAIN_NAMES),
        "dates": sorted(dates.values(), key=lambda d: d["date"]),
    }, indent=2))
    print(f"  → {index_path} updated")
    _WATCHDOG_STOP.set()
    print(f"\n  Total time: {time.time() - t_start:.1f}s")
    return 0


# ─── Entry ─────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="7-Chain UK sharded scraper: Cineworld+Vue+Showcase+ODEON+The Light+Reel+Omniplex")
    parser.add_argument("--mode", choices=["full", "discover", "shard", "combine"],
                        default="full")
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--total-shards", type=int, default=TOP_N_MOVIES)
    parser.add_argument("--movies-json", default=None,
                        help="Inline JSON with movie list (legacy)")
    parser.add_argument("--movies-file", default=None,
                        help="Path to movies.json produced by --mode discover")
    parser.add_argument("--output", default=OUTPUT_DIR,
                        help="For discover: file path. For full/combine: directory")
    parser.add_argument("--shard-output", default=None)
    parser.add_argument("--shards-glob", default="shard-*.json")
    parser.add_argument("--match", default=None,
                        help="Filter discovery by case-insensitive substring "
                             "on title or slug (e.g. 'king')")
    parser.add_argument("--discover-max", type=int, default=None,
                        help="Max movies to collect during discovery "
                             "(default: TOP_N_MOVIES = 1000)")
    parser.add_argument("--max-pages", type=int, default=None,
                        help="Max Flicks genre pages to scan "
                             "(default: FLICKS_MAX_PAGES, or 8 when --match is set)")
    parser.add_argument("--merge-from", default=None,
                        help="Comma-separated dirs to merge prior data from "
                             "(e.g. 'data/advance,data/boxoffice')")
    parser.add_argument("--output-filter-match", default=None,
                        help="Filter final combined output to this substring "
                             "on title or slug")
    parser.add_argument("--mode-label", default="advance",
                        choices=["advance", "boxoffice", "custom", "full"])
    parser.add_argument("--skip-odeon", action="store_true",
                        help="Skip ODEON UK enrichment during combine/full")
    parser.add_argument("--skip-trio", action="store_true",
                        help="Skip The Light + Reel + Omniplex UK enrichment during combine/full")
    parser.add_argument("--skip-thelight", action="store_true",
                        help="Skip The Light Cinemas UK")
    parser.add_argument("--skip-reel", action="store_true",
                        help="Skip Reel Cinemas UK")
    parser.add_argument("--skip-omniplex", action="store_true",
                        help="Skip Omniplex Cinemas UK")
    parser.add_argument("--jwt-file", default=None,
                        help="Explicit path for persistent ODEON jwttoken.json cache (default: data/jwttoken.json)")
    parser.add_argument("--odeon-retries", type=int, default=2,
                        help="Max Retry Left passes for ODEON UK seatmaps (default: 2)")
    parser.add_argument("--odeon-include-extra", action="store_true",
                        help="Also add unmatched ODEON/Light/Reel/Omniplex Indian films to output JSON")
    parser.add_argument("--odeon-no-cache", action="store_true",
                        help="Bypass ODEON UK disk seatmap cache")
    parser.add_argument("--odeon-clear-cache",
                        choices=["none", "data", "proxies", "all"],
                        default="none",
                        help="Clear ODEON UK caches before fetching")
    args = parser.parse_args()

    global ODEON_USE_CACHE
    ODEON_USE_CACHE = not args.odeon_no_cache
    if args.odeon_clear_cache != "none":
        clear_caches(args.odeon_clear_cache)
    if args.jwt_file:
        set_odeon_jwt_cache_path(Path(args.jwt_file))

    if args.mode == "discover":
        return run_discovery_only(args)
    if args.mode == "shard":
        return run_shard(args)
    if args.mode == "combine":
        return run_combine(args)
    return run_full(args)


if __name__ == "__main__":
    sys.exit(main())
