"""SQLite storage. One file: data/jobs.db."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# PINPOINT_DATA_DIR and PINPOINT_SETTINGS let a server keep the database and its settings outside the code folder.
# Unset (the normal case), everything stays in data/ and config/ as before.
DB = (Path(os.environ["PINPOINT_DATA_DIR"]) if os.environ.get("PINPOINT_DATA_DIR") else ROOT / "data") / "jobs.db"


def settings_file() -> Path:
    env = os.environ.get("PINPOINT_SETTINGS")
    return Path(env) if env else ROOT / "config" / "settings.json"

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, ext_key TEXT NOT NULL, platform TEXT NOT NULL,
  title TEXT NOT NULL, url TEXT NOT NULL, categories TEXT NOT NULL, work_mode TEXT NOT NULL, work_mode_why TEXT NOT NULL,
  locations TEXT NOT NULL, countries TEXT NOT NULL, raw_locations TEXT NOT NULL, hint TEXT, posted TEXT, salary TEXT,
  description TEXT NOT NULL DEFAULT '', detailed INTEGER NOT NULL DEFAULT 0,
  first_seen TEXT NOT NULL, first_scan INTEGER, last_seen TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
  mark TEXT NOT NULL DEFAULT '', UNIQUE(company_id, ext_key));
CREATE INDEX IF NOT EXISTS jobs_active ON jobs(active);
CREATE TABLE IF NOT EXISTS boards (
  company_id INTEGER PRIMARY KEY, status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '', platform TEXT, source TEXT,
  checked_at TEXT, discovered TEXT, discovered_at TEXT, careers_page TEXT, user_url TEXT);
CREATE TABLE IF NOT EXISTS filter_revs (
  rev INTEGER PRIMARY KEY AUTOINCREMENT, saved_at TEXT NOT NULL, doc TEXT NOT NULL, summary TEXT NOT NULL, origin TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS term_hits (
  company_id INTEGER NOT NULL, term TEXT NOT NULL, kept INTEGER NOT NULL DEFAULT 0, only_this INTEGER NOT NULL DEFAULT 0,
  covered INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(company_id, term));
CREATE TABLE IF NOT EXISTS prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS added_companies (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, domain TEXT NOT NULL UNIQUE, careers_url TEXT,
  grp TEXT NOT NULL, added TEXT NOT NULL, removed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS scans (
  id INTEGER PRIMARY KEY, started TEXT NOT NULL, finished TEXT, companies INTEGER, read_ok INTEGER, new_jobs INTEGER,
  scope TEXT);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB, timeout=20)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        with con:
            yield con
    finally:
        con.close()


# Columns added since the first version. matched=0 is a posting the filters currently drop: it is kept so that a
# filter change can bring it back at once. stamp says which filters a posting was last sorted under. skip=1 is a company
# the user left out of scans. applied_on, contacted and interview track an application (date, and 1/0 for yes/no), and so
# do outcome ('' while open), notes and followed_up (date). seen=1 is a posting that has been on screen. fails counts a
# company's failed scans since it was last read, and fail_log holds the latest of them: [{at, status, why}].
ADDED = {"jobs": {"matched": "INTEGER NOT NULL DEFAULT 1", "stamp": "TEXT NOT NULL DEFAULT ''", "applied_on": "TEXT",
                  "contacted": "INTEGER NOT NULL DEFAULT 0", "interview": "INTEGER NOT NULL DEFAULT 0",
                  "outcome": "TEXT NOT NULL DEFAULT ''", "notes": "TEXT NOT NULL DEFAULT ''", "followed_up": "TEXT", "seen": "INTEGER NOT NULL DEFAULT 0"},
         "boards": {"plan": "TEXT", "skip": "INTEGER NOT NULL DEFAULT 0", "fails": "INTEGER NOT NULL DEFAULT 0", "fail_log": "TEXT"}}


def _backup_before_update(con) -> None:
    """The first time a new version opens the database, save your marks to a file before anything is changed."""
    from . import __version__, backup
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"jobs", "prefs"} <= tables or pref(con, "app_version") == __version__:
        return
    try:
        backup.write(con, before=__version__)
    except OSError as e:  # a full disk, say. Updating only ever adds to the database, so go on, but say so
        print(f"Couldn't save a backup before updating ({e}). Your marks are still in {DB}.", flush=True)


def init() -> None:
    from . import __version__
    with db() as con:
        _backup_before_update(con)
        con.executescript(SCHEMA)
        for table, cols in ADDED.items():
            have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
            for name, kind in cols.items():
                if name not in have:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
                    if name == "seen":  # an update: what earlier scans found has been there to look at, so only the last scan's finds are new
                        con.execute("UPDATE jobs SET seen=1 WHERE first_scan IS NULL OR first_scan < "
                                    "(SELECT COALESCE(MAX(id), 0) FROM scans WHERE finished IS NOT NULL AND scope<>'one')")
                    if name == "fail_log":  # an update: the last scan's failures are the first ones counted
                        count_failures(con, [r[0] for r in con.execute("SELECT company_id FROM boards WHERE status IN ('failed','blocked','robots') "
                                                                       "AND message NOT LIKE '%skipped for the rest of this scan%'")])
        if pref(con, "app_version") != __version__:
            set_pref(con, "app_version", __version__)
        con.execute("CREATE INDEX IF NOT EXISTS jobs_shown ON jobs(active, matched)")
        if not con.execute("SELECT 1 FROM sqlite_sequence WHERE name='added_companies'").fetchone():
            con.execute("INSERT INTO sqlite_sequence(name, seq) VALUES('added_companies', ?)", (ADDED_FROM - 1,))
    f = settings_file()
    if not f.exists():
        try:
            f.write_text(json.dumps(SETTINGS, indent=2) + "\n", "utf-8")
        except OSError:
            pass  # read-only folder: the built-in values still apply


BUILTIN = Path(__file__).resolve().parent.parent / "config" / "companies.json"  # part of the app, wherever its data lives
ADDED_FROM = 100001  # ids of companies people add start here, clear of the built-in ones
_builtin: tuple[float, list] | None = None


def builtin() -> list[dict]:
    """The companies that come with the app (config/companies.json), each with its group."""
    global _builtin
    f = BUILTIN
    stamp = f.stat().st_mtime
    if not _builtin or _builtin[0] != stamp:
        from .companies import LARGEST
        _builtin = (stamp, [{**c, "group": c.get("group") or LARGEST, "added": False} for c in json.loads(f.read_text("utf-8"))])
    return _builtin[1]


def added(con, removed: bool = False) -> list[dict]:
    """Companies people added. The scanner works out where each one posts jobs, starting from its careers page if given."""
    sql = "SELECT * FROM added_companies" + ("" if removed else " WHERE removed=0") + " ORDER BY id"
    return [{"id": r["id"], "name": r["name"], "domain": r["domain"], "group": r["grp"], "added": True, "removed": bool(r["removed"]),
             "careers_page": r["careers_url"], "sources": [{"ats": "auto", "url": r["careers_url"]} if r["careers_url"] else {"ats": "auto"}]}
            for r in con.execute(sql)]


def companies(con=None, removed: bool = False) -> list[dict]:
    """Every company: the built-in ones, then the added ones. With removed=True, also added ones since removed
    (their saved and applied jobs still need a company name)."""
    if con is None:
        with db() as c:
            return builtin() + added(c, removed)
    return builtin() + added(con, removed)


def add_companies(con, rows: list[dict]) -> int:
    """Add checked rows (name, domain, careers_page, group). A company removed earlier comes back under its old id,
    so jobs you marked there are found again."""
    t = now()
    for r in rows:
        con.execute("""INSERT INTO added_companies(name, domain, careers_url, grp, added) VALUES(?,?,?,?,?)
                       ON CONFLICT(domain) DO UPDATE SET name=excluded.name, careers_url=excluded.careers_url, grp=excluded.grp,
                       added=excluded.added, removed=0""", (r["name"], r["domain"], r["careers_page"] or None, r["group"], t))
    return len(rows)


SETTINGS = {"port": 8765, "companies_at_once": 24, "seconds_between_requests_per_site": 0.6, "respect_robots": True, "details_per_company": 40}


def settings() -> dict:
    base = dict(SETTINGS)
    f = settings_file()
    if f.exists():
        base.update(json.loads(f.read_text("utf-8")))
    return base


def pref(con, key: str, default=None):
    r = con.execute("SELECT value FROM prefs WHERE key=?", (key,)).fetchone()
    return json.loads(r[0]) if r else default


def set_pref(con, key: str, value) -> None:
    con.execute("INSERT INTO prefs(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))


def left_out(con) -> set[int]:
    """Companies the user chose to leave out of scans."""
    return {r[0] for r in con.execute("SELECT company_id FROM boards WHERE skip=1")}


UNREACHABLE, FAIL_LOG = 5, 10  # failed scans in a row before a company is set aside; how many of them to remember


def unreachable(con) -> set[int]:
    """Companies whose last scans all failed. Scans pass over them until they are tried again on purpose."""
    return {r[0] for r in con.execute("SELECT company_id FROM boards WHERE fails>=?", (UNREACHABLE,))}


def passed_over(con) -> set[int]:
    """Every company a normal scan leaves alone."""
    return left_out(con) | unreachable(con)


def count_failures(con, ids) -> int:
    """Add one failed scan to each company, with the reason it was just given. Returns how many became unreachable."""
    crossed = 0
    for i in ids:
        b = board(con, i)
        log = json.loads(b["fail_log"] or "[]") + [{"at": b["checked_at"], "status": b["status"], "why": b["message"]}]
        save_board(con, i, fails=b["fails"] + 1, fail_log=json.dumps(log[-FAIL_LOG:], ensure_ascii=False))
        crossed += b["fails"] + 1 == UNREACHABLE
    return crossed


def board(con, company_id: int) -> dict:
    r = con.execute("SELECT * FROM boards WHERE company_id=?", (company_id,)).fetchone()
    return dict(r) if r else {}


def save_board(con, company_id: int, **f) -> None:
    con.execute("INSERT OR IGNORE INTO boards(company_id,status) VALUES(?, 'never')", (company_id,))
    con.execute(f"UPDATE boards SET {','.join(k + '=?' for k in f)} WHERE company_id=?", (*f.values(), company_id))


MARK_RANK = {"applied": 3, "saved": 2, "hidden": 1, "": 0}


def fold_copies(con, copy) -> int:
    """Once: postings read from site maps were stored once per language. Keep one of each (the copy
    the site-map reader now keeps), carry over the user's marks, and remove the others.
    `copy(url) -> (key, rank)`. Returns how many copies were removed."""
    if pref(con, "copies_folded"):
        return 0
    groups: dict = {}
    for r in con.execute("SELECT id, company_id, ext_key, mark, applied_on, contacted, interview, active, last_seen "
                         "FROM jobs WHERE ext_key LIKE 'sitemap:%'"):
        key, rank = copy(r["ext_key"][8:])
        groups.setdefault((r["company_id"], key), []).append((rank, r["ext_key"], dict(r)))
    gone = 0
    for rows in groups.values():
        if len(rows) < 2:
            continue
        rows.sort(key=lambda x: x[:2])
        all_ = [x[2] for x in rows]
        keep, rest = all_[0], all_[1:]
        top = max(all_, key=lambda r: MARK_RANK.get(r["mark"], 0))  # applied beats saved beats hidden
        con.execute("UPDATE jobs SET mark=?, applied_on=?, contacted=?, interview=?, active=?, last_seen=? WHERE id=?",
                    (top["mark"], top["applied_on"] or keep["applied_on"], max(r["contacted"] for r in all_),
                     max(r["interview"] for r in all_), max(r["active"] for r in all_), max(r["last_seen"] for r in all_), keep["id"]))
        con.executemany("DELETE FROM jobs WHERE id=?", [(r["id"],) for r in rest])
        gone += len(rest)
    set_pref(con, "copies_folded", 1)
    return gone


def known(con, company_id: int) -> dict[str, dict]:
    return {r["ext_key"]: dict(r) for r in con.execute("SELECT * FROM jobs WHERE company_id=?", (company_id,))}


def upsert_job(con, company_id: int, scan_id: int | None, row: dict) -> bool:
    """Insert or refresh one job. Returns True when it was not known before."""
    t = now()
    cur = con.execute("SELECT id FROM jobs WHERE company_id=? AND ext_key=?", (company_id, row["ext_key"])).fetchone()
    f = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (list, tuple)) else v) for k, v in row.items()}
    if cur:
        if not f.get("description"):  # couldn't be read this time: keep the text read before
            f.pop("description", None)
        con.execute(f"UPDATE jobs SET {','.join(k + '=?' for k in f)}, last_seen=?, active=1 WHERE id=?", (*f.values(), t, cur["id"]))
        return False
    f.update(company_id=company_id, first_seen=t, last_seen=t, first_scan=scan_id)
    con.execute(f"INSERT INTO jobs({','.join(f)}) VALUES({','.join('?' * len(f))})", tuple(f.values()))
    return True


def upsert_dropped(con, company_id: int, scan_id: int | None, stamp: str, rows: list[tuple]) -> None:
    """Remember postings the filters dropped: (ext_key, platform, title, url, raw_locations, hint, posted). One that was
    read in full earlier keeps its description, in case it is wanted again."""
    t = now()
    con.executemany(
        """INSERT INTO jobs(company_id,ext_key,platform,title,url,raw_locations,hint,posted,categories,work_mode,work_mode_why,locations,countries,
                            first_seen,last_seen,first_scan,matched,stamp)
           VALUES(?,?,?,?,?,?,?,?,'[]','unknown','','[]','[]',?,?,?,0,?)
           ON CONFLICT(company_id,ext_key) DO UPDATE SET title=excluded.title, url=excluded.url, last_seen=excluded.last_seen,
             categories='[]', active=1, matched=0, stamp=excluded.stamp""",
        [(company_id, k, p, title, url, json.dumps(locs, ensure_ascii=False), hint, posted, t, t, scan_id, stamp) for k, p, title, url, locs, hint, posted in rows])
