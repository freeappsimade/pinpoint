"""Companies whose scans keep failing: counting, setting aside after five, trying again, and taking them off the list."""
import sqlite3

import httpx
import pytest

from app import main, store
from app.http import Client
from app.scan import Scanner

H = {"x-app": "pinpoint"}
GOOD, BAD = {"ats": "greenhouse", "slug": "good"}, {"ats": "greenhouse", "slug": "bad"}


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(store, "ROOT", tmp_path)
    monkeypatch.setattr(store, "DB", tmp_path / "data" / "jobs.db")
    store.init()


@pytest.fixture
def api(monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.setattr(main, "run_if_due", lambda *a: False)
    with TestClient(main.app, base_url="http://127.0.0.1:8765") as t:
        yield t


def handler(code=404):
    def h(r):
        if r.url.path == "/robots.txt":
            return httpx.Response(404)
        if "/bad/" in r.url.path:
            return httpx.Response(code)
        return httpx.Response(200, json={"jobs": [{"id": 1, "title": "Cook", "absolute_url": "https://x.com/1", "location": {"name": "Austin, TX"}}]})
    return h


async def scan(cos, h, scope="all"):
    c = Client(min_delay=0, transport=httpx.MockTransport(h), check_dns=False)
    s = Scanner()
    s.state = {"running": True, "scope": scope, "total": len(cos), "done": 0, "found": 0, "new": 0, "active": [], "status": {}, "requests": 0, "t0": 0}
    await s._run(cos, scope, c)
    return s.state


def co(i, src):
    return {"id": i, "name": f"Co {i}", "domain": f"co{i}.com", "sources": [src]}


def board(i):
    with store.db() as con:
        return store.board(con, i)


def fail(i, n, why="HTTP 404 from x.com", status="failed"):
    with store.db() as con:
        store.save_board(con, i, status=status, message=why, checked_at=store.now())
        for _ in range(n):
            store.count_failures(con, [i])


def started(monkeypatch):
    """Record what a scan would cover instead of scanning."""
    got = []
    monkeypatch.setattr(main.scanner, "start", lambda cos, scope: got.append((scope, {c["id"] for c in cos})) or True)
    return got


async def test_five_failures_in_a_row_set_a_company_aside():
    for n in range(1, 6):
        st = await scan([co(1, BAD), co(2, GOOD)], handler())
        assert board(1)["fails"] == n and st["set_aside"] == (n == 5)
    with store.db() as con:
        assert store.unreachable(con) == {1} == store.passed_over(con)
    assert board(2)["fails"] == 0
    import json
    log = json.loads(board(1)["fail_log"])
    assert len(log) == 5 and all(x["status"] == "failed" and "HTTP 404" in x["why"] and x["at"] for x in log)


async def test_one_good_scan_clears_the_count():
    for _ in range(3):
        await scan([co(1, BAD)], handler())
    assert board(1)["fails"] == 3
    await scan([co(1, GOOD)], handler())
    assert (board(1)["fails"], board(1)["fail_log"], board(1)["status"]) == (0, None, "ok")


async def test_our_own_connection_being_down_counts_against_nobody():
    def down(r):
        raise httpx.ConnectError("no network")
    st = await scan([co(1, BAD), co(2, GOOD)], down)
    assert st["status"] == {"failed": 2} and board(1)["fails"] == board(2)["fails"] == 0


async def test_workday_companies_that_were_never_asked_are_not_counted():
    def h(r):
        return httpx.Response(404) if r.url.path == "/robots.txt" else httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="Just a moment...")
    st = await scan([co(i, {"ats": "workday", "host": f"t{i}.wd1.myworkdayjobs.com", "tenant": f"t{i}", "site": "x"}) for i in range(1, 9)], h)
    fails = [board(i)["fails"] for i in range(1, 9)]
    skipped = ["skipped for the rest" in board(i)["message"] for i in range(1, 9)]
    assert st["status"] == {"blocked": 8} and any(skipped) and not all(skipped)
    assert fails == [0 if s else 1 for s in skipped]


