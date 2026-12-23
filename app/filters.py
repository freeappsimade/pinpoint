"""The editable filters: checking, saving, history, and showing what a change would do before it is saved.

A filter document:
  search.terms        what is typed into each career site
  search.broad        one wide word tried first; terms it fully covers on a site are skipped there
  search.depth        how many results to read per term
  categories[]        what is kept. not_title: a title with one of these never counts as this category. title: phrases that are enough on their own. needs_context: phrases that
                      count only beside one of context_words. description: two different ones add the category
                      to a posting that already matched by title. catch_all: used only when nothing else matches
  drop, drop_unless   titles to throw away, and phrases that rescue them

Every save is a new row in filter_revs, so any earlier version can be brought back. The browser is never
trusted: validate() is the only way a document gets in, whatever sent it.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import Counter, defaultdict

from . import store
from .classify import DEFAULTS, Rules, _phrase_rx, parse_locations, rules, set_rules, title_text, work_mode

MAX_TERMS, MAX_CATEGORIES, MAX_PHRASES, MAX_LEN, MAX_LABEL = 40, 20, 300, 60, 40
DEPTH = (50, 1000)
KEEP_REVS = 50
V1_ORIGINAL = "f7be4a2e4b61ceebb249e07d58702c005b91c4caba4fcda400805ebc079dbc49"  # keywords.json as first shipped
_lock = threading.Lock()
_notice = ""


class Conflict(Exception):
    """Someone (another tab) saved since this edit began."""


class Invalid(Exception):
    def __init__(self, errors):
        super().__init__(errors[0]["message"] if errors else "Invalid filters")
        self.errors = errors


# ---------------------------------------------------------------- checking

def validate(raw) -> tuple[dict | None, list[dict]]:
    """Return (clean document, errors). Tidies spacing and drops duplicates; refuses anything it can't make sense of."""
    errs: list[dict] = []

    def err(path, message, value=None):
        errs.append({"path": path, "message": message, "value": value if isinstance(value, str) else None})

    def flag(v, default):
        return v if isinstance(v, bool) else default

    def phrases(v, path, *, title=True):
        if v is None:
            return []
        if not isinstance(v, list):
            err(path, "Expected a list of phrases")
            return []
        out, seen = [], set()
        for p in v:
            if not isinstance(p, str):
                err(path, "Phrases must be text")
                continue
            q = re.sub(r"[\x00-\x1f\x7f​]+", " ", p)
            q = title_text(q).lower() if title else re.sub(r"\s+", " ", q).strip().lower()
            if not q:
                continue
            if len(q) > MAX_LEN:
                err(path, f"“{q[:30]}…” is too long. Keep phrases under {MAX_LEN} characters.", p)
            elif len(re.findall(r"[^\W_]", q)) < 2:
                err(path, f"“{q}” would match almost anything. Use at least two letters or digits.", p)
            elif q.count("*") > 3 or "**" in q:
                err(path, f"“{q}” has too many wildcards. Use up to three, not side by side.", p)
            elif q not in seen:
                seen.add(q)
                out.append(q)
        if len(out) > MAX_PHRASES:
            err(path, f"Too many phrases here ({len(out)}). The limit is {MAX_PHRASES}.")
        return out

    def term(v, path):
        if not isinstance(v, str):
            err(path, "Search words must be text")
            return None
        q = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f​]+", " ", v)).strip()
        if not q:
            return None
        if len(q) > MAX_LEN or len(re.findall(r"[^\W_]", q)) < 2:
            err(path, f"“{q[:30]}” should be between 2 and {MAX_LEN} characters.", v)
        elif "*" in q:
            err(path, f"“{q}”: career sites don't understand *. Wildcards only work in the title phrases.", v)
        elif re.search(r"[^\w\s&+#./'’-]", q):
            err(path, f"“{q}” has a character career sites may trip over. Use letters, numbers, spaces and & + # . / - '", v)
        else:
            return q
        return None

    if not isinstance(raw, dict) or raw.get("version") != 2 or not isinstance(raw.get("search"), dict) or not isinstance(raw.get("categories"), list):
        return None, [{"path": "", "message": "This isn't a filter file from this app.", "value": None}]
    s, broad_raw = raw["search"], raw["search"].get("broad")
    broad_raw = broad_raw if isinstance(broad_raw, dict) else {}
    broad = {"on": flag(broad_raw.get("on"), False), "term": ""}
    if broad_raw.get("term") or broad["on"]:
        broad["term"] = term(broad_raw.get("term") or "", "search.broad") or ""
        if not broad["term"] and not any(e["path"] == "search.broad" for e in errs):
            err("search.broad", "Enter the word to start with, or turn this off.")
        elif " " in broad["term"]:
            err("search.broad", "Use a single word here.", broad["term"])
    depth = s.get("depth", 200)
    if isinstance(depth, bool) or not isinstance(depth, int) or not DEPTH[0] <= depth <= DEPTH[1]:
        err("search.depth", f"Results per search must be a whole number from {DEPTH[0]} to {DEPTH[1]}.")
        depth = 200
    terms, seen = [], set()
    for t in s.get("terms") if isinstance(s.get("terms"), list) else []:
        t = t if isinstance(t, dict) else {"term": t}
        q = term(t.get("term"), "search.terms")
        if q and q.lower() not in seen:
            seen.add(q.lower())
            terms.append({"term": q, "on": flag(t.get("on"), True)})
    if len(terms) > MAX_TERMS:
        err("search.terms", f"Too many search terms ({len(terms)}). The limit is {MAX_TERMS}.")
    if not broad["on"] and not any(t["on"] for t in terms):
        err("search.terms", "Turn on at least one search term, or scans would find nothing.")

    cats, ids, labels = [], set(), set()
    for i, c in enumerate(raw["categories"]):
        path = f"categories.{i}"
        if not isinstance(c, dict):
            err(path, "This category couldn't be read.")
            continue
        label = one = re.sub(r"\s+", " ", str(c.get("label") or "")).strip()
        cid = str(c.get("id") or "")
        if not label:
            err(path + ".label", "Give this category a name.")
        elif len(one) > MAX_LABEL:
            err(path + ".label", f"Keep the name under {MAX_LABEL} characters.", label)
        elif label.lower() in labels:
            err(path + ".label", f"Two categories are called “{label}”.", label)
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", cid) or cid in ids:
            err(path, f"“{label or cid}” has a missing or repeated id.")
        ids.add(cid)
        labels.add(label.lower())
        cat = {"id": cid, "label": label, "on": flag(c.get("on"), True), "shown": flag(c.get("shown"), True), "catch_all": flag(c.get("catch_all"), False),
               "title": phrases(c.get("title"), path + ".title"), "not_title": phrases(c.get("not_title"), path + ".not_title"),
               "needs_context": phrases(c.get("needs_context"), path + ".needs_context"),
               "description": phrases(c.get("description"), path + ".description", title=False)}
        if cat["on"] and not cat["title"] and not cat["needs_context"]:
            err(path + ".title", f"“{label}” has no title phrases, so it can never match. Add one or turn the category off.")
        cats.append(cat)
    if len(cats) > MAX_CATEGORIES:
        err("categories", f"Too many categories ({len(cats)}). The limit is {MAX_CATEGORIES}.")
    if not any(c["on"] for c in cats):
        err("categories", "Turn on at least one category, or every posting would be dropped.")
    doc = {"version": 2, "search": {"broad": broad, "depth": depth, "terms": terms}, "categories": cats,
           "context_words": phrases(raw.get("context_words"), "context_words"), "drop": phrases(raw.get("drop"), "drop"),
           "drop_unless": phrases(raw.get("drop_unless"), "drop_unless")}
    return (None if errs else doc), errs


