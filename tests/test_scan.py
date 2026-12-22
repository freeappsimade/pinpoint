"""Whole-scan behaviour: fallbacks, Workday gate, retiring old postings, stop, and the HTTP API."""
import asyncio
import json

import httpx
import pytest

from app import classify, filters, store
from app.http import Client
from app.scan import Scanner, WorkdayGate, scan_company

CFG = {"details_per_company": 40}
WD = lambda t: {"ats": "workday", "host": f"{t}.wd1.myworkdayjobs.com", "tenant": t, "site": "Ext"}  # noqa: E731
GH = {"ats": "greenhouse", "slug": "acme"}


@pytest.fixture(autouse=True)
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB", tmp_path / "t.db")
    monkeypatch.setattr(classify, "_active", None)
    store.init()


def mk(handler):
    return Client(min_delay=0, transport=httpx.MockTransport(lambda r: httpx.Response(404) if r.url.path == "/robots.txt" and "workday" not in r.url.host else handler(r)), check_dns=False)


def co(i, *sources):
    return {"id": i, "name": f"Co{i}", "domain": f"co{i}.com", "sources": list(sources)}


def gh(*jobs):
    return httpx.Response(200, json={"jobs": [{"id": i, "title": t, "absolute_url": f"https://x.com/{i}", "location": {"name": "Austin, TX"}} for i, t in jobs]})


CHALLENGE = httpx.Response(429, headers={"cf-mitigated": "challenge"}, text="Just a moment...")


def rows(sql, *a):
    with store.db() as con:
        return [dict(r) for r in con.execute(sql, a)]


async def test_falls_back_to_next_source_and_reads_details():
    def h(r):
        if "workday" in r.url.host:
            raise AssertionError("workday must be tried last")
        if r.url.path.endswith("/jobs"):
            return gh((1, "Vulnerability Analyst"), (2, "Cook"))
        if r.url.path.endswith("/jobs/1"):
            return httpx.Response(200, json={"content": "&lt;p&gt;Hybrid role, 3 days per week in the office&lt;/p&gt;"})
        return httpx.Response(404)
    c = co(1, WD("a"), {"ats": "jibe", "host": "careers.gone.com"}, GH)
    assert await scan_company(mk(h), c, WorkdayGate(), None, CFG) == ("ok", 1, 1)
    (j,) = rows("SELECT * FROM jobs WHERE matched=1")
    assert [r["title"] for r in rows("SELECT * FROM jobs WHERE matched=0")] == ["Cook"]
    assert j["work_mode"] == "hybrid" and j["detailed"] == 1 and "3 days per week" in j["work_mode_why"]


async def test_workday_gate_closes_after_three_challenges():
    hits = []

    def h(r):
        hits.append(r.url.host)
        return CHALLENGE
    c, gate = mk(h), WorkdayGate()
    for i, t in enumerate("abcdef", 1):
        assert (await scan_company(c, co(i, WD(t)), gate, None, CFG))[0] == "blocked"
    assert len(set(hits)) == 3 and len(hits) == 3
    b = rows("SELECT * FROM boards WHERE company_id=6")[0]
    assert "skipped for the rest of this scan" in b["message"] and json.loads(b["source"])["tenant"] == "f"


async def test_slow_workday_does_not_hold_up_other_companies():
    """With one main slot, a company waiting on Workday must let the next company go first."""
    order = []

    async def h(r):
        if "workday" in r.url.host:
            if r.url.path == "/robots.txt":
                return httpx.Response(404)
            await asyncio.sleep(0.05)
            order.append("workday")
            return httpx.Response(200, json={"total": 1, "jobPostings": [{"title": "Cook", "externalPath": "/job/a/b_R1"}]})
        order.append("other")
        return gh((1, "Cook"))
    c = Client(min_delay=0, transport=httpx.MockTransport(h), check_dns=False)
    c.respect_robots = False
    s = Scanner()
    s.state = {"running": True, "scope": "t", "total": 2, "done": 0, "found": 0, "new": 0, "active": [], "status": {}, "requests": 0, "t0": 0}
    store_settings = store.settings
    store.settings = lambda: {**store_settings(), "companies_at_once": 1}
    try:
        await s._run([co(1, WD("a")), co(2, GH)], "t", c)
    finally:
        store.settings = store_settings
    assert s.state["status"] == {"ok": 2} and order.index("other") < len(order) - 2


