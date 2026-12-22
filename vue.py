#!/usr/bin/env python3
"""
Vue UK — "King" (2026) — 2026-12-24

Flicks removed. "King" hardcoded. No /auth/token call — Vue data endpoints
are readable with a fingerprinted session alone. turnstile-curl is an
optional fallback if a 403 interstitial ever appears.
"""

import json
import os
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple, Set

from curl_cffi import requests as cffi_requests

# ─── config ────────────────────────────────────────────────────────────────
TARGET_DATE = os.getenv("TARGET_DATE", "2026-12-24")
VUE_BASE = "https://www.myvue.com"
VUE_API = f"{VUE_BASE}/api/microservice"

TARGET_MOVIE = {
    "title": os.getenv("TARGET_TITLE", "King"),
    "vue_film_id": os.getenv("TARGET_FILM_ID", "HO00020262"),
}

MAX_WORKERS = 8

# Optional: set PEAK_API_KEY to enable turnstile-curl fallback on 403.
# Free key at https://peak.fo — 1,000 solves included.
PEAK_API_KEY = os.getenv("PEAK_API_KEY")

IMPERSONATE_CANDIDATES = ("chrome131", "chrome124", "chrome120", "chrome")

BASE_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-GB,en;q=0.9",
    "Origin": VUE_BASE,
    "Referer": f"{VUE_BASE}/",
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

SESSION: Optional[cffi_requests.Session] = None


# ─── safe price parser ────────────────────────────────────────────────────
def safe_price(raw: Any) -> float:
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str):
        return 0.0
    cleaned = re.sub(r"[^0-9.]", "", raw)
    if not cleaned or cleaned == ".":
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


# ─── session factory ──────────────────────────────────────────────────────
def make_session() -> cffi_requests.Session:
    last_err = None
    for target in IMPERSONATE_CANDIDATES:
        try:
            sess = cffi_requests.Session(impersonate=target)
            sess.get(f"{VUE_BASE}/", timeout=15)
            print(f"  ✓ session created with impersonate={target!r}")
            return sess
        except Exception as exc:
            last_err = exc
            print(f"  · impersonate={target!r} unavailable: {exc}")
    raise RuntimeError(f"No supported impersonate target. Last error: {last_err}")


# ─── optional Turnstile fallback ──────────────────────────────────────────
def try_turnstile_fallback(url: str, resp: Any) -> bool:
    """If resp is a Cloudflare challenge and PEAK_API_KEY is set, solve once."""
    if not PEAK_API_KEY:
        return False
    try:
        from turnstile_curl import solve
    except ImportError:
        print("  · turnstile-curl not installed (pip install turnstile-curl)")
        return False

    # Check for Cloudflare interstitial markers
    text = resp.text or ""
    headers = resp.headers or {}
    if not (
        "cf-chl" in str(headers).lower()
        or "Just a moment" in text
        or "Checking your browser" in text
        or "turnstile" in text.lower()
    ):
        return False

    print("  ▸ Cloudflare challenge detected — solving via turnstile-curl …")
    try:
        token = solve(url)  # reads PEAK_API_KEY from env
        # Inject the token as a cookie and retry
        SESSION.cookies.set("cf_clearance", token, domain=".myvue.com", path="/")
        print("  ✓ cf_clearance injected")
        return True
    except Exception as exc:
        print(f"  · turnstile-curl failed: {exc}")
        return False


# ─── Vue API helpers ─────────────────────────────────────────────────────
def vue_get(path: str, retry_with_turnstile: bool = True) -> Dict[str, Any]:
    """GET a Vue API path. No token is required for read endpoints."""
    assert SESSION is not None
    url = f"{VUE_API}{path}"
    r = SESSION.get(url, headers=BASE_HEADERS, timeout=20)

    if r.status_code == 403 and retry_with_turnstile:
        if try_turnstile_fallback(url, r):
            r = SESSION.get(url, headers=BASE_HEADERS, timeout=20)

    r.raise_for_status()
    return r.json()


