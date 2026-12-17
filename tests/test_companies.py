"""Adding your own companies: reading a pasted list, checking it, adding, removing, and backups."""
import httpx
import pytest

from app import companies as C
from app import main, store
from app.discover import discover

H = {"x-app": "pinpoint"}
BIG = [{"id": 1, "name": "Amazon.com, Inc.", "domain": "amazon.com", "group": C.LARGEST}, {"id": 2, "name": "Booz Allen Hamilton Holding", "domain": "boozallen.com", "group": C.LARGEST}]


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(store, "ROOT", tmp_path)
    monkeypatch.setattr(store, "DB", tmp_path / "t.db")
    store.init()


@pytest.fixture
def api():
    from starlette.testclient import TestClient
    with TestClient(main.app, base_url="http://127.0.0.1:8765") as t:
        yield t


def check(text, existing=BIG):
    rows, problem = C.parse(text)
    assert not problem, problem
    return [(r["name"], r["status"], r["domain"], r["group"]) for r in C.check(rows, existing)]


# ---------------------------------------------------------------- reading a list

@pytest.mark.parametrize("text", [
    "name,website\nCrowdStrike,crowdstrike.com",
    "Company Name,Domain\nCrowdStrike,https://www.crowdstrike.com/",
    "```csv\nname,website,careers_page,group\nCrowdStrike,crowdstrike.com,,\n```",  # as an AI chat answers
    "name\twebsite\nCrowdStrike\tcrowdstrike.com",  # pasted from a spreadsheet
    "CrowdStrike,crowdstrike.com",  # no header: name, website, careers page, group
    "﻿name;website\nCrowdStrike;crowdstrike.com\n\n",
])
def test_lists_in_many_shapes_are_read(text):
    assert check(text) == [("CrowdStrike", "new", "crowdstrike.com", C.MINE)]


@pytest.mark.parametrize("text, words", [("", "Paste"), ("name,careers_page\nA,b.com", "both"), ("name,website\n" + "A,a.com\n" * 1001, "up to 1,000")])
def test_unreadable_lists_say_why(text, words):
    rows, problem = C.parse(text)
    assert not rows and words in problem


def test_each_line_is_judged():
    text = """name,website,careers_page,group
Amazon,amazon.com,,
Booz Allen Hamilton,boozallen.co,,
Acme,https://jobs.acme.co.uk/openings,,Banks
Acme Ltd,acme.co.uk,,
Other,other.co.uk,,
,nameless.com,,
Router,192.168.1.1,,
Home,localhost,,
Intranet,wiki.corp,,
Nosite,,,
Bad page,bad.com,ftp://bad.com/jobs,
"""
    rows, _ = C.parse(text)
    got = C.check(rows, BIG)
    assert [(r["name"], r["status"]) for r in got] == [
        ("Amazon", "listed"), ("Booz Allen Hamilton", "listed"),  # by website, then by name without "Holding"
        ("Acme", "new"), ("Acme Ltd", "repeat"), ("Other", "new"),  # acme.co.uk and other.co.uk are different companies
        ("", "problem"), ("Router", "problem"), ("Home", "problem"), ("Intranet", "problem"), ("Nosite", "problem"), ("Bad page", "problem")]
    acme = got[2]
    assert acme["domain"] == "acme.co.uk" and acme["careers_page"] == "https://jobs.acme.co.uk/openings" and acme["group"] == "Banks"
    assert "Amazon.com, Inc." in got[0]["note"] and "line 4" in got[3]["note"]


# ---------------------------------------------------------------- the app

LIST = "name,website,careers_page,group\nAcme Robotics,acmerobotics.com,,Robots\nZeta Labs,zetalabs.io,https://zetalabs.io/careers,\nAmazon,amazon.com,,\n"


