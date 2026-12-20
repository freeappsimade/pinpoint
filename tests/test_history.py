"""Nothing you marked may get lost: automatic backups, updates from older versions, undo, notes, and what counts as new."""
import json
import sqlite3
from datetime import date

import pytest

from app import __version__, backup, main, store

H = {"x-app": "pinpoint"}
ROW = {"platform": "Workday", "categories": ["appsec"], "work_mode": "remote", "work_mode_why": "", "locations": ["Austin, TX"], "countries": ["United States"],
       "raw_locations": ["Austin, TX"], "description": "Full text", "detailed": 1}


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(store, "ROOT", tmp_path)
    monkeypatch.setattr(store, "DB", tmp_path / "data" / "jobs.db")
    monkeypatch.setattr(backup, "changed", True)
    store.init()


@pytest.fixture
def api():
    from starlette.testclient import TestClient
    with TestClient(main.app, base_url="http://127.0.0.1:8765") as t:
        yield t


def add(*keys, scan=1, company=1, **more):
    with store.db() as con:
        for k in keys:
            store.upsert_job(con, company, scan, {**ROW, "ext_key": k, "title": f"Job {k}", "url": f"https://x.com/{k}", **more})
        return [con.execute("SELECT id FROM jobs WHERE ext_key=?", (k,)).fetchone()[0] for k in keys]


def scans(*scopes):
    with store.db() as con:
        con.executemany("INSERT INTO scans(started, finished, scope) VALUES('2026-12-01T00:00:00Z','2026-12-01T01:00:00Z',?)", [(s,) for s in scopes])


def post(api, path, data, status=200):
    r = api.post(path, json=data, headers=H)
    assert r.status_code == status, r.text
    return r.json()


def names():
    return [p.name for p in backup.files()]


# ---------------------------------------------------------------- updating

OLD_JOBS = """CREATE TABLE jobs (id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, ext_key TEXT NOT NULL, platform TEXT NOT NULL,
  title TEXT NOT NULL, url TEXT NOT NULL, categories TEXT NOT NULL, work_mode TEXT NOT NULL, work_mode_why TEXT NOT NULL,
  locations TEXT NOT NULL, countries TEXT NOT NULL, raw_locations TEXT NOT NULL, hint TEXT, posted TEXT, salary TEXT,
  description TEXT NOT NULL DEFAULT '', detailed INTEGER NOT NULL DEFAULT 0, first_seen TEXT NOT NULL, first_scan INTEGER, last_seen TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1, mark TEXT NOT NULL DEFAULT '' %s, UNIQUE(company_id, ext_key));
CREATE TABLE prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE scans (id INTEGER PRIMARY KEY, started TEXT NOT NULL, finished TEXT, companies INTEGER, read_ok INTEGER, new_jobs INTEGER, scope TEXT);
INSERT INTO scans(id, started, finished, scope) VALUES(1,'a','b','all'),(2,'a','b','all'),(3,'a','b','one');"""


@pytest.mark.parametrize("extra", ["", ", matched INTEGER NOT NULL DEFAULT 1, stamp TEXT NOT NULL DEFAULT '', applied_on TEXT, contacted INTEGER NOT NULL DEFAULT 0, interview INTEGER NOT NULL DEFAULT 0"])
def test_updating_backs_up_first_and_keeps_every_mark(tmp_path, monkeypatch, extra):
    db = tmp_path / "old" / "jobs.db"
    db.parent.mkdir()
    con = sqlite3.connect(db)
    con.executescript(OLD_JOBS % extra)
    for i, (mark, scan) in enumerate([("applied", 1), ("saved", 1), ("hidden", 2), ("", 1), ("", 2), ("", 3)], 1):
        con.execute("INSERT INTO jobs(id,company_id,ext_key,platform,title,url,categories,work_mode,work_mode_why,locations,countries,raw_locations,first_seen,last_seen,first_scan,mark) "
                    "VALUES(?,1,?,'P',?,?,'[]','remote','','[]','[]','[]','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z',?,?)", (i, f"k{i}", f"T{i}", f"https://x.com/{i}", scan, mark))
    if extra:
        con.execute("UPDATE jobs SET applied_on='2026-12-03', contacted=1 WHERE id=1")
    con.commit()
    con.close()
    monkeypatch.setattr(store, "DB", db)
    store.init()
    [b] = backup.listing()
    assert (b["before"], b["applied"], b["saved"], b["hidden"]) == (__version__, 1, 1, 1)
    with store.db() as con:
        rows = {r["id"]: dict(r) for r in con.execute("SELECT * FROM jobs")}
    assert [rows[i]["mark"] for i in range(1, 7)] == ["applied", "saved", "hidden", "", "", ""]
    if extra:
        assert (rows[1]["applied_on"], rows[1]["contacted"]) == ("2026-12-03", 1) and backup.load(b["name"])["jobs"][0]["applied_on"] == "2026-12-03"
    assert [rows[i]["seen"] for i in range(1, 7)] == [1, 1, 0, 1, 0, 0]  # only what the last scan found still counts as new
    store.init()
    assert len(backup.files()) == 1  # the same version starting again makes no other


