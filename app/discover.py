"""Work out which hiring platform sits behind a careers page, by reading the page itself."""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from .classify import clean, one_line
from .adapters import is_job_page, job_links
from .http import Blocked, Client, FetchError

MAX_PAGES = 7
OWN_SITE = ("phenom", "eightfold", "radancy", "jibe", "successfactors", "avature")
_ORDER = {a: i for i, a in enumerate((*OWN_SITE, "oracle", "smartrecruiters", "greenhouse", "lever", "ashby",
                                      "icims", "taleo", "sitemap", "links", "workday"))}
_FOLLOW = re.compile(r"(?i)(search|view|see|browse|explore|find|all|open|current)\s+(all\s+|our\s+|open\s+|current\s+|your\s+|for\s+)*(jobs?|roles?|positions?|openings?|opportunit\w+|careers?)|job search|join (us|our team)|^careers?$|^jobs?$|apply now|career opportunities")
_FOLLOW_HREF = re.compile(r"(?i)/(search-?(jobs|results)|jobs?(-search)?|careers?|openings|job-?listings?|opportunities)(/|$|\?|\.html)|//(careers|jobs)\.")
_BAD_WD = re.compile(r"(?i)intern|campus|student|early|universit|private|confidential|agency|alumni")


def registrable(host: str) -> str:
    return ".".join(host.lower().split(".")[-2:])


