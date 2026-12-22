"""Each adapter against a small stand-in for its platform, shaped like the platform's real responses."""
import json
import re
from urllib.parse import parse_qs, unquote

import httpx
import pytest

from app import adapters as A
from app.http import Blocked, Client, FetchError, RobotsDisallowed, parse_robots, robots_allows
from app.discover import discover, fingerprint
from app.scan import build_row

TERMS = ["vulnerability management", "application security"]


def client(handler, **kw):
    def wrap(req):
        if req.url.path == "/robots.txt" and not kw.get("own_robots"):
            return httpx.Response(404)
        return handler(req)
    return Client(min_delay=0, transport=httpx.MockTransport(wrap), check_dns=False,
                  respect_robots=kw.get("respect_robots", True))


def has(title, term):
    return not term or term.split()[0].lower() in title.lower()


async def test_workday():
    posts = [{"title": "Vulnerability Management Analyst", "externalPath": "/job/Plano-TX/Vuln_R123", "locationsText": "2 Locations", "postedOn": "Posted 3 Days Ago", "remoteType": "Hybrid", "bulletFields": ["R123"]},
             {"title": "Cashier", "externalPath": "/job/X/Cashier_R9", "locationsText": "Plano, TX", "postedOn": "Posted Today"}]

    def h(req):
        if req.method == "POST":
            assert str(req.url) == "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/jobs"
            b = json.loads(req.content)
            hits = [p for p in posts if has(p["title"], b["searchText"])]
            return httpx.Response(200, json={"total": len(hits), "jobPostings": hits[b["offset"]:b["offset"] + b["limit"]]})
        assert req.url.path == "/wday/cxs/acme/Careers/job/Plano-TX/Vuln_R123"
        return httpx.Response(200, json={"jobPostingInfo": {"jobDescription": "<p>Run <b>Qualys</b> &amp; Tenable.</p>", "location": "Plano, TX", "additionalLocations": ["McLean, VA"], "remoteType": "Hybrid", "startDate": "2026-12-01", "country": {"descriptor": "United States of America"}}})

    src = {"ats": "workday", "host": "acme.wd5.myworkdayjobs.com", "tenant": "acme", "site": "Careers"}
    c = client(h)
    f = await A.workday(c, src, TERMS, 100)
    assert list(f.jobs) == ["R123"] and f.complete
    j = f.jobs["R123"]
    assert j.url == "https://acme.wd5.myworkdayjobs.com/Careers/job/Plano-TX/Vuln_R123"
    d = await A.workday_detail(c, src, j)
    j.locations, j.description, j.hint = d["locations"], d["description"], d["hint"]
    row = build_row(src, j, True)
    assert row["work_mode"] == "hybrid" and row["locations"] == ["Plano, TX", "McLean, VA"] and row["categories"] == ["vuln"]


async def test_oracle_keyword_and_fallback_walk():
    reqs = [{"Id": "77", "Title": "Application Security Engineer", "PrimaryLocation": "Columbus, OH, United States", "PostedDate": "2026-12-02", "WorkplaceTypeCode": "ORA_HYBRID", "WorkplaceType": "Hybrid", "secondaryLocations": [{"Name": "Plano, TX, United States"}], "ShortDescriptionStr": "x"}]

    def make(honours):
        def h(req):
            q = unquote(str(req.url))
            assert "finder=findReqs;siteNumber=CX_1," in q and "expand=requisitionList" in q
            kw = re.search(r'keyword="([^"]*)"', q)
            hits = reqs if not kw else ([r for r in reqs if has(r["Title"], kw.group(1))] if honours else [])
            return httpx.Response(200, json={"items": [{"TotalJobsCount": len(hits), "requisitionList": hits}]})
        return h

    src = {"ats": "oracle", "host": "x.fa.us2.oraclecloud.com", "site": "CX_1"}
    for honours in (True, False):
        f = await A.oracle(client(make(honours)), src, TERMS, 100)
        row = build_row(src, f.jobs["77"], False)
        assert row["work_mode"] == "hybrid" and row["locations"] == ["Columbus, OH", "Plano, TX"]