def test_a_failed_backup_does_not_stop_the_app(monkeypatch, capsys):
    with store.db() as con:
        store.set_pref(con, "app_version", "0.9")

    def full(*a, **k):
        raise OSError("No space left")
    monkeypatch.setattr(backup, "write", full)
    store.init()
    assert "No space left" in capsys.readouterr().out


# ---------------------------------------------------------------- automatic backups

def test_todays_backup_follows_changes(api):
    [a, b] = add("a", "b")
    backup.keep_up()
    assert names() == []  # nothing marked: nothing to save
    post(api, f"/api/jobs/{a}/mark", {"mark": "applied"})
    backup.keep_up()
    assert names() == [f"marks-{date.today()}.json"]
    post(api, f"/api/jobs/{a}/application", {"notes": "Call Sam"})
    post(api, "/api/marks", {"jobs": [{"id": b, "mark": "hidden"}]})
    backup.keep_up()
    d = backup.load(names()[0])
    assert len(backup.files()) == 1 and {j["ext_key"]: j["mark"] for j in d["jobs"]} == {"a": "applied", "b": "hidden"}
    one, two = d["jobs"]
    assert (one["notes"], one["description"], one["locations"]) == ("Call Sam", "Full text", ["Austin, TX"]) and "description" not in two
    r = api.get("/api/marks/backups").json()
    assert r["folder"] == "data/backups" and [(x["applied"], x["hidden"], x["before"]) for x in r["files"]] == [(1, 1, None)]


def test_losing_every_mark_never_costs_the_backups(api):
    [a] = add("a")
    post(api, f"/api/jobs/{a}/mark", {"mark": "applied"})
    backup.keep_up()
    with store.db() as con:
        con.execute("DELETE FROM jobs")
    backup.touch()
    backup.keep_up()
    [b] = backup.listing()
    assert b["applied"] == 1
    assert post(api, "/api/marks/restore", {"name": b["name"]})["added"] == 1
    [j] = api.get("/api/jobs").json()["jobs"]
    assert (j["title"], j["mark"], j["locations"], j["applied_on"]) == ("Job a", "applied", ["Austin, TX"], date.today().isoformat())
    assert api.get(f"/api/jobs/{j['id']}").json()["description"] == "Full text"


def test_two_writers_at_once(api):
    from concurrent.futures import ThreadPoolExecutor
    [a] = add("a")
    post(api, f"/api/jobs/{a}/mark", {"mark": "applied"})

    def save(i):
        with store.db() as con:
            return backup.write(con, before="restore" if i % 2 else "")
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(save, range(40)))
    assert all(b["applied"] == 1 for b in backup.listing()) and not list(backup.folder().glob("*.part"))


def test_only_the_newest_backups_are_kept(api):
    import os
    [a] = add("a")
    post(api, f"/api/jobs/{a}/mark", {"mark": "saved"})
    with store.db() as con:
        d = backup.collect(con)
    backup.folder().mkdir(parents=True, exist_ok=True)
    other = backup.folder() / "my own copy.json"
    other.write_text("{}")
    for i in range(1, 16):
        for name in (f"marks-2026-11-{i:02}.json", f"marks-2026-11-{i:02}-120000-before-restore.json"):
            p = backup.folder() / name
            p.write_text(json.dumps({**d, "jobs": [{**d["jobs"][0], "notes": str(i)}]}))
            os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))
    post(api, f"/api/jobs/{a}/application", {"notes": "latest"})
    backup.keep_up()
    daily, others = [n for n in names() if "before" not in n], [n for n in names() if "before" in n]
    assert len(daily) == 10 and daily[0] == f"marks-{date.today()}.json" and daily[-1] == "marks-2026-11-07.json"
    assert len(others) == 5 and others[-1].startswith("marks-2026-11-11") and other.exists()


def test_restore_is_backed_up_and_never_wipes_notes(api):
    [a, b] = add("a", "b")
    post(api, f"/api/jobs/{a}/mark", {"mark": "applied"})
    old = api.get("/api/marks/backup").json()
    for k in ("notes", "outcome", "followed_up", "description", "locations"):  # as version 1.1.0 wrote it
        old["jobs"][0].pop(k)
    post(api, f"/api/jobs/{a}/application", {"notes": "Second round Friday", "outcome": "offer", "followed_up": "2026-12-10"})
    post(api, f"/api/jobs/{b}/mark", {"mark": "saved"})
    assert post(api, "/api/marks/restore", {**old, "version": 2}) == {"ok": True, "updated": 1, "added": 0, "skipped": 0}
    j = {x["title"]: x for x in api.get("/api/jobs").json()["jobs"]}
    assert (j["Job a"]["notes"], j["Job a"]["outcome"], j["Job a"]["followed_up"], j["Job b"]["mark"]) == ("Second round Friday", "offer", "2026-12-10", "saved")
    [x] = [x for x in backup.listing() if x["before"] == "restore"]
    assert (x["applied"], x["saved"]) == (1, 1)