def normalize_cinema(c: Any) -> Optional[Dict[str, str]]:
    if not isinstance(c, dict):
        return None
    cid = c.get("cinemaId") or c.get("id") or c.get("siteId") or c.get("venueId")
    if cid is None:
        return None
    return {"cinemaId": str(cid),
            "name": c.get("name") or c.get("cinemaName") or f"Vue {cid}"}


def fetch_all_cinemas() -> List[Dict[str, str]]:
    for url in ["/showings/cinemas?country=GB&pageSize=500",
                "/showings/cinemas?country=GB"]:
        try:
            data = vue_get(url)
            flat = []
            for item in (data.get("result") or []):
                if isinstance(item, dict) and "cinemas" in item:
                    flat.extend(item["cinemas"])
                else:
                    flat.append(item)
            cinemas = [n for n in (normalize_cinema(c) for c in flat) if n]
            if len(cinemas) > 20:
                print(f"  ✓ {len(cinemas)} cinemas via {url}")
                return cinemas
        except Exception as exc:
            print(f"  · {url} failed: {exc}")

    print("  · falling back to /cinemas HTML scrape")
    r = SESSION.get(f"{VUE_BASE}/cinemas",
                    headers={**BASE_HEADERS, "Accept": "text/html,*/*"}, timeout=30)
    pairs = list(dict.fromkeys(re.findall(r"/cinema/([a-z0-9-]+)/(\d{3,5})", r.text)))
    return [{"cinemaId": cid,
             "name": "Vue " + " ".join(w.capitalize() for w in slug.split("-"))}
            for slug, cid in pairs]


def fetch_sessions_for(cinema_id: str, cinema_name: str, film_id: str) -> List[Dict[str, Any]]:
    data = vue_get(f"/showings/cinemas/{cinema_id}/films"
                   f"?filmId={film_id}&includesSession=true")
    out = []
    for film in data.get("result", []):
        for group in film.get("showingGroups", []):
            if (group.get("date") or "")[:10] != TARGET_DATE:
                continue
            for s in group.get("sessions", []):
                out.append({"cinemaId": cinema_id, "cinemaName": cinema_name,
                            "filmId": film_id, "sessionId": s["sessionId"],
                            "date": TARGET_DATE,
                            "time": (s.get("sessionDateTime") or "")[11:16],
                            "formattedPrice": s.get("formattedPrice") or "0"})
    return out


def fetch_seat_stats(sess: Dict[str, Any]) -> Dict[str, Any]:
    data = vue_get(f"/booking/Session/{sess['cinemaId']}/{sess['sessionId']}/seats")
    return {"session": sess, "seats": data.get("result", {})}


def parse_seat_totals(seats: Dict[str, Any]) -> Tuple[int, int]:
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