async def test_empty_board_is_not_reported_as_no_security_jobs():
    src = {"ats": "oracle", "host": "x.fa.us2.oraclecloud.com", "site": "CX_1"}
    with pytest.raises(A.EmptyBoard):
        await A.oracle(client(lambda r: httpx.Response(200, json={"items": [{"TotalJobsCount": 0, "requisitionList": []}]})), src, TERMS, 100)


async def test_phenom():
    def h(req):
        if req.url.path == "/widgets":
            b = json.loads(req.content)
            assert b["ddoKey"] == "refineSearch"
            jobs = [{"jobId": "R-5", "title": "GRC &amp; Vulnerability Lead", "multi_location": ["Remote, United States"], "postedDate": "2026-12-01T00:00:00.000+0000", "descriptionTeaser": "t"}]
            jobs = [j for j in jobs if has(j["title"], b["keywords"])]
            return httpx.Response(200, json={"refineSearch": {"status": 200, "totalHits": len(jobs), "data": {"jobs": jobs}}})
        assert req.url.path.startswith("/us/en/job/R-5/")
        return httpx.Response(200, text='<script>phApp.ddo = {"jobDetail":{"data":{"job":{"description":"<p>Long text here</p>"}}}}; phApp.x=1</script>')

    src = {"ats": "phenom", "url": "https://careers.acme.com", "prefix": "us/en", "lang": "en_us", "country": "us"}
    c = client(h)
    f = await A.phenom(c, src, TERMS, 100)
    j = f.jobs["R-5"]
    assert j.title == "GRC & Vulnerability Lead"
    assert (await A.phenom_detail(c, src, j))["description"] == "Long text here"
    row = build_row(src, j, True)
    assert row["work_mode"] == "remote" and row["locations"] == ["United States"] and row["categories"] == ["vuln", "grc"]


@pytest.mark.parametrize("kind", ["pcsx", "v2"])
async def test_eightfold(kind):
    def h(req):
        p, q = req.url.path, parse_qs(req.url.query.decode())
        pos = [{"id": 9, "name": "Vulnerability Engineer", "standardizedLocations": ["Redmond, WA, US"], "locations": ["x"], "postedTs": 1796083200, "positionUrl": "/careers/job/9", "workLocationOption": "onsite"}]
        hits = [x for x in pos if has(x["name"], q.get("query", [""])[0])]
        if p == "/api/pcsx/search":
            return httpx.Response(200, json={"data": {"count": len(hits), "positions": hits}}) if kind == "pcsx" else httpx.Response(403, json={"message": "PCSX is not enabled"})
        if p == "/api/apply/v2/jobs":
            return httpx.Response(200, json={"count": len(hits), "positions": hits})
        if p == "/api/pcsx/position_details":
            return httpx.Response(200, json={"data": {"jobDescription": "d" * 10, "efcustomTextWorkSite": ["3 days / week in-office"], "standardizedLocations": ["Redmond, WA, US"]}})
        return httpx.Response(200, json={"job_description": "this role is fully remote", "locations": ["Redmond, WA, US"]})

    src = {"ats": "eightfold", "host": "apply.careers.example.com", "domain": "example.com"}
    c = client(h)
    f = await A.eightfold(c, src, TERMS, 100)
    j = f.jobs["9"]
    assert j.hint is None  # list flag "onsite" is unreliable and must not be trusted
    assert j.posted == "2026-12-01" and j.url == "https://apply.careers.example.com/careers/job/9"
    d = await A.eightfold_detail(c, src, j)
    j.hint, j.description = d["hint"], d["description"]
    assert build_row(src, j, True)["work_mode"] == ("hybrid" if kind == "pcsx" else "remote")


async def test_radancy_sitemap_and_detail():
    sm = "".join(f"<url><loc>https://jobs.acme.com/job/{x}</loc></url>" for x in ("dallas/senior-application-security-engineer/123/999", "dallas/forklift-driver/123/998"))
    ld = {"@type": "JobPosting", "title": "Senior Application Security Engineer", "jobLocation": [{"address": {"addressLocality": "Dallas", "addressRegion": "TX", "addressCountry": "US"}}], "datePosted": "2026-11-30", "description": "&lt;p&gt;In the office three days a week&lt;/p&gt;", "baseSalary": {"currency": "USD", "value": {"minValue": 120000, "maxValue": 160000, "unitText": "YEAR"}}}

    def h(req):
        if req.url.path == "/sitemap.xml":
            return httpx.Response(200, text=f"<urlset>{sm}</urlset>")
        return httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps(ld)}</script>')

    src, c = {"ats": "radancy", "host": "jobs.acme.com"}, client(h)
    f = await A.radancy(c, src, TERMS, 100)
    assert list(f.jobs) == ["999"]
    d = await A.radancy_detail(c, src, f.jobs["999"])
    assert d["locations"] == ["Dallas, TX, US"] and d["salary"] == "$120,000–160,000/yr" and d["posted"] == "2026-11-30"
    j = f.jobs["999"]; j.description, j.locations = d["description"], d["locations"]
    assert build_row(src, j, True)["work_mode"] == "hybrid"