def warnings(doc: dict, counts: dict | None = None, pool: int = 0, saved: dict | None = None) -> list[str]:
    """Things that are allowed but probably not meant. Phrases already in the saved filters aren't called too broad."""
    known = {p for c in (saved or {}).get("categories", []) if c["on"] for p in c["title"]}
    out = []
    kept = {p: c["label"] for c in doc["categories"] if c["on"] for p in c["title"]}
    both = [p for p in doc["drop"] if p in kept and p not in doc["drop_unless"]]
    out += [f"“{p}” is in {kept[p]} and also in the titles to drop. Dropping wins." for p in both]
    if not doc["context_words"] and any(c["needs_context"] for c in doc["categories"] if c["on"]):
        out.append("The list of context words is empty, so phrases that need one will never match.")
    on = sum(t["on"] for t in doc["search"]["terms"])
    if on > 20:
        out.append(f"{on} search terms are on. Each one is another round of requests to every site, so scans will be slow.")
    for p, n in (counts or {}).items():
        if pool >= 100 and n > pool * 0.25 and p in kept and p not in known:
            out.append(f"“{p}” matches {n:,} of the {pool:,} postings seen so far. It may be too broad.")
    return out


def from_v1(old: dict) -> dict:
    """Convert a keywords.json from the first version of the app."""
    cats = old.get("categories") if isinstance(old.get("categories"), dict) else {}
    return {"version": 2, "search": {"broad": {"on": True, "term": "security"}, "depth": 200, "terms": [{"term": t, "on": True} for t in old.get("search_terms") or []]},
            "categories": [{"id": re.sub(r"[^a-z0-9_-]+", "-", str(k).lower()).strip("-_")[:32] or f"cat{i}", "label": v.get("label") or k, "on": True, "shown": k != "other",
                            "catch_all": k == "other", "title": v.get("title"), "needs_context": v.get("needs_context"), "description": v.get("description")}
                           for i, (k, v) in enumerate(cats.items()) if isinstance(v, dict)],
            "context_words": old.get("context_words"), "drop": old.get("exclude_title"), "drop_unless": old.get("exclude_unless")}