def test_check_then_add_then_remove(api):
    assert api.post("/api/companies/add", json={"text": LIST}).status_code == 403  # needs the app's own header
    r = api.post("/api/companies/check", json={"text": LIST}, headers=H).json()
    assert r["counts"] == {"new": 2, "listed": 1, "repeat": 0, "problem": 0}
    assert api.get("/api/companies").json()["companies"][-1]["name"] != "Zeta Labs"  # checking adds nothing
    assert api.post("/api/companies/add", json={"text": LIST}, headers=H).json() == {"added": 2, "skipped": 1}
    cos = {c["name"]: c for c in api.get("/api/companies").json()["companies"]}
    acme, zeta = cos["Acme Robotics"], cos["Zeta Labs"]
    assert (acme["group"], zeta["group"], acme["added"], cos["Amazon"]["added"]) == ("Robots", C.MINE, True, False)
    assert acme["id"] >= store.ADDED_FROM and {"label": "Careers page", "url": "https://zetalabs.io/careers"} in zeta["links"]
    assert api.post("/api/companies/add", json={"text": LIST}, headers=H).status_code == 400  # nothing new the second time

    # it can be scanned like any other: alone, in its group, in a list
    started = []
    main.scanner.start, was = (lambda todo, scope: started.append(([c["name"] for c in todo], scope)) or True), main.scanner.start
    try:
        api.post("/api/scan", json={"scope": "group", "group": "Robots"}, headers=H)
        api.post("/api/scan", json={"scope": "one", "id": zeta["id"]}, headers=H)
    finally:
        main.scanner.start = was
    assert started == [(["Acme Robotics"], "group"), (["Zeta Labs"], "one")]
    lid = api.post("/api/lists", json={"name": "Mine", "companies": [acme["id"], 1]}, headers=H).json()["id"]

    # a job there, one of them saved
    with store.db() as con:
        for k, t in (("a", "Robot Security Engineer"), ("b", "Robot GRC Analyst")):
            store.upsert_job(con, acme["id"], 1, {"ext_key": k, "platform": "x", "title": t, "url": f"https://acmerobotics.com/{k}", "categories": ["appsec"],
                                                  "work_mode": "remote", "work_mode_why": "", "locations": [], "countries": [], "raw_locations": []})
        con.execute("UPDATE jobs SET mark='saved' WHERE ext_key='b'")
    assert {j["company"] for j in api.get("/api/jobs").json()["jobs"]} == {"Acme Robotics"}

    # removing: only added companies; its unsaved jobs go, saved ones stay with the company's name; lists forget it
    assert api.post("/api/companies/remove", json={"id": 1}, headers=H).status_code == 404
    assert api.post("/api/companies/remove", json={"id": acme["id"]}, headers=H).json() == {"ok": True}
    assert "Acme Robotics" not in {c["name"] for c in api.get("/api/companies").json()["companies"]}
    assert [(j["title"], j["company"]) for j in api.get("/api/jobs").json()["jobs"]] == [("Robot GRC Analyst", "Acme Robotics")]
    assert next(x for x in api.get("/api/lists").json()["lists"] if x["id"] == lid)["companies"] == [1]

    # adding it again brings back the same company, so its jobs are found again
    assert api.post("/api/companies/check", json={"text": LIST}, headers=H).json()["counts"]["new"] == 1
    api.post("/api/companies/add", json={"text": LIST}, headers=H)
    assert next(c for c in api.get("/api/companies").json()["companies"] if c["name"] == "Acme Robotics")["id"] == acme["id"]
    assert len(api.get("/api/jobs").json()["jobs"]) == 2


def test_backup_brings_added_companies_to_a_fresh_copy(api, tmp_path, monkeypatch):
    api.post("/api/companies/add", json={"text": "name,website,careers_page,group\nFirst,first.com,,\nAcme Robotics,acmerobotics.com,https://acmerobotics.com/jobs,Robots"}, headers=H)
    acme = next(c for c in api.get("/api/companies").json()["companies"] if c["name"] == "Acme Robotics")
    with store.db() as con:
        store.upsert_job(con, acme["id"], 1, {"ext_key": "a", "platform": "x", "title": "Robot Security Engineer", "url": "https://acmerobotics.com/a",
                                              "categories": ["appsec"], "work_mode": "remote", "work_mode_why": "", "locations": [], "countries": [], "raw_locations": []})
        con.execute("UPDATE jobs SET mark='applied', applied_on='2026-12-01'")
    backup = api.get("/api/marks/backup").json()
    assert backup["kind"] == "pinpoint-backup" and {c["name"] for c in backup["companies"]} == {"First", "Acme Robotics"}

    monkeypatch.setattr(store, "DB", tmp_path / "fresh.db")  # a new computer: someone else's company already took the first id
    store.init()
    api.post("/api/companies/add", json={"text": "name,website\nSomeone Else,someoneelse.com"}, headers=H)
    r = api.post("/api/marks/restore", json=backup, headers=H).json()
    assert r["added"] == 1
    cos = {c["name"]: c for c in api.get("/api/companies").json()["companies"]}
    assert {"First", "Acme Robotics", "Someone Else"} <= cos.keys() and cos["Acme Robotics"]["group"] == "Robots"
    [j] = api.get("/api/jobs").json()["jobs"]
    assert (j["company"], j["company_id"], j["mark"], j["applied_on"]) == ("Acme Robotics", cos["Acme Robotics"]["id"], "applied", "2026-12-01")
    assert cos["Acme Robotics"]["id"] != acme["id"]  # a new id here, and the job followed it


# ---------------------------------------------------------------- finding the careers page

async def test_a_careers_page_that_leads_nowhere_falls_back_to_the_usual_places():
    seen = []

    def h(req):
        seen.append(str(req.url))
        if req.url.host == "careers.acme.com":
            return httpx.Response(200, text='<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>')
        return httpx.Response(404)
    from app.http import Client
    c = Client(min_delay=0, transport=httpx.MockTransport(lambda r: httpx.Response(404) if r.url.path == "/robots.txt" else h(r)), check_dns=False)
    got, landed = await discover(c, {"name": "Acme", "domain": "acme.com"}, ["https://acme.com/wrong-page"])
    assert got[0]["ats"] == "greenhouse" and landed == "https://careers.acme.com"
    assert [u for u in seen if "robots" not in u][:2] == ["https://acme.com/wrong-page", "https://careers.acme.com"]


async def test_a_careers_page_that_works_needs_nothing_else():
    seen = []

    def h(req):
        seen.append(req.url.host)
        return httpx.Response(200, text='<script src="https://boards.greenhouse.io/embed/job_board/js?for=acme"></script>')
    from app.http import Client
    c = Client(min_delay=0, transport=httpx.MockTransport(lambda r: httpx.Response(404) if r.url.path == "/robots.txt" else h(r)), check_dns=False)
    await discover(c, {"name": "Acme", "domain": "acme.com"}, ["https://acme.com/jobs"])
    assert set(seen) == {"acme.com"}
