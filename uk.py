#!/usr/bin/env python3
"""Standalone UK Trio Box Office Tracker (Indian Movies).

Tracks live showtimes, seat-by-seat occupancy, exact GBP ticket prices,
and estimated gross revenue across three UK cinema chains in one run:
  1. The Light Cinemas UK (14 venues) — Glitterfish JSON API
  2. Reel Cinemas UK (16 venues) — 13 Jacro/TaPoS + 3 Admit-One venues
  3. Omniplex Cinemas UK (22 UK venues: England, Scotland, Northern Ireland)

Kept strictly separate from all other UK setups and runners.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import datetime as dt
import html
import http.cookiejar
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "en-GB,en;q=0.9",
}

_PRINT_LOCK = threading.Lock()


def log(level: str, tag: str, message: str) -> None:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%H:%M:%S")
    lvl = f"{level:<5}"
    t = f"{tag:<9}"
    with _PRINT_LOCK:
        print(f"[{ts}] [{lvl}] [{t}] {message}", flush=True)


class HttpResponse:
    def __init__(self, status_code: int, url: str, body: bytes) -> None:
        self.status_code = status_code
        self.url = url
        self._body = body
        self.text = body.decode("utf-8", "ignore")

    def json(self) -> Any:
        return json.loads(self.text)


class _CookieBag:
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


class HttpSession:
    """Zero-dependency HTTP session with cookie jar and transient retries."""

    def __init__(self, timeout: int = 20, retries: int = 2) -> None:
        self.timeout = timeout
        self.retries = retries
        self._jar = http.cookiejar.CookieJar()
        self.cookies = _CookieBag(self._jar)
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._jar))
        self.headers: Dict[str, str] = dict(DEFAULT_HEADERS)

    def _request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
    ) -> HttpResponse:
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
                    return HttpResponse(resp.status, resp.geturl(), resp.read())
            except urllib.error.HTTPError as e:
                body = e.read() if e.fp else b""
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                return HttpResponse(e.code, e.geturl(), body)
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
    ) -> HttpResponse:
        return self._request("GET", url, headers=headers, timeout=timeout)

    def post(
        self,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Dict[str, Any]] = None,
        json: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
    ) -> HttpResponse:
        return self._request("POST", url, headers=headers, data=data, json_body=json, timeout=timeout)


def make_session(timeout: int = 20) -> HttpSession:
    return HttpSession(timeout=timeout, retries=2)


# ---------------------------------------------------------------------------
# Indian Movie Detection
# ---------------------------------------------------------------------------

INDIAN_LANG_KEYWORDS = (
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

INDIAN_LANG_PAT = re.compile(
    r"\b("
    + "|".join(re.escape(k) for k in INDIAN_LANG_KEYWORDS)
    + r")\b|\((?:hin|tam|tel|mal|pun|kan|ben|mar|guj|urd)\)",
    re.I,
)

# Curated fallback keywords for untagged Indian titles in UK cinemas
INDIAN_TITLE_PAT = re.compile(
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

EXCLUDED_NON_INDIAN_PAT = re.compile(
    r"\b(the comeback king|lion king|king richard|king arthur|kingsman|kong)\b",
    re.I,
)


def detect_language(title: str) -> str:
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


def is_indian_movie(title: str, extra_text: str = "") -> bool:
    combined = f"{title} {extra_text}".strip()
    if not combined:
        return False
    if EXCLUDED_NON_INDIAN_PAT.search(title) and not INDIAN_LANG_PAT.search(combined):
        return False
    if INDIAN_LANG_PAT.search(combined):
        return True
    if INDIAN_TITLE_PAT.search(title):
        return True
    return False


def matches_scope(title: str, scope: str, movie_filter: str = "", extra_text: str = "") -> bool:
    t = (title or "").strip()
    if not t:
        return False
    if movie_filter:
        if movie_filter.lower() not in t.lower():
            return False
    if scope == "indian":
        return is_indian_movie(t, extra_text)
    return True


def clean_text(raw: str) -> str:
    s = re.sub(r"<[^>]+>", " ", raw or "")
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_time_hhmm(raw: str) -> str:
    s = (raw or "").strip().replace(".", ":")
    m = re.search(r"(\d{1,2}):(\d{2})", s)
    if not m:
        return s
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def parse_uk_date_to_iso(raw: str) -> str:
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


def parse_gbp(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return round(float(raw), 2)
    s = html.unescape(str(raw))
    m = re.search(r"(\d+(?:\.\d{1,2})?)", s)
    return round(float(m.group(1)), 2) if m else None


def show_id_key(chain: str, cinema_code: str, show_date: str, show_time: str, perf_id: str) -> str:
    return f"{chain}:{cinema_code}:{show_date}:{show_time}:{perf_id}"


def build_record(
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
        "show_key": show_id_key(chain, cinema_code, show_date, show_time, perf_id),
        "chain": chain,
        "cinema": cinema_name,
        "cinema_code": cinema_code,
        "region": region,
        "movie": movie,
        "language": language or detect_language(movie) or "Unknown",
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

THE_LIGHT_VENUES: List[Tuple[str, str]] = [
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


def _thelight_extract_token(sess: HttpSession, film_url: str, fallback_url: str) -> str:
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


def _thelight_pick_price(tickets_by_area: Dict[str, Any], area_code: str) -> Tuple[float, List[Dict[str, Any]]]:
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
        price = parse_gbp(t.get("Price"))
        if price is None or price <= 0:
            continue
        tiers.append({"label": title, "price_gbp": price})
        paid_prices.append(price)
        if adult_price is None and re.search(r"\badult\b|\bstandard\b", title, re.I):
            adult_price = price
    chosen = adult_price if adult_price is not None else (paid_prices[0] if paid_prices else 0.0)
    return round(chosen, 2), tiers


def _thelight_scrape_venue(
    name: str,
    slug: str,
    target_date: str,
    scope: str,
    movie_filter: str,
) -> List[Dict[str, Any]]:
    sess = make_session()
    base = f"https://{slug}.thelight.co.uk"
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M")
    date_key = target_date.replace("-", "")
    results: List[Dict[str, Any]] = []

    try:
        r = sess.get(f"{base}/resource/services/miniguide/data.ashx?d={stamp}", timeout=20)
        if r.status_code != 200:
            log("WARN", "thelight", f"{name}: miniguide HTTP {r.status_code}")
            return []
        m = re.search(r"(\{.*\})", r.text, re.S)
        if not m:
            log("WARN", "thelight", f"{name}: miniguide JSON missing")
            return []
        data = json.loads(m.group(1))
    except Exception as exc:
        log("WARN", "thelight", f"{name}: schedule error: {exc}")
        return []

    schedule = data.get("Schedule") or []
    candidate_shows: List[Dict[str, Any]] = []
    for prog in schedule:
        title = clean_text(str(prog.get("Title") or ""))
        if not matches_scope(title, scope, movie_filter):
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
                        "time": normalize_time_hhmm(str(s.get("Display") or "")),
                        "format": clean_text(str(s.get("FormatDisplay") or "2D")),
                        "css_class": str(s.get("CssClass") or ""),
                    }
                )

    if not candidate_shows:
        return []

    token = _thelight_extract_token(sess, candidate_shows[0]["prog_url"], f"{base}/")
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
                token = _thelight_extract_token(sess, ref_url, f"{base}/")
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
                token = _thelight_extract_token(sess, ref_url, f"{base}/")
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
                    build_record(
                        chain="The Light",
                        cinema_name=f"The Light {name}",
                        cinema_code=slug,
                        region="UK",
                        movie=sh["title"],
                        language=detect_language(sh["title"]),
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
            screen = clean_text(str(d.get("ScreenName") or ""))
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
                        p, tiers = _thelight_pick_price(tickets_by_area, area_code)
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
                build_record(
                    chain="The Light",
                    cinema_name=f"The Light {name}",
                    cinema_code=slug,
                    region="UK",
                    movie=sh["title"],
                    language=detect_language(sh["title"]),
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
            log("WARN", "thelight", f"{name} {sh['title']} {sh['time']}: {exc}")
            results.append(
                build_record(
                    chain="The Light",
                    cinema_name=f"The Light {name}",
                    cinema_code=slug,
                    region="UK",
                    movie=sh["title"],
                    language=detect_language(sh["title"]),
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
        log("OK", "thelight", f"{name}: {mapped_c}/{len(results)} mapped")
    return results


def scrape_thelight(target_date: str, scope: str, movie_filter: str) -> List[Dict[str, Any]]:
    log("INFO", "thelight", f"Scanning {len(THE_LIGHT_VENUES)} The Light UK venue(s) for {target_date}...")
    out: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        futs = [
            ex.submit(_thelight_scrape_venue, name, slug, target_date, scope, movie_filter)
            for name, slug in THE_LIGHT_VENUES
        ]
        for fut in concurrent.futures.as_completed(futs):
            try:
                out.extend(fut.result())
            except Exception as exc:
                log("WARN", "thelight", f"Worker error: {exc}")
    return out


# ---------------------------------------------------------------------------
# 2. REEL CINEMAS UK (16 venues: 13 Jacro/TaPoS + 3 Admit-One)
# ---------------------------------------------------------------------------

REEL_TAPOS_VENUES: List[Tuple[str, str, str]] = [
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

REEL_ADMITONE_VENUES: List[Tuple[str, str, str]] = [
    ("Hull", "hull", "https://reelhull.admit-one.co.uk"),
    ("Morecambe", "morecambe", "https://reelmorecambe.admit-one.co.uk"),
    ("Quinton", "quinton", "https://reelquinton.admit-one.co.uk"),
]


def _js_object_to_python(raw: str) -> Optional[Dict[str, Any]]:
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


def _reel_tapos_parse_tickets(bk_html: str) -> Tuple[List[Dict[str, Any]], str]:
    """Extract all ticket_data JS objects and sessionid_websales from actual_book HTML."""
    sm = re.search(r'sessionid_websales.*?encodeURIComponent\("([^"]+)"\)', bk_html, re.S)
    sess_id = sm.group(1) if sm else ""
    tickets: List[Dict[str, Any]] = []
    for m in re.finditer(r"ticket_data\[\d+\]\s*=\s*(\{.*?\});", bk_html, re.S):
        obj = _js_object_to_python(m.group(1))
        if obj:
            tickets.append(obj)
    return tickets, sess_id


def _reel_tapos_scrape_venue(
    name: str,
    slug: str,
    code: str,
    target_date: str,
    scope: str,
    movie_filter: str,
) -> List[Dict[str, Any]]:
    sess = make_session()
    films_url = f"https://reelcinemas.co.uk/{slug}/films/"
    results: List[Dict[str, Any]] = []

    try:
        r = sess.get(films_url, timeout=22)
        if r.status_code != 200:
            log("WARN", "reel", f"{name}: /films/ HTTP {r.status_code}")
            return []
        films_html = r.text
    except Exception as exc:
        log("WARN", "reel", f"{name}: /films/ error: {exc}")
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
        if not matches_scope(approx_title, scope, movie_filter):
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
            log("WARN", "reel", f"{name}: film page error {furl}: {exc}")
            continue

        # Exact film title from hidden input or <h1>
        tm = re.search(r'class=["\']conf_screen_film["\']\s+value=["\']([^"\']+)["\']', fhtml)
        if tm:
            movie_title = clean_text(tm.group(1))
        else:
            hm = re.search(r"<h1[^>]*>(.*?)</h1>", fhtml, re.S | re.I)
            movie_title = clean_text(hm.group(1)) if hm else approx_title
        if not matches_scope(movie_title, scope, movie_filter):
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
            bk_sess = make_session()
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
                perf_date = parse_uk_date_to_iso(dm.group(1)) if dm else ""
                perf_time = normalize_time_hhmm(dm.group(2)) if dm else fallback_time

                # Strictly keep only target_date!
                if perf_date and perf_date != target_date:
                    continue
                if not perf_date:
                    continue

                scr_m = re.search(r"<strong>\s*(Screen\s*[^<]+?)\s*</strong>", ah, re.I)
                screen = clean_text(scr_m.group(1)) if scr_m else ""

                tickets, sess_id = _reel_tapos_parse_tickets(ah)
                tiers: List[Dict[str, Any]] = []
                chosen_ticket: Optional[Dict[str, Any]] = None
                adult_price = 0.0
                for t in tickets:
                    desc = str(t.get("description") or "").strip()
                    price = parse_gbp(t.get("price")) or 0.0
                    if price > 0 and not t.get("cea_required") and not t.get("requires_membership"):
                        tiers.append({"label": desc, "price_gbp": price})
                        if chosen_ticket is None and re.search(r"\badult\b|\bstandard\b", desc, re.I):
                            chosen_ticket = dict(t)
                            adult_price = price
                if chosen_ticket is None:
                    for t in tickets:
                        price = parse_gbp(t.get("price")) or 0.0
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
                    build_record(
                        chain="Reel",
                        cinema_name=f"Reel {name}",
                        cinema_code=code,
                        region="UK",
                        movie=movie_title,
                        language=detect_language(movie_title),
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
                log("WARN", "reel", f"{name} perf {perfcode}: {exc}")

    if results:
        mapped_c = sum(1 for r in results if r["status"] == "mapped")
        log("OK", "reel", f"{name}: {mapped_c}/{len(results)} mapped")
    return results


def _parse_admitone_column_data(html_text: str, var_name: str) -> Tuple[int, int, int, Dict[str, int]]:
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


def _reel_admitone_scrape_venue(
    name: str,
    slug: str,
    ao_base: str,
    target_date: str,
    scope: str,
    movie_filter: str,
) -> List[Dict[str, Any]]:
    sess = make_session()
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
                if not matches_scope(approx_title, scope, movie_filter):
                    continue
                seen_perfs.setdefault(perf_id, (f"{site_base}{bpath}", approx_title, fslug))
        except Exception as exc:
            log("WARN", "reel", f"{name} ({path}): {exc}")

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
            perf_date = parse_uk_date_to_iso(dm.group(1)) if dm else ""
            if perf_date and perf_date != target_date:
                continue
            if not perf_date:
                continue

            tm = re.search(r"\b([0-2]\d:[0-5]\d)\b", re.sub(r"<script.*?</script>|<style.*?</style>", "", sh, flags=re.S | re.I))
            perf_time = tm.group(1) if tm else ""
            title_m = re.search(r"<title>\s*Reel Cinemas [^ (]+(?:\s+[^ (]+)*\s*\(([^)]+)\)\s*</title>", sh, re.I)
            movie_title = clean_text(title_m.group(1)) if title_m else approx_title
            if not matches_scope(movie_title, scope, movie_filter):
                continue

            total, sold, avail, _ = _parse_admitone_column_data(sh, "GlobalColumnData")
            if total == 0:
                total, sold, avail, _ = _parse_admitone_column_data(sh, "columnData")
            scr_m = re.search(r"\b(Screen\s*\d+[A-Za-z]?)\b", re.sub(r"<script.*?</script>", "", sh, flags=re.S | re.I), re.I)
            screen = scr_m.group(1) if scr_m else ""

            results.append(
                build_record(
                    chain="Reel",
                    cinema_name=f"Reel {name}",
                    cinema_code=f"AO_{slug.upper()}",
                    region="UK",
                    movie=movie_title,
                    language=detect_language(movie_title),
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
            log("WARN", "reel", f"{name} perf {perf_id}: {exc}")

    if results:
        mapped_c = sum(1 for r in results if r["status"] == "mapped")
        log("OK", "reel", f"{name} (Admit-One): {mapped_c}/{len(results)} mapped")
    return results


def scrape_reel(target_date: str, scope: str, movie_filter: str) -> List[Dict[str, Any]]:
    log(
        "INFO",
        "reel",
        f"Scanning {len(REEL_TAPOS_VENUES)} TaPoS + {len(REEL_ADMITONE_VENUES)} Admit-One Reel UK venue(s) for {target_date}...",
    )
    out: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        futs = [
            ex.submit(_reel_tapos_scrape_venue, name, slug, code, target_date, scope, movie_filter)
            for name, slug, code in REEL_TAPOS_VENUES
        ]
        futs += [
            ex.submit(_reel_admitone_scrape_venue, name, slug, ao_base, target_date, scope, movie_filter)
            for name, slug, ao_base in REEL_ADMITONE_VENUES
        ]
        for fut in concurrent.futures.as_completed(futs):
            try:
                out.extend(fut.result())
            except Exception as exc:
                log("WARN", "reel", f"Worker error: {exc}")
    return out


# ---------------------------------------------------------------------------
# 3. OMNIPLEX CINEMAS UK (22 UK venues — England, Scotland, Northern Ireland)
# ---------------------------------------------------------------------------

OMNIPLEX_UK_FALLBACK: List[Tuple[str, str, str]] = [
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

OMNIPLEX_UK_REGIONS = {"england", "scotland", "wales", "northern ireland"}


def discover_omniplex_uk_sites() -> List[Tuple[str, str, str]]:
    """Dynamically fetch UK Omniplex sites (excluding Rep. of Ireland)."""
    sess = make_session()
    try:
        r = sess.get("https://www.omniplexcinemas.co.uk/cinema/site", timeout=20)
        if r.status_code != 200:
            return OMNIPLEX_UK_FALLBACK
        sites: List[Tuple[str, str, str]] = []
        regions = re.split(r'<div class="region-group[^>]*>', r.text)[1:]
        for grp in regions:
            rm = re.search(r'<div class="region-header[^>]*>.*?<p[^>]*>(.*?)</p>', grp, re.S)
            region = clean_text(rm.group(1)) if rm else ""
            if region.lower() not in OMNIPLEX_UK_REGIONS:
                continue
            for item in re.split(r'<div class="site-selection-item[^>]*>', grp)[1:]:
                nm = re.search(r"<p[^>]*>(.*?)</p>", item, re.S)
                cm = re.search(r'value="(OMP_[A-Z0-9]+)"', item)
                if nm and cm:
                    sites.append((cm.group(1), clean_text(nm.group(1)), region))
        if len(sites) >= 15:
            return sites
    except Exception as exc:
        log("WARN", "omniplex", f"Site discovery fallback: {exc}")
    return OMNIPLEX_UK_FALLBACK


def _omniplex_parse_legend_prices(legend_html: str) -> Dict[str, float]:
    prices: Dict[str, float] = {}
    for item in re.split(r'<div[^>]*class="seatItem[^>]*>', legend_html)[1:]:
        nm = re.search(r'<div class="font-semibold"[^>]*>(.*?)</div>', item, re.S)
        pm = re.search(r'<div class="seatPrice"[^>]*>(.*?)</div>', item, re.S)
        if nm and pm:
            label = clean_text(nm.group(1)).lower()
            val = parse_gbp(pm.group(1))
            if val is not None and val > 0:
                prices[label] = val
    return prices


def _omniplex_scrape_venue(
    code: str,
    name: str,
    region: str,
    target_date: str,
    scope: str,
    movie_filter: str,
) -> List[Dict[str, Any]]:
    sess = make_session()
    sess.cookies.set("sitecode", code, domain="www.omniplexcinemas.co.uk")
    results: List[Dict[str, Any]] = []

    try:
        r = sess.get(
            f"https://www.omniplexcinemas.co.uk/cinema/showtimes?action=processFilters&filterDate={urllib.parse.quote(target_date)}",
            timeout=22,
        )
        if r.status_code != 200:
            log("WARN", "omniplex", f"{name} ({code}): showtimes HTTP {r.status_code}")
            return []
        sh_html = r.text
    except Exception as exc:
        log("WARN", "omniplex", f"{name} ({code}): showtimes error: {exc}")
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
            movie_title = clean_text(am.group(1))
            show_time = normalize_time_hhmm(am.group(2))
            screen = clean_text(am.group(3))
        else:
            continue

        if not matches_scope(movie_title, scope, movie_filter):
            continue

        is_sold_out = "issoldout" in attrs.lower()
        fmt = "3D" if "3d" in movie_title.lower() else ("MAXX" if "maxx" in screen.lower() else "2D")

        if is_sold_out:
            results.append(
                build_record(
                    chain="Omniplex",
                    cinema_name=f"Omniplex {name}",
                    cinema_code=code,
                    region=region,
                    movie=movie_title,
                    language=detect_language(movie_title),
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
                    build_record(
                        chain="Omniplex",
                        cinema_name=f"Omniplex {name}",
                        cinema_code=code,
                        region=region,
                        movie=movie_title,
                        language=detect_language(movie_title),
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
            total_seats, sold_seats, avail_seats, sold_by_type = _parse_admitone_column_data(bh, "columnData")
            scr_m = re.search(r"var\s+screen\s*=\s*'([^']+)'", bh)
            if scr_m:
                screen = clean_text(scr_m.group(1))

            # Map seat type IDs -> names
            type_id_to_name: Dict[str, str] = {}
            stm = re.search(r"var\s+seatTypes\s*=\s*(\[.*?\]);", bh, re.S)
            if stm:
                try:
                    for entry in json.loads(stm.group(1)):
                        if isinstance(entry, list) and len(entry) >= 3:
                            type_id_to_name[str(entry[0])] = clean_text(str(entry[2]))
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
                    tier_prices = _omniplex_parse_legend_prices(rl.text)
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
                build_record(
                    chain="Omniplex",
                    cinema_name=f"Omniplex {name}",
                    cinema_code=code,
                    region=region,
                    movie=movie_title,
                    language=detect_language(movie_title),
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
            log("WARN", "omniplex", f"{name} {movie_title} {show_time}: {exc}")
            results.append(
                build_record(
                    chain="Omniplex",
                    cinema_name=f"Omniplex {name}",
                    cinema_code=code,
                    region=region,
                    movie=movie_title,
                    language=detect_language(movie_title),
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
        log("OK", "omniplex", f"{name}: {mapped_c}/{len(results)} mapped")
    return results


def scrape_omniplex(target_date: str, scope: str, movie_filter: str) -> List[Dict[str, Any]]:
    sites = discover_omniplex_uk_sites()
    log("INFO", "omniplex", f"Scanning {len(sites)} Omniplex UK venue(s) for {target_date}...")
    out: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [
            ex.submit(_omniplex_scrape_venue, code, name, region, target_date, scope, movie_filter)
            for code, name, region in sites
        ]
        for fut in concurrent.futures.as_completed(futs):
            try:
                out.extend(fut.result())
            except Exception as exc:
                log("WARN", "omniplex", f"Worker error: {exc}")
    return out


# ---------------------------------------------------------------------------
# Incremental merge & reporting
# ---------------------------------------------------------------------------

def merge_preserving_mapped(existing: List[Dict[str, Any]], fresh: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Prefer authoritative fresh mapped records, keep older mapped records if fresh failed."""
    by_key: Dict[str, Dict[str, Any]] = {}
    for rec in existing:
        k = rec.get("show_key")
        if k:
            by_key[k] = rec
    for rec in fresh:
        k = rec.get("show_key")
        if not k:
            continue
        prev = by_key.get(k)
        if prev is None:
            by_key[k] = rec
        elif rec.get("status") == "mapped" or prev.get("status") != "mapped":
            by_key[k] = rec
    return sorted(
        by_key.values(),
        key=lambda r: (r.get("chain", ""), r.get("movie", ""), r.get("cinema", ""), r.get("time", "")),
    )