def parse_file(raw) -> dict:
    """A document from a backup file, either version. Raises Invalid."""
    if isinstance(raw, dict) and "search_terms" in raw and "version" not in raw:
        raw = from_v1(raw)
    doc, errs = validate(raw)
    if errs:
        raise Invalid(errs)
    return doc


# ---------------------------------------------------------------- saving and loading

def defaults() -> dict:
    return json.loads(DEFAULTS.read_text("utf-8"))


def describe(old: dict, new: dict) -> str:
    """One line for the history list."""
    bits = []

    def delta(a, b, where):
        plus, minus = [x for x in b if x not in a], [x for x in a if x not in b]
        for verb, xs in (("added", plus), ("removed", minus)):
            if xs:
                bits.append(f"{verb} {', '.join(f'“{x}”' for x in xs[:3])}{f' and {len(xs) - 3} more' if len(xs) > 3 else ''} {'to' if verb == 'added' else 'from'} {where}")

    a, b = ({t["term"]: t["on"] for t in d["search"]["terms"]} for d in (old, new))
    delta(list(a), list(b), "search terms")
    for state, word in ((True, "on"), (False, "off")):
        xs = [t for t in b if t in a and a[t] != b[t] and b[t] is state]
        if xs:
            bits.append(f"turned {word} {', '.join(f'“{x}”' for x in xs[:3])}{f' and {len(xs) - 3} more' if len(xs) > 3 else ''}")
    if old["search"]["broad"] != new["search"]["broad"]:
        n = new["search"]["broad"]
        bits.append(f"broad search {'on with “' + n['term'] + '”' if n['on'] else 'off'}")
    if old["search"]["depth"] != new["search"]["depth"]:
        bits.append(f"results per search {new['search']['depth']}")
    oc, nc = ({c["id"]: c for c in d["categories"]} for d in (old, new))
    for i, c in nc.items():
        if i not in oc:
            bits.append(f"new category “{c['label']}”")
            continue
        o = oc[i]
        if o["label"] != c["label"]:
            bits.append(f"renamed “{o['label']}” to “{c['label']}”")
        if o["on"] != c["on"]:
            bits.append(f"turned {c['label']} {'on' if c['on'] else 'off'}")
        if o["shown"] != c["shown"]:
            bits.append(f"{c['label']} {'ticked' if c['shown'] else 'unticked'} by default")
        for k in ("title", "not_title", "needs_context", "description"):
            delta(o[k], c[k], c["label"] + ("" if k == "title" else " titles to leave out" if k == "not_title" else " (with a context word)" if k == "needs_context" else " descriptions"))
    bits += [f"deleted category “{c['label']}”" for i, c in oc.items() if i not in nc]
    delta(old["context_words"], new["context_words"], "context words")
    delta(old["drop"], new["drop"], "titles to drop")
    delta(old["drop_unless"], new["drop_unless"], "exceptions")
    if not bits and old != new:
        bits.append("changed the order")
    text = "; ".join(bits)
    return (text[:1].upper() + text[1:])[:400]


