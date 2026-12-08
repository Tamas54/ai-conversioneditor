"""
MCP-over-HTTP endpoint.

Uses the official `mcp` Python SDK in Streamable-HTTP mode. Tools are
registered as async functions; the SDK handles JSON-RPC framing.

Auth:
    If MCP_AUTH_TOKEN is set, clients must send `Authorization: Bearer <token>`.
"""
from __future__ import annotations

import base64
import logging
from pathlib import Path
from pydantic import BaseModel
from typing import Any, Optional, Union

from fastapi import FastAPI, HTTPException, Request
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from app.config import settings
from app.storage import (
    input_path, new_file_id, save_bytes, public_url, write_meta,
)
from app.tools import (
    convert as t_convert,
    delete_pages as t_delete_pages,
    delete_section as t_delete_section,
    edit_with_instruction as t_edit_ai,
    extract as t_extract,
    find_replace as t_find_replace,
    insert_after as t_insert_after,
    merge as t_merge,
    replace_heading as t_replace_heading,
    insert_image as t_insert_image,
)
from app.tools import vision_ops, chart_image, chart_redraw as chart_redraw_mod

log = logging.getLogger("aice.mcp")

# streamable_http_path="/" — so when this sub-app is mounted at "/mcp"
# in main.py, the effective external URL is just `/mcp` (not `/mcp/mcp`).
# stateless_http=True — no server-side session storage needed; each request
# carries its own context. Required for serverless-style deploys (Railway)
# where memory state can be lost between containers.
# json_response=True — return JSON instead of SSE for simpler clients.
# transport_security: disable DNS-rebinding host validation. Without this,
# FastMCP returns "421 Invalid Host header" for ANY request on a deployed
# domain (Railway, Fly, Render, etc.) that wasn't explicitly whitelisted.
# We're publicly hosted with our own auth (or none, deliberately), so the
# DNS-rebinding protection is irrelevant and only breaks things.
def _icons() -> dict[str, Any]:
    """A kliensek (ChatGPT bővítménylista, Claude connector-lista) a szerver ikonját a serverInfo `icons`-ából veszik —
    enélkül a hoszt faviconját keresik, és a 32 px-es ICO helyett üres „@” jelet mutattak (10-17). Ugyanaz a recept,
    ami az Echolotnál bevált: PNG 512/192 + SVG, belépés nélkül elérhető címen, és website_url."""
    try:
        from mcp.types import Icon
    except Exception:                  # régebbi SDK: ikon nélkül indul
        return {}
    base = settings.PUBLIC_BASE_URL.rstrip("/")
    return {"website_url": f"{base}/app",
            "icons": [Icon(src=f"{base}/icon-512.png", mimeType="image/png", sizes=["512x512"]),
                      Icon(src=f"{base}/icon-192.png", mimeType="image/png", sizes=["192x192"]),
                      Icon(src=f"{base}/static/favicon.svg", mimeType="image/svg+xml", sizes=["any"])]}


mcp = FastMCP(
    "ai-conversioneditor",
    **_icons(),
    instructions=(
        "Make and edit real files (Word, PowerPoint, PDF, images/PSD, designs). This is the person's own Studio "
        "workspace, which they connected: files sent here are stored privately in their account (kept "
        f"{settings.FILE_RETENTION_DAYS} days, links signed), never published or shared, and every edit makes a new "
        "version — the original stays. Every file in a result carries "
        "`edit_url`: give it to the person — it opens that file in the matching built-in editor (Word-like, "
        "PowerPoint-like, Photoshop-like, Illustrator-like) for hand finishing. Chains that work well: write and revise "
        "a document (wordcraft) → slides from it (pptx_build from_document) → a Word handout back (convert pptx→docx); "
        "footnotes are real Word footnotes (wordcraft references.footnote at the caret, or Markdown [^1] / ^[note] "
        "converted md→docx), never \"[1]\" in the text with a list at the end; "
        "a manuscript → a Word-typeset book (design template=book); posters/posts: design(template=\"auto\") → 3 options "
        "to choose from → design(from_design=…, sizes=[…]) for every platform size; an article, document or the person's "
        "text → a short video with titles, pictures and captions on an editable timeline (video). The person's earlier files: files(action=\"list\", "
        "query=\"words from the name\") — search by name, don't page through everything. Start empty with "
        "files(action=\"new\", kind=document|presentation|design|photo|book|pdf|video) and hand the person its edit_url. PICTURES: this server does NOT "
        "generate AI pictures for you — make them with your own image tool and pass the image URL (image_url / "
        "{\"url\": …}) or upload it (upload_from_url / upload_file → file_id; a file on YOUR machine: files(action=\"upload_link\") + curl, no base64); free stock photos: {\"stock\": \"words\"} or "
        "generate_image(stock_search=…) to show the person candidates. "
        "CHECK YOUR WORK: a Word document, deck or PDF → validate_document(file_id): the pages come back as pictures "
        "with a machine-checked list of problems (\"3 errors, 2 warnings\", page, object, a cut-out of each) — fix every "
        "error and validate again before saying it's done; describe_image is not a check. validate_document(content=true) "
        "also reads a Word document for contradictions between places, tone breaks and the same thing named two ways; "
        "facts(action=\"check\") checks its numbers and facts against sources (StatData, MNB, web search) and "
        "facts(action=\"bind\"/\"refresh\") keeps linked numbers up to date. history(action=\"branches\"/\"merge\") "
        "shows a document's branches and merges two of them idea by idea, as tracked changes. "
        "To SEE any other result call files(action=\"preview\", file_id, page) — the picture comes back in the "
        "tool result (pages of a document, slides, a video's frames: page 1–3); every file result also has `preview_url` "
        "(the same PNG as a link, for the person), and results that make or change a file carry `check` = {status: ok | "
        "needs_check | failed, findings, verified} (decks: the same rendered check as validate_document, each problem "
        "with its slide, shape id and a ready fix). Commands that only read (inspect, *.get, *.list) make no new file. A file existing is not the task done: if status is needs_check, look at the preview; "
        "if failed or a finding says something is missing, fix it before telling the person it's done. "
        "files(action=\"compare\", file_id, other_file_id) shows what changed between two versions and what disappeared. "
        "YOUR THINKING, OUR ENGINES: rendering, checks, layouts, transcripts and music cost the person nothing extra here; "
        "but a step where this server runs its OWN AI model (choosing stock photos with a vision model, finding image search "
        "words, writing a video script from an article, describe_image / ocr_image / extract_table_from_image, "
        "edit_with_instruction, facts checks) is a Studio AI step: a monthly allowance, then credits (result field "
        "`studio_ai`: steps, credits_used, balance; without enough credits a paid call fails with insufficient_credits "
        "before anything starts). Do those parts yourself when you can: give scenes their own images or \"image_query\" words, pass a "
        "finished scenes=[…] plan, look at pictures with files(action=\"preview\"), and use the editing commands directly."
    ),
    streamable_http_path="/",
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False,
    ),
)


_EDITABLE = {"docx", "doc", "odt", "rtf", "md", "txt", "html", "htm", "pptx", "deckcraft", "pdf", "xlsx", "csv", "tsv",
             "png", "jpg", "jpeg", "webp", "psd", "tif", "tiff", "svg", "vectorcraft", "ai", "eps", "designcraft", "idml",
             "ecproj", "fcproj", "mp4", "mov", "webm", "m4v"}


def _exists(fid: str) -> bool:
    from app.tools.crafts import existing
    try:
        existing(fid)
        return True
    except (FileNotFoundError, ValueError):
        return False


def _links(res, pages: Optional[dict] = None):
    """Minden fájl-eredmény mellé `edit_url` (a fájl rögtön a megfelelő szerkesztőben nyílik), `preview_url` (PNG,
    amit egy külső AI megnézhet — `pages`: fájlonként melyik oldal/dia érdemes) és `name` (a beszédes fájlnév)."""
    from app.storage import display_label
    from app.tools import previews
    base = settings.PUBLIC_BASE_URL.rstrip("/")

    def walk(o, depth=0):
        if depth > 5:
            return
        if isinstance(o, dict):
            fid = o.get("file_id")
            if isinstance(fid, str) and "." in fid and fid.rsplit(".", 1)[1].lower() in _EDITABLE and "edit_url" not in o:
                o["edit_url"] = f"{base}/app/file/{fid}/edit"
            if isinstance(fid, str) and "preview_url" not in o and previews.can_preview(fid) and _exists(fid):
                o["preview_url"] = previews.preview_url(fid, (pages or {}).get(fid, 1))
                if "name" not in o and "label" not in o:
                    o["name"] = display_label(fid)
            for v in list(o.values()):
                walk(v, depth + 1)
        elif isinstance(o, list):
            for v in o:
                walk(v, depth + 1)
    walk(res)
    # háttérmunka (jobs.start): a leírások „call again with job_id”-t mondanak — a kulcs is legyen ott
    if isinstance(res, dict) and res.get("status") in ("running", "queued", "done", "failed", "cancelled") and "id" in res \
            and "kind" in res and "job_id" not in res:
        res["job_id"] = res["id"]
    return res


def linked(fn):
    """Eszköz-burkoló: az eredményhez hozzáteszi a szerkesztő-linkeket (az aláírás és a leírás marad)."""
    import functools

    @functools.wraps(fn)
    async def w(*a, **k):
        import time
        from app import tenancy
        from app import billing, credits
        tok = tenancy.client_makes_images.set(True)    # MCP-hívás: AI-képet a kliens csinál, nem a szerver
        t0 = time.monotonic()
        try:
            # a kreditút (OMLETT 1.5): a token felhasználója fizet, mint a webes felületen; fedezet nélkül el sem indul
            async with credits.mcp_call(fn.__name__, k) as acct:
                with billing.count_steps() as used:    # a szerver saját modellhívásai (AI-lépés) ebben a hívásban
                    res = await _finalize(fn.__name__, k, await fn(*a, **k))
                acct["steps"] = used[0]
            if isinstance(res, dict) and (used[0] or acct["used"] or acct["held"] or acct["would"]):
                res["studio_ai"] = {"steps": used[0], "credits": used[1], **_credit_report(acct)}
                if used[0]:
                    res["studio_ai"]["note"] = ("Steps run on the Studio's own AI model (monthly allowance, then 1 credit per "
                                                f"{billing.AI_STEPS_PER_CREDIT}). You can do most of them yourself — see the server instructions.")
            st = (res.get("check") or {}).get("status") if isinstance(res, dict) else None
            log.info("mcp %s(%s) ok %.1fs%s", fn.__name__, _arg_brief(k), time.monotonic() - t0, f" check={st}" if st else "")
            return res
        except Exception as e:
            log.warning("mcp %s(%s) FAILED %.1fs: %s", fn.__name__, _arg_brief(k), time.monotonic() - t0, str(e)[:300])
            if isinstance(e, credits.InsufficientCredits):
                raise ValueError(credits.insufficient_message(e)) from None
            raise
        finally:
            tenancy.client_makes_images.reset(tok)
    return w


def _credit_report(acct: dict) -> dict:
    """studio_ai bővítése: a hívásban felhasznált (és lefoglalt) kredit, az egyenleg utána; admin: nem fizet."""
    from app import tenancy
    if acct.get("uid") == tenancy.ADMIN_ID:
        return {"credits_used": 0, "balance": None, "admin": True, **({"would_charge": acct["would"]} if acct["would"] else {})}
    return {"credits_used": acct["used"], **({"credits_held": acct["held"]} if acct["held"] else {}), "balance": acct["balance"]}


# a közvetlen szerkesztők (edits.py) eredménye eddig címke nélkül maradt („3fa8c1e2.docx") — itt kap nevet
_TOOL_WHAT = {"find_replace": "text replaced", "delete_section": "section removed", "insert_after": "text added",
              "replace_heading": "heading renamed", "delete_pages": "pages removed", "merge": "merged",
              "edit_with_instruction": "edited", "insert_image": "picture added", "convert": "converted",
              "chart_redraw": "chart", "generate_chart_image": "chart"}


def _file_dicts(res) -> list[dict]:
    if not isinstance(res, dict):
        return []
    out = [res] if isinstance(res.get("file_id"), str) else []
    out += [f for f in res.get("files") or [] if isinstance(f, dict) and isinstance(f.get("file_id"), str)]
    return out


def _name_unlabeled(tool: str, args: dict, res) -> None:
    what = _TOOL_WHAT.get(tool)
    if not what:
        return
    from app.storage import output_path, read_meta, write_meta
    from app.storage.naming import result_stem
    src = args.get("file_id") or next(iter(args.get("file_ids") or []), None)
    for d in _file_dicts(res):
        fid = d["file_id"]
        meta = read_meta(fid) or {}
        if meta.get("label") or meta.get("original_filename") or not output_path(fid).exists():
            continue
        label = f"{result_stem(src, what, 'file')}.{fid.rsplit('.', 1)[-1]}"
        write_meta(fid, label=label, source_file_id=src if isinstance(src, str) else None, operation=tool)


def _sizes(x, depth: int = 0) -> None:
    """Minden fájl-elem mérete bájtban is (size_bytes), és 10 kB alatt tizedes kB — az 1 kB alatti fájl ne „0” legyen."""
    if depth > 4:
        return
    if isinstance(x, list):
        for y in x:
            _sizes(y, depth + 1)
        return
    if not isinstance(x, dict):
        return
    fid = x.get("file_id")
    if isinstance(fid, str) and ("size_kb" in x or "label" in x or "url" in x):
        from app.storage import input_path, output_path
        try:
            p = output_path(fid) if output_path(fid).exists() else input_path(fid)
            n = p.stat().st_size if p.exists() else None
        except (OSError, ValueError):
            n = None
        if n is not None:
            x["size_bytes"] = n
            if "size_kb" in x:
                x["size_kb"] = round(n / 1024, 1) if n < 10240 else n // 1024
    for k, v in x.items():
        if isinstance(v, (dict, list)) and k not in ("check", "steps", "tasks"):
            _sizes(v, depth + 1)


async def _finalize(tool: str, args: dict, res):
    """Minden MCP-eredmény közös utófeldolgozása: név, méret, ellenőrzés (check), linkek (szerkesztő, előnézet)."""
    if not isinstance(res, dict):
        return res                       # pl. CallToolResult (files preview képpel) — érintetlenül
    try:
        _name_unlabeled(tool, args, res)
    except Exception as e:
        log.info("elnevezés kimaradt (%s): %s", tool, e)
    try:
        _sizes(res)
    except Exception as e:
        log.info("méret kimaradt (%s): %s", tool, e)
    try:                                 # megosztott projekt: ütközés (más közben új változatot mentett) → conflict
        from app import share_versions
        await share_versions.annotate(res)
    except Exception as e:
        log.info("megosztás-jelzés kimaradt (%s): %s", tool, e)
    from app.tools import checks
    check, page = await checks.run(tool, args, res)
    pages = {}
    if check is not None:
        res["check"] = check
        main = checks.main_file(res) or (checks.main_file(res["result"]) if isinstance(res.get("result"), dict) else None)
        if main and page:
            pages[main] = page
    return _links(res, pages)


def _arg_brief(k: dict) -> str:
    """Napló: melyik eszköz, milyen paraméterekkel (rövidítve; tartalom/base64/aláírt link nem kerül a naplóba)."""
    out = []
    for key, v in k.items():
        if v is None or key in ("content_base64",):
            continue
        if isinstance(v, str):
            v = v.split("?", 1)[0] if v.startswith("http") else v
            out.append(f"{key}={v[:60]!r}")
        elif isinstance(v, (int, float, bool)):
            out.append(f"{key}={v}")
        else:
            out.append(f"{key}=<{type(v).__name__}>")
    return ", ".join(out)[:400]


