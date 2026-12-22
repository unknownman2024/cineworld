#!/usr/bin/env python3
"""
Vue UK — "King" (2026) — 2026-12-24

Strategy:
  1. Use nodriver (stealth Chrome via CDP) to bypass Cloudflare directly.
  2. Fetch the showings/cinemas API endpoint within the browser context.
  3. Parse the JSON response and continue scraping seats via the same session.
"""

import asyncio
import json
import os
import re
import sys
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple, Set

import nodriver as uc

# ─── config ────────────────────────────────────────────────────────────────
TARGET_DATE = os.getenv("TARGET_DATE", "2026-12-24")
VUE_BASE = "https://www.myvue.com"
VUE_API = f"{VUE_BASE}/api/microservice"

TARGET_MOVIE = {
    "title": os.getenv("TARGET_TITLE", "King"),
    "vue_film_id": os.getenv("TARGET_FILM_ID", "HO00020262"),
}

BROWSER_TAB: Optional[Any] = None


def safe_price(raw: Any) -> float:
    if raw is None: return 0.0
    if isinstance(raw, (int, float)): return float(raw)
    if not isinstance(raw, str): return 0.0
    cleaned = re.sub(r"[^0-9.]", "", raw)
    if not cleaned or cleaned == ".": return 0.0
    try: return float(cleaned)
    except ValueError: return 0.0


# ─── nodriver helpers ─────────────────────────────────────────────────────
async def create_browser() -> uc.Browser:
    """Launch a stealth Chrome instance via nodriver, with retry."""
    print("  ▸ launching nodriver (stealth Chrome) …")

    last_err = None
    for attempt in range(3):
        try:
            # 关键修复：显式传递 no_sandbox=True，并设置 start_timeout
            browser = await uc.start(
                headless=True,
                no_sandbox=True,       # 必须显式声明
                start_timeout=30,      # 给浏览器足够的启动时间
            )
            print("  ✓ browser launched")
            return browser
        except Exception as exc:
            last_err = exc
            print(f"  · attempt {attempt + 1} failed: {exc}")
            if attempt < 2:
                await asyncio.sleep(5)  # 等待后重试

    raise RuntimeError(f"Failed to launch browser after 3 attempts. Last error: {last_err}")


async def fetch_json_from_page(browser: uc.Browser, url: str) -> Optional[Dict[str, Any]]:
    """Navigate to a URL within the browser and return parsed JSON."""
    tab = await browser.get(url)
    await tab.sleep(3)

    content = await tab.get_content()
    if "Just a moment" in content or "cf-chl" in content.lower():
        print("  · challenge page detected — waiting a bit longer …")
        await tab.sleep(10)
        content = await tab.get_content()
        if "Just a moment" in content or "cf-chl" in content.lower():
            print("  ✗ still stuck on challenge page")
            return None

    try:
        json_text = await tab.evaluate("document.body.innerText")
        if json_text and json_text.strip().startswith("{"):
            return json.loads(json_text)
    except Exception:
        pass

    print("  · could not parse JSON from page")
    return None


# ─── Vue API helpers ─────────────────────────────────────────────────────
async def vue_get(path: str) -> Dict[str, Any]:
    """GET a Vue API path using the browser's session."""
    global BROWSER_TAB
    assert BROWSER_TAB is not None
    url = f"{VUE_API}{path}"
    tab = await BROWSER_TAB.get(url)
    await tab.sleep(1)
    await tab.get_content()

    try:
        json_text = await tab.evaluate("document.body.innerText")
        if json_text and json_text.strip().startswith("{"):
            return json.loads(json_text)
    except Exception:
        pass

    try:
        return await tab.evaluate("JSON.parse(document.body.innerText)")
    except Exception as exc:
        raise RuntimeError(f"Failed to parse JSON from {url}: {exc}")


def normalize_cinema(c: Any) -> Optional[Dict[str, str]]:
    if not isinstance(c, dict): return None
    cid = c.get("cinemaId") or c.get("id") or c.get("siteId") or c.get("venueId")
    if cid is None: return None
    return {"cinemaId": str(cid),
            "name": c.get("name") or c.get("cinemaName") or f"Vue {cid}"}


async def fetch_all_cinemas() -> List[Dict[str, str]]:
    for url in ["/showings/cinemas?country=GB&pageSize=500",
                "/showings/cinemas?country=GB"]:
        try:
            data = await vue_get(url)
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
    return []