SF_ROW = '<tr class="data-row"><td><span class="jobTitle hidden-phone"><a href="/job/Houston-Vulnerability-Analyst-TX-77001/12345{i}/" class="jobTitle-link">Vulnerability Analyst {i}</a></span></td><td><span class="jobLocation">Houston, TX, US, 77001</span></td><td><span class="jobDate">Dec 1, 2026</span></td></tr>'


async def test_successfactors_table_pages():
    def h(req):
        assert req.url.path == "/search/"
        q = parse_qs(req.url.query.decode(), keep_blank_values=True)
        s = int(q["startrow"][0])
        n = 30 if q["q"][0] in ("", "vulnerability management") else 0
        rows = "".join(SF_ROW.replace("{i}", f"{i:02}") for i in range(s, min(s + 25, n)))
        return httpx.Response(200, text=f"<span>Results <b>{s + 1} – {s + 25}</b> of <b>{n}</b></span><table>{rows}</table>")

    f = await A.successfactors(client(h), {"ats": "successfactors", "base": "https://jobs.acme.com"}, TERMS, 100)
    assert len(f.jobs) == 30 and f.complete
    j = f.jobs["1234500"]
    assert j.locations == ["Houston, TX, US, 77001"] and j.posted == "2026-12-01" and j.url.endswith("/1234500/")


async def test_successfactors_unified_layout():
    def h(req):
        if req.method == "GET":
            return httpx.Response(200, text="<!DOCTYPE html>")
        b = json.loads(req.content)
        hits = [{"response": {"id": 55555, "unifiedStandardTitle": "Application Security Manager", "unifiedUrlTitle": "Application-Security-Manager", "jobLocationShort": ["Bend, OR, USA, <br/>"], "unifiedStandardStart": "12/1/26"}}]
        hits = hits if has("Application Security Manager", b["keywords"]) and b["pageNumber"] == 0 else []
        return httpx.Response(200, json={"jobSearchResult": hits, "totalJobs": len(hits)})

    src = {"ats": "successfactors", "base": "https://careers.acme.com"}
    f = await A.successfactors(client(h), src, TERMS, 100)
    row = build_row(src, f.jobs["55555"], False)
    assert row["locations"] == ["Bend, OR"] and row["url"] == "https://careers.acme.com/job/Application-Security-Manager/55555-en_US"


RSS = """<?xml version="1.0"?><rss xmlns:g="http://base.google.com/ns/1.0"><channel><title>Jobs at Acme</title>
<item><title>Application Security Engineer (Fort Worth, TX, US, 76101)</title><description><![CDATA[&lt;p&gt;Run threat modeling &amp;amp; SAST.&lt;/p&gt;%s]]></description><g:location>Fort Worth, TX, US, 76101</g:location><link>https://jobs.acme.com/job/Fort-Worth-Application-Security-Engineer-TX-76101/1459183900/</link></item>
<item><title>Pilot (Dallas, TX, US)</title><description>Fly.</description><link>https://jobs.acme.com/job/Dallas-Pilot-TX/1459183901/</link></item>
<item><title>Elsewhere</title><link>https://other.com/job/x/1459183902/</link></item></channel></rss>""" % ("word " * 60)
PLAIN = """<urlset><url><loc>https://jobs.acme.com/</loc></url>
<url><loc>https://jobs.acme.com/job/Reno-Application-Security-Engineer-NV-89501/1424315200/</loc></url></urlset>"""


