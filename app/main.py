"""Local web app. Binds to 127.0.0.1 only."""
from __future__ import annotations

import csv
import io
import asyncio
import json
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import __version__, backup, filters, store
from . import companies as C
from .adapters import PLATFORM, language_copy, search_link
from .classify import rules
from .scan import scanner

STATIC = Path(__file__).parent / "static"
MARKS = {"", "saved", "applied", "hidden"}
OUTCOMES = {"", "offer", "rejected", "withdrawn"}  # '' while an application is still open
NOTES_LIMIT = 10000
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class Guard:
    """Keeps other websites out of a localhost app: Host allow-list (DNS rebinding), and a custom
    header plus same-origin check on anything that changes state (CSRF)."""

    def __init__(self, app):
        self.app = app
        # 127.0.0.1/localhost always; more names (and a LAN address) only if config/settings.json lists them
        self.allowed = {"127.0.0.1", "localhost", *(h.lower() for h in store.settings().get("allowed_hosts", []))}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        h = {k.decode().lower(): v.decode("latin-1") for k, v in scope["headers"]}
        host = re.sub(r":\d+$", "", h.get("host", "")).lower()
        bad = None
        if host not in self.allowed:
            bad = (421, "Open this app at http://127.0.0.1")
        elif scope["method"] not in ("GET", "HEAD"):
            origin = h.get("origin")
            if h.get("x-app") != "pinpoint" or (origin and urlsplit(origin).netloc != h.get("host")):
                bad = (403, "Cross-site request refused")
        if bad:
            return await JSONResponse({"error": bad[1]}, bad[0])(scope, receive, send)

        async def send_with_headers(msg):
            if msg["type"] == "http.response.start":
                msg["headers"] = [*msg.get("headers", []), (b"content-security-policy", CSP.encode()),
                                  (b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"),
                                  (b"cache-control", b"no-store")]
            await send(msg)

        await self.app(scope, receive, send_with_headers)


def lookup(removed: bool = True) -> dict[int, dict]:
    """Company by id. Removed companies are included by default: their saved and applied jobs still need a name."""
    return {c["id"]: c for c in store.companies(removed=removed)}


# A few companies are read through a subsidiary's own job site (Berkshire Hathaway through GEICO, for one). Those
# sources carry a "brand", and a posting from that site is shown as that subsidiary, part of the parent company.
BRANDS = {c["id"]: {urlsplit(s.get("base") or "https://" + s["host"]).hostname: s["brand"] for s in c["sources"] if s.get("brand") and (s.get("host") or s.get("base"))}
          for c in store.builtin()}


def employer(company_id: int, url: str) -> str | None:
    b = BRANDS.get(company_id)
    return b.get(urlsplit(url).hostname or "") if b else None


def job_dict(r, full: bool = False, by: dict | None = None) -> dict:
    c = (by if by is not None else lookup()).get(r["company_id"], {"name": "?"})
    d = {"id": r["id"], "company": c["name"], "employer": employer(r["company_id"], r["url"]), "company_id": r["company_id"], "title": r["title"], "url": r["url"],
         "platform": r["platform"], "categories": json.loads(r["categories"]), "mode": r["work_mode"], "why": r["work_mode_why"],
         "locations": json.loads(r["locations"]), "countries": json.loads(r["countries"]), "posted": (r["posted"] or "")[:10] or None, "posted_over": (r["posted"] or "").endswith("~"), "salary": r["salary"],
         "first_seen": r["first_seen"], "first_scan": r["first_scan"], "last_seen": r["last_seen"], "active": r["active"],
         "detailed": r["detailed"], "mark": r["mark"],
         "applied_on": r["applied_on"], "contacted": bool(r["contacted"]), "interview": bool(r["interview"]), "outcome": r["outcome"], "notes": r["notes"], "followed_up": r["followed_up"]}
    if full:
        d["description"] = r["description"]
    return d


def jobs(_req: Request):
    with store.db() as con:
        # a company left out of scans, or removed, isn't read any more, so its jobs would go stale: show only the ones marked
        rows = con.execute("SELECT * FROM jobs WHERE active=1 AND matched=1 AND company_id NOT IN (SELECT company_id FROM boards WHERE skip=1)"
                           " AND company_id NOT IN (SELECT id FROM added_companies WHERE removed=1) OR mark IN ('saved','applied')").fetchall()
        scans = con.execute("SELECT * FROM scans WHERE finished IS NOT NULL AND scope NOT IN ('one','unreachable') ORDER BY id DESC").fetchall()
    last, first = (dict(scans[0]), scans[-1]["id"]) if scans else (None, None)
    # "new" means it hasn't been on your screen yet. After the very first scan that is everything, so nothing is flagged
    new = lambda r: bool(not r["seen"] and first is not None and (r["first_scan"] or 0) > first)  # noqa: E731
    by = lookup()
    return JSONResponse({"jobs": [{**job_dict(r, by=by), "new": new(r)} for r in rows], "last_scan": last, "categories": [{"id": c["id"], "label": c["label"], "shown": c["shown"]} for c in rules().cats]})


async def seen(req: Request):
    """Remember which postings have been on screen, so they stop counting as new. seen=false takes that back."""
    d = await body(req)
    ids = d.get("ids")
    if not isinstance(ids, list) or len(ids) > 50000 or not all(type(i) is int for i in ids) or not isinstance(d.get("seen", True), bool):
        raise HTTPException(400, "Expected a list of job ids")
    with store.db() as con:
        con.executemany("UPDATE jobs SET seen=? WHERE id=?", [(int(d.get("seen", True)), i) for i in ids])
    return JSONResponse({"ok": True})


def search(req: Request):
    """Ids of postings whose title or description holds every word. With applied=1, only among jobs you applied to."""
    words = req.query_params.get("q", "").split()[:8]
    if not words:
        return JSONResponse({"ids": []})
    esc = [w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") for w in words]
    where = ("mark='applied' AND " if req.query_params.get("applied") == "1" else "") + " AND ".join("(title || ' ' || description) LIKE ? ESCAPE '\\'" for _ in esc)
    with store.db() as con:
        return JSONResponse({"ids": [r[0] for r in con.execute(f"SELECT id FROM jobs WHERE {where}", [f"%{w}%" for w in esc])]})


def job(req: Request):
    with store.db() as con:
        r = con.execute("SELECT * FROM jobs WHERE id=?", (req.path_params["id"],)).fetchone()
    if not r:
        raise HTTPException(404, "No such job")
    return JSONResponse(job_dict(r, True))


async def body(req: Request) -> dict:
    try:
        d = await req.json()
    except ValueError:
        d = None
    if not isinstance(d, dict):
        raise HTTPException(400, "Expected a JSON object")
    return d


def set_mark(con, job_id: int, value: str) -> str | None:
    """Mark one job and return its application date. The first time a job is marked applied, today becomes that date.
    Unmarking keeps the date, answers and notes, so marking it again by mistake loses nothing."""
    if not isinstance(value, str) or value not in MARKS:
        raise HTTPException(400, "Unknown mark")
    n = con.execute("UPDATE jobs SET mark=?, seen=1, applied_on=CASE WHEN ?='applied' THEN COALESCE(applied_on, ?) ELSE applied_on END WHERE id=?",
                    (value, value, date.today().isoformat(), job_id)).rowcount
    if not n:
        raise HTTPException(404, "No such job")
    backup.touch()
    return con.execute("SELECT applied_on FROM jobs WHERE id=?", (job_id,)).fetchone()[0]


async def mark(req: Request):
    value = (await body(req)).get("mark", "")
    with store.db() as con:
        return JSONResponse({"ok": True, "applied_on": set_mark(con, req.path_params["id"], value)})


async def mark_many(req: Request):
    """Mark several jobs, all or none: {jobs: [{id, mark}]}. Undo also sends the application date each one had."""
    todo = (await body(req)).get("jobs")
    if not isinstance(todo, list) or not 0 < len(todo) <= 5000 or not all(isinstance(x, dict) and type(x.get("id")) is int for x in todo):
        raise HTTPException(400, "Expected a list of jobs")
    out = {}
    with store.db() as con:
        for x in todo:
            out[x["id"]] = set_mark(con, x["id"], x.get("mark"))
            if "applied_on" in x:
                out[x["id"]] = a_date(x["applied_on"])
                con.execute("UPDATE jobs SET applied_on=? WHERE id=?", (out[x["id"]], x["id"]))
    return JSONResponse({"ok": True, "applied_on": out})


def a_date(v) -> str | None:
    """A real calendar date written like 2026-12-16, or None."""
    try:
        return v if isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) and date.fromisoformat(v) else None
    except ValueError:
        return None


async def application(req: Request):
    """Change an application: its date, whether the company got in touch or offered an interview, how it ended, the
    date you followed up, or your notes."""
    d = await body(req)
    f = {}
    for k in ("applied_on", "followed_up"):
        if k in d:
            if d[k] is not None and not a_date(d[k]):
                raise HTTPException(400, "Use a date like 2026-12-16")
            f[k] = d[k]
    if "outcome" in d:
        if not isinstance(d["outcome"], str) or d["outcome"] not in OUTCOMES:
            raise HTTPException(400, "Unknown status")
        f["outcome"] = d["outcome"]
    if "notes" in d:
        if not isinstance(d["notes"], str) or len(d["notes"]) > NOTES_LIMIT:
            raise HTTPException(400, f"Notes can be up to {NOTES_LIMIT:,} characters")
        f["notes"] = d["notes"].strip()
    for k in ("contacted", "interview"):
        if k in d:
            if not isinstance(d[k], bool):
                raise HTTPException(400, f"{k} must be true or false")
            f[k] = int(d[k])
    if not f:
        raise HTTPException(400, "Nothing to change")
    with store.db() as con:
        n = con.execute(f"UPDATE jobs SET {','.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), req.path_params["id"])).rowcount
    if not n:
        raise HTTPException(404, "No such job")
    backup.touch()
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- search links and where to look

AREAS = {  # where to look: any mix of these, or none of them for the whole world. Countries are spelled as in classify.py
    "us": ["United States"],
    "ca": ["Canada"],
    "eu": ["Austria", "Belgium", "Bulgaria", "Croatia", "Cyprus", "Czechia", "Denmark", "Estonia", "Finland", "France", "Germany", "Greece",
           "Hungary", "Iceland", "Ireland", "Italy", "Latvia", "Lithuania", "Luxembourg", "Malta", "Moldova", "Netherlands", "North Macedonia",
           "Norway", "Poland", "Portugal", "Romania", "Serbia", "Slovakia", "Slovenia", "Spain", "Sweden", "Switzerland", "Ukraine", "United Kingdom"],
}
GENERAL = {"region": ["us"], "links": [{"label": "Vulnerability", "term": "vulnerability management"}, {"label": "AppSec", "term": "application security"},
                     {"label": "GRC", "term": "governance risk compliance"}, {"label": "Incident response", "term": "incident response"},
                     {"label": "Threat hunting", "term": "threat hunting"}]}
LINK_LIMIT, LABEL_LIMIT, TERM_LIMIT = 8, 20, 60


def general() -> dict:
    """Where to look for jobs, and the searches each company gets a link to on the Companies tab."""
    with store.db() as con:
        saved = store.pref(con, "general", {})
    region = saved.get("region")
    region = {"us": ["us"], "world": []}.get(region) if isinstance(region, str) else region  # saved before 1.4.0, when it was one or the other
    return {"region": [a for a in AREAS if a in region] if isinstance(region, list) else GENERAL["region"],
            "links": saved["links"] if isinstance(saved.get("links"), list) else GENERAL["links"]}  # an older save also held an app name: ignored


def general_get(_req: Request):
    return JSONResponse({**general(), "defaults": GENERAL, "areas": AREAS})


async def general_set(req: Request):
    d = await body(req)
    tidy = lambda v: re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]+", " ", v)).strip() if isinstance(v, str) else None  # noqa: E731
    now = general()
    region, links = d.get("region", now["region"]), d.get("links", now["links"])
    if not isinstance(region, list) or not all(isinstance(a, str) and a in AREAS for a in region):
        raise HTTPException(400, "Choose from the USA, Canada and Europe, or none of them for the whole world")
    if not isinstance(links, list) or len(links) > LINK_LIMIT:
        raise HTTPException(400, f"Use up to {LINK_LIMIT} search links")
    out, seen = [], set()
    for x in links:
        label, term = (tidy(x.get(k)) if isinstance(x, dict) else None for k in ("label", "term"))
        if not label or len(label) > LABEL_LIMIT:
            raise HTTPException(400, f"Give each link a short name, up to {LABEL_LIMIT} characters")
        if not term or len(term) > TERM_LIMIT or len(re.findall(r"[^\W_]", term)) < 2 or re.search(r"[^\w\s&+#./'’-]", term):
            raise HTTPException(400, f"“{(term or '')[:30]}”: use 2 to {TERM_LIMIT} letters, numbers, spaces and & + # . / - '")
        if label.lower() in seen:
            raise HTTPException(400, f"There are two links called “{label}”")
        seen.add(label.lower())
        out.append({"label": label, "term": term})
    with store.db() as con:
        store.set_pref(con, "general", {"region": region, "links": out})
    return JSONResponse({**general(), "defaults": GENERAL, "areas": AREAS})


async def reset_all(req: Request):
    """Put every setting on the Search settings tab back to how the app came. The search settings are saved as a new
    version, so the one before can still be loaded from the history. Scan lists go only when asked for; the Companies
    tab, jobs and their marks are never touched."""
    d = await body(req)
    if not isinstance(d.get("lists"), bool):
        raise HTTPException(400, "Say whether to delete the scan lists too")
    done = await run_in_threadpool(lambda: filters.save(filters.snapshot()["defaults"], rules().rev))
    with store.db() as con:
        store.set_pref(con, "scan_every_hours", 0)
        con.execute("DELETE FROM prefs WHERE key='general'")
        if d["lists"]:
            con.execute("DELETE FROM prefs WHERE key='scan_lists'")
    return JSONResponse({"ok": True, "added": done["added"], "removed": done["removed"], "rescan": done["rescan"]})


def links_for(c: dict, b: dict, searches: list[dict] | None = None) -> list[dict]:
    """Pre-filled searches on the company's own site, for checking by hand."""
    searches = general()["links"] if searches is None else searches
    src = json.loads(b["source"]) if b.get("source") else None
    if not src or src.get("ats") in ("sitemap", "links", "auto"):
        src = next((s for s in c["sources"] if s["ats"] not in ("auto", "sitemap", "links")), src)
    out = []
    if src and src.get("ats") not in ("sitemap", "links", "auto"):
        for x in searches:
            label, term = x["label"], x["term"]
            u = search_link(src, term)
            if u and u not in [x["url"] for x in out]:
                out.append({"label": label, "url": u})
        if len(out) == 1:
            out[0]["label"] = "Job board"
    page = b.get("user_url") or b.get("careers_page") or next((s["url"] for s in c["sources"] if s.get("ats") == "auto" and s.get("url")), None)
    if page and page.startswith("https://"):
        out.append({"label": "Careers page", "url": page.replace("{q}", "")})
    if not out:
        q = quote(f'{c["name"]} careers' + (f' "{searches[0]["term"]}"' if searches else ""))
        out.append({"label": "Web search", "url": f"https://www.google.com/search?q={q}"})
    return out


def coverage(_req: Request):
    with store.db() as con:
        boards = {r["company_id"]: dict(r) for r in con.execute("SELECT * FROM boards")}
        counts = {r[0]: r[1] for r in con.execute("SELECT company_id, COUNT(*) FROM jobs WHERE active=1 AND matched=1 GROUP BY company_id")}
    out, searches = [], general()["links"]
    for c in store.companies():
        b = boards.get(c["id"], {})
        first = next((s for s in c["sources"] if s["ats"] != "auto"), c["sources"][0])
        out.append({"id": c["id"], "name": c["name"], "group": c["group"], "added": c["added"], "domain": c["domain"], "status": b.get("status") or "never", "message": b.get("message") or "",
                    "platform": b.get("platform") or PLATFORM[first["ats"]], "jobs": counts.get(c["id"], 0), "checked_at": b.get("checked_at"),
                    "user_url": b.get("user_url"), "links": links_for(c, b, searches), "skip": bool(b.get("skip")),
                    "fails": b.get("fails") or 0, "fail_log": json.loads(b.get("fail_log") or "[]")})
    return JSONResponse({"companies": out, "unreachable_after": store.UNREACHABLE})


async def set_source(req: Request):
    cid = req.path_params["id"]
    if cid not in lookup(removed=False):
        raise HTTPException(404, "No such company")
    url = str((await body(req)).get("url") or "").strip()
    if url:
        url = url if "://" in url else "https://" + url
        p = urlsplit(url)
        if p.scheme != "https" or not p.hostname or "." not in p.hostname or len(url) > 500:
            raise HTTPException(400, "Enter the full https:// address of the careers page")
    with store.db() as con:
        # another address is a fresh start, so failures at the old one no longer count
        store.save_board(con, cid, user_url=url or None, discovered=None, discovered_at=None, careers_page=None, fails=0, fail_log=None)
    return JSONResponse({"ok": True})


async def set_skip(req: Request):
    """Leave companies out of scans, or put them back."""
    d = await body(req)
    ids = d.get("ids")
    known = lookup(removed=False)
    if not isinstance(ids, list) or not isinstance(d.get("skip"), bool) or not all(isinstance(i, int) and i in known for i in ids):
        raise HTTPException(400, "Expected company ids and skip: true or false")
    with store.db() as con:
        for i in dict.fromkeys(ids):
            store.save_board(con, i, skip=int(d["skip"]))
    return JSONResponse({"ok": True})


async def clear_failures(req: Request):
    """Take companies off the failing and unreachable lists: the count starts again at zero and normal scans include them."""
    ids = (await body(req)).get("ids")
    known = lookup(removed=False)
    if not isinstance(ids, list) or not ids or not all(type(i) is int and i in known for i in ids):
        raise HTTPException(400, "Expected company ids")
    with store.db() as con:
        for i in dict.fromkeys(ids):
            store.save_board(con, i, fails=0, fail_log=None)
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- adding your own companies

ADDED_LIMIT = 3000


async def _checked(req: Request) -> list[dict]:
    text = (await filter_body(req)).get("text")
    rows, problem = C.parse(text if isinstance(text, str) else "")
    if problem:
        raise HTTPException(400, problem)
    return C.check(rows, store.companies())


async def companies_check(req: Request):
    """What adding this list would do, row by row, before anything is added."""
    rows = await _checked(req)
    return JSONResponse({"rows": rows, "counts": {k: sum(r["status"] == k for r in rows) for k in ("new", "listed", "repeat", "problem")}})


async def companies_add(req: Request):
    """Add the new companies in the list. The list is checked again here, so only what the check allows goes in."""
    rows = await _checked(req)
    new = [r for r in rows if r["status"] == "new"]
    if not new:
        raise HTTPException(400, "There are no new companies in that list")
    with store.db() as con:
        have = len(store.added(con))
        if have + len(new) > ADDED_LIMIT:
            raise HTTPException(400, f"That would make {have + len(new):,} added companies. The limit is {ADDED_LIMIT:,}.")
        store.add_companies(con, new)
    backup.touch()
    return JSONResponse({"added": len(new), "skipped": len(rows) - len(new)})


async def companies_remove(req: Request):
    """Remove a company you added. Jobs you saved or applied to there stay; the rest stop showing."""
    cid = (await body(req)).get("id")
    with store.db() as con:
        if type(cid) is not int or not con.execute("SELECT 1 FROM added_companies WHERE id=? AND removed=0", (cid,)).fetchone():
            raise HTTPException(404, "Only companies you added can be removed")
        con.execute("UPDATE added_companies SET removed=1 WHERE id=?", (cid,))
        lists = store.pref(con, "scan_lists", [])
        kept = [dict(x, companies=[i for i in x["companies"] if i != cid]) for x in lists]
        store.set_pref(con, "scan_lists", [x for x in kept if x["companies"]])
    backup.touch()
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- backup of your marks and applications

BACKUP_KIND, OLD_KINDS, BACKUP_LIMIT = backup.KIND, {"f500-job-marks"}, 30 * 1024 * 1024


def marks_backup(_req: Request):
    """Every job you saved, applied to or hid, and the companies you added, with enough to bring them back into a
    fresh copy of the app."""
    with store.db() as con:
        return JSONResponse(backup.collect(con))


def marks_backups(_req: Request):
    """The backups the app made by itself."""
    return JSONResponse({"folder": "data/backups" if store.DB.parent.name == "data" else str(backup.folder()), "files": backup.listing()})


async def marks_restore(req: Request):
    d = await filter_body(req, BACKUP_LIMIT, "a backup")
    if "name" in d and "kind" not in d:  # one the app made by itself
        d = backup.load(d["name"])
        if d is None:
            raise HTTPException(404, "That backup is no longer there, or can't be read")
    return JSONResponse(await run_in_threadpool(restore, d))


def restore(d: dict) -> dict:
    """Put marks and applications from a backup back. A job already here keeps its scanned details and gets the
    backup's mark and answers; one that isn't is added from the backup. Marks made since stay, and what is there now
    is saved to a file first, so a restore can itself be undone."""
    if (d.get("kind") != BACKUP_KIND and d.get("kind") not in OLD_KINDS) or not isinstance(d.get("jobs"), list):
        raise HTTPException(400, "That isn't a backup from the Applied tab")
    # Companies you added get other ids in another copy of the app: match each by its website, adding it if missing
    ids: dict[int, int] = {}
    with store.db() as con:
        here = {C.registrable(x["domain"]): x["id"] for x in store.companies(con, removed=True)}
        for c in (d["companies"][:5000] if isinstance(d.get("companies"), list) else []):
            if not isinstance(c, dict) or not isinstance(c.get("id"), int):
                continue
            row = C.check([{"line": 0, "name": str(c.get("name") or ""), "website": str(c.get("website") or ""),
                            "careers_page": str(c.get("careers_page") or ""), "group": str(c.get("group") or "")}], [])[0]
            if row["status"] == "problem":
                continue
            if row["domain"] not in here:
                store.add_companies(con, [row])
                here[row["domain"]] = con.execute("SELECT id FROM added_companies WHERE domain=?", (row["domain"],)).fetchone()[0]
                if c.get("removed") is True:
                    con.execute("UPDATE added_companies SET removed=1 WHERE id=?", (here[row["domain"]],))
            ids[c["id"]] = here[row["domain"]]
    known = lookup()
    good = []
    for j in d["jobs"][:20000]:
        if isinstance(j, dict) and isinstance(j.get("company_id"), int) and j["company_id"] >= store.ADDED_FROM:
            j = {**j, "company_id": ids.get(j["company_id"], -1)}  # an added company not in the backup can't be matched
        if not isinstance(j, dict) or j.get("company_id") not in known or not isinstance(j.get("ext_key"), str) or not j["ext_key"] \
                or j.get("mark") not in MARKS - {""} or not isinstance(j.get("title"), str) or not str(j.get("url") or "").startswith("https://"):
            continue
        text = lambda k, n: j[k][:n] if isinstance(j.get(k), str) else ""  # noqa: B023, E731
        good.append({"company_id": j["company_id"], "ext_key": j["ext_key"][:300], "platform": str(j.get("platform") or "")[:60], "title": j["title"][:300],
                     "url": j["url"][:2000], "mark": j["mark"], "applied_on": a_date(j.get("applied_on")), "followed_up": a_date(j.get("followed_up")), "contacted": int(j.get("contacted") is True),
                     "interview": int(j.get("interview") is True), "active": int(j.get("active") is True),
                     "posted": j["posted"][:11] if isinstance(j.get("posted"), str) else None,
                     "outcome": j["outcome"] if j.get("outcome") in OUTCOMES else "", "notes": text("notes", NOTES_LIMIT),
                     "salary": text("salary", 300) or None, "description": text("description", 20000),
                     "locations": json.dumps([str(x)[:200] for x in j["locations"][:50]] if isinstance(j.get("locations"), list) else [], ensure_ascii=False)})
    if not good:
        raise HTTPException(400, "Nothing in that file could be restored")
    added = updated = 0
    t = store.now()
    with store.db() as con:
        backup.write(con, before="restore")
        for g in good:
            # a backup without a note (an older one, say) never wipes a note that is here
            n = con.execute("""UPDATE jobs SET mark=:mark, applied_on=COALESCE(:applied_on, applied_on), contacted=:contacted, interview=:interview,
                               followed_up=COALESCE(:followed_up, followed_up), outcome=CASE WHEN :outcome='' THEN outcome ELSE :outcome END,
                               notes=CASE WHEN :notes='' THEN notes ELSE :notes END,
                               description=CASE WHEN description='' THEN :description ELSE description END
                               WHERE company_id=:company_id AND ext_key=:ext_key""", g).rowcount
            if n:
                updated += 1
                continue
            con.execute("""INSERT INTO jobs(company_id,ext_key,platform,title,url,categories,work_mode,work_mode_why,locations,countries,raw_locations,
                           posted,first_seen,last_seen,active,matched,mark,applied_on,contacted,interview,followed_up,outcome,notes,salary,description,seen)
                           VALUES(:company_id,:ext_key,:platform,:title,:url,'[]','unknown','',:locations,'[]','[]',:posted,:t,:t,:active,0,:mark,
                           :applied_on,:contacted,:interview,:followed_up,:outcome,:notes,:salary,:description,1)""", {**g, "t": t})
            added += 1
    backup.touch()
    return {"ok": True, "updated": updated, "added": added, "skipped": len(d["jobs"]) - len(good)}


# ---------------------------------------------------------------- scan schedule

# hours between automatic scans; 0 means only when you press Scan. Nothing shorter than 4 hours: with many people
# running this app, hourly scans of 500 career sites are how sites come to block it for everyone.
EVERY = (0, 4, 8, 12, 24)


def _utc(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def schedule() -> dict:
    """How often scans run by themselves, and when the next one is due. The clock starts when the last scan of many
    companies ended, whoever started it, so a long scan is never followed straight away by another. Scans of a single
    company or of one of your lists don't count, so they never push the full scan back."""
    with store.db() as con:
        hours = store.pref(con, "scan_every_hours", 0)
        r = con.execute("SELECT finished FROM scans WHERE finished IS NOT NULL AND scope NOT IN ('one','details','list','unreachable') ORDER BY finished DESC LIMIT 1").fetchone()
    if hours not in EVERY:  # saved by an earlier version that offered "every hour"
        hours = next((h for h in EVERY if h >= hours), EVERY[-1]) if isinstance(hours, int) and hours > 0 else 0
    last = _utc(r[0]) if r else None
    nxt = None if not hours else (last + timedelta(hours=hours) if last else datetime.now(timezone.utc))
    fmt = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ") if d else None  # noqa: E731
    return {"hours": hours, "choices": list(EVERY), "last": fmt(last), "next": fmt(nxt)}


def run_if_due(now: datetime | None = None) -> bool:
    """Start the scheduled scan of every company not left out, if it is due and nothing else is scanning."""
    s = schedule()
    if not s["next"] or scanner.running or _utc(s["next"]) > (now or datetime.now(timezone.utc)):
        return False
    with store.db() as con:
        out = store.passed_over(con)
    return scanner.start([c for c in store.companies() if c["id"] not in out], "auto")


async def ticker():
    while True:
        try:
            run_if_due()
        except Exception as e:  # the schedule must never take the app down
            print(f"Scheduled scan didn't start: {e}")
        try:
            await run_in_threadpool(backup.keep_up)
        except Exception as e:
            print(f"Couldn't save a backup of your marks: {e}")
        await asyncio.sleep(30)


def version(_req: Request):
    return JSONResponse({"app": "pinpoint", "version": __version__})


def schedule_get(_req: Request):
    return JSONResponse(schedule())


async def schedule_set(req: Request):
    hours = (await body(req)).get("hours")
    if type(hours) is not int or hours not in EVERY:
        raise HTTPException(400, f"Choose one of {', '.join(map(str, EVERY))} hours")
    with store.db() as con:
        store.set_pref(con, "scan_every_hours", hours)
    return JSONResponse(schedule())


# ---------------------------------------------------------------- scan lists

LIST_LIMIT, NAME_LIMIT = 30, 60


def scan_lists() -> list[dict]:
    """Named groups of companies to scan together: [{id, name, companies: [company ids]}]."""
    with store.db() as con:
        return store.pref(con, "scan_lists", [])


def lists_get(_req: Request):
    return JSONResponse({"lists": scan_lists()})


async def lists_save(req: Request):
    """Create a list (no id) or replace one (its id)."""
    d = await body(req)
    name = re.sub(r"\s+", " ", str(d.get("name") or "")).strip()
    ids, lid = d.get("companies"), d.get("id")
    if not name or len(name) > NAME_LIMIT:
        raise HTTPException(400, f"Give the list a name of up to {NAME_LIMIT} characters")
    known = lookup(removed=False)
    if not isinstance(ids, list) or not ids or not all(type(i) is int and i in known for i in ids):
        raise HTTPException(400, "Pick at least one company")
    if lid is not None and not isinstance(lid, str):
        raise HTTPException(400, "Bad list id")
    with store.db() as con:
        lists = store.pref(con, "scan_lists", [])
        if any(x["name"].lower() == name.lower() and x["id"] != lid for x in lists):
            raise HTTPException(400, f"There is already a list called “{name}”")
        entry = {"id": lid, "name": name, "companies": sorted(set(ids), key=lambda i: known[i]["name"].lower())}
        if lid is None:
            if len(lists) >= LIST_LIMIT:
                raise HTTPException(400, f"The limit is {LIST_LIMIT} lists")
            entry["id"] = secrets.token_hex(4)
            lists.append(entry)
        else:
            at = next((n for n, x in enumerate(lists) if x["id"] == lid), None)
            if at is None:
                raise HTTPException(404, "That scan list no longer exists")
            lists[at] = entry
        store.set_pref(con, "scan_lists", lists)
    return JSONResponse({"lists": lists, "id": entry["id"]})


async def lists_delete(req: Request):
    lid = (await body(req)).get("id")
    with store.db() as con:
        lists = store.pref(con, "scan_lists", [])
        store.set_pref(con, "scan_lists", [x for x in lists if x["id"] != lid])
    return JSONResponse({"lists": scan_lists()})


def scan_status(_req: Request):
    return JSONResponse(scanner.snapshot())


async def scan_start(req: Request):
    d = await body(req)
    scope, cos = d.get("scope"), store.companies()
    by = {c["id"]: c for c in cos}
    if scope == "all":
        todo = cos
    elif scope == "group" and isinstance(d.get("group"), str):
        todo = [c for c in cos if c["group"] == d["group"]]
        if not todo:
            raise HTTPException(404, "No companies are in that group any more")
    elif scope == "unread":
        with store.db() as con:
            ok = {r[0] for r in con.execute("SELECT company_id FROM boards WHERE status IN ('ok','partial','manual')")}
        todo = [c for c in cos if c["id"] not in ok]
    elif scope == "details":  # companies with jobs a filter change brought in, whose descriptions haven't been read
        with store.db() as con:
            want = {r[0] for r in con.execute("SELECT DISTINCT company_id FROM jobs WHERE active=1 AND matched=1 AND detailed=0")}
        todo = [c for c in cos if c["id"] in want]
    elif scope == "unreachable":  # try the ones that kept failing again
        with store.db() as con:
            want = store.unreachable(con)
        todo = [c for c in cos if c["id"] in want]
        if not todo:
            raise HTTPException(400, "No company is on the unreachable list")
    elif scope == "one" and isinstance(d.get("id"), int):
        todo = [by[d["id"]]] if d["id"] in by else []
    elif scope == "list" and isinstance(d.get("id"), str):
        found = next((x for x in scan_lists() if x["id"] == d["id"]), None)
        if not found:
            raise HTTPException(404, "That scan list no longer exists")
        todo = [by[i] for i in found["companies"] if i in by]
    else:
        raise HTTPException(400, "Unknown scope")
    if scope != "one":  # scanning a single company is an explicit request, so it goes ahead either way
        with store.db() as con:
            out = store.left_out(con) if scope == "unreachable" else store.passed_over(con)
        if todo and all(c["id"] in out for c in todo):
            raise HTTPException(400, "Every company in that choice is left out of scans or unreachable. See the Companies tab.")
        todo = [c for c in todo if c["id"] not in out]
    if not todo:
        raise HTTPException(400, "Nothing to scan")
    if not scanner.start(todo, scope):
        raise HTTPException(409, "A scan is already running")
    return JSONResponse(scanner.snapshot())


async def scan_stop(_req: Request):
    scanner.stop()
    return JSONResponse({"ok": True})


def _cell(v) -> str:
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in "=+-@\t\r" and s else s  # no formula execution when opened in a spreadsheet


async def export(req: Request):
    ids = [int(x) for x in (await body(req)).get("ids", []) if isinstance(x, int)][:20000]
    with store.db() as con:
        rows = {r["id"]: r for i in range(0, len(ids), 500) for r in con.execute(
            f"SELECT * FROM jobs WHERE id IN ({','.join('?' * len(ids[i:i + 500]))})", ids[i:i + 500])}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Company", "Title", "Category", "Work mode", "Work mode evidence", "Office locations", "Pay", "Date posted", "First found by this app", "Mark", "Link"])
    by = lookup()
    names = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site", "unknown": "Not stated"}
    for i in ids:
        if i not in rows:
            continue
        d = job_dict(rows[i], by=by)
        w.writerow([_cell(x) for x in (f"{d['employer']} ({d['company']})" if d["employer"] else d["company"], d["title"], "; ".join(rules().labels.get(k, k) for k in d["categories"]), names[d["mode"]],
                                       d["why"], "; ".join(d["locations"]), d["salary"], f"{d['posted']} or earlier" if d["posted_over"] else d["posted"], d["first_seen"][:10], d["mark"], d["url"])])
    return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8")


# ---------------------------------------------------------------- search settings

def names() -> dict[int, str]:
    return {i: c["name"] for i, c in lookup().items()}


async def filter_body(req: Request, limit: int = 512 * 1024, what: str = "a filter file") -> dict:
    raw = bytearray()
    async for chunk in req.stream():
        raw += chunk
        if len(raw) > limit:
            raise HTTPException(413, f"That is too large to be {what}")
    try:
        d = json.loads(bytes(raw))
    except (ValueError, RecursionError):
        d = None
    if not isinstance(d, dict):
        raise HTTPException(400, "Expected a JSON object")
    return d


def filters_get(_req: Request):
    return JSONResponse({**filters.snapshot(), "scanning": scanner.running})


def filters_new(_req: Request):
    return JSONResponse(filters.whats_new())


async def filters_answer(req: Request):
    d = await body(req)
    if not isinstance(d.get("add"), bool):
        raise HTTPException(400, "Say whether to add them")
    try:
        return JSONResponse({**await run_in_threadpool(filters.answer_new, d["add"]), "scanning": scanner.running})
    except filters.Invalid as e:  # no room left: the limits on types and terms
        raise HTTPException(422, str(e)) from None
    except filters.Conflict:
        raise HTTPException(409, "These settings were just saved in another tab. Try again.") from None


async def filters_save(req: Request):
    d = await filter_body(req)
    if not isinstance(d.get("base_rev"), int):
        raise HTTPException(400, "Missing base_rev")
    try:
        done = await run_in_threadpool(filters.save, d.get("doc"), d["base_rev"])
    except filters.Invalid as e:
        return JSONResponse({"error": str(e), "errors": e.errors}, 422)
    except filters.Conflict:
        return JSONResponse({"error": "These settings were saved in another tab after you started editing."}, 409)
    return JSONResponse({**done, **await run_in_threadpool(filters.snapshot), "scanning": scanner.running})


async def filters_preview(req: Request):
    d = await filter_body(req)
    return JSONResponse(await run_in_threadpool(filters.preview, d.get("doc"), names()))


async def filters_try(req: Request):
    """Explain one title under an unsaved document."""
    d = await filter_body(req)
    doc, errs = filters.validate(d.get("doc"))
    if errs:
        return JSONResponse({"errors": errs})
    return JSONResponse({"errors": [], **filters.Rules(doc).explain(str(d.get("title") or "")[:300])})


async def filters_dropped(req: Request):
    d = await filter_body(req)
    return JSONResponse(await run_in_threadpool(filters.dropped, d.get("doc"), str(d.get("q") or "")[:100]))


async def filters_file(req: Request):
    """Check a backup file and hand back a document to review. Saves nothing."""
    try:
        return JSONResponse({"doc": filters.parse_file(await filter_body(req))})
    except filters.Invalid as e:
        return JSONResponse({"error": str(e), "errors": e.errors}, 422)


def filters_version(req: Request):
    try:
        doc = filters.old_version(req.path_params["rev"])
    except (ValueError, filters.Invalid):
        raise HTTPException(422, "That version can't be read any more") from None
    if not doc:
        raise HTTPException(404, "That version is no longer kept")
    return JSONResponse({"doc": doc})


async def index(_req: Request):
    return Response((STATIC / "index.html").read_bytes(), media_type="text/html; charset=utf-8")


async def on_error(_req, exc):
    return JSONResponse({"error": exc.detail}, exc.status_code)


@asynccontextmanager
async def lifespan(_app):
    store.init()
    with store.db() as con:  # a scan cut off by quitting the app
        con.execute("UPDATE scans SET finished=started WHERE finished IS NULL")
        store.fold_copies(con, language_copy)  # once: one copy per posting, not one per language
    filters.activate()
    tick = asyncio.create_task(ticker())
    yield
    tick.cancel()
    scanner.stop()
    if scanner.task:
        try:
            await scanner.task
        except BaseException:
            pass
    try:
        backup.keep_up()  # marks made in the last half minute
    except Exception as e:
        print(f"Couldn't save a backup of your marks: {e}")


app = Starlette(routes=[
    Route("/", index), Route("/api/jobs", jobs), Route("/api/search", search), Route("/api/jobs/{id:int}", job), Route("/api/jobs/{id:int}/mark", mark, methods=["POST"]),
    Route("/api/jobs/{id:int}/application", application, methods=["POST"]), Route("/api/marks", mark_many, methods=["POST"]), Route("/api/seen", seen, methods=["POST"]),
    Route("/api/companies", coverage), Route("/api/companies/{id:int}/source", set_source, methods=["POST"]),
    Route("/api/companies/skip", set_skip, methods=["POST"]), Route("/api/companies/clear-failures", clear_failures, methods=["POST"]),
    Route("/api/companies/check", companies_check, methods=["POST"]), Route("/api/companies/add", companies_add, methods=["POST"]),
    Route("/api/companies/remove", companies_remove, methods=["POST"]),
    Route("/api/schedule", schedule_get), Route("/api/schedule", schedule_set, methods=["POST"]),
    Route("/api/lists", lists_get), Route("/api/lists", lists_save, methods=["POST"]), Route("/api/lists/delete", lists_delete, methods=["POST"]),
    Route("/api/marks/backup", marks_backup), Route("/api/marks/backups", marks_backups), Route("/api/marks/restore", marks_restore, methods=["POST"]),
    Route("/api/version", version),
    Route("/api/general", general_get), Route("/api/general", general_set, methods=["POST"]), Route("/api/settings/reset", reset_all, methods=["POST"]),
    Route("/api/scan", scan_status), Route("/api/scan", scan_start, methods=["POST"]), Route("/api/scan/stop", scan_stop, methods=["POST"]),
    Route("/api/filters", filters_get), Route("/api/filters", filters_save, methods=["POST"]),
    Route("/api/filters/new", filters_new), Route("/api/filters/new", filters_answer, methods=["POST"]),
    Route("/api/filters/preview", filters_preview, methods=["POST"]), Route("/api/filters/try", filters_try, methods=["POST"]),
    Route("/api/filters/dropped", filters_dropped, methods=["POST"]), Route("/api/filters/file", filters_file, methods=["POST"]),
    Route("/api/filters/version/{rev:int}", filters_version),
    Route("/api/export", export, methods=["POST"]), Mount("/static", StaticFiles(directory=STATIC)),
], middleware=[Middleware(Guard)], lifespan=lifespan, exception_handlers={HTTPException: on_error})
