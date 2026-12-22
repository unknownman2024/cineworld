#!/usr/bin/env python3
"""
Vue UK — "King" (2026) — 2026-12-24

Six-method Cloudflare bypass waterfall, tried in order until one succeeds:
  1. curl_cffi          — TLS-impersonated HTTP (fastest, no browser)
  2. Patchright         — stealth Chromium via Playwright API
  3. Nodriver           — async CDP-driven Chrome
  4. SeleniumBase UC    — Turnstile-clicking Chrome (needs xvfb)
  5. Camoucat           — Firefox-based anti-detect browser
  6. Scrapling          — all-in-one with solve_cloudflare=True

Target endpoint: GET /api/microservice/showings/cinemas?country=GB&pageSize=500
(no guest token required — token only gates /films and /booking endpoints)
"""

import asyncio
import json
import os
import re
import sys
import time
import traceback
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple, Set

TARGET_DATE = os.getenv("TARGET_DATE", "2026-12-24")
VUE_BASE = "https://www.myvue.com"
VUE_API = f"{VUE_BASE}/api/microservice"

TARGET_MOVIE = {
    "title": os.getenv("TARGET_TITLE", "King"),
    "vue_film_id": os.getenv("TARGET_FILM_ID", "HO00020262"),
}

CINEMAS_URL = f"{VUE_API}/showings/cinemas?country=GB&pageSize=500"

# ─── shared helpers ────────────────────────────────────────────────────────
def safe_price(raw: Any) -> float:
    if raw is None: return 0.0
    if isinstance(raw, (int, float)): return float(raw)
    if not isinstance(raw, str): return 0.0
    cleaned = re.sub(r"[^0-9.]", "", raw)
    if not cleaned or cleaned == ".": return 0.0
    try: return float(cleaned)
    except ValueError: return 0.0


def normalize_cinema(c: Any) -> Optional[Dict[str, str]]:
    if not isinstance(c, dict): return None
    cid = c.get("cinemaId") or c.get("id") or c.get("siteId") or c.get("venueId")
    if cid is None: return None
    return {"cinemaId": str(cid),
            "name": c.get("name") or c.get("cinemaName") or f"Vue {cid}"}


def flatten_cinemas(payload: Dict[str, Any]) -> List[Dict[str, str]]:
    flat: List[Any] = []
    for item in (payload.get("result") or []):
        if isinstance(item, dict) and "cinemas" in item:
            flat.extend(item["cinemas"])
        else:
            flat.append(item)
    return [n for n in (normalize_cinema(c) for c in flat) if n]


# ═══════════════════════════════════════════════════════════════════════════
# METHOD 1: curl_cffi — TLS-impersonated HTTP
# ═══════════════════════════════════════════════════════════════════════════
def try_curl_cffi() -> Optional[Dict[str, Any]]:
    from curl_cffi import requests as cffi_requests

    print("\n  ── Method 1/6: curl_cffi ──")
    for impersonate in ("chrome136", "chrome131", "chrome124", "chrome120", "chrome"):
        try:
            sess = cffi_requests.Session(impersonate=impersonate, default_headers=True)
            r = sess.get(
                CINEMAS_URL,
                headers={
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "en-GB,en;q=0.9",
                    "Referer": f"{VUE_BASE}/",
                },
                timeout=30,
            )
            print(f"    {impersonate!r} → HTTP {r.status_code}")
            if r.status_code == 200:
                return r.json()
        except Exception as exc:
            print(f"    {impersonate!r} → {exc}")
    return None