@pytest.mark.parametrize("feed", [RSS, PLAIN])
async def test_successfactors_reads_the_public_feed_when_the_search_is_off_limits(feed):
    asked = []

    def h(req):
        asked.append(req.url.path)
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /services/")
        return httpx.Response(200, text=feed if req.url.path == "/sitemap.xml" else "<div id='app'></div>")

    f = await A.successfactors(client(h, own_robots=True), {"ats": "successfactors", "base": "https://jobs.acme.com"}, TERMS, 100)
    assert not any(p.startswith("/services") for p in asked)
    (j,) = f.jobs.values()
    assert f.complete and "Application Security Engineer" in j.title
    if feed is RSS:
        assert j.title == "Application Security Engineer" and j.locations == ["Fort Worth, TX, US, 76101"]
        assert j.description.startswith("Run threat modeling & SAST.") and not j.needs_detail and len(f.seen) == 2
    else:
        assert j.title == "Reno Application Security Engineer" and j.locations == ["NV, US"] and j.extra["from_slug"]
        page = """<h1><span itemprop="title" class="x">Application Security Engineer </span></h1><div class="jobdescription">Threat modeling.</div>
                  <span class="joblayouttoken-label" role="heading">Location: </span> <span lang="en-US">Reno, NV, US </span>"""
        d = await A.successfactors_detail(client(lambda r: httpx.Response(200, text=page)), {}, j)
        assert d["title"] == "Application Security Engineer" and d["locations"] == ["Reno, NV, US"] and "Threat" in d["description"]


async def test_successfactors_keeps_every_office_of_a_posting():
    page = "".join(f'<span itemprop="address" itemscope><meta itemprop="addressLocality" content="{c}"><meta itemprop="addressRegion" content="{s}"><meta itemprop="addressCountry" content="US"></span>'
                   for c, s in (("Plano", "TX"), ("Bethpage", "NY"), ("Plano", "TX")))
    d = await A.successfactors_detail(client(lambda r: httpx.Response(200, text=page)), {}, A.Job("1", "Security Architect", "https://jobs.acme.com/job/x/12345/"))
    assert d["locations"] == ["Plano, TX, US", "Bethpage, NY, US"]


async def test_successfactors_says_why_when_there_is_no_feed_either():
    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /services/")
        return httpx.Response(404) if req.url.path == "/sitemap.xml" else httpx.Response(200, text="<p>")
    with pytest.raises(RobotsDisallowed):
        await A.successfactors(client(h, own_robots=True), {"ats": "successfactors", "base": "https://jobs.acme.com"}, TERMS, 100)


async def test_plain_pages_of_job_links_are_found_and_read_to_the_end():
    def row(n, title):
        return f'<a class="btn" href="jobdetails.asp?jo_num={n}&amp;apply=yes">Job Details</a> <a href="jobdetails.asp?jo_num={n}&amp;apply=yes">{title}</a>'
    pages = {"1": [row(1, "Accountant III"), row(2, "Application Security Engineer"), row(3, "Welder")], "2": [row(4, "Vulnerability Management Analyst")]}

    def h(req):
        if req.url.host == "www.acme.com":
            return httpx.Response(200, text='<a href="/careers/job-search">Search jobs</a>')
        n = parse_qs(req.url.query.decode()).get("p", ["1"])[0]
        return httpx.Response(200, text="".join(pages[n]) + ('<a href="?p=2">Next »</a>' if n == "1" else ""))

    got, _ = await discover(client(lambda r: h(r) if r.url.path != "/sitemap.xml" else httpx.Response(404)),
                            {"name": "Acme", "domain": "acme.com"}, ["https://careers.acme.com/list"])
    src = next(s for s in got if s["ats"] == "links")
    f = await A.links(client(h), src, TERMS, 100)
    assert f.complete and len(f.seen) == 4 and sorted(j.title for j in f.jobs.values()) == ["Application Security Engineer", "Vulnerability Management Analyst"]


def test_ordinary_links_are_not_taken_for_jobs():
    page = '<a href="/careers/benefits">Benefits</a><a href="/news/2026/12345">News</a><a href="https://x.com/job/a/12345">Off site</a><a href="/job/12345">Apply now</a>'
    assert A.job_links(page, "https://www.acme.com/careers") == {}


async def test_an_empty_answer_with_a_bot_check_header_is_blocked():
    c = client(lambda r: httpx.Response(202, headers={"x-amzn-waf-action": "challenge"}, text=""))
    with pytest.raises(Blocked):
        await A.avature(c, {"ats": "avature", "url": "https://acme.avature.net/careers/SearchJobs"}, TERMS, 60)