def summarize(records: List[Dict[str, Any]], target_date: str, scope: str, chains: List[str]) -> Dict[str, Any]:
    by_chain: Dict[str, Dict[str, Any]] = {}
    by_movie: Dict[str, Dict[str, Any]] = {}

    total_shows = len(records)
    mapped_shows = 0
    total_seats = 0
    total_sold = 0
    total_gross = 0.0

    for r in records:
        ch = r.get("chain", "Unknown")
        mv = r.get("movie", "Unknown")
        c_agg = by_chain.setdefault(
            ch,
            {"shows": 0, "mapped": 0, "cinemas": set(), "total_seats": 0, "sold_seats": 0, "gross_gbp": 0.0},
        )
        m_agg = by_movie.setdefault(
            mv,
            {"language": r.get("language", ""), "shows": 0, "mapped": 0, "chains": set(), "total_seats": 0, "sold_seats": 0, "gross_gbp": 0.0},
        )
        c_agg["shows"] += 1
        m_agg["shows"] += 1
        c_agg["cinemas"].add(r.get("cinema", ""))
        m_agg["chains"].add(ch)
        if r.get("status") == "mapped":
            mapped_shows += 1
            c_agg["mapped"] += 1
            m_agg["mapped"] += 1
            ts = int(r.get("total_seats") or 0)
            sd = int(r.get("sold_seats") or 0)
            gr = float(r.get("gross_gbp") or 0.0)
            total_seats += ts
            total_sold += sd
            total_gross += gr
            c_agg["total_seats"] += ts
            c_agg["sold_seats"] += sd
            c_agg["gross_gbp"] += gr
            m_agg["total_seats"] += ts
            m_agg["sold_seats"] += sd
            m_agg["gross_gbp"] += gr

    chain_out = {}
    for ch, d in sorted(by_chain.items()):
        occ = round((d["sold_seats"] / d["total_seats"]) * 100.0, 2) if d["total_seats"] > 0 else 0.0
        chain_out[ch] = {
            "shows": d["shows"],
            "mapped": d["mapped"],
            "cinemas": len(d["cinemas"]),
            "total_seats": d["total_seats"],
            "sold_seats": d["sold_seats"],
            "occupancy_pct": occ,
            "gross_gbp": round(d["gross_gbp"], 2),
        }

    movie_out = {}
    for mv, d in sorted(by_movie.items(), key=lambda kv: (-kv[1]["gross_gbp"], -kv[1]["sold_seats"], kv[0])):
        occ = round((d["sold_seats"] / d["total_seats"]) * 100.0, 2) if d["total_seats"] > 0 else 0.0
        movie_out[mv] = {
            "language": d["language"],
            "chains": sorted(d["chains"]),
            "shows": d["shows"],
            "mapped": d["mapped"],
            "total_seats": d["total_seats"],
            "sold_seats": d["sold_seats"],
            "occupancy_pct": occ,
            "gross_gbp": round(d["gross_gbp"], 2),
        }

    return {
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "date": target_date,
        "scope": scope,
        "chains_requested": chains,
        "currency": "GBP",
        "totals": {
            "shows": total_shows,
            "mapped": mapped_shows,
            "unmapped": total_shows - mapped_shows,
            "total_seats": total_seats,
            "sold_seats": total_sold,
            "occupancy_pct": round((total_sold / total_seats) * 100.0, 2) if total_seats > 0 else 0.0,
            "gross_gbp": round(total_gross, 2),
        },
        "by_chain": chain_out,
        "by_movie": movie_out,
        "shows": records,
    }


