"""Generáladapter „Kézfogás” F0 (app/handoff.py, app/routes/handoff.py).

Egységtesztek (adatbázis nélkül): a kód ábécéje, az útválasztó adattábla és a létra, a böngésző-azonosító, a
felmérés tisztítása, a rossz kódok korlátja. Postgresszel (TEST_DATABASE_URL / pgtemp) a teljes kör: munkamenet →
fogadóoldal (JS-sel és nélküle) → lapkép → napló, és az elfogadás F0-ban mérhető pontjai:
    (b) JavaScript nélkül is a képes változat     (d) tíz rossz kód után korlátozás
    (g) ismeretlen formátum: eredeti + hiányzó él (h) minden munkamenethez naplósor
SQLite sehol."""
from __future__ import annotations

import json
import re

import pytest

from app import handoff

WIN_CHROME = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
          "Version/17.5 Mobile/15E148 Safari/604.1")
DESKTOP_PROBE = {"platform": "Win32", "screen": [1920, 1080], "dpr": 1, "viewport": [1920, 960], "pdf_viewer": True,
                 "ws": True, "sse": True, "fullscreen": True, "touch": False, "max_touch": 0,
                 "video": {"h264": "probably", "hevc": "", "webm_vp9": "probably", "av1": "probably"}}
PHONE_PROBE = {**DESKTOP_PROBE, "screen": [390, 844], "dpr": 3, "viewport": [390, 664], "touch": True, "max_touch": 5}


# ---------- egységtesztek ----------

def test_code_alphabet_has_no_lookalikes_and_normalizes():
    for ch in "0O1IL2Z5S8B6GQ":
        assert ch not in handoff.ALPHABET
    codes = {handoff.new_code() for _ in range(2000)}
    assert all(len(c) == 6 and set(c) <= set(handoff.ALPHABET) for c in codes)
    assert len(codes) > 1990                                  # nem ismétlődik
    assert handoff.normalize_code(" acd-479 ") == "ACD479"
    assert handoff.normalize_code("ACD 479") == "ACD479"
    assert handoff.normalize_code("ACD47") is None            # rövid
    assert handoff.normalize_code("ACD470") is None           # a 0 nincs az ábécében
    assert handoff.pretty("ACD479") == "ACD 479"


def test_routing_is_a_data_table_and_every_ladder_ends_in_the_original():
    t = handoff.table()
    for kind, lad in t["routes"].items():
        assert all(r in t["renditions"] for r in lad), kind
        assert handoff.ladder_for(kind)[-1] == "original"
    assert handoff.kind_of("pptx") == "presentation"
    assert handoff.kind_of("deckcraft") == "presentation"     # a tábla felülírja a katalógust
    assert handoff.kind_of("docx") == "document"
    assert handoff.kind_of("heic") == "image"
    assert handoff.kind_of("qqq") == "other"
    assert handoff.ladder_for("other") == ["original"]


@pytest.mark.parametrize("kind, caps, have, want, outcome", [
    ("presentation", {"js"}, {"pages", "pdf"}, "slides", "ok"),
    ("presentation", set(), {"pages", "pdf"}, "pages", "ladder_down"),                 # JS nélkül: a képes változat
    ("presentation", {"js"}, {"pdf"}, "pdf_link", "ladder_down"),                      # lapkép nincs, telefon → a PDF megnyitása
    ("presentation", {"js", "pdf_inline"}, {"pdf"}, "pdf_inline", "ladder_down"),
    ("document", {"js", "pdf_inline"}, {"pages", "pdf"}, "pdf_inline", "ok"),
    ("document", {"js"}, {"pages", "pdf"}, "pages", "ladder_down"),                    # telefon: nincs beágyazott PDF
    ("document", {"js"}, set(), "original", "stuck"),                                   # semmi sem készült el
    ("document", set(), {"pdf"}, "pdf_link", "ladder_down"),                          # JS nélkül, lapkép nélkül
    ("image", set(), {"image"}, "image", "ok"),
    ("video", {"js"}, {"pages"}, "original", "missing_edge"),                          # F0-ban a videónak nincs éle
    ("other", {"js"}, {"pages"}, "original", "missing_edge"),
])
def test_ladder(kind, caps, have, want, outcome):
    lad = handoff.ladder_for(kind)
    r, rung = handoff.choose(lad, caps, have)
    assert r == want
    assert handoff.outcome_of(lad, r, rung) == outcome