async def test_redirect_naming_the_usual_port_is_followed_without_it():
    def h(req):
        return httpx.Response(200, text="ok") if req.url.host == "www.acme.com" else httpx.Response(302, headers={"location": "https://www.acme.com:443/careers/"})
    assert (await client(h).request("GET", "https://careers.acme.com"))[1] == "https://www.acme.com/careers/"


async def test_icims():
    card = '<li class="iCIMS_JobCardItem"><a href="https://careers-acme.icims.com/jobs/4021/vuln/job?in_iframe=1" class="iCIMS_Anchor"><h3> Vulnerability Engineer </h3></a><span class="sr-only field-label">Location</span><span >US-TX-Austin</span></li>'

    def h(req):
        q = parse_qs(req.url.query.decode(), keep_blank_values=True)
        return httpx.Response(200, text=f"<ul>{card if q['pr'] == ['0'] and 'app' not in q['searchKeyword'][0] else ''}</ul>")

    src = {"ats": "icims", "host": "careers-acme.icims.com"}
    f = await A.icims(client(h), src, TERMS, 100)
    row = build_row(src, f.jobs["4021"], False)
    assert row["locations"] == ["Austin, TX"] and row["url"] == "https://careers-acme.icims.com/jobs/4021/vuln/job" and row["work_mode"] == "unknown"


async def test_jibe_smartrecruiters_greenhouse():
    def h(req):
        host, p = req.url.host, req.url.path
        if host == "careers.acme.com":
            return httpx.Response(200, json={"totalCount": 3, "jobs": [
                {"data": {"slug": "88", "title": "Vulnerability Lead", "full_location": "Hartford, Connecticut, United States", "posted_date": "December 02, 2026", "description": "This position is 100% remote. " + "x" * 500}},
                # "multipleLocations" is a flag on these sites, with the offices in "additional_locations": it used to stop the whole company
                {"data": {"slug": "89", "title": "AppSec Engineer", "full_location": "Chicago, Illinois, United States", "multipleLocations": True,
                          "additional_locations": [{"city": "Dallas", "state": "Texas", "country": "United States"}, "Phoenix, AZ"]}},
                {"data": {"slug": "90", "title": "GRC Analyst", "full_location": "Atlanta, GA", "multipleLocations": False, "additional_locations": None}}]})
        if host == "api.smartrecruiters.com":
            return httpx.Response(200, json={"totalFound": 1, "content": [{"id": "744", "name": "Application Security Engineer", "releasedDate": "2026-12-03T10:00:00.000Z", "location": {"city": "Santa Clara", "region": "CA", "country": "us", "remote": False, "hybrid": True, "fullLocation": "Santa Clara, CA, United States"}}]})
        return httpx.Response(200, json={"jobs": [{"id": 1, "title": "Product Security Engineer", "absolute_url": "https://x.com/1", "location": {"name": "San Francisco, CA or Remote - US"}, "first_published": "2026-12-01T00:00:00-05:00"}, {"id": 2, "title": "Barista", "absolute_url": "https://x.com/2", "location": {"name": "NYC"}}]})

    c = client(h)
    s = {"ats": "jibe", "host": "careers.acme.com"}
    r = build_row(s, (await A.jibe(c, s, TERMS, 100)).jobs["88"], True)
    assert (r["work_mode"], r["locations"], r["posted"]) == ("remote", ["Hartford, CT"], "2026-12-02")
    f = await A.jibe(c, s, TERMS, 100)
    assert sorted(f.jobs) == ["88", "89", "90"]
    assert build_row(s, f.jobs["89"], True)["locations"] == ["Chicago, IL", "Dallas, TX", "Phoenix, AZ"]
    assert build_row(s, f.jobs["90"], True)["locations"] == ["Atlanta, GA"]
    s = {"ats": "smartrecruiters", "slug": "Acme"}
    r = build_row(s, (await A.smartrecruiters(c, s, TERMS, 100)).jobs["744"], True)
    assert (r["work_mode"], r["locations"]) == ("hybrid", ["Santa Clara, CA"])
    s = {"ats": "greenhouse", "slug": "acme"}
    f = await A.greenhouse(c, s, TERMS, 100)
    assert list(f.jobs) == ["1"] and build_row(s, f.jobs["1"], True)["work_mode"] == "remote"