async def test_closed_postings_retire_only_after_a_complete_read():
    state = {"jobs": [(1, "Vulnerability Analyst"), (2, "GRC Analyst")], "fail": False}

    def h(r):
        if state["fail"]:
            return httpx.Response(500)
        return gh(*state["jobs"]) if r.url.path.endswith("/jobs") else httpx.Response(200, json={"content": "x"})
    c = mk(h)
    await scan_company(c, co(1, GH), WorkdayGate(), None, CFG)
    assert len(rows("SELECT * FROM jobs WHERE active=1")) == 2
    state["jobs"] = [(2, "GRC Analyst")]
    assert await scan_company(c, co(1, GH), WorkdayGate(), None, CFG) == ("ok", 1, 0)
    assert [j["title"] for j in rows("SELECT * FROM jobs WHERE active=1")] == ["GRC Analyst"]


async def test_unreadable_site_keeps_earlier_results(monkeypatch):
    async def nosleep(_s):
        return None
    c = mk(lambda r: gh((2, "GRC Analyst")) if r.url.path.endswith("/jobs") else httpx.Response(200, json={"content": "x"}))
    await scan_company(c, co(1, GH), WorkdayGate(), None, CFG)
    c2 = mk(lambda r: CHALLENGE)
    assert (await scan_company(c2, co(1, GH), WorkdayGate(), None, CFG))[0] == "blocked"
    assert len(rows("SELECT * FROM jobs WHERE active=1")) == 1


async def test_partial_reads_let_old_postings_lapse():
    n = {"calls": 0}

    def h(r):
        n["calls"] += 1
        if n["calls"] > 1:
            return httpx.Response(400)
        return httpx.Response(200, json={"totalFound": 300, "content": [{"id": str(i), "name": "GRC Analyst", "location": {}} for i in range(100)]})
    with store.db() as con:
        for k, seen in (("old", "2020-01-01T00:00:00Z"), ("recent", store.now())):
            store.upsert_job(con, 1, 1, {"ext_key": k, "platform": "P", "title": "GRC", "url": "https://x.com", "categories": ["grc"], "work_mode": "unknown", "work_mode_why": "", "locations": [], "countries": [], "raw_locations": []})
            con.execute("UPDATE jobs SET last_seen=? WHERE ext_key=?", (seen, k))
    status, _, _ = await scan_company(mk(h), co(1, {"ats": "smartrecruiters", "slug": "a"}), WorkdayGate(), None, CFG | {"details_per_company": 0})
    live = {r["ext_key"] for r in rows("SELECT ext_key FROM jobs WHERE active=1")}
    assert status == "partial" and "old" not in live and "recent" in live and len(live) == 101


async def test_one_failure_does_not_end_the_scan_and_stop_works():
    def h(r):
        if "/bad/" in r.url.path:
            return httpx.Response(200, text="not json")
        return gh((1, "AppSec Engineer")) if r.url.path.endswith("/jobs") else httpx.Response(200, json={"content": "x"})
    s = Scanner()
    cos = [co(1, {"ats": "greenhouse", "slug": "bad"}), co(2, GH), co(3, {"ats": "manual", "url": "https://x.com"})]
    s.state = {"running": True, "scope": "t", "total": 3, "done": 0, "found": 0, "new": 0, "active": [], "status": {}, "requests": 0, "t0": 0}
    await s._run(cos, "t", mk(h))
    assert s.state["status"] == {"failed": 1, "ok": 1, "manual": 1} and s.state["done"] == 3 and s.state["new"] == 1
    assert rows("SELECT * FROM scans")[0]["read_ok"] == 1


async def test_auto_source_is_discovered_once_then_cached():
    n = {"page": 0}

    def h(r):
        if r.url.host == "careers.co1.com":
            n["page"] += 1
            return httpx.Response(200, text='<a href="https://job-boards.greenhouse.io/acme">Jobs</a>')
        if r.url.host == "boards-api.greenhouse.io":
            return gh((1, "AppSec Engineer")) if r.url.path.endswith("/jobs") else httpx.Response(200, json={"content": "x"})
        return httpx.Response(404)
    c = mk(h)
    for _ in range(2):
        assert (await scan_company(c, co(1, {"ats": "auto"}), WorkdayGate(), None, CFG))[0] == "ok"
    assert n["page"] == 1


# ---------------------------------------------------------------- HTTP API

@pytest.fixture
def api(monkeypatch):
    from starlette.testclient import TestClient
    from app import main
    with TestClient(main.app, base_url="http://127.0.0.1:8765") as t:
        yield t


H = {"x-app": "pinpoint"}


