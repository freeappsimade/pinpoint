"""Backups of what you marked: jobs saved, applied to or hidden, with your notes, and the companies you added.

The same file is made by "Download a backup" and, without asking, in data/backups:
  marks-2026-12-19.json                      one a day, brought up to date as you change things
  marks-2026-12-19-143005-before-1.2.0.json  before a new version of the app first touches the database
  marks-2026-12-19-143005-before-restore.json"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import date, datetime
from pathlib import Path

from . import store

KIND, VERSION = "pinpoint-backup", 3
FIELDS = ("company_id", "ext_key", "platform", "title", "url", "mark", "applied_on", "contacted", "interview", "active", "posted",
          "outcome", "notes", "followed_up", "locations", "salary", "description")
KEEP_DAYS, KEEP_OTHERS = 10, 5
NAME = re.compile(r"marks-(\d{4}-\d{2}-\d{2})(?:-\d{6}-before-([\w.]+))?\.json")

_one_at_a_time = threading.Lock()  # the half-minute check and a restore may want to write at once
changed = True  # something worth backing up changed since the last write. True at first: check once after starting


def folder() -> Path:
    return store.DB.parent / "backups"


def _columns(con, table: str) -> set[str]:
    return {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}


def collect(con) -> dict:
    """Everything to keep. Also works on a database from an older version, before its new columns are added."""
    have = _columns(con, "jobs")
    rows = [dict(r) for r in con.execute(f"SELECT {','.join(f for f in FIELDS if f in have)} FROM jobs WHERE mark<>'' ORDER BY company_id, id")]
    mine = store.added(con, removed=True) if _columns(con, "added_companies") else []
    by, used = {c["id"]: c["name"] for c in store.builtin() + mine}, {r["company_id"] for r in rows}
    for r in rows:
        r["company"] = by.get(r["company_id"])
        for k in ("contacted", "interview", "active"):
            r[k] = bool(r.get(k))
        r["locations"] = json.loads(r.get("locations") or "[]")
        if r["mark"] != "applied":  # the full text is kept for jobs you applied to; a later scan can read the others again
            r.pop("description", None)
    return {"kind": KIND, "version": VERSION, "saved_at": store.now(),
            "companies": [{"id": c["id"], "name": c["name"], "website": c["domain"], "careers_page": c["careers_page"] or "",
                           "group": c["group"], "removed": c["removed"]} for c in mine if not c["removed"] or c["id"] in used],
            "jobs": rows}


def files() -> list[Path]:
    """Newest first."""
    d = folder()
    return sorted((p for p in d.iterdir() if NAME.fullmatch(p.name)), key=lambda p: (p.stat().st_mtime, p.name), reverse=True) if d.is_dir() else []


def _read(p: Path) -> dict | None:
    try:
        d = json.loads(p.read_text("utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("jobs"), list) else None
    except (OSError, ValueError):
        return None


def write(con, before: str = "") -> Path | None:
    """Save a backup file. Skipped when there is nothing to keep, or the newest one already says the same, so empty
    or repeated files never push out a useful one."""
    with _one_at_a_time:
        return _write(con, before)


def _write(con, before: str) -> Path | None:
    d = collect(con)
    if not d["jobs"] and not d["companies"]:
        return None
    content = lambda x: {k: x.get(k) for k in ("companies", "jobs")}  # noqa: E731
    last = next(iter(files()), None)
    if last and not before and content(_read(last) or {}) == content(d):
        return None
    folder().mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S") + f"-before-{before}" if before else date.today().isoformat()
    p = folder() / f"marks-{stamp}.json"
    part = p.with_suffix(".part")
    part.write_text(json.dumps(d, ensure_ascii=False, indent=1) + "\n", "utf-8")
    os.replace(part, p)  # whole file or nothing: a crash halfway leaves the previous one intact
    daily, other = [f for f in files() if not NAME.fullmatch(f.name)[2]], [f for f in files() if NAME.fullmatch(f.name)[2]]
    for f in daily[KEEP_DAYS:] + other[KEEP_OTHERS:]:
        f.unlink(missing_ok=True)
    return p


def touch() -> None:
    global changed
    changed = True


def keep_up() -> None:
    """Bring today's file up to date if anything changed."""
    global changed
    if not changed:
        return
    changed = False
    try:
        with store.db() as con:
            write(con)
    except Exception:
        changed = True  # try again next time
        raise


def listing() -> list[dict]:
    out = []
    for p in files():
        d = _read(p)
        if d:
            marks = [j.get("mark") for j in d["jobs"] if isinstance(j, dict)]
            out.append({"name": p.name, "saved_at": d.get("saved_at"), "before": NAME.fullmatch(p.name)[2],
                        "applied": marks.count("applied"), "saved": marks.count("saved"), "hidden": marks.count("hidden")})
    return out


def load(name: str) -> dict | None:
    """One of the files above, by name. Anything else, such as a path, is refused."""
    if not isinstance(name, str) or not NAME.fullmatch(name):
        return None
    return _read(folder() / name)