def _insert(con, doc: dict, summary: str, origin: str) -> int:
    rev = con.execute("INSERT INTO filter_revs(saved_at,doc,summary,origin) VALUES(?,?,?,?)",
                      (store.now(), json.dumps(doc, ensure_ascii=False), summary, origin)).lastrowid
    con.execute("DELETE FROM filter_revs WHERE rev <= ?", (rev - KEEP_REVS,))
    _know(con, [doc])
    return rev


# ---------------------------------------------------------------- new defaults, offered to people with their own settings

# What the defaults held before the app began keeping track (1.8.0). These are never offered as new.
FIRST_TYPES = {"vuln", "appsec", "prodsec", "grc", "other"}
FIRST_TERMS = {"vulnerability management", "application security", "product security", "penetration testing", "grc", "cybersecurity", "information security",
               "technology risk", "devsecops", "red team", "fedramp", "it audit", "it controls"}


def _known(con) -> tuple[set, set]:
    """Types of work and search terms this copy has had or been offered. One that was deleted since isn't new."""
    k = store.pref(con, "known_defaults")
    if k:
        return set(k["types"]), set(k["terms"])
    types, terms = set(FIRST_TYPES), set(FIRST_TERMS)
    for r in con.execute("SELECT doc FROM filter_revs"):
        try:
            doc = validate(json.loads(r["doc"]))[0]
        except ValueError:
            doc = None
        if doc:
            types |= {c["id"] for c in doc["categories"]}
            terms |= {t["term"].lower() for t in doc["search"]["terms"]}
    return types, terms


def _know(con, docs: list[dict]) -> None:
    types, terms = _known(con)
    for d in docs:
        types |= {c["id"] for c in d["categories"]}
        terms |= {t["term"].lower() for t in d["search"]["terms"]}
    store.set_pref(con, "known_defaults", {"types": sorted(types), "terms": sorted(terms)})


def _unseen(con) -> tuple[list[dict], list[dict]]:
    """Types of work and search terms in the defaults that this copy has never had. Someone with their own settings
    doesn't get new defaults by themselves, because the app can't tell what they would want changed."""
    types, terms = _known(con)
    doc, new = rules().doc, validate(defaults())[0]
    ids, labels, have = {c["id"] for c in doc["categories"]}, {c["label"].lower() for c in doc["categories"]}, {t["term"].lower() for t in doc["search"]["terms"]}
    return ([c for c in new["categories"] if c["id"] not in types | ids and c["label"].lower() not in labels],
            [t for t in new["search"]["terms"] if t["term"].lower() not in terms | have])


def whats_new() -> dict:
    with store.db() as con:
        cats, terms = _unseen(con)
    return {"types": [c["label"] for c in cats], "terms": [t["term"] for t in terms]}