_CHUNK_BUFFERS: dict[str, dict[int, bytes]] = {}
_CHUNKED_MAX = 50 * 1024 * 1024        # a base64-es darabok a memóriában gyűlnek: nagy fájl az appon / linken jön


def _no_ai_pictures(*specs: Any) -> None:
    """MCP-n a szerver nem készít AI-képet: ha egy spec mégis kér ({"generate": …}, images/pictures="ai", ai_prompt),
    MUNKA ELŐTT ugyanaz az egyértelmű hiba jön, nem félúton egy képnél."""
    from app import tenancy

    def asks(x: Any) -> bool:
        if isinstance(x, dict):
            return isinstance(x.get("generate"), str) or any(asks(v) for v in x.values())
        if isinstance(x, (list, tuple)):
            return any(asks(v) for v in x)
        return False
    if any(asks(s_) for s_ in specs):
        raise ValueError(tenancy.CLIENT_IMAGE_MSG)


def _sniff_ext(data: Union[bytes, Path]) -> str:
    """Kiterjesztés a tartalomból (PDF, képek, videó, Office-zip), ha a névből nem derül ki. Fájlútvonalat is kap — a
    nagy letöltés nem kerül a memóriába."""
    if isinstance(data, Path):
        with open(data, "rb") as f:
            head12 = f.read(12)
        if head12.startswith(b"PK"):
            import zipfile
            try:
                names = zipfile.ZipFile(data).namelist()
            except Exception:
                return "zip"
            for pre, e in (("ppt/", "pptx"), ("word/", "docx"), ("xl/", "xlsx")):
                if any(n.startswith(pre) for n in names):
                    return e
            return "zip"
        data = head12
    if data[4:8] == b"ftyp":                       # MP4 / MOV (iPhone: „qt  ”)
        return "mov" if data[8:10] == b"qt" else "mp4"
    head = data[:8]
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"\x89PNG"):
        return "png"
    if head.startswith(b"\xff\xd8"):
        return "jpg"
    if head.startswith(b"8BPS"):
        return "psd"
    if head[:4] in (b"RIFF",) and data[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"PK"):
        import io, zipfile
        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except Exception:
            return "zip"
        for pre, e in (("ppt/", "pptx"), ("word/", "docx"), ("xl/", "xlsx")):
            if any(n.startswith(pre) for n in names):
                return e
        return "zip"
    return "bin"


class ChatFile(BaseModel):
    """Egy a csetbe feltöltött fájl (ChatGPT Apps SDK „openai/fileParams”: {download_url, file_id})."""
    download_url: str
    file_id: Optional[str] = None
    name: Optional[str] = None


@mcp.tool(meta={"openai/fileParams": ["file"]})
@linked
async def upload_from_url(url: Optional[str] = None, filename: Optional[str] = None, file: Optional[ChatFile] = None) -> dict:
    """
    Bring a file in: a file the person attached to the chat (`file` — ChatGPT passes it automatically),
    or any public URL (`url` — the SERVER does the GET, no base64 round-trip: a gist, S3, github raw,
    an article PDF…). Then edit it with the other tools and give the person its edit_url.

    Args:
      file: a chat attachment {download_url, file_id} (ChatGPT fills this in for attached files).
      url: full HTTP/HTTPS URL the server can GET.
      filename: optional override for the human label (e.g. "Q3 deck.pptx"); default: from the file/URL.

    Returns: same shape as upload_file: {file_id, url, size_kb, original_name, edit_url}.
    """
    import httpx
    from app import net
    from app.api_v1 import operations as O
    if file is not None:
        url = file.download_url
        filename = filename or file.name
    if not url:
        raise ValueError("Give url, or attach the file in the chat (file).")
    from app.storage import temp_path
    tmp = temp_path(f"url_{new_file_id('dl').rsplit('.', 1)[0]}")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    try:                                  # a közös kimenő kliens: SSRF-védelem, leíró User-Agent, méretkorlát — lemezre
        try:                              # (egy telefonos videó több száz MB: nem a memóriába)
            name, size, _ = await net.download(url, tmp, O.max_bytes(False), timeout=120)
        except ValueError as e:
            raise ValueError(f"{e} — check the link (or ask the person to upload it in the app).") from None
        if not filename:
            filename = name if name and name != "download" else "downloaded.bin"
        ext = Path(filename).suffix.lstrip(".").lower()
        if not ext or ext == "bin":        # név kiterjesztés nélkül (csetfájl-link): a tartalomból
            ext = _sniff_ext(tmp)
            filename = f"{filename.rsplit('.', 1)[0] if filename.endswith('.bin') else filename}.{ext}"
        fid = O._save_named(tmp, filename)
    finally:
        tmp.unlink(missing_ok=True)
    write_meta(
        fid, original_filename=filename, label=filename,
        operation="upload_from_url", extra={"source_url": "chat attachment" if file is not None else url},   # az aláírt, ideiglenes link nem kell
    )
    return {
        "file_id": fid,
        "url": public_url(fid),
        "size_kb": size // 1024,
        "original_name": filename,
    }


# A ChatGPT fájl-paramétere egyszerű objektum-sémát vár (Apps SDK „openai/fileParams”), nem anyOf/$ref-et.
try:
    _t = mcp._tool_manager.get_tool("upload_from_url")
    _t.parameters["properties"]["file"] = {
        "type": "object", "description": "A file the person attached to the chat (ChatGPT fills this in).",
        "properties": {"download_url": {"type": "string"}, "file_id": {"type": "string"}, "name": {"type": "string"}},
        "required": ["download_url"]}
except Exception as _e:  # a séma-finomítás nem kötelező — az eszköz enélkül is működik
    log.warning("upload_from_url séma nem finomítható: %s", _e)


_LIST_KINDS = {
    "image": {"png", "jpg", "jpeg", "webp", "psd", "tif", "tiff", "gif", "heic", "avif", "bmp"},
    "photo": {"png", "jpg", "jpeg", "webp", "psd", "tif", "tiff", "gif", "heic", "avif", "bmp"},
    "picture": {"png", "jpg", "jpeg", "webp", "psd", "tif", "tiff", "gif", "heic", "avif", "bmp"},
    "document": {"docx", "doc", "odt", "rtf", "md", "txt", "html", "htm", "epub"},
    "presentation": {"pptx", "ppt", "odp", "deckcraft"}, "deck": {"pptx", "ppt", "odp", "deckcraft"},
    "slide": {"pptx", "ppt", "odp", "deckcraft"},
    "pdf": {"pdf"}, "spreadsheet": {"xlsx", "xls", "csv", "tsv", "ods"},
    "design": {"vectorcraft", "designcraft", "svg", "ai", "eps", "idml"},
    "video": {"ecproj", "fcproj", "mp4", "mov", "webm", "m4v", "mkv"},
}


# keresésnél nem számító szavak (angol + magyar névelők, kötőszók, birtokos)
_STOP = {"the", "a", "an", "of", "my", "our", "and", "or", "for", "to", "in", "on", "with", "from", "this", "that", "file",
         "az", "egy", "es", "meg", "is", "fajl", "fajlom", "file-om"}


def _name_words(text: str) -> list[str]:
    """Fájlnév / keresőszó → kisbetűs, ékezet nélküli szavak (_ - . szóköz mind határ)."""
    import re
    import unicodedata
    t = unicodedata.normalize("NFKD", text.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return [w for w in re.split(r"[^0-9a-z]+", t) if w]


def _word_hits(w: str, name_words: list[str]) -> int:
    """Egy keresőszó illik-e a névre: egyezés, vagy közös eleje (ragozás: „fotóját” ~ „foto”, „lapot” ~ „lap”)."""
    for nw in name_words:
        if w == nw:
            return 2
        k = min(len(w), len(nw))
        if k >= 3 and (w.startswith(nw) or nw.startswith(w) or (k >= 5 and w[:5] == nw[:5])):
            return 1
    return 0


@mcp.tool()
@linked
async def files(
    action: str = "list",
    query: Optional[str] = None,
    kind: Optional[str] = None,
    ext: Optional[str] = None,
    limit: int = 20,
    offset: int = 0,
    size: Optional[str] = None,
    orientation: Optional[str] = None,
    background: Optional[str] = None,
    title: Optional[str] = None,
    file_id: Optional[str] = None,
    page: Optional[int] = None,
    other_file_id: Optional[str] = None,
    scene: Optional[str] = None,
    at: Optional[Union[float, list[float]]] = None,
    frames: Optional[int] = None,
    versions: bool = False,
    email: Optional[str] = None,
    role: Optional[str] = None,
) -> dict:
    """The person's files, and empty new ones; see a file; compare two versions; share.

    action="list": their files (uploads and results, newest first) — {file_id, name, ext, size_kb, when, made_from,
      edit_url}, plus total. To FIND a file ("the application form photo", "my contract"), pass query = words from
      its name — the person's own words first, names are often in their language (accents and _/- don't matter;
      best matches first). Narrow with kind = image |
      document | presentation | pdf | spreadsheet | design | video, or ext (e.g. "pptx"). More: offset.
      Versions of the same file come as ONE entry — the newest, with older_versions = how many older ones there are;
      versions=true lists every version.
    action="new": an EMPTY file, ready in the editor — kind = document | presentation | design (social post:
      size square|portrait|story|landscape) | print (size A4|A3|A5|Letter, orientation portrait|landscape) |
      photo (size 1920x1080|1080x1080|1080x1350|3000x2000, background white|transparent) | book (size A5|A4|6x9) |
      pdf (size A4|Letter) | video (size vertical|landscape|square — an empty timeline in the video editor).
      Give the person its edit_url — it opens the blank file in the matching editor.
      title names the file (and the deck's first slide).
    action="preview": SEE a file — returns the picture of page/slide `page` (default 1) of file_id (a video: scene =
      "s3" | its number | "title" | "end" | a layer "L2" — that scene / layer at its end, when the animation has played;
      + frames=6 for a filmstrip of its motion — or scene="all" for every scene and layer on one sheet, or at=seconds, or
      at=[seconds, …] (up to 12 moments on one sheet, each with a faint tenths grid: where the person points or looks →
      a layer's position [x, y, w, h]), so you can
      check your own result (text overflow, a missing object, a wrong crop) before calling it done. A Word document,
      deck or PDF: validate_document checks it for you (pictures + a machine-checked list of problems).
    action="compare": what changed between file_id and other_file_id (default: the file it was made from) —
      changed pages with preview pairs, text added/removed, and things that disappeared (pictures, slides, lines).
    action="share": file_id + email + role (viewer|editor|owner|none) — share a file or video project (none = remove);
      without email: who has access and who changed what. action="share_link" (role) — a link for signed-in people.
      action="choose": after a version conflict, make file_id the current version. list also returns shared_with_me.
    action="upload_link": a ONE-TIME link to send a file from YOUR OWN machine (Claude Code, a terminal, a sandbox
      with network) — no base64: run `curl -sS -T '<local path>' '<url>'`; the reply is JSON {file_id, edit_url, …}.
      title = the file's name with its extension (e.g. "report v5.docx"); file_id = an existing file this upload is a
      NEW VERSION of (edited elsewhere, e.g. in Word) — it then sits in that file's version history, and
      files(action="compare") / history(action="branches") link the two. The link works once, for 30 minutes, into
      this person's workspace — don't show it to anyone else.
    action="handoff": SHOW file_id on another screen (a lecture-room PC, a TV, someone's phone) with nothing installed
      there — returns a short address (url) and a 6-character code (code_pretty) + a QR (qr_url). The other screen opens
      the address and types the code; it gets the version it can show (slides, PDF, pages as pictures, a picture — or
      the original to download). Works for 2 hours. Give the person the url and the code. query=<code> → how it went:
      who opened it (system · browser), what it got, how fast the first picture came.
    """
    if action == "upload_link":
        return await _upload_link(title, file_id)
    if action == "handoff":
        return await _handoff(file_id, query)
    if action in ("list", "find", "search"):
        import datetime
        from app.routes.dashboard import api_files
        d = await api_files()
        items = sorted([*d.get("inputs", []), *d.get("outputs", [])], key=lambda f: f.get("mtime", 0), reverse=True)
        if not versions:          # változatok: csak a legfrissebb (10-13: öt „… diasor (vN)” közül nem látszott, melyik a kész)
            ids = {f["file_id"] for f in items}
            items = [f for f in items if not (f.get("superseded_by") and f["superseded_by"] in ids)]
        if ext:
            items = [f for f in items if f.get("ext") == ext.lower().lstrip(".")]
        kinds = _LIST_KINDS.get((kind or "").lower().rstrip("s")) if kind else None
        if kinds:
            items = [f for f in items if f.get("ext") in kinds]
        if query and query.strip():
            words = [w for w in _name_words(query) if w not in _STOP] or _name_words(query)
            scored = [(sum(_word_hits(w, _name_words(f"{f.get('label') or ''} {f.get('original_filename') or ''}")) for w in words), f)
                      for f in items]
            best = max((sc for sc, _ in scored), default=0)
            # a legjobb találatok (és a majdnem-legjobbak) elöl, azon belül a frissebb
            items = [f for sc, f in sorted(scored, key=lambda t: -t[0]) if sc > 0 and sc >= best * 0.5]
        n, o = max(1, min(100, limit)), max(0, offset)
        page = items[o:o + n]
        hint = ({"hint": "Nothing has those words in its name — names are often in the person's own language (or a "
                         "camera name like IMG_1234): try other words, or list by kind (e.g. kind=\"image\") and look."}
                if query and query.strip() and not items else {})
        from app import sharing
        mine = sharing.mcp_shared_items(d.get("shared") or [], query=query, kind=kinds, ext=ext, versions=versions)
        return {**hint, "total": len(items), "offset": o, "more": o + n < len(items), "files": [{
            "file_id": f["file_id"], "name": f.get("label"), "ext": f.get("ext"), "size_kb": f.get("size_kb"),
            "when": datetime.datetime.fromtimestamp(f.get("mtime", 0), datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "made_from": f.get("source_label"),
            **({"older_versions": f["older_versions"]} if f.get("older_versions") and not versions else {})} for f in page],
            **({"shared_with_me": mine} if mine else {})}
    if action in ("share", "share_link", "choose", "shared"):
        from app import sharing
        return await sharing.mcp_action(action, file_id, email=email, role=role)
    if action == "preview":
        return await _preview_content(file_id, page or 1, scene, at, frames)
    if action == "compare":
        from app.tools import compare as cmp
        if not file_id:
            raise ValueError("compare needs file_id (and other_file_id, or it compares with the file it was made from)")
        other = other_file_id or cmp.latest_source(file_id)
        if not other:
            raise ValueError("Give other_file_id — this file wasn't made from another one.")
        return await cmp.compare(other, file_id) if not other_file_id else await cmp.compare(file_id, other_file_id)
    if action != "new":
        raise ValueError('action: "list", "new", "preview", "compare", "share", "share_link", "choose", "upload_link" or "handoff"')
    k = (kind or "").lower()
    if k in ("document", "doc", "word"):
        from app.routes.make import make_document
        res = await make_document({"mode": "template", "template": "blank"})
    elif k in ("presentation", "deck", "slides", "pptx"):
        from app.routes.make import make_deck
        res = await make_deck({"mode": "blank", "title": title or "Presentation title"})
    else:
        from app.tools import blank
        k = {"design": "social", "social_post": "social", "poster": "print", "canvas": "photo", "movie": "video"}.get(k, k)
        res = await blank.make({"kind": k, "size": size, "orientation": orientation, "background": background})
    if title and isinstance(res, dict) and res.get("file_id"):
        # a megadott cím legyen a fájl neve („Untitled design" helyett) — ChatGPT-teszt 10-12
        from app.storage import write_meta
        from app.storage.naming import safe_title
        t = safe_title(title)
        if t:
            label = f"{t}.{res['file_id'].rsplit('.', 1)[-1]}"
            write_meta(res["file_id"], label=label)
            res["label"] = res["name"] = label
    return res


async def _handoff(file_id: Optional[str], code: Optional[str]) -> dict:
    """files(action="handoff"): Generáladapter „Kézfogás” (app/handoff.py) — rövid kód + cím a fájlra, vagy az állapota."""
    from app import handoff, tenancy
    if not handoff.enabled():
        raise ValueError("Showing files with a code isn't switched on on this server.")
    if code and handoff.normalize_code(code):
        try:
            return await handoff.status(code, tenancy.current_user_id())
        except LookupError as e:
            raise ValueError(str(e)) from None
    if not file_id:
        raise ValueError('handoff needs file_id (the file to show) — or query="<code>" to see how it went.')
    try:
        res = await handoff.create(file_id, via="mcp")
    except FileNotFoundError:
        raise ValueError(f"file_id {file_id} is not one of this person's files — files(action=\"list\") finds it.") from None
    return {**res, "note": f"On the other screen: open {res['url']} — or go to {handoff.base_url()} and type "
                           f"{res['code_pretty']}. Works for {res['expires_in_s'] // 60} minutes."}


async def _upload_link(filename: Optional[str], version_of: Optional[str]) -> dict:
    """files(action="upload_link"): egyszer használatos, aláírt PUT-link a hívó munkaterületére (app/upload_links.py)."""
    import time
    from app import tenancy, upload_links
    from app.api_v1 import operations as O
    from app.storage import display_label
    from app.tools.crafts import existing
    if filename is not None:
        filename = Path(str(filename)).name.strip()
        if not filename or len(filename) > 200:
            raise ValueError("title: the file's name with its extension, e.g. \"report v5.docx\" (up to 200 characters).")
    if version_of:
        sh = tenancy.shared()
        if sh is not None and sh.owner != sh.actor:
            raise ValueError("A new version of a file shared with you goes in through its owner's editor — upload_link "
                             "saves into your own workspace.")
        try:
            existing(version_of)
        except FileNotFoundError:
            raise ValueError(f"file_id {version_of} is not one of this person's files — files(action=\"list\") finds it.") from None
    token, exp = upload_links.make(tenancy.current_user_id(), filename, version_of)
    url = f"{settings.PUBLIC_BASE_URL.rstrip('/')}/upload-link/{token}"
    return {"url": url, "method": "PUT", "expires_in_s": exp - int(time.time()), "max_mb": O.max_bytes(False) // (1024 * 1024),
            "how": f"curl -sS -T '<local path>' '{url}'" + ("" if filename else
                                                            "  — add ?name=<file name with extension> to name the file"),
            "reply": "JSON {file_id, name, size_kb, url, edit_url" + (", version_of}" if version_of else "}"),
            **({"version_of": version_of, "version_of_name": display_label(version_of)} if version_of else {}),
            "note": "Works once, for 30 minutes. Then give the person the edit_url from the reply."}


async def _preview_content(file_id: Optional[str], page: int, scene: Optional[str] = None, at: Any = None,
                           frames: Optional[int] = None):
    """files(action="preview"): a kép MAGA az eszköz-válaszban (a kliens-AI látja), mellette a szöveges adatok.
    Videónál jelenetenként is (scene: s3 | sorszám | title | end | all = kontaktlap) vagy időpontra (at)."""
    import asyncio
    import json
    from mcp.types import CallToolResult, ImageContent, TextContent
    from app.storage import display_label
    from app.tools import previews
    from app.tools.crafts import existing
    if not file_id:
        raise ValueError("preview needs file_id")
    src = existing(file_id)
    if (scene is not None or at is not None) and src.suffix.lower().lstrip(".") in ("ecproj", "mp4", "mov", "m4v", "webm"):
        from app.tools import video as vid_mod
        if isinstance(at, list) and len(at) > 1:     # több pillanat egy képen, tizedes ráccsal (hova mutat / néz)
            jpg, shots = await asyncio.to_thread(vid_mod.frames_grid, file_id, at)
            info = {"file_id": file_id, "name": display_label(file_id), "frames": shots,
                    "note": "One tile per moment (its time at the bottom left). The faint grid marks tenths of the frame — "
                            "x left→right, y top→bottom, 0–1 — read a layer's position [x, y, w, h] straight off it."}
        elif frames and scene and str(scene).lower() not in ("all", "title", "end"):     # a jelenet mozgása: filmszalag
            jpg, info = await asyncio.to_thread(vid_mod.filmstrip, file_id, scene, int(frames))
            info = {"file_id": file_id, "name": display_label(file_id), **info,
                    "note": "The scene from start to end — how the graphic moves, frame by frame."}
        elif str(scene or "").lower() == "all":
            jpg, frames = await asyncio.to_thread(vid_mod.contact_sheet, file_id)
            info = {"file_id": file_id, "name": display_label(file_id), "scenes": frames,
                    "note": "Every scene at its end (animations done), with the title card and the end card."}
        else:
            vid, t, label = vid_mod.frame_time(file_id, scene, at[0] if isinstance(at, list) else at)
            out = previews.temp_path_for(vid, t)
            await asyncio.to_thread(previews.video_frame_at, existing(vid), t, out)
            jpg = await asyncio.to_thread(previews.to_jpeg, out, 1000)
            info = {"file_id": file_id, "name": display_label(file_id), "frame": label, "at": round(t, 2)}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(info, ensure_ascii=False)),
                                       ImageContent(type="image", data=base64.b64encode(jpg).decode(), mimeType="image/jpeg")],
                              structuredContent=info)
    if not previews.can_preview(file_id):
        raise ValueError(f"No preview for .{src.suffix.lstrip('.')} files.")
    n = await previews.page_count(src)
    page = max(1, min(int(page or 1), n or 1))
    jpg = await previews.render_jpeg(src, page, 1000)
    info = {"file_id": file_id, "name": display_label(file_id), "page": page, "pages": n,
            "preview_url": previews.preview_url(file_id, page)}
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(info, ensure_ascii=False)),
                                   ImageContent(type="image", data=base64.b64encode(jpg).decode(), mimeType="image/jpeg")],
                          structuredContent=info)


