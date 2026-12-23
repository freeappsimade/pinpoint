"""The editable filters: checking, saving, undoing, previewing, upgrading, and what they do to a scan."""
import asyncio
import copy
import json
import random
import sqlite3

import httpx
import pytest

from app import adapters as A
from app import classify, filters, main, store
from app.classify import Plan, Rules, rules
from app.http import Client
from app.scan import Scanner, WorkdayGate, scan_company

CFG = {"details_per_company": 40}
GH = {"ats": "greenhouse", "slug": "acme"}
SR = {"ats": "smartrecruiters", "slug": "acme"}


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    monkeypatch.setattr(store, "ROOT", tmp_path)
    monkeypatch.setattr(store, "DB", tmp_path / "t.db")
    monkeypatch.setattr(classify, "_active", None)
    monkeypatch.setattr(filters, "_notice", "")
    store.init()


@pytest.fixture
def on():
    filters.activate()


def D():
    return copy.deepcopy(rules().doc)


def cat(doc, cid):
    return next(c for c in doc["categories"] if c["id"] == cid)


def rows(sql, *a):
    with store.db() as con:
        return [dict(r) for r in con.execute(sql, a)]


def mk(handler):
    return Client(min_delay=0, transport=httpx.MockTransport(lambda r: httpx.Response(404) if r.url.path == "/robots.txt" else handler(r)), check_dns=False)


def co(i, *sources):
    return {"id": i, "name": f"Co{i}", "domain": f"co{i}.com", "sources": list(sources)}


def board(*jobs, detail="x"):
    def h(r):
        if r.url.path.endswith("/jobs"):
            return httpx.Response(200, json={"jobs": [{"id": i, "title": t, "absolute_url": f"https://x.com/{i}", "location": {"name": "Austin, TX"}} for i, t in jobs]})
        return httpx.Response(200, json={"content": detail})
    return mk(h)


def seed(titles, company=1):
    with store.db() as con:
        store.upsert_dropped(con, company, 1, "", [(f"t:{company}:{i}", "P", t, f"https://x.com/{i}", ["Austin, TX"], None, None) for i, t in enumerate(titles)])
    filters.reclassify()


def shown():
    return sorted(r["title"] for r in rows("SELECT title FROM jobs WHERE active=1 AND matched=1"))


# ---------------------------------------------------------------- checking

def test_shipped_defaults_are_clean():
    doc, errs = filters.validate(filters.defaults())
    assert errs == [] and doc == filters.defaults() and filters.warnings(doc) == []


@pytest.mark.parametrize("change,path,words", [
    (lambda d: d["search"]["terms"].append({"term": "vuln*", "on": True}), "search.terms", "don't understand *"),
    (lambda d: d["search"]["terms"].append({"term": 'a"b;c', "on": True}), "search.terms", "trip over"),
    (lambda d: d["search"]["terms"].append({"term": "x", "on": True}), "search.terms", "between 2"),
    (lambda d: d["search"].update(terms=[], broad={"on": False, "term": ""}), "search.terms", "at least one"),
    (lambda d: d["search"].update(broad={"on": True, "term": ""}), "search.broad", "Enter the word"),
    (lambda d: d["search"].update(broad={"on": True, "term": "cyber security"}), "search.broad", "single word"),
    (lambda d: d["search"].update(depth=5), "search.depth", "whole number"),
    (lambda d: d["search"].update(depth="200"), "search.depth", "whole number"),
    (lambda d: d["search"].update(depth=True), "search.depth", "whole number"),
    (lambda d: d["search"].update(terms=[{"term": f"term {i}", "on": True} for i in range(41)]), "search.terms", "limit is 40"),
    (lambda d: cat(d, "vuln")["title"].append("*"), "categories.0.title", "almost anything"),
    (lambda d: cat(d, "vuln")["title"].append("a*"), "categories.0.title", "almost anything"),
    (lambda d: cat(d, "vuln")["title"].append("a*b*c*d*e"), "categories.0.title", "wildcards"),
    (lambda d: cat(d, "vuln")["title"].append("ab**"), "categories.0.title", "wildcards"),
    (lambda d: cat(d, "vuln")["title"].append("x" * 61), "categories.0.title", "too long"),
    (lambda d: cat(d, "vuln").update(title=[]), "categories.0.title", "never match"),
    (lambda d: cat(d, "vuln").update(label=" "), "categories.0.label", "name"),
    (lambda d: cat(d, "vuln").update(label="application SECURITY"), "categories.1.label", "Two categories"),
    (lambda d: cat(d, "vuln").update(id="Bad Id"), "categories.0", "id"),
    (lambda d: [c.update(on=False) for c in d["categories"]], "categories", "at least one category"),
    (lambda d: d.update(drop="guard"), "drop", "list"),
    (lambda d: d.update(drop=[1]), "drop", "must be text"),
    (lambda d: d.update(version=3), "", "isn't a filter file"),
])
def test_bad_input_is_refused_with_a_reason(change, path, words, on):
    d = D()
    change(d)
    doc, errs = filters.validate(d)
    assert doc is None and any(e["path"] == path and words in e["message"] for e in errs), errs
    with pytest.raises(filters.Invalid):
        filters.save(d, rules().rev)
    assert len(rows("SELECT * FROM filter_revs")) == 1


def test_input_is_tidied(on):
    d = D()
    cat(d, "vuln")["title"] += ["  Zero   Day ", "zero day", "Governance, Risk", "", "bad\x00char"]
    doc, errs = filters.validate(d)
    assert not errs and cat(doc, "vuln")["title"][-3:] == ["zero day", "governance risk", "bad char"]


def test_random_junk_never_crashes_the_checker():
    rnd = random.Random(7)
    junk = [None, True, 0, -1, 1.5, "", "x" * 500, "\x00", [], {}, [[]], {"a": []}, "security", ["**"], float("inf")]

    def spoil(x, rate):
        if rnd.random() < rate:
            return rnd.choice(junk)
        if isinstance(x, dict):
            return {k: spoil(v, rate) for k, v in x.items() if rnd.random() > rate / 2}
        if isinstance(x, list):
            return [spoil(v, rate) for v in x]
        return x
    ok = 0
    for i in range(600):
        doc, errs = filters.validate(spoil(filters.defaults(), 0.001 if i % 2 else 0.05))
        assert (doc is None) == bool(errs)
        if doc:
            ok += 1
            Rules(doc).categories("Senior Security Engineer")
            assert filters.validate(doc) == (doc, [])  # checking a checked document changes nothing
    assert ok


def test_wildcards_stay_fast():
    import time
    d = filters.defaults()
    d["categories"][0]["title"] = ["aa*aa*aa*b", "*a*a*aa"]
    doc, errs = filters.validate(d)
    assert not errs
    t = time.time()
    Rules(doc).categories("a" * 300)
    assert time.time() - t < 1


# ---------------------------------------------------------------- saving

def test_adding_a_phrase_brings_back_postings_already_seen(on):
    d = D()
    cat(d, "prodsec")["title"].remove("psirt")
    filters.save(d, rules().rev)
    seed(["PSIRT Manager", "Cook", "AppSec Engineer"])
    assert shown() == ["AppSec Engineer"]
    d = D()
    cat(d, "prodsec")["title"].append("psirt")
    r = filters.save(d, rules().rev)
    assert (r["added"], r["removed"], r["rescan"], r["details"]) == (1, 0, False, 2)
    j = rows("SELECT * FROM jobs WHERE title='PSIRT Manager'")[0]
    assert json.loads(j["categories"]) == ["prodsec"] and json.loads(j["locations"]) == ["Austin, TX"] and j["work_mode"] == "unknown"