async def test_taleo():
    def h(req):
        if req.method == "GET":
            return httpx.Response(200, text="<a href='x?lang=en&portal=101430233'>")
        assert "portal=101430233" in str(req.url)
        kw = json.loads(req.content)["fieldData"]["fields"]["KEYWORD"]
        hits = [{"jobId": "1", "contestNo": "2600A", "column": ["Vulnerability Analyst", '["US-TX-San Antonio"]', "Dec 1, 2026"]}] if has("Vulnerability", kw) else []
        return httpx.Response(200, json={"requisitionList": hits, "pagingData": {"totalCount": len(hits), "pageSize": 25}})

    src = {"ats": "taleo", "host": "acme.taleo.net", "section": "2"}
    r = build_row(src, (await A.taleo(client(h), src, TERMS, 100)).jobs["2600A"], False)
    assert r["locations"] == ["San Antonio, TX"] and r["posted"] == "2026-12-01" and "job=2600A" in r["url"]


async def test_avature():
    art = '<article class="article article--result"><h3 class="article__header__text__title"><a class="link" href="https://acme.avature.net/careers/JobDetail/Vulnerability-Analyst/321">Vulnerability Analyst</a></h3><span class="list-item-location">Atlanta, GA</span></article>'
    src = {"ats": "avature", "url": "https://acme.avature.net/careers/SearchJobs"}
    f = await A.avature(client(lambda r: httpx.Response(200, text=f'<div aria-label="1 results">{art}</div>')), src, TERMS, 100)
    assert build_row(src, f.jobs["321"], False)["locations"] == ["Atlanta, GA"]


async def test_google_feed():
    xml = "<?xml version='1.0'?><jobs><job><jobid>111</jobid><published>2026-12-01T00:00:00Z</published><title>Security Engineer, Vulnerability Management</title><description>&lt;p&gt;x&lt;/p&gt;</description><url>https://www.google.com/about/careers/applications/jobs/results/111</url><locations><location><city>Austin</city><state>TX</state><country>USA</country></location></locations></job><job><jobid>2</jobid><title>Chef</title></job></jobs>"
    src = {"ats": "google"}
    f = await A.google(client(lambda r: httpx.Response(200, text=xml)), src, TERMS, 100)
    assert build_row(src, f.jobs["111"], True)["locations"] == ["Austin, TX"]


async def test_apple():
    data = json.dumps({"loaderData": {"search": {"totalRecords": 1, "searchResults": [{"id": "2006", "postingTitle": "Application Security Engineer", "transformedPostingTitle": "application-security-engineer", "postDateInGMT": "2026-12-01T00:00:00Z", "homeOffice": False, "locations": [{"name": "Austin", "stateProvince": "Texas", "countryName": "United States"}]}]}}})
    page = f"<script>window.__staticRouterHydrationData = JSON.parse({json.dumps(data)});</script>"
    src = {"ats": "apple"}
    f = await A.apple(client(lambda r: httpx.Response(200, text=page)), src, TERMS, 100)
    assert build_row(src, f.jobs["2006"], False)["locations"] == ["Austin, TX"]


async def test_generic_sitemap():
    xml = "<urlset>" + "".join(f"<url><loc>https://careers.acme.com/jobs/{s}</loc><lastmod>2026-12-01</lastmod></url>" for s in ("12-application-security-engineer", "13-store-manager", "14-night-baker")) + "</urlset>"
    f = await A.sitemap(client(lambda r: httpx.Response(200, text=xml)), {"ats": "sitemap", "url": "https://careers.acme.com"}, TERMS, 100)
    assert [j.title for j in f.jobs.values()] == ["12 Application Security Engineer"]


NIKE = "https://careers.acme.com{}/senior-vulnerability-management-analyst/job/R-98922"


