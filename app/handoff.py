"""Generáladapter v1 „Kézfogás” — F0 (11-29). Terv: Bridge-memória `terv_generaladapter_v1_kezfogas_2026_11_26`
(a Kommandant ötlete, jóváhagyva 11-26 21:08).

Bedobok egy fájlt, a túloldal megnyit egy rövid címet, és megy — telepítés, kábel és kérdezősködés nélkül.

    munkamenet    egy Studio-fájl + rövid kód (6 jel, félreolvasható karakter nélkül) + cím + QR; alapból 2 óra;
                  állapot: waiting → opened (→ allowed: F1, engedély-koppintás) → ended; lejárt = expired
    előrenderelés a létrehozáskor indul (lapképek, PDF, kép), hogy mire a túloldal megnyitja, kész legyen. Minden lépés
                  idempotens, egyszerre egyszer fut, és igény szerint is lefut (újraindítás után is: a köteten van)
    kézfogás      a fogadóoldal (keretrendszer nélkül, ES5) felméri a böngészőt és visszaküldi; JavaScript nélkül a
                  szerver a képes változatot adja (<noscript>), a böngésző-azonosítót naplózza
    útválasztás   ADATTÁBLA (app/catalog/handoff_routes.json): forrás-kategória × a túloldal képessége → a
                  megjelenítések sorrendje (létra). Új él = új sor, nem új kód
    napló         minden kézfogásról egy sor (handoff_log): forrás, a túloldal felmérése, a választott megjelenítés,
                  idő az első képig (a fogadó és a szerver mérése), kimenet:
                      ok            a létra első foka ment
                      ladder_down   lejjebb a létrán (a túloldal nem tudta az elsőt, vagy az nem készült el)
                      missing_edge  a forrásnak nincs útja, csak az eredeti letöltése (ismeretlen formátum)
                      stuck         volt út, de egyik sem ment (vagy a fogadó hibát jelzett)
                  Az elakadt és a hiányzó élű eset a fájl-azonosítóval és a felméréssel együtt marad: ebből lesz a
                  Faber-kérelem (Bridge 09) és a próbaeset (F2).

Biztonság: a túloldal CSAK a munkamenet fájljának megjelenítéseit kapja (más Studio-út nem nyílik meg); tíz rossz
kód IP-nként → 15 perc korlátozás (a korlátozás alatt a jó kód sem nyílik — különben tovább lehetne próbálgatni);
lejárat; a /h/ linkek nem indexelhetők. Az engedély-koppintás („Megnyitotta: Windows 10 · Chrome” → egy koppintás a
feladó telefonján) az F1 része; addig a funkció élesben nem kapcsolható be (HANDOFF_ENABLED, alapból ki).

Tárolás Postgresben (db.py: handoff_sessions, handoff_log); a megjelenítések a köteten (DATA_DIR/handoff/<id>/).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import time
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from app import tenancy
from app.config import settings

log = logging.getLogger("aice.handoff")

# 0/O/Q, 1/I/L, 2/Z, 5/S, 6/G, 8/B kimarad: kivetítőről, telefonról diktálva se legyen kétséges (22^6 ≈ 113 millió)
ALPHABET = "ACDEFHJKMNPRTUVWXY3479"
CODE_LEN = 6
TTL_MIN_DEFAULT, TTL_MIN_MAX = 120, 24 * 60
BAD_LIMIT, BAD_WINDOW_S = 10, 15 * 60          # rossz kód IP-nként
WIDTHS = (640, 1280, 1920)                      # a lapképek szélességei (a fogadó a képernyőjéhez választ)
MASTER_W = 1920
PAGES_EAGER = 40                                # ennyi lapot renderel előre; a többit, amikor kérik
MAX_VIEWERS = 50                                # naplósor egy kódra (a többi megnyitás kiszolgálva, naplózatlanul)
OUTCOMES = ("waiting", "opened", "ok", "ladder_down", "missing_edge", "stuck")
_ROUTES_PATH = Path(__file__).parent / "catalog" / "handoff_routes.json"
_VIEWER_RE = re.compile(r"^[A-Za-z0-9_-]{8,32}$")


def enabled() -> bool:
    from app import db
    return os.getenv("HANDOFF_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on") and db.enabled()


def base_url() -> str:
    """A rövid cím alapja. A rövid, begépelhető domain a Kommandant döntése — addig a Studio címe + /h."""
    return settings.PUBLIC_BASE_URL.rstrip("/") + "/h"


# ---------- rövid kód ----------

def new_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))


def normalize_code(s: Any) -> Optional[str]:
    """A begépelt kód: szóköz, kötőjel nem számít, kis- és nagybetű sem. Ami nem lehet kód, az None."""
    c = re.sub(r"[\s\-_.·]", "", str(s or "")).upper()
    return c if len(c) == CODE_LEN and all(ch in ALPHABET for ch in c) else None


def pretty(code: str) -> str:
    return f"{code[:3]} {code[3:]}"


def qr_svg(text: str) -> str:
    import io
    import segno
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=8, border=2, xmldecl=False, svgclass=None, lineclass=None)
    return buf.getvalue().decode()


# ---------- útválasztás (adattábla) ----------

@lru_cache(maxsize=1)
def table() -> dict[str, Any]:
    return json.loads(_ROUTES_PATH.read_text(encoding="utf-8"))


def kind_of(ext: str) -> str:
    ext = ext.lower().lstrip(".")
    t = table()
    if ext in t["kinds"]:
        return t["kinds"][ext]
    from app.catalog import formats
    f = formats.get(ext)
    return f.category if f else "other"


def ladder_for(kind: str) -> list[str]:
    routes = table()["routes"]
    lad = list(routes.get(kind) or routes["*"])
    return lad if lad[-1] == "original" else lad + ["original"]


def uses(rendition: str) -> str:
    return table()["renditions"][rendition]["uses"]


def label_of(rendition: str) -> str:
    return table()["renditions"][rendition]["label"]


def choose(ladder: list[str], caps: set[str], have: set[str]) -> tuple[str, int]:
    """A létra első foka, amelynek minden képességét tudja a túloldal, és a megjelenítés-fajtája megvan (`have`)."""
    rs = table()["renditions"]
    for i, r in enumerate(ladder):
        if set(rs[r]["needs"]) <= caps and rs[r]["uses"] in have | {"original"}:
            return r, i
    return "original", len(ladder) - 1


def outcome_of(ladder: list[str], rendition: str, rung: int) -> str:
    if ladder == ["original"]:
        return "missing_edge"
    if rendition == "original":
        return "stuck"
    return "ok" if rung == 0 else "ladder_down"


# ---------- a túloldal: böngésző-azonosító (JS nélkül is) + a felmérés ----------
# (minta, rendszer, verzió: None | "1" = 1. csoport | "1.2" = 1. és 2. csoport | szöveg = rögzített, eszköz)
_OS_RULES: tuple[tuple[str, str, Optional[str], str], ...] = (
    (r"Windows NT 10\.0", "Windows", "=10/11", "desktop"),
    (r"Windows NT 6\.3", "Windows", "=8.1", "desktop"),
    (r"Windows NT 6\.2", "Windows", "=8", "desktop"),
    (r"Windows NT 6\.1", "Windows", "=7", "desktop"),
    (r"Windows NT 6\.0", "Windows", "=Vista", "desktop"),
    (r"Windows NT 5\.[12]", "Windows", "=XP", "desktop"),
    (r"Tizen[ /]?(\d+(?:\.\d+)?)?", "Tizen", "1", "tv"),
    (r"Web0S|webOS", "webOS", None, "tv"),
    (r"Android[^;)]*;.*\b(?:AFT\w+|BRAVIA|Android TV|GoogleTV)\b", "Android TV", None, "tv"),
    (r"SMART-TV|SmartTV|HbbTV|NetCast|VIDAA|Roku|CrKey|AppleTV", "Smart TV", None, "tv"),
    (r"iPad.*? OS (\d+)[_.](\d+)", "iPadOS", "1.2", "tablet"),
    (r"(?:iPhone|iPod).*? OS (\d+)[_.](\d+)", "iOS", "1.2", "phone"),
    (r"Android (\d+(?:\.\d+)*)(?=.*Mobile)", "Android", "1", "phone"),
    (r"Android (\d+(?:\.\d+)*)", "Android", "1", "tablet"),
    (r"CrOS", "ChromeOS", None, "desktop"),
    (r"Mac OS X (\d+)[_.](\d+)", "macOS", "1.2", "desktop"),
    (r"Linux|X11", "Linux", None, "desktop"),
)
_BROWSER_RULES: tuple[tuple[str, str], ...] = (
    (r"Edg(?:e|A|iOS)?/(\d+)", "Edge"),
    (r"OPR/(\d+)|Opera[/ ](\d+)", "Opera"),
    (r"SamsungBrowser/(\d+)", "Samsung Internet"),
    (r"(?:Firefox|FxiOS)/(\d+)", "Firefox"),
    (r"CriOS/(\d+)", "Chrome"),
    (r"; wv\).*Chrome/(\d+)", "Android WebView"),
    (r"Chrome/(\d+)", "Chrome"),
    (r"Version/(\d+)(?:\.\d+)*.*Safari", "Safari"),
    (r"MSIE (\d+)|Trident/.*rv:(\d+)", "Internet Explorer"),
    (r"AppleWebKit", "WebKit"),
)


def describe_ua(ua: Optional[str]) -> dict[str, Any]:
    ua = ua or ""
    d: dict[str, Any] = {"os": "unknown", "os_version": None, "device": "desktop", "browser": "unknown", "browser_version": None}
    for pat, name, ver, dev in _OS_RULES:
        m = re.search(pat, ua)
        if m:
            d["os"], d["device"] = name, dev
            if ver and ver.startswith("="):
                d["os_version"] = ver[1:]
            elif ver == "1" and m.lastindex and m.group(1):
                d["os_version"] = m.group(1)
            elif ver == "1.2" and m.lastindex and m.lastindex >= 2:
                d["os_version"] = f"{m.group(1)}.{m.group(2)}"
            break
    for pat, name in _BROWSER_RULES:
        m = re.search(pat, ua)
        if m:
            d["browser"] = name
            d["browser_version"] = next((g for g in m.groups() if g), None)
            break
    d["label"] = device_label(d)
    return d


def device_label(d: dict[str, Any]) -> str:
    sys_ = " ".join(x for x in (d.get("os"), d.get("os_version")) if x and x != "unknown") or "Unknown system"
    br = " ".join(x for x in (d.get("browser"), d.get("browser_version")) if x and x != "unknown") or "unknown browser"
    return f"{sys_} · {br}"


def refine(d: dict[str, Any], probe: dict[str, Any]) -> dict[str, Any]:
    """A felmérés pontosít: iPad asztali módban „Macintosh”-nak mondja magát; Windows 11 a kliens-tippekből."""
    d = dict(d)
    if d.get("os") == "macOS" and int(probe.get("max_touch") or 0) > 1:
        d.update(os="iPadOS", os_version=None, device="tablet")
    # a kliens-tipp „platform;változat” (pl. „Windows;15.0.0”): csak akkor dönt, ha a tipp platformja is Windows
    # (utánzatban a böngésző-azonosító Windows, a tipp a valódi gépé — abból nem lesz „Windows 10”)
    plat, _, pv = str(probe.get("platform_version") or "").rpartition(";")
    if d.get("os") == "Windows" and d.get("os_version") == "10/11" and plat == "Windows" and re.match(r"^\d+", pv):
        d["os_version"] = "11" if int(pv.split(".")[0]) >= 13 else "10"
    d["label"] = device_label(d)
    return d


def caps_for(device: dict[str, Any], probe: Optional[dict[str, Any]]) -> set[str]:
    """A túloldal képességei. Felmérés nélkül (nincs JS) üres: a szerver a képes változatot adja."""
    caps: set[str] = set()
    if not probe:
        return caps
    caps.add("js")
    # Beágyazott PDF csak asztali gépen: telefonon, táblagépen, tévén az első lapnál megáll vagy letöltést kér
    if probe.get("pdf_viewer") and device.get("device") == "desktop":
        caps.add("pdf_inline")
    if probe.get("ws"):
        caps.add("live_ws")
    if probe.get("sse"):
        caps.add("live_sse")
    if probe.get("fullscreen"):
        caps.add("fullscreen")
    for k, v in (probe.get("video") or {}).items():
        if v in ("probably", "maybe") and re.match(r"^[a-z0-9_]{2,12}$", str(k)):
            caps.add(f"video_{k}")
    return caps


def clean_probe(raw: Any) -> dict[str, Any]:
    """A fogadó felmérése → csak az ismert mezők, korlátos hosszal (idegen adat: nem bízunk benne)."""
    if not isinstance(raw, dict):
        return {}

    def num(v, hi=100000):
        try:
            return max(0, min(hi, float(v)))
        except (TypeError, ValueError):
            return None

    out: dict[str, Any] = {}
    for k in ("platform", "lang", "platform_version", "model"):
        if isinstance(raw.get(k), str):
            out[k] = raw[k][:80]
    for k in ("pdf_viewer", "ws", "sse", "fullscreen", "touch", "cookies", "es6", "fetch"):
        if k in raw:
            out[k] = bool(raw[k])
    for k in ("dpr", "max_touch"):
        if num(raw.get(k), 64) is not None:
            out[k] = num(raw.get(k), 64)
    for k in ("screen", "viewport"):
        v = raw.get(k)
        if isinstance(v, list) and len(v) == 2 and all(num(x) is not None for x in v):
            out[k] = [int(num(v[0])), int(num(v[1]))]
    vid = raw.get("video")
    if isinstance(vid, dict):
        out["video"] = {str(k)[:12]: str(v)[:12] for k, v in list(vid.items())[:8]}
    return out


# ---------- munkamenet ----------

def _jsonb(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False)


async def create(file_id: str, *, minutes: Optional[int] = None, via: str = "web") -> dict[str, Any]:
    """A belépett felhasználó (a feladó) munkamenete egy fájlra. Az előrenderelés azonnal indul a háttérben.
    FileNotFoundError, ha a fájl nincs (vagy nem érhető el a feladónak)."""
    from app import db
    from app.storage import display_label
    from app.storage.files import file_workspace
    from app.tools.crafts import existing
    src = existing(file_id)
    owner, ws = tenancy.current_user_id(), file_workspace(file_id)
    ext = src.suffix.lstrip(".").lower()
    kind = kind_of(ext)
    minutes = TTL_MIN_DEFAULT if not minutes else max(5, min(TTL_MIN_MAX, int(minutes)))
    sid, label = uuid.uuid4().hex, (display_label(file_id) or src.name)[:200]
    rows: list[dict[str, Any]] = []
    for _ in range(8):                  # a kód egyedi, és soha nem kerül újra kiadásra (régi link ≠ új fájl)
        rows = await db._rows(
            "INSERT INTO handoff_sessions (id, code, owner_id, workspace_id, file_id, label, source_ext, source_kind, "
            "source_bytes, via, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now() + make_interval(mins => %s)) "
            "ON CONFLICT (code) DO NOTHING RETURNING *",
            (sid, new_code(), owner, ws, file_id, label, ext, kind, src.stat().st_size, via, minutes))
        if rows:
            break
    if not rows:
        raise RuntimeError("No free code right now — try again.")
    s = rows[0]
    await db._rows("INSERT INTO handoff_log (session_id, owner_id, workspace_id, file_id, source_ext, source_kind, "
                   "source_bytes, ladder) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                   (sid, owner, ws, file_id, ext, kind, s["source_bytes"], ladder_for(kind)))
    start_prerender(s)
    log.info("kézfogás %s: %s (%s, %s) %s perc, %s", s["code"], file_id, kind, ext, minutes, via)
    return await view(s)


async def by_code(code: Optional[str]) -> Optional[dict[str, Any]]:
    from app import db
    if not code:
        return None
    rows = await db._rows("SELECT *, extract(epoch FROM expires_at - now())::float AS left_s FROM handoff_sessions "
                          "WHERE code = %s", (code,))
    return rows[0] if rows else None


def state_of(s: dict[str, Any]) -> str:
    if s.get("ended_at"):
        return "ended"
    if float(s.get("left_s") or 0) <= 0:
        return "expired"
    return s.get("state") or "waiting"


def live(s: Optional[dict[str, Any]]) -> bool:
    return bool(s) and state_of(s) in ("waiting", "opened", "allowed")


async def view(s: dict[str, Any]) -> dict[str, Any]:
    """A feladónak (web, MCP): kód, cím, QR, lejárat, állapot."""
    if "left_s" not in s:
        s = await by_code(s["code"]) or s
    url = f"{base_url()}/{s['code']}"
    return {"code": s["code"], "code_pretty": pretty(s["code"]), "url": url, "entry_url": base_url(), "qr_url": f"{url}/qr.svg",
            "state": state_of(s), "expires_in_s": max(0, int(float(s.get("left_s") or 0))), "label": s.get("label"),
            "kind": s["source_kind"], "ext": s["source_ext"], "file_id": s["file_id"],
            "ladder": [{"rendition": r, "label": label_of(r)} for r in ladder_for(s["source_kind"])]}


async def status(code: Optional[str], owner: str) -> dict[str, Any]:
    """A feladó lapja: ki nyitotta meg, mit kapott, mennyi idő alatt; mi készült el."""
    from app import db
    s = await by_code(normalize_code(code))
    if not s or s["owner_id"] != owner:
        raise LookupError("No such code — or it isn't yours.")
    logs = await db._rows("SELECT * FROM handoff_log WHERE session_id = %s ORDER BY id", (s["id"],))
    viewers = [{"device": (l.get("device") or {}).get("label") or "Unknown device",
                "rendition": l.get("rendition"), "rendition_label": label_of(l["rendition"]) if l.get("rendition") else None,
                "outcome": l["outcome"], "t_first_image_ms": l.get("t_first_image_ms") or l.get("t_first_image_srv_ms"),
                "javascript": l.get("probe") is not None, "opened_at": l.get("opened_at")}
               for l in logs if l.get("viewer")]
    st = prep_state(s["id"])
    prepared = {k: st.get(k) for k in ("pages", "pdf", "image") if st.get(k)}
    if st.get("pages_n"):
        prepared["pages_n"] = st["pages_n"]
    return {**(await view(s)), "viewers": viewers, "prepared": prepared, "log_rows": len(logs)}


async def end(code: Optional[str], owner: str) -> dict[str, Any]:
    from app import db
    rows = await db._rows("UPDATE handoff_sessions SET state = 'ended', ended_at = coalesce(ended_at, now()) "
                          "WHERE code = %s AND owner_id = %s RETURNING id", (normalize_code(code), owner))
    if not rows:
        raise LookupError("No such code — or it isn't yours.")
    shutil.rmtree(session_dir(rows[0]["id"]), ignore_errors=True)
    return {"ended": True}


# ---------- a fogadóoldal: megnyitás, felmérés, események ----------

async def open_view(s: dict[str, Any], ua: Optional[str]) -> dict[str, Any]:
    """Egy megnyitás: saját fogadó-azonosító + naplósor (az első megnyitás a létrehozáskor írt „waiting” sort kapja).
    A JS nélküli döntés már itt bekerül; a felmérés felülírja."""
    from app import db
    viewer, device = secrets.token_urlsafe(9), describe_ua(ua)
    ladder = ladder_for(s["source_kind"])
    rendition, rung = choose(ladder, set(), available(s))
    first = outcome_of(ladder, rendition, rung)         # hiányzó él / elakadt: már a megnyitáskor látszik (JS nélkül is)
    args = (viewer, (ua or "")[:400], _jsonb(device), rendition, rung, first if first in ("missing_edge", "stuck") else "opened")
    rows = await db._rows(
        "UPDATE handoff_log SET viewer = %s, ua = %s, device = %s::jsonb, rendition = %s, rung = %s, outcome = %s, "
        "opened_at = now(), updated_at = now() WHERE id = (SELECT id FROM handoff_log WHERE session_id = %s AND "
        "viewer IS NULL ORDER BY id LIMIT 1) RETURNING id", (*args, s["id"]))
    if not rows:            # újabb képernyő: saját sor — de egy kóddal legfeljebb MAX_VIEWERS (újratöltögetés ne hízlalja)
        await db._rows(
            "INSERT INTO handoff_log (viewer, ua, device, rendition, rung, outcome, session_id, owner_id, workspace_id, "
            "file_id, source_ext, source_kind, source_bytes, ladder, opened_at) SELECT %s, %s, %s::jsonb, %s, %s, %s, "
            "%s, %s, %s, %s, %s, %s, %s, %s, now() WHERE (SELECT count(*) FROM handoff_log WHERE session_id = %s) < %s",
            (*args, s["id"], s["owner_id"], s["workspace_id"], s["file_id"], s["source_ext"], s["source_kind"],
             s["source_bytes"], ladder, s["id"], MAX_VIEWERS))
    await db._rows("UPDATE handoff_sessions SET opened_at = coalesce(opened_at, now()), "
                   "state = CASE WHEN state = 'waiting' THEN 'opened' ELSE state END WHERE id = %s", (s["id"],))
    return {"viewer": viewer, "device": device, "rendition": rendition, "rung": rung}


async def log_row(s: dict[str, Any], viewer: Optional[str]) -> Optional[dict[str, Any]]:
    from app import db
    if not viewer or not _VIEWER_RE.match(viewer):
        return None
    rows = await db._rows("SELECT * FROM handoff_log WHERE session_id = %s AND viewer = %s", (s["id"], viewer))
    return rows[0] if rows else None


async def on_probe(s: dict[str, Any], viewer: Optional[str], raw: Any, ua: Optional[str]) -> dict[str, Any]:
    """A felmérés → a létra foka (a tábla szerint) → amit a fogadó megjelenít. Ha egy megjelenítés nem készül el,
    a következő fok jön — ez is a naplóba kerül."""
    from app import db
    row = await log_row(s, viewer)
    if row is None:
        row = {"device": describe_ua(ua)}
        viewer = (await open_view(s, ua))["viewer"]
    probe = clean_probe(raw)
    device = refine(row.get("device") or describe_ua(ua), probe)
    caps = caps_for(device, probe)
    ladder = ladder_for(s["source_kind"])
    rendition, rung, have = await decide(s, caps)
    outcome = outcome_of(ladder, rendition, rung)
    await db._rows("UPDATE handoff_log SET probe = %s::jsonb, device = %s::jsonb, caps = %s, rendition = %s, rung = %s, "
                   "outcome = %s, error = %s, updated_at = now() WHERE session_id = %s AND viewer = %s",
                   (_jsonb(probe), _jsonb(device), sorted(caps), rendition, rung, outcome,
                    _errors(s) if outcome in ("stuck", "ladder_down") else None, s["id"], viewer))
    return {"viewer": viewer, **(await plan(s, rendition, ladder, have, caps)), "rung": rung, "outcome": outcome,
            "device": device["label"]}


async def decide(s: dict[str, Any], caps: set[str]) -> tuple[str, int, set[str]]:
    """A létra foka a túloldal képességeire — és ha a fokhoz tartozó megjelenítés nem készül el, a következő fok."""
    ladder, have = ladder_for(s["source_kind"]), available(s)
    while True:
        rendition, rung = choose(ladder, caps, have)
        u = uses(rendition)
        if u == "original" or await ensure(s, u):
            return rendition, rung, have
        have.discard(u)                 # nem készült el: a létrán lejjebb


async def plan(s: dict[str, Any], rendition: str, ladder: list[str], have: set[str], caps: set[str]) -> dict[str, Any]:
    """Amit a fogadó megjelenít: a megjelenítés, a lapok száma és a címek (a többi fok kézi váltásnak)."""
    st = prep_state(s["id"])
    rs = table()["renditions"]
    other = [{"rendition": r, "label": rs[r]["label"]} for r in ladder
             if r != rendition and set(rs[r]["needs"]) <= caps and rs[r]["uses"] in have | {"original"}]
    out = {"rendition": rendition, "label": s.get("label") or "", "pages": int(st.get("pages_n") or 0),
           "aspect": st.get("aspect"), "others": other}
    return out


async def on_event(s: dict[str, Any], viewer: Optional[str], ev: Any) -> None:
    from app import db
    if not isinstance(ev, dict) or await log_row(s, viewer) is None:
        return
    kind = ev.get("kind")
    if kind == "first_image":
        try:
            t = max(0, min(600000, int(float(ev.get("t_ms")))))
        except (TypeError, ValueError):
            return
        await db._rows("UPDATE handoff_log SET t_first_image_ms = coalesce(t_first_image_ms, %s), updated_at = now() "
                       "WHERE session_id = %s AND viewer = %s", (t, s["id"], viewer))
        pv = ev.get("platform_version")
        if isinstance(pv, str) and pv:
            row = await log_row(s, viewer)
            device = refine((row or {}).get("device") or {}, {"platform_version": pv[:40]})
            await db._rows("UPDATE handoff_log SET device = %s::jsonb WHERE session_id = %s AND viewer = %s",
                           (_jsonb(device), s["id"], viewer))
    elif kind == "error":
        await db._rows("UPDATE handoff_log SET outcome = 'stuck', error = %s, updated_at = now() "
                       "WHERE session_id = %s AND viewer = %s", (str(ev.get("detail") or "")[:300], s["id"], viewer))
    elif kind == "switch" and ev.get("rendition") in table()["renditions"]:
        ladder = ladder_for(s["source_kind"])
        r = ev["rendition"]
        rung = ladder.index(r) if r in ladder else len(ladder) - 1
        await db._rows("UPDATE handoff_log SET rendition = %s, rung = %s, outcome = %s, updated_at = now() "
                       "WHERE session_id = %s AND viewer = %s", (r, rung, outcome_of(ladder, r, rung), s["id"], viewer))


async def note_served(s: dict[str, Any], viewer: Optional[str]) -> None:
    """A szerver mérése: a lap kiszolgálásától az első megjelenítés (kép, PDF) kiszolgálásáig — JS nélkül is."""
    from app import db
    if viewer and _VIEWER_RE.match(viewer):
        await db._rows("UPDATE handoff_log SET t_first_image_srv_ms = (extract(epoch FROM now() - opened_at) * 1000)::int, "
                       "outcome = CASE WHEN outcome = 'opened' THEN (CASE WHEN rung = 0 THEN 'ok' ELSE 'ladder_down' END) "
                       "ELSE outcome END, updated_at = now() "
                       "WHERE session_id = %s AND viewer = %s AND t_first_image_srv_ms IS NULL AND opened_at IS NOT NULL",
                       (s["id"], viewer))


# ---------- rossz kód: IP-nként ----------

_bad: dict[str, deque] = defaultdict(deque)


def blocked(ip: str) -> bool:
    q, now = _bad[ip], time.time()
    while q and q[0] < now - BAD_WINDOW_S:
        q.popleft()
    if not q:
        _bad.pop(ip, None)
        return False
    return len(q) >= BAD_LIMIT


def note_bad(ip: str) -> None:
    _bad[ip].append(time.time())


# ---------- megjelenítések: előrenderelés + igény szerint ----------

_locks: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)
_tasks: dict[str, asyncio.Task] = {}


def session_dir(sid: str) -> Path:
    return settings.DATA_DIR / "handoff" / sid


def prep_state(sid: str) -> dict[str, Any]:
    try:
        return json.loads((session_dir(sid) / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def _prep_put(sid: str, **kw: Any) -> None:
    d = session_dir(sid)
    d.mkdir(parents=True, exist_ok=True)
    st = {**prep_state(sid), **kw}
    tmp = d / ".state.json"
    tmp.write_text(json.dumps(st))
    os.replace(tmp, d / "state.json")


def _errors(s: dict[str, Any]) -> Optional[str]:
    st = prep_state(s["id"])
    errs = [f"{k[:-6]}: {v}" for k, v in st.items() if k.endswith("_error")]
    return "; ".join(errs)[:300] or None


def available(s: dict[str, Any]) -> set[str]:
    """Ami elkészült vagy elkészülhet (a hibás kiesik); az eredeti mindig."""
    st = prep_state(s["id"])
    return {k for k in ("pages", "pdf", "image") if st.get(k) != "error"} | {"original"}


@contextmanager
def _as(uid: str):
    tok = tenancy.set_user(uid)
    try:
        yield
    finally:
        tenancy.reset(tok)


def source(s: dict[str, Any]) -> Path:
    root = tenancy.user_root(s["workspace_id"])
    for sub in ("inputs", "outputs"):
        p = root / sub / s["file_id"]
        if p.exists():
            return p
    raise FileNotFoundError("The file isn't there any more — ask for a new code.")


async def ensure(s: dict[str, Any], what: str) -> bool:
    """Egy megjelenítés-fajta (pages | pdf | image) elkészítése — idempotens, egyszerre egyszer. False: nem ment
    (az ok a state.json-ban: <fajta>_error)."""
    sid = s["id"]
    if prep_state(sid).get(what) in ("ready", "error"):
        return prep_state(sid)[what] == "ready"
    async with _locks[(sid, what)]:
        st = prep_state(sid)
        if st.get(what) in ("ready", "error"):
            return st[what] == "ready"
        t0 = time.monotonic()
        try:
            with _as(s["workspace_id"]):
                await {"pages": _make_pages, "pdf": _make_pdf, "image": _make_image}[what](s)
        except Exception as e:          # noqa: BLE001 — a hiba a naplóba és a létrán lejjebb, nem a fogadóra
            log.warning("kézfogás %s: %s nem készült el: %s", s.get("code"), what, e)
            _prep_put(sid, **{what: "error", f"{what}_error": str(e)[:200]})
            return False
        _prep_put(sid, **{what: "ready", f"{what}_ms": int((time.monotonic() - t0) * 1000)})
        return True


async def _make_pages(s: dict[str, Any]) -> None:
    from app.tools import crafts
    src, sid = source(s), s["id"]
    d = session_dir(sid) / "pages"
    d.mkdir(parents=True, exist_ok=True)
    ext = src.suffix.lstrip(".").lower()
    if ext in ("pptx", "deckcraft") and crafts.office_cli("deck"):
        out = session_dir(sid) / "deck-render"
        try:            # a DeckCraft egy hívásban az összes diát (19 dia 1920 px: ~0,5 s), a videós dián a poszterkocka
            await crafts.run_cli(crafts.office_cli("deck"), "deckcraft-cli", "render", str(src), "--all", "--scale",
                                 f"{MASTER_W / 960:.3f}", str(out))
            files = sorted(out.glob("slide-*.png"), key=lambda p: int(re.sub(r"\D", "", p.stem) or 0))
            if files:
                for i, f in enumerate(files, 1):
                    os.replace(f, d / f"m-{i:04d}.png")
                shutil.rmtree(out, ignore_errors=True)
                _prep_put(sid, pages_n=len(files), pages_via="deck", aspect=_aspect(d / "m-0001.png"))
                return
        except Exception as e:          # noqa: BLE001 — a PDF-úton még mehet
            log.info("kézfogás %s: a DeckCraft-render nem ment (%s) — PDF-en át", s.get("code"), e)
        shutil.rmtree(out, ignore_errors=True)
    if not await ensure(s, "pdf"):
        raise RuntimeError(prep_state(sid).get("pdf_error") or "no PDF")
    from app.tools.previews import page_count_pdf
    pdf = session_dir(sid) / "doc.pdf"
    n = await asyncio.to_thread(page_count_pdf, pdf)
    if n < 1:
        raise RuntimeError("the PDF has no pages")
    await _pdftoppm(pdf, 1, 1, d)                       # az első lap azonnal, a többi utána
    _prep_put(sid, pages_n=n, pages_via="pdf", aspect=_aspect(_master(d, 1)))
    if n > 1:
        async def rest():
            try:
                await _pdftoppm(pdf, 2, min(n, PAGES_EAGER), d)
            except Exception as e:      # noqa: BLE001 — a lap igény szerint is elkészül
                log.info("kézfogás %s: előrenderelés 2..%d: %s", s.get("code"), min(n, PAGES_EAGER), e)
        _spawn(f"{sid}:rest", rest())


def _master(d: Path, n: int) -> Optional[Path]:
    for ext in ("png", "jpg"):
        p = d / f"m-{n:04d}.{ext}"
        if p.exists():
            return p
    return None


def _aspect(p: Optional[Path]) -> Optional[float]:
    if p is None:
        return None
    from PIL import Image
    with Image.open(p) as im:
        return round(im.width / im.height, 4) if im.height else None


async def _pdftoppm(pdf: Path, first: int, last: int, d: Path) -> None:
    """A PDF first..last lapja JPEG-mesterképnek (1920 px széles) → m-NNNN.jpg."""
    tmp = d / f".pp-{first}-{last}-{uuid.uuid4().hex[:6]}"
    tmp.mkdir()
    try:
        proc = await asyncio.create_subprocess_exec(
            "pdftoppm", "-f", str(first), "-l", str(last), "-scale-to-x", str(MASTER_W), "-scale-to-y", "-1",
            "-jpeg", "-jpegopt", "quality=88", str(pdf), str(tmp / "p"),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(proc.communicate(), timeout=180)
        if proc.returncode != 0:
            raise RuntimeError((err or b"").decode("utf-8", "replace")[-200:] or "pdftoppm failed")
        for f in tmp.glob("p-*.jpg"):
            n = int(f.stem.rsplit("-", 1)[1])
            os.replace(f, d / f"m-{n:04d}.jpg")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def page_master(s: dict[str, Any], n: int) -> Path:
    if not await ensure(s, "pages"):
        raise FileNotFoundError("These pages couldn't be prepared.")
    st, d = prep_state(s["id"]), session_dir(s["id"]) / "pages"
    if n < 1 or n > int(st.get("pages_n") or 0):
        raise FileNotFoundError(f"There is no page {n}.")
    m = _master(d, n)
    if m is None and st.get("pages_via") == "pdf":
        async with _locks[(s["id"], f"m{n}")]:
            m = _master(d, n)
            if m is None:
                await _pdftoppm(session_dir(s["id"]) / "doc.pdf", n, n, d)
                m = _master(d, n)
    if m is None:
        raise FileNotFoundError(f"Page {n} couldn't be prepared.")
    return m


def snap_width(w: Any) -> int:
    try:
        w = int(w)
    except (TypeError, ValueError):
        return 1280
    return next((x for x in WIDTHS if x >= w), WIDTHS[-1])


async def page_jpeg(s: dict[str, Any], n: int, w: Any = 1280) -> Path:
    w = snap_width(w)
    out = session_dir(s["id"]) / "pages" / f"p-{n:04d}-{w}.jpg"
    if out.exists():
        return out
    m = await page_master(s, n)
    async with _locks[(s["id"], f"j{n}-{w}")]:
        if not out.exists():
            await asyncio.to_thread(_derive_jpeg, m, out, w)
    return out


def _flat_rgb(im):
    from PIL import Image
    if im.mode in ("RGBA", "LA", "P"):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    return im.convert("RGB")


def _derive_jpeg(src: Path, out: Path, w: int) -> None:
    from PIL import Image
    with Image.open(src) as im:
        im = _flat_rgb(im)
        if im.width > w:
            im = im.resize((w, max(1, round(im.height * w / im.width))), Image.Resampling.LANCZOS)
        tmp = out.with_name(f".{out.name}")
        im.save(tmp, "JPEG", quality=84, optimize=True, progressive=True)
    os.replace(tmp, out)


async def _make_pdf(s: dict[str, Any]) -> None:
    from app.tools import previews
    src, d = source(s), session_dir(s["id"])
    d.mkdir(parents=True, exist_ok=True)
    try:
        pdf = await previews.as_pdf(src)
    except Exception as first:          # noqa: BLE001 — irodai formátumnál a LibreOffice a tartalék
        from app.tools import anyconvert
        ext = src.suffix.lstrip(".").lower()
        if ext not in anyconvert.DOCS | anyconvert.SLIDES | anyconvert.SHEETS | {"key", "pages", "numbers"}:
            raise
        pdf = d / "lo.pdf"
        try:
            await anyconvert.lo_convert(src, pdf)
        except Exception:               # noqa: BLE001
            raise first from None
    dst = d / "doc.pdf"
    tmp = d / ".doc.pdf"
    tmp.unlink(missing_ok=True)
    try:
        os.link(pdf, tmp)               # ugyanazon a köteten: nincs másolás (egy 30 MB-os PDF-nél sem)
    except OSError:
        shutil.copyfile(pdf, tmp)
    os.replace(tmp, dst)
    _prep_put(s["id"], pdf_bytes=dst.stat().st_size)


async def _make_image(s: dict[str, Any]) -> None:
    from app.tools import previews
    src, d = source(s), session_dir(s["id"])
    d.mkdir(parents=True, exist_ok=True)
    ext = src.suffix.lstrip(".").lower()
    if ext in ("heic", "heif", "avif"):
        import pillow_heif
        pillow_heif.register_heif_opener()
    if ext in previews._IMG | {"heic", "heif", "avif"}:
        flat = src
    elif ext in previews._PHOTO:
        flat = await previews._photo_png(src)
    else:
        flat = await previews.render(src, 1, 2400)
    name = await asyncio.to_thread(_web_image, flat, d, ext == "gif")
    _prep_put(s["id"], image_name=name)


def _web_image(src: Path, d: Path, keep_gif: bool) -> str:
    """Bármilyen kép → amit minden böngésző megmutat: JPEG (átlátszóval PNG), a fotó elforgatása beégetve (a régi
    böngészők az EXIF-irányt nem nézik), legfeljebb 4096 px. A GIF marad (mozgás)."""
    from PIL import Image, ImageOps
    if keep_gif:
        shutil.copyfile(src, d / "image.gif")
        return "image.gif"
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
        im.thumbnail((4096, 4096), Image.Resampling.LANCZOS)
        if alpha:
            im.convert("RGBA").save(d / "image.png", "PNG", optimize=True)
            return "image.png"
        _flat_rgb(im).save(d / "image.jpg", "JPEG", quality=88, optimize=True, progressive=True)
        return "image.jpg"


def _spawn(key: str, coro) -> None:
    t = asyncio.create_task(coro)
    _tasks[key] = t
    t.add_done_callback(lambda _t: _tasks.pop(key, None))


def start_prerender(s: dict[str, Any]) -> None:
    """A létrehozáskor: a létra megjelenítés-fajtái a létra sorrendjében, utána az első lapok 1280 px-es képe."""
    async def go():
        wanted: list[str] = []
        for r in ladder_for(s["source_kind"]):
            u = uses(r)
            if u != "original" and u not in wanted:
                wanted.append(u)
        for u in wanted:
            if await ensure(s, u) and u == "pages":
                await page_jpeg(s, 1, 1280)
        if prep_state(s["id"]).get("pages") == "ready":
            for n in range(2, min(int(prep_state(s["id"]).get("pages_n") or 0), PAGES_EAGER) + 1):
                try:
                    await page_jpeg(s, n, 1280)
                except FileNotFoundError:
                    break
    _spawn(s["id"], _guarded(s, go()))


async def _guarded(s: dict[str, Any], coro) -> None:
    try:
        await coro
    except Exception:                   # noqa: BLE001 — az előrenderelés hibája nem dönti el a kézfogást
        log.exception("kézfogás %s: előrenderelés", s.get("code"))


async def sweep() -> int:
    """A lejárt / lezárt munkamenetek megjelenítései le a kötetről (a napló marad). A takarító hurok hívja."""
    from app import db
    base = settings.DATA_DIR / "handoff"
    if not base.is_dir():
        return 0
    ids = [p.name for p in base.iterdir() if p.is_dir()]
    if not ids:
        return 0
    if not db.enabled():
        gone = [i for i in ids if time.time() - (base / i).stat().st_mtime > 2 * 86400]
    else:
        rows = await db._rows("SELECT id FROM handoff_sessions WHERE id = ANY(%s) AND ended_at IS NULL "
                              "AND expires_at > now() - interval '1 hour'", (ids,))
        keep = {r["id"] for r in rows}
        gone = [i for i in ids if i not in keep]
    for i in gone:
        shutil.rmtree(base / i, ignore_errors=True)
    return len(gone)
