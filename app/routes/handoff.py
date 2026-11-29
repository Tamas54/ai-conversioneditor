"""Kézfogás — HTTP (a logika: app/handoff.py).

    feladó (belépve; HANDOFF_ENABLED)
      GET    /show[?file_id=]        telefonos lap: fájl feltöltése vagy a megadott fájl → kód, cím, QR, ki nyitotta meg
      POST   /api/handoff            {file_id, minutes?} → kód, cím, QR, lejárat (az előrenderelés azonnal indul)
      GET    /api/handoff/{code}     állapot: ki nyitotta meg (rendszer · böngésző), mit kapott, idő az első képig
      DELETE /api/handoff/{code}     vége (a megjelenítések törlődnek, a napló marad)
    túloldal (nyilvános, nem indexelhető; a kód a kulcs — rossz kódból IP-nként 10 / 15 perc, utána semmi sem nyílik)
      GET  /h, /h/                   kód beírása (?c=… → a munkamenetre)
      GET  /h/{code}                 a fogadóoldal (?simple=1: a képes változat, JS nélkül)
      POST /h/{code}/probe           a felmérés → a létra foka
      POST /h/{code}/event           első kép, hiba, kézi váltás
      GET  /h/{code}/p/{n}.jpg?w=    lapkép (640 / 1280 / 1920 px)
      GET  /h/{code}/doc.pdf         PDF ·  GET /h/{code}/image  kép  ·  GET /h/{code}/original  az eredeti (helyadat nélkül)
      GET  /h/{code}/qr.svg          QR a címre

A túloldal a munkamenet fájljának megjelenítésein kívül semmit nem ér el: nincs süti, nincs munkaterület, a
fájlútvonalat a munkamenet adja (app/handoff.source), nem a kérés.
"""
from __future__ import annotations

import html
import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from app import handoff, sharing, tenancy
from app.config import settings

router = APIRouter()
log = logging.getLogger("aice.handoff.web")

_TPL = Path(__file__).resolve().parent.parent / "templates"
_NOINDEX = {"X-Robots-Tag": "noindex, nofollow, noarchive", "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff"}
_NOSTORE = {**_NOINDEX, "Cache-Control": "no-store"}
_PRIVATE = {**_NOINDEX, "Cache-Control": "private, max-age=3600"}
_PAGE_HDR = {**_NOSTORE, "X-Frame-Options": "SAMEORIGIN",
             "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                        "script-src 'self' 'unsafe-inline'; frame-src 'self'; object-src 'none'; "
                                        "base-uri 'none'; form-action 'self'; frame-ancestors 'self'"}


def _ip(request: Request) -> str:
    return request.client.host if request.client else "?"


# ---------- a túloldal: kód beírása, hibalapok ----------

_ENTRY = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex, nofollow">
<meta name="referrer" content="no-referrer"><title>__TITLE__</title>
<style>
html, body { margin: 0; height: 100%; background: #FBFBF8; color: #15191B;
  font-family: -apple-system, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }
