"""One adapter per hiring platform. Each turns a company's public career-site search into Job rows.

search(client, src, terms, cap) -> Found    reads the site's own search results
detail(client, src, job) -> dict            reads one posting (description, locations, work mode)

Endpoints are the unauthenticated ones each platform's own career page calls.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from math import ceil
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit

from .classify import clean, mode_from_field, mode_from_record, one_line, rules
from .http import Blocked, Client, FetchError, NotFound, RobotsDisallowed
from .pages import iso_date, read_job_page


def as_list(v) -> list:
    """An optional list field from a site's data. Anything else (missing, null, or a flag such as Jibe's
    "multipleLocations": true) counts as empty, so one odd record can't stop a whole company being read."""
    return v if isinstance(v, list) else []


class EmptyBoard(FetchError):
    """The board answered but lists no jobs at all: usually abandoned after a platform move."""


@dataclass
class Job:
    id: str
    title: str
    url: str
    locations: list = field(default_factory=list)
    hint: tuple | None = None
    posted: str | None = None
    description: str = ""
    salary: str | None = None
    extra: dict = field(default_factory=dict)
    needs_detail: bool = True


@dataclass
class Found:
    """What one source returned. `seen` is every posting listed; `jobs` is the part the filters keep."""
    jobs: dict = field(default_factory=dict)
    complete: bool = True
    note: str = ""
    seen: dict = field(default_factory=dict)
    terms: dict = field(default_factory=dict)    # search term -> ids of kept postings it returned
    covered: list = field(default_factory=list)  # terms not needed because a wider one was read to the end

    def add(self, j: Job) -> bool:
        if not j.title or not j.url:
            return False
        self.seen.setdefault(j.id, j)
        if j.id in self.jobs:
            return True
        if keep(j.title):
            self.jobs[j.id] = self.seen[j.id]
            return True
        return False


def keep(title: str) -> bool:
    return bool(rules().categories(title))


FURTHEST = 1000  # how far a search may read past its usual limit while it keeps finding new jobs


async def sweep(fetch_page, terms, size: int, cap: int, most: int | None = None) -> Found:
    """Run every search term through fetch_page(term, page) -> (rows, total or None).

    Stops a term at the end of the results, or after two pages in a row with nothing to keep
    (results are relevance-ranked). At the cap it stops too, unless the last page brought jobs that
    no earlier term had found: then it reads on, one page at a time, for as long as that holds, up to
    `most` (FURTHEST, or the site's own limit). Only a term that reaches `most` while still finding
    new jobs makes the result incomplete. A failure after something was read keeps what was read and
    marks the result incomplete.

    A broad word (terms.broad) goes first. If the site has more results for it than the cap, it is
    left after one page and the narrower terms do the work. If it was read to the end, terms that
    contain it ("security" -> "product security") can't add anything and are skipped. The same goes
    for any other term that was read to the end.
    """
    most = max(cap, FURTHEST) if most is None else most
    cap = min(cap, most)
    found, any_rows, first = Found(), False, True
    pages, last_page = max(1, ceil(cap / size)), max(1, ceil(most / size))
    queue, broad = list(terms), getattr(terms, "broad", "")
    if broad and broad.lower() not in (t.lower() for t in queue):
        queue.insert(0, broad)
    lead = queue[0] if broad and len(queue) > len(terms) and len(queue) > 1 else None
    finished: list[frozenset] = []
    for term in queue:
        words = frozenset(term.lower().split())
        if any(w <= words for w in finished):
            found.covered.append(term)
            continue
        barren, ids = 0, found.terms.setdefault(term, set())
        for page in range(last_page):
            try:
                rows, total = await fetch_page(term, page)
            except FetchError as e:
                if first:
                    raise
                found.complete, found.note = False, f"stopped early: {e}"
                if isinstance(e, Blocked):
                    return found
                break
            first = False
            any_rows = any_rows or bool(rows)
            before = set(found.jobs)
            hits = [j.id for j in rows if found.add(j)]
            new = [h for h in hits if h not in before]  # kept, and not already found by an earlier term
            ids.update(hits)
            barren = 0 if hits else barren + 1
            seen = page * size + len(rows)
            if not (len(rows) > 0 and (total is None and len(rows) >= size or total is not None and seen < total)):
                finished.append(words)
                break
            if term == lead:  # the broad word only ever reads up to the usual limit
                if total is not None and total > cap or page >= pages - 1:
                    break
            elif barren >= 2:
                break
            elif page >= pages - 1 and not new:
                break  # at or past the usual limit, and only repeats or nothing to keep: the rest adds nothing
            elif page == last_page - 1:
                found.complete = False
                found.note = found.note or f"more than {most} results for “{term}”, still with new jobs at the end; only the top {most} were read"
    if not any_rows:
        rows, total = await fetch_page("", 0)
        if not rows:
            raise EmptyBoard("this board lists no jobs at all")
    return found


async def page_detail(c: Client, src: dict, job: Job) -> dict:
    return read_job_page(await c.text(job.url))


# ---------------------------------------------------------------- Workday

async def workday(c: Client, src, terms, cap) -> Found:
    base = f"https://{src['host']}"
    api = f"{base}/wday/cxs/{src['tenant']}/{src['site']}"

    async def page(term, n):
        d = await c.json(f"{api}/jobs", {"appliedFacets": {}, "limit": 20, "offset": n * 20, "searchText": term})
        rows = []
        for p in d.get("jobPostings") or []:
            path = p.get("externalPath") or ""
            if not path:
                continue
            rows.append(Job(path.rsplit("_", 1)[-1] or path, one_line(p.get("title")), f"{base}/{src['site']}{path}",
                            [p["locationsText"]] if p.get("locationsText") else [], mode_from_record(p),
                            iso_date(p.get("postedOn")), extra={"path": path}))
        # Workday reports total only on the first page of some tenants
        return rows, d.get("total") if n == 0 and d.get("total") else None

    return await sweep(page, terms, 20, cap)


async def workday_detail(c, src, job) -> dict:
    d = await c.json(f"https://{src['host']}/wday/cxs/{src['tenant']}/{src['site']}{job.extra['path']}")
    i = d.get("jobPostingInfo") or {}
    country = (i.get("country") or {}).get("descriptor") or ""
    locs = [x for x in [i.get("location"), *as_list(i.get("additionalLocations"))] if x]
    if country and country != "United States of America":
        locs = [f"{x}, {country}" if country.lower() not in x.lower() else x for x in locs]
    return {"description": clean(i.get("jobDescription")), "locations": locs, "hint": mode_from_record(i),
            "posted": iso_date(i.get("startDate")) or iso_date(i.get("postedOn"))}


# ---------------------------------------------------------------- Oracle Recruiting Cloud