def write_outputs(out_dir: Path, payload: Dict[str, Any]) -> Tuple[Path, Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"boxoffice_{payload['date']}_uk_trio_{payload['scope']}"
    json_path = out_dir / f"{stem}.json"
    csv_path = out_dir / f"{stem}.csv"
    md_path = out_dir / f"{stem}_summary.md"

    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    cols = [
        "chain",
        "cinema",
        "cinema_code",
        "region",
        "movie",
        "language",
        "date",
        "time",
        "screen",
        "format",
        "perf_id",
        "total_seats",
        "sold_seats",
        "available_seats",
        "occupancy_pct",
        "avg_ticket_gbp",
        "gross_gbp",
        "status",
        "source_note",
        "booking_url",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in payload["shows"]:
            w.writerow(r)

    totals = payload["totals"]
    lines = [
        f"# UK Trio Box Office — {payload['date']} ({payload['scope'].title()})",
        "",
        f"**Chains:** The Light Cinemas · Reel Cinemas UK · Omniplex Cinemas UK  ",
        f"**Mapped Shows:** {totals['mapped']}/{totals['shows']} · **Sold Seats:** {totals['sold_seats']:,}/{totals['total_seats']:,} ({totals['occupancy_pct']:.1f}%) · **Gross:** £{totals['gross_gbp']:,.2f}",
        "",
        "## By Chain",
        "| Chain | Cinemas | Shows | Mapped | Sold / Total | Occ % | Gross (GBP) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for ch, d in payload["by_chain"].items():
        lines.append(
            f"| {ch} | {d['cinemas']} | {d['shows']} | {d['mapped']} | {d['sold_seats']:,} / {d['total_seats']:,} | {d['occupancy_pct']:.1f}% | £{d['gross_gbp']:,.2f} |"
        )
    if payload["by_movie"]:
        lines += [
            "",
            "## By Movie",
            "| Movie | Language | Chains | Shows | Mapped | Sold / Total | Occ % | Gross (GBP) |",
            "|---|---|---|---:|---:|---:|---:|---:|",
        ]
        for mv, d in payload["by_movie"].items():
            lines.append(
                f"| {mv} | {d['language']} | {', '.join(d['chains'])} | {d['shows']} | {d['mapped']} | {d['sold_seats']:,} / {d['total_seats']:,} | {d['occupancy_pct']:.1f}% | £{d['gross_gbp']:,.2f} |"
            )
    md_text = "\n".join(lines) + "\n"
    md_path.write_text(md_text, encoding="utf-8")

    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary:
        try:
            with open(gh_summary, "a", encoding="utf-8") as fh:
                fh.write(md_text)
        except Exception:
            pass

    return json_path, csv_path, md_path


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Standalone UK Trio Tracker (The Light + Reel + Omniplex UK)")
    p.add_argument("--date", default=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"), help="Target date YYYY-MM-DD")
    p.add_argument("--scope", choices=("indian", "all"), default="indian", help="Filter scope (default: indian)")
    p.add_argument("--chains", default="thelight,reel,omniplex", help="Comma-separated: thelight,reel,omniplex")
    p.add_argument("--movie", default="", help="Optional case-insensitive movie title filter")
    p.add_argument("--out-dir", default="output", help="Output directory")
    p.add_argument("--fresh", action="store_true", help="Ignore any existing JSON file for this date")
    p.add_argument("--retry-passes", type=int, default=1, help="Extra retry pass(es) if any chain had unmapped shows")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    target_date = args.date.strip()
    try:
        dt.datetime.strptime(target_date, "%Y-%m-%d")
    except ValueError:
        log("ERROR", "args", f"Invalid --date {target_date!r}; expected YYYY-MM-DD")
        return 2

    chains = [c.strip().lower() for c in args.chains.split(",") if c.strip()]
    out_dir = Path(args.out_dir)
    stem = f"boxoffice_{target_date}_uk_trio_{args.scope}"
    existing_path = out_dir / f"{stem}.json"
    existing_records: List[Dict[str, Any]] = []
    if not args.fresh and existing_path.exists():
        try:
            prev = json.loads(existing_path.read_text(encoding="utf-8"))
            if isinstance(prev.get("shows"), list):
                existing_records = prev["shows"]
                log("INFO", "merge", f"Loaded {len(existing_records)} existing show(s) from {existing_path}")
        except Exception:
            pass

    t0 = time.time()
    fresh_records: List[Dict[str, Any]] = []
    for pass_idx in range(1, max(1, args.retry_passes) + 1):
        pass_records: List[Dict[str, Any]] = []
        if "thelight" in chains:
            pass_records.extend(scrape_thelight(target_date, args.scope, args.movie))
        if "reel" in chains:
            pass_records.extend(scrape_reel(target_date, args.scope, args.movie))
        if "omniplex" in chains:
            pass_records.extend(scrape_omniplex(target_date, args.scope, args.movie))

        fresh_records = merge_preserving_mapped(fresh_records, pass_records)
        unmapped = sum(1 for r in fresh_records if r.get("status") not in ("mapped", "sold_out"))
        mapped = sum(1 for r in fresh_records if r.get("status") == "mapped")
        log("INFO", "pass", f"Pass {pass_idx}: {mapped}/{len(fresh_records)} mapped ({unmapped} unmapped)")
        if unmapped == 0 or pass_idx >= args.retry_passes:
            break
        time.sleep(2.0)

    merged = merge_preserving_mapped(existing_records, fresh_records)
    payload = summarize(merged, target_date, args.scope, chains)
    json_path, csv_path, md_path = write_outputs(out_dir, payload)

    tot = payload["totals"]
    elapsed = time.time() - t0
    log(
        "OK",
        "summary",
        f"Saved {json_path}, {csv_path}, {md_path} · {tot['mapped']}/{tot['shows']} mapped · "
        f"{tot['sold_seats']:,}/{tot['total_seats']:,} seats ({tot['occupancy_pct']:.1f}%) · "
        f"£{tot['gross_gbp']:,.2f} in {elapsed:.1f}s",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