def test_normal_scans_pass_over_unreachable_companies(api, monkeypatch):
    fail(1, 5), fail(2, 4), fail(3, 6)
    with store.db() as con:
        store.save_board(con, 3, skip=1)  # also left out by hand
    got = started(monkeypatch)
    post = lambda d: api.post("/api/scan", json=d, headers=H)  # noqa: E731
    everyone = {c["id"] for c in store.companies()}
    for d in ({"scope": "all"}, {"scope": "group", "group": "Largest US companies"}, {"scope": "unread"}):
        assert post(d).status_code == 200
        assert not got[-1][1] & {1, 3} and 2 in got[-1][1], d
    assert got[0][1] == everyone - {1, 3}
    assert post({"scope": "unreachable"}).status_code == 200 and got[-1] == ("unreachable", {1})
    assert post({"scope": "one", "id": 1}).status_code == 200 and got[-1] == ("one", {1})
    lid = api.post("/api/lists", json={"name": "L", "companies": [1]}, headers=H).json()["id"]
    r = post({"scope": "list", "id": lid})
    assert r.status_code == 400 and "unreachable" in r.json()["error"]


def test_scheduled_scans_pass_over_them_too(monkeypatch):
    fail(1, 5)
    got = started(monkeypatch)
    with store.db() as con:
        store.set_pref(con, "scan_every_hours", 24)
    assert main.run_if_due() and got[0][0] == "auto" and 1 not in got[0][1] and 2 in got[0][1]


def test_list_remove_and_new_address(api, monkeypatch):
    fail(1, 5), fail(2, 5, "x answers automated clients with a bot check", "blocked"), fail(3, 12)
    d = api.get("/api/companies").json()
    by = {c["id"]: c for c in d["companies"]}
    assert d["unreachable_after"] == 5 and [by[i]["fails"] for i in (1, 2, 3, 4)] == [5, 5, 12, 0]
    assert by[2]["fail_log"][0]["status"] == "blocked" and len(by[3]["fail_log"]) == 10  # the latest ten reasons are enough
    clear = lambda ids, **k: api.post("/api/companies/clear-failures", json={"ids": ids}, **k).status_code  # noqa: E731
    assert clear([1]) == 403 and clear([1], headers=H) == 200
    for bad in ([], "x", [99999], [True], None):
        assert clear(bad, headers=H) == 400
    assert api.post("/api/companies/2/source", json={"url": "https://jobs.new.com"}, headers=H).status_code == 200
    by = {c["id"]: c for c in api.get("/api/companies").json()["companies"]}
    assert [(by[i]["fails"], len(by[i]["fail_log"])) for i in (1, 2, 3)] == [(0, 0), (0, 0), (12, 10)]
    got = started(monkeypatch)
    api.post("/api/scan", json={"scope": "all"}, headers=H)
    assert {1, 2} <= got[0][1] and 3 not in got[0][1]  # back in normal scans


def test_nothing_to_retry(api):
    r = api.post("/api/scan", json={"scope": "unreachable"}, headers=H)
    assert r.status_code == 400 and "unreachable" in r.json()["error"]


def test_updating_counts_the_last_scans_failures_once(tmp_path, monkeypatch):
    db = tmp_path / "old" / "jobs.db"
    db.parent.mkdir()
    con = sqlite3.connect(db)
    con.executescript("""CREATE TABLE boards (company_id INTEGER PRIMARY KEY, status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '', platform TEXT, source TEXT,
      checked_at TEXT, discovered TEXT, discovered_at TEXT, careers_page TEXT, user_url TEXT, plan TEXT, skip INTEGER NOT NULL DEFAULT 0);
      INSERT INTO boards(company_id,status,message,checked_at) VALUES(1,'failed','HTTP 404 from x','2026-12-17T00:00:00Z'),(2,'ok','',NULL),(3,'manual','No search',NULL),
      (4,'blocked','Workday is answering automated clients with a bot check, so it was skipped for the rest of this scan',NULL);""")
    con.close()
    monkeypatch.setattr(store, "DB", db)
    store.init()
    store.init()
    assert [board(i)["fails"] for i in (1, 2, 3, 4)] == [1, 0, 0, 0]