async def oracle(c: Client, src, terms, cap) -> Found:
    host, site = src["host"], src["site"]
    expand = quote("requisitionList.workLocation,requisitionList.secondaryLocations", safe="")

    async def page(term, n, size=100):
        kw = f"keyword={quote(chr(34) + term + chr(34), safe='')}," if term else ""
        sort = "RELEVANCY" if term else "POSTING_DATES_DESC"
        finder = f"findReqs;siteNumber={site},{kw}limit={size},offset={n * size},sortBy={sort}"
        d = await c.json(f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
                         f"?onlyData=true&expand={expand}&finder={finder}")
        item = (d.get("items") or [{}])[0] or {}
        rows = []
        for r in item.get("requisitionList") or []:
            rid = str(r.get("Id") or "").strip()
            if not rid:
                continue
            locs = [r.get("PrimaryLocation")] + [x.get("Name") for x in as_list(r.get("secondaryLocations")) if isinstance(x, dict)]
            rows.append(Job(rid, one_line(r.get("Title")),
                            f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{quote(rid)}",
                            [x for x in locs if x], mode_from_record(r), iso_date(r.get("PostedDate")),
                            clean(r.get("ShortDescriptionStr"))))
        return rows, item.get("TotalJobsCount")

    found = await sweep(page, terms, 100, cap)
    if not found.jobs:  # a few tenants ignore or reject quoted keywords: read the board itself instead
        async def walk(_t, n):
            return await page("", n, 200)
        board = Found(terms=found.terms)
        for n in range(10):
            rows, total = await walk("", n)
            for j in rows:
                board.add(j)
            if not rows or (n + 1) * 200 >= (total or 0):
                return board
        board.complete, board.note = False, "keyword search returned nothing; read the newest 2,000 postings instead"
        return board
    return found


async def oracle_detail(c, src, job) -> dict:
    d = await c.json(f"https://{src['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                     f"?expand=all&onlyData=true&finder=ById;Id=%22{quote(job.id)}%22,siteNumber={src['site']}")
    i = (d.get("items") or [{}])[0] or {}
    body = "\n".join(clean(i.get(k)) for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                              "ExternalQualificationsStr", "CorporateDescriptionStr") if i.get(k))
    locs = [i.get("PrimaryLocation")] + [x.get("Name") for x in as_list(i.get("secondaryLocations")) if isinstance(x, dict)]
    return {"description": body, "locations": [x for x in locs if x], "hint": mode_from_record(i)}


# ---------------------------------------------------------------- Phenom

def _phenom_base(src):
    u = urlsplit(src["url"])
    return f"{u.scheme}://{u.netloc}"