# ─── main ───────────────────────────────────────────────────────────────
def main() -> int:
    global SESSION
    title, film_id = TARGET_MOVIE["title"], TARGET_MOVIE["vue_film_id"]
    print(f"▸ Vue UK — {title} — {TARGET_DATE}")
    print(f"  target film: {title}  (Vue ID {film_id})")
    t_start = time.time()

    print("\n▸ creating HTTP session …")
    SESSION = make_session()
    SESSION.headers.update(BASE_HEADERS)

    print("\n▸ fetching Vue cinema directory …")
    cinemas = fetch_all_cinemas()
    print(f"  {len(cinemas)} Vue cinemas")

    print(f"\n▸ fetching {TARGET_DATE} sessions for {title} …")
    all_sessions: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futs = {pool.submit(fetch_sessions_for, c["cinemaId"], c["name"], film_id): c
                for c in cinemas}
        for fut in as_completed(futs):
            try:
                all_sessions.extend(fut.result())
            except Exception:
                pass

    print(f"  {len(all_sessions)} session(s) on {TARGET_DATE}")
    if not all_sessions:
        print("No sessions — nothing to do.")
        return 0

    print(f"\n▸ fetching seat maps for {len(all_sessions)} session(s) …")
    seat_results: List[Dict[str, Any]] = []
    failed = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futs = {pool.submit(fetch_seat_stats, s): s for s in all_sessions}
        done = 0
        for fut in as_completed(futs):
            done += 1
            try:
                seat_results.append(fut.result())
            except Exception:
                failed += 1
            if done % 20 == 0 or done == len(all_sessions):
                print(f"    … {done}/{len(all_sessions)} ({failed} failed)")

    by_film = defaultdict(lambda: {"shows": 0, "tickets": 0, "capacity": 0,
                                   "gross": 0.0, "venues": set()})
    for r in seat_results:
        sess = r["session"]
        total, sold = parse_seat_totals(r["seats"])
        if total == 0:
            continue
        price = safe_price(sess.get("formattedPrice"))
        d = by_film[sess["filmId"]]
        d["shows"] += 1; d["tickets"] += sold
        d["capacity"] += total; d["gross"] += sold * price
        d["venues"].add(sess["cinemaId"])

    print("\n" + "═" * 96)
    print(f"  VUE UK — {title.upper()} — {TARGET_DATE}")
    print("═" * 96)
    print(f"  {'Film':<34s} {'Shows':>6s} {'Venues':>7s} {'Tickets':>8s} "
          f"{'Capacity':>10s} {'Occ%':>7s} {'Gross':>9s}")
    print("  " + "─" * 92)
    T = {"s": 0, "t": 0, "c": 0, "g": 0.0}
    all_venues: Set[str] = set()
    for fid in sorted(by_film):
        d = by_film[fid]
        occ = (d["tickets"] / d["capacity"] * 100) if d["capacity"] else 0.0
        print(f"  {title[:34]:<34s} {d['shows']:>6d} {len(d['venues']):>7d} "
              f"{d['tickets']:>8,d} {d['capacity']:>10,d} "
              f"{occ:>6.1f}% £{d['gross']:>8,.0f}")
        T["s"] += d["shows"]; T["t"] += d["tickets"]
        T["c"] += d["capacity"]; T["g"] += d["gross"]
        all_venues.update(d["venues"])
    print("  " + "─" * 92)
    occ_t = (T["t"] / T["c"] * 100) if T["c"] else 0.0
    print(f"  {'TOTAL':<34s} {T['s']:>6d} {len(all_venues):>7d} {T['t']:>8,d} "
          f"{T['c']:>10,d} {occ_t:>6.1f}% £{T['g']:>8,.0f}")
    print("═" * 96)

    for fid in sorted(by_film):
        print(f"\n▸ {title} — per-venue ({TARGET_DATE}):")
        print(f"  {'Venue':<44s} {'Shows':>6s} {'Sold':>6s} {'Total':>6s} {'Occ%':>7s}")
        print("  " + "─" * 74)
        vs = defaultdict(lambda: {"shows": 0, "sold": 0, "total": 0})
        for r in seat_results:
            if r["session"]["filmId"] != fid:
                continue
            t, s = parse_seat_totals(r["seats"])
            cname = r["session"]["cinemaName"]
            vs[cname]["shows"] += 1; vs[cname]["sold"] += s; vs[cname]["total"] += t
        for cname in sorted(vs):
            v = vs[cname]
            occ = (v["sold"] / v["total"] * 100) if v["total"] else 0.0
            print(f"  {cname:<44s} {v['shows']:>6d} {v['sold']:>6d} "
                  f"{v['total']:>6d} {occ:>6.1f}%")

    elapsed = time.time() - t_start
    print(f"\n  Total time  : {elapsed:.1f}s")
    print(f"  Failed seats: {failed}")

    out = {"date": TARGET_DATE,
           "film": {"title": title, "vue_film_id": film_id,
                    "shows": T["s"], "tickets": T["t"], "capacity": T["c"],
                    "gross": round(T["g"], 2), "venues": len(all_venues)},
           "sessions_total": len(all_sessions),
           "seats_fetched": len(seat_results),
           "seats_failed": failed,
           "elapsed_seconds": round(elapsed, 1),
           "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    fname = f"vue_king_{TARGET_DATE}.json"
    with open(fname, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2, default=str)
    print(f"  → {fname} written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