@pytest.mark.parametrize("ua, label, device", [
    (WIN_CHROME, "Windows 10/11 · Chrome 131", "desktop"),
    (WIN_CHROME.replace("Chrome/131.0.0.0 Safari/537.36", "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.2903.70"),
     "Windows 10/11 · Edge 131", "desktop"),
    ("Mozilla/5.0 (Windows NT 6.1; Trident/7.0; rv:11.0) like Gecko", "Windows 7 · Internet Explorer 11", "desktop"),
    (IPHONE, "iOS 17.5 · Safari 17", "phone"),
    ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36",
     "Android 14 · Chrome 130", "phone"),
    ("Mozilla/5.0 (Linux; Android 4.4.2; GT-I9505) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/30.0.0.0 "
     "Mobile Safari/537.36", "Android 4.4.2 · Chrome 30", "phone"),
    ("Mozilla/5.0 (SMART-TV; LINUX; Tizen 6.0) AppleWebKit/537.36 (KHTML, like Gecko) 76.0.3809.146/6.0 TV Safari/537.36",
     "Tizen 6.0 · WebKit", "tv"),
    ("Mozilla/5.0 (Web0S; Linux/SmartTV) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/87.0.4280.88 Safari/537.36 WebAppManager",
     "webOS · Chrome 87", "tv"),
    ("Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0", "Linux · Firefox 133", "desktop"),
    ("", "Unknown system · unknown browser", "desktop"),
])
def test_describe_ua(ua, label, device):
    d = handoff.describe_ua(ua)
    assert d["label"] == label
    assert d["device"] == device