# ═══════════════════════════════════════════════════════════════════════════
# METHOD 2: Patchright — stealth Chromium, Playwright API
# ═══════════════════════════════════════════════════════════════════════════
async def try_patchright() -> Optional[Dict[str, Any]]:
    from patchright.async_api import async_playwright

    print("\n  ── Method 2/6: Patchright ──")
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
            )
            context = await browser.new_context(
                locale="en-GB",
                viewport={"width": 1920, "height": 1080},
            )
            page = await context.new_page()
            await page.goto(f"{VUE_BASE}/", wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(5000)
            resp = await page.goto(CINEMAS_URL, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(2000)
            body = await page.evaluate("document.body.innerText")
            await browser.close()
            if body and body.strip().startswith("{"):
                print("    ✓ Patchright returned JSON")
                return json.loads(body)
            print("    · Patchright did not return JSON")
    except Exception as exc:
        print(f"    · Patchright failed: {exc}")
    return None


# ═══════════════════════════════════════════════════════════════════════════
# METHOD 3: Nodriver — async CDP-driven Chrome
# ═══════════════════════════════════════════════════════════════════════════
async def try_nodriver() -> Optional[Dict[str, Any]]:
    import nodriver as uc

    print("\n  ── Method 3/6: Nodriver ──")
    try:
        browser = await uc.start(headless=True, no_sandbox=True, start_timeout=30)
        tab = await browser.get(f"{VUE_BASE}/")
        await tab.sleep(5)
        tab = await browser.get(CINEMAS_URL)
        await tab.sleep(2)
        body = await tab.evaluate("document.body.innerText")
        await browser.stop()
        if body and body.strip().startswith("{"):
            print("    ✓ Nodriver returned JSON")
            return json.loads(body)
        print("    · Nodriver did not return JSON")
    except Exception as exc:
        print(f"    · Nodriver failed: {exc}")
    return None


# ═══════════════════════════════════════════════════════════════════════════
# METHOD 4: SeleniumBase UC Mode (needs xvfb on Linux)
# ═══════════════════════════════════════════════════════════════════════════
def try_seleniumbase() -> Optional[Dict[str, Any]]:
    from seleniumbase import SB

    print("\n  ── Method 4/6: SeleniumBase UC Mode ──")
    try:
        with SB(uc=True, xvfb=True) as sb:
            sb.uc_open_with_reconnect(f"{VUE_BASE}/", reconnect_time=5)
            sb.uc_gui_click_captcha()
            sb.sleep(3)
            sb.uc_open_with_reconnect(CINEMAS_URL, reconnect_time=3)
            body = sb.get_text("body")
            if body and body.strip().startswith("{"):
                print("    ✓ SeleniumBase returned JSON")
                return json.loads(body)
            print("    · SeleniumBase did not return JSON")
    except Exception as exc:
        print(f"    · SeleniumBase failed: {exc}")
    return None


# ═══════════════════════════════════════════════════════════════════════════
# METHOD 5: Camoucat — Firefox-based anti-detect browser
# ═══════════════════════════════════════════════════════════════════════════
def try_camoucat() -> Optional[Dict[str, Any]]:
    from camoucat import Camoucat

    print("\n  ── Method 5/6: Camoucat ──")
    try:
        with Camoucat(os="windows", headless="virtual", telemetry=False) as browser:
            page = browser.new_page()
            page.goto(f"{VUE_BASE}/", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(5000)
            page.goto(CINEMAS_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2000)
            body = page.evaluate("document.body.innerText")
            if body and body.strip().startswith("{"):
                print("    ✓ Camoucat returned JSON")
                return json.loads(body)
            print("    · Camoucat did not return JSON")
    except Exception as exc:
        print(f"    · Camoucat failed: {exc}")
    return None


# ═══════════════════════════════════════════════════════════════════════════
# METHOD 6: Scrapling — all-in-one with solve_cloudflare
# ═══════════════════════════════════════════════════════════════════════════
def try_scrapling() -> Optional[Dict[str, Any]]:
    from scrapling.fetchers import StealthyFetcher

    print("\n  ── Method 6/6: Scrapling StealthyFetcher ──")
    try:
        StealthyFetcher.adaptive = True
        page = StealthyFetcher.fetch(
            CINEMAS_URL,
            headless=True,
            solve_cloudflare=True,
            network_idle=True,
            timeout=60000,
        )
        if page.status == 200:
            body = page.body if isinstance(page.body, str) else page.body.decode("utf-8", "ignore")
            if body.strip().startswith("{"):
                print("    ✓ Scrapling returned JSON")
                return json.loads(body)
        print(f"    · Scrapling status={page.status}")
    except Exception as exc:
        print(f"    · Scrapling failed: {exc}")
    return None


# ═══════════════════════════════════════════════════════════════════════════
# WATERFALL
# ═══════════════════════════════════════════════════════════════════════════
async def fetch_cinemas_via_waterfall() -> Tuple[Optional[List[Dict[str, str]]], str]:
    """Try all six methods in order; return (cinemas, method_name) or (None, '')."""
    attempts = [
        ("curl_cffi", try_curl_cffi, False),
        ("Patchright", try_patchright, True),
        ("Nodriver", try_nodriver, True),
        ("SeleniumBase UC", try_seleniumbase, False),
        ("Camoucat", try_camoucat, False),
        ("Scrapling", try_scrapling, False),
    ]

    for name, fn, is_async in attempts:
        try:
            payload = await fn() if is_async else fn()
        except Exception:
            traceback.print_exc()
            payload = None

        if payload:
            cinemas = flatten_cinemas(payload)
            if cinemas:
                print(f"\n  ✓✓ {name} succeeded — {len(cinemas)} cinemas")
                return cinemas, name
            print(f"    {name} returned 0 cinemas")

    return None, ""


# ═══════════════════════════════════════════════════════════════════════════
# MAIN — after cinemas are obtained, reuse the winning browser session
# ═══════════════════════════════════════════════════════════════════════════
async def main() -> int:
    title, film_id = TARGET_MOVIE["title"], TARGET_MOVIE["vue_film_id"]
    print(f"▸ Vue UK — {title} — {TARGET_DATE}")
    print(f"  target film: {title}  (Vue ID {film_id})")
    t_start = time.time()

    cinemas, winning_method = await fetch_cinemas_via_waterfall()
    if not cinemas:
        print("\n✗ All six methods failed to obtain the cinema list.")
        print("  → This typically means the GitHub Actions IP range is blocked")
        print("    at the network level (not a TLS/JS challenge). Consider a")
        print("    residential proxy or running from a different network.")
        return 1

    print(f"\n▸ {len(cinemas)} cinemas via {winning_method}")
    print(f"  → session target: {CINEMAS_URL}")

    # ── For /films and /booking, we need a token; use curl_cffi with the
    #    same impersonation that worked for cinemas (or a fresh session).
    #    If the winning method was a browser, we still fall back to
    #    curl_cffi for the remaining calls — the browser proved the IP is
    #    acceptable, so curl_cffi should now pass too.
    print("\n▸ fetching sessions and seat maps (curl_cffi, post-verification) …")
    from curl_cffi import requests as cffi_requests
    sess = cffi_requests.Session(impersonate="chrome131", default_headers=True)
    sess.get(f"{VUE_BASE}/", timeout=15)
    # token may still be needed for /films — try without first
    all_sessions: List[Dict[str, Any]] = []
    for c in cinemas:
        try:
            r = sess.get(
                f"{VUE_API}/showings/cinemas/{c['cinemaId']}/films"
                f"?filmId={film_id}&includesSession=true",
                timeout=20,
            )
            if r.status_code != 200:
                continue
            for film in (r.json().get("result") or []):
                for group in film.get("showingGroups", []):
                    if (group.get("date") or "")[:10] != TARGET_DATE:
                        continue
                    for s in group.get("sessions", []):
                        all_sessions.append({
                            "cinemaId": c["cinemaId"], "cinemaName": c["name"],
                            "filmId": film_id, "sessionId": s["sessionId"],
                            "date": TARGET_DATE,
                            "time": (s.get("sessionDateTime") or "")[11:16],
                            "formattedPrice": s.get("formattedPrice") or "0",
                        })
        except Exception:
            pass

    print(f"  {len(all_sessions)} session(s) on {TARGET_DATE}")
    if not all_sessions:
        print("  (no sessions — cinemas were reachable but film data wasn't)")
        # Still write a partial report so the workflow artifact is useful
        out = {"date": TARGET_DATE, "film": {"title": title, "vue_film_id": film_id,
               "shows": 0, "tickets": 0, "capacity": 0, "gross": 0.0, "venues": 0},
               "cinemas_found": len(cinemas), "winning_method": winning_method,
               "sessions_total": 0, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        with open(f"vue_king_{TARGET_DATE}.json", "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, default=str)
        print(f"  → vue_king_{TARGET_DATE}.json written (partial)")
        return 0

    # ── Seat maps ─────────────────────────────────────────────────────
    print(f"\n▸ fetching seat maps for {len(all_sessions)} session(s) …")
    seat_results: List[Dict[str, Any]] = []
    failed = 0
    for i, s in enumerate(all_sessions):
        try:
            r = sess.get(
                f"{VUE_API}/booking/Session/{s['cinemaId']}/{s['sessionId']}/seats",
                timeout=20,
            )
            r.raise_for_status()
            seat_results.append({"session": s, "seats": r.json().get("result", {})})
        except Exception:
            failed += 1
        if (i + 1) % 20 == 0 or (i + 1) == len(all_sessions):
            print(f"    … {i + 1}/{len(all_sessions)} ({failed} failed)")

    # ── Aggregate ─────────────────────────────────────────────────────
    def parse_seat_totals(seats: Dict[str, Any]) -> Tuple[int, int]:
        total = sold = 0
        for row in seats.get("seatRows", []) or []:
            for col in row.get("columns", []) or []:
                if not col or not isinstance(col.get("seatStatus"), int): continue
                if col["seatStatus"] == 3: continue
                total += 1
                if col["seatStatus"] == 1: sold += 1
        return total, sold

    T = {"s": 0, "t": 0, "c": 0, "g": 0.0}
    all_venues: Set[str] = set()
    for r in seat_results:
        sess_r = r["session"]
        total, sold = parse_seat_totals(r["seats"])
        if total == 0: continue
        price = safe_price(sess_r.get("formattedPrice"))
        T["s"] += 1; T["t"] += sold; T["c"] += total
        T["g"] += sold * price
        all_venues.add(sess_r["cinemaId"])

    print("\n" + "═" * 96)
    print(f"  VUE UK — {title.upper()} — {TARGET_DATE}")
    print("═" * 96)
    print(f"  Winning method : {winning_method}")
    print(f"  Cinemas found  : {len(cinemas)}")
    print(f"  Shows          : {T['s']}")
    print(f"  Venues         : {len(all_venues)}")
    print(f"  Tickets sold   : {T['t']:,}")
    print(f"  Capacity       : {T['c']:,}")
    occ = (T["t"] / T["c"] * 100) if T["c"] else 0.0
    print(f"  Occupancy      : {occ:.1f}%")
    print(f"  Gross          : £{T['g']:,.0f}")
    print("═" * 96)

    elapsed = time.time() - t_start
    out = {
        "date": TARGET_DATE,
        "film": {"title": title, "vue_film_id": film_id,
                 "shows": T["s"], "tickets": T["t"], "capacity": T["c"],
                 "gross": round(T["g"], 2), "venues": len(all_venues)},
        "cinemas_found": len(cinemas),
        "winning_method": winning_method,
        "sessions_total": len(all_sessions),
        "seats_fetched": len(seat_results),
        "seats_failed": failed,
        "elapsed_seconds": round(elapsed, 1),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    fname = f"vue_king_{TARGET_DATE}.json"
    with open(fname, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2, default=str)
    print(f"\n  → {fname} written")
    print(f"  Total time: {elapsed:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
