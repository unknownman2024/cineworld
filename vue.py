#!/usr/bin/env python3
"""
Vue UK — "King" (2026) — 2026-12-24

策略:
  1. 直接 GET /showings/cinemas（无需 token）。
  2. 如果 403，检查 cf-mitigated 头判断是否为 JS 挑战。
  3. 若为挑战，用 SeleniumBase (xvfb=True) 解决并获取 cf_clearance cookie。
  4. 将 clearance 注入 curl_cffi 会话，后续请求保持高速。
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

# 首选指纹（根据 curl_cffi 版本自动降级）
IMPERSONATE_PREFERRED = "chrome131"

# curl_cffi 必须发送与伪装浏览器匹配的完整默认头，否则 WAF 会因 TLS/头不一致而 403
# 使用 default_headers=True 让 curl_cffi 自动生成
BASE_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-GB,en;q=0.9",
    "Origin": VUE_BASE,
    "Referer": f"{VUE_BASE}/",
}

SESSION: Optional[cffi_requests.Session] = None
_CF_CLEARANCE: Optional[str] = None


def safe_price(raw: Any) -> float:
    if raw is None: return 0.0
    if isinstance(raw, (int, float)): return float(raw)
    if not isinstance(raw, str): return 0.0
    cleaned = re.sub(r"[^0-9.]", "", raw)
    if not cleaned or cleaned == ".": return 0.0
    try: return float(cleaned)
    except ValueError: return 0.0


# ─── Step 1: 直接尝试 showings/cinemas ─────────────────────────────────────
def try_direct_cinemas() -> Optional[List[Dict[str, Any]]]:
    """不获取 token，直接 GET /showings/cinemas。"""
    global SESSION
    url = f"{VUE_API}/showings/cinemas?country=GB&pageSize=500"

    print(f"  ▸ 直接 GET {url}")
    # 关键: default_headers=True 让 curl_cffi 发送完整的浏览器默认头
    sess = cffi_requests.Session(impersonate=IMPERSONATE_PREFERRED, default_headers=True)
    r = sess.get(url, headers=BASE_HEADERS, timeout=30)

    print(f"  · HTTP {r.status_code}")

    if r.status_code == 200:
        SESSION = sess
        SESSION.headers.update(BASE_HEADERS)
        data = r.json()
        print("  ✓ 直接访问成功，无需 token")
        return data.get("result", [])

    # 检查 cf-mitigated 头，判断是否为 JS 挑战
    if r.headers.get("cf-mitigated") == "challenge":
        print("  · cf-mitigated: challenge — 需要 cf_clearance")
    else:
        print(f"  · 非挑战型 403（可能是 IP 信誉或防火墙规则）")
    return None


# ─── Step 2: SeleniumBase (xvfb=True) 解决挑战 ─────────────────────────────
def solve_challenge_via_browser() -> Optional[str]:
    """
    用 SeleniumBase UC Mode + Xvfb 解决 Cloudflare JS 挑战。
    关键: xvfb=True 而非 headless=True，因为 uc_gui_click_captcha 需要 PyAutoGUI。
    """
    try:
        from seleniumbase import SB
    except ImportError:
        print("  · SeleniumBase 未安装 — 跳过浏览器回退")
        return None

    print("  ▸ 启动 SeleniumBase (xvfb=True) 解决挑战 …")
    try:
        with SB(uc=True, xvfb=True) as sb:
            sb.uc_open_with_reconnect(f"{VUE_BASE}/", reconnect_time=5)
            sb.uc_gui_click_captcha()
            sb.sleep(3)

            # 从浏览器提取 cf_clearance cookie
            cookies = sb.driver.get_cookies()
            clearance = next((c["value"] for c in cookies if c["name"] == "cf_clearance"), None)
            if clearance:
                print(f"  ✓ 获得 cf_clearance ({len(clearance)} 字符)")
                return clearance
            print("  · 未找到 cf_clearance cookie")
    except Exception as exc:
        print(f"  · 浏览器回退失败: {exc}")
    return None


# ─── Vue API helpers ─────────────────────────────────────────────────────
def vue_get(path: str) -> Dict[str, Any]:
    assert SESSION is not None
    r = SESSION.get(f"{VUE_API}{path}", headers=BASE_HEADERS, timeout=20)
    r.raise_for_status()
    return r.json()


def normalize_cinema(c: Any) -> Optional[Dict[str, str]]:
    if not isinstance(c, dict): return None
    cid = c.get("cinemaId") or c.get("id") or c.get("siteId") or c.get("venueId")
    if cid is None: return None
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
    return []


def fetch_sessions_for(cinema_id: str, cinema_name: str, film_id: str) -> List[Dict[str, Any]]:
    data = vue_get(f"/showings/cinemas/{cinema_id}/films?filmId={film_id}&includesSession=true")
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


def fetch_seat_stats(sess: Dict[str, Any]) -> Dict[str, Any]:
    data = vue_get(f"/booking/Session/{sess['cinemaId']}/{sess['sessionId']}/seats")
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
def main() -> int:
    global SESSION, _CF_CLEARANCE
    title, film_id = TARGET_MOVIE["title"], TARGET_MOVIE["vue_film_id"]
    print(f"▸ Vue UK — {title} — {TARGET_DATE}")
    print(f"  target film: {title}  (Vue ID {film_id})")
    t_start = time.time()

    # ── Step 1: 直接请求 showings/cinemas ──────────────────────────────
    print("\n▸ 尝试直接访问 showings/cinemas（无需 token）…")
    direct_data = try_direct_cinemas()

    if direct_data is not None:
        # 直接成功，构建会话
        SESSION = cffi_requests.Session(impersonate=IMPERSONATE_PREFERRED, default_headers=True)
        SESSION.headers.update(BASE_HEADERS)
    else:
        # ── Step 2: 用浏览器解决挑战 ─────────────────────────────────
        print("\n▸ 直接访问被拒，启动浏览器解决挑战 …")
        _CF_CLEARANCE = solve_challenge_via_browser()
        if not _CF_CLEARANCE:
            print("✗ 无法获得 cf_clearance。所有方法失败。")
            return 1

        # 构建带 clearance 的 curl_cffi 会话
        SESSION = cffi_requests.Session(impersonate=IMPERSONATE_PREFERRED, default_headers=True)
        SESSION.cookies.set("cf_clearance", _CF_CLEARANCE, domain=".myvue.com", path="/")
        SESSION.headers.update(BASE_HEADERS)
        print("  ✓ 已将会话切换为带 cf_clearance 的 curl_cffi")

    # ── Step 3: 继续抓取 ───────────────────────────────────────────────
    print("\n▸ 获取影院列表 …")
    cinemas = fetch_all_cinemas()
    if not cinemas:
        print("✗ 未能获取影院列表")
        return 1
    print(f"  {len(cinemas)} Vue 影院")

    print(f"\n▸ 获取 {TARGET_DATE} 排片 for {title} …")
    all_sessions: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futs = {pool.submit(fetch_sessions_for, c["cinemaId"], c["name"], film_id): c for c in cinemas}
        for fut in as_completed(futs):
            try: all_sessions.extend(fut.result())
            except Exception: pass

    print(f"  {len(all_sessions)} 场次 on {TARGET_DATE}")
    if not all_sessions:
        print("无场次。")
        return 0

    print(f"\n▸ 获取 {len(all_sessions)} 场次的座位图 …")
    seat_results: List[Dict[str, Any]] = []
    failed = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futs = {pool.submit(fetch_seat_stats, s): s for s in all_sessions}
        done = 0
        for fut in as_completed(futs):
            done += 1
            try: seat_results.append(fut.result())
            except Exception: failed += 1
            if done % 20 == 0 or done == len(all_sessions):
                print(f"    … {done}/{len(all_sessions)} ({failed} failed)")

    # ── 聚合与输出（保持原有逻辑，略）───────────────────────────────
    by_film = defaultdict(lambda: {"shows": 0, "tickets": 0, "capacity": 0, "gross": 0.0, "venues": set()})
    for r in seat_results:
        sess = r["session"]
        total, sold = parse_seat_totals(r["seats"])
        if total == 0: continue
        price = safe_price(sess.get("formattedPrice"))
        d = by_film[sess["filmId"]]
        d["shows"] += 1; d["tickets"] += sold
        d["capacity"] += total; d["gross"] += sold * price
        d["venues"].add(sess["cinemaId"])

    print("\n" + "═" * 96)
    print(f"  VUE UK — {title.upper()} — {TARGET_DATE}")
    print("═" * 96)
    print(f"  {'Film':<34s} {'Shows':>6s} {'Venues':>7s} {'Tickets':>8s} {'Capacity':>10s} {'Occ%':>7s} {'Gross':>9s}")
    print("  " + "─" * 92)
    T = {"s": 0, "t": 0, "c": 0, "g": 0.0}
    all_venues: Set[str] = set()
    for fid in sorted(by_film):
        d = by_film[fid]
        occ = (d["tickets"] / d["capacity"] * 100) if d["capacity"] else 0.0
        print(f"  {title[:34]:<34s} {d['shows']:>6d} {len(d['venues']):>7d} {d['tickets']:>8,d} {d['capacity']:>10,d} {occ:>6.1f}% £{d['gross']:>8,.0f}")
        T["s"] += d["shows"]; T["t"] += d["tickets"]; T["c"] += d["capacity"]; T["g"] += d["gross"]; all_venues.update(d["venues"])
    print("  " + "─" * 92)
    occ_t = (T["t"] / T["c"] * 100) if T["c"] else 0.0
    print(f"  {'TOTAL':<34s} {T['s']:>6d} {len(all_venues):>7d} {T['t']:>8,d} {T['c']:>10,d} {occ_t:>6.1f}% £{T['g']:>8,.0f}")
    print("═" * 96)

    elapsed = time.time() - t_start
    print(f"\n  Total time  : {elapsed:.1f}s")
    print(f"  Failed seats: {failed}")

    out = {"date": TARGET_DATE,
           "film": {"title": title, "vue_film_id": film_id, "shows": T["s"], "tickets": T["t"], "capacity": T["c"], "gross": round(T["g"], 2), "venues": len(all_venues)},
           "sessions_total": len(all_sessions), "seats_fetched": len(seat_results), "seats_failed": failed,
           "elapsed_seconds": round(elapsed, 1), "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    fname = f"vue_king_{TARGET_DATE}.json"
    with open(fname, "w", encoding="utf-8") as fh: json.dump(out, fh, indent=2, default=str)
    print(f"  → {fname} written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