def test_probe_refines_ipad_and_windows_11():
    mac = handoff.describe_ua("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                              "Version/17.5 Safari/605.1.15")
    assert handoff.refine(mac, {"max_touch": 5})["os"] == "iPadOS"          # iPad asztali módban
    assert handoff.refine(mac, {"max_touch": 0})["os"] == "macOS"
    win = handoff.describe_ua(WIN_CHROME)
    assert handoff.refine(win, {"platform_version": "Windows;15.0.0"})["label"] == "Windows 11 · Chrome 131"
    assert handoff.refine(win, {"platform_version": "Windows;10.0.0"})["label"] == "Windows 10 · Chrome 131"
    # utánzat: Windows-azonosító, de a kliens-tipp a valódi gép (Linux) — nem dönt
    assert handoff.refine(win, {"platform_version": "Linux;6.8.0"})["label"] == "Windows 10/11 · Chrome 131"
    assert handoff.refine(win, {"platform_version": "15.0.0"})["label"] == "Windows 10/11 · Chrome 131"


def test_caps_pdf_inline_only_on_desktop():
    desk, phone = handoff.describe_ua(WIN_CHROME), handoff.describe_ua(IPHONE)
    assert handoff.caps_for(desk, None) == set()                            # nincs felmérés (JS) → üres
    c = handoff.caps_for(desk, handoff.clean_probe(DESKTOP_PROBE))
    assert {"js", "pdf_inline", "live_ws", "video_h264"} <= c
    assert "pdf_inline" not in handoff.caps_for(phone, handoff.clean_probe(PHONE_PROBE))


def test_clean_probe_keeps_only_known_bounded_fields():
    p = handoff.clean_probe({**DESKTOP_PROBE, "evil": "x" * 10000, "platform": "W" * 500, "screen": [1e12, -5],
                             "video": {f"k{i}": "probably" for i in range(50)}})
    assert "evil" not in p
    assert len(p["platform"]) == 80
    assert p["screen"] == [100000, 0]
    assert len(p["video"]) == 8
    assert handoff.clean_probe("nem dict") == {}


def test_ten_bad_codes_block_the_ip():
    handoff._bad.clear()
    try:
        for _ in range(handoff.BAD_LIMIT - 1):
            handoff.note_bad("1.2.3.4")
        assert not handoff.blocked("1.2.3.4")
        handoff.note_bad("1.2.3.4")
        assert handoff.blocked("1.2.3.4")
        assert not handoff.blocked("5.6.7.8")
    finally:
        handoff._bad.clear()


def test_qr_is_svg():
    svg = handoff.qr_svg("https://example.com/h/ACD479")
    assert svg.lstrip().startswith("<svg") and "</svg>" in svg


# ---------- Postgresszel: a teljes kör ----------

@pytest.fixture()
def on(db_client, monkeypatch):
    monkeypatch.setenv("HANDOFF_ENABLED", "1")
    handoff._bad.clear()
    db_client.cookies.clear()
    yield db_client
    handoff._bad.clear()
    db_client.cookies.clear()


def _upload(c, name: str, data: bytes) -> str:
    r = c.post("/api/upload", files={"file": (name, data, "application/octet-stream")})
    assert r.status_code == 200, r.text
    return r.json()["file_id"]


def _pdf(pages: int = 3) -> bytes:
    import fitz
    doc = fitz.open()
    for i in range(pages):
        p = doc.new_page(width=595, height=842)
        p.insert_text((72, 120), f"Kézfogás — {i + 1}. oldal", fontsize=28)
    return doc.tobytes()


def _create(c, fid: str) -> dict:
    r = c.post("/api/handoff", json={"file_id": fid})
    assert r.status_code == 200, r.text
    return r.json()


def _log(c, code: str) -> list[dict]:
    from app import db
    return c.portal.call(db._rows, "SELECT l.* FROM handoff_log l JOIN handoff_sessions s ON s.id = l.session_id "
                                   "WHERE s.code = %s ORDER BY l.id", (code,))


def _viewer(html_text: str) -> str:
    return re.search(r"[?&](?:amp;)?v=([A-Za-z0-9_-]{8,32})", html_text).group(1)


def test_off_by_default(db_client, monkeypatch):
    monkeypatch.delenv("HANDOFF_ENABLED", raising=False)
    assert db_client.get("/h/ACD479").status_code == 404
    assert db_client.post("/api/handoff", json={"file_id": "0" * 32 + ".pdf"}).status_code == 404


def test_pdf_with_javascript_full_round(on):
    c = on
    s = _create(c, _upload(c, "jelentes.pdf", _pdf(3)))
    assert s["state"] == "waiting" and re.fullmatch(r"[A-Z0-9]{6}", s["code"])
    assert s["url"].endswith(f"/h/{s['code']}") and s["expires_in_s"] > 7000
    assert len(_log(c, s["code"])) == 1                                     # (h) a létrehozáskor már van naplósor

    page = c.get(f"/h/{s['code']}", headers={"User-Agent": WIN_CHROME})
    assert page.status_code == 200
    assert "noindex" in page.headers["x-robots-tag"] and page.headers["cache-control"] == "no-store"
    assert "<noscript>" in page.text and f"/h/{s['code']}/p/1.jpg" in page.text   # (b) a képes változat benne van
    v = _viewer(page.text)

    r = c.post(f"/h/{s['code']}/probe?v={v}", json=DESKTOP_PROBE, headers={"User-Agent": WIN_CHROME})
    d = r.json()
    assert r.status_code == 200 and d["rendition"] == "pdf_inline" and d["outcome"] == "ok" and d["pages"] == 3
    pdf = c.get(f"/h/{s['code']}/doc.pdf?v={v}")
    assert pdf.status_code == 200 and pdf.content[:5] == b"%PDF-"
    assert pdf.headers["content-disposition"].startswith("inline")
    img = c.get(f"/h/{s['code']}/p/2.jpg?w=640&v={v}")
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    from PIL import Image
    import io
    assert Image.open(io.BytesIO(img.content)).width == 640
    assert c.post(f"/h/{s['code']}/event?v={v}", json={"kind": "first_image", "t_ms": 420}).status_code == 200

    row = _log(c, s["code"])[0]
    assert row["viewer"] == v and row["rendition"] == "pdf_inline" and row["outcome"] == "ok"
    assert row["t_first_image_ms"] == 420 and row["t_first_image_srv_ms"] is not None
    assert row["device"]["label"] == "Windows 10/11 · Chrome 131" and "pdf_inline" in row["caps"]
    st = c.get(f"/api/handoff/{s['code']}").json()
    assert st["state"] == "opened" and st["viewers"][0]["device"] == "Windows 10/11 · Chrome 131"
    assert st["prepared"]["pdf"] == "ready" and st["prepared"]["pages_n"] == 3


def test_phone_gets_slides_free_pages_not_an_embedded_pdf(on):
    c = on
    s = _create(c, _upload(c, "level.pdf", _pdf(2)))
    v = _viewer(c.get(f"/h/{s['code']}", headers={"User-Agent": IPHONE}).text)
    d = c.post(f"/h/{s['code']}/probe?v={v}", json=PHONE_PROBE, headers={"User-Agent": IPHONE}).json()
    assert d["rendition"] == "pages" and d["outcome"] == "ladder_down"
    assert any(o["rendition"] == "original" for o in d["others"])


def test_without_javascript_pictures_are_served_and_logged(on):
    """(b) JS nélkül (?simple=1, ill. a <noscript>): lapképek egymás alatt, szkript nélkül; a szerver méri az első képig."""
    c = on
    s = _create(c, _upload(c, "eloadas.pdf", _pdf(4)))
    page = c.get(f"/h/{s['code']}?simple=1", headers={"User-Agent": "Mozilla/4.0 (compatible; MSIE 8.0; Windows NT 6.1)"})
    assert page.status_code == 200 and "<script" not in page.text
    assert page.text.count('<img src="/h/') == 4
    v = _viewer(page.text)
    assert c.get(f"/h/{s['code']}/p/1.jpg?w=1280&v={v}").status_code == 200
    row = _log(c, s["code"])[0]
    assert row["probe"] is None and row["rendition"] == "pages" and row["outcome"] == "ladder_down"
    assert row["t_first_image_srv_ms"] is not None
    assert row["device"]["label"] == "Windows 7 · Internet Explorer 8"


def test_ten_wrong_codes_then_even_the_right_one_is_refused(on):
    """(d) Tíz rossz kód után korlátozás — a jó kód sem nyílik (különben tovább lehetne próbálgatni)."""
    c = on
    s = _create(c, _upload(c, "x.pdf", _pdf(1)))
    wrong = [code for code in (handoff.new_code() for _ in range(40)) if code != s["code"]][:handoff.BAD_LIMIT]
    for code in wrong:
        assert c.get(f"/h/{code}").status_code == 404
    r = c.get(f"/h/{s['code']}")
    assert r.status_code == 429 and "Too many wrong codes" in r.text
    assert c.get(f"/h/{s['code']}/p/1.jpg").status_code == 429
    handoff._bad.clear()
    assert c.get(f"/h/{s['code']}").status_code == 200


def test_code_form_and_lowercase_redirect(on):
    c = on
    s = _create(c, _upload(c, "y.pdf", _pdf(1)))
    r = c.get(f"/h/?c={s['code'][:3].lower()}-{s['code'][3:].lower()}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/h/{s['code']}"
    r = c.get(f"/h/{s['code'].lower()}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == f"/h/{s['code']}"
    form = c.get("/h")
    assert form.status_code == 200 and 'name="c"' in form.text and "noindex" in form.headers["x-robots-tag"]


def test_unknown_format_offers_the_original_and_logs_a_missing_edge(on):
    """(g) Ismeretlen formátum: az eredeti letöltése + „hiányzó él” a naplóban — JS-sel és nélküle is."""
    c = on
    s = _create(c, _upload(c, "meres.qqq", b"\x00\x01ismeretlen adat"))
    page = c.get(f"/h/{s['code']}?simple=1")
    assert "Download meres.qqq" in page.text
    v = _viewer(page.text)
    assert _log(c, s["code"])[0]["outcome"] == "missing_edge"
    d = c.post(f"/h/{s['code']}/probe?v={v}", json=DESKTOP_PROBE).json()
    assert d["rendition"] == "original" and d["outcome"] == "missing_edge"
    org = c.get(f"/h/{s['code']}/original?v={v}")
    assert org.status_code == 200 and org.content == b"\x00\x01ismeretlen adat"
    assert "attachment" in org.headers["content-disposition"] and "meres.qqq" in org.headers["content-disposition"]
    row = _log(c, s["code"])[0]
    assert row["outcome"] == "missing_edge" and row["file_id"] == s["file_id"] and row["probe"]["pdf_viewer"] is True


def test_every_session_has_a_log_row(on):
    """(h) Minden munkamenethez van naplósor — akkor is, ha senki sem nyitotta meg."""
    from app import db
    c = on
    codes = [_create(c, _upload(c, f"n{i}.pdf", _pdf(1)))["code"] for i in range(3)]
    rows = c.portal.call(db._rows, "SELECT s.code, count(l.id) AS n FROM handoff_sessions s LEFT JOIN handoff_log l "
                                   "ON l.session_id = s.id WHERE s.code = ANY(%s) GROUP BY s.code", (codes,))
    assert {r["code"]: r["n"] for r in rows} == {code: 1 for code in codes}
    assert all(_log(c, code)[0]["outcome"] == "waiting" for code in codes)


def test_a_second_screen_gets_its_own_log_row(on):
    c = on
    s = _create(c, _upload(c, "ketto.pdf", _pdf(1)))
    c.get(f"/h/{s['code']}", headers={"User-Agent": WIN_CHROME})
    c.get(f"/h/{s['code']}", headers={"User-Agent": IPHONE})
    rows = _log(c, s["code"])
    assert len(rows) == 2 and {r["device"]["os"] for r in rows} == {"Windows", "iOS"}


def test_reloading_cannot_grow_the_log_forever(on, monkeypatch):
    c = on
    monkeypatch.setattr(handoff, "MAX_VIEWERS", 3)
    s = _create(c, _upload(c, "sok.pdf", _pdf(1)))
    for _ in range(6):
        assert c.get(f"/h/{s['code']}").status_code == 200          # kiszolgálva marad
    assert len(_log(c, s["code"])) == 3


def test_the_other_side_reaches_only_this_file(on):
    c = on
    x = _upload(c, "megmutatott.pdf", _pdf(1))
    y = _upload(c, "titkos.txt", b"sonka")
    s = _create(c, x)
    assert c.get(f"/h/{s['code']}/original?file_id={y}").content[:5] == b"%PDF-"   # a kérés nem választhat fájlt
    assert c.get(f"/h/{s['code']}/p/1.jpg/../../../files/{y}").status_code in (403, 404, 422)
    assert c.get(f"/files/{y}").status_code in (403, 422)                        # aláírás nélkül semmi


def test_ended_and_expired_codes_show_nothing(on):
    from app import db
    c = on
    s = _create(c, _upload(c, "vege.pdf", _pdf(1)))
    assert c.delete(f"/api/handoff/{s['code']}").status_code == 200
    assert c.get(f"/h/{s['code']}").status_code == 410
    assert c.get(f"/h/{s['code']}/p/1.jpg").status_code == 410
    s2 = _create(c, _upload(c, "lejart.pdf", _pdf(1)))
    c.portal.call(db._rows, "UPDATE handoff_sessions SET expires_at = now() - interval '1 minute' WHERE code = %s",
                  (s2["code"],))
    assert c.get(f"/h/{s2['code']}").status_code == 410


def test_image_source_becomes_a_web_picture(on, samples):
    c = on
    png = samples.png(alpha=True).read_bytes()
    s = _create(c, _upload(c, "logo.png", png))
    v = _viewer(c.get(f"/h/{s['code']}").text)
    d = c.post(f"/h/{s['code']}/probe?v={v}", json=PHONE_PROBE).json()
    assert d["rendition"] == "image" and d["outcome"] == "ok"
    r = c.get(f"/h/{s['code']}/image?v={v}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"      # átlátszó → PNG marad


def test_guest_cannot_create(on):
    from app.auth import COOKIE, new_session
    from app import tenancy
    c = on
    g = tenancy.new_guest_id()
    r = c.post("/api/handoff", json={"file_id": "0" * 32 + ".pdf"}, headers={"Cookie": f"{COOKIE}={new_session(g)}"})
    assert r.status_code == 401


def test_mcp_files_handoff_action(on):
    c = on
    fid = _upload(c, "mcp.pdf", _pdf(1))
    hdr = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    c.post("/mcp/", headers=hdr, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})

    def call(args):
        r = c.post("/mcp/", headers=hdr, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                               "params": {"name": "files", "arguments": args}})
        res = r.json()["result"]
        return res.get("isError"), json.loads(res["content"][0]["text"])
    err, d = call({"action": "handoff", "file_id": fid})
    assert not err and d["code"] and d["url"].endswith(d["code"]) and d["code_pretty"] in d["note"]
    err, st = call({"action": "handoff", "query": d["code_pretty"]})
    assert not err and st["state"] == "waiting" and st["viewers"] == []