@mcp.tool()
@linked
async def upload_chunk(
    upload_id: str,
    chunk_index: int,
    total_chunks: int,
    filename: str,
    content_base64: str,
) -> dict:
    """
    Upload a file as multiple base64 chunks across separate tool calls —
    for files of a few MB that sit in YOUR sandbox (up to 50 MB in all).
    If you can run a command with network access (Claude Code, a terminal), don't base64 at all:
    files(action="upload_link") gives a one-time link → `curl -T <path> '<link>'`.
    A video from the person's phone or anything bigger: never base64 it —
    ask them to upload it in the app (Upload: it goes in pieces, shows
    progress and resumes after a dropped connection) or to give a link
    (upload_from_url), then find it with files(action="list", kind="video").

    Workflow:
      1. Pick any upload_id (e.g. 'page28-' + uuid). Use the SAME id for
         every chunk of the same file.
      2. Split the file's bytes into N pieces of ≤200KB each (raw bytes;
         after base64 each piece is ≤270KB — fits in tool input).
      3. For each chunk, base64-encode and call:
           upload_chunk(upload_id, chunk_index=i, total_chunks=N,
                        filename='page28.jpeg', content_base64=...)
      4. The LAST chunk's response contains the final file_id. Earlier
         chunks return {pending: i+1/N, received_bytes: ...}.

    Order does NOT matter — chunks can be sent in any order. The file is
    assembled when all `total_chunks` are present.
    """
    if total_chunks < 1:
        raise ValueError("total_chunks must be >= 1")
    if not (0 <= chunk_index < total_chunks):
        raise ValueError(f"chunk_index out of range: {chunk_index} not in [0,{total_chunks})")
    try:
        data = base64.b64decode(content_base64, validate=True)
    except Exception as e:
        raise ValueError(f"content_base64 is not valid base64: {e}")

    buf = _CHUNK_BUFFERS.setdefault(upload_id, {})
    if sum(len(v) for v in buf.values()) + len(data) > _CHUNKED_MAX:
        _CHUNK_BUFFERS.pop(upload_id, None)
        raise ValueError(f"upload_chunk takes up to {_CHUNKED_MAX // (1024 * 1024)} MB — for a bigger file (a video), ask "
                         "the person to upload it in the app (it goes in pieces and resumes), or give a link to "
                         "upload_from_url; then files(action=\"list\") finds it.")
    buf[chunk_index] = data

    if len(buf) < total_chunks:
        return {
            "pending": True,
            "chunks_received": len(buf),
            "total_chunks": total_chunks,
            "received_bytes": sum(len(v) for v in buf.values()),
        }

    # All chunks present — assemble in index order and finalize
    full = b"".join(buf[i] for i in range(total_chunks))
    _CHUNK_BUFFERS.pop(upload_id, None)

    ext = Path(filename).suffix.lstrip(".") or "bin"
    fid = new_file_id(ext)
    await save_bytes(input_path(fid), full)
    write_meta(
        fid, original_filename=filename, label=filename,
        operation="upload_chunked",
        extra={"upload_id": upload_id, "n_chunks": total_chunks},
    )
    return {
        "file_id": fid,
        "url": public_url(fid),
        "size_kb": len(full) // 1024,
        "original_name": filename,
        "chunks_assembled": total_chunks,
    }


@mcp.tool()
@linked
async def upload_file(filename: str, content_base64: str) -> dict:
    """
    Upload a file to the editor and get back a `file_id`.

    Use this FIRST when you have a local file you want to process — without
    a file_id, no other tool can act on your file. Small files only: a
    video or anything over a few MB comes from the person's app upload
    (find it with files(action="list")) or a link (upload_from_url). The returned file_id is
    then passed to convert, find_replace, edit_with_instruction, etc.

    Args:
      filename: original name (used for the human-readable label, e.g.
                "report.docx", "page28.jpeg"). Extension is preserved as
                the file_id's extension.
      content_base64: the file's bytes encoded as base64 (RFC 4648). For a
                local file in your sandbox: read it as bytes and call
                base64.b64encode(data).decode('ascii').

    Returns:
      {file_id, url, size_kb, original_name}

    Examples:
      • OCR a photo:  upload_file("scan.jpg", b64) → file_id → edit_with_instruction(file_id, "extract text and write to a clean DOCX")
      • Convert PDF: upload_file("report.pdf", b64) → file_id → convert(file_id=..., target_format="docx")
    """
    try:
        data = base64.b64decode(content_base64, validate=True)
    except Exception as e:
        raise ValueError(f"content_base64 is not valid base64: {e}")
    if not data:
        raise ValueError("content_base64 decoded to empty bytes")

    ext = Path(filename).suffix.lstrip(".") or "bin"
    fid = new_file_id(ext)
    await save_bytes(input_path(fid), data)
    write_meta(
        fid,
        original_filename=filename,
        label=filename,
        operation="upload",
    )
    return {
        "file_id": fid,
        "url": public_url(fid),
        "size_kb": len(data) // 1024,
        "original_name": filename,
    }


@mcp.tool()
@linked
async def convert(
    target_format: str,
    file_id: Optional[str] = None,
    source_url: Optional[str] = None,
    source_format: Optional[str] = None,
    use_browser: bool = False,
    options: Optional[dict] = None,
    engine: Optional[str] = None,
) -> dict:
    """
    Convert a file between formats — 264 formats, 8800+ directions: documents (docx, doc, odt, rtf, md, html,
    tex, pages, wpd, hwp, xps, djvu, eml, pdf, pdfa…), spreadsheets, slides (pptx → pdf, images or mp4), e-books
    (epub, mobi, azw3, fb2, cbz…), images (heic, webp, avif, jxl, psd, camera RAW…), vectors (svg, eps, ai, emf,
    cdr), video (mp4, mov, mkv, webm, avi, gif…), audio (mp3, wav, flac, m4a, ogg, opus…), archives (zip, rar,
    7z, tar.gz… 43 kinds), CAD (dwg, dxf → pdf/svg/png) and fonts (ttf, otf, woff, woff2, eot).
    catalog(kind="conversions", source_format=…) lists the targets of a format.

    Pass either `file_id` (already uploaded) or `source_url`, and `target_format`.

    options (validated): page_range "1-3,5"; ocr / ocr_language ("hun+eng"); images: width, height, fit,
    quality 1–100, strip_metadata, dpi, background, grayscale, rotate, flip; video: video_codec (h264, h265,
    vp9, av1…), audio_codec, resolution ("1080p", "1280x720"), aspect ("9:16") + aspect_mode, fps, crf, preset,
    video_bitrate, start/end (trim), subtitles (file_id) + subtitles_mode, volume, remove_audio; audio:
    audio_bitrate, sample_rate, channels, bit_depth; e-books: title, author, cover, output_profile; archives:
    password, level; advanced: allow-listed ffmpeg/ImageMagick flags (["-tune", "film"]). Several output files
    (e.g. one JPG per PDF page) come back as one .zip, or separately with options.output = "files".

    Set `use_browser=True` for HTML→PDF when JS-rendering or modern CSS
    (flexbox/grid/recharts/d3) is needed. Defaults to WeasyPrint (faster,
    print-quality CSS only).

    Set `engine="wordcraft"` for the Rust Word engine: no LibreOffice, a few
    ms per call. Sources docx/doc/odt/rtf/html/md/tex/txt; targets
    docx/pdf/odt/rtf/html/md/tex/txt/png (png = first page). md → docx/odt uses
    it by default (tables keep every column); Markdown with footnotes, pictures,
    math or task lists goes through pandoc instead.
    engine="photocraft": images (psd/png/jpg/webp/tif/exr…, PSD layers kept
    when saving psd). engine="vectorcraft": svg/pdf/ai/eps → pdf/svg/png/eps.
    pptx → docx makes a Word HANDOUT: each slide's picture, title, text,
    tables and speaker notes.
    """
    if file_id and file_id.lower().endswith(".pptx") and target_format.lower().lstrip(".") == "docx":
        from app.tools import deck_handout            # pptx → docx = Word-kiosztmány
        return await deck_handout.build(file_id)
    if _universal(file_id, source_url, source_format, target_format, options, engine, use_browser):
        from app.convert import service
        fid = file_id or await _fetch_source(source_url, source_format)
        return await service.convert_file(fid, target_format, options or {}, _pool_or_none())
    return await t_convert(
        _pool(),
        file_id=file_id,
        source_url=source_url,
        source_format=source_format,
        target_format=target_format,
        use_browser=use_browser,
        options=options,
        engine=engine,
    )


# a régi (LibreOffice/pandoc/WeasyPrint) út formátumai — ami ezen kívül esik, vagy új opciót kér, az univerzális gráfra megy
_LEGACY_FMTS = {"pdf", "docx", "doc", "html", "htm", "md", "odt", "pptx", "ppt", "odp", "xlsx", "xls", "ods", "csv", "rtf", "txt"}
_LEGACY_OPTS = {"page_size", "margin", "pandoc_args"}


def _universal(file_id, source_url, source_format, target_format, options, engine, use_browser) -> bool:
    if engine or use_browser:
        return False
    tgt = target_format.lower().lstrip(".")
    src = (source_format or (file_id or source_url or "").split("?", 1)[0].rsplit(".", 1)[-1]).lower()
    new_opts = bool(options) and not set(options) <= _LEGACY_OPTS
    return new_opts or tgt not in _LEGACY_FMTS or src not in _LEGACY_FMTS