async def test_dropping_and_restoring_loses_nothing(on):
    c = board((1, "GRC Analyst"), detail="Hybrid role, 3 days per week in the office")
    await scan_company(c, co(1, GH), WorkdayGate(), None, CFG)
    with store.db() as con:
        con.execute("UPDATE jobs SET mark='hidden'")
    before = rows("SELECT * FROM jobs")[0]
    start = rules().doc
    d = D()
    d["drop"].append("grc")
    assert filters.save(d, rules().rev)["removed"] == 1
    await scan_company(c, co(1, GH), WorkdayGate(), None, CFG)  # a scan in between must not wipe the description
    assert shown() == []
    assert filters.save(start, rules().rev)["added"] == 1
    after = rows("SELECT * FROM jobs")[0]
    same = lambda r: {k: v for k, v in r.items() if k not in ("stamp", "last_seen")}  # noqa: E731
    assert same(before) == same(after)


def test_saved_or_applied_jobs_survive_being_filtered_out(on):
    seed(["GRC Analyst"])
    with store.db() as con:
        con.execute("UPDATE jobs SET mark='applied'")
    d = D()
    d["drop"].append("grc")
    filters.save(d, rules().rev)
    assert json.loads(main.jobs(None).body)["jobs"][0]["mark"] == "applied"


def test_two_tabs_cannot_overwrite_each_other(on):
    rev = rules().rev
    a, b = D(), D()
    a["drop"].append("intern")
    b["drop"].append("contract")
    filters.save(a, rev)
    with pytest.raises(filters.Conflict):
        filters.save(b, rev)
    assert "intern" in rules().doc["drop"] and "contract" not in rules().doc["drop"]


def test_saving_without_changes_adds_no_version(on):
    assert filters.save(D(), rules().rev)["changed"] is False
    assert len(rows("SELECT * FROM filter_revs")) == 1


def test_history_is_described_restorable_and_capped(on):
    d = D()
    d["drop"].append("intern")
    d["search"]["terms"][0]["on"] = False
    cat(d, "grc")["label"] = "GRC"
    filters.save(d, rules().rev)
    h = filters.snapshot()["history"]
    assert "“intern” to titles to drop" in h[0]["summary"] and "urned off “vulnerability management”" in h[0]["summary"] and "to “GRC”" in h[0]["summary"]
    assert filters.old_version(h[1]["rev"]) == filters.defaults()
    for i in range(60):
        d = D()
        d["drop"].append(f"word{i}")
        filters.save(d, rules().rev)
    assert len(filters.snapshot()["history"]) == filters.KEEP_REVS


def test_settings_survive_a_restart(on):
    d = D()
    d["drop"].append("intern")
    filters.save(d, rules().rev)
    classify._active = None
    filters.activate()
    assert "intern" in rules().doc["drop"]


def test_damaged_save_falls_back_to_the_one_before(on):
    d = D()
    d["drop"].append("intern")
    filters.save(d, rules().rev)
    with store.db() as con:
        con.execute("INSERT INTO filter_revs(saved_at,doc,summary,origin) VALUES('x','{broken','x','user')")
    filters.activate()
    s = filters.snapshot()
    assert "intern" in s["doc"]["drop"] and "couldn't be read" in s["notice"]
    with store.db() as con:
        con.execute("UPDATE filter_revs SET doc='[]'")
    filters.activate()
    assert filters.snapshot()["doc"] == filters.defaults()