@pytest.mark.parametrize("a, b, same", [
    (NIKE.format(""), NIKE.format("/de"), True),
    (NIKE.format("/es-es"), NIKE.format("/ja"), True),
    ("https://x.com/en/jobs/r-520285/engineer/", "https://x.com/fr-ca/jobs/r-520285/engineer/", True),
    ("https://x.com/us-en/jobs/00066333681/account-executive/", "https://x.com/india-en/jobs/00066333681/account-executive/", True),
    ("https://x.com/rep/job/A7C62575867B72655875653771CF3753", "https://x.com/es-mx/rep/job/A7C62575867B72655875653771CF3753__es-mx", True),
    ("https://x.com/jobs/282160/specialiste-paie", "https://x.com/jobs/282160/specialiste-paie-payroll-specialist", True),  # title in two languages
    # a site code before /job/ is not a job number: different jobs stay apart
    ("https://x.wd5.myworkdayjobs.com/AP0001/job/Madrid-Spain/Welder_JR-2026-1", "https://x.wd5.myworkdayjobs.com/AP0001/job/Taipei/Driver_JR-2026-2", False),
    ("https://x.com/jobs/r-1001/analyst/", "https://x.com/jobs/r-1002/analyst/", False),
    ("https://x.com/de/jobs/analyst", "https://y.com/de/jobs/analyst", False),
])
def test_language_copies_of_a_posting_are_recognised(a, b, same):
    assert (A.language_copy(a)[0] == A.language_copy(b)[0]) is same


def test_the_copy_kept_is_the_plain_or_english_one():
    urls = [NIKE.format(x) for x in ("/de", "/en-gb", "", "/en-us")]
    assert sorted(urls, key=lambda u: A.language_copy(u)[1]) == [NIKE.format(x) for x in ("", "/en-us", "/en-gb", "/de")]


async def test_sitemap_lists_a_posting_once_whatever_its_languages():
    locs = [NIKE.format(x) for x in ("/de", "/fr", "", "/ja")] + ["https://careers.acme.com/jobs/7/product-security-lead", "https://careers.acme.com/jobs/8/grc-analyst"]
    xml = "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in locs) + "</urlset>"
    f = await A.sitemap(client(lambda r: httpx.Response(200, text=xml)), {"ats": "sitemap", "url": "https://careers.acme.com"}, TERMS, 100)
    assert [u for u in f.seen if "R-98922" in u] == [NIKE.format("")]
    assert f.jobs[NIKE.format("")].title == "Senior Vulnerability Management Analyst"


# ---------------------------------------------------------------- refusals

async def test_challenge_is_blocked_and_not_retried():
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(429, headers={"cf-mitigated": "challenge"}, text="<title>Just a moment...</title>")
    with pytest.raises(Blocked):
        await A.workday(client(h), {"ats": "workday", "host": "a.wd1.myworkdayjobs.com", "tenant": "a", "site": "s"}, TERMS, 100)
    assert len(calls) == 1


async def test_partial_read_is_marked_incomplete():
    n = {"c": 0}

    def h(req):
        n["c"] += 1
        if n["c"] > 1:
            return httpx.Response(400)
        return httpx.Response(200, json={"total": 60, "jobPostings": [{"title": f"Vulnerability Analyst {i}", "externalPath": f"/job/x/y_R{i}"} for i in range(20)]})
    f = await A.workday(client(h), {"ats": "workday", "host": "a.wd1.myworkdayjobs.com", "tenant": "a", "site": "s"}, TERMS, 100)
    assert len(f.jobs) == 20 and not f.complete and "stopped early" in f.note


def test_robots_rules():
    rules, maps = parse_robots("User-agent: Bad\nDisallow: /\n\nUser-agent: *\nDisallow: /private\nAllow: /private/jobs\nDisallow: /*.pdf$\nSitemap: https://a.com/s.xml")
    assert robots_allows(rules, "/jobs") and not robots_allows(rules, "/private/x") and robots_allows(rules, "/private/jobs/1")
    assert not robots_allows(rules, "/a/b.pdf") and robots_allows(rules, "/a/b.pdf?x") and maps == ["https://a.com/s.xml"]


async def test_robots_is_honoured():
    def h(req):
        return httpx.Response(200, text="User-agent: *\nDisallow: /api/") if req.url.path == "/robots.txt" else httpx.Response(200, json={})
    src = {"ats": "jibe", "host": "careers.acme.com"}
    with pytest.raises(RobotsDisallowed):
        await A.jibe(client(h, own_robots=True), src, TERMS, 100)