def _slug(title: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-") or "job"


async def phenom(c: Client, src, terms, cap) -> Found:
    base, prefix = _phenom_base(src), src.get("prefix") or "us/en"
    lang = src.get("lang") or "en_us"
    country = src.get("country") or prefix.split("/")[0]

    async def page(term, n):
        d = await c.json(f"{base}/widgets", {
            "lang": lang, "deviceType": "desktop", "country": country, "pageName": "search-results",
            "ddoKey": "refineSearch", "sortBy": "", "subsearch": "", "from": n * 50, "jobs": True, "counts": True,
            "all_fields": ["category", "country", "state", "city"], "size": 50, "clearAll": False,
            "jdsource": "facets", "isSliderEnable": False, "pageId": "page10", "siteType": "external",
            "keywords": term, "global": True, "selected_fields": {}, "locationData": {}})
        rs = d.get("refineSearch")
        if not isinstance(rs, dict):
            raise FetchError("the career site's search did not return job data")
        rows = []
        for j in (rs.get("data") or {}).get("jobs") or []:
            jid = str(j.get("jobId") or "").strip()
            title = one_line(j.get("title"))
            if not jid or not title:
                continue
            locs = j.get("multi_location") or []
            locs = [x if isinstance(x, str) else (x or {}).get("location", "") for x in locs] if isinstance(locs, list) else [locs]
            if not any(locs):
                one = j.get("location") or j.get("cityStateCountry") or j.get("cityState") or ", ".join(
                    x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
                locs = [one]
            rows.append(Job(jid, title, f"{base}/{prefix}/job/{quote(jid)}/{_slug(title)}", [x for x in locs if x],
                            mode_from_record({k: v for k, v in j.items() if k not in ("title", "location")}),
                            iso_date(j.get("postedDate") or j.get("dateCreated")), clean(j.get("descriptionTeaser"))))
        return rows, rs.get("totalHits")

    return await sweep(page, terms, 50, cap)


async def phenom_detail(c, src, job) -> dict:
    page = await c.text(job.url)
    out = read_job_page(page)
    m = re.search(r"phApp\.ddo\s*=\s*(\{.*?\});\s*(?:phApp|</script)", page, re.S)
    if m:
        try:
            rec = (((json.loads(m.group(1)).get("jobDetail") or {}).get("data") or {}).get("job")) or {}
        except ValueError:
            rec = {}
        if len(clean(rec.get("description"))) > len(out.get("description", "")):
            out["description"] = clean(rec.get("description"))
        out.setdefault("hint", mode_from_record({k: v for k, v in rec.items() if k not in ("title", "location", "description")}))
    return out


# ---------------------------------------------------------------- Eightfold

async def eightfold(c: Client, src, terms, cap) -> Found:
    host, domain = src["host"], src["domain"]
    state = {"api": None}

    def row(p):
        pid = str(p.get("id") or "")
        path = p.get("canonicalPositionUrl") or p.get("positionUrl") or f"/careers/job/{pid}"
        locs = p.get("standardizedLocations") or p.get("locations") or ([p["location"]] if p.get("location") else [])
        flag = p.get("work_location_option") or p.get("workLocationOption")
        mode = mode_from_field(flag)
        # some tenants (Microsoft) tag nearly everything "onsite" in the list: only trust remote/hybrid here
        hint = (mode, f"workLocationOption: {flag}") if mode in ("remote", "hybrid") else None
        return Job(pid, one_line(p.get("posting_name") or p.get("name")), urljoin(f"https://{host}", path), list(locs), hint,
                   iso_date(p.get("postedTs") or p.get("t_create") or p.get("creationTs")),
                   clean(p.get("job_description")), extra={"api": state["api"]})

    async def call(api, term, n):
        q = {"domain": domain, "query": term, "start": n * 10}
        if api == "pcsx":
            d = (await c.json(f"https://{host}/api/pcsx/search?{urlencode(q)}")).get("data") or {}
        else:
            d = await c.json(f"https://{host}/api/apply/v2/jobs?{urlencode({**q, 'num': 10})}")
        if not isinstance(d.get("positions"), list):
            raise FetchError("unexpected search response")
        return d

    async def page(term, n):
        if state["api"] is None:  # a tenant serves exactly one of the two APIs
            try:
                d = await call("pcsx", term, n)
                state["api"] = "pcsx"
            except FetchError as first:
                try:
                    d = await call("v2", term, n)
                    state["api"] = "v2"
                except FetchError:
                    raise first
        else:
            d = await call(state["api"], term, n)
        return [row(p) for p in d["positions"] if isinstance(p, dict)], d.get("count")

    return await sweep(page, terms, 10, cap)


async def eightfold_detail(c, src, job) -> dict:
    host, domain = src["host"], src["domain"]
    if job.extra.get("api") == "v2":
        d = await c.json(f"https://{host}/api/apply/v2/jobs/{quote(job.id)}?{urlencode({'domain': domain})}")
    else:
        d = (await c.json(f"https://{host}/api/pcsx/position_details?{urlencode({'position_id': job.id, 'domain': domain, 'hl': 'en'})}")).get("data") or {}
    rec = {k: (v[0] if isinstance(v, list) and len(v) == 1 else v) for k, v in d.items()}
    hint = None
    for k in [k for k in rec if re.search(r"(?i)efcustom", k)] + ["work_location_option", "workLocationOption"]:
        hint = hint or (mode_from_record({k: rec.get(k)}) if rec.get(k) else None)
    return {"description": clean(d.get("jobDescription") or d.get("job_description")),
            "locations": d.get("standardizedLocations") or d.get("locations") or [], "hint": hint}


# ---------------------------------------------------------------- Radancy (TalentBrew)

_RAD = re.compile(r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?/job/([^/]+)/([^/]+)/(\d+)/(\d+)/?$", re.I)


def _words(slug: str) -> str:
    return " ".join(w[:1].upper() + w[1:] for w in unquote(slug).split("-") if w)


async def sitemap_urls(c: Client, origin: str, limit: int = 12) -> list[tuple[str, str | None]]:
    """(url, lastmod) pairs from the site's sitemaps, job-related children first."""
    _, listed = await c.robots(origin)
    queue = list(dict.fromkeys([u for u in listed if urlsplit(u).netloc == urlsplit(origin).netloc] or [origin + "/sitemap.xml"]))
    out, read, last = [], 0, None
    while queue and read < limit:
        u = queue.pop(0)
        read += 1
        try:
            xml = await c.text(u, max_body=40 * 1024 * 1024)
        except (NotFound, RobotsDisallowed) as e:
            last = e
            continue
        if "<sitemapindex" in xml[:3000].lower():
            kids = [clean(x) for x in re.findall(r"(?is)<loc>(.*?)</loc>", xml)]
            kids = [k for k in kids if urlsplit(k).scheme == "https" and urlsplit(k).netloc == urlsplit(origin).netloc]
            kids.sort(key=lambda k: not re.search(r"(?i)job|position|career|vacanc|opening|requisition", k))
            queue = kids + queue
            continue
        for m in re.finditer(r"(?is)<url\b[^>]*>(.*?)</url>", xml):
            loc = re.search(r"(?is)<loc>(.*?)</loc>", m.group(1))
            mod = re.search(r"(?is)<lastmod>(.*?)</lastmod>", m.group(1))
            if loc:
                out.append((clean(loc.group(1)), iso_date(clean(mod.group(1))) if mod else None))
    if not out and last:
        raise last
    return out


async def radancy(c: Client, src, terms, cap) -> Found:
    origin = f"https://{src['host']}"
    found, n = Found(), 0
    for url, _mod in await sitemap_urls(c, origin):
        p = urlsplit(url)
        m = _RAD.match(p.path) if p.netloc.lower() == src["host"].lower() else None
        if not m:
            continue
        n += 1
        city = _words(m.group(1))
        found.add(Job(m.group(4), _words(m.group(2)), url, [city] if city else [], extra={"city": city}))
    if n == 0:
        raise EmptyBoard("no job pages in the site's sitemap")
    return found


async def radancy_detail(c, src, job) -> dict:
    page = await c.text(job.url)
    out = read_job_page(page)
    if not out.get("locations"):
        m = re.search(r'data-tm-job-location="([^"]+)"', page)
        out["locations"] = [one_line(m.group(1))] if m else [job.extra.get("city", "")]
    m = re.search(r'(?is)class="[^"]*job-?worksetting[^"]*"[^>]*>(.*?)</', page)
    if m and mode_from_field(one_line(m.group(1))):
        out["hint"] = (mode_from_field(one_line(m.group(1))), f"Work setting: {one_line(m.group(1))}")
    return out


# ---------------------------------------------------------------- generic sitemap + JSON-LD

_JOBPATH = re.compile(r"(?i)/(?:jobs?|job-?details?|jobdetail|position|positions|vacanc\w+|opening|openings|requisition|opportunit\w+|careers?/(?:job|details?|opening)s?)/")


def sitemap_title(url: str) -> str:
    segs = [unquote(s) for s in urlsplit(url).path.split("/") if s]
    segs = [re.sub(r"\.(html?|aspx|php)$", "", s) for s in segs]
    best = max((s for s in segs if re.search(r"[A-Za-z]{3,}", s)), key=lambda s: len(re.findall(r"[A-Za-z]{2,}", s)), default="")
    return _words(re.sub(r"[_+%\s]+", "-", best))


_LOCALE = re.compile(r"(?i)^(?:[a-z]{2}|[a-z]{2,4}[-_][a-z]{2})$")  # de, fr-ca, es_mx, apj-en, emea-en
_LOCALE_TAIL = re.compile(r"(?i)__([a-z]{2}(?:[-_][a-z]{2,4})?)$")  # …/job/A7C6…3753__es-mx
_JOB_WORD = re.compile(r"(?i)^(?:jobs?|job-?details?|jobdetail|positions?|vacanc\w+|openings?|requisitions?)$")
_JOB_NO = re.compile(r"(?i)^(?:[a-z]{1,3}[-_]?\d{4,}[\d-]*|\d{6,}|[0-9a-f]{32})$")  # R-98922, r0000405866, 00066333681


def language_copy(url: str) -> tuple[str, int]:
    """(key, rank) for a job page address. Copies of one posting in other languages or regions
    (/de/…, /fr-ca/…, /apj-en/…, …__es-mx) share the key: the language part is dropped, and where the
    address carries a job number, that number is the key. Rank orders the copies: no language part
    first, then US English, then any English, then the rest."""
    p = urlsplit(url)
    segs = [s for s in p.path.split("/") if s]
    loc = ""
    if len(segs) > 1 and _LOCALE.match(segs[0]):
        loc = segs.pop(0).lower()
    if segs and (m := _LOCALE_TAIL.search(segs[-1])):
        loc, segs[-1] = loc or m.group(1).lower(), segs[-1][:m.start()]
    word = next((i for i, s in enumerate(segs) if _JOB_WORD.match(s)), len(segs))
    nums = [s.lower() for s in segs[word + 1:] if _JOB_NO.match(s)]  # after "/job/": earlier codes name the site (AP0001)
    key = p.netloc.lower() + ("#" + nums[-1] if nums else "/" + "/".join(segs).lower())
    parts = set(re.split(r"[-_]", loc))
    rank = 0 if not loc else 1 if parts <= {"en", "us"} else 2 if "en" in parts else 3
    return key, rank


async def sitemap(c: Client, src, terms, cap) -> Found:
    p = urlsplit(src["url"])
    found, best = Found(), {}
    for url, mod in await sitemap_urls(c, f"https://{p.netloc}"):
        if not _JOBPATH.search(urlsplit(url).path) or urlsplit(url).scheme != "https":
            continue
        key, rank = language_copy(url)
        if key not in best or (rank, url) < best[key][:2]:
            best[key] = (rank, url, mod)  # one posting listed once per language: keep a single copy
    n = 0
    for _rank, url, mod in best.values():
        title = sitemap_title(url)
        if len(title.split()) < 2:
            continue
        n += 1
        found.add(Job(url, title, url, posted=None, extra={"lastmod": mod, "from_slug": True}))
    if n < 3:
        raise EmptyBoard("the site's sitemap does not list job pages")
    return found


# ---------------------------------------------------------------- a plain page of links to job pages

LINK_PAGES = 20
_JOBLINK = re.compile(r"(?i)job-?_?details?\b|[?&](?:jo_?num|job_?id|job_?no|req(?:uisition)?_?id|vacancy_?id)=\w*\d")
_NOT_TITLE = re.compile(r"(?i)^(?:job details?|details?|view(?: job| details?| more)*|apply(?: now| online| here)?|read more|learn more|more(?: info)?|share|save(?: job)?|see (?:job|more|details?)|(?:next|prev(?:ious)?)(?: page)?\s*[›»>‹«<]*)$")


def is_job_page(url: str) -> bool:
    p = urlsplit(url)
    return bool(_JOBLINK.search(url) or _JOBPATH.search(p.path) and re.search(r"\d{4,}", p.path))


def job_links(page: str, url: str) -> dict[str, str]:
    """{address: title} for links on this page that lead to single postings on the same site."""
    out: dict[str, str] = {}
    host, seen_at = urlsplit(url).netloc.lower(), url.split("#")[0]
    for m in re.finditer(r"(?is)<a\b[^>]*?href\s*=\s*[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", page):
        href, inner = urljoin(url, clean(m.group(1))), m.group(2)
        p = urlsplit(href)
        if p.scheme != "https" or p.netloc.lower() != host or href == seen_at:
            continue
        if not is_job_page(href):
            continue
        head = re.search(r"(?is)<h[1-6]\b[^>]*>(.*?)</h[1-6]>", inner)  # a whole card can be one link: its heading is the title
        title = one_line(head.group(1) if head else inner)
        if not title or len(title) > 160 or _NOT_TITLE.match(title) or not re.search(r"[A-Za-z]{3}", title):
            continue
        out.setdefault(href, title)
    return out


def next_page(page: str, url: str) -> str | None:
    for m in re.finditer(r"(?is)<(?:a|link)\b([^>]*)>([^<]{0,20})", page):
        href = re.search(r"(?i)href\s*=\s*[\"']([^\"'#]+)[\"']", m.group(1))
        if href and (re.search(r"(?i)rel\s*=\s*[\"']next[\"']|aria-label\s*=\s*[\"']next(?: page)?[\"']", m.group(1))
                     or re.match(r"(?i)^\s*next(?: page)?\s*[›»>]*\s*$", clean(m.group(2)))):
            to = urljoin(url, clean(href.group(1)))
            if urlsplit(to).netloc.lower() == urlsplit(url).netloc.lower():
                return to
    return None


async def links(c: Client, src, terms, cap) -> Found:
    found, url, read = Found(), src["url"], set()
    while url and url not in read:
        if len(read) >= LINK_PAGES:
            found.complete, found.note = False, f"only the first {LINK_PAGES} pages of the job list were read"
            break
        read.add(url)
        try:
            page, final = await c.request("GET", url)
        except FetchError as e:
            if len(read) == 1:
                raise
            found.complete, found.note = False, f"stopped early: {e}"
            break
        before = len(found.seen)
        for href, title in job_links(page, final).items():
            found.add(Job(href, title, href))
        if len(found.seen) == before:
            break
        url = next_page(page, final)
    if not found.seen:
        raise EmptyBoard("the careers page no longer lists job pages")
    return found


# ---------------------------------------------------------------- SAP SuccessFactors career sites

def _sf_rows(page: str, origin: str) -> list[Job]:
    links = list(re.finditer(r'(?is)<a\b([^>]*class="[^"]*jobTitle-link[^"]*"[^>]*)>(.*?)</a>', page))
    rows, seen = [], set()
    for k, a in enumerate(links):
        href = re.search(r'href="([^"]+)"', a.group(1))
        if not href:
            continue
        url = urljoin(origin, clean(href.group(1)))
        m = re.search(r"/(\d{5,})/?(?:\?.*)?$", url)
        jid = m.group(1) if m else url
        if jid in seen or urlsplit(url).netloc != urlsplit(origin).netloc:
            continue
        seen.add(jid)
        tail = page[a.end(): links[k + 1].start() if k + 1 < len(links) else a.end() + 4000]
        loc = re.search(r'(?is)(?:class="[^"]*jobLocation[^"]*"|-section-(?:location|city)-value")[^>]*>\s*(.*?)\s*</(?:span|div|td)>', tail)
        date = re.search(r'(?is)class="[^"]*jobDate[^"]*"[^>]*>\s*(.*?)\s*<', tail)
        rows.append(Job(jid, one_line(a.group(2)), url, [one_line(loc.group(1))] if loc and one_line(loc.group(1)) else [],
                        None, iso_date(one_line(date.group(1))) if date else None))
    return rows


async def successfactors(c: Client, src, terms, cap) -> Found:
    base = src["base"].rstrip("/")
    origin = "/".join(base.split("/")[:3])
    state: dict = {"kind": None, "offset": {}}

    async def html_page(path, term, n):
        start = state["offset"].get((term, n), 0)
        page = await c.text(f"{base}/{path}/?{urlencode({'q': term, 'startrow': start})}")
        rows = _sf_rows(page, origin)
        state["offset"][(term, n + 1)] = start + len(rows)
        m = re.search(r"(?is)(?:of\s*<b>|Showing \d+ to \d+ of )\s*([\d,]+)", page)
        total = int(m.group(1).replace(",", "")) if m else None
        # convert to the "n * size + len" arithmetic sweep() uses
        more = bool(rows) and (start + len(rows) < total if total is not None else len(rows) >= 10)
        here = n * 25 + len(rows)
        return rows, (max(total or 0, here + 1) if more else here), page

    async def csb(term, n):
        d = await c.json(f"{base}/services/recruiting/v1/jobs",
                         {"keywords": term, "locale": "en_US", "location": "", "pageNumber": n, "sortBy": "recent"})
        rows = []
        for it in d.get("jobSearchResult") or []:
            r = (it or {}).get("response") or {}
            jid, title = str(r.get("id") or ""), one_line(r.get("unifiedStandardTitle") or r.get("jobTitle"))
            if not jid or not title:
                continue
            slug = re.sub(r"[?#&\s/\\]+", "-", clean(r.get("unifiedUrlTitle") or r.get("urlTitle") or "job")).strip("-") or "job"
            locs = r.get("jobLocationShort") or []
            locs = [one_line(x).strip(" ,") for x in (locs if isinstance(locs, list) else [locs])]
            rows.append(Job(jid, title, f"{base}/job/{slug}/{jid}-en_US", [x for x in locs if x], mode_from_record(r),
                            iso_date(r.get("unifiedStandardStart"))))
        total = d.get("totalJobs") or 0
        return rows, (n * 25 + len(rows) + (1 if (n + 1) * 10 < total and rows else 0))

    async def page(term, n):
        if state["kind"] is None:  # find which of the three layouts this tenant runs, using an empty search
            for kind in ("search", "tile-search-results"):
                try:
                    if (await html_page(kind, "", 0))[0]:
                        state["kind"] = kind
                        break
                except NotFound:
                    continue
            else:
                rows, _ = await csb("", 0)
                if not rows:
                    raise EmptyBoard("this board lists no jobs at all")
                state["kind"] = "csb"
            state["offset"].clear()
        if state["kind"] == "csb":
            return await csb(term, n)
        rows, total, _ = await html_page(state["kind"], term, n)
        return rows, total

    try:
        return await sweep(page, terms, 25, cap)
    except (EmptyBoard, NotFound, RobotsDisallowed) as e:
        # Newer sites fill the results page in with a script, from an address robots.txt puts off limits.
        # They still publish every posting in a public feed made for search engines.
        try:
            return await successfactors_feed(c, origin)
        except (EmptyBoard, NotFound, RobotsDisallowed):
            raise e from None


_SF_PLACE = re.compile(r"\s*\(([^()]*,[^()]*)\)\s*$")


async def successfactors_feed(c: Client, origin: str) -> Found:
    """The whole board from /sitemap.xml: a job feed with titles and descriptions, or a plain list of addresses."""
    xml = await c.text(f"{origin}/sitemap.xml", max_body=40 * 1024 * 1024)
    host, found = urlsplit(origin).netloc.lower(), Found()

    def tag(item, name):
        m = re.search(rf"(?is)<{name}\b[^>]*>(.*?)</{name}>", item)
        return re.sub(r"(?s)^\s*<!\[CDATA\[(.*)\]\]>\s*$", r"\1", m.group(1)) if m else ""

    for item in re.findall(r"(?is)<(?:item|url)\b[^>]*>(.*?)</(?:item|url)>", xml):
        url = clean(tag(item, "link") or tag(item, "loc"))
        m = re.search(r"/job/[^?#]*?/(\d{5,})/?$", url)
        if not m or urlsplit(url).netloc.lower() != host:
            continue
        title = one_line(tag(item, "title"))
        if title:
            place = _SF_PLACE.search(title)
            loc = one_line(tag(item, "g:location")) or (place.group(1) if place else "")
            body = clean(clean(tag(item, "description")))
            found.add(Job(m.group(1), _SF_PLACE.sub("", title), url, [loc] if loc else [], description=body, needs_detail=len(body) < 200))
        else:
            # …/job/Reno-Application-Security-Engineer-NV-89501/: city, title, state and zip code in one
            title, st = sitemap_title(url), re.search(r"-([A-Z]{2})-\d{5}(?:-\d{4})?/\d+/?$", url)
            if st:
                title = re.sub(rf" {st.group(1)} \d{{5}}(?: \d{{4}})?$", "", title)
            found.add(Job(m.group(1), title, url, [f"{st.group(1)}, US"] if st else [], extra={"from_slug": True}))
    if not found.seen:
        raise EmptyBoard("this board lists no jobs at all")
    return found


async def successfactors_detail(c, src, job) -> dict:
    page = await c.text(job.url)
    out = read_job_page(page)
    title = re.search(r'(?is)<(\w+)\b[^>]*itemprop="title"[^>]*>(.*?)</\1>', page)
    if title and one_line(title.group(2)) and not out.get("title"):
        out["title"] = one_line(title.group(2))
    places = []  # one address block per office
    for block in re.split(r'(?i)itemprop="address"', page)[1:]:
        g = [re.search(rf'(?i)itemprop="{k}"\s+content="([^"]+)"', block) for k in ("addressLocality", "addressRegion", "addressCountry")]
        places.append(", ".join(one_line(x.group(1)) for x in g if x))
    places = list(dict.fromkeys(x for x in places if x))
    if len(places) > 1:
        out["locations"] = places
    place = re.search(r'(?is)joblayouttoken-label"[^>]*>\s*Locations?:?\s*</span>\s*<span\b[^>]*>(.*?)</span>', page)
    if place and one_line(place.group(1)) and not out.get("locations"):
        out["locations"] = [one_line(place.group(1))]
    return out


# ---------------------------------------------------------------- iCIMS and Jibe (iCIMS' newer front end)

async def icims(c: Client, src, terms, cap) -> Found:
    origin = f"https://{src['host']}"

    async def page(term, n):
        t = await c.text(f"{origin}/jobs/search?{urlencode({'ss': 1, 'searchKeyword': term, 'pr': n, 'in_iframe': 1})}")
        rows = []
        for card in re.split(r"iCIMS_JobCardItem|iCIMS_JobsTable[^>]*>\s*<div class=\"row", t)[1:]:
            href = re.search(r'href="([^"]*/jobs/(\d+)/[^"]*?/job[^"]*)"', card)
            title = re.search(r"(?is)<h[23]\b[^>]*>(.*?)</h[23]>", card)
            if not href or not title:
                continue
            u = urlsplit(urljoin(origin, clean(href.group(1))))
            if not u.netloc.endswith(".icims.com"):
                continue
            loc = re.search(r"(?is)field-label[^>]*>\s*(?:Job )?Locations?\b[^<]*</span>\s*<span\b[^>]*>(.*?)</span>", card)
            posted = re.search(r'(?is)Posted Date\s*</span>\s*<span[^>]*title="([^"]+)"', card)
            rows.append(Job(href.group(2), one_line(title.group(1)), f"https://{u.netloc}{u.path}",
                            [x.strip() for x in one_line(loc.group(1)).split("|") if x.strip()] if loc else [],
                            None, iso_date(posted.group(1)) if posted else None))
        # portals show anywhere from 10 to 50 a page, so go by "Page 1 of 4" rather than by how full the page is
        gap = r"(?:\s|&nbsp;|<[^>]*>)*"
        m = re.search(rf"(?i)\bPage{gap}\d+{gap}of{gap}(\d+)", t)
        here = n * 20 + len(rows)
        return rows, (here + 1 if rows and n + 1 < int(m.group(1)) else here) if m else None

    return await sweep(page, terms, 20, cap)


async def icims_detail(c, src, job) -> dict:
    return read_job_page(await c.text(job.url + "?in_iframe=1"))


async def jibe(c: Client, src, terms, cap) -> Found:
    origin = f"https://{src['host']}"

    async def page(term, n):
        d = await c.json(f"{origin}/api/jobs?{urlencode({'keywords': term, 'page': n + 1, 'limit': 100, 'sortBy': 'relevance'})}")
        if not isinstance(d.get("jobs"), list):
            raise FetchError("unexpected search response")
        rows = []
        for it in d["jobs"]:
            r = (it or {}).get("data") or it or {}
            slug = str(r.get("slug") or r.get("req_id") or "").strip()
            if not slug:
                continue
            locs = [r.get("full_location") or r.get("short_location") or ", ".join(
                x for x in (r.get("city"), r.get("state"), r.get("country")) if x)]
            for m in as_list(r.get("multipleLocations")) or as_list(r.get("additional_locations")):
                locs.append(m if isinstance(m, str) else (m or {}).get("full_location") or ", ".join(
                    str(x) for x in ((m or {}).get("city"), (m or {}).get("state"), (m or {}).get("country")) if x))
            desc = "\n".join(clean(r.get(k)) for k in ("description", "responsibilities", "qualifications") if r.get(k))
            rows.append(Job(slug, one_line(r.get("title")), f"{origin}/jobs/{quote(slug)}", [x for x in locs if x],
                            mode_from_record(r), iso_date(r.get("posted_date") or r.get("create_date")), desc,
                            needs_detail=len(desc) < 400))
        return rows, d.get("totalCount") if isinstance(d.get("totalCount"), int) else None

    return await sweep(page, terms, 100, cap)


# ---------------------------------------------------------------- SmartRecruiters, Greenhouse, Lever, Ashby

async def smartrecruiters(c: Client, src, terms, cap) -> Found:
    slug = src["slug"]

    async def page(term, n):
        d = await c.json(f"https://api.smartrecruiters.com/v1/companies/{quote(slug)}/postings?{urlencode({'q': term, 'limit': 100, 'offset': n * 100})}")
        rows = []
        for p in d.get("content") or []:
            l = p.get("location") or {}
            hint = ("hybrid", "location.hybrid: yes") if l.get("hybrid") else ("remote", "location.remote: yes") if l.get("remote") else \
                   ("onsite", "neither remote nor hybrid is set") if l.get("remote") is False and l.get("hybrid") is False else None
            loc = l.get("fullLocation") or ", ".join(str(x).upper() if len(str(x)) == 2 else str(x) for x in (l.get("city"), l.get("region"), l.get("country")) if x)
            rows.append(Job(str(p.get("id")), one_line(p.get("name")), f"https://jobs.smartrecruiters.com/{quote(slug)}/{p.get('id')}",
                            [loc] if loc else [], hint, iso_date(p.get("releasedDate"))))
        return rows, d.get("totalFound")

    return await sweep(page, terms, 100, cap)


async def smartrecruiters_detail(c, src, job) -> dict:
    d = await c.json(f"https://api.smartrecruiters.com/v1/companies/{quote(src['slug'])}/postings/{quote(job.id)}")
    s = ((d.get("jobAd") or {}).get("sections")) or {}
    return {"description": "\n".join(clean((s.get(k) or {}).get("text")) for k in
                                     ("jobDescription", "qualifications", "additionalInformation") if s.get(k))}


async def _whole_board(rows) -> Found:
    if not rows:
        raise EmptyBoard("this board lists no jobs at all")
    found = Found()
    for j in rows:
        found.add(j)
    return found


async def greenhouse(c: Client, src, terms, cap) -> Found:
    d = await c.json(f"https://boards-api.greenhouse.io/v1/boards/{quote(src['slug'])}/jobs", max_body=30 * 1024 * 1024)
    return await _whole_board([Job(str(j["id"]), one_line(j.get("title")), j.get("absolute_url") or "",
                                   [x for x in [(j.get("location") or {}).get("name")] if x],
                                   mode_from_record({m.get("name"): m.get("value") for m in j.get("metadata") or [] if isinstance(m, dict)}),
                                   iso_date(j.get("first_published") or j.get("updated_at"))) for j in d.get("jobs") or []])


async def greenhouse_detail(c, src, job) -> dict:
    d = await c.json(f"https://boards-api.greenhouse.io/v1/boards/{quote(src['slug'])}/jobs/{quote(job.id)}")
    return {"description": clean(d.get("content"))}


async def lever(c: Client, src, terms, cap) -> Found:
    d = await c.json(f"https://api.lever.co/v0/postings/{quote(src['slug'])}?mode=json", max_body=30 * 1024 * 1024)
    rows = []
    for j in d if isinstance(d, list) else []:
        cat = j.get("categories") or {}
        wt = j.get("workplaceType")
        rows.append(Job(str(j.get("id")), one_line(j.get("text")), j.get("hostedUrl") or "",
                        cat.get("allLocations") or ([cat["location"]] if cat.get("location") else []),
                        (mode_from_field(wt), f"workplaceType: {wt}") if mode_from_field(wt) else None, iso_date(j.get("createdAt")),
                        clean(j.get("descriptionPlain") or j.get("description")) + "\n" + clean(j.get("additionalPlain")), needs_detail=False))
    return await _whole_board(rows)


async def ashby(c: Client, src, terms, cap) -> Found:
    d = await c.json(f"https://api.ashbyhq.com/posting-api/job-board/{quote(src['slug'])}", max_body=30 * 1024 * 1024)
    rows = []
    for j in d.get("jobs") or []:
        locs = [j.get("location")] + [x.get("location") for x in as_list(j.get("secondaryLocations")) if isinstance(x, dict)]
        rows.append(Job(str(j.get("id")), one_line(j.get("title")), j.get("jobUrl") or "", [x for x in locs if x],
                        mode_from_record(j), iso_date(j.get("publishedAt")), clean(j.get("descriptionPlain") or j.get("descriptionHtml")), needs_detail=False))
    return await _whole_board(rows)


# ---------------------------------------------------------------- Avature

async def avature(c: Client, src, terms, cap) -> Found:
    base = src["url"].split("?")[0].rstrip("/")
    origin = "/".join(base.split("/")[:3])
    state = {"size": 6}

    async def page(term, n):
        url = base + (f"/{quote(term)}" if term else "") + f"/?{urlencode({'jobOffset': n * state['size']})}"
        t = await c.text(url)
        rows, seen = [], set()
        for block in re.split(r'(?i)<(?:article|div)\b[^>]*class="[^"]*article--result', t)[1:]:
            a = re.search(r'(?is)<a\b[^>]*href="([^"]*/JobDetail[/?][^"]+)"[^>]*>(.*?)</a>', block)
            if not a or not one_line(a.group(2)):
                continue
            url_ = urljoin(origin, clean(a.group(1)))
            m = re.search(r"/JobDetail/(?:[^/?#]+/)?(\d+)|jobId=(\d+)", url_)
            jid = (m.group(1) or m.group(2)) if m else url_
            if jid in seen:
                continue
            seen.add(jid)
            loc = re.search(r'(?is)(?:list-item-location|subtitle--location|article__header__text__subtitle)[^>]*>(.*?)</(?:span|div)>', block)
            txt = one_line(loc.group(1)) if loc else ""
            rows.append(Job(jid, one_line(a.group(2)), url_, [txt] if "," in txt and len(txt) < 80 else []))
        if n == 0 and rows:
            state["size"] = len(rows)
        if not rows and n == 0 and "JobDetail" in t:
            raise FetchError("the results page layout was not recognised")
        m = re.search(r'aria-label="([\d,]+) results?"', t)
        total = int(m.group(1).replace(",", "")) if m else None
        more = rows and (total is None and len(rows) >= state["size"] or total is not None and n * state["size"] + len(rows) < total)
        return rows, n * 6 + len(rows) + (1 if more else 0)

    return await sweep(page, terms, 6, min(cap, 60), most=60)  # the site lists no more than 60


# ---------------------------------------------------------------- Taleo Enterprise

def _taleo_row(r, host, section):
    cols = [x for x in (r.get("column") or [])]
    vals = []
    for v in cols:
        if isinstance(v, str) and v.strip().startswith("["):
            try:
                v = "; ".join(str(x) for x in json.loads(v))
            except ValueError:
                pass
        vals.append(one_line(v))
    if not vals:
        return None
    title = next((v for v in vals if re.search(r"[A-Za-z]{3}", v) and not iso_date(v)), "")
    posted = next((iso_date(v) for v in vals if iso_date(v)), None)
    loc = next((v for v in vals if v and v != title and not iso_date(v) and re.search(r"[A-Za-z]{2}", v)
                and (";" in v or "-" in v or "," in v)), "")
    jid = str(r.get("contestNo") or r.get("jobId") or "").strip()
    if not jid or not title:
        return None
    return Job(jid, title, f"https://{host}/careersection/{section}/jobdetail.ftl?{urlencode({'job': jid, 'lang': 'en'})}",
               [loc] if loc else [], None, posted)


async def taleo(c: Client, src, terms, cap) -> Found:
    host, section = src["host"], src["section"]
    shell = await c.text(f"https://{host}/careersection/{quote(section)}/jobsearch.ftl?lang=en")
    m = re.search(r"[?&]portal=(\d+)", shell) or re.search(r"[\"']portal(?:Id|No)?[\"']?\s*[:=]\s*[\"']?(\d+)", shell)
    if not m:
        raise FetchError("could not find the job search on this Taleo page")
    url = f"https://{host}/careersection/rest/jobboard/searchjobs?{urlencode({'lang': 'en', 'portal': m.group(1)})}"

    async def page(term, n):
        d = await c.json(url, {
            "multilineEnabled": False, "sortingSelection": {"sortBySelectionParam": "1", "ascendingSortingOrder": "false"},
            "fieldData": {"fields": {"KEYWORD": term, "LOCATION": ""}, "valid": True},
            "filterSelectionParam": {"searchFilterSelections": []},
            "advancedSearchFiltersSelectionParam": {"searchFilterSelections": []}, "pageNo": n + 1},
            headers={"tz": "GMT+00:00"})  # dates in UTC, like the rest of the app
        if not isinstance(d.get("requisitionList"), list):
            raise FetchError("unexpected search response")
        rows = [x for x in (_taleo_row(r, host, section) for r in d["requisitionList"]) if x]
        return rows, (d.get("pagingData") or {}).get("totalCount")

    return await sweep(page, terms, 25, cap)


async def taleo_detail(c, src, job) -> dict:
    page = await c.text(job.url)
    out = read_job_page(page)
    if not out.get("description"):
        chunks = [clean(unquote(x.replace("\\:", ":"))) for x in re.findall(r"'((?:%[0-9A-Fa-f]{2}|[^'\\]|\\.){400,})'", page)]
        if chunks:
            out["description"] = max(chunks, key=len)[:20000]
    return out


# ---------------------------------------------------------------- single-company sites

async def amazon(c: Client, src, terms, cap) -> Found:
    async def page(term, n):
        d = await c.json(f"https://www.amazon.jobs/en/search.json?{urlencode({'base_query': term, 'loc_query': '', 'result_limit': 100, 'offset': n * 100, 'sort': 'relevant'})}")
        rows = []
        for j in d.get("jobs") or []:
            path = j.get("job_path") or ""
            if not path.startswith("/"):
                continue
            locs = []
            for e in as_list(j.get("locations")):
                try:
                    e = json.loads(e) if isinstance(e, str) else e
                    locs.append(e.get("normalizedLocation") or e.get("location"))
                except (ValueError, AttributeError):
                    pass
            locs = [x for x in locs if x] or [x for x in [j.get("normalized_location") or j.get("location")] if x]
            rows.append(Job(str(j.get("id_icims") or j.get("id")), one_line(j.get("title")), "https://www.amazon.jobs" + path, locs,
                            None, iso_date(j.get("posted_date")),
                            "\n".join(clean(j.get(k)) for k in ("description", "basic_qualifications", "preferred_qualifications") if j.get(k)),
                            needs_detail=False))
        return rows, d.get("hits")
    return await sweep(page, terms, 100, cap)


async def google(c: Client, src, terms, cap) -> Found:
    xml = await c.text("https://www.google.com/about/careers/applications/jobs/feed.xml", max_body=64 * 1024 * 1024)
    if "<jobs" not in xml[:3000]:
        raise FetchError("the Google jobs feed did not load")

    def tag(block, name):
        m = re.search(rf"(?is)<{name}>(.*?)</{name}>", block)
        v = m.group(1).strip() if m else ""
        return v[9:-3] if v.startswith("<![CDATA[") else v

    rows = []
    for block in re.findall(r"(?is)<job>(.*?)</job>", xml):
        title = one_line(tag(block, "title"))
        if not clean(tag(block, "jobid")):
            continue
        locs = [", ".join(x for x in (clean(tag(b, k)) for k in ("city", "state", "country")) if x)
                for b in re.findall(r"(?is)<location>(.*?)</location>", block)]
        rows.append(Job(clean(tag(block, "jobid")), title, clean(tag(block, "url")), [x for x in locs if x], None,
                        iso_date(clean(tag(block, "published"))), clean(tag(block, "description")) if keep(title) else "", needs_detail=False))
    return await _whole_board(rows)


async def apple(c: Client, src, terms, cap) -> Found:
    rx = re.compile(r'window\.__staticRouterHydrationData\s*=\s*JSON\.parse\("((?:\\.|[^"\\])*)"\)')

    async def page(term, n):
        t = await c.text(f"https://jobs.apple.com/en-us/search?{urlencode({'search': term, 'sort': 'relevance', 'page': n + 1})}")
        m = rx.search(t)
        if not m:
            raise FetchError("Apple's search page layout was not recognised")
        s = ((json.loads(json.loads(f'"{m.group(1)}"')).get("loaderData") or {}).get("search")) or {}
        rows = []
        for r in s.get("searchResults") or []:
            if not r.get("id") or not r.get("postingTitle"):
                continue
            locs = []
            for l in as_list(r.get("locations")):
                nm, ct = l.get("name") or "", l.get("countryName") or ""
                locs.append(f"{nm}, {l.get('stateProvince') or ''}, {ct}".replace(", ,", ",") if nm and nm != ct else ct)
            rows.append(Job(str(r["id"]), one_line(r["postingTitle"]),
                            f"https://jobs.apple.com/en-us/details/{quote(str(r['id']))}/{quote(r.get('transformedPostingTitle') or 'role')}",
                            [x for x in locs if x], ("remote", "homeOffice: yes") if r.get("homeOffice") is True else None,
                            iso_date(r.get("postDateInGMT") or r.get("postingDate")), clean(r.get("jobSummary"))))
        return rows, s.get("totalRecords")
    return await sweep(page, terms, 20, min(cap, 60), most=60)  # the site lists no more than 60


async def ibm(c: Client, src, terms, cap) -> Found:
    async def page(term, n):
        must = [{"simple_query_string": {"query": term, "fields": ["keywords^1", "body^1", "url^2", "description^2", "h1s_content^2", "title^3", "field_text_01"]}}] if term else []
        d = await c.json("https://www-api.ibm.com/search/api/v2", {
            "appId": "careers", "scopes": ["careers2"], "query": {"bool": {"must": must}}, "post_filter": {"bool": {"must": []}},
            "size": 30, "from": n * 30, "sort": [{"_score": "desc"}, {"pageviews": "desc"}], "lang": "zz", "localeSelector": {},
            "sm": {"query": term, "lang": "zz"},
            "_source": ["_id", "title", "url", "description", "language", "dcdate", "field_keyword_05", "field_keyword_08",
                        "field_keyword_17", "field_keyword_18", "field_keyword_19"]})
        hits = (d.get("hits") or {}).get("hits")
        if not isinstance(hits, list):
            raise FetchError("unexpected search response")
        rows = []
        for h in hits:
            s = h.get("_source") or {}
            url = s.get("url") or ""
            if not url.startswith("https://"):
                continue
            mode = s.get("field_keyword_17")
            rows.append(Job(str(h.get("_id") or url), one_line(s.get("title")), url,
                            [", ".join(x for x in (s.get("field_keyword_19"), s.get("field_keyword_05")) if isinstance(x, str) and x)],
                            (mode_from_field(mode), f"Work arrangement: {mode}") if mode_from_field(mode) else None,
                            iso_date(s.get("dcdate")), clean(s.get("description"))))
        return rows, None
    return await sweep(page, terms, 30, cap)


SEARCH = {"workday": workday, "oracle": oracle, "phenom": phenom, "eightfold": eightfold, "radancy": radancy,
          "sitemap": sitemap, "links": links, "successfactors": successfactors, "icims": icims, "jibe": jibe,
          "smartrecruiters": smartrecruiters, "greenhouse": greenhouse, "lever": lever, "ashby": ashby,
          "avature": avature, "taleo": taleo, "amazon": amazon, "google": google, "apple": apple, "ibm": ibm}
DETAIL = {"workday": workday_detail, "oracle": oracle_detail, "phenom": phenom_detail, "eightfold": eightfold_detail,
          "radancy": radancy_detail, "icims": icims_detail, "successfactors": successfactors_detail, "smartrecruiters": smartrecruiters_detail,
          "greenhouse": greenhouse_detail, "taleo": taleo_detail}
PLATFORM = {"workday": "Workday", "oracle": "Oracle Recruiting", "phenom": "Phenom", "eightfold": "Eightfold",
            "radancy": "Radancy", "sitemap": "Company site", "links": "Company site", "successfactors": "SAP SuccessFactors", "icims": "iCIMS",
            "jibe": "iCIMS Jibe", "smartrecruiters": "SmartRecruiters", "greenhouse": "Greenhouse", "lever": "Lever",
            "ashby": "Ashby", "avature": "Avature", "taleo": "Taleo", "amazon": "Company site", "google": "Company site",
            "apple": "Company site", "ibm": "Company site", "auto": "Company site", "manual": "Company site"}


def search_link(src: dict, term: str, company: dict | None = None) -> str | None:
    """A link a person can open to see this search on the company's own site."""
    q, a = quote(term), src.get("ats")
    if a == "workday":
        return f"https://{src['host']}/{src['site']}?q={q}"
    if a == "oracle":
        return f"https://{src['host']}/hcmUI/CandidateExperience/en/sites/{src['site']}/jobs?keyword={q}"
    if a == "phenom":
        return f"{_phenom_base(src)}/{src.get('prefix') or 'us/en'}/search-results?keywords={q}"
    if a == "eightfold":
        return f"https://{src['host']}/careers?query={q}&domain={quote(src['domain'])}"
    if a == "radancy":
        return f"https://{src['host']}/search-jobs/{q}"
    if a == "successfactors":
        return f"{src['base']}/search/?q={q}"
    if a == "icims":
        return f"https://{src['host']}/jobs/search?ss=1&searchKeyword={q}"
    if a == "jibe":
        return f"https://{src['host']}/jobs?keywords={q}"
    if a == "smartrecruiters":
        return f"https://jobs.smartrecruiters.com/?company={quote(src['slug'])}&keyword={q}"
    if a == "greenhouse":
        return f"https://job-boards.greenhouse.io/{quote(src['slug'])}"
    if a == "lever":
        return f"https://jobs.lever.co/{quote(src['slug'])}"
    if a == "ashby":
        return f"https://jobs.ashbyhq.com/{quote(src['slug'])}"
    if a == "avature":
        return f"{src['url'].rstrip('/')}/{q}"
    if a == "taleo":
        return f"https://{src['host']}/careersection/{src['section']}/jobsearch.ftl?lang=en&keyword={q}"
    if a == "amazon":
        return f"https://www.amazon.jobs/en/search?base_query={q}"
    if a == "google":
        return f"https://www.google.com/about/careers/applications/jobs/results/?q={q}"
    if a == "apple":
        return f"https://jobs.apple.com/en-us/search?search={q}"
    if a == "ibm":
        return f"https://www.ibm.com/careers/search?q={q}"
    if src.get("url"):
        return src["url"].replace("{q}", q)
    return None