def answer_new(add: bool) -> dict:
    """Add what is new to the settings in force, leaving the rest of them alone, or stop offering it."""
    with store.db() as con:
        cats, terms = _unseen(con)
        if not add:
            _know(con, [validate(defaults())[0]])
    doc, rev = json.loads(json.dumps(rules().doc)), rules().rev
    if add:
        at = next((i for i, c in enumerate(doc["categories"]) if c["catch_all"]), len(doc["categories"]))
        doc["categories"][at:at] = cats
        doc["search"]["terms"] += terms
    done = save(doc, rev)
    return {**done, "was": rev, "types": cats if add else [], "new_terms": terms if add else []}


def activate() -> None:
    """Load the newest saved version that still checks out, and bring stored postings in line with it."""
    global _notice
    _notice = ""
    with _lock:
        with store.db() as con:
            revs = con.execute("SELECT * FROM filter_revs ORDER BY rev DESC").fetchall()
            doc = rev = origin = None
            for i, r in enumerate(revs):
                try:
                    doc, errs = validate(json.loads(r["doc"]))
                except ValueError:
                    doc = None
                if doc:
                    rev, origin = r["rev"], r["origin"]
                    if i:
                        _notice = "Your latest saved settings couldn't be read, so the version before them is in use."
                    break
            if doc is None:
                doc, summary, origin = _first_document()
                if revs:
                    _notice = "Your saved settings couldn't be read, so the defaults are in use."
                rev = _insert(con, doc, summary, origin)
            elif origin == "default" and doc != (shipped := validate(defaults())[0]):
                doc, rev = shipped, _insert(con, shipped, "Updated defaults that came with this version of the app", "default")
        set_rules(Rules(doc, rev))
        reclassify()


def _first_document() -> tuple[dict, str, str]:
    """First start: carry over an edited keywords.json from the first version of the app, else use the defaults."""
    global _notice
    doc = validate(defaults())[0]
    depth = store.settings().get("results_per_search")  # lived in settings.json before
    if isinstance(depth, int) and depth not in (100, 200) and DEPTH[0] <= depth <= DEPTH[1]:
        doc["search"]["depth"] = depth
        return doc, "Defaults, with your own results per search", "user"
    old = store.ROOT / "config" / "keywords.json"
    if old.exists():
        try:
            raw = json.loads(old.read_text("utf-8"))
            if hashlib.sha256(json.dumps(raw, sort_keys=True, ensure_ascii=False).encode()).hexdigest() != V1_ORIGINAL:
                doc = parse_file(raw)
                _notice = ("Your edited keywords.json was carried over. It doesn't include the newer default phrases, such as the product security ones. "
                           "“Use defaults” brings those in.")
                return doc, "Carried over from keywords.json", "user"
        except (ValueError, AttributeError, TypeError, Invalid) as e:
            _notice = f"Your keywords.json couldn't be carried over, so the defaults are in use. The problem: {e}"
    return doc, "Defaults", "default"


def save(raw, base_rev: int) -> dict:
    doc, errs = validate(raw)
    if errs:
        raise Invalid(errs)
    global _notice
    with _lock:
        cur = rules()
        if base_rev != cur.rev:
            raise Conflict()
        if doc == cur.doc:
            return {"rev": cur.rev, "changed": False, "added": 0, "removed": 0, "rescan": False, "details": 0}
        old = cur.doc
        with store.db() as con:
            rev = _insert(con, doc, describe(old, doc), "default" if doc == validate(defaults())[0] else "user")
        # The saved version is in force from here on. If re-sorting is cut short, the next start finishes it.
        set_rules(Rules(doc, rev))
        _notice = ""
        added, removed = reclassify()
    with store.db() as con:
        undetailed = con.execute("SELECT COUNT(*) FROM jobs WHERE active=1 AND matched=1 AND detailed=0").fetchone()[0]
    return {"rev": rev, "changed": True, "added": added, "removed": removed, "rescan": wider(old["search"], doc["search"]), "details": undetailed if added else 0}


def wider(a: dict, b: dict) -> bool:
    """Does search b look for anything search a didn't?"""
    on = lambda s: {t["term"].lower() for t in s["terms"] if t["on"]} | ({s["broad"]["term"].lower()} if s["broad"]["on"] else set())  # noqa: E731
    return bool(on(b) - on(a)) or b["depth"] > a["depth"]