async def test_private_addresses_and_http_are_refused():
    c = Client(min_delay=0, transport=httpx.MockTransport(lambda r: httpx.Response(200, text="x")))
    for u in ("https://127.0.0.1/x", "https://localhost/x", "http://example.com/", "https://u:p@example.com/", "https://example.com:8443/", "file:///etc/passwd"):
        with pytest.raises(FetchError):
            await c.text(u)


async def test_redirect_to_private_address_is_refused():
    def h(req):
        return httpx.Response(302, headers={"location": "https://169.254.169.254/latest"})
    c = Client(min_delay=0, transport=httpx.MockTransport(h), respect_robots=False)
    c._dns_ok["careers.acme.com"] = True
    with pytest.raises(FetchError):
        await c.text("https://careers.acme.com/")


# ---------------------------------------------------------------- discovery

@pytest.mark.parametrize("page,url,want", [
    ('<script>var phApp = phApp || {"baseUrl":"https://careers.acme.com/global/en/","locale":"en_global"}</script>', "https://careers.acme.com/global/en", {"ats": "phenom", "prefix": "global/en", "lang": "en_global"}),
    ('<script src="https://tbcdn.talentbrew.com/x.js"></script>', "https://jobs.acme.com/", {"ats": "radancy", "host": "jobs.acme.com"}),
    ('<a href="https://acme.eightfold.ai/careers?domain=acme.com">Jobs</a>', "https://acme.com/careers", {"ats": "eightfold", "host": "acme.eightfold.ai", "domain": "acme.com"}),
    ('<script src="https://app.jibecdn.com/a.js"></script>', "https://careers.acme.com/", {"ats": "jibe", "host": "careers.acme.com"}),
    ('<link href="//rmkcdn.successfactors.com/a.css">', "https://jobs.acme.com/", {"ats": "successfactors", "base": "https://jobs.acme.com"}),
    ('<base href="/en/sites/main" data-apibaseurl="https://acme-abcd.fa.ocs.oraclecloud.com:443" data-sitenumber="CX_1">', "https://careers.acme.com/en/sites/main", {"ats": "oracle", "host": "acme-abcd.fa.ocs.oraclecloud.com", "site": "CX_1"}),
    ('<a href="https://acme.wd5.myworkdayjobs.com/en-US/External">', "https://acme.com/careers", {"ats": "workday", "tenant": "acme", "site": "External"}),
    ('"url":"https:\\/\\/abcd.fa.us2.oraclecloud.com\\/hcmUI\\/CandidateExperience\\/en\\/sites\\/CX_1\\/jobs"', "https://acme.com/careers", {"ats": "oracle", "host": "abcd.fa.us2.oraclecloud.com", "site": "CX_1"}),
    ('<iframe src="https://boards.greenhouse.io/embed/job_board?for=acme">', "https://acme.com/careers", {"ats": "greenhouse", "slug": "acme"}),
])
def test_fingerprint(page, url, want):
    got = fingerprint(page, url, "acme.com")
    assert any(want.items() <= g.items() for g in got), got


async def test_discover_follows_search_link():
    def h(req):
        if req.url.host == "www.acme.com":
            return httpx.Response(200, text='<a href="https://jobs.acme.com/search">Search all jobs</a><a href="/about">About</a><a href="https://acme.wd1.myworkdayjobs.com/Ext">x</a>')
        if req.url.host == "jobs.acme.com":
            return httpx.Response(200, text='<link href="//rmkcdn.successfactors.com/a.css">')
        return httpx.Response(404)
    got, landed = await discover(client(h), {"name": "Acme", "domain": "acme.com"}, ["https://www.acme.com/careers"])
    assert [g["ats"] for g in got] == ["successfactors", "workday"] and landed == "https://www.acme.com/careers"


async def test_firewalled_robots_txt_means_no_rules():
    """Seen live on jpmc.fa.oraclecloud.com: 403 for robots.txt, 200 for the search."""
    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(403, text="W4S-402: Blocked by WAF4SaaS")
        return httpx.Response(200, json={"items": [{"TotalJobsCount": 1, "requisitionList": [{"Id": "1", "Title": "GRC Analyst", "PrimaryLocation": "Plano, TX, United States"}]}]})
    f = await A.oracle(client(h, own_robots=True), {"ats": "oracle", "host": "jpmc.fa.oraclecloud.com", "site": "CX_1001"}, TERMS, 100)
    assert list(f.jobs) == ["1"]