async def _fetch_source(url: Optional[str], fmt: Optional[str]) -> str:
    if not url:
        raise ValueError("Either file_id or source_url is required")
    from app import net
    from app.api_v1 import operations as O
    tmp = O._tmpdir() / "src"
    name, _, _ = await net.download(url, tmp, O.max_bytes(False))
    if fmt and not name.lower().endswith("." + fmt.lower().lstrip(".")):
        name = f"{name}.{fmt.lower().lstrip('.')}"
    return O._save_named(tmp, name)


def _pool_or_none():
    try:
        return _pool()
    except RuntimeError:
        return None


@mcp.tool()
@linked
async def wordcraft(
    file_id: Optional[str] = None,
    commands: Optional[list] = None,
    author: Optional[str] = None,
    save_format: str = "docx",
    template: Optional[str] = None,
    read: Optional[str] = None,
    query: Optional[str] = None,
    offset: int = 0,
    max_chars: int = 20000,
    address: Optional[list] = None,
    base_file_id: Optional[str] = None,
) -> dict:
    """
    Edit a document with the WordCraft Word engine: the same ~460 commands
    that drive Word's ribbon (styles, tables, track changes, comments, TOC,
    footnotes…), run headless. The result is a NEW file_id; the source stays.
    Each command's result is in `steps`. Commands that only read (document.inspect, edit.find, styles.list,
    format.state…) save nothing: the same file_id comes back with `results` and no new version.

    REVIEW COMMENTS (someone commented a .docx in Word, e.g. a boss):
    1. read="comments" → each open comment thread: id, author, comment,
       anchor (the highlighted text), paragraph (number) + paragraph_text,
       replies; plus the pending tracked_changes. query="all" adds resolved.
    2. Agree the fixes with the person, then apply ALL in ONE call:
       address=[{"comment": id,
                 "replace": {"find": exact text from the anchor or its
                             paragraph, "with": new text}  (or a list),
                 OR "paragraph": the full new text of that paragraph,
                 "reply": "Fixed: …" (optional), "resolve": false}],
       author = the person's own name. Fixes become word-level tracked
       changes under that name, the reply is threaded under the comment;
       the reviewer's own tracked changes are left as they are. Result:
       NEW file_id, results per comment (fixed | replied | resolved |
       failed + why — retry failed ones on the NEW file_id), not_addressed
       = open comments you skipped. Then give the person the edit_url (or
       url to download) to send back.
    3. Next round: read="changes", file_id = the version that came back,
       base_file_id = the version that was sent → per paragraph before /
       after / diff, tracked or untracked (edited with tracking off), new
       comments and replies, resolved threads.
    More review moves, as items in the same `address` list (mix freely):
       {"new_comment": "your question", "on": "exact text"} (or
         "paragraph": n, or both) → a new comment of your own, Word-native;
       {"accept": "all" | id | [ids] | {"author": "…", "paragraph": n,
         "type": "ins|del|format|paragraph_mark|row", "not_author": "…"}}
         and the same for "reject" → tracked changes decided selectively
         (read="comments" lists them with id, author, paragraph, type);
       {"comment": id, "edit": "new text"} | {"comment": id, "delete": true}
         (whole thread) | {"comment": id, "reopen": true};
       {"final": true} → a clean copy: all changes accepted (in footnotes,
         headers and footers too), all comments removed, the footnotes of
         deleted text dropped (send it when the review is over).
    Threads, resolved state, durable ids, dates and authors stay Word-native
    (commentsExtended / commentsIds / commentsExtensible / people) — also
    after `commands`, so the reviewer's Word shows exactly what they sent.

    commands: in order, each {"command": id, "params": {...}} or "id={json}".
      [{"command": "review.trackChanges", "params": {"value": true}},
       {"command": "select.text", "params": {"text": "old"}},
       {"command": "text.insert", "params": {"text": "new"}}]
    author: name on tracked changes and comments (e.g. "Claude (copyedit)").
    Files in params: pass "file_id" instead of a path, e.g.
      {"command": "insert.picture", "params": {"file_id": <image>, "width": 430}}.
    Jump to the n-th paragraph (1-based) with edit.goto {"paragraph": n}.
    text.insert: "\\n" is a line break INSIDE the paragraph (Shift+Enter). Several paragraphs at once:
      text.paragraphs {"text": "first\\nsecond"} or {"paragraphs": ["first", "second"]} — each its own paragraph.
    Select by text: select.text {"text": exact words, "occurrence"?: n} (reliable) — also text in a footnote,
      endnote, header or footer (the server turns it into select.range in that note, as the document reads when
      the call starts; for several edits in one note, work from its end). select.range {anchor, focus} takes
      Pos = {"block": n (0-based), "off": n} where off is a UTF-8 BYTE offset — á, é, ő… count 2, a footnote or
      field mark 3 — so prefer select.text.
    Rewrite with one call: review.compare {"text": the whole new text, as read="text" gives it — one line per
      paragraph, a table row's cells separated by tabs} → word-level tracked changes under `author`; footnotes,
      pictures, fields and comments stay where they are; a new line is a new tracked paragraph, a missing one a
      tracked deletion (its footnote goes when the deletion is accepted). Table rows aren't added or removed this
      way (the result says so) — use table.* for that.
    Footnotes are real Word footnotes: put the caret where the mark goes (select.text {"text": the words before
      it} + caret.end), then references.footnote {"text": "the note"}. A long text with many notes: write it as
      Markdown with [^1] marks and "[^1]: the note" lines (or inline ^[the note]) and convert it md→docx — every one
      becomes a footnote. Never "[1]" in the text with a list of notes at the end.
    Reads alone (document.selection, document.text, caret.*, select.*, edit.find…) never save a new version.
    After insert.picture the picture stays SELECTED: run caret.end before
      text.newParagraph, or Enter replaces (deletes) it.
    para.alignCenter/Left/Right TOGGLE like Word's buttons; to set an
      alignment use para.align {"value": "center"}.
    edit.replaceAll: ALWAYS pass "matchCase" explicitly. Find options carry
      over between commands (like Word's dialog), and a case-insensitive
      replace does not keep the found text's capitals ("az X" → "Az X").
    Build a TOC (references.toc) after review.acceptAll: on a document with
      pending changes it lists deleted and inserted text side by side.
    No file_id → starts from `template` (blank|sample|letter|resume|report).
    save_format: docx (default) | pdf | odt | rtf | html | md | tex | txt | png.

    read instead of editing: "text" | "info" | "inspect" (structure JSON,
    shows tracked-change runs) | "review" (compact list of tracked changes
    and comments: who changed what, in which sentence — read a human's
    edits back cheaply) | "comments" | "changes" (above) | "commands" (ids
    only; `query`, e.g. "table", gives params). text/inspect/comments/
    changes/commands are paged: pass the returned `next_offset` as `offset`
    (chars for text, blocks for inspect, items otherwise);
    `max_chars` caps one reply (default 20000).
    A human can continue by hand in the Word editor: give them the result's edit_url.
    """
    from app.tools import wordcraft as wc
    if read:
        return await wc.read(read, file_id=file_id, query=query, offset=offset, max_chars=max_chars,
                             base_file_id=base_file_id)
    if address:
        if not file_id:
            raise ValueError("address needs file_id: the commented document")
        if commands:
            raise ValueError("Give address or commands, not both — run the commands in a second call on the new file_id")
        from app.tools import review_loop
        return await review_loop.address(file_id, address, author or await review_loop.default_author())
    return await wc.run(
        file_id=file_id, commands=commands, author=author,
        save_format=save_format, template=template,
    )


@mcp.tool()
@linked
async def pptx_build(spec: Optional[dict] = None, from_document: Optional[str] = None,
                     instructions: Optional[str] = None, slides: Optional[int] = None,
                     images: str = "stock", template_file_id: Optional[str] = None) -> dict:
    """
    Build a whole 16:9 PowerPoint deck in ONE call, designed and illustrated.
    EITHER give `spec` (you write the slides, below) OR `from_document` =
    the file_id of a docx/odt/rtf/md/txt/html/pdf: the server turns that
    document into slides — its headings become slides, its facts and its
    own pictures are kept (`instructions` e.g. "10-minute talk for the
    board", `slides` 4–15 or omit for auto, `images` stock|doc|none,
    `template_file_id` a .pptx/.potx to build on). Typical chain: write and
    revise a document, then from_document, then pptx revisions.
    spec = {"title", "footer"?, "brand"? | "theme"? {primary, accent, bg,
            text, muted, font_heading, font_body}, "slides": [...]}
    "brand": the person's saved brand by name, or "mine"; left out, their
            default brand is used when it is set to apply automatically;
            "none" = off (the result says which brand it used). "theme"
            colours go on top. The deck keeps its look inside the file
            (slide master + theme fonts/colours), so slides added later — in
            PowerPoint, by office(app="deck"), or video(action="to_pptx") —
            get the same background and fonts.
    "template_file_id": an uploaded .pptx/.potx used as the FULL template —
            its slide masters, layouts, backgrounds, logo, fonts and colours;
            the slides go into the template's own layouts (theme is ignored).
    Slide layouts (each may carry "notes"):
      cover {title, subtitle?, kicker?, image?}   section {title, subtitle?, number?, image?}
      bullets {title, bullets[], text?, image?}    image_left|image_right {title, bullets[]|text, image}
      full_image {image, title?, caption?}         quote {quote, author?, image?}
      stats {title, stats:[{value, label}] ≤4}     chart {title, chart_type: column | bar | line |
                                                         pie | doughnut | area | scatter, categories,
                                                         series [{name, values}] — scatter: series
                                                         [{name, points: [[x, y, "name"?]…]}] (the name
                                                         labels the dot), x_title?, y_title? (axis
                                                         titles with the unit — a scatter needs both),
                                                         data_labels? (pie/doughnut: % on by default)}
      chart with the video's chart shapes — one object works in both (the video chart object under "chart", or its
              fields on the slide with chart_type), unit? on all: waterfall {items: [{label, value}] (a start, then
              + / − changes), total_label?, total?} | slope {labels: [before, after], items: [{label, from, to}]} |
              band {items: [{label, value, low?, high?}], forecast_from?} | lines {labels, series: [{name, values}]}
              | scatter {x_title, y_title, items: [{label, x, y, size?}]} | race {labels, items: [{label, values}]}.
              waterfall, lines, race: native charts (race = its last period as a ranking; the race moves only in the
              video). slope, band, scatter: native shapes, the same in the editor, PowerPoint and Keynote.
      table {title, headers, rows}                 gallery {title, images[≤4], captions?}
      diagram {title, diagram: {type: decision_tree | swimlane | network, nodes, edges, …}} — the same object as
              a video chart (see video): native, editable shapes (boxes with their text, arrows bound to the
              boxes, the legend); the same actor keeps its colour on every slide
      closing {title?, subtitle?}
    image = "<file_id>" | {"file_id"} | {"url"} (e.g. a picture you made with your own image tool)
            | {"stock": "<search words>"} (free CC photos, credit goes to notes).
    Images are cropped to their frame. This server doesn't make AI pictures for connected AIs.
    The result's `check` is the rendered check validate_document runs (both layouts): each problem names the
    slide and shape id with a ready office(app="deck") fix for just that shape — no rebuild. See the slides as
    pictures with validate_document.
    """
    _no_ai_pictures(spec, {"generate": "ai"} if (images or "").lower() == "ai" else None)
    if from_document:
        from app.routes.make import make_deck
        return await make_deck({"mode": "document", "source_file_id": from_document, "brief": instructions or "",
                                "slides": slides, "images": images, "style_file_id": template_file_id})
    if not spec:
        raise ValueError("Give either spec or from_document.")
    from app.tools import pptx_deck
    if template_file_id and not spec.get("template_file_id"):
        spec["template_file_id"] = template_file_id
    return await pptx_deck.build(spec)


@mcp.tool()
@linked
async def history(
    action: str = "inbox",
    file_id: Optional[str] = None,
    review_id: Optional[int] = None,
    resolution_file_id: Optional[str] = None,
    note: Optional[str] = None,
    other_file_id: Optional[str] = None,
    choices: Optional[dict[str, str]] = None,
) -> dict:
    """
    Version history and the human review inbox (Postgres).
      action="lineage" + file_id   → ancestors (source chain) and descendants
                                     of a file: who made which version how.
      action="inbox"               → open "back to Claude" requests a person
                                     sent from the dashboard (file + note).
      action="request" + file_id, note → ask a person to review a file.
      action="resolve" + review_id (+ resolution_file_id, note) → close one.
    Typical loop: inbox → wordcraft(read="review") on the file → edit with
    tracked changes → resolve with the new file_id.
    Branches (Word documents): several directions from the same version, merged idea by idea.
      action="branches" + file_id  → the version tree: nodes and the branch heads [{file_id, branch, label}].
      action="branch" + file_id, note=name → name a version's branch ("Sales focus"); any version you make
                                     from an older one is a new branch.
      action="compare" + file_id (A), other_file_id (B) → the places where they differ, paired by idea:
                                     units [{id, topic, kind, a: [{text}], b: [{text}]}].
      action="merge" + file_id (A), other_file_id (B), choices {unit id: "a"|"b"|"both"|"merge"} and/or
                                     note = how to combine them ("keep A's opening, add B's data") → a new version
                                     of A with B's parts as tracked changes the person accepts or rejects.
    """
    if action in ("branches", "branch", "compare", "merge"):
        import asyncio as _a
        from app.tools import branches
        if not file_id:
            raise ValueError(f"{action} needs a file_id")
        if action == "branches":
            return await _a.to_thread(branches.tree, file_id)
        if action == "branch":
            return branches.set_branch(file_id, note or "")
        if not other_file_id:
            raise ValueError(f"{action} needs other_file_id (the B branch)")
        if action == "compare":
            return await branches.plan(file_id, other_file_id)
        if not choices and not (note or "").strip():
            raise ValueError("merge needs choices per unit or a note saying how to combine them")
        return _links(await branches.merge(file_id, other_file_id, choices or {}, note or ""))
    from app import db
    if action == "lineage":
        if not file_id:
            raise ValueError("lineage needs a file_id")
        return await db.lineage(file_id)
    if action == "inbox":
        return {"open": await db.review_list("open", file_id=file_id)}
    if action == "request":
        if not file_id:
            raise ValueError("request needs a file_id")
        return await db.review_create(file_id, note, "claude")
    if action == "resolve":
        if review_id is None:
            raise ValueError("resolve needs a review_id")
        return await db.review_resolve(int(review_id), resolution_file_id, note)
    raise ValueError("action: lineage | inbox | request | resolve | branches | branch | compare | merge")