def seed():
    with store.db() as con:
        store.upsert_job(con, 1, 1, {"ext_key": "x:1", "platform": "P", "title": "=cmd|'/c calc'!A0 GRC Analyst", "url": "https://x.com/1", "categories": ["grc"], "work_mode": "onsite",
                                     "work_mode_why": "w", "locations": ["Austin, TX"], "countries": ["United States"], "raw_locations": ["Austin, TX"], "hint": None, "posted": None, "salary": None,
                                     "description": "d", "detailed": 1})


def test_api_guards(api):
    assert api.get("/api/jobs").status_code == 200
    assert api.get("/api/jobs", headers={"host": "evil.example"}).status_code == 421
    assert api.post("/api/scan", json={"scope": "all"}).status_code == 403
    assert api.post("/api/scan", json={"scope": "all"}, headers={**H, "origin": "https://evil.example"}).status_code == 403
    assert api.post("/api/scan", json={"scope": "nope"}, headers=H).status_code == 400
    assert "default-src 'none'" in api.get("/").headers["content-security-policy"]
    assert api.get("/static/../store.py").status_code == 404


def test_api_jobs_marks_export(api):
    seed()
    j = api.get("/api/jobs").json()["jobs"][0]
    assert api.post(f"/api/jobs/{j['id']}/mark", json={"mark": "saved"}, headers=H).status_code == 200
    assert api.post(f"/api/jobs/{j['id']}/mark", json={"mark": "x"}, headers=H).status_code == 400
    assert api.get(f"/api/jobs/{j['id']}").json()["mark"] == "saved"
    csv = api.post("/api/export", json={"ids": [j["id"]]}, headers=H).text
    assert ",'=cmd" in csv or ',"\'=cmd' in csv
    assert "Austin, TX" in csv and "On-site" in csv


def test_api_search(api):
    seed()
    assert len(api.get("/api/search", params={"q": "grc analyst"}).json()["ids"]) == 1
    assert api.get("/api/search", params={"q": "100%_"}).json()["ids"] == []


def test_api_search_only_applied(api):
    """The Applied tab searches descriptions too, but only those of jobs you applied to."""
    seed()
    find = lambda **p: api.get("/api/search", params={"q": "grc", **p}).json()["ids"]  # noqa: E731
    i = find()[0]
    assert find(applied="1") == []
    assert api.post(f"/api/jobs/{i}/mark", json={"mark": "applied"}, headers=H).status_code == 200
    assert find(applied="1") == [i] and i in find()
    assert find(applied="1", q="nosuchword") == []


def test_api_companies(api):
    c = api.get("/api/companies").json()["companies"]
    assert len(c) == 718 and all(x["links"] and all(l["url"].startswith("https://") for l in x["links"]) for x in c)
    assert api.post("/api/companies/1/source", json={"url": "http://x.com"}, headers=H).status_code == 400
    assert api.post("/api/companies/1/source", json={"url": "jobs.x.com"}, headers=H).status_code == 200
    assert api.post("/api/companies/9999/source", json={"url": "jobs.x.com"}, headers=H).status_code == 404


def test_registry_is_complete():
    cs = store.companies()
    from app.adapters import SEARCH, search_link
    need = {"workday": {"host", "tenant", "site"}, "oracle": {"host", "site"}, "phenom": {"url", "prefix"}, "eightfold": {"host", "domain"}, "radancy": {"host"},
            "successfactors": {"base"}, "icims": {"host"}, "jibe": {"host"}, "smartrecruiters": {"slug"}, "greenhouse": {"slug"}, "avature": {"url"}, "taleo": {"host", "section"}, "manual": {"url"}}
    assert len(cs) == 718 and len({c["id"] for c in cs}) == 718 and len({c["name"] for c in cs}) == 718
    groups = __import__("collections").Counter(c["group"] for c in cs)
    assert groups == {"Largest US companies": 500, "Tech & security": 195, "Large private companies": 23}
    from app.companies import name_key, registrable
    assert len({registrable(c["domain"]) for c in cs}) == 718 and len({name_key(c["name"]) for c in cs}) == 718  # no company twice
    for c in cs:
        assert c["sources"], c["name"]
        for s in c["sources"]:
            assert s["ats"] in SEARCH or s["ats"] in ("auto", "manual"), (c["name"], s)
            assert need.get(s["ats"], set()) <= s.keys(), (c["name"], s)
            if s["ats"] != "auto" or s.get("url"):
                assert (search_link(s, "x") or "").startswith("https://"), (c["name"], s)