def snapshot() -> dict:
    R = rules()
    with store.db() as con:
        hist = [dict(r) for r in con.execute("SELECT rev,saved_at,summary FROM filter_revs ORDER BY rev DESC")]
        terms = {r["term"]: {"kept": r["k"] or 0, "only": r["o"] or 0, "sites": r["n"] - (r["s"] or 0), "covered": r["s"] or 0} for r in con.execute(
            "SELECT term, COUNT(*) n, SUM(kept) k, SUM(only_this) o, SUM(covered) s FROM term_hits GROUP BY term")}
    return {"rev": R.rev, "doc": R.doc, "defaults": validate(defaults())[0], "history": hist, "terms": terms, "notice": _notice,
            "limits": {"terms": MAX_TERMS, "categories": MAX_CATEGORIES, "phrases": MAX_PHRASES, "length": MAX_LEN, "label": MAX_LABEL, "depth": DEPTH}}


def old_version(rev: int) -> dict | None:
    with store.db() as con:
        r = con.execute("SELECT doc FROM filter_revs WHERE rev=?", (rev,)).fetchone()
    return parse_file(json.loads(r["doc"])) if r else None


# ---------------------------------------------------------------- applying to stored postings

def reclassify() -> tuple[int, int]:
    """Re-sort every stored posting that was last sorted under other filters. Returns (newly kept, newly dropped).
    Works in short transactions so a running scan is never held up for long."""
    R, added, removed, last = rules(), 0, 0, 0
    version = R.stamp.split(".")[0]
    while True:
        with store.db() as con:
            con.execute("BEGIN IMMEDIATE")  # nothing may change these rows between reading and writing them
            rows = con.execute("SELECT id,title,description,raw_locations,hint,matched,active,stamp FROM jobs WHERE stamp<>? AND id>? ORDER BY id LIMIT 4000",
                               (R.stamp, last)).fetchall()
            if not rows:
                return added, removed
            last, light, full = rows[-1]["id"], [], []
            for r in rows:
                cats = R.categories(r["title"], r["description"])
                if r["active"]:
                    added += bool(cats) and not r["matched"]
                    removed += bool(r["matched"]) and not cats
                if cats and (not r["matched"] or r["stamp"].split(".")[0] != version):
                    full.append((*reread(r["title"], r["description"], json.loads(r["raw_locations"]), json.loads(r["hint"]) if r["hint"] else None),
                                 json.dumps(cats), R.stamp, r["id"]))
                else:
                    light.append((json.dumps(cats), int(bool(cats)), R.stamp, r["id"]))
            con.executemany("UPDATE jobs SET categories=?, matched=?, stamp=? WHERE id=?", light)
            con.executemany("UPDATE jobs SET work_mode=?, work_mode_why=?, locations=?, countries=?, categories=?, matched=1, stamp=? WHERE id=?", full)


def reread(title, description, raw_locations, hint) -> tuple:
    mode, why = work_mode(hint=hint, locations=raw_locations, title=title, description=description)
    labels, countries = parse_locations(raw_locations)
    return mode, why, json.dumps(labels, ensure_ascii=False), json.dumps(countries, ensure_ascii=False)


# ---------------------------------------------------------------- trying a change out