@mcp.tool()
@linked
async def design(
    template: str = "auto",
    data: Optional[dict] = None,
    size: Optional[str] = None,
    theme: Optional[dict] = None,
    brand: Optional[str] = None,
    export: Optional[list[str]] = None,
    variants: int = 3,
    sizes: Optional[list[str]] = None,
    from_design: Optional[str] = None,
    data_file_id: Optional[str] = None,
    design_file_id: Optional[str] = None,
    learn_brand: Optional[list[str]] = None,
    rebuild_from: Optional[str] = None,
) -> dict:
    """
    Designed graphics (VectorCraft — text stays editable; every file has edit_url to the design editor). One tool:

    1) template="auto" — an art director: data {title, goal? ("poster for a summer soul concert"), kicker?, subtitle?,
       body?, date?, place?, cta?, handle?, image?} → `variants` (default 3) CLEARLY different designs (layout,
       type, colours, whitespace) in `size` (default the first of `sizes`, else ig_post). Show the person the
       previews (each variant: name, why, preview PNG, file_id) and let them choose. Then:
    2) from_design=<the chosen variant's file_id>, sizes=[…] → the campaign pack: the same design re-laid out for
       every size (not stretched: the photo re-cropped around the person/subject, type sized to the format).
       Sizes: ig_post 1080×1080 · ig_portrait 1080×1350 · ig_story 1080×1920 · youtube 1280×720 · link 1200×630
       (Facebook/LinkedIn) · x_post 1600×900 · A4 · A3 · A5 · letter (print: PDF too). data may update the texts.
       Shortcut: template="auto", variants=1, sizes=[…] makes one design in all sizes at once.
    3) Templates (one fixed layout, fast): template / data:
      poster        {title, subtitle?, body?, image?, date?, place?, footer?}   size A4|A3|A5
      flyer         {title, kicker?, subtitle?, image?, body (2 columns), highlights[≤3]?, cta?, contact?}
      report_cover  {title, subtitle?, organization?, author?, date?, image?}
      certificate   {recipient, title?="Certificate", lead?, text, place?, date?, signatures[{name, role}]}  (landscape)
      card          {name, role?, organization?, phone?, email?, web?, address?}   (business card 85×55 mm)
      invitation    {title?, recipient? ("Dear Anna"), text, date?, place?, rsvp?, image?}   size A5|A6|A4
      social        {title, subtitle?, handle?, image?}   size landscape (1200×630) | square | story
                    (a big photo of the card's shape fills the background; an upright, square or small one — e.g. a
                    portrait for a website's link image — sits whole beside / above the text, never blown up >1.5×)
      booklet       {title, subtitle?, organization?, author?, date?, cover_image?, sections[{heading, text, image?}]}
      book          {file_id (manuscript .docx, Heading 1 chapters), title?, author?, cover_image?, style_file_id?}
                    size A5|A4 → a WORD-typeset book + its PDF; the person checks it in the Word editor
      infographic   {data_file_id (CSV/XLSX) | table_image (a photo of a table), title?, brief?, source?}
                    size portrait (1080×1350) | landscape (1600×900) | both → 2–4 highlighted numbers, 1–2 charts and a
                    short explanation; every number is computed from the cells (check.verified names the cells)
      album         {photos [image, …], manuscript_file_id? (.docx with Heading 1 chapters | .md | .txt), title?,
                    subtitle?, author?, captions? [one per photo], auto_captions? (AI writes them), cover? image}
                    size A4 | A4-landscape | square | A5 → a photo album in the LAYOUT editor: facing pages, photos in
                    their own proportions, captions, contents page, cover; + print PDF (3 mm bleed, crop marks)
    4) MANY COPIES from a spreadsheet: data_file_id = CSV/XLSX (first row = column names, one row per copy) with
       template (certificate, card, invitation, poster, flyer, social) and data using {column} placeholders
       (e.g. {"recipient": "{name}", "text": "for completing {course}"}; empty main fields fill themselves from a
       matching column such as "name") — OR design_file_id = the person's own .vectorcraft design with {placeholders}
       in its texts. → ONE printable PDF (a page per row) + a ZIP of single PDFs (+ the editable all-copies design).
    5) BRAND: brand = the person's brand by name or id, "mine", or "none". Left out: the person's default brand is
       applied automatically when they have one (colours, fonts, logo). learn_brand = [file_ids of examples: posts,
       slides (pptx), PDFs, docx, the logo] → learns and saves their brand (palette, fonts, logo, layout habits) and
       makes it their default; returns it.
    6) REBUILD: rebuild_from = "<file_id>" (template ignored): a photo, screenshot or PDF of a poster / flyer / graphic →
       the SAME design rebuilt as an EDITABLE one: every text a real text box, solid blocks as shapes, photos and logos
       as movable pictures. data {page? (PDF), ai_clean? (AI also wipes the old text off the background, 1 credit),
       hint? (language)}. Returns comparison_url (before / after side by side) — look at it.
    Results carry check {status ok | needs_check | failed, findings, verified} — read it before you say it's done.
    image = "<file_id>" | {"file_id"} | {"url"} (e.g. a picture you made with your own image tool) | {"stock": "<words>"}.
    theme {primary, accent, bg, text, muted} overrides colours on templates. export (templates): pdf|png|svg|jpg|vectorcraft.
    """
    data = dict(data or {})
    if learn_brand:
        from app import db, tenancy
        from app.brands import learn, user as user_brands
        if not db.enabled():
            raise ValueError("Brands are kept in the database, which isn't connected right now.")
        spec = await learn.learn(list(learn_brand), data.get("name") or data.get("brand_name"))
        row = await db.brand_create(tenancy.current_user_id(), spec["name"], spec, make_default=True)
        return {"brand": user_brands.public(user_brands._from_row(row)),
                "note": "Saved and set as the default: it is applied to designs automatically (brand='none' to skip)."}
    if rebuild_from or template == "rebuild":
        from app.tools import rebuild
        return await rebuild.rebuild(rebuild_from or data.get("file_id"), page=int(data.get("page") or 1),
                                     ai_clean=bool(data.get("ai_clean")), hint=data.get("hint"))
    if template == "infographic":
        # a táblázat jöhet a data-ban VAGY a felső szintű data_file_id-ben (az a tömeggyártásé is — itt ugyanazt jelenti)
        from app.brands import user as user_brands
        from app.tools import infographic
        return await infographic.make(data_file_id=data.get("data_file_id") or data.get("file_id") or data_file_id,
                                      table_image_file_id=data.get("table_image"), title=data.get("title"),
                                      brief=data.get("brief"), source=data.get("source"),
                                      orientation=size or data.get("orientation") or "portrait", theme=theme,
                                      brand=await user_brands.resolve(brand))
    if template == "album":
        from app.brands import user as user_brands
        from app.tools import album
        return await album.make(data.get("photos") or [], manuscript_file_id=data.get("manuscript_file_id"),
                                title=data.get("title"), subtitle=data.get("subtitle"), author=data.get("author"), size=size,
                                captions=data.get("captions"), auto_captions=bool(data.get("auto_captions")),
                                cover=data.get("cover"), theme=theme, brand=await user_brands.resolve(brand))
    _no_ai_pictures(data)
    if from_design:
        from app.routes.studio import package
        return await package({"from_file_id": from_design, "sizes": sizes, "content": data})
    if data_file_id:
        from app.brands import user as user_brands
        from app.tools import design_mass
        return await design_mass.run(data_file_id=data_file_id, template=None if design_file_id else (template if template != "auto" else "certificate"),
                                     data=data, design_file_id=design_file_id, size=size, theme=theme,
                                     brand=await user_brands.resolve(brand))
    if template == "auto":
        from app.routes.studio import auto_variants, package
        body = {**data, "image": data.get("image"), "brand": brand, "size": size, "sizes": sizes, "variants": variants}
        res = await auto_variants(body)
        if variants == 1 and sizes:
            return await package({"from_file_id": res["variants"][0]["file_id"], "sizes": sizes})
        return res
    if template == "book":
        from app.routes.make import make_book
        cover = data.get("cover_image")
        return await make_book({"file_id": data.get("file_id"), "title": data.get("title"), "author": data.get("author"),
                                "size": size or "A5", "style_file_id": data.get("style_file_id"),
                                "cover": {"file_id": cover} if isinstance(cover, str) else
                                         ({"stock": cover["stock"]} if isinstance(cover, dict) and cover.get("stock") else
                                          {"ai": cover["generate"]} if isinstance(cover, dict) and cover.get("generate") else None)})
    from app.brands import user as user_brands
    from app.tools import design as dz
    return await dz.render(template, data, size=size, theme=theme, brand=await user_brands.resolve(brand), export=export)


@mcp.tool()
@linked
async def photocraft(
    file_id: Optional[str] = None,
    commands: Optional[list] = None,
    new: Optional[dict] = None,
    remove_background: bool = False,
    background_file_id: Optional[str] = None,
    background_blur: float = 0,
    keep: Optional[list] = None,
    drop: Optional[list] = None,
    mask_file_id: Optional[str] = None,
    refine_file_id: Optional[str] = None,
    save_format: Optional[str] = None,
    quality: Optional[int] = None,
    read: Optional[str] = None,
    query: Optional[str] = None,
    offset: int = 0,
    max_chars: int = 20000,
) -> dict:
    """
    Edit an image with PhotoCraft (Photoshop-like engine, ~860 commands):
    image.autoTone, image.imageSize {width, height}, image.crop, type.create
    {x, y, text, size, color}, filter.blur.gaussianBlur {radius},
    image.adjustments.photoFilter, layers… Result is a NEW file_id.
    Commands that only read (document.inspect, *.get, *.list…) save nothing: the same file_id comes back with `results`.

    remove_background=true cuts the subject out with a neural net (keeps
    hair, thin objects and EVERY person). background_file_id puts that image
    behind the subject, filling the canvas; background_blur (px, e.g. 18)
    fakes a shallow depth of field. One call does "put this animal in front
    of the Parliament": file_id=photo, remove_background=true,
    background_file_id=<image>, background_blur=18.
    The result has `check` {status: ok | needs_check | failed, findings,
    verified, suggest}: people kept, and objects people hold (instrument,
    microphone, bag…) that were left out. needs_check → read the findings;
    usually rerun with refine_file_id=<this result> and keep=[…] (suggest
    lists the names). keep / drop: words ("guitar", "hands",
    "microphone stand"), boxes {"box": [x0,y0,x1,y1]} or exact outlines
    {"polygon": [[x,y],…]} in source pixels — kept objects are added, dropped
    ones taken out. mask_file_id: your own mask (white = keep).
    refine_file_id: fix an earlier cut-out (or the picture made from it)
    without starting over; file_id may be left out then.

    commands: [{"command": id, "params": {...}}]; files in params by
    "file_id" (e.g. file.placeEmbedded). new={"width":1200,"height":800}
    starts a blank canvas. save_format: png (keeps transparency) | jpg |
    webp | psd | tif | pcraft; quality 1-100 for jpg/webp.
    read: "info" (size, layers) | "commands" (ids; `query` for params).
    """
    from app.tools import crafts
    if read:
        return await crafts.photo_read(read, file_id=file_id, query=query, offset=offset, max_chars=max_chars)
    return await crafts.photo_run(
        file_id=file_id, new=new, commands=commands, save_format=save_format, quality=quality,
        remove_background=remove_background, background_file_id=background_file_id,
        background_blur=background_blur, keep=keep, drop=drop, mask_file_id=mask_file_id,
        refine_file_id=refine_file_id,
    )


@mcp.tool()
@linked
async def vectorcraft(
    file_id: Optional[str] = None,
    commands: Optional[list] = None,
    export: Optional[list[str]] = None,
    scale: Optional[float] = None,
    read: Optional[str] = None,
    query: Optional[str] = None,
    offset: int = 0,
    max_chars: int = 20000,
) -> dict:
    """
    Design and lay out with VectorCraft (Illustrator/InDesign-like, ~730
    commands): posters, flyers, brochures, multi-page PDFs, SVG. Opens
    file_id (svg/pdf/ai/eps/.vectorcraft) or starts empty; exports every
    format in `export` (default ["pdf"]; also svg, png, jpg, webp, eps,
    vectorcraft) as new file_ids. Commands that only read (document.inspect, *.get, *.list…) save nothing: the same file_id comes back with `results`.

    Typical: file.new {width:"210 mm", height:"297 mm"} → shape.rectangle
    {x,y,width,height} → text.create {x, y, text, size, font, color,
    area:{width,height}} (area = wrapping text box) → file.place
    {"file_id": <image>} → artboard.new {width,height} (next page).
    Coordinates in points (A4 = 595×842). Fonts: "Source Serif 4",
    "Source Sans 3" are built in. A new shape/placed image stays SELECTED:
    colour it with paint.setFill {color} / paint.setStroke {none: true};
    Place images with file.place {"file_id": <img>, "rect": [x, y, w, h]}
    (fits inside, aspect kept); without rect a photo lands at its physical
    size, and object.setBounds on a placed image does not re-render it.
    Later objects stack on top (draw backgrounds first).
    read: "info" (artboards, fonts, counts) | "commands" (ids; `query`).
    """
    from app.tools import crafts
    if read:
        return await crafts.vector_read(read, file_id=file_id, query=query, offset=offset, max_chars=max_chars)
    return await crafts.vector_run(file_id=file_id, commands=commands, export=export, scale=scale)


@mcp.tool()
@linked
async def office(
    app: str,
    file_id: Optional[str] = None,
    commands: Optional[list] = None,
    save_format: Optional[str] = None,
    read: Optional[str] = None,
    query: Optional[str] = None,
    offset: int = 0,
    max_chars: int = 20000,
    slide: Optional[int] = None,
    shape_id: Optional[int] = None,
) -> dict:
    """
    Office engines, one tool. app = "deck" (PowerPoint-like, pptx) |
    "pdf" (Acrobat-like) | "layout" (InDesign-like, .designcraft/.idml) |
    "sheet" (Excel-like, xlsx/csv). Opens file_id (or starts empty),
    runs `commands`, saves a NEW file_id in save_format (default: the
    source format; deck → pptx, layout → pdf, sheet → xlsx). Every
    command's result comes back in `steps`. Commands that only READ
    (*.inspect, *.get, *.list, format.state, cell.get, edit.find, the PDF
    tools marked read-only…, plus navigation/selection) save nothing: the
    same file_id comes back with `results` and no new version.

    LOOK, THEN FIX ONE THING (decks): read="inspect" (+ slide=n) lists each
    slide's shapes — id, name, kind, box [x, y, w, h] pt, text, fill — with
    no new file; slide + shape_id gives one shape in full (fonts,
    paragraphs, effective box). Then change only that shape, in place:
    {"command": "text.set", "params": {"on_slide": n, "id": <shape id>,
    "text": …}} (keeps the text's formatting), or {"command":
    "edit.select", "params": {"on_slide": n, "ids": [id]}} followed by
    format.size {size} / format.bold / shape.setBounds {x, y, w, h} /
    shape.fill {color}. "on_slide" (1 = first slide) goes to that slide
    first. The result's `check` renders the deck again (the same check as
    validate_document) and names any remaining problem with its shape id
    and a ready fix.

    deck: [{"command": "file.new", "params": {"blank": true}} (no empty
      first slide), {"command": "slide.new", …},
      {"command": "slide.new", "params": {"layout": "titleAndContent",
      "title": …, "body": "line\nline"}}, {"command": "insert.picture",
      "params": {"file_id": <img>, "rect": [x,y,w,h]}}, {"command":
      "insert.chart", "params": {"type": "column", "categories": […],
      "series": [{"name", "values"}]}}, then chart.options {title: null |
      str, legend, dataLabels}]. save_format pdf/png exports.
    sheet: range.setValues {range: "A1", values: [[…]]} (strings starting
      with = are formulas), cell.set {cell, input}, insert.chart {range,
      type}, data.sort. save_format csv/json/html converts.
    pdf: commands are tool steps [{"tool": "redact_mark", "args": {"find":
      "secret"}}, {"tool": "redact_apply", "args": {}}, {"tool":
      "page_add_text", "args": {"page": 1, "text": …, "at": [x, y]}},
      form_fill, page_rotate/delete/move, bookmark_add, page_number…];
      the document is opened and saved for you.
    layout: page layout commands (file.new {preset: "A4", pages,
      facingPages, margins, bleed}…) → pdf/png/designcraft.
    read: "inspect" (the objects, no new file — deck: per slide, see
    above; sheet/layout/pdf: the document's structure) | "info" | "text"
    (pdf text, sheet csv) | "commands" (ids; pass `query` for params and
    descriptions — always look before guessing).
    """
    from app.tools import crafts
    if read:
        return await crafts.office_read(app, read, file_id=file_id, query=query, offset=offset, max_chars=max_chars,
                                        slide=slide, shape_id=shape_id)
    return await crafts.office_run(app, file_id=file_id, commands=commands, save_format=save_format)


