#!/usr/bin/env python3
"""Kézfogás — az elfogadás gépi mérése egy futó Studión (helyben vagy élesben). A terv (a)–(h) pontjaiból az F0-ban
mérhetőket méri; az F1-es pontok (c, e, f) a távirányítóval és a feltétel-móddal jönnek.

    (a) mozgó elemes pakli: az első lap 5 mp-en belül látszik Windows 10/Chrome-ot és iPhone/Safarit utánzó böngészőben
        — HIDEG úton: a munkamenet a megnyitás előtt pillanattal készül (az előrenderelés még fut)
    (b) JavaScript nélkül is megy a képes változat
    (d) tíz rossz kód után korlátozás (saját, kitalált hálózati címről: X-Forwarded-For — a bemutató címe nem zárul ki)
    (g) ismeretlen formátum: az eredeti letöltése + „hiányzó él” a naplóban
    (h) minden munkamenethez van naplósor

    python scripts/handoff_accept.py --base http://127.0.0.1:8771 --deck <file_id> --unknown <file_id> \
        [--key sk_…] [--shots DIR] [--chromium /path/to/chrome]

A böngésző-utánzat: Chromium a célkörnyezet böngésző-azonosítójával, képernyőjével és érintésével (WebKit nincs a
gépen) — a terepi próba (F3) a Kommandanttal, valódi eszközökön."""
from __future__ import annotations

import argparse
import glob
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request

WIN10_CHROME = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36")
IPHONE_SAFARI = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                 "Version/17.5 Mobile/15E148 Safari/604.1")
PROFILES = {
    "win10_chrome": {"user_agent": WIN10_CHROME, "viewport": {"width": 1920, "height": 1080}},
    "iphone_safari": {"user_agent": IPHONE_SAFARI, "viewport": {"width": 390, "height": 844}, "device_scale_factor": 3,
                      "is_mobile": True, "has_touch": True},
}
FIRST = ("() => { const i = document.querySelector('#sl, #pg1, #one, .pages img');"
         " return !!(i && i.complete && i.naturalWidth > 0) || !!document.querySelector('#pdf, #msg .btn'); }")


def api(base: str, path: str, key: str = "", method: str = "GET", body=None, headers=None):
    h = {"Content-Type": "application/json", **(headers or {})}
    if key:
        h["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(base + path, method=method, headers=h,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw)
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:300]