def preview(raw, names: dict[int, str]) -> dict:
    """What saving this document would do to the postings seen so far. Changes nothing."""
    doc, errs = validate(raw)
    if errs:
        return {"errors": errs}
    N, O = Rules(doc), rules()
    with store.db() as con:
        rows = con.execute("SELECT id,company_id,title,categories,matched FROM jobs WHERE active=1").fetchall()
        texts: dict[str, str] = {}
        hits_by_title: dict[str, list[str]] = {}
        for r in rows:
            if r["title"] not in texts:
                t = texts[r["title"]] = title_text(r["title"])
                hits_by_title[r["title"]] = N.title_hits(t)
        # Every kept posting, opened or not: some sites send the description along with the search results.
        want = [r["id"] for r in rows if hits_by_title[r["title"]]] if any(N.desc.values()) else []
        desc = {}
        for i in range(0, len(want), 500):
            part = want[i:i + 500]
            desc.update(con.execute(f"SELECT id,description FROM jobs WHERE id IN ({','.join('?' * len(part))})", part).fetchall())
    before, after, added, removed, moved = Counter(), Counter(), [], [], []
    kept_titles, all_titles, n_before, n_after = Counter(), Counter(), 0, 0
    for r in rows:
        was = json.loads(r["categories"]) if r["matched"] else []
        cats = N.finish(hits_by_title[r["title"]], desc.get(r["id"], ""), texts[r["title"]])
        all_titles[r["title"]] += 1
        before.update(was)
        after.update(cats)
        n_before += bool(was)
        n_after += bool(cats)
        if cats:
            kept_titles[r["title"]] += 1
        if was == cats:
            continue
        company = names.get(r["company_id"], "?")
        item = {"title": r["title"], "company": company, "from": [O.labels.get(k, k) for k in was], "to": [N.labels[k] for k in cats]}
        (added if not was else removed if not cats else moved).append(item)
    counts: dict[str, Counter] = defaultdict(Counter)
    for c in N.cats:
        mine = {t: n for t, n in kept_titles.items() if not N.left_out(c["id"], texts[t])}
        for key in ("title", "needs_context"):
            _count(counts[f"{c['id']}.{key}"], c[key], mine, texts)
    if N.drop:
        _count(counts["drop"], doc["drop"], {t: n for t, n in all_titles.items() if N.drop.search(texts[t])}, texts)
    flat = Counter()
    for k, c in counts.items():
        if k.endswith(".title"):
            flat.update(c)
    out = {"errors": [], "warnings": warnings(doc, flat, len(rows), O.doc), "pool": len(rows), "before": n_before, "after": n_after, "categories": after, "was": before, "phrases": counts}
    for k, xs in (("added", added), ("removed", removed), ("moved", moved)):
        xs.sort(key=lambda x: (x["company"].lower(), x["title"]))
        out[k] = {"total": len(xs), "sample": xs[:100]}
    return out


def _count(into: Counter, phrases, titles: dict, texts: dict) -> None:
    for p in phrases:
        rx = _phrase_rx([p])
        into[p] = sum(n for t, n in titles.items() if rx and rx.search(texts[t]))


def dropped(raw, q: str, limit: int = 60) -> dict:
    """Titles these filters throw away. Without a search, only those sharing a word with the search terms are listed,
    as the rest are mostly noise the career sites returned."""
    doc, errs = validate(raw)
    if errs:
        return {"errors": errs}
    R = Rules(doc)
    words = q.lower().split()[:6]
    s = doc["search"]
    ours = {w for t in [x["term"] for x in s["terms"] if x["on"]] + ([s["broad"]["term"]] if s["broad"]["on"] else []) for w in re.findall(r"[^\W_]{3,}", t.lower())}
    # a long word counts inside another (security in cybersecurity); a short one only on its own, or "red" would match "registered"
    near_rx = re.compile("|".join(re.escape(w) if len(w) >= 5 else rf"\b{re.escape(w)}\b" for w in sorted(ours))) if ours else None
    with store.db() as con:
        rows = con.execute("SELECT title, COUNT(*) n FROM jobs WHERE active=1 GROUP BY title").fetchall()
    out, total = [], 0
    for r in rows:
        low = r["title"].lower()
        if not all(w in low for w in words):
            continue
        t = title_text(r["title"])
        if R.title_hits(t):
            continue
        total += r["n"]
        near = bool(near_rx and near_rx.search(low))
        if not words and not near:
            continue
        out.append((not near, -r["n"], low, r["title"], r["n"], t))
    out.sort()
    return {"errors": [], "total": total, "titles": [{"title": x[3], "count": x[4], "dropped_by": R.explain(x[3])["dropped_by"]} for x in out[:limit]], "matching": len(out)}