@mcp.tool()
@linked
async def digitize(
    file_ids: Optional[list[str]] = None,
    outputs: Optional[list[str]] = None,
    language: Optional[str] = None,
    max_pages: Optional[int] = None,
    job_id: Optional[str] = None,
) -> dict:
    """
    Old book / photographed or scanned pages → editable documents. Each page
    is read by a vision model (old spelling kept, hyphenation and paragraphs
    rejoined, running heads and page numbers dropped, footnotes kept);
    printed illustrations, ornaments and maps are cut out and placed where
    they were; library stamps and handwriting are left out.

    Start: file_ids = page photos/scans in order, or scanned PDFs;
    outputs ⊆ ["docx", "pdf" (new typeset A5 book), "searchable_pdf"
    (original pages + invisible text layer), "review_pdf" (each page's
    image beside its transcript, doubtful readings highlighted — for
    checking a historical source), "txt", "md", "fillable_pdf" (a
    printed form rebuilt with real form fields)] (default docx).
    DOUBTFUL READINGS are marked, never guessed silently: a word read
    with doubt is highlighted in the Word file with a comment (page,
    other possible reading), [reading?] / [reading? / other] in txt/md,
    an illegible word [?] (Word: red). The result's `readings` = {uncertain,
    illegible, pages, items [{page, kind, reading, also, context}]}; the
    typeset PDF and the searchable text layer carry the best reading.
    language = hint, e.g. "Hungarian"; max_pages = only the first N pages
    (a sample chapter). Returns a job — a long book takes
    minutes: call again with job_id until status is "done" (result.files)
    or "failed". Pages already read are cached, so a rerun is cheap.
    """
    from app import jobs
    if job_id:
        return await jobs.job_status(job_id)
    from app.routes.make import make_digitize
    return await make_digitize({"file_ids": file_ids or [], "outputs": outputs or ["docx"], "language": language,
                                "max_pages": max_pages})


@mcp.tool()
@linked
async def pdf_form(
    file_id: str,
    values: Optional[dict] = None,
    data_file_id: Optional[str] = None,
    flatten: bool = False,
) -> dict:
    """
    Fillable PDF forms. With only file_id: lists the fields (name, type,
    value, options, page, semantic_type — date, number, phone, email,
    postcode… from the field's native format or its label: give values in
    that kind). With values {field: value}: fills them (check
    boxes take true/false; keys may be field names or close spellings) and
    returns a NEW file_id. With data_file_id (CSV/XLSX, first row = field
    names): one filled copy per row, combined into one PDF. flatten=true
    bakes the values in for printing (no longer editable). Accented text
    (ő, ű, …) is kept. To get a fillable form from a photo or scan, use
    digitize with outputs=["fillable_pdf"]; for a printed digital PDF use
    pdf tools action make_fillable (/api/make/pdf).
    """
    from app.routes.make import form_fields, make_fill_form
    if not values and not data_file_id:
        return await form_fields(file_id)
    return await make_fill_form({"file_id": file_id, "values": values, "data_file_id": data_file_id, "flatten": flatten})


@mcp.tool()
@linked
async def photo_edit(
    file_ids: Optional[list[str]] = None,
    instruction: Optional[str] = None,
    plan: Optional[list[dict]] = None,
    logo_file_id: Optional[str] = None,
    formats: Optional[list[str]] = None,
    job_id: Optional[str] = None,
) -> dict:
    """
    Precise photo editing from words — NOT a repaint. The photo stays; every
    step becomes its own layer in a PSD (adjustment layers with masks, type
    layers, the logo as an embedded layer), plus a JPG. All file_ids get the
    SAME edit (batch). instruction e.g. "Instagram 4:5, warmer, darker sky,
    headline 'Summer sale' at the top, logo bottom right".
    Or pass your own plan (skip our planner): a list of steps, each {"op": "<name>", …its fields}, e.g.
      [{"op": "crop", "aspect": "4:5"}, {"op": "color", "warmth": 20}, {"op": "text", "text": "Nyári akció"}].
      An unknown op or key is an error that lists the allowed values. ops:
      crop {aspect 1:1|4:5|5:4|16:9|9:16|3:2|2:3|4:3|3:4, focus center|top|bottom|left|right},
      resize {long_edge}, auto, sharpen {amount}, light {exposure, contrast,
      brightness}, color {vibrance, saturation, warmth}, look {name warm|cool|
      tealOrange|bleachBypass|fadedFilm|monoContrast|crossProcess, strength},
      black_white, sky {exposure, saturation, contrast}, vignette {amount},
      background {remove | stock | color, blur}, logo {position,
      width_pct, margin_pct}, text {text, position, size small|medium|large|
      huge, color, weight, shadow}, ai_edit {instruction}.
    Returns a job: call again with job_id until status "done"; result.plan
    is the plan used — tweak it and send it back as plan to adjust.
    """
    from app import jobs
    if job_id:
        return await jobs.job_status(job_id)
    if plan and any(isinstance(st, dict) and st.get("op") == "background" and st.get("ai") for st in plan):
        _no_ai_pictures({"generate": "background"})       # MCP-n generált hátteret nem készítünk
    from app.routes.make import make_photo_edit
    return await make_photo_edit({"file_ids": file_ids or [], "instruction": instruction, "plan": plan,
                                  "logo_file_id": logo_file_id, "formats": formats})


@mcp.tool()
@linked
async def restore_photos(
    file_ids: Optional[list[str]] = None,
    colorize: Optional[bool] = None,
    split_prints: bool = True,
    job_id: Optional[str] = None,
) -> dict:
    """
    Restore old photos (family albums): scratches, dust, stains, tears,
    fading and blur. split_prints=true finds every print on a photographed
    album page and straightens it. colorize: true/false, or omit = colourise
    black-and-white prints only. Each photo becomes a layered PSD — the
    ORIGINAL at the bottom, "Restored (AI)" above it (aligned pixel for
    pixel), "Colour (AI)" on top in Color blend mode — plus a JPG, so a face
    the AI got wrong can be masked back to the original. An album page with
    several prints also gets ONE PSD of the whole page (album_file_id): the
    page at the bottom and a layer group per picture, in place. Costs credits
    (1 per photo, +1 to colourise). Returns a job: call again with job_id.
    """
    from app import jobs
    if job_id:
        return await jobs.job_status(job_id)
    from app.routes.make import make_restore
    return await make_restore({"file_ids": file_ids or [], "colorize": colorize, "split_prints": split_prints})


@mcp.tool()
@linked
async def find_replace(
    file_id: str, pattern: str, replacement: str, regex: bool = False
) -> dict:
    """Replace a string (or regex) everywhere in a DOCX, PPTX (every slide's text), PDF (literal text only, no
    regex), MD, HTML or TXT file — a new version. For one text box on a slide, office(app="deck") text.set is exact."""
    return await t_find_replace(file_id, pattern, replacement, regex)


@mcp.tool()
@linked
async def delete_section(
    file_id: str, heading: str, level: Optional[int] = None
) -> dict:
    """Delete a section by heading title (DOCX or MD: content until the next same- or higher-level heading;
    PPTX: the slides whose title is that heading)."""
    return await t_delete_section(file_id, heading, level)


@mcp.tool()
@linked
async def insert_after(file_id: str, anchor: str, content: str) -> dict:
    """Insert content after a heading (DOCX), after a line (MD), or as new lines at the end of the body text of
    the slide with that title (PPTX)."""
    return await t_insert_after(file_id, anchor, content)


@mcp.tool()
@linked
async def replace_heading(file_id: str, old_title: str, new_title: str) -> dict:
    """Replace a heading's text while preserving its level (DOCX, MD; PPTX: a slide title)."""
    return await t_replace_heading(file_id, old_title, new_title)


@mcp.tool()
@linked
async def delete_pages(file_id: str, page_range: str) -> dict:
    """Delete pages from a PDF, or slides from a PPTX. page_range examples: '3', '1-5', '1,3,5-7'."""
    return await t_delete_pages(file_id, page_range)


@mcp.tool()
@linked
async def merge(file_ids: list[str], target_format: str = "pdf") -> dict:
    """Merge multiple files (currently PDF) into one."""
    return await t_merge(file_ids, target_format)


@mcp.tool()
@linked
async def extract(file_id: str, mode: str = "text") -> dict:
    """Extract text (PDF, DOCX, PPTX, MD, TXT, HTML) or tables (PDF, DOCX) — reads only, no new file.
    mode: 'text' (DOCX: in document order, each table row on its own line, cells tab-separated) | 'tables'
    ([{page, rows}] for PDF and DOCX; a merged cell's continuation is null)."""
    return await t_extract(file_id, mode)


@mcp.tool()
@linked
async def edit_with_instruction(
    file_id: Optional[str] = None,
    instruction: Optional[str] = None,
    require_confidence: bool = True,
    return_format: Optional[str] = None,
    job_id: Optional[str] = None,
    wait: Optional[float] = None,
    mode: Optional[str] = None,
    brief: Optional[dict] = None,
    changes: Optional[list] = None,
    offset: int = 0,
) -> dict:
    """
    Edit a document using a natural-language instruction.

    EDITING MODES (Word documents) — the person decides, YOU write, the server checks; nothing is accepted automatically:
    mode = proofread (language only) | edit (substantive: clearer, less repetition; content and position stay) |
    expand | shorten | rewrite.
    1. No `brief` → the QUESTIONS to ask the person (goal, the limit e.g. "at most 10% shorter", tables / numbers /
       position / terms that must stay, new thoughts allowed?, which part), with suggested defaults. Nothing changes.
    2. brief={id: answer, …} → your work package: the paragraphs to work on (numbered; `offset` pages long texts) and
       the rules. Write the edit yourself.
    3. brief + changes=[{"n", "new" (whole paragraph), "why", "kind"}] → the server holds back what breaks the rules
       (numbers, kept words, proofreading too wide, an unasked new thought, the length limit — listed in held_back)
       and writes the rest as TRACKED CHANGES with your reasons as comments ("do you stand behind it?" on new
       thoughts) → a new version + a preservation report. No Studio AI step in any of these.

    Runs in the background: the answer comes within ~40 s; a longer edit returns {status: "running", job_id, stage} —
    call edit_with_instruction(job_id=…, wait=30) until it is done (the result) or failed (the reason, nothing
    half-done). The new version is saved even if you stop asking.

    Pipeline: load → extract text → the AI plans operations →
    deterministic execution → render back to original format. The planning
    runs the Studio's own model (a Studio AI step); for a change you can
    express yourself, wordcraft / office commands or find_replace cost none.

    PDF inputs are auto-round-tripped via DOCX (with a layout-reflow warning).

    If `require_confidence=True` (default) and the LLM's confidence is
    below 0.7, returns the plan WITHOUT executing — letting you review.
    Set `require_confidence=False` to always execute.
    """
    from app import jobs
    if job_id:
        return await _edit_job_result(job_id, wait)
    if mode:                                         # szerkesztési mód: előbb kérdez, aztán követett változásként javasol
        from app.tools import edit_modes
        if not file_id:
            raise ValueError("A mode needs file_id (a Word document).")
        if brief is None:
            return await edit_modes.brief(file_id, mode, instruction or "")
        if changes is None:                          # MCP: az ügynök írja a javaslatot (Kommandant 10-22: „az agent irányít”)
            return await edit_modes.work_package(file_id, mode, brief, instruction or "", offset=offset)
        edit_modes.mode_of(mode)

        async def mode_work(progress):
            return await edit_modes.apply_changes(file_id, mode, brief, changes, progress=progress)
        return await _edit_job_result(jobs.start("edit", mode_work)["id"], EDIT_INLINE_WAIT_S)
    if not file_id or not (instruction or "").strip():
        raise ValueError("edit_with_instruction needs file_id and instruction (or job_id to ask about a running edit).")
    args = {"file_id": file_id, "instruction": instruction}
    pool = _pool()

    async def work(progress):
        res = await t_edit_ai(pool, file_id=file_id, instruction=instruction, require_confidence=require_confidence,
                              return_format=return_format, progress=progress)
        # a kliens nélkül is kész legyen: a változat neve és forrása, és az ellenőrzés (a hívó ezt kapja vissza)
        try:
            _name_unlabeled("edit_with_instruction", args, res)
        except Exception as e:
            log.info("elnevezés kimaradt (edit_with_instruction): %s", e)
        if res.get("executed") and res.get("file_id"):
            from app.tools import checks
            check, _ = await checks.run("edit_with_instruction", args, res)
            if check is not None:
                res["check"] = check
        return res
    job = jobs.start("edit", work)
    return await _edit_job_result(job["id"], EDIT_INLINE_WAIT_S)


EDIT_INLINE_WAIT_S = 40


async def _edit_job_result(job_id: str, wait: Optional[float]) -> dict:
    """Kész → az eredmény (mintha azonnal jött volna); hiba → a hiba szövege; fut → a job + a szakasza + teendő."""
    from app import jobs
    j = await jobs.wait_status(job_id, wait if wait is not None else 30)
    if j["status"] == "done":
        return j["result"]
    if j["status"] == "failed":
        raise ValueError(j.get("error") or "the edit failed — nothing was changed")
    if j["status"] == "cancelled":
        raise ValueError("The edit was cancelled — nothing was changed.")
    return {**j, "job_id": job_id, "hint": f"Still working ({j.get('stage') or 'running'}) — call edit_with_instruction("
                                          f"job_id=\"{job_id}\", wait=30) again."}


# ============================================================
# DOCX builder (build new documents from scratch)
# ============================================================


@mcp.tool()
@linked
async def facts(
    action: str = "check",
    file_id: Optional[str] = None,
    quote: Optional[str] = None,
    source: Optional[dict[str, str]] = None,
) -> dict:
    """
    A Word document's FACTS against sources, and numbers kept up to date.
      action="check" + file_id → every checkable claim (numbers, dates, who did what) with a verdict:
            contradicted | outdated | unverified | supported, the source it rests on (title + url, or the statistics
            office and period), the right value and — when it is wrong — a corrected `replacement` for the `quote`.
            Statistics are checked against StatData (Eurostat, KSH, ECB, FRED…), forint rates against the MNB, other
            facts against a web search: short search queries built from the claims leave the server. "unverified" means
            no source settled it — never say it is false. A statistic about a past period ("in 2024", "at the end of
            2025") is checked against THAT period's figure only; when the source has none, it is "unverified" with
            no_data_for_period (never compared with the latest figure). Costs 1 credit per 10 newly checked facts
            (repeats are free).
      action="bind" + file_id, quote (exact text with the number), source → links that number to its source;
            source = {"kind": "indicator", "country": "HU", "indicator": "cpi"} (cpi, core_cpi, policy_rate,
            unemployment, gdp_growth, gov_debt, bond_yield_10y, …) or {"kind": "fx", "currency": "EUR"} (MNB rate).
            Every `stat`/`fx` claim from check already carries the source to use. → a new version.
      action="list" + file_id → the linked numbers: text in the document, the figure saved at the last bind/refresh
        (checked_at), period, source, up_to_date (= the document still shows that figure). It does not fetch; for
        the newest figures call action="refresh".
      action="refresh" + file_id → every linked number set to its newest figure in the document's own number format,
            and only the words around it adjusted (period, direction, endings), all as tracked changes, with a comment
            where a conclusion may no longer hold → a new version (or "all up to date", no new file).
    """
    from app.routes.checks import _charge_claims
    from app.tools import content_check as cc
    from app.tools import live_data
    from app.tools.crafts import existing
    if not file_id:
        raise ValueError(f"{action} needs a file_id")
    if action == "check":
        r = await cc.facts(existing(file_id), charge=_charge_claims)
        return {"claims": [{k: c.get(k) for k in ("id", "verdict", "claim", "quote", "paragraph", "explanation", "correct",
                                                   "replacement", "source", "stat", "fx", "no_data_for_period")
                            if k != "no_data_for_period" or c.get(k)} for c in r["claims"]],
                "counts": r["counts"], "checked": r["checked"], "new_checks": r["new_checks"]}
    if action == "bind":
        if not quote or not isinstance(source, dict):
            raise ValueError("bind needs the quote (exact text with the number) and a source")
        return _links(await live_data.bind(file_id, quote, source))
    if action == "list":
        return await live_data.listing(file_id)
    if action == "refresh":
        return _links(await live_data.refresh(file_id))
    raise ValueError("action: check | bind | list | refresh")