def test_cut_off_resort_finishes_on_next_start(on, monkeypatch):
    seed(["GRC Analyst"])
    d = D()
    d["drop"].append("grc")
    real = filters.reclassify
    monkeypatch.setattr(filters, "reclassify", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        filters.save(d, rules().rev)
    monkeypatch.setattr(filters, "reclassify", real)
    classify._active = None
    filters.activate()
    assert shown() == []


# ---------------------------------------------------------------- preview

TITLES = ["PSIRT Manager", "GRC Analyst", "Cook", "Security Guard", "Application Security Engineer", "IT Audit Lead", "Cyber Risk Analyst", "Software Engineer", "Risk Manager",
          "Technology Risk Lead", "Red Team Operator", "Privacy Counsel", "Vulnerability Analyst", "Vendor Risk Analyst", "Security Officer", "Product Security Officer", "DevSecOps Engineer",
          "Fraud Analyst", "Information Security Auditor", "Threat Hunter", "Embedded Security Engineer", "Data Engineer", "IAM Engineer", "Compliance Officer", "Nurse"]


def test_preview_always_matches_what_saving_does(on):
    """Random edits, over and over: the counts shown beforehand must equal what happens."""
    rnd = random.Random(11)
    for i in range(4):
        seed([rnd.choice(TITLES) + rnd.choice(["", " II", ", Remote", " - Security"]) for _ in range(60)], company=i + 1)
    with store.db() as con:
        con.execute("UPDATE jobs SET detailed=1, description='We use SAST, DAST and Qualys with Tenable' WHERE id%3=0")
        con.execute("UPDATE jobs SET detailed=0, description='Map controls to ISO 27001, NIST CSF and SOC 2' WHERE id%3=1")  # sent along with the search results
        con.execute("UPDATE jobs SET stamp=''")
    filters.reclassify()
    words = ["analyst", "engineer", "security", "risk", "audit*", "privacy", "fraud", "officer", "red team", "cook", "nurse", "psirt", "sast", "data"]
    for _ in range(60):
        d = D()
        for _ in range(rnd.randint(1, 4)):
            spot = rnd.choice([rnd.choice(d["categories"])[rnd.choice(["title", "needs_context", "description"])], d["drop"], d["drop_unless"], d["context_words"]])
            if spot and rnd.random() < 0.5:
                spot.remove(rnd.choice(spot))
            else:
                spot.append(rnd.choice(words))
        c = rnd.choice(d["categories"])
        c[rnd.choice(["on", "catch_all"])] ^= rnd.random() < 0.3
        p = filters.preview(d, {1: "A"})
        if p["errors"]:
            continue
        was, had = len(shown()), {x["id"]: x["categories"] for x in rows("SELECT id,categories FROM jobs WHERE active=1 AND matched=1")}
        r = filters.save(d, rules().rev)
        has = {x["id"]: x["categories"] for x in rows("SELECT id,categories FROM jobs WHERE active=1 AND matched=1")}
        assert p["moved"]["total"] == sum(had[k] != has[k] for k in had.keys() & has.keys())
        again = filters.preview(D(), {})
        assert [again[k]["total"] for k in ("added", "removed", "moved")] == [0, 0, 0]  # nothing edited, nothing changes
        assert (p["added"]["total"], p["removed"]["total"]) == (r["added"], r["removed"])
        now = rows("SELECT categories FROM jobs WHERE active=1 AND matched=1")
        assert p["before"] == was and p["after"] == len(now) == was + r["added"] - r["removed"]
        tally = {}
        for x in now:
            for k in json.loads(x["categories"]):
                tally[k] = tally.get(k, 0) + 1
        assert tally == dict(p["categories"])


def test_preview_changes_nothing_and_counts_phrases(on):
    seed(TITLES)
    before = rows("SELECT * FROM jobs")
    d = D()
    cat(d, "grc")["title"].append("privacy")
    p = filters.preview(d, {1: "Acme"})
    assert p["added"]["sample"][0] == {"title": "Privacy Counsel", "company": "Acme", "from": [], "to": ["Governance, risk and compliance"]}
    assert p["phrases"]["grc.title"]["privacy"] == 1 and p["phrases"]["drop"]["security officer*"] == 2
    assert rows("SELECT * FROM jobs") == before


def test_warnings(on):
    d = D()
    d["drop"].append("grc")
    d["context_words"] = []
    w = filters.warnings(filters.validate(d)[0], {"grc": 90}, 200)
    assert any("Dropping wins" in x for x in w) and any("never match" in x for x in w) and any("too broad" in x for x in w)
    assert not filters.warnings(D(), {"grc": 90}, 200, D())  # nothing new, nothing to warn about


def test_explaining_a_title(on):
    R = rules()
    e = R.explain("Hospital Security Officer II")
    assert not e["kept"] and "security officer*" in e["dropped_by"]
    e = R.explain("Product Security Officer")
    assert e["kept"] and e["categories"] == ["prodsec"] and e["rescued_by"] == ["product security"]
    e = R.explain("Vendor Risk Analyst")
    assert not e["kept"] and {"category": "grc", "phrase": "vendor risk"} in e["needs_context"]
    for t in TITLES:
        assert R.explain(t)["kept"] == bool(R.categories(t))


def test_dropped_titles_list(on):
    seed(TITLES + ["Security Guard"])
    r = filters.dropped(D(), "")
    assert r["titles"][0] == {"title": "Security Guard", "count": 2, "dropped_by": ["security guard*"]}
    assert [x["title"] for x in filters.dropped(D(), "priv")["titles"]] == ["Privacy Counsel"]

    d = D()  # with search terms for another field, the list follows them instead of security
    d["search"] = {"broad": {"on": False, "term": ""}, "depth": 200, "terms": [{"term": "nurse practitioner", "on": True}]}
    seed(["Nurse Practitioner, Oncology", "Security Guard"], company=2)
    listed = [x["title"] for x in filters.dropped(d, "")["titles"]]
    assert "Nurse Practitioner, Oncology" in listed and "Security Guard" not in listed
    seed(["Registered Dietitian"], company=3)  # the short word "red" from "red team" mustn't pull this in
    assert "Registered Dietitian" not in [x["title"] for x in filters.dropped(D(), "")["titles"]]


# ---------------------------------------------------------------- upgrading

OLD_SCHEMA = """CREATE TABLE jobs (id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL, ext_key TEXT NOT NULL, platform TEXT NOT NULL,
  title TEXT NOT NULL, url TEXT NOT NULL, categories TEXT NOT NULL, work_mode TEXT NOT NULL, work_mode_why TEXT NOT NULL,
  locations TEXT NOT NULL, countries TEXT NOT NULL, raw_locations TEXT NOT NULL, hint TEXT, posted TEXT, salary TEXT,
  description TEXT NOT NULL DEFAULT '', detailed INTEGER NOT NULL DEFAULT 0, first_seen TEXT NOT NULL, first_scan INTEGER, last_seen TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1, mark TEXT NOT NULL DEFAULT '', UNIQUE(company_id, ext_key));
CREATE TABLE boards (company_id INTEGER PRIMARY KEY, status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '', platform TEXT, source TEXT,
  checked_at TEXT, discovered TEXT, discovered_at TEXT, careers_page TEXT, user_url TEXT);
CREATE TABLE scans (id INTEGER PRIMARY KEY, started TEXT NOT NULL, finished TEXT, companies INTEGER, read_ok INTEGER, new_jobs INTEGER, scope TEXT);
INSERT INTO jobs VALUES(1,1,'x:1','P','Product Security Engineer','https://x.com/1','["appsec"]','remote','Title','["Austin, TX"]','["United States"]','["Austin, TX"]',NULL,NULL,NULL,'fully remote role',1,'2026-12-16T00:00:00Z',1,'2026-12-16T00:00:00Z',1,'saved');
INSERT INTO boards(company_id,status,user_url) VALUES(1,'ok','https://jobs.x.com');"""


async def test_database_from_the_first_version_is_upgraded(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB", tmp_path / "old.db")
    con = sqlite3.connect(tmp_path / "old.db")
    con.executescript(OLD_SCHEMA)
    con.close()
    for _ in range(2):  # starting twice must be harmless
        store.init()
        filters.activate()
    j = rows("SELECT * FROM jobs")[0]
    assert json.loads(j["categories"]) == ["prodsec"] and j["mark"] == "saved" and j["matched"] == 1 and j["work_mode"] == "remote"
    assert rows("SELECT * FROM boards")[0]["user_url"] == "https://jobs.x.com"
    assert (await scan_company(board((1, "GRC Analyst")), co(1, GH), WorkdayGate(), None, CFG))[0] == "ok"


V1 = {"search_terms": ["privacy", "GRC"], "categories": {"grc": {"label": "GRC", "title": ["grc", "privacy"]}, "other": {"label": "Other", "title": ["cyber"], "description": []}},
      "context_words": ["it"], "exclude_title": ["guard*"], "exclude_unless": []}


def test_edited_keywords_json_is_carried_over(tmp_path):
    (tmp_path / "config" / "keywords.json").write_text(json.dumps(V1))
    filters.activate()
    s = filters.snapshot()
    assert [t["term"] for t in s["doc"]["search"]["terms"]] == ["privacy", "GRC"] and cat(s["doc"], "other")["catch_all"] and "carried over" in s["notice"]
    assert rules().categories("Privacy Analyst") == ["grc"]


@pytest.mark.parametrize("text", ["{broken", "[]", '{"search_terms": 5}', '{"categories": {"x": 1}, "search_terms": ["ab"]}'])
def test_unusable_keywords_json_means_defaults_and_a_notice(tmp_path, text):
    (tmp_path / "config" / "keywords.json").write_text(text)
    filters.activate()
    assert filters.snapshot()["doc"] == filters.defaults() and "couldn't be carried over" in filters.snapshot()["notice"]


def test_untouched_defaults_follow_new_versions_but_edits_do_not(on, monkeypatch):
    newer = filters.defaults()
    newer["drop"].append("barista")
    monkeypatch.setattr(filters, "defaults", lambda: copy.deepcopy(newer))
    filters.activate()
    assert "barista" in rules().doc["drop"]
    d = D()
    d["drop"].append("mine")
    filters.save(d, rules().rev)
    monkeypatch.setattr(filters, "defaults", lambda: {**copy.deepcopy(newer), "drop": ["other thing"]})
    filters.activate()
    assert "mine" in rules().doc["drop"]


def before_ir():
    """The defaults as they were before incident response and threat hunting, with a change of the user's own."""
    d = filters.defaults()
    d["categories"] = [c for c in d["categories"] if c["id"] not in ("ir", "hunt")]
    d["search"]["terms"] = [t for t in d["search"]["terms"] if t["term"] not in ("incident response", "threat hunting")]
    cat(d, "grc")["title"].append("my phrase")
    return d


def stored(*docs, origin="user"):
    with store.db() as con:
        con.execute("DELETE FROM prefs WHERE key='known_defaults'")
        con.execute("DELETE FROM filter_revs")
        con.executemany("INSERT INTO filter_revs(saved_at,doc,summary,origin) VALUES('2026-12-20T00:00:00Z',?,'x',?)", [(json.dumps(d), origin) for d in docs])
    filters.activate()


NEW = {"types": ["Incident response", "Threat hunting (mid-level)"], "terms": ["incident response", "threat hunting"]}
NONE = {"types": [], "terms": []}


def test_new_defaults_are_offered_to_people_with_their_own_settings(on):
    assert filters.whats_new() == NONE  # a new copy already has them
    stored(before_ir())
    assert filters.whats_new() == NEW and "ir" not in rules().labels
    old = D()
    r = filters.answer_new(True)
    assert r["changed"] and r["rescan"] and filters.whats_new() == NONE
    assert [c["id"] for c in D()["categories"]] == ["vuln", "appsec", "prodsec", "grc", "ir", "hunt", "other"] and "my phrase" in cat(D(), "grc")["title"]
    assert {**D(), "categories": 0, "search": 0} == {**old, "categories": 0, "search": 0} and D()["search"]["terms"][:13] == old["search"]["terms"]
    assert filters.answer_new(True)["changed"] is False
    filters.save(old, rules().rev)  # taking them out again, or loading an older version, isn't a reason to ask again
    filters.activate()
    assert filters.whats_new() == NONE


def test_new_defaults_can_be_turned_down_for_good(on):
    stored(before_ir())
    was = rules().rev
    r = filters.answer_new(False)
    assert not r["changed"] and rules().rev == was and filters.whats_new() == NONE and "ir" not in rules().labels
    filters.activate()
    assert filters.whats_new() == NONE


def test_only_what_was_never_there_is_offered(on, monkeypatch):
    mine = before_ir()
    mine["categories"] = [c for c in mine["categories"] if c["id"] != "vuln"]  # deleted by the user
    mine["categories"].append({**cat(filters.defaults(), "ir"), "id": "incident-response", "label": "incident response"})  # made by hand
    mine["search"]["terms"] = [{"term": "Threat Hunting", "on": False}]
    stored(mine)
    assert filters.whats_new() == {"types": ["Threat hunting (mid-level)"], "terms": ["incident response"]}
    stored(filters.defaults(), before_ir())  # had them once, went back
    assert filters.whats_new() == NONE
    later = filters.defaults()
    later["categories"].insert(0, {**cat(later, "ir"), "id": "cloud", "label": "Cloud security"})
    monkeypatch.setattr(filters, "defaults", lambda: copy.deepcopy(later))
    assert filters.whats_new() == {"types": ["Cloud security"], "terms": []}  # the next update is offered too


def test_people_on_the_defaults_get_new_ones_without_being_asked(on):
    d = before_ir()
    cat(d, "grc")["title"].remove("my phrase")
    stored(d, origin="default")
    assert "ir" in rules().labels and filters.whats_new() == NONE


def test_the_offer_says_so_when_there_is_no_room(api):
    d = before_ir()
    d["categories"] += [{**cat(d, "grc"), "id": f"x{i}", "label": f"X {i}"} for i in range(15)]
    stored(d)
    assert api.get("/api/filters/new").json() == NEW
    assert api.post("/api/filters/new", json={"add": True}).status_code == 403 and api.post("/api/filters/new", json={}, headers=H).status_code == 400
    r = api.post("/api/filters/new", json={"add": True}, headers=H)
    assert r.status_code == 422 and "Too many categories" in r.json()["error"] and api.get("/api/filters/new").json() == NEW
    r = api.post("/api/filters/new", json={"add": False}, headers=H)
    assert r.status_code == 200 and api.get("/api/filters/new").json() == NONE


def test_stored_language_copies_are_folded_into_one_keeping_marks():
    url = "https://careers.acme.com{}/senior-vulnerability-management-analyst/job/R-98922"
    with store.db() as con:
        for i, loc in enumerate(["/de", "", "/fr", "/ja"]):
            store.upsert_job(con, 1, 1, {"ext_key": "sitemap:" + url.format(loc), "platform": "Company site", "title": "Senior Vulnerability Management Analyst",
                                         "url": url.format(loc), "categories": ["vm"], "work_mode": "remote", "work_mode_why": "", "locations": [],
                                         "countries": [], "raw_locations": []})
        store.upsert_job(con, 2, 1, {"ext_key": "sitemap:https://other.com/jobs/1/analyst", "platform": "Company site", "title": "Analyst",
                                     "url": "https://other.com/jobs/1/analyst", "categories": [], "work_mode": "unknown", "work_mode_why": "",
                                     "locations": [], "countries": [], "raw_locations": []})
        con.execute("UPDATE jobs SET mark='applied', applied_on='2026-12-10', interview=1 WHERE url=?", (url.format("/fr"),))
        con.execute("UPDATE jobs SET mark='hidden' WHERE url=?", (url.format("/ja"),))
        assert store.fold_copies(con, A.language_copy) == 3
        assert store.fold_copies(con, A.language_copy) == 0  # only once
    left = rows("SELECT url, mark, applied_on, interview FROM jobs ORDER BY company_id")
    assert left == [{"url": url.format(""), "mark": "applied", "applied_on": "2026-12-10", "interview": 1},
                    {"url": "https://other.com/jobs/1/analyst", "mark": "", "applied_on": None, "interview": 0}]


# ---------------------------------------------------------------- searching

def site(n, size=10, total=True):
    """A pretend search: `n` maps a term to its titles."""
    calls = []

    async def page(term, p):
        calls.append((term, p))
        xs = n.get(term, [])
        part = xs[p * size:(p + 1) * size]
        return [A.Job(t, t, "https://x/" + t) for t in part], len(xs) if total else None
    return page, calls


SEC = [f"Security Engineer {i}" for i in range(12)]


async def test_broad_word_read_to_the_end_replaces_terms_that_contain_it():
    page, calls = site({"security": SEC, "GRC": ["GRC Analyst"], "product security": SEC[:2]})
    f = await A.sweep(page, Plan(["product security", "GRC"], "security"), 10, 100)
    assert len(f.jobs) == 13 and f.covered == ["product security"] and f.complete
    assert [t for t, _ in calls] == ["security", "security", "GRC"]
    assert len(f.terms["security"]) == 12 and f.terms["GRC"] == {"GRC Analyst"}


async def test_broad_word_with_too_many_results_is_left_after_one_page():
    page, calls = site({"security": [f"Security Engineer {i}" for i in range(500)], "product security": ["Product Security Lead"]})
    f = await A.sweep(page, Plan(["product security"], "security"), 10, 100)
    assert calls == [("security", 0), ("product security", 0)] and f.covered == [] and f.complete
    assert "Product Security Lead" in f.jobs


async def test_broad_word_alone_is_searched_in_full():
    page, calls = site({"security": [f"Security Engineer {i}" for i in range(500)]})
    f = await A.sweep(page, Plan([], "security"), 10, 100)
    assert len(f.jobs) == 500 and f.complete  # every page brought new jobs, so it read on to the end


# Past its usual limit a search reads on only while it keeps finding jobs no earlier term found

async def test_stops_at_the_limit_when_the_last_page_only_repeats():
    eng = [f"Security Engineer {i}" for i in range(300)]
    page, calls = site({"application security": eng[:150], "product security": eng[:100] + eng[150:300]})
    f = await A.sweep(page, Plan(["application security", "product security"]), 10, 100)
    # product security's first 100 were all found already: it stops at 100 and nothing is said to be missing
    assert max(p for t, p in calls if t == "product security") == 9 and f.complete and f.note == ""


async def test_reads_past_the_limit_while_new_jobs_turn_up():
    jobs = [f"Security Engineer {i}" for i in range(160)] + [f"Barista {i}" for i in range(500)]
    page, calls = site({"application security": jobs}, total=False)
    f = await A.sweep(page, Plan(["application security"]), 10, 100)
    assert len(f.jobs) == 160 and f.complete and f.note == ""
    assert max(p for _, p in calls) == 16  # pages 10 to 15 had new jobs; page 16 had none, so it stopped there


async def test_says_jobs_may_be_missing_only_at_the_furthest_point():
    page, _ = site({"application security": [f"Security Engineer {i}" for i in range(3000)]}, size=100, total=False)
    f = await A.sweep(page, Plan(["application security"]), 100, 200)
    assert len(f.jobs) == A.FURTHEST and not f.complete and f"only the top {A.FURTHEST} were read" in f.note


async def test_a_site_with_its_own_limit_is_not_read_past_it():
    page, calls = site({"application security": [f"Security Engineer {i}" for i in range(500)]}, size=20, total=False)
    f = await A.sweep(page, Plan(["application security"]), 20, 60, most=60)
    assert max(p for _, p in calls) == 2 and len(f.jobs) == 60 and not f.complete and "only the top 60" in f.note


async def test_broad_word_ahead_of_other_terms_stays_within_the_limit():
    page, calls = site({"security": [f"Security Engineer {i}" for i in range(500)], "GRC": ["GRC Analyst"]}, total=False)
    await A.sweep(page, Plan(["GRC"], "security"), 10, 100)
    assert max(p for t, p in calls if t == "security") == 9


async def test_cybersecurity_is_not_covered_by_security():
    page, _ = site({"security": SEC, "cybersecurity": ["Cybersecurity Lead"]})
    f = await A.sweep(page, Plan(["cybersecurity"], "security"), 10, 100)
    assert "Cybersecurity Lead" in f.jobs and f.covered == []


async def test_dropped_titles_are_remembered():
    page, _ = site({"security": ["Security Guard", "Security Engineer"]})
    f = await A.sweep(page, Plan([], "security"), 10, 100)
    assert set(f.seen) == {"Security Guard", "Security Engineer"} and set(f.jobs) == {"Security Engineer"}


def sr(by_term):
    from urllib.parse import parse_qs

    def h(r):
        if not r.url.path.endswith("/postings"):
            return httpx.Response(200, json={"jobAd": {"sections": {}}})
        q = parse_qs(r.url.query.decode(), keep_blank_values=True)["q"][0]
        xs = by_term.get(q, []) if q else sum(by_term.values(), [])
        return httpx.Response(200, json={"totalFound": len(xs), "content": [{"id": t, "name": t, "location": {}} for t in xs]})
    return mk(h)


def only(*terms):
    d = D()
    d["search"] = {"broad": {"on": False, "term": ""}, "depth": 200, "terms": [{"term": t, "on": True} for t in terms]}
    return d


async def test_removing_a_search_term_does_not_mark_its_jobs_closed(on):
    c = sr({"GRC": ["GRC Analyst"], "red team": ["Red Team Lead"]})
    filters.save(only("GRC", "red team"), rules().rev)
    await scan_company(c, co(1, SR), WorkdayGate(), None, CFG)
    filters.save(only("GRC"), rules().rev)
    for _ in range(3):  # not on the first scan after the change, nor on later ones
        assert (await scan_company(c, co(1, SR), WorkdayGate(), None, CFG))[0] == "ok"
        assert shown() == ["GRC Analyst", "Red Team Lead"]
    with store.db() as con:  # two weeks later it has lapsed, and normal retirement is back
        con.execute("UPDATE jobs SET last_seen='2020-01-01T00:00:00Z' WHERE title='Red Team Lead'")
        p = json.loads(con.execute("SELECT plan FROM boards").fetchone()[0])
        con.execute("UPDATE boards SET plan=?", (json.dumps({**p, "narrowed_at": "2020-01-01T00:00:00Z"}),))
    await scan_company(c, co(1, SR), WorkdayGate(), None, CFG)
    assert shown() == ["GRC Analyst"] and "narrowed_at" not in json.loads(rows("SELECT plan FROM boards")[0]["plan"])


async def test_adding_a_term_still_retires_closed_jobs(on):
    filters.save(only("GRC"), rules().rev)
    await scan_company(sr({"GRC": ["GRC Analyst", "GRC Lead"]}), co(1, SR), WorkdayGate(), None, CFG)
    filters.save(only("GRC", "red team"), rules().rev)
    await scan_company(sr({"GRC": ["GRC Analyst"]}), co(1, SR), WorkdayGate(), None, CFG)
    assert shown() == ["GRC Analyst"]


async def test_results_per_term(on):
    filters.save(only("GRC", "cybersecurity", "red team"), rules().rev)
    await scan_company(sr({"GRC": ["GRC Analyst", "Cyber GRC"], "cybersecurity": ["Cyber GRC", "Cook"]}), co(1, SR), WorkdayGate(), None, CFG)
    t = filters.snapshot()["terms"]
    assert t["grc"] == {"kept": 2, "only": 1, "sites": 1, "covered": 0} and t["cybersecurity"]["only"] == 0 and t["red team"]["kept"] == 0


async def test_filters_saved_in_the_middle_of_a_scan(on):
    """Companies read before, during and after the change must all end up sorted by the new filters."""
    changed = asyncio.Event()

    async def h(r):
        if r.url.path.endswith("/jobs/1"):
            if not changed.is_set():
                d = D()
                cat(d, "grc")["title"].append("fraud")
                d["drop"].append("guru")
                changed.set()
                await asyncio.to_thread(filters.save, d, rules().rev)
            return httpx.Response(200, json={"content": "x"})
        return httpx.Response(200, json={"jobs": [{"id": i, "title": t, "absolute_url": f"https://x.com/{i}", "location": {"name": "NYC"}} for i, t in enumerate(["Fraud Analyst", "AppSec Guru", "GRC Lead"])]})
    s = Scanner()
    s.state = {"running": True, "scope": "t", "total": 6, "done": 0, "found": 0, "new": 0, "active": [], "status": {}, "requests": 0, "t0": 0}
    await s._run([co(i, GH) for i in range(1, 7)], "t", mk(h))
    assert s.state["status"] == {"ok": 6} and shown() == ["Fraud Analyst"] * 6 + ["GRC Lead"] * 6
    assert {r["stamp"] for r in rows("SELECT DISTINCT stamp FROM jobs")} == {rules().stamp}


async def test_icims_page_count_is_trusted_over_page_size():
    card = '<li class="iCIMS_JobCardItem"><a href="https://careers-a.icims.com/jobs/{i}/x/job"><h3>GRC Analyst {i}</h3></a></li>'

    def h(r):
        p = int(dict(x.split("=") for x in r.url.query.decode().split("&"))["pr"])
        return httpx.Response(200, text=f"<b>Page {p + 1} of 3</b>" + "".join(card.replace("{i}", str(p * 10 + i + 1)) for i in range(10)))
    f = await A.icims(mk(h), {"ats": "icims", "host": "careers-a.icims.com"}, ["GRC"], 100)
    assert len(f.jobs) == 30


# ---------------------------------------------------------------- HTTP API

H = {"x-app": "pinpoint"}


@pytest.fixture
def api():
    from starlette.testclient import TestClient
    with TestClient(main.app, base_url="http://127.0.0.1:8765") as t:
        yield t


def test_api_round_trip(api):
    s = api.get("/api/filters").json()
    d = s["doc"]
    assert s["defaults"] == d and s["limits"]["terms"] == 40
    d["categories"].append({"id": "privacy", "label": "Privacy", "on": True, "shown": True, "catch_all": False, "title": ["privacy"], "needs_context": [], "description": []})
    assert api.post("/api/filters", json={"doc": d, "base_rev": s["rev"]}).status_code == 403
    r = api.post("/api/filters", json={"doc": d, "base_rev": s["rev"]}, headers=H)
    assert r.status_code == 200 and r.json()["rev"] == s["rev"] + 1
    assert {"id": "privacy", "label": "Privacy", "shown": True} in api.get("/api/jobs").json()["categories"]
    assert api.post("/api/filters", json={"doc": s["defaults"], "base_rev": s["rev"]}, headers=H).status_code == 409
    d["categories"][0]["title"] = ["*"]
    r = api.post("/api/filters", json={"doc": d, "base_rev": s["rev"] + 1}, headers=H)
    assert r.status_code == 422 and r.json()["errors"][0]["path"] == "categories.0.title"
    assert api.get(f"/api/filters/version/{s['rev']}").json()["doc"] == s["defaults"]
    assert api.get("/api/filters/version/9999").status_code == 404


def test_api_rejects_rubbish(api):
    post = lambda path, **k: api.post(path, headers=H, **k).status_code  # noqa: E731
    for path in ("/api/filters", "/api/filters/preview", "/api/filters/try", "/api/filters/file", "/api/filters/dropped"):
        assert post(path, content=b"{nope") == 400 and post(path, json=[1]) == 400
        assert post(path, content=b"[" * 100000) == 400 and post(path, content=b" " * 600000) == 413
    assert post("/api/filters", json={"doc": {}, "base_rev": "1"}) == 400
    assert post("/api/filters/file", json={"hello": 1}) == 422
    assert api.post("/api/filters/preview", json={"doc": 5}, headers=H).json()["errors"]
    assert api.post("/api/filters/file", json=V1, headers=H).json()["doc"]["version"] == 2


def test_api_try_and_scope(api):
    d = api.get("/api/filters").json()["doc"]
    r = api.post("/api/filters/try", json={"doc": d, "title": "<b>PSIRT</b> Engineer"}, headers=H).json()
    assert r["kept"] and r["categories"] == ["prodsec"]
    assert api.post("/api/scan", json={"scope": "details"}, headers=H).json()["error"] == "Nothing to scan"


def test_api_applications(api):
    from datetime import date
    cid = store.companies()[0]["id"]
    with store.db() as con:
        store.upsert_job(con, cid, 1, {"ext_key": "k", "platform": "P", "title": "AppSec Engineer", "url": "https://x.com", "categories": ["appsec"],
                                       "work_mode": "remote", "work_mode_why": "", "locations": [], "countries": [], "raw_locations": []})
    jid = api.get("/api/jobs").json()["jobs"][0]["id"]
    get = lambda: next(j for j in api.get("/api/jobs").json()["jobs"] if j["id"] == jid)  # noqa: E731
    assert (get()["applied_on"], get()["contacted"], get()["interview"]) == (None, False, False)
    assert api.post(f"/api/jobs/{jid}/mark", json={"mark": "applied"}, headers=H).json()["applied_on"] == date.today().isoformat()
    assert api.post(f"/api/jobs/{jid}/application", json={"contacted": True}).status_code == 403
    for bad in ({"contacted": "yes"}, {"applied_on": "16/12/2026"}, {"applied_on": "2026-02-30"}, {"applied_on": 5}, {}):
        assert api.post(f"/api/jobs/{jid}/application", json=bad, headers=H).status_code == 400, bad
    assert api.post("/api/jobs/999999/application", json={"interview": True}, headers=H).status_code == 404
    api.post(f"/api/jobs/{jid}/application", json={"applied_on": "2026-11-02", "contacted": True, "interview": True}, headers=H)
    assert (get()["applied_on"], get()["contacted"], get()["interview"]) == ("2026-11-02", True, True)
    api.post(f"/api/jobs/{jid}/mark", json={"mark": ""}, headers=H)  # unmarking by mistake and marking again keeps everything
    api.post(f"/api/jobs/{jid}/mark", json={"mark": "applied"}, headers=H)
    assert (get()["applied_on"], get()["contacted"], get()["interview"]) == ("2026-11-02", True, True)
    with store.db() as con:  # a rescan of the posting leaves the application alone
        store.upsert_job(con, cid, 2, {"ext_key": "k", "platform": "P", "title": "AppSec Engineer II", "url": "https://x.com", "categories": ["appsec"],
                                       "work_mode": "remote", "work_mode_why": "", "locations": [], "countries": [], "raw_locations": []})
    assert (get()["title"], get()["mark"], get()["applied_on"], get()["contacted"]) == ("AppSec Engineer II", "applied", "2026-11-02", True)
    api.post(f"/api/jobs/{jid}/application", json={"applied_on": None, "contacted": False}, headers=H)
    assert (get()["applied_on"], get()["contacted"]) == (None, False)


def test_scan_schedule(api, monkeypatch):
    from datetime import datetime, timedelta, timezone
    started = []
    monkeypatch.setattr(main.scanner, "start", lambda todo, scope: started.append((len(todo), scope)) or True)
    assert api.get("/api/schedule").json() == {"hours": 0, "choices": [0, 4, 8, 12, 24], "last": None, "next": None}
    assert not main.run_if_due()  # manual: never starts by itself
    for bad in (1, 3, "4", 4.0, True, None):
        assert api.post("/api/schedule", json={"hours": bad}, headers=H).status_code == 400, bad
    with store.db() as con:  # "every hour" saved by an earlier version now means every 4 hours
        store.set_pref(con, "scan_every_hours", 1)
    assert api.get("/api/schedule").json()["hours"] == 4
    api.post("/api/schedule", json={"hours": 0}, headers=H)
    assert api.post("/api/schedule", json={"hours": 4}).status_code == 403
    s = api.post("/api/schedule", json={"hours": 4}, headers=H).json()
    assert s["hours"] == 4 and s["last"] is None and s["next"]  # never scanned: due now
    api.post("/api/companies/skip", json={"ids": [store.companies()[0]["id"]], "skip": True}, headers=H)
    assert main.run_if_due() and started == [(len(store.companies()) - 1, "auto")]  # left-out companies stay out

    with store.db() as con:
        con.execute("INSERT INTO scans(started,finished,scope) VALUES('2026-12-16T09:00:00Z','2026-12-16T10:00:00Z','all')")
        con.execute("INSERT INTO scans(started,finished,scope) VALUES('2026-12-16T11:00:00Z','2026-12-16T11:05:00Z','one')")  # doesn't count
    s = api.get("/api/schedule").json()
    assert (s["last"], s["next"]) == ("2026-12-16T10:00:00Z", "2026-12-16T14:00:00Z")
    at = lambda h, m=0: datetime(2026, 12, 16, h, m, tzinfo=timezone.utc)  # noqa: E731
    assert not main.run_if_due(at(13, 59)) and main.run_if_due(at(14)) and len(started) == 2
    with monkeypatch.context() as m:
        m.setattr(type(main.scanner), "running", property(lambda _: True))
        assert not main.run_if_due(at(15))  # never two at once
    api.post("/api/schedule", json={"hours": 0}, headers=H)
    assert api.get("/api/schedule").json()["next"] is None


def test_search_links(api):
    g = api.get("/api/general").json()
    assert "name" not in g and [x["label"] for x in g["links"]] == ["Vulnerability", "AppSec", "GRC", "Incident response", "Threat hunting"] and g["defaults"]["links"] == g["links"]
    co_ = {"name": "Acme", "sources": [{"ats": "workday", "host": "acme.wd5.myworkdayjobs.com", "site": "Careers"}]}
    assert [x["label"] for x in main.links_for(co_, {})] == ["Vulnerability", "AppSec", "GRC", "Incident response", "Threat hunting"]
    post = lambda j: api.post("/api/general", json=j, headers=H)  # noqa: E731
    assert api.post("/api/general", json={"links": []}).status_code == 403
    for bad in ({"links": "no"}, {"links": [{"label": "", "term": "nurse"}]}, {"links": [{"label": "RN", "term": "nurse*"}]}, {"links": [{"label": "RN", "term": "x"}]},
                {"links": [{"label": "RN", "term": "nurse"}, {"label": "rn", "term": "rn"}]}, {"links": [{"label": f"L{i}", "term": "nurse"} for i in range(9)]}):
        assert post(bad).status_code == 400, bad
    r = post({"name": "ignored", "links": [{"label": " RN ", "term": "registered   nurse"}]}).json()
    assert r == {"region": ["us"], "links": [{"label": "RN", "term": "registered nurse"}], "defaults": main.GENERAL, "areas": main.AREAS}
    assert main.links_for(co_, {}) == [{"label": "Job board", "url": "https://acme.wd5.myworkdayjobs.com/Careers?q=registered%20nurse"}]  # one link reads as the board
    assert "registered" in next(c for c in api.get("/api/companies").json()["companies"] if c["links"])["links"][0]["url"]
    post({"links": []})  # no links: a plain web search for the company's careers
    assert main.links_for({"name": "Acme", "sources": [{"ats": "greenhouse", "slug": "acme"}]}, {}) == [{"label": "Web search", "url": "https://www.google.com/search?q=Acme%20careers"}]
    with store.db() as con:  # a save from the version that had an app name still loads
        store.set_pref(con, "general", {"name": "Old name", "links": [{"label": "RN", "term": "nurse"}]})
    assert api.get("/api/general").json()["links"] == [{"label": "RN", "term": "nurse"}] and "name" not in api.get("/api/general").json()


def test_where_to_look(api):
    """Any mix of the USA, Canada and Europe, or none for the whole world. It's kept with the search links, and
    changing one leaves the other alone."""
    post = lambda j: api.post("/api/general", json=j, headers=H)  # noqa: E731
    region = lambda: api.get("/api/general").json()["region"]  # noqa: E731
    assert region() == ["us"]
    for bad in ({"region": "eu"}, {"region": None}, {"region": ["mars"]}, {"region": ["us", ["ca"]]}, {"region": {"us": 1}}):
        assert post(bad).status_code == 400, bad
    assert post({"region": ["eu", "ca", "eu"]}).json()["region"] == ["ca", "eu"]
    assert post({"region": []}).json()["region"] == []
    assert post({"links": []}).json() == {"region": [], "links": [], "defaults": main.GENERAL, "areas": main.AREAS}
    assert post({"region": ["us"]}).json()["links"] == []
    post({"region": ["eu"]})
    api.post("/api/settings/reset", json={"lists": False}, headers=H)
    assert region() == ["us"]
    for old, now in (("us", ["us"]), ("world", []), ("moon", ["us"])):  # a choice saved before 1.4.0 still counts
        with store.db() as con:
            store.set_pref(con, "general", {"region": old, "links": []})
        assert region() == now


def test_areas_use_the_country_names_jobs_get():
    from app.classify import COUNTRIES, ISO2, parse_locations
    assert set(main.AREAS["ca"] + main.AREAS["eu"]) <= set(COUNTRIES.values()) | set(ISO2.values())
    for place, area in (("Austin, TX", "us"), ("Toronto, ON", "ca"), ("Ontario, CA", "us"), ("Dublin", "eu"), ("Leeds, England", "eu"), ("Munich, DE", "eu")):
        assert set(parse_locations([place])[1]) <= set(main.AREAS[area]) and parse_locations([place])[1], place


def test_reset_all_settings(api):
    post = lambda path, j: api.post(path, json=j, headers=H)  # noqa: E731
    s = api.get("/api/filters").json()
    d = s["doc"]
    d["search"]["terms"] = [{"term": "registered nurse", "on": True}]
    post("/api/filters", {"doc": d, "base_rev": s["rev"]})
    post("/api/schedule", {"hours": 12})
    post("/api/general", {"links": []})
    post("/api/lists", {"name": "Mine", "companies": [store.companies()[0]["id"]]})
    post("/api/companies/skip", {"ids": [store.companies()[1]["id"]], "skip": True})
    assert api.post("/api/settings/reset", json={"lists": False}).status_code == 403
    assert post("/api/settings/reset", {}).status_code == 400

    assert post("/api/settings/reset", {"lists": False}).json()["ok"]
    after = api.get("/api/filters").json()
    assert after["doc"] == after["defaults"] and after["rev"] == s["rev"] + 2
    assert any(t["term"] == "registered nurse" for t in api.get(f"/api/filters/version/{s['rev'] + 1}").json()["doc"]["search"]["terms"])  # still in the history
    assert api.get("/api/schedule").json()["hours"] == 0
    assert api.get("/api/general").json()["links"] == main.GENERAL["links"]
    assert [x["name"] for x in api.get("/api/lists").json()["lists"]] == ["Mine"]  # kept unless asked
    assert api.get("/api/companies").json()["companies"][1]["skip"]  # the Companies tab is left alone
    post("/api/settings/reset", {"lists": True})
    assert api.get("/api/lists").json()["lists"] == []


def test_backup_and_restore_applications(api, tmp_path, monkeypatch):
    """A backup taken from one copy of the app brings every application back into a fresh one, and repairs a damaged one."""
    row = {"platform": "Workday", "categories": ["appsec"], "work_mode": "remote", "work_mode_why": "", "locations": [], "countries": [], "raw_locations": []}
    cid = store.companies()[0]["id"]
    with store.db() as con:
        for k in "abc":
            store.upsert_job(con, cid, 1, {**row, "ext_key": k, "title": f"Job {k}", "url": f"https://x.com/{k}"})
    ids = {j["title"]: j["id"] for j in api.get("/api/jobs").json()["jobs"]}
    api.post(f"/api/jobs/{ids['Job a']}/mark", json={"mark": "applied"}, headers=H)
    api.post(f"/api/jobs/{ids['Job a']}/application", json={"applied_on": "2026-11-02", "contacted": True}, headers=H)
    api.post(f"/api/jobs/{ids['Job b']}/mark", json={"mark": "saved"}, headers=H)
    backup = api.get("/api/marks/backup").json()
    assert backup["kind"] == main.BACKUP_KIND and sorted(j["title"] for j in backup["jobs"]) == ["Job a", "Job b"]
    mine = lambda: sorted((j["title"], j["mark"], j["applied_on"], j["contacted"], j["interview"]) for j in api.get("/api/jobs").json()["jobs"] if j["mark"])  # noqa: E731
    before = mine()

    # damaged: the marks got cleared, as after a bad update
    with store.db() as con:
        con.execute("UPDATE jobs SET mark='', applied_on=NULL, contacted=0")
    assert mine() == []
    r = api.post("/api/marks/restore", json=backup, headers=H).json()
    assert (r["updated"], r["added"], mine()) == (2, 0, before)

    # a brand new copy of the app with an empty database
    monkeypatch.setattr(store, "DB", tmp_path / "empty.db")
    store.init()
    assert api.get("/api/jobs").json()["jobs"] == []
    r = api.post("/api/marks/restore", json=backup, headers=H).json()
    assert (r["updated"], r["added"], mine()) == (0, 2, before)

    assert api.post("/api/marks/restore", json=backup).status_code == 403
    for bad in ({"jobs": backup["jobs"]}, {"kind": main.BACKUP_KIND, "jobs": "x"},
                {"kind": main.BACKUP_KIND, "jobs": [{**backup["jobs"][0], "url": "javascript:alert(1)"}]},
                {"kind": main.BACKUP_KIND, "jobs": [{**backup["jobs"][0], "company_id": 99999}]}):
        assert api.post("/api/marks/restore", json=bad, headers=H).status_code == 400, bad
    odd = {**backup["jobs"][0], "ext_key": "z", "applied_on": "2026-02-30"}  # a bad date is dropped, the job still comes back
    assert api.post("/api/marks/restore", json={"kind": "f500-job-marks", "jobs": [odd]}, headers=H).json()["added"] == 1  # made by F500 Jobs


def test_subsidiary_shown_as_employer(api):
    """Berkshire Hathaway is read through GEICO's and others' job sites; their postings say so."""
    row = {"platform": "Workday", "title": "AppSec Engineer", "categories": ["appsec"], "work_mode": "remote", "work_mode_why": "", "locations": [], "countries": [], "raw_locations": []}
    with store.db() as con:
        store.upsert_job(con, 7, 1, {**row, "ext_key": "a", "url": "https://geico.wd1.myworkdayjobs.com/en-US/external/job/1"})
        store.upsert_job(con, 7, 1, {**row, "ext_key": "b", "url": "https://bnsf.jobs2web.com/job/x/2-en_US"})
        store.upsert_job(con, 7, 1, {**row, "ext_key": "c", "url": "https://fa-essf-saasfaprod1.fa.ocs.oraclecloud.com/x/3"})
        store.upsert_job(con, 1, 1, {**row, "ext_key": "d", "url": "https://amazon.jobs/x/4"})
    got = sorted(((j["company"], j["employer"]) for j in api.get("/api/jobs").json()["jobs"]), key=lambda x: (x[0], x[1] or ""))
    assert got == [(main.lookup()[1]["name"], None), ("Berkshire Hathaway", None), ("Berkshire Hathaway", "BNSF Railway"), ("Berkshire Hathaway", "GEICO")]
    ids = [j["id"] for j in api.get("/api/jobs").json()["jobs"]]
    assert "GEICO (Berkshire Hathaway)" in api.post("/api/export", json={"ids": ids}, headers=H).text


def test_scan_lists(api, monkeypatch):
    started = []
    monkeypatch.setattr(main.scanner, "start", lambda todo, scope: started.append(([c["id"] for c in todo], scope)) or True)
    monkeypatch.setattr(main.scanner, "snapshot", lambda: {})
    a, b, c = (store.companies()[i]["id"] for i in (0, 1, 2))
    post = lambda path, j: api.post(path, json=j, headers=H)  # noqa: E731
    assert api.get("/api/lists").json() == {"lists": []}
    assert api.post("/api/lists", json={"name": "Banks", "companies": [a]}).status_code == 403
    for bad in ({"name": "", "companies": [a]}, {"name": "x" * 61, "companies": [a]}, {"name": "Banks", "companies": []},
                {"name": "Banks", "companies": [10 ** 9]}, {"name": "Banks", "companies": ["1"]}, {"name": "Banks", "companies": [a], "id": 5}):
        assert post("/api/lists", bad).status_code == 400, bad
    r = post("/api/lists", {"name": "  My   banks ", "companies": [c, a, a]}).json()
    lid = r["id"]
    assert r["lists"] == [{"id": lid, "name": "My banks", "companies": [a, c]}]  # tidied, no repeats, in name order
    assert post("/api/lists", {"name": "my BANKS", "companies": [b]}).status_code == 400  # names are unique
    assert post("/api/lists", {"id": "nope", "name": "Other", "companies": [b]}).status_code == 404
    post("/api/lists", {"id": lid, "name": "My banks", "companies": [a, b, c]})
    assert api.get("/api/lists").json()["lists"][0]["companies"] == [a, c, b]  # Amazon, UnitedHealth Group, Walmart

    post("/api/companies/skip", {"ids": [b], "skip": True})
    post("/api/scan", {"scope": "list", "id": lid})
    assert started == [([a, c], "list")]  # left-out companies are skipped here too
    assert post("/api/scan", {"scope": "list", "id": "nope"}).status_code == 404
    with store.db() as con:  # a list scan doesn't move the schedule's clock
        con.execute("INSERT INTO scans(started,finished,scope) VALUES('2026-12-16T09:00:00Z','2026-12-16T10:00:00Z','all')")
        con.execute("INSERT INTO scans(started,finished,scope) VALUES('2026-12-16T12:00:00Z','2026-12-16T12:05:00Z','list')")
    assert api.get("/api/schedule").json()["last"] == "2026-12-16T10:00:00Z"

    assert post("/api/lists/delete", {"id": lid}).json() == {"lists": []}
    assert post("/api/scan", {"scope": "list", "id": lid}).status_code == 404


def test_api_left_out_companies(api, monkeypatch):
    first, second = store.companies()[0]["id"], store.companies()[1]["id"]
    with store.db() as con:
        for cid in (first, second):
            store.upsert_job(con, cid, 1, {"ext_key": f"k{cid}", "platform": "P", "title": "AppSec Engineer", "url": "https://x.com", "categories": ["appsec"],
                                           "work_mode": "remote", "work_mode_why": "", "locations": [], "countries": [], "raw_locations": []})
    assert api.post("/api/companies/skip", json={"ids": [first], "skip": True}).status_code == 403
    assert api.post("/api/companies/skip", json={"ids": [10 ** 9], "skip": True}, headers=H).status_code == 400
    assert api.post("/api/companies/skip", json={"ids": [first], "skip": True}, headers=H).json() == {"ok": True}
    assert [c["skip"] for c in api.get("/api/companies").json()["companies"][:2]] == [True, False]
    assert [j["company_id"] for j in api.get("/api/jobs").json()["jobs"]] == [second]  # a left-out company's jobs are hidden
    with store.db() as con:
        con.execute("UPDATE jobs SET mark='saved' WHERE company_id=?", (first,))
    assert len(api.get("/api/jobs").json()["jobs"]) == 2  # unless you saved them

    started = []
    monkeypatch.setattr(main.scanner, "start", lambda todo, scope: started.append([c["id"] for c in todo]) or True)
    monkeypatch.setattr(main.scanner, "snapshot", lambda: {})
    api.post("/api/scan", json={"scope": "all"}, headers=H)
    api.post("/api/scan", json={"scope": "one", "id": first}, headers=H)
    assert first not in started[0] and len(started[0]) == len(store.companies()) - 1 and started[1] == [first]
    tech = [c["id"] for c in store.companies() if c["group"] == "Tech & security"]
    api.post("/api/companies/skip", json={"ids": tech, "skip": True}, headers=H)
    assert "left out" in api.post("/api/scan", json={"scope": "group", "group": "Tech & security"}, headers=H).json()["error"]
    api.post("/api/companies/skip", json={"ids": tech[:1], "skip": False}, headers=H)
    api.post("/api/scan", json={"scope": "group", "group": "Tech & security"}, headers=H)
    assert started[2] == tech[:1]
    assert api.post("/api/scan", json={"scope": "group", "group": "No such group"}, headers=H).status_code == 404
    assert api.post("/api/scan", json={"scope": "top100"}, headers=H).status_code == 400  # ranks are gone


# ---------------------------------------------------------------- posting dates
def test_open_ended_dates():
    from datetime import date, timedelta
    from app.pages import best_date, iso_date
    back = (date.today() - timedelta(days=30)).isoformat()
    assert iso_date("Posted 30+ Days Ago") == back + "~" and iso_date("Posted 30 Days Ago") == back
    assert best_date("2026-11-20~", "2026-11-16~") == "2026-11-16~"  # seen again: never gets younger
    assert best_date("2026-11-20~", "2026-10-02") == "2026-10-02"  # an exact earlier date is better
    assert best_date("2026-12-10", "2026-10-02") == "2026-12-10"  # posted again
    assert best_date(None, "2026-10-02") == "2026-10-02" and best_date("2026-10-02~", None) == "2026-10-02~" and best_date(None, None) is None


async def test_old_posting_does_not_look_newer_after_every_scan(on, monkeypatch):
    def h(r):
        if r.method == "POST":
            return httpx.Response(200, json={"total": 1, "jobPostings": [{"title": "GRC Analyst", "externalPath": "/job/x/y_R1", "locationsText": "Austin, TX", "postedOn": "Posted 30+ Days Ago"}]})
        return httpx.Response(200, json={"jobPostingInfo": {"jobDescription": "x", "location": "Austin, TX"}})
    src = {"ats": "workday", "tenant": "acme", "host": "acme.wd1.myworkdayjobs.com", "site": "Careers"}
    c = mk(h)
    await scan_company(c, co(1, src), WorkdayGate(), 1, CFG)
    with store.db() as con:
        assert con.execute("SELECT posted FROM jobs").fetchone()[0].endswith("~")
        con.execute("UPDATE jobs SET posted='2026-01-05~'")  # as if first seen long ago
    await scan_company(c, co(1, src), WorkdayGate(), 2, CFG)
    j = main.job_dict(rows("SELECT * FROM jobs")[0])
    assert (j["posted"], j["posted_over"]) == ("2026-01-05", True)