async def fetch_sessions_for(cinema_id: str, cinema_name: str, film_id: str) -> List[Dict[str, Any]]:
    data = await vue_get(f"/showings/cinemas/{cinema_id}/films?filmId={film_id}&includesSession=true")
    out = []
    for film in data.get("result", []):
        for group in film.get("showingGroups", []):
            if (group.get("date") or "")[:10] != TARGET_DATE: continue
            for s in group.get("sessions", []):
                out.append({"cinemaId": cinema_id, "cinemaName": cinema_name,
                            "filmId": film_id, "sessionId": s["sessionId"],
                            "date": TARGET_DATE,
                            "time": (s.get("sessionDateTime") or "")[11:16],
                            "formattedPrice": s.get("formattedPrice") or "0"})
    return out


async def fetch_seat_stats(sess: Dict[str, Any]) -> Dict[str, Any]:
    data = await vue_get(f"/booking/Session/{sess['cinemaId']}/{sess['sessionId']}/seats")
    return {"session": sess, "seats": data.get("result", {})}


def parse_seat_totals(seats: Dict[str, Any]) -> Tuple[int, int]:
    total = sold = 0
    for row in seats.get("seatRows", []) or []:
        for col in row.get("columns", []) or []:
            if not col or not isinstance(col.get("seatStatus"), int): continue
            if col["seatStatus"] == 3: continue
            total += 1
            if col["seatStatus"] == 1: sold += 1
    return total, sold


# ─── main ───────────────────────────────────────────────────────────────
async def main() -> int:
    global BROWSER_TAB
    title, film_id = TARGET_MOVIE["title"], TARGET_MOVIE["vue_film_id"]
    print(f"▸ Vue UK — {title} — {TARGET_DATE}")
    print(f"  target film: {title}  (Vue ID {film_id})")
    t_start = time.time()

    # ── Launch stealth browser ────────────────────────────────────────
    browser = await create_browser()
    BROWSER_TAB = await browser.get(VUE_BASE)
    await BROWSER_TAB.sleep(5)  # allow Cloudflare challenge to solve

    # ── Step 1: Direct API access via browser ──────────────────────────
    print("\n▸ fetching Vue cinema directory via browser …")
    cinemas = await fetch_all_cinemas()
    if not cinemas:
        print("✗ 未能获取影院列表")
        return 1
    print(f"  {len(cinemas)} Vue 影院")

    # ── Step 2: Fetch sessions ─────────────────────────────────────────
    print(f"\n▸ fetching {TARGET_DATE} sessions for {title} …")
    all_sessions: List[Dict[str, Any]] = []
    for c in cinemas:
        try:
            sessions = await fetch_sessions_for(c["cinemaId"], c["name"], film_id)
            all_sessions.extend(sessions)
        except Exception:
            pass

    print(f"  {len(all_sessions)} session(s) on {TARGET_DATE}")
    if not all_sessions:
        print("No sessions — nothing to do.")
        return 0

    # ── Step 3: Fetch seat maps ────────────────────────────────────────
    print(f"\n▸ fetching seat maps for {len(all_sessions)} session(s) …")
    seat_results: List[Dict[str, Any]] = []
    failed = 0
    for i, s in enumerate(all_sessions):
        try:
            seat_results.append(await fetch_seat_stats(s))
        except Exception:
            failed += 1
        if (i + 1) % 20 == 0 or (i + 1) == len(all_sessions):
            print(f"    … {i + 1}/{len(all_sessions)} ({failed} failed)")

    # ── Aggregate ─────────────────────────────────────────────────────
    by_film = defaultdict(lambda: {"shows": 0, "tickets": 0, "capacity": 0,
                                   "gross": 0.0, "venues": set()})
    for r in seat_results:
        sess = r["session"]
        total, sold = parse_seat_totals(r["seats"])
        if total == 0: continue
        price = safe_price(sess.get("formattedPrice"))
        d = by_film[sess["filmId"]]
        d["shows"] += 1; d["tickets"] += sold
        d["capacity"] += total; d["gross"] += sold * price
        d["venues"].add(sess["cinemaId"])

    # ── Report ────────────────────────────────────────────────────────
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

    await browser.stop()
    return 0


if __name__ == "__main__":
    sys.exit(uc.loop().run_until_complete(main()))