@mcp.tool()
@linked
async def validate_document(file_id: str, pages: Optional[list[int]] = None, view: str = "word",
                            content: bool = False, fix: Union[bool, str, list, None] = None,
                            keep: Optional[list] = None, reason: Optional[str] = None,
                            base_file_id: Optional[str] = None, house_rules: Union[list, str, None] = None) -> dict:
    """CHECK a Word document, a deck or a PDF before telling the person it's done. The page pictures come back IN this
    result, together with a machine-checked list of problems — measured on the laid-out pages, not an AI's description.

    Returns status (ok | needs_check | failed), summary ("3 errors, 2 warnings"), issues [{id (E1…, W1…), severity,
    kind, page, object, block | slide + shape_id, message, fix}], and pictures: every page small (problem pages framed red/orange), a
    cut-out of each problem with it marked, and the pages with errors in full. A Word document is laid out twice — in
    the built-in editor and the way the downloaded file looks in Word — and the two are compared.
    It finds: empty list items; odd numbering (repeated, skipped, restarting, continuing under a new heading, typed
    numbers, heading numbers); table rows split across pages and tables continuing without their header row; headings
    left as the last line of a page; captions apart from their picture; caption numbers out of order (“6. ábra” after
    “3. ábra”, the same number twice) and references in the text to a caption that doesn't exist or was renumbered in
    this version; text, tables or pictures off the page or into the margin; empty pages. A TRACKED PROPOSAL (Word file
    with tracked changes): rejecting every change must give back the version it was made from — any paragraph or
    note changed WITHOUT tracking is an error (untracked_change), so the person never accepts something they didn't
    see. Decks: text overflowing its box (as rendered), text drawn over other text, things off the slide, empty placeholders.
    block = the paragraph number in wordcraft(read="inspect"); edit.goto {"paragraph": block + 1} puts the caret there,
    and each issue's `fix` says what to do. Decks: shape_id is the shape's id on that slide, and `fix` is a ready
    office(app="deck") call that changes just that shape (text.set / format.size / shape.setBounds with "on_slide") —
    no rebuild. pptx_build and every deck edit already end with this same rendered check (their `check`), so the
    verdicts agree. Fix every error, then call validate_document again — a file that saved is not proof that the
    layout is right.

    Args:
      file_id: the .docx (or .odt/.rtf/.md), .pptx or .pdf to check.
      pages: page numbers to see in full (default: the pages with errors).
      view: "word" (default — the downloaded file) | "editor" (the built-in editor) | "both" (side by side).
      content: true → also read a Word document's TEXT for contradictions between two places, sudden changes of tone and
        the same thing named or spelled two ways (`content.findings`: kind, places [{paragraph, quote}], note, fix
        {quote, replacement} or null). Each quote is exact text of the document — put a finding in with
        wordcraft (select.text + review.newComment, or a tracked change). For facts against sources use facts(action="check").
      LAYOUT FIXES ARE THE PERSON'S DECISION (Word documents) — propose, ask, then apply:
      fix: true → `proposals` [{id F1…, issue, object, page, change}] — nothing changes. Show them to the person.
        fix: ["F1", "F3"] | "all" → only those are applied → a NEW version, re-laid out; `fixed`, and `proposals` again
        if something still needs a stronger step (e.g. a page break) — never taken without asking.
      keep: ["E2", …] + reason ("the boss wants it this way") → that problem stays as it is ON PURPOSE: remembered on the
        file and its later versions, listed under kept_as_is, never "fixed" back. A heading whose keep-with-next was
        switched off in the file is treated the same way.
      base_file_id: the version a tracked proposal was made from (default: the nearest earlier version without
        tracked changes in this file's history).
      house_rules: the PERSON'S OWN style rules — saved for them (not for this file) and checked in every later
        validate_document of theirs; [] clears them. Each rule: {"preset": "hu_modal"} (no -hat/-het hedging or hedge
        words like „valószínűleg”; fine inside an explicit „ha …” condition and in quotes) | {"avoid": ["words", …]} |
        {"prefer": "korábbi vitairatunk", "instead_of": ["a 2025-ös vitairat"]} | {"note": "a rule in words"}, each
        with an optional "why". Hits come back as house_rule warnings per paragraph; `note` rules are not checked by
        machine — they come back in house_rules.notes for YOU to apply. The result's house_rules lists the saved rules.
    """
    import json
    from mcp.types import CallToolResult, ImageContent, TextContent
    from app.tools import validate as v
    from app.tools import layout_fix
    orig, kept_now, applied, proposals = file_id, None, None, None
    saved_rules = None
    if house_rules is not None:
        from app.tools import house_rules as hr
        saved_rules = await hr.save(house_rules)
    if keep:
        kept_now = await layout_fix.keep(file_id, keep, reason)
    if fix not in (None, False, "", [], "false", "no"):
        if fix is True or str(fix).lower() in ("true", "propose", "yes"):
            proposals = (await layout_fix.propose(file_id))["proposals"]
        else:
            applied = await layout_fix.apply(file_id, fix)
            file_id = applied["file_id"]
            proposals = applied["proposals"]
    info, images = await v.validate(file_id, pages=pages, view=view, base_file_id=base_file_id)
    if saved_rules is not None:
        info.setdefault("house_rules", {"rules": [], "notes": []})["saved"] = (
            f"{len(saved_rules)} house rule(s) saved for this person" if saved_rules else "house rules cleared")
    if kept_now is not None:
        info["kept_now"] = [{k: x[k] for k in ("kind", "object", "reason")} for x in kept_now]
    if applied is not None:
        info["fixed"] = applied["fixed"]
        if applied["changed"]:
            info["source_file_id"] = orig
        if applied.get("not_applied"):
            info["not_applied"] = applied["not_applied"]
    if proposals is not None:
        info["proposals"] = proposals
        info["fix_note"] = (("Applied the approved fixes → a new version; the issues below are what is left in it. " if applied
                             and applied["changed"] else "Nothing changed yet. ")
                            + ("ASK the person: apply some or all with fix=[\"F1\", …] | \"all\", or keep a problem as it is with "
                               "keep=[\"E2\", …] and their reason." if proposals else "No (further) fixes to propose."))
    if content and file_id.lower().endswith(".docx"):
        from app.tools import content_check as cc
        from app.tools.crafts import existing
        try:
            c = await cc.consistency(existing(file_id))
            info["content"] = {"findings": [{k: x[k] for k in ("id", "kind", "places", "note", "fix")} for x in c["findings"]],
                               "checked": c["checked"], "truncated": c["truncated"]}
            for x in info["content"]["findings"]:
                x["places"] = [{"paragraph": pl["paragraph"], "quote": pl["quote"]} for pl in x["places"]]
                if x["fix"]:
                    x["fix"] = {"quote": x["fix"]["quote"], "replacement": x["fix"]["replacement"]}
        except Exception as e:
            info["content"] = {"error": f"the content check didn't run: {e}"}
    info = _links(info)
    content = [TextContent(type="text", text=json.dumps(info, ensure_ascii=False))]
    for caption, jpg in images:
        content.append(TextContent(type="text", text=caption))
        content.append(ImageContent(type="image", data=base64.b64encode(jpg).decode(), mimeType="image/jpeg"))
    log.info("validate_document %s: %s (%d pictures)", file_id, info["summary"], len(images))
    return CallToolResult(content=content, structuredContent=info)


@mcp.tool()
@linked
async def insert_image(
    file_id: str, anchor: Optional[str] = None, image_file_id: Optional[str] = None,
    width_inches: Optional[float] = None,
    svg_file_id: Optional[str] = None,
    slot: Optional[str] = None,
    image_url: Optional[str] = None,
    credit: Optional[str] = None,
    ai_prompt: Optional[str] = None,
) -> dict:
    """Insert an image into the working DOCX after the anchor paragraph — OR change an existing picture.

    Insert: file_id + anchor + image_file_id (an uploaded PNG/JPG). If svg_file_id is also given, a vector
    SVG layer is attached (Word 2016+ / LO 7+ render it as vector). Combine with chart_redraw(also_svg=true).

    Pictures (decks and Word documents): file_id alone → the file's pictures [{slot, where, query?}].
    file_id + slot + ONE of image_file_id | image_url (+credit, e.g. a candidate from
    generate_image(stock_search=…), or a picture you made with your own image tool) → a NEW version with that
    picture replaced (same frame, nothing else changes). Let the person choose: show them the candidates.
    ai_prompt: not available here — this server doesn't make AI pictures for connected AIs (it returns an error)."""
    from app.tools import pictures
    if ai_prompt:
        _no_ai_pictures({"generate": ai_prompt})
    if slot or not anchor:
        if not slot:
            return {"pictures": await pictures.list_pictures(file_id)}
        pick = ({"url": image_url, "credit": credit} if image_url
                else {"file_id": image_file_id} if image_file_id else None)
        if not pick:
            raise ValueError("Give image_file_id or image_url for the new picture.")
        return await pictures.replace(file_id, slot, pick)
    if not image_file_id:
        raise ValueError("image_file_id is needed to insert a picture after the anchor.")
    return await t_insert_image(
        file_id=file_id, anchor=anchor, image_file_id=image_file_id,
        width_inches=width_inches, svg_file_id=svg_file_id,
    )


# ============================================================
# DOCX revisions / comments (collaborative editing)
# ============================================================


# ============================================================
# PPTX builder
# ============================================================


# ============================================================
# Vision (Kimi K2.6 multimodal — read images)
# ============================================================


@mcp.tool()
@linked
async def ocr_image(image_file_id: str, language_hint: Optional[str] = None) -> dict:
    """Read all visible text from an image (handwriting OK). language_hint
    helps weak-light photos: 'Hungarian', 'English', etc. Runs the Studio's own vision model: one Studio AI step (monthly allowance, then credits). If you can
    read images yourself, look at it with files(action="preview") instead."""
    return await vision_ops.ocr_image(image_file_id, language_hint=language_hint)


@mcp.tool()
@linked
async def describe_image(image_file_id: str, question: Optional[str] = None) -> dict:
    """Free-form Q&A on an image (AI vision). Default: detailed
    description. Pass `question` for targeted queries: 'what colors dominate?',
    'count the people', etc. NOT for checking your own document, deck or PDF:
    a description is not a check — use validate_document (you see the pages
    yourself, plus a machine-checked list of problems). Runs the Studio's own vision model: one Studio AI step (monthly allowance, then credits). If you can see
    images yourself, look at it with files(action="preview") instead."""
    return await vision_ops.describe_image(image_file_id, question=question)


@mcp.tool()
@linked
async def extract_table_from_image(image_file_id: str) -> dict:
    """Extract a table from an image as structured rows. Returns
    {headers: [...], rows: [[...], ...]}. Runs the Studio's own vision model:
    one Studio AI step (monthly allowance, then credits)."""
    return await vision_ops.extract_table_from_image(image_file_id)


@mcp.tool()
@linked
async def image_to_xlsx(image_file_id: str, sheet_name: str = "Sheet1", mode: str = "data") -> dict:
    """A photographed table → a real XLSX.
    mode="data" (default): the table's data only (header + rows), one shot.
    mode="layout": a FAITHFUL, fillable copy of a paper form (e.g. a photographed attendance sheet): perspective and
      skew corrected, the grid measured from the drawn lines — rows, columns, merged cells, proportional column widths
      and row heights, borders; text with bold and alignment; numbers, dates and times typed; empty cells of a
      form-like table marked as fillable fields (unlocked; listed in `fields`); a visible totals row rebuilt as
      formulas (SUM / COUNT / COUNTA, and the daily leave − arrival time) marked inferred and checked against the
      photo's numbers (`formulas`); uncertain readings commented (`uncertain`). Also `comparison_url` (the photo and
      the rendered sheet side by side) and, for an attendance sheet, `template_profile` — ready for
      forms(action="template_register") so the sheet can be filled every month.
    Runs the Studio's own vision model (Studio AI steps)."""
    if mode == "layout":
        from app.storage import display_label
        from app.tools import table_layout
        from app.tools.vision_ops import _resolve_image
        src = _resolve_image(image_file_id)
        return await table_layout.image_to_layout_xlsx(src, Path(display_label(image_file_id)).stem, sheet_name)
    if mode != "data":
        raise ValueError('mode: "data" (the table\'s data) or "layout" (a faithful, fillable copy of the form)')
    return await vision_ops.image_to_xlsx(image_file_id, sheet_name=sheet_name)


@mcp.tool()
@linked
async def generate_image(
    prompt: Optional[str] = None,
    stock_search: Optional[str] = None,
    n: int = 12,
) -> dict:
    """Pictures for a document, deck or video: stock_search="words" → free stock photo CANDIDATES (Wikimedia Commons +
    Openverse, unfiltered) — [{thumb_url, url, credit, title, width, height, source}] AND a numbered picture of them in
    the result, so you see them yourself. Show them to the person and let them pick; then
    insert_image(file_id, slot, image_url=…, credit=…), or {"url": …, "credit": …} in a pptx_build / design / video spec.

    This server doesn't generate AI pictures for connected AIs: `prompt` only returns an error saying so. Make the
    picture with your own image tool and pass its public URL (image_url / {"url": …}) or upload it (upload_from_url /
    upload_file → file_id)."""
    if stock_search:
        import json
        from mcp.types import CallToolResult, ImageContent, TextContent
        from app.tools import images
        cands = await images.search(stock_search, max(1, min(30, n)))
        info = {"candidates": cands}
        sheet = await images.candidate_sheet(cands[:16]) if cands else None
        if not sheet:
            return info
        info["note"] = ("The picture below shows the candidates numbered in the order of this list (1 = the first). "
                        "Look at them before choosing — the search matches file names, so some will be off-topic.")
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(info, ensure_ascii=False)),
                                       ImageContent(type="image", data=base64.b64encode(sheet).decode(), mimeType="image/jpeg")],
                              structuredContent=info)
    if prompt:
        _no_ai_pictures({"generate": prompt})
    raise ValueError("Give stock_search words for free stock photo candidates.")


# ============================================================
# Video
# ============================================================