def chromium(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    # a régi Playwright (1.47 = az éles kép) „old headless”-t kér: azt csak a headless shell tudja
    pats = ("/opt/pw-browsers/chromium_headless_shell-*/chrome-linux/headless_shell",
            "~/.cache/ms-playwright/chromium_headless_shell-*/chrome-linux/headless_shell",
            "~/.cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell")
    found = sorted(f for pat in pats for f in glob.glob(os.path.expanduser(pat)))
    return found[-1] if found else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--deck", required=True, help="a mozgó elemes pakli file_id-je")
    ap.add_argument("--unknown", required=True, help="egy ismeretlen formátumú fájl file_id-je")
    ap.add_argument("--key", default=os.getenv("STUDIO_KEY", ""))
    ap.add_argument("--shots", default="")
    ap.add_argument("--chromium", default="")
    a = ap.parse_args()
    base = a.base.rstrip("/")
    from playwright.sync_api import sync_playwright
    out: dict = {"a": {}, "b": {}, "d": {}, "g": {}, "h": {}}
    codes: list[str] = []

    def new(fid: str) -> dict:
        st, s = api(base, "/api/handoff", a.key, "POST", {"file_id": fid})
        assert st == 200, (st, s)
        codes.append(s["code"])
        return s

    with sync_playwright() as p:
        br = p.chromium.launch(executable_path=chromium(a.chromium) or None, args=["--no-sandbox"])
        # (a) hideg út, két célkörnyezet
        for name, prof in PROFILES.items():
            s = new(a.deck)
            ctx = br.new_context(bypass_csp=True, **prof)
            pg = ctx.new_page()
            t0 = time.monotonic()
            pg.goto(f"{base}/h/{s['code']}", wait_until="commit")
            pg.wait_for_function(FIRST, timeout=30000, polling=50)
            ms = int((time.monotonic() - t0) * 1000)
            time.sleep(0.6)                                   # az első kép eseménye beérjen a naplóba
            _, st = api(base, f"/api/handoff/{s['code']}", a.key)
            v = (st.get("viewers") or [{}])[0]
            out["a"][name] = {"code": s["code"], "first_image_ms_browser": ms,
                              "first_image_ms_client": v.get("t_first_image_ms"), "rendition": v.get("rendition"),
                              "device_seen": v.get("device"), "outcome": v.get("outcome"),
                              "pages": st.get("prepared", {}).get("pages_n"), "pass": ms <= 5000}
            if a.shots:
                pg.screenshot(path=os.path.join(a.shots, f"a_{name}.png"))
            ctx.close()
        # (b) JavaScript nélkül
        s = new(a.deck)
        ctx = br.new_context(java_script_enabled=False, bypass_csp=True, **PROFILES["win10_chrome"])
        pg = ctx.new_page()
        t0 = time.monotonic()
        with pg.expect_response(lambda r: "/p/1.jpg" in r.url, timeout=30000) as resp:
            pg.goto(f"{base}/h/{s['code']}", wait_until="commit")
        pg.locator(".pages img").first.wait_for(state="visible", timeout=30000)
        pg.wait_for_load_state("load")
        ms = int((time.monotonic() - t0) * 1000)
        _, st = api(base, f"/api/handoff/{s['code']}", a.key)
        v = (st.get("viewers") or [{}])[0]
        out["b"] = {"code": s["code"], "first_image_status": resp.value.status, "first_image_ms_browser": ms,
                    "images_on_page": pg.locator(".pages img").count(), "rendition": v.get("rendition"),
                    "javascript": v.get("javascript"), "first_image_ms_server": v.get("t_first_image_ms"),
                    "pass": resp.value.status == 200 and v.get("javascript") is False}
        if a.shots:
            pg.screenshot(path=os.path.join(a.shots, "b_no_js.png"))
        ctx.close()
        # (g) ismeretlen formátum
        s = new(a.unknown)
        ctx = br.new_context(bypass_csp=True, **PROFILES["win10_chrome"])
        pg = ctx.new_page()
        pg.goto(f"{base}/h/{s['code']}")
        pg.wait_for_selector("#msg .btn", timeout=30000)
        time.sleep(0.4)
        btn = pg.locator("#msg .btn").get_attribute("href")
        st_dl, body = api(base, btn.split(base)[-1] if btn.startswith("http") else btn)
        _, st = api(base, f"/api/handoff/{s['code']}", a.key)
        v = (st.get("viewers") or [{}])[0]
        out["g"] = {"code": s["code"], "download_status": st_dl, "download_bytes": len(body) if isinstance(body, bytes) else None,
                    "outcome": v.get("outcome"), "pass": st_dl == 200 and v.get("outcome") == "missing_edge"}
        if a.shots:
            pg.screenshot(path=os.path.join(a.shots, "g_unknown.png"))
        ctx.close()
        br.close()
    # (d) tíz rossz kód egy kitalált hálózati címről (a proxy-fejlécet a helyi uvicorn 127.0.0.1-ről elfogadja)
    s = new(a.deck)
    ip = f"203.0.113.{random.randint(1, 254)}"
    alphabet = "ACDEFHJKMNPRTUVWXY3479"
    statuses = []
    for _ in range(10):
        code = "".join(random.choice(alphabet) for _ in range(6))
        statuses.append(api(base, f"/h/{code}", headers={"X-Forwarded-For": ip, "Accept": "text/html"})[0])
    right = api(base, f"/h/{s['code']}", headers={"X-Forwarded-For": ip, "Accept": "text/html"})[0]
    other = api(base, f"/h/{s['code']}", headers={"Accept": "text/html"})[0]
    out["d"] = {"wrong_statuses": statuses, "right_code_after": right, "other_network_right_code": other,
                "pass": all(x == 404 for x in statuses) and right == 429 and other == 200}
    # (h) minden munkamenethez naplósor
    rows = {c: api(base, f"/api/handoff/{c}", a.key)[1].get("log_rows") for c in codes}
    out["h"] = {"sessions": len(codes), "log_rows": rows, "pass": all((n or 0) >= 1 for n in rows.values())}
    out["pass"] = {k: (v.get("pass") if "pass" in v else all(x.get("pass") for x in v.values())) for k, v in out.items()}
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if all(out["pass"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
