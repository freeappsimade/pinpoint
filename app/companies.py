"""Company lists people add themselves: a plain CSV with name and website, and optionally careers page and group.

    name,website,careers_page,group
    CrowdStrike,crowdstrike.com,,Tech & security
    Acme Credit Union,https://www.acmecu.org/careers,,My list

Any spreadsheet, person or AI can write this. The rest (which hiring platform a company uses) is worked out by
the scanner from the website. A company counts as already listed when its website's domain, or its name once
"Inc.", "Corp." and the like are dropped, matches one that is.
"""
from __future__ import annotations

import csv
import io
import ipaddress
import re
from urllib.parse import urlsplit

LARGEST, TECH, MINE = "Largest US companies", "Tech & security", "My companies"
MAX_ROWS, NAME_LIMIT, GROUP_LIMIT, URL_LIMIT = 1000, 120, 40, 500
COLUMNS = ("name", "website", "careers_page", "group")
_ALIASES = {"company": "name", "company name": "name", "domain": "website", "url": "website", "site": "website", "web site": "website",
            "careers": "careers_page", "careers page": "careers_page", "careers url": "careers_page", "jobs page": "careers_page",
            "category": "group", "list": "group"}
# second-level parts of country domains, so that acme.co.uk is told apart from other.co.uk
_SECOND = {"co", "com", "org", "net", "gov", "ac", "edu", "ltd", "plc", "or", "ne", "go"}
_SUFFIX = re.compile(r"\b(inc|incorporated|corp|corporation|co|company|companies|llc|l\.l\.c|ltd|limited|plc|lp|llp|sa|ag|nv|gmbh|holdings?|group|the|technologies|technology)\b")
_CAREERS_PATH = re.compile(r"(?i)/(careers?|jobs?|join|opportunit|work-with-us|openings)")


def registrable(host: str) -> str:
    """acme.com for careers.acme.com; acme.co.uk for jobs.acme.co.uk."""
    parts = host.lower().strip(".").split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in _SECOND:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def name_key(name: str) -> str:
    s = name.lower().replace("&", " and ")
    s = re.sub(r"[.,'’()]", "", s)
    s = _SUFFIX.sub(" ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def _public_host(host: str) -> bool:
    """Only ordinary public web addresses: never this computer or the local network."""
    if not host or "." not in host or len(host) > 253 or not re.fullmatch(r"[a-z0-9.-]+", host):
        return False
    try:
        ipaddress.ip_address(host)
        return False  # a bare IP address
    except ValueError:
        pass
    return not re.search(r"(^|\.)(localhost|local|internal|lan|home|corp|intranet|test|invalid|example)$", host)


def _url(text: str) -> str:
    text = text.strip().strip("<>").strip()
    return text if "://" in text else "https://" + text


def parse(text: str) -> tuple[list[dict], str]:
    """Rows from pasted or uploaded text, and a problem with the text as a whole (or "")."""
    text = (text or "").replace("﻿", "").strip()
    text = re.sub(r"^```[a-z]*\s*\n|\n```\s*$", "", text).strip()  # an AI's answer often comes in a code block
    if not text:
        return [], "Paste or choose a list first."
    lines = text.splitlines()
    delim = "\t" if "\t" in lines[0] else ";" if lines[0].count(";") > lines[0].count(",") else ","
    table = [r for r in csv.reader(io.StringIO(text), delimiter=delim) if any(c.strip() for c in r)]
    head = [c.strip().lower().replace("_", " ") for c in table[0]]
    head = [_ALIASES.get(h, h.replace(" ", "_")) for h in head]
    if "name" in head and "website" in head:
        cols, start = head, 1
    elif any(h in COLUMNS for h in head):
        return [], "The first line names columns, but not both “name” and “website”."
    else:
        cols, start = list(COLUMNS), 0  # no header line: name, website, careers page, group in that order
    rows = []
    for n, r in enumerate(table[start:], start + 1):
        cells = {c: (r[i].strip() if i < len(r) else "") for i, c in enumerate(cols) if c in COLUMNS}
        rows.append({"line": n, **{c: cells.get(c, "") for c in COLUMNS}})
    if len(rows) > MAX_ROWS:
        return [], f"That's {len(rows):,} companies. Add up to {MAX_ROWS:,} at a time."
    if not rows:
        return [], "There are no companies under the column names."
    return rows, ""


def check(rows: list[dict], existing: list[dict]) -> list[dict]:
    """Mark each row new, listed (already there), repeat (earlier in this list) or problem, with a note saying why."""
    by_domain = {registrable(c["domain"]): c for c in existing}
    by_name = {name_key(c["name"]): c for c in existing}
    seen_d, seen_n, out = {}, {}, []
    for r in rows:
        name = re.sub(r"\s+", " ", r["name"]).strip()
        site, page, group = r["website"].strip(), r["careers_page"].strip(), re.sub(r"\s+", " ", r["group"]).strip() or MINE
        o = {"line": r["line"], "name": name, "website": site, "careers_page": page, "group": group, "domain": "", "status": "new", "note": ""}
        out.append(o)
        host = (urlsplit(_url(site)).hostname or "") if site else ""
        if not name:
            o.update(status="problem", note="No company name")
            continue
        if len(name) > NAME_LIMIT or len(group) > GROUP_LIMIT:
            o.update(status="problem", note=f"Name over {NAME_LIMIT} or group over {GROUP_LIMIT} characters")
            continue
        if not site:
            o.update(status="problem", note="No website")
            continue
        if not _public_host(host) or len(site) > URL_LIMIT:
            o.update(status="problem", note="The website isn't a public web address")
            continue
        if page:
            p = urlsplit(_url(page))
            if p.scheme not in ("https", "http") or not _public_host(p.hostname or "") or len(page) > URL_LIMIT:
                o.update(status="problem", note="The careers page isn't a public web address")
                continue
            o["careers_page"] = _url(page).replace("http://", "https://", 1)
        elif urlsplit(_url(site)).path.strip("/") and _CAREERS_PATH.search(urlsplit(_url(site)).path):
            o["careers_page"] = _url(site).replace("http://", "https://", 1)  # a careers address given as the website
        o["domain"] = d = registrable(host)
        k = name_key(name)
        twin = by_domain.get(d) or (by_name.get(k) if k else None)
        if twin:
            o.update(status="listed", note=f"Already listed as {twin['name']} ({twin['group']})")
        elif d in seen_d or (k and k in seen_n):
            o.update(status="repeat", note=f"Same company as line {seen_d.get(d) or seen_n.get(k)}")
        seen_d.setdefault(d, r["line"])
        if k:
            seen_n.setdefault(k, r["line"])
    return out
