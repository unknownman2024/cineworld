#!/usr/bin/env python3
"""
NordicBox — Dedicated ODEON Cinemas UK Box Office & Advance Booking Tracker (main.py)
Covers all ~100 UK ODEON locations via Vista OCAPI v1 + Patchright Turnstile Auto-JWT + GB/IE Proxy Pool (GBP)
with incremental Retry Left passes and mapped-show preservation (never loses previously mapped seatmaps).
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import csv
import datetime as dt
import json
import os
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
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Optional

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_CFFI_PROXY_CURL_OPTIONS: dict[Any, Any] = {}
try:
    from curl_cffi import requests as cffi_requests  # type: ignore

    try:
        from curl_cffi.curl import CurlOpt as _CffiCurlOpt  # type: ignore
    except ImportError:
        from curl_cffi import CurlOpt as _CffiCurlOpt  # type: ignore

    for _opt_name in ("PROXY_SSL_VERIFYPEER", "PROXY_SSL_VERIFYHOST", "SSL_VERIFYPEER", "SSL_VERIFYHOST"):
        if hasattr(_CffiCurlOpt, _opt_name):
            _CFFI_PROXY_CURL_OPTIONS[getattr(_CffiCurlOpt, _opt_name)] = 0
except ImportError:
    cffi_requests = None


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
)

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

MAPPED_STATUSES = {"live_seatmap", "sold_out", "live_sales_count"}


def _log(level: str, category: str, msg: str) -> None:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S")
    print(f"[{ts}] [{level.upper():5s}] [{category:8s}] {msg}", flush=True)


@dataclass
class ShowtimeRecord:
    id: str
    date: str
    time_local: str
    country: str
    currency: str
    chain: str
    theater_name: str
    city: str
    screen_name: str
    movie_id: str
    movie_title: str
    languages: list[str]
    nationalities: list[str]
    is_indian: bool
    telemetry_status: str
    telemetry_note: str
    total_seats: Optional[int]
    available_seats: Optional[int]
    sold_seats: Optional[int]
    occupancy_pct: Optional[float]
    ticket_price: Optional[float]
    gross_local: Optional[float]
    ticket_url: str
    show_start: str


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    return s


SESSION = make_session()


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
    r = SESSION.get(url, proxies=proxies, headers=headers, verify=False, timeout=timeout)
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
        r = SESSION.get(url, proxies=proxies, headers=headers, verify=False, timeout=timeout)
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
ODEON_UK_JWT_DISK_CACHE = Path("/tmp/odeon_uk_ocapi_jwt.json")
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
_ODEON_UK_SESSION_MEM: dict[str, Any] = {"token": None, "exp": 0.0, "proxy_url": None}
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
    _log("info", "cache", f"Cleared {target} caches")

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


def _harvest_odeon_uk_jwt_with_browser(
    proxy_url: Optional[str], target_origin: str = "https://www.odeon.co.uk"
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
            _log("error", "system", "Neither patchright nor playwright is installed for Turnstile JWT harvest")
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
    ua = _resolve_odeon_browser_ua(exec_path)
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

    route_label = proxy_url or "direct"
    try:
        with sync_pw() as p:
            base_args = [
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                f"--user-agent={ua}",
            ]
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
                _log("warn", "system", f"JWT browser launch failed ({route_label}): {type(last_launch_err).__name__}: {str(last_launch_err)[:180]}")
                return None

            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.on("request", lambda req: consider_tok(req.headers.get("authorization")))
                try:
                    page.goto(f"{target_origin}/", wait_until="domcontentloaded", timeout=20000)
                except Exception:
                    pass

                last_click_step = -10
                tried_cinemas = False
                last_title = ""
                last_url = ""
                last_len = 0
                last_cf = False
                for step in range(24):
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
                        _log("warn", "system", f"JWT route blocked by Cloudflare ({route_label} on {target_origin})")
                        return None
                    if cur_url.startswith("chrome-error://"):
                        _log("warn", "system", f"JWT route proxy error page ({route_label} · fwd ok={fwd_stats['ok']} err={fwd_stats['err']})")
                        return None

                    try:
                        html = page.content()
                    except Exception:
                        html = ""
                    last_len = len(html)
                    for tok in re.findall(r"eyJ[A-Za-z0-9_-]{30,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}", html):
                        consider_tok(tok)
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
                    if step >= 7 and not on_challenge and not title and len(html) < 300:
                        _log("warn", "system", f"JWT route empty page ({route_label} · fwd ok={fwd_stats['ok']} err={fwd_stats['err']})")
                        return None

                    if step - last_click_step >= 5:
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

                    if not tried_cinemas and step >= 14 and not on_challenge and not captured["token"]:
                        tried_cinemas = True
                        try:
                            page.goto(f"{target_origin}/cinemas/", wait_until="domcontentloaded", timeout=14000)
                        except Exception:
                            pass
                    page.wait_for_timeout(1000)
                if not captured["token"]:
                    _log(
                        "warn",
                        "system",
                        f"JWT route timed out ({route_label} on {target_origin}): title={last_title[:50]!r} url={last_url[:60]!r} len={last_len} cf={last_cf} fwd={fwd_stats['ok']}/{fwd_stats['err']}",
                    )
            finally:
                ctx.close()
    except Exception as exc:
        _log("warn", "system", f"JWT browser route error ({route_label}): {type(exc).__name__}: {str(exc)[:180]}")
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
            r = SESSION.get(u, headers={"User-Agent": "Mozilla/5.0"}, timeout=5, allow_redirects=True)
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
    _log(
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
        if exp and (exp - time.time()) > 300:
            return {
                "token": env_tok,
                "exp": exp,
                "proxy_url": os.environ.get("UK_PROXY_URL", "").strip() or None,
            }

    with _ODEON_UK_JWT_LOCK:
        if not force_refresh and _ODEON_UK_SESSION_MEM["token"] and (_ODEON_UK_SESSION_MEM["exp"] - time.time()) > 600:
            return dict(_ODEON_UK_SESSION_MEM)

        if not force_refresh and ODEON_UK_JWT_DISK_CACHE.exists():
            try:
                cached = json.loads(ODEON_UK_JWT_DISK_CACHE.read_text(encoding="utf-8"))
                tok = (cached.get("token") or "").strip()
                exp = _decode_odeon_uk_jwt_exp(tok) if tok else None
                if tok and exp and (exp - time.time()) > 600:
                    _ODEON_UK_SESSION_MEM.update(
                        {"token": tok, "exp": exp, "proxy_url": cached.get("proxyUrl") or cached.get("proxy_url")}
                    )
                    return dict(_ODEON_UK_SESSION_MEM)
            except Exception:
                pass

        disk_known = _read_odeon_uk_seat_proxy_disk()
        healthy = _get_odeon_uk_general_proxies()
        seat_fallback = [
            p
            for p in dict.fromkeys([*(_ODEON_UK_SEAT_PROXIES_CACHE.get("proxies") or []), *disk_known, *sorted(_ODEON_UK_KNOWN_SEAT_PROXIES)])
            if isinstance(p, str) and p.startswith(("http://", "https://", "socks5://", "socks4://")) and _has_any_uncooled_odeon_host(p)
        ]
        candidates: list[Optional[str]] = []
        for c in [*healthy[:16], *seat_fallback[:6], None]:
            if c not in candidates:
                candidates.append(c)
        candidates = candidates[:18]

        _log("info", "system", f"Harvesting fresh ODEON Turnstile JWT across {len(candidates)} route candidate(s)...")
        winner: dict[str, Optional[dict[str, Any]]] = {"sess": None}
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
                tok = _harvest_odeon_uk_jwt_with_browser(px, site)
                if tok:
                    exp = _decode_odeon_uk_jwt_exp(tok) or (time.time() + 10.5 * 3600)
                    rem_m = max(1, int((exp - time.time()) / 60))
                    with idx_lock:
                        if winner["sess"] is None:
                            winner["sess"] = {"token": tok, "exp": exp, "proxy_url": px}
                            _log("ok", "system", f"ODEON JWT harvested via {px or 'direct'} on {site} (~{rem_m}m valid)")
                    return

        workers = [0, 1] if len(candidates) > 1 else [0]
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(workers)) as wp:
            list(wp.map(worker, workers))

        if winner["sess"]:
            _ODEON_UK_SESSION_MEM.update(winner["sess"])
            try:
                ODEON_UK_JWT_DISK_CACHE.write_text(
                    json.dumps({"token": winner["sess"]["token"], "proxyUrl": winner["sess"]["proxy_url"]}),
                    encoding="utf-8",
                )
            except Exception:
                pass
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
                    r = SESSION.get(url, headers=hdrs, timeout=timeout)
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
            _ODEON_UK_SESSION_MEM["token"] = None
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
                r = SESSION.get(u, timeout=5)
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
        _log("info", "proxy", f"Reusing {len(cached_healthy)} active GB/IE exit IPs")
        return cached_healthy, None
    if not cached_healthy and time.time() < _ODEON_UK_SEAT_PROXIES_CACHE.get("empty_until", 0.0):
        _log("warn", "proxy", "Proxy discovery cooling down (0 clean exit IPs in recent scan)")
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
        _log("info", "proxy", f"Fast-checking {len(known_uncooled)} cached & general proxies...")
        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as qp:
            quick_healthy = dedupe_by_exit_ip([p for p in qp.map(probe_both_hosts, known_uncooled) if p])
        if len(quick_healthy) >= 3:
            _log(
                "ok",
                "proxy",
                f"Fast path ready: {len(quick_healthy)} healthy exit IPs ({', '.join(_extract_odeon_proxy_ip(p) for p in quick_healthy)})",
            )
            _ODEON_UK_SEAT_PROXIES_CACHE["empty_until"] = 0.0
            _ODEON_UK_SEAT_PROXIES_CACHE["proxies"] = quick_healthy
            _ODEON_UK_SEAT_PROXIES_CACHE["expires"] = time.time() + 600
            _write_odeon_uk_seat_proxy_disk(quick_healthy)
            return quick_healthy, sample_payload["data"]

    _log("info", "proxy", "Scanning Tier 1 GB/IE proxy sources...")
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
            r = SESSION.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=4.5)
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
    _log("info", "proxy", f"Tier 1 ({len(tier1_hps)} candidates) yielded {len(combined_healthy)} healthy exit IPs")

    if len(combined_healthy) < 12:
        _log("info", "proxy", "Expanding to Tier 2 European/NA CDN, API & CIDR-filtered proxy lists...")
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
        _log("info", "proxy", f"Tier 2 scan complete: {len(combined_healthy)} total unique exit IPs ready")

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


def fetch_odeon_uk_shows(
    date: str,
    scope: str,
    movie_filter: str,
    retry_left: bool = False,
    retry_id_set: Optional[set[str]] = None,
    mapped_id_set: Optional[set[str]] = None,
) -> tuple[list[ShowtimeRecord], str]:
    _log("info", "system", "Loading ODEON UK OCAPI Turnstile session...")
    sess = get_odeon_uk_session(force_refresh=False)
    if not sess:
        _log("error", "system", "ODEON UK Turnstile auto-JWT unavailable")
        return [], "ODEON UK Turnstile auto-JWT unavailable"

    rem_min = max(1, round((sess["exp"] - time.time()) / 60.0))
    _log("info", "system", f"OCAPI JWT ready ({rem_min}m remaining)")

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
        return [], "No ODEON UK sites returned"

    site_query = "&".join(f"siteIds={urllib.parse.quote(s['id'])}" for s in uk_sites)
    st_resp = _odeon_uk_ocapi_get(f"/showtimes/by-business-date/{date}?{site_query}", timeout=15, preferred_host=ODEON_UK_OCAPI_BASE)
    raw_showtimes = st_resp.get("showtimes") or []
    rel = st_resp.get("relatedData") or {}

    uk_site_by_id: dict[str, dict[str, Any]] = {}
    for s in [*uk_sites, *(rel.get("sites") or [])]:
        if not _is_odeon_ie_site(s):
            uk_site_by_id[s["id"]] = s

    film_by_id = {f["id"]: f for f in (rel.get("films") or [])}
    screen_by_id = {sc["id"]: sc for sc in (rel.get("screens") or [])}
    attr_by_id = {a["id"]: a for a in (rel.get("attributes") or [])}

    uk_raw_cnt = sum(1 for st in raw_showtimes if st.get("siteId") in uk_site_by_id)
    uk_matched: list[tuple[dict[str, Any], dict[str, Any], str, list[str], bool]] = []
    for st in raw_showtimes:
        sid = st.get("siteId")
        if sid not in uk_site_by_id:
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
        if scope == "indian" and not indian:
            continue
        if movie_filter and movie_filter.lower() not in title.lower():
            continue
        uk_matched.append((st, film, title, langs, indian))

    _log("info", "schedule", f"ODEON UK {date}: {uk_raw_cnt} total shows across {len(uk_sites)} cinemas -> {len(uk_matched)} matched ({scope})")

    def _interleave_movie_cinema(rows: list[tuple[dict[str, Any], dict[str, Any], str, list[str], bool]]) -> list[tuple[dict[str, Any], dict[str, Any], str, list[str], bool]]:
        def _rr(sub: list[tuple[dict[str, Any], dict[str, Any], str, list[str], bool]]) -> list[tuple[dict[str, Any], dict[str, Any], str, list[str], bool]]:
            by_movie: dict[str, list[tuple[dict[str, Any], dict[str, Any], str, list[str], bool]]] = {}
            for r in sub:
                by_movie.setdefault(r[2].lower(), []).append(r)
            queues = list(by_movie.values())
            out: list[tuple[dict[str, Any], dict[str, Any], str, list[str], bool]] = []
            idx = 0
            while True:
                added = False
                for q in queues:
                    if idx < len(q):
                        out.append(q[idx])
                        added = True
                if not added:
                    break
                idx += 1
            return out
        return _rr([r for r in rows if r[4]]) + _rr([r for r in rows if not r[4]])

    uk_matched = _interleave_movie_cinema(uk_matched)
    uk_cap = 160 if scope == "indian" else 40
    to_process = uk_matched[:uk_cap]
    if retry_left and retry_id_set:
        seen_ids = {it[0]["id"] for it in to_process}
        extras = [it for it in uk_matched if it[0]["id"] not in seen_ids and f"oduk-{it[0]['id']}" in retry_id_set]
        to_process.extend(extras)

    # 1. Fetch GBP ticket prices via general proxies (skipping already-mapped shows when retrying left)
    price_map: dict[str, Optional[float]] = {}
    price_misses = []
    now_s = time.time()
    for item in to_process:
        sid = item[0]["id"]
        rec_id = f"oduk-{sid}"
        hit = _ODEON_UK_PRICE_CACHE.get(sid)
        if hit and ((ODEON_USE_CACHE and now_s < hit[0]) or (retry_left and retry_id_set is not None and rec_id not in retry_id_set)):
            price_map[sid] = hit[1]
        elif retry_left and retry_id_set is not None and rec_id not in retry_id_set:
            continue
        else:
            price_misses.append(item)

    def fetch_price_one(item: tuple[dict[str, Any], dict[str, Any], str, list[str], bool]) -> tuple[str, Optional[float]]:
        sid = item[0]["id"]
        tprice: Optional[float] = None
        try:
            tp_resp = _odeon_uk_ocapi_get(f"/showtimes/{urllib.parse.quote(sid)}/ticket-prices", timeout=7, preferred_host=ODEON_UK_OCAPI_BASE)
            type_by_id = {t["id"]: t for t in ((tp_resp.get("relatedData") or {}).get("ticketTypes") or [])}
            adult_cands: list[tuple[int, float]] = []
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
            for sid, tp in price_pool.map(fetch_price_one, price_misses):
                price_map[sid] = tp

    # 2. Prepare seat-availability queue preserving already-mapped & fresh cached shows (when ODEON_USE_CACHE)
    if ODEON_USE_CACHE:
        _load_odeon_uk_avail_disk()
    avail_map: dict[str, tuple[dict[str, Any], bool, int]] = {}
    stale_fallback_map: dict[str, tuple[dict[str, Any], int]] = {}
    avail_misses = []
    cached_preserved_cnt = 0
    now_s = time.time()

    def show_label(item: tuple[dict[str, Any], dict[str, Any], str, list[str], bool]) -> str:
        st, _, title, _, _ = item
        site = uk_site_by_id.get(st.get("siteId") or "") or {}
        sname = (site.get("name") or {}).get("text") or "ODEON UK"
        t_str = ((st.get("schedule") or {}).get("startsAt") or "")[11:16] or "00:00"
        return f"{sname if sname.startswith('ODEON') else 'ODEON ' + sname} · {title} ({t_str})"

    for item in to_process:
        sid = item[0]["id"]
        rec_id = f"oduk-{sid}"
        is_explicit_retry = bool(retry_id_set is not None and rec_id in retry_id_set)
        is_mapped_prev = bool(mapped_id_set is not None and rec_id in mapped_id_set)

        if ODEON_USE_CACHE:
            hit = _ODEON_UK_AVAIL_CACHE.get(sid)
            if hit and (now_s - hit[1]) < ODEON_AVAIL_STALE_FALLBACK_SEC:
                age_min = max(0, round((now_s - hit[1]) / 60.0))
                fresh_enough = (retry_left and not is_explicit_retry) or (now_s < hit[0])
                if fresh_enough:
                    avail_map[sid] = (hit[2], False, age_min)
                    cached_preserved_cnt += 1
                    continue
                stale_fallback_map[sid] = (hit[2], age_min)

        if retry_left and is_mapped_prev and not is_explicit_retry:
            cached_preserved_cnt += 1
            continue

        avail_misses.append(item)

    avail_misses.sort(
        key=lambda it: (
            0 if (retry_id_set and f"oduk-{it[0]['id']}" in retry_id_set) else 1,
            1 if it[0]["id"] in stale_fallback_map else 0,
            0 if it[4] else 1,
        )
    )
    _log(
        "info",
        "seatmap",
        f"Seatmap queue: {len(avail_misses)} to fetch · {cached_preserved_cnt} preserved from {'cache/' if ODEON_USE_CACHE else ''}previous report" + ("" if ODEON_USE_CACHE else " (cache disabled)"),
    )

    seat_proxies: list[str] = []
    avail_updated_disk = False
    if avail_misses:
        sample_item = avail_misses[0]
        sample_id = sample_item[0]["id"]
        seat_proxies, sample_data = _get_odeon_uk_seat_avail_proxies(
            sess["token"], sample_id, ODEON_UK_OCAPI_BASE, bypass_empty_cooldown=retry_left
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
            _log("ok", "seatmap", f"{show_label(sample_item)} -> Mapped {sd_c}/{av_c + sd_c} seats (proxy probe)")

    remaining_misses = [it for it in avail_misses if it[0]["id"] not in avail_map]
    if remaining_misses and not seat_proxies:
        _log("error", "proxy", f"0 uncooled GB/IE proxies ready ({len(remaining_misses)} shows waiting for Retry Left)")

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
        if scope == "all":
            if active_lane_count <= 1:
                max_probes = min(24 if retry_left else 16, len(remaining_misses))
            else:
                max_probes = min(len(remaining_misses), 60, active_lane_count * 10)
        else:
            max_probes = min(35 if retry_left else 30, len(remaining_misses)) if active_lane_count <= 1 else min(len(remaining_misses), max(45, active_lane_count * 16))
        probes_to_run = remaining_misses[:max_probes]
        workers_cnt = 2 if active_lane_count <= 1 else min(8, max(2, len(active_proxies)))
        gap_sec = 0.24 if len(active_proxies) <= 1 else 0.09
        cursor_idx = {"i": 0}

        _log("info", "seatmap", f"Probing {len(probes_to_run)} seatmaps across {len(active_proxies)} IPs ({active_lane_count} Cloudflare lanes)...")
        if len(remaining_misses) > len(probes_to_run):
            _log("info", "seatmap", f"Quota pacing: {len(remaining_misses) - len(probes_to_run)} remaining for next Retry Left pass")

        def seat_worker(w_idx: int) -> None:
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
                                _log("ok", "seatmap", f"{show_label(item)} -> {sd_c}/{av_c + sd_c} sold{pr_txt} via {h_short} [{px_ip}] {int((time.time() - t0) * 1000)}ms")
                                break
                            if code == 429:
                                sec = ra or 300
                                last_reason = f"HTTP 429 on {h_short} [{px_ip}]"
                                _cool_odeon_uk_proxy(px, sec, host_base, "ip")
                                _log("warn", "proxy", f"IP {px_ip} rate-limited (HTTP 429) on {h_short} — cooled {sec}s")
                            elif code == 403:
                                last_reason = f"HTTP 403 on {h_short} [{px_ip}]"
                                _cool_odeon_uk_proxy(px, 600, host_base, "ip")
                                _log("warn", "proxy", f"IP {px_ip} blocked (HTTP 403) on {h_short} — cooled 600s")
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
                    _log("error", "seatmap", f"{show_label(item)} -> failed ({last_reason})")
                if fetched and cur_len > 0:
                    time.sleep(gap_sec)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers_cnt) as sp:
            list(sp.map(seat_worker, range(workers_cnt)))
        _write_odeon_uk_seat_proxy_disk(active_proxies)

    if avail_updated_disk:
        _write_odeon_uk_avail_disk()

    for item in to_process:
        sid = item[0]["id"]
        if sid not in avail_map and sid in stale_fallback_map:
            pl, age_m = stale_fallback_map[sid]
            avail_map[sid] = (pl, True, age_m)

    layout_lock = threading.Lock()
    layout_probes = {"left": 10}

    def build_odeon_record(item: tuple[dict[str, Any], dict[str, Any], str, list[str], bool]) -> ShowtimeRecord:
        st, film, title, langs, indian = item
        rec_id = f"oduk-{st['id']}"
        site = uk_site_by_id.get(st.get("siteId") or "") or {}
        site_label = (site.get("name") or {}).get("text") or "ODEON UK"
        theater_name = site_label if site_label.startswith("ODEON") else f"ODEON {site_label}"
        c_det = site.get("contactDetails") or {}
        city = (
            ((c_det.get("address") or {}).get("city"))
            or (((c_det.get("addressV2") or {}).get("line3") or {}).get("text"))
            or re.sub(r"^ODEON\s+(?:Luxe\s+)?", "", site_label, flags=re.I).strip()
            or "United Kingdom"
        )
        screen_name = ((screen_by_id.get(st.get("screenId") or "") or {}).get("name") or {}).get("text") or "Screen"
        starts_at = ((st.get("schedule") or {}).get("startsAt")) or f"{date}T00:00:00"
        time_local = starts_at[11:16] or "00:00"

        ticket_price = price_map.get(st["id"])
        total_seats: Optional[int] = None
        avail_seats: Optional[int] = None
        sold_seats: Optional[int] = None
        occ: Optional[float] = None
        status = "schedule_only"
        note = "Live schedule & GBP pricing via ODEON UK OCAPI v1"

        av_entry = avail_map.get(st["id"])
        av_resp = av_entry[0] if av_entry else None
        if av_resp and av_resp.get("seatAvailabilities"):
            avail = 0
            sold = 0
            for entry in av_resp.get("seatAvailabilities") or []:
                s_val = str(entry.get("status") or "")
                if s_val == "Available":
                    avail += 1
                elif s_val in ("Sold", "Unavailable", "Reserved", "Occupied"):
                    sold += 1
            total = avail + sold
            if total > 0:
                total_seats = total
                avail_seats = avail
                sold_seats = sold
                occ = round((sold / total) * 100.0, 1)
                status = "sold_out" if (avail == 0 or st.get("isSoldOut")) else "live_seatmap"
                if av_entry and av_entry[1]:
                    note = f"Cached live seatmap ({av_entry[2]}m ago — proxy quota cooldown) & GBP pricing via ODEON UK"
                else:
                    note = "Live per-seat availability & GBP pricing via ODEON UK OCAPI v1 (GB/IE Proxy)"

        if total_seats is None and st.get("seatLayoutId") and not (retry_left and retry_id_set is not None and rec_id not in retry_id_set):
            lid = st["seatLayoutId"]
            l_hit = _ODEON_UK_LAYOUT_CAP_CACHE.get(lid)
            if l_hit and time.time() < l_hit[0]:
                if l_hit[1]:
                    total_seats = l_hit[1]
                    note = "Live schedule, auditorium capacity & GBP pricing via ODEON UK OCAPI v1 (seatmap cooldown/paced)"
            else:
                can_probe = False
                with layout_lock:
                    if layout_probes["left"] > 0:
                        layout_probes["left"] -= 1
                        can_probe = True
                if can_probe:
                    try:
                        layout = _odeon_uk_ocapi_get(f"/seat-layouts/{urllib.parse.quote(lid)}", timeout=6, preferred_host=ODEON_UK_OCAPI_BASE)
                        areas = layout.get("areas") or (layout.get("seatLayout") or {}).get("areas") or []
                        cap = sum(len(row.get("seats") or []) for area in areas for row in (area.get("rows") or []))
                        _ODEON_UK_LAYOUT_CAP_CACHE[lid] = (time.time() + 24 * 3600, cap if cap > 0 else None)
                        if cap > 0:
                            total_seats = cap
                            note = "Live schedule, auditorium capacity & GBP pricing via ODEON UK OCAPI v1 (seatmap cooldown/paced)"
                    except Exception:
                        pass

        gross = round(sold_seats * ticket_price, 2) if (sold_seats is not None and ticket_price is not None) else None

        return ShowtimeRecord(
            id=rec_id,
            date=date,
            time_local=time_local,
            country="UK",
            currency="GBP",
            chain="ODEON UK",
            theater_name=theater_name,
            city=city,
            screen_name=screen_name,
            movie_id=f"ODUK-{film.get('id') or st.get('filmId', '')}",
            movie_title=title,
            languages=langs,
            nationalities=[],
            is_indian=indian,
            telemetry_status=status,
            telemetry_note=note,
            total_seats=total_seats,
            available_seats=avail_seats,
            sold_seats=sold_seats,
            occupancy_pct=occ,
            ticket_price=ticket_price,
            gross_local=gross,
            ticket_url=f"https://www.odeon.co.uk/ticketing/seat-picker/?showtimeId={urllib.parse.quote(st['id'])}",
            show_start=starts_at[:19],
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        uk_shows = list(pool.map(build_odeon_record, to_process))

    uk_live_cnt = sum(1 for r in uk_shows if r.telemetry_status in MAPPED_STATUSES)
    uk_note = f"Vista OCAPI v1 live across {len(uk_sites)} UK cinemas ({uk_raw_cnt} shows on date, {uk_live_cnt}/{len(uk_shows)} with live seatmaps & GBP pricing)"
    return uk_shows, uk_note


# ---------------------------------------------------------------------------
# MERGE PRESERVING MAPPED SHOWS (RETRY LEFT STATE)
# ---------------------------------------------------------------------------


def _record_key(rec: dict[str, Any]) -> str:
    rid = str(rec.get("id") or "").strip()
    if rid:
        return rid
    return f"{rec.get('movie_title', '')}|{rec.get('theater_name', '')}|{rec.get('show_start', '')}"


def load_existing_report_shows(json_path: Path) -> list[dict[str, Any]]:
    try:
        if not json_path.exists():
            return []
        raw = json.loads(json_path.read_text(encoding="utf-8"))
        shows = raw.get("shows") or []
        return [s for s in shows if isinstance(s, dict)]
    except Exception:
        return []


def merge_preserving_mapped(
    prev_rows: list[dict[str, Any]], next_records: list[ShowtimeRecord]
) -> list[ShowtimeRecord]:
    if not prev_rows:
        return next_records

    prev_by_key: dict[str, dict[str, Any]] = {_record_key(r): r for r in prev_rows}
    next_dicts = [asdict(r) for r in next_records]
    next_by_key: dict[str, dict[str, Any]] = {_record_key(r): r for r in next_dicts}

    merged_dicts: dict[str, dict[str, Any]] = {}

    for key, prev_r in prev_by_key.items():
        inc = next_by_key.get(key)
        if not inc:
            merged_dicts[key] = prev_r
            continue
        prev_mapped = prev_r.get("telemetry_status") in MAPPED_STATUSES
        next_mapped = inc.get("telemetry_status") in MAPPED_STATUSES

        if prev_mapped and not next_mapped:
            kept = dict(prev_r)
            if kept.get("ticket_price") is None and inc.get("ticket_price") is not None:
                kept["ticket_price"] = inc["ticket_price"]
                if kept.get("sold_seats") is not None:
                    kept["gross_local"] = round(float(kept["sold_seats"]) * float(kept["ticket_price"]), 2)
            merged_dicts[key] = kept
        elif not prev_mapped and not next_mapped:
            kept = dict(inc)
            if kept.get("total_seats") is None and prev_r.get("total_seats") is not None:
                kept["total_seats"] = prev_r["total_seats"]
                kept["telemetry_note"] = prev_r.get("telemetry_note", kept.get("telemetry_note", ""))
            if kept.get("ticket_price") is None and prev_r.get("ticket_price") is not None:
                kept["ticket_price"] = prev_r["ticket_price"]
            merged_dicts[key] = kept
        else:
            kept = dict(inc)
            if kept.get("ticket_price") is None and prev_r.get("ticket_price") is not None:
                kept["ticket_price"] = prev_r["ticket_price"]
            if kept.get("gross_local") is None and kept.get("sold_seats") is not None and kept.get("ticket_price") is not None:
                kept["gross_local"] = round(float(kept["sold_seats"]) * float(kept["ticket_price"]), 2)
            merged_dicts[key] = kept

    for key, inc in next_by_key.items():
        if key not in merged_dicts:
            merged_dicts[key] = inc

    out: list[ShowtimeRecord] = []
    valid_fields = set(ShowtimeRecord.__dataclass_fields__.keys())
    for d in merged_dicts.values():
        clean = {k: d.get(k) for k in valid_fields if k in d}
        if not clean.get("id"):
            clean["id"] = _record_key(d)
        out.append(ShowtimeRecord(**clean))
    return out


# ---------------------------------------------------------------------------
# CLI ENTRYPOINT & INCREMENTAL RETRY LEFT LOOP
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description="ODEON Cinemas UK Tracker (with Retry Left & Live Logs)")
    parser.add_argument("--date", default=dt.date.today().isoformat(), help="Target date YYYY-MM-DD")
    parser.add_argument("--scope", choices=["indian", "all"], default="indian")
    parser.add_argument("--movie", default="", help="Optional substring filter on movie title")
    parser.add_argument("--out-dir", default="output", help="Directory for JSON/CSV/Markdown artifacts")
    parser.add_argument(
        "--retry-left",
        action="store_true",
        help="Target only unmapped shows from existing output report without losing previously mapped seatmaps",
    )
    parser.add_argument(
        "--retry-passes",
        type=int,
        default=2,
        help="Maximum automatic retry passes within this run when unmapped shows remain (default: 2)",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Ignore existing output report and start clean (still merges within multi-pass retries)",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass snapshot caches and fetch live data directly from ODEON OCAPI",
    )
    parser.add_argument(
        "--clear-cache",
        choices=["none", "data", "proxies", "all"],
        default="none",
        help="Clear cached seatmaps, proxy pools/JWTs, or all caches before fetching",
    )
    args = parser.parse_args()

    global ODEON_USE_CACHE
    ODEON_USE_CACHE = not args.no_cache
    if args.clear_cache != "none":
        clear_caches(args.clear_cache)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"boxoffice_{args.date}_uk_{args.scope}.json"
    csv_path = out_dir / f"boxoffice_{args.date}_uk_{args.scope}.csv"

    prev_rows: list[dict[str, Any]] = [] if args.fresh else load_existing_report_shows(json_path)
    if prev_rows:
        prev_mapped = sum(1 for r in prev_rows if r.get("telemetry_status") in MAPPED_STATUSES)
        _log("info", "retry", f"Loaded existing UK report: {prev_mapped}/{len(prev_rows)} shows already mapped")

    total_passes = max(1, min(4, int(args.retry_passes)))
    current_rows = list(prev_rows)
    all_shows: list[ShowtimeRecord] = []
    uk_note = ""

    for pass_num in range(1, total_passes + 1):
        is_retry_pass = args.retry_left or (pass_num > 1)
        mapped_ids = {
            _record_key(r) for r in current_rows if r.get("telemetry_status") in MAPPED_STATUSES
        }
        left_ids = {
            _record_key(r) for r in current_rows if r.get("telemetry_status") not in MAPPED_STATUSES
        }

        if is_retry_pass and current_rows and not left_ids:
            _log("ok", "retry", f"All {len(mapped_ids)}/{len(current_rows)} shows are already mapped — no Retry Left pass needed")
            break

        if pass_num > 1:
            _log("info", "retry", f"Starting Pass {pass_num}/{total_passes}: retrying {len(left_ids)} remaining unmapped shows ({len(mapped_ids)} mapped preserved)")
            time.sleep(2.0)

        pass_shows, uk_note = fetch_odeon_uk_shows(
            args.date,
            args.scope,
            args.movie,
            retry_left=is_retry_pass and len(mapped_ids) > 0,
            retry_id_set=left_ids if (is_retry_pass and left_ids) else None,
            mapped_id_set=mapped_ids if mapped_ids else None,
        )

        all_shows = merge_preserving_mapped(current_rows, pass_shows)
        current_rows = [asdict(s) for s in all_shows]

        mapped_now = sum(1 for s in all_shows if s.telemetry_status in MAPPED_STATUSES)
        left_now = len(all_shows) - mapped_now
        _log("info", "retry", f"After Pass {pass_num}: {mapped_now}/{len(all_shows)} shows mapped ({left_now} left)")

        if left_now == 0:
            break

    if not all_shows and current_rows:
        valid_fields = set(ShowtimeRecord.__dataclass_fields__.keys())
        all_shows = [ShowtimeRecord(**{k: r.get(k) for k in valid_fields if k in r}) for r in current_rows]

    all_shows.sort(key=lambda s: s.show_start)

    mapped_cnt = sum(1 for s in all_shows if s.telemetry_status in MAPPED_STATUSES)
    left_cnt = len(all_shows) - mapped_cnt
    total_sold = sum(s.sold_seats or 0 for s in all_shows)
    total_cap = sum((s.total_seats or 0) for s in all_shows if s.total_seats is not None and s.sold_seats is not None)
    gross_gbp = round(sum((s.gross_local or 0.0) for s in all_shows if s.currency == "GBP"), 2)

    if uk_note:
        uk_note = re.sub(r"\d+/\d+\s+with live seatmaps", f"{mapped_cnt}/{len(all_shows)} with live seatmaps", uk_note)
    meta_notes = [f"UK — ODEON UK: {uk_note or f'{mapped_cnt}/{len(all_shows)} mapped'}"]

    payload: dict[str, Any] = {
        "date": args.date,
        "country": "uk",
        "scope": args.scope,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "notes": meta_notes,
        "summary": {
            "total_shows": len(all_shows),
            "mapped_shows": mapped_cnt,
            "left_shows": left_cnt,
            "mapped_ratio": f"{mapped_cnt}/{len(all_shows)}",
            "total_tickets_sold_live": total_sold,
            "total_seat_capacity_tracked": total_cap,
            "gross_nok": 0.0,
            "gross_eur": 0.0,
            "gross_gbp": gross_gbp,
        },
        "shows": [asdict(s) for s in all_shows],
    }

    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow([
            "ID", "Date", "Time", "Country", "Chain", "Theater", "City", "Screen",
            "Movie", "Languages", "IsIndian", "TelemetryStatus",
            "SoldSeats", "AvailableSeats", "TotalSeats", "OccupancyPct",
            "TicketPrice", "GrossLocal", "Currency", "TicketURL",
        ])
        for s in all_shows:
            writer.writerow([
                s.id, s.date, s.time_local, s.country, s.chain, s.theater_name, s.city, s.screen_name,
                s.movie_title, "/".join(s.languages), s.is_indian, s.telemetry_status,
                s.sold_seats if s.sold_seats is not None else "",
                s.available_seats if s.available_seats is not None else "",
                s.total_seats if s.total_seats is not None else "",
                s.occupancy_pct if s.occupancy_pct is not None else "",
                s.ticket_price if s.ticket_price is not None else "",
                s.gross_local if s.gross_local is not None else "",
                s.currency, s.ticket_url,
            ])

    md_lines = [
        f"## ODEON UK Box Office Report — {args.date} ({args.scope})",
        "",
        f"- **Mapped Seatmaps**: {mapped_cnt}/{len(all_shows)} ({left_cnt} left)",
        f"- **Live Tickets Sold**: {total_sold} (across {total_cap} mapped seats)",
        f"- **Tracked Gross**: £{gross_gbp:,.2f}",
        "",
        "| Time | Chain / Venue | Movie | Status | Sold / Cap | Occ % | Gross |",
        "| --- | --- | --- | --- | ---: | ---: | ---: |",
    ]
    for s in all_shows[:80]:
        sold_str = (
            f"{s.sold_seats}/{s.total_seats}"
            if (s.sold_seats is not None and s.total_seats is not None)
            else (f"{s.sold_seats} sold" if s.sold_seats is not None else "—")
        )
        occ_str = f"{s.occupancy_pct:.1f}%" if s.occupancy_pct is not None else "—"
        gross_str = f"£{s.gross_local:,.2f}" if s.gross_local is not None else "—"
        md_lines.append(
            f"| {s.time_local} | {s.chain} · {s.theater_name} | {s.movie_title} | "
            f"{s.telemetry_status} | {sold_str} | {occ_str} | {gross_str} |"
        )

    md_text = "\n".join(md_lines) + "\n"
    (out_dir / "summary.md").write_text(md_text, encoding="utf-8")

    summary_env = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_env:
        with open(summary_env, "a", encoding="utf-8") as sf:
            sf.write(md_text)

    _log("ok", "summary", f"Saved {json_path} & {csv_path} · {mapped_cnt}/{len(all_shows)} mapped ({left_cnt} left) · £{gross_gbp:,.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