async def _stock_videos(words: str, orientation: Optional[str] = None):
    """Stock videó-jelöltek a Pexels-ről, számozott bélyegképekkel (a hívó AI maga látja őket) és a Pexels-hivatkozással."""
    import json
    from mcp.types import CallToolResult, ImageContent, TextContent
    from app.tools import images, stock_video
    try:
        cands = await stock_video.search(words, 12, orientation)
    except stock_video.StockVideoError as e:
        raise ValueError(str(e)) from None
    info = {"query": words, "videos": cands, "attribution": stock_video.ATTRIBUTION,
            "how": 'Put one in a layer: {"type": "fullscreen" | "split" | "pip", "at", "dur", "image": {"stock_video": '
                   '"pexels:<id>"}, "clip": [from, to]?} — or {"stock_video": "words"} and the server takes the first that '
                   "fits the box. Free to use and edit under the Pexels License (pexels.com/license); the videographer is "
                   "credited on the end card. Don't show identifiable people in a bad light or as endorsing anything."}
    sheet = await images.candidate_sheet(cands[:16]) if cands else None
    if not sheet:
        return info
    info["note"] = "The picture below shows the videos' first frames, numbered in the order of this list (1 = the first)."
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(info, ensure_ascii=False)),
                                   ImageContent(type="image", data=base64.b64encode(sheet).decode(), mimeType="image/jpeg")],
                          structuredContent=info)


@mcp.tool()
@linked
async def video(
    action: str = "make",
    text: Optional[str] = None,
    url: Optional[str] = None,
    source_file_id: Optional[str] = None,
    keep_wording: bool = False,
    format: str = "vertical",
    duration: Optional[float] = None,
    images: Optional[list] = None,
    pictures: str = "stock",
    music_file_id: Optional[str] = None,
    music: Union[str, dict, None] = None,
    voice_file_id: Optional[str] = None,
    narration: str = "ai",
    narration_voice: Optional[str] = None,
    accent: Optional[str] = None,
    language: Optional[str] = None,
    file_id: Optional[str] = None,
    job_id: Optional[str] = None,
    draft: bool = False,
    ken_burns: str = "some",
    data_file_id: Optional[str] = None,
    changes: Optional[dict] = None,
    deck_file_id: Optional[str] = None,
    after_slide: Optional[int] = None,
    title: Optional[str] = None,
    scenes: Optional[list] = None,
    kicker: Optional[str] = None,
    title_image: Optional[Any] = None,
    end_title: Optional[str] = None,
    end_subtitle: Optional[str] = None,
    scene: Optional[str] = None,
    brand: Optional[str] = None,
    layers: Optional[list] = None,
    alpha: Union[bool, str, None] = None,
    duration_mode: Optional[str] = None,
    camera: Optional[Any] = None,
    subtitles: Optional[Any] = None,
    caption_style: Optional[str] = None,
    transition: Optional[str] = None,
    topic: Optional[str] = None,
    render: bool = True,
    end_card: Optional[Any] = None,
    cut: Optional[Any] = None,
    insert: Optional[Any] = None,
    final: Optional[str] = None,
    preview: Optional[str] = None,
    transcript: Optional[dict] = None,
    scrim: Optional[float] = None,
    wait: Optional[float] = None,
    prompt: Optional[str] = None, vocabulary: Union[list[str], str, None] = None, model: Optional[str] = None,
    force: bool = False, correct: Optional[bool] = None,
    factor: Optional[float] = None,
    ai: Optional[dict] = None,
) -> dict:
    """Short videos with an EDITABLE timeline (edit_url: an After Effects-like editor): made from a text, or
    graphics on the person's OWN footage. Long work returns a job: video(action="status", job_id, wait=30).
    FULL REFERENCE: video(action="schema", topic=…) — make | overlay | layers | graphic | chart | subtitles | edit |
    transcript | audiogram | variants | social | cutout | adjust | ai_clip | avatar | enhance. Read "layers" before
    a first overlay, "graphic" before your own.
    action="make": text / url / source_file_id (keep_wording=true = their own sentences as captions) or your own
      scenes=[{headline, caption, image?, image_query?, chart?, duration?}] → title card, scenes, captions, end card,
      MP4. format vertical|landscape|square; duration (s) + duration_mode fixed|narration.
      AI NARRATION IS ON BY DEFAULT (narration="none" = off); music_file_id = their song.
    action="overlay": file_id = their mp4|mov|webm|m4v (kept as is) + layers=[{"at", "dur"|"until", "type", …}]
      and/or subtitles=[{start, end, text}] | "auto". Types: lower_third · title · chapter · source · stat · quote ·
      chart · graphic · fullscreen · split · pip. text = the source: numbers and quotes
      are checked against it (else "not checked against a source").
    action="edit": file_id + changes={scenes, add, layers: [{"id": "L2", …}], add_layers, …} → a new version.
    action="render": a project again; scene="s3" | "L2": just that scene / layer.
    Also: transcript (what is said) · audiogram (sound → podcast video) · variants (A/B versions of a
    video) · social (posts, hashtags, chapters) · cutout (green screen out) · stock (free footage) · lottie ·
    info (ids) · to_pptx.
    AI video (credits): action="ai_clip" · "avatar" · "enhance" · "estimate".
    alpha=true | "webm" | "both": also a transparent graphics-only file.
    render=false: project only; draft=true: fast; long video: give preview.page_url (preview="mp4": an MP4).
    Every result has a check (status, findings); files(action="preview", file_id, scene=…) shows it.
    """
    from app import jobs
    from app.tools import video as vid
    act = (action or "make").lower()
    if act in ("schema", "help", "reference"):       # a részletes referencia témánként (a leírás rövid — OMLETT 1.4)
        from app.tools import video_schema
        return video_schema.reference(topic)
    if act in ("status", "job") or (act == "info" and job_id):
        if not job_id:
            raise ValueError("status needs job_id")
        return await jobs.wait_status(job_id, wait)              # wait: legfeljebb ennyi mp-ig vár, amíg fut
    if act == "info":
        if not file_id:
            raise ValueError("info needs file_id (a video project or movie)")
        return vid.info(file_id)
    if act == "render":
        from app.routes.video import render_video
        if scene:                                   # egyetlen jelenet gyors renderje (ellenőrzéshez, az egész nélkül)
            from app import jobs as jobs_mod
            from app.tools import video as vmod

            async def work(progress):
                progress(0, 1, "rendering the scene")
                return await vmod.render_scene(file_id or "", scene, draft=True)
            return jobs_mod.start("video", work)
        return await render_video({"file_id": file_id or "", "draft": draft})
    if act == "edit":
        from app.routes.video import edit_video
        return await edit_video({"file_id": file_id or "", "changes": changes or {}, "source": text or "", "alpha": alpha,
                                 "render": render, "draft": draft, "final": final, "preview": preview})
    if act in ("transcript", "subtitles"):           # időbélyeges átirat + .srt (saját felvétel vagy hangfájl)
        from app.routes.video import transcript_video
        return await transcript_video({"file_id": file_id or "", "language": language, "prompt": prompt,
                                       "vocabulary": vocabulary, "model": model, "force": force, "correct": correct,
                                       "script": text or (transcript or {}).get("script")})
    if act in ("cutout", "key", "green_screen", "remove_background"):    # zöld / kék háttér ki (app/tools/video_key.py)
        from app.routes.video import cutout_video
        return await cutout_video({"file_id": file_id or "", "background": (ai or {}).get("background"),
                                   "key": (ai or {}).get("key"), "alpha": alpha})
    if act in ("social", "posts", "metadata"):       # közösségi szövegek: cím, leírás, hashtagek, fejezetek
        from app.tools import social                 # MCP: az ügynök írja (Kommandant 10-22: „az agent irányít”)
        if not file_id:
            raise ValueError('social needs file_id (the video, its project, or a sound file).')
        written = (ai or {}).get("posts")
        if not written:
            return await social.pack(file_id, platforms=(ai or {}).get("platforms"), language=language, notes=text or "")
        return await social.posts(file_id, platforms=(ai or {}).get("platforms"), language=language, notes=text or "",
                                  written=written)
    if act in ("variants", "ab", "a/b"):             # A/B változatok egy projektből (MoneyPrinterTurbo-ötlet)
        from app.routes.video import variants_video
        return await variants_video({"file_id": file_id or "", "changes": changes or {}, "draft": draft})
    if act in ("audiogram", "podcast"):              # hangból videó: borító, hullámforma, cím, szavankénti felirat
        from app.routes.video import audiogram_video
        return await audiogram_video({"file_id": file_id or "", "image": title_image, "format": format, "title": title,
                                      "accent": accent, "style": (ai or {}).get("style"), "language": language,
                                      "caption_style": caption_style, "captions": (ai or {}).get("captions", True),
                                      "render": render, "transcript": transcript, "script": text})
    if act in ("overlay", "footage"):                # a felhasználó felvétele + időkódos rétegek
        from app.routes.video import overlay_video
        return await overlay_video({"file_id": file_id or "", "layers": layers or [], "text": text or "", "title": title,
                                    "accent": accent, "brand": brand, "alpha": alpha, "music": music,
                                    "music_file_id": music_file_id, "camera": camera,
                                    "subtitles": subtitles, "caption_style": caption_style, "language": language,
                                    "render": render, "end_card": end_card, "end_title": end_title, "end_subtitle": end_subtitle,
                                    "cut": cut, "insert": insert, "transcript": transcript, "draft": draft, "final": final,
                                    "preview": preview})
    if act in ("to_pptx", "pptx", "slide"):
        from app.routes.video import video_to_pptx
        return await video_to_pptx({"file_id": file_id or "", "deck_file_id": deck_file_id, "after_slide": after_slide,
                                    "title": title})
    if act in ("lottie", "lottie_search"):          # Lottie-animációk a LottieFiles ingyenes könyvtárából
        from app.tools import lottie
        cands = await lottie.search(text or "", n=10)
        return {"query": text, "animations": [{k: c[k] for k in ("name", "json_url", "thumb_url", "gif_url", "author", "page")}
                                              for c in cands],
                "how": 'Put one in a graphic: {"shape": "lottie", "lottie": {"url": json_url, "credit": …}} — or let the '
                       'server choose: {"shape": "lottie", "lottie": {"search": "words"}}. Free LottieFiles animations '
                       "(Lottie Simple License: commercial use allowed); the author is credited on the end card."}
    if act in ("stock", "stock_video"):              # ingyenes valódi videó bejátszásnak (Pexels — app/tools/stock_video.py)
        return await _stock_videos(text or "", (ai or {}).get("orientation"))
    if act in ("ai_clip", "enhance", "estimate", "avatar"):   # kie.ai — a logika és a referencia: app/tools/ai_video.py
        from app.tools import ai_video
        return await ai_video.mcp(act, file_id=file_id, factor=factor, ai=ai, text=text, duration=duration, draft=draft)
    if act != "make":
        raise ValueError('action: "make" | "overlay" | "transcript" | "edit" | "to_pptx" | "render" | "info" | "status" | '
                         '"lottie" | "stock" | "audiogram" | "variants" | "social" | "cutout" | "schema" (the full '
                         'reference: video(action="schema", topic="layers"))')
    from app.routes.video import make_video
    body = {"mode": "text" if keep_wording else "article", "text": text, "url": url, "source_file_id": source_file_id,
            "format": format, "duration": duration, "images": images or [], "pictures": pictures,
            "music_file_id": music_file_id, "music": music, "voice_file_id": voice_file_id, "accent": accent,
            "language": language, "narration": narration, "narration_voice": narration_voice,
            "ken_burns": ken_burns, "data_file_id": data_file_id, "scenes": scenes, "title": title, "kicker": kicker, "brand": brand,
            "title_image": title_image, "end_title": end_title, "end_subtitle": end_subtitle,
            "layers": layers or [], "alpha": alpha, "duration_mode": duration_mode, "render": render, "scrim": scrim,
            "draft": draft, "transition": transition}
    return await make_video(body)


# ============================================================
# Charts
# ============================================================


@mcp.tool()
@linked
async def generate_chart_image(
    chart_type: str,
    categories: list[str],
    series: list[dict],
    title: Optional[str] = None,
    palette: Optional[list[str]] = None,
    x_label: Optional[str] = None, y_label: Optional[str] = None,
    show_data_labels: bool = False,
    also_svg: bool = False,
) -> dict:
    """Render a chart from data into a PNG via matplotlib (200 DPI default).
    chart_type ∈ {column,bar,line,line_markers,area,pie,doughnut,scatter}.
    Pass also_svg=true to ALSO produce a vector SVG copy (svg_file_id).
    Returns the PNG file_id, plus svg_file_id if also_svg."""
    return await chart_image.generate_chart_image(
        chart_type, categories, series,
        title=title, palette=palette,
        x_label=x_label, y_label=y_label,
        show_data_labels=show_data_labels,
        also_svg=also_svg,
    )


@mcp.tool()
@linked
async def chart_redraw(
    image_file_id: str,
    palette: Optional[list[str]] = None,
    brand: Optional[str] = None,
    chart_type_override: Optional[str] = None,
    title_override: Optional[str] = None,
    also_svg: bool = False,
) -> dict:
    """Read an existing chart from an image via AI vision (extracts
    type, axes, categories, series, values), and re-render via matplotlib
    with a new palette or brand (the person's saved brand by name, or "mine"; palette = hex colours wins).
    Returns new image_file_id. Pass also_svg=true
    for a vector copy (use with insert_image's svg_file_id for vector
    charts in DOCX/PDF)."""
    return await chart_redraw_mod.chart_redraw(
        image_file_id,
        palette=palette, brand=brand,
        chart_type_override=chart_type_override,
        title_override=title_override,
        also_svg=also_svg,
    )


# --- Tool-annotációk (MCP ToolAnnotations) ---
# A ChatGPT (Apps SDK) mindhármat KÖTELEZŐNEK veszi; ha hiányzik, a szabvány alapértéke él: openWorld=true,
# destructive=true — vagyis „nyilvános külső világba ír, felülír”. 10-13: a ChatGPT jóváhagyó-ellenőrzése ezért
# nem engedte a tanulmányt a Studióba küldeni („külső szolgáltatásnak továbbítás”). A valóság: a fájlok a
# felhasználó SAJÁT, privát munkaterületére mennek, minden módosítás ÚJ változat (az eredeti megmarad).
# openWorld=true CSAK ott, ahol az eszköz tényleg a nyilvános netre nyúl (URL letöltése, stockkép-/Lottie-/térkép-
# keresés, cikk-URL) — az OpenAI definíciója szerint egy privát fiók nem „open world” attól, hogy külső szerveren fut.
_READ_ONLY = {"extract", "ocr_image", "describe_image", "extract_table_from_image", "validate_document", "catalog", "units"}
_OPEN_WORLD = {"upload_from_url", "pptx_build", "design", "insert_image", "generate_image", "video", "photo_edit", "facts",
               "transfer", "jobs", "convert"}


from app import mcp_ext  # noqa: E402,F401  (csoportosított bővítő eszközök: file_tools, transfer, jobs, catalog, units)


def _annotate_tools() -> None:
    from mcp.types import ToolAnnotations
    for t in mcp._tool_manager.list_tools():
        t.annotations = ToolAnnotations(readOnlyHint=t.name in _READ_ONLY, destructiveHint=False,
                                        openWorldHint=t.name in _OPEN_WORLD)
        if t.name == "video":          # a behúzás nélkül: a kliensek (claude.ai) a hosszú leírást levágják (OMLETT 1.4)
            import inspect
            t.description = inspect.cleandoc(t.description or "")


_annotate_tools()


# --- Plumbing ---


_app_ref: FastAPI | None = None


def _pool():
    if _app_ref is None or not hasattr(_app_ref.state, "pool"):
        raise RuntimeError("Worker pool not initialized")
    return _app_ref.state.pool


def mount_mcp(app: FastAPI):
    """Mount the MCP streamable-HTTP endpoint at /mcp."""
    global _app_ref
    _app_ref = app

    mcp_app = mcp.streamable_http_app()
    # Hitelesítés: app/auth.py (MCP-kulcs Bearer-ben vagy ?key=-ben).
    app.mount("/mcp", mcp_app)
    log.info("MCP endpoint mounted at /mcp")