@pytest.mark.parametrize("name", ["../jobs.db", "/etc/hosts", "marks-2026-12-19.json/../../x", "marks-2026-01-01.json", 5, None, ""])
def test_only_backup_files_can_be_named(api, name):
    post(api, "/api/marks/restore", {"name": name}, 404)


def test_a_big_backup_can_be_restored(api):
    ids = add(*[f"k{i}" for i in range(3000)])
    post(api, "/api/marks", {"jobs": [{"id": i, "mark": "hidden"} for i in ids]})
    b = api.get("/api/marks/backup").json()
    assert len(json.dumps(b)) > 600_000 and post(api, "/api/marks/restore", b)["updated"] == 3000


# ---------------------------------------------------------------- marking several, undo, and the details of an application

def test_mark_many_and_undo(api):
    [a, b] = add("a", "b")
    on = date.today().isoformat()
    assert post(api, "/api/marks", {"jobs": [{"id": a, "mark": "applied"}, {"id": b, "mark": "applied"}]})["applied_on"] == {str(a): on, str(b): on}
    post(api, "/api/marks", {"jobs": [{"id": a, "mark": "", "applied_on": None}]})  # undo: as if it was never marked
    j = {x["id"]: x for x in api.get("/api/jobs").json()["jobs"]}
    assert (j[a]["mark"], j[a]["applied_on"], j[b]["mark"], j[b]["applied_on"]) == ("", None, "applied", on)
    post(api, "/api/marks", {"jobs": [{"id": a, "mark": "saved"}, {"id": 999, "mark": "saved"}]}, 404)
    assert {x["id"]: x["mark"] for x in api.get("/api/jobs").json()["jobs"]}[a] == ""  # all or none
    for bad in ([], "x", [{"id": "1", "mark": "saved"}], [{"id": a, "mark": "nope"}], [{"id": a, "mark": ["saved"]}], [{"id": a}]):
        post(api, "/api/marks", {"jobs": bad}, 400)
    assert api.post("/api/marks", json={"jobs": [{"id": a, "mark": "saved"}]}).status_code == 403


def test_application_details(api):
    [a] = add("a")
    post(api, f"/api/jobs/{a}/mark", {"mark": "applied"})
    post(api, f"/api/jobs/{a}/application", {"notes": "  Line one\nline two  ", "outcome": "rejected", "followed_up": "2026-12-01"})
    [j] = api.get("/api/jobs").json()["jobs"]
    assert (j["notes"], j["outcome"], j["followed_up"]) == ("Line one\nline two", "rejected", "2026-12-01")
    for bad in ({"notes": "x" * 10001}, {"notes": 5}, {"outcome": "hired"}, {"outcome": []}, {"followed_up": "soon"}, {"followed_up": "2026-02-30"}):
        post(api, f"/api/jobs/{a}/application", bad, 400)
    post(api, f"/api/jobs/{a}/application", {"followed_up": None, "outcome": ""})
    [j] = api.get("/api/jobs").json()["jobs"]
    assert (j["followed_up"], j["outcome"], j["notes"]) == (None, "", "Line one\nline two")


def test_a_later_scan_keeps_marks_notes_and_the_description(api):
    [a] = add("a")
    post(api, f"/api/jobs/{a}/mark", {"mark": "applied"})
    post(api, f"/api/jobs/{a}/application", {"notes": "Keep me"})
    add("a", scan=2, description="", detailed=0)  # read again, this time without its text
    j = api.get(f"/api/jobs/{a}").json()
    assert (j["mark"], j["notes"], j["description"]) == ("applied", "Keep me", "Full text")


# ---------------------------------------------------------------- new since you last looked

def test_new_until_seen(api):
    scans("all")
    [a] = add("a", scan=1)
    new = lambda: {x["title"] for x in api.get("/api/jobs").json()["jobs"] if x["new"]}  # noqa: E731
    assert new() == set()  # after the very first scan everything would be new
    scans("all", "list")
    [b, c, d] = add("b", "c", "d", scan=2)
    [e] = add("e", scan=3)
    assert new() == {"Job b", "Job c", "Job d", "Job e"}  # a small scan later on doesn't clear what the big one found
    post(api, "/api/seen", {"ids": [b, c]})
    post(api, f"/api/jobs/{d}/mark", {"mark": "saved"})  # marking a job means you saw it
    assert new() == {"Job e"}
    add("b", scan=4)  # still listed on the next scan
    assert new() == {"Job e"}
    post(api, "/api/seen", {"ids": [b], "seen": False})
    assert new() == {"Job b", "Job e"}
    for bad in ("x", [True], ["1"], None):
        post(api, "/api/seen", {"ids": bad}, 400)