def fingerprint(page: str, url: str, company_domain: str) -> list[dict]:
    """Every supported platform this page shows evidence of."""
    u = urlsplit(url)
    host, low, out = u.netloc.lower(), page.lower(), []
    unescaped = page.replace("\\/", "/").replace("&amp;", "&").replace("\\u002F", "/")

    if "phapp" in low or "phenompeople.com" in low:
        m = (re.search(r'"?baseUrl"?\s*[:=]\s*"https?://[^/"]+/([a-z]{2,6})/([a-z]{2})/?"', unescaped)
             or re.match(r"/([a-z]{2,6})/([a-z]{2})(?:/|$)", u.path))
        country, lang = (m.group(1), m.group(2)) if m else ("us", "en")
        loc = re.search(r'"locale"\s*:\s*"([a-z]{2}_[a-z]{2,6})"', low)
        out.append({"ats": "phenom", "url": f"https://{host}", "prefix": f"{country}/{lang}",
                    "lang": loc.group(1) if loc else f"{lang}_{country}", "country": country})
    if "eightfold.ai" in low or "pcsxconfig" in low or "vscdn.net" in low:
        m = re.search(r"https?://([a-z0-9-]+\.eightfold\.ai)", unescaped, re.I)
        dom = re.search(r"[?&]domain=([a-z0-9.-]+\.[a-z]{2,})", unescaped, re.I) or re.search(
            r'"domain"\s*:\s*"([a-z0-9.-]+\.[a-z]{2,})"', unescaped, re.I)
        eh = m.group(1).lower() if m and not m.group(1).lower().startswith(("static", "app.", "www")) else None
        if "pcsxconfig" in low or (not eh and "/careers" in u.path):
            eh = host
        if eh:
            out.append({"ats": "eightfold", "host": eh, "domain": (dom.group(1) if dom else company_domain).lower()})
    if "talentbrew" in low or "radancy" in low:
        out.append({"ats": "radancy", "host": host})
    if "jibecdn" in low or "jibeapply" in low or "data-jibe" in low:
        out.append({"ats": "jibe", "host": host})
    if "rmkcdn.successfactors" in low or "jobs2web" in low or 'class="jobtitle-link' in low:
        out.append({"ats": "successfactors", "base": f"https://{host}"})
    m = re.search(r"https?://[a-z0-9.-]+/[^\s\"'<>]*?SearchJobs", unescaped, re.I)
    if m and "avature" in low and registrable(urlsplit(m.group(0)).netloc) in ("avature.net", registrable(host)):
        out.append({"ats": "avature", "url": "https://" + m.group(0).split("://", 1)[1]})

    for m in re.finditer(r"https?://([a-z0-9-]+\.fa\.[a-z0-9.]*oraclecloud\d*\.com)/hcmUI/CandidateExperience/\w+/sites/([\w-]+)", unescaped, re.I):
        out.append({"ats": "oracle", "host": m.group(1).lower(), "site": m.group(2)})
    # Oracle behind the company's own address: the board's real address is on the page's <base> tag
    m = re.search(r'data-apibaseurl="https?://([a-z0-9-]+\.fa\.[a-z0-9.]*oraclecloud\d*\.com)', unescaped, re.I)
    n = re.search(r'data-sitenumber="([\w-]+)"', unescaped, re.I)
    if m and n:
        out.append({"ats": "oracle", "host": m.group(1).lower(), "site": n.group(1)})
    for m in re.finditer(r"https?://([a-z0-9-]+\.icims\.com)/(?:jobs|connect)?", unescaped, re.I):
        h = m.group(1).lower()
        if re.search(r"career|job|external", h):
            out.append({"ats": "icims", "host": h})
    for m in re.finditer(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([a-z0-9_]+)", unescaped, re.I):
        if m.group(1).lower() not in ("embed", "js", "v1"):
            out.append({"ats": "greenhouse", "slug": m.group(1)})
    for rx, ats in ((r"jobs\.lever\.co/([\w-]+)", "lever"), (r"jobs\.ashbyhq\.com/([\w%.-]+)", "ashby"),
                    (r"(?:careers|jobs)\.smartrecruiters\.com/(?!oneclick|\?)([\w-]{3,})", "smartrecruiters")):
        for m in re.finditer(rx, unescaped, re.I):
            out.append({"ats": ats, "slug": m.group(1)})
    for m in re.finditer(r"https?://([a-z0-9-]+\.taleo\.net)/careersection/([\w.-]+)/(?:jobsearch|joblist|moresearch|jobdetail)", unescaped, re.I):
        if not re.search(r"(?i)intern", m.group(2)):
            out.append({"ats": "taleo", "host": m.group(1).lower(), "section": m.group(2)})
    for m in re.finditer(r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:wday/cxs/[^/]+/)?(?:[a-z]{2}-[A-Z]{2}/)?([\w-]+)", unescaped):
        if not _BAD_WD.search(m.group(3)):
            out.append({"ats": "workday", "host": f"{m.group(1)}.{m.group(2)}.myworkdayjobs.com".lower(),
                        "tenant": m.group(1).lower(), "site": m.group(3)})
    seen, uniq = set(), []
    for s in out:
        k = tuple(sorted((a, str(b).lower()) for a, b in s.items()))
        if k not in seen:
            seen.add(k)
            uniq.append(s)
    return uniq


def follow_links(page: str, url: str) -> list[str]:
    """Links that look like the way into the job search, on the company's own domains."""
    out = []
    for m in re.finditer(r"(?is)<a\b[^>]*href\s*=\s*[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", page):
        href, text = urljoin(url, clean(m.group(1))), one_line(m.group(2))[:80]
        p = urlsplit(href)
        if p.scheme not in ("http", "https") or not p.netloc:
            continue
        same = registrable(p.netloc) == registrable(urlsplit(url).netloc)
        careersy = re.search(r"(?i)career|jobs", p.netloc)
        if not (same or careersy) or re.search(r"(?i)login|signin|linkedin|facebook|indeed|glassdoor|\.pdf$", href):
            continue
        score = 2 * bool(_FOLLOW.search(text)) + bool(_FOLLOW_HREF.search(href)) + bool(careersy)
        if score >= 2:
            out.append((score, href.replace("http://", "https://", 1).split("#")[0]))
    out.sort(key=lambda x: -x[0])
    return list(dict.fromkeys(h for _, h in out))[:6]


async def discover(c: Client, company: dict, start: list[str]) -> tuple[list[dict], str]:
    """Return (sources best-first, the careers page that led there)."""
    d = company["domain"]
    usual = [f"https://careers.{d}", f"https://jobs.{d}", f"https://www.{d}/careers", f"https://www.{d}"]  # the home page last: its Careers link
    # a careers page someone gave comes first; if it leads to nothing the scanner can read, the usual places are tried
    queue, fallback = (list(start), usual) if start else (usual, [])
    seen, found, landed, errors = set(), [], "", []
    hosts: list[str] = []
    listing, most = "", 2  # the page with the most links to single postings, if any has at least three
    while (queue or (fallback and not found)) and len(seen) < MAX_PAGES:
        if not queue:
            queue, fallback = fallback, []
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            page, final = await c.request("GET", url)
        except FetchError as e:
            errors.append(e)
            continue
        landed = landed or final
        seen.add(final)
        h = urlsplit(final).netloc.lower()
        if h not in hosts:
            hosts.append(h)
        n = len(job_links(page, final))
        if n > most and not is_job_page(final):  # a posting that links to similar ones is not the list
            listing, most = final, n
        for s in fingerprint(page, final, d):
            if s not in found:
                found.append(s)
        if any(s["ats"] in OWN_SITE for s in found):
            break
        queue = [x for x in follow_links(page, final) if x not in seen] + queue
    if not landed:
        blocked = next((e for e in errors if isinstance(e, Blocked)), None)
        raise blocked or (errors[0] if errors else FetchError("no careers page found"))
    if not any(s["ats"] not in ("workday",) for s in found):
        for h in sorted(hosts, key=lambda h: not re.search(r"career|jobs", h))[:2]:
            found.append({"ats": "sitemap", "url": f"https://{h}"})
        if listing:
            found.append({"ats": "links", "url": listing})
    found.sort(key=lambda s: _ORDER.get(s["ats"], 99))
    return found[:6], landed
