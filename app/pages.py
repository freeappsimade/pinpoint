"""Read one job page: schema.org JobPosting JSON-LD first, then microdata, then plain text."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

from .classify import clean, mode_from_field, one_line

_LD = re.compile(r"(?is)<script\b[^>]*type\s*=\s*[\"']?application/ld\+json[\"']?[^>]*>(.*?)</script>")


def best_date(listed: str | None, known: str | None) -> str | None:
    """Pick between the date just listed and one known already. 'That day or earlier' never moves a date forward:
    a site that says '30+ days ago' says so again on every scan."""
    if listed and known and listed.endswith("~"):
        return min(listed, known)
    return listed or known


def iso_date(v) -> str | None:
    """Best-effort 'YYYY-MM-DD'. Handles ISO, epoch s/ms, 'Posted 3 Days Ago', US short and long dates.
    'Posted 30+ Days Ago' gives the date 30 days back with a trailing '~', meaning that day or earlier."""
    if v in (None, "", 0):
        return None
    now = datetime.now().astimezone()
    if isinstance(v, (int, float)) or (isinstance(v, str) and re.fullmatch(r"\d{10}(\d{3})?", v)):
        n = float(v)
        n = n / 1000 if n > 1e11 else n
        try:
            return datetime.fromtimestamp(n, timezone.utc).date().isoformat()
        except (ValueError, OverflowError, OSError):
            return None
    s = str(v).strip()
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        try:
            return datetime(int(m[1]), int(m[2]), int(m[3])).date().isoformat()
        except ValueError:
            return None
    low = s.lower()
    if "today" in low or "just posted" in low:
        return now.date().isoformat()
    if "yesterday" in low:
        return (now - timedelta(days=1)).date().isoformat()
    m = re.search(r"(\d+)(\+?)\s*(day|week|month)s?\s+ago", low)
    if m:
        return (now - timedelta(days=int(m[1]) * {"day": 1, "week": 7, "month": 30}[m[3]])).date().isoformat() + ("~" if m[2] else "")
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b", s)
    if m:
        y = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
        try:
            return datetime(y, int(m[1]), int(m[2])).date().isoformat()
        except ValueError:
            return None
    t = re.sub(r"\s+", " ", s.replace(",", " ")).strip()
    for fmt in ("%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y", "%d-%b-%Y", "%a %b %d %H:%M:%S UTC %Y",
                "%a %b %d %H:%M:%S GMT %Y"):
        try:
            return datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _walk(node):
    if isinstance(node, list):
        for x in node:
            yield from _walk(x)
    elif isinstance(node, dict):
        yield node
        if "@graph" in node:
            yield from _walk(node["@graph"])


def job_posting(page: str) -> dict | None:
    for m in _LD.finditer(page or ""):
        raw = m.group(1).strip()
        data = None
        for attempt in (raw, re.sub(r"[\x00-\x1f]+", " ", raw)):
            try:
                data = json.loads(attempt)
                break
            except ValueError:
                continue
        for node in _walk(data):
            t = node.get("@type")
            if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                return node
    return None


def ld_locations(ld: dict) -> list[str]:
    places = ld.get("jobLocation") or []
    places = places if isinstance(places, list) else [places]
    out = []
    for p in places:
        if isinstance(p, str):
            out.append(p)
            continue
        a = (p or {}).get("address") if isinstance(p, dict) else None
        if isinstance(a, str):
            out.append(a)
            continue
        if not isinstance(a, dict):
            continue
        c = a.get("addressCountry")
        c = c.get("name") if isinstance(c, dict) else c
        parts = [one_line(x) for x in (a.get("addressLocality"), a.get("addressRegion"), c)]
        parts = [x for x in parts if x and not re.match(r"(?i)^(unavailable|n/?a|null|none)$", x)]
        if parts:
            out.append(", ".join(dict.fromkeys(parts)) if len(parts) < 3 else ", ".join(parts))
    return out


def ld_salary(ld: dict) -> str | None:
    b = ld.get("baseSalary")
    if not isinstance(b, dict):
        return None
    v = b.get("value")
    v = v if isinstance(v, dict) else {"value": v}
    try:
        lo, hi = (float(v[k]) if v.get(k) not in (None, "") else None for k in ("minValue", "maxValue"))
        one = float(v["value"]) if v.get("value") not in (None, "") else None
    except (TypeError, ValueError):
        return None
    cur = "$" if b.get("currency") in (None, "", "USD") else f"{b['currency']} "
    unit = {"HOUR": "/hr", "YEAR": "/yr", "MONTH": "/mo"}.get(str(v.get("unitText") or b.get("unitText") or "").upper(), "")
    if lo and hi and hi >= lo:
        return f"{cur}{lo:,.0f}–{hi:,.0f}{unit}"
    one = one or lo or hi
    return f"{cur}{one:,.0f}{unit}" if one else None


def read_job_page(page: str) -> dict:
    """Return whatever the page states: title, description, locations, hint, posted, salary."""
    out: dict = {}
    ld = job_posting(page)
    if ld:
        out["title"] = one_line(ld.get("title"))
        d = ld.get("description")
        if isinstance(d, str) and "%20" in d:
            d = unquote(d)
        extra = " \n".join(x for x in (ld.get(k) for k in ("responsibilities", "qualifications", "skills")) if isinstance(x, str))
        out["description"] = clean(d) + ("\n" + clean(extra) if extra else "")
        out["locations"] = ld_locations(ld)
        out["posted"] = iso_date(ld.get("datePosted"))
        out["salary"] = ld_salary(ld)
        jt = ld.get("jobLocationType")
        jt = ", ".join(jt) if isinstance(jt, list) else jt
        mode = "remote" if isinstance(jt, str) and "telecommut" in jt.lower() else mode_from_field(jt)
        if mode:
            out["hint"] = (mode, f"jobLocationType: {jt}")
    if not out.get("description"):
        m = re.search(r"(?is)<(div|span|section|article)\b[^>]*(?:itemprop=[\"']description[\"']|class=[\"'][^\"']*\b(?:jobdescription|job-description|ats-description|job__description|jobDescription)\b)[^>]*>(.*)", page or "")
        if m:
            body = m.group(2)
            end = re.search(r"(?i)class=[\"'][^\"']*(?:social-apply|jobmarkets|similar-jobs|related-jobs)|<footer\b", body)
            out["description"] = clean(body[: end.start() if end else 40000])[:20000]
    if not out.get("posted"):
        m = re.search(r"(?i)itemprop=[\"']datePosted[\"'][^>]*content=[\"']([^\"']+)", page or "") or re.search(
            r"(?i)content=[\"']([^\"']+)[\"'][^>]*itemprop=[\"']datePosted", page or "")
        if m:
            out["posted"] = iso_date(m.group(1))
    if not out.get("locations"):
        m = re.search(r"(?is)itemprop=[\"']jobLocation[\"'][^>]*>(.*?)</", page or "")
        if m and one_line(m.group(1)):
            out["locations"] = [one_line(m.group(1))]
        else:
            g = [re.search(rf"(?i)itemprop=[\"']{k}[\"'][^>]*content=[\"']([^\"']+)", page or "") for k in
                 ("addressLocality", "addressRegion", "addressCountry")]
            parts = [one_line(x.group(1)) for x in g if x]
            if parts:
                out["locations"] = [", ".join(parts)]
    return {k: v for k, v in out.items() if v}