main { max-width: 440px; margin: 0 auto; padding: 12vh 20px 40px; text-align: center; }
h1 { font-size: 26px; margin: 0 0 8px; } p { color: #5C6870; line-height: 1.5; }
.err { color: #C2362B; font-weight: 600; }
input { font: 600 34px/1.2 ui-monospace, Menlo, Consolas, monospace; letter-spacing: .18em; text-align: center;
  text-transform: uppercase; width: 100%; box-sizing: border-box; padding: 14px 10px; margin: 18px 0 14px;
  border: 2px solid #DCE0DA; border-radius: 10px; background: #fff; color: #15191B; }
input:focus { outline: 0; border-color: #1E4436; }
button { font: 600 17px/1 inherit; font-family: inherit; width: 100%; padding: 15px; border: 0; border-radius: 10px;
  background: #FF5A36; color: #fff; cursor: pointer; }
@media (prefers-color-scheme: dark) {
  html, body { background: #191D1E; color: #ECEFEC; } p { color: #9AA6AC; }
  input { background: #22282A; color: #ECEFEC; border-color: #2E3436; } input:focus { border-color: #8DB5A2; }
}
</style></head><body><main>
<h1>__TITLE__</h1>__MSG__
__FORM__
</main></body></html>"""

_FORM = ('<form method="get" action="/h/"><input name="c" value="__CODE__" maxlength="9" autocomplete="off" '
         'autocapitalize="characters" spellcheck="false" placeholder="HTK 739" aria-label="Code" autofocus>'
         '<button type="submit">Show</button></form>')


def _entry(title: str, msg: str = "", *, status: int = 200, code: str = "", form: bool = True,
           error: bool = False) -> HTMLResponse:
    m = f'<p class="{"err" if error else ""}">{html.escape(msg)}</p>' if msg else ""
    f = _FORM.replace("__CODE__", html.escape(code)) if form else ""
    body = _ENTRY.replace("__TITLE__", html.escape(title)).replace("__MSG__", m).replace("__FORM__", f)
    return HTMLResponse(body, status_code=status, headers=_PAGE_HDR)


class _Stop(Exception):
    def __init__(self, resp: Response):
        self.resp = resp


async def _session(request: Request, code: str, *, page: bool = False) -> dict[str, Any]:
    """A kód → élő munkamenet, vagy _Stop a kész válasszal. Minden /h/<kód> kérés itt megy át (a kiszolgált lapkép és
    PDF is): a rossz kód számít, és korlátozás alatt a jó kód sem nyílik."""
    def stop(status: int, msg: str, **kw) -> _Stop:
        if page:
            return _Stop(_entry(kw.pop("title", "Show a file"), msg, status=status, error=True, **kw))
        return _Stop(JSONResponse({"detail": msg}, status_code=status, headers=_NOSTORE))
    if not handoff.enabled():
        raise stop(404, "Showing files with a code isn't switched on on this server.", form=False)
    ip = _ip(request)
    if handoff.blocked(ip):
        raise stop(429, "Too many wrong codes from this network. Wait 15 minutes, then try again.", form=False)
    c = handoff.normalize_code(code)
    s = await handoff.by_code(c) if c else None
    if s is None:
        handoff.note_bad(ip)
        raise stop(404, "That code isn't right. Check it and type it again.", code=code[:9])
    if not handoff.live(s):
        raise stop(410, "This code has ended. Ask for a new one.", form=True)
    return s


@router.get("/h", include_in_schema=False)
@router.get("/h/", include_in_schema=False)
async def entry(request: Request, c: Optional[str] = None):
    if not handoff.enabled():
        return _entry("Show a file", "Showing files with a code isn't switched on on this server.", status=404, form=False)
    if c is None:
        return _entry("Show a file", "Type the code you see on the other screen.")
    try:
        s = await _session(request, c, page=True)
    except _Stop as e:
        return e.resp
    return RedirectResponse(f"/h/{s['code']}", status_code=303, headers=_NOSTORE)


# ---------- a fogadóoldal ----------

_LAZY = ' loading="lazy"'


def _title(label: str) -> str:
    """A sávba és a lapcímbe: a fájlnév olvashatóan (kiterjesztés és aláhúzás nélkül)."""
    from app.catalog import formats
    stem, _, ext = label.rpartition(".")
    name = stem if stem and (formats.get(ext.lower()) or ext.lower() in handoff.table()["kinds"]) else label
    return re.sub(r"\s+", " ", name.replace("_", " ")).strip()


def _q(viewer: str) -> str:
    return f"v={viewer}"


def _srcset(base: str, n: int, viewer: str) -> str:
    return ", ".join(f"{base}/p/{n}.jpg?w={w}&amp;{_q(viewer)} {w}w" for w in handoff.WIDTHS)


def _simple_main(s: dict[str, Any], viewer: str, rendition: str) -> str:
    """A képes változat (JavaScript nélkül): lapképek egymás alatt, egy kép, vagy az eredeti letöltése."""
    base, label = f"/h/{s['code']}", html.escape(s.get("label") or "")
    st = handoff.prep_state(s["id"])
    if rendition == "pages":
        n = int(st.get("pages_n") or 0)
        asp = float(st.get("aspect") or 0) or None
        size = f' width="1280" height="{round(1280 / asp)}"' if asp else ""
        imgs = "".join(
            f'<img src="{base}/p/{i}.jpg?w=1280&amp;{_q(viewer)}" srcset="{_srcset(base, i, viewer)}" sizes="100vw"'
            f'{size}{"" if i <= 2 else _LAZY} alt="Page {i} of {n}">' for i in range(1, n + 1))
        return f'<div class="pages{" portrait" if asp and asp < 1 else ""}">{imgs}</div>'
    if rendition == "image":
        return f'<div class="solo"><img src="{base}/image?{_q(viewer)}" alt="{label}"></div>'
    if rendition == "pdf_link":
        return (f'<div id="stage"><p id="msg">Open it in this browser\'s own PDF viewer.<small>{label}</small>'
                f'<a class="btn" href="{base}/doc.pdf?{_q(viewer)}">Open the PDF</a></p></div>')
    return (f'<div id="stage"><p id="msg">This kind of file can\'t be shown in a browser yet.<small>Download it to open '
            f'it on this computer.</small><a class="btn" href="{base}/original?{_q(viewer)}">Download {label}</a></p></div>')


def _simple_ways(s: dict[str, Any], viewer: str) -> str:
    base = f"/h/{s['code']}"
    st = handoff.prep_state(s["id"])
    pdf = f'<a href="{base}/doc.pdf?{_q(viewer)}">PDF</a>' if st.get("pdf") == "ready" else ""
    return f'{pdf}<a href="{base}/original?{_q(viewer)}">Download</a>'


@router.get("/h/{code}", include_in_schema=False)
async def receive(request: Request, code: str, simple: int = 0, v: Optional[str] = None):
    try:
        s = await _session(request, code, page=True)
    except _Stop as e:
        return e.resp
    if code != s["code"]:                       # kisbetű, kötőjel, szóköz → a kanonikus cím
        q = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"/h/{s['code']}{q}", status_code=303, headers=_NOSTORE)
    ua = request.headers.get("user-agent")
    viewer = v if simple and v and await handoff.log_row(s, v) else (await handoff.open_view(s, ua))["viewer"]
    rendition, _rung, _have = await handoff.decide(s, set())     # a JS nélküli fok (a képes változat)
    if simple and v == viewer:                  # a szkript ide váltott (nem ment): a napló a valódi fokot mutassa
        await handoff.on_event(s, viewer, {"kind": "switch", "rendition": rendition})
    tpl = (_TPL / "handoff_receive.html").read_text(encoding="utf-8")
    simple_html = _simple_main(s, viewer, rendition)
    if simple:
        main, script = simple_html, ""
    else:
        base = f"/h/{s['code']}"
        main = (f'<div id="stage"><p id="msg">Opening…<small><a href="{base}?simple=1&amp;{_q(viewer)}">Not opening? '
                f'Show the simple version</a></small></p></div><div id="count" class="hide"></div>'
                f'<noscript><style>#stage{{display:none}}</style>{simple_html}</noscript>')
        cfg = json.dumps({"base": base, "viewer": viewer, "label": s.get("label") or ""}).replace("</", "<\\/")
        js = (_TPL / "handoff_receive.js").read_text(encoding="utf-8").replace("__CONFIG__", cfg)
        script = f"<script>{js}</script>"
    title = _title(s.get("label") or "")
    page = (tpl.replace("__TITLE__", html.escape(title or "Shared file"))
               .replace("__LABEL__", html.escape(title))
               .replace("__WAYS__", _simple_ways(s, viewer))
               .replace("__MAIN__", main).replace("__SCRIPT__", script))
    return HTMLResponse(page, headers=_PAGE_HDR)


async def _json_body(request: Request, limit: int = 16384) -> Any:
    raw = await request.body()
    if len(raw) > limit:
        raise HTTPException(413, "Too large.")
    try:
        return json.loads(raw or b"{}")
    except ValueError:
        return {}


@router.post("/h/{code}/probe", include_in_schema=False)
async def probe(request: Request, code: str, v: Optional[str] = None):
    try:
        s = await _session(request, code)
    except _Stop as e:
        return e.resp
    d = await handoff.on_probe(s, v, await _json_body(request), request.headers.get("user-agent"))
    return JSONResponse(d, headers=_NOSTORE)


@router.post("/h/{code}/event", include_in_schema=False)
async def event(request: Request, code: str, v: Optional[str] = None):
    try:
        s = await _session(request, code)
    except _Stop as e:
        return e.resp
    await handoff.on_event(s, v, await _json_body(request, 4096))
    return JSONResponse({"ok": True}, headers=_NOSTORE)


@router.get("/h/{code}/p/{n:int}.jpg", include_in_schema=False)
async def page_image(request: Request, code: str, n: int, w: int = 1280, v: Optional[str] = None):
    try:
        s = await _session(request, code)
    except _Stop as e:
        return e.resp
    try:
        p = await handoff.page_jpeg(s, n, w)
    except FileNotFoundError as e:
        return JSONResponse({"detail": str(e)}, status_code=404, headers=_NOSTORE)
    if n == 1:
        await handoff.note_served(s, v)
    return FileResponse(p, media_type="image/jpeg", headers=_PRIVATE)


@router.get("/h/{code}/doc.pdf", include_in_schema=False)
async def doc_pdf(request: Request, code: str, v: Optional[str] = None):
    try:
        s = await _session(request, code)
    except _Stop as e:
        return e.resp
    if not await handoff.ensure(s, "pdf"):
        return JSONResponse({"detail": "The PDF couldn't be made — download the file instead."}, status_code=404,
                            headers=_NOSTORE)
    await handoff.note_served(s, v)
    name = f"{Path(s.get('label') or 'document').stem}.pdf"
    return FileResponse(handoff.session_dir(s["id"]) / "doc.pdf", media_type="application/pdf", filename=name,
                        content_disposition_type="inline", headers=_PRIVATE)


@router.get("/h/{code}/image", include_in_schema=False)
async def image(request: Request, code: str, v: Optional[str] = None):
    try:
        s = await _session(request, code)
    except _Stop as e:
        return e.resp
    if not await handoff.ensure(s, "image"):
        return JSONResponse({"detail": "The picture couldn't be made — download the file instead."}, status_code=404,
                            headers=_NOSTORE)
    await handoff.note_served(s, v)
    name = handoff.prep_state(s["id"]).get("image_name") or "image.jpg"
    media = {"png": "image/png", "gif": "image/gif"}.get(name.rsplit(".", 1)[-1], "image/jpeg")
    return FileResponse(handoff.session_dir(s["id"]) / name, media_type=media, headers=_PRIVATE)


@router.get("/h/{code}/original", include_in_schema=False)
async def original(request: Request, code: str, v: Optional[str] = None):
    try:
        s = await _session(request, code)
    except _Stop as e:
        return e.resp
    from app.routes.files import download_meta
    from app.storage import privacy
    try:
        src = handoff.source(s)
    except FileNotFoundError as e:
        return JSONResponse({"detail": str(e)}, status_code=404, headers=_NOSTORE)
    tok = tenancy.set_user(s["workspace_id"])
    try:
        p = await privacy.export_path(src)          # helyadat (GPS) nélkül, mint minden letöltés
    except privacy.LocationNotRemoved as e:
        return JSONResponse({"detail": str(e)}, status_code=422, headers=_NOSTORE)
    finally:
        tenancy.reset(tok)
    await handoff.note_served(s, v)
    name, media = download_meta(s["file_id"], s.get("label") or s["file_id"])
    return FileResponse(p, filename=name, media_type=media, headers=_NOSTORE)


@router.get("/h/{code}/qr.svg", include_in_schema=False)
async def qr(request: Request, code: str):
    try:
        s = await _session(request, code)
    except _Stop as e:
        return e.resp
    return Response(handoff.qr_svg(f"{handoff.base_url()}/{s['code']}"), media_type="image/svg+xml", headers=_PRIVATE)


# ---------- a feladó ----------

def _sender_on() -> None:
    if not handoff.enabled():
        raise HTTPException(404, "Showing files with a code isn't switched on on this server.")
    if tenancy.is_guest():
        raise HTTPException(401, "Showing a file on another screen needs an account — create a free one.")


@router.post("/api/handoff")
async def api_create(body: dict[str, Any]) -> dict[str, Any]:
    _sender_on()
    fid = str(body.get("file_id") or "")
    if not sharing.FID_RE.match(fid):
        raise HTTPException(400, "Choose a file (file_id).")
    try:
        return await handoff.create(fid, minutes=body.get("minutes"), via="web")
    except FileNotFoundError:
        raise HTTPException(404, "File not found.") from None


@router.get("/api/handoff/{code}")
async def api_status(code: str) -> dict[str, Any]:
    _sender_on()
    try:
        return await handoff.status(code, tenancy.current_user_id())
    except LookupError as e:
        raise HTTPException(404, str(e)) from None


@router.delete("/api/handoff/{code}")
async def api_end(code: str) -> dict[str, Any]:
    _sender_on()
    try:
        return await handoff.end(code, tenancy.current_user_id())
    except LookupError as e:
        raise HTTPException(404, str(e)) from None


@router.get("/show", include_in_schema=False)
async def show_page(file_id: Optional[str] = None):
    """A feladó lapja (telefonra): fájl be → kód, cím, QR, és hogy ki nyitotta meg."""
    _sender_on()
    from app.routes.product import static_v
    fid = file_id if file_id and sharing.FID_RE.match(file_id) else None
    page = ((_TPL / "handoff_send.html").read_text(encoding="utf-8")
            .replace("__CSS__", static_v("product.css"))
            .replace("__PRODUCT__", html.escape(settings.PRODUCT_NAME))
            .replace("__FILE_ID__", json.dumps(fid)))
    return HTMLResponse(page, headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"})
