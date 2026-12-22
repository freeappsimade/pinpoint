"""Scan orchestration: which source to try for each company, what to store, and honest status."""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from . import filters, store
from .adapters import DETAIL, PLATFORM, SEARCH, EmptyBoard, Found, Job, page_detail
from .classify import parse_locations, rules, work_mode
from .discover import discover
from .http import Blocked, Client, FetchError, NotFound, RobotsDisallowed
from .pages import best_date

DISCOVERY_DAYS = 30
PARTIAL_DAYS = 14
DROPPED_PER_COMPANY = 4000  # postings remembered so that filter changes can apply without a new scan
WORKDAY_LIMIT = 3  # challenges in a row before Workday is left alone for the rest of the scan
WORKDAY_AT_ONCE = 4
FAILED = {"failed", "blocked", "robots"}


class NotTried(Blocked):
    """The site was never asked in this scan, so this says nothing about the company itself."""


class WorkdayGate:
    """Stops asking Workday once it is answering with bot checks, instead of knocking on every tenant."""

    def __init__(self, main: asyncio.Semaphore | None = None):
        self.run, self.read, self.closed = 0, 0, False
        self.untried: set[int] = set()  # companies passed over because the gate was closed
        self._main, self._own = main, asyncio.Semaphore(WORKDAY_AT_ONCE)

    @asynccontextmanager
    async def slot(self, src: dict):
        """All Workday tenants share one slow lane, so a company reading Workday gives its place in the
        main queue to another company and waits here instead."""
        if src["ats"] != "workday":
            yield
            return
        if self._main:
            self._main.release()
        try:
            async with self._own:
                yield
        finally:
            if self._main:
                await self._main.acquire()

    def check(self):
        if self.closed:
            raise NotTried("Workday is answering automated clients with a bot check, so it was skipped for the rest of this scan")

    def ok(self):
        self.run, self.read = 0, self.read + 1

    def refused(self):
        self.run += 1
        if self.run >= WORKDAY_LIMIT:
            self.closed = True


class Scanner:
    def __init__(self):
        self.task: asyncio.Task | None = None
        self.state: dict = {"running": False}

    @property
    def running(self) -> bool:
        return bool(self.task and not self.task.done())

    def start(self, companies: list[dict], scope: str) -> bool:
        if self.running or not companies:
            return False
        self.state = {"running": True, "scope": scope, "started": store.now(), "t0": time.time(), "total": len(companies),
                      "done": 0, "found": 0, "new": 0, "active": [], "status": {}, "requests": 0, "stopped": False, "set_aside": 0}
        self.task = asyncio.create_task(self._run(companies, scope))
        return True

    def stop(self) -> None:
        if self.running:
            self.state["stopped"] = True
            self.task.cancel()

    def snapshot(self) -> dict:
        s = {k: v for k, v in self.state.items() if k != "t0"}
        s["running"] = self.running
        if self.running:
            s["seconds"] = int(time.time() - self.state["t0"])
        return s

    async def _run(self, companies: list[dict], scope: str, client: Client | None = None) -> None:
        cfg = store.settings()
        st = self.state
        with store.db() as con:
            scan_id = con.execute("INSERT INTO scans(started,companies,scope) VALUES(?,?,?)",
                                  (store.now(), len(companies), scope)).lastrowid
        c = client or Client(min_delay=float(cfg["seconds_between_requests_per_site"]), respect_robots=bool(cfg["respect_robots"]))
        sem = asyncio.Semaphore(int(cfg["companies_at_once"]))
        gate = WorkdayGate(sem)
        failed: list[int] = []

        async def one(co):
            async with sem:
                st["active"].append(co["name"])
                try:
                    status, found, new = await scan_company(c, co, gate, scan_id, cfg)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # one company must never end the scan
                    msg = f"{type(e).__name__}: {e}"
                    with store.db() as con:
                        store.save_board(con, co["id"], status="failed", message=msg[:300], checked_at=store.now())
                    status, found, new = "failed", 0, 0
                finally:
                    st["active"].remove(co["name"])
                if status in FAILED and co["id"] not in gate.untried:
                    failed.append(co["id"])
                st["done"] += 1
                st["found"] += found
                st["new"] += new
                st["status"][status] = st["status"].get(status, 0) + 1
                st["requests"] = c.requests

        tasks = [asyncio.create_task(one(x)) for x in companies]
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if client is None:
                await c.aclose()
            st.update(running=False, active=[], finished=store.now())
            with store.db() as con:
                if c.answered:  # when no site at all answered, it was our own connection: count nothing against anyone
                    st["set_aside"] = store.count_failures(con, failed)
                con.execute("UPDATE scans SET finished=?, read_ok=?, new_jobs=? WHERE id=?",
                            (store.now(), st["status"].get("ok", 0) + st["status"].get("partial", 0), st["new"], scan_id))


async def _expand(c: Client, co: dict, board: dict) -> list[dict]:
    """Turn the registry entry into concrete sources, reading the careers page where the platform isn't known."""
    out = []
    listed = co["sources"]
    if board.get("user_url"):
        listed = [{"ats": "auto", "url": board["user_url"]}] + [s for s in listed if s["ats"] != "auto"]
    for s in listed:
        if s["ats"] != "auto":
            out.append(s)
            continue
        fresh = board.get("discovered_at") and datetime.strptime(board["discovered_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc) > datetime.now(timezone.utc) - timedelta(days=DISCOVERY_DAYS)
        if fresh and board.get("discovered") and board.get("status") not in FAILED:  # after a failure, look again
            out += json.loads(board["discovered"])
            continue
        try:
            got, landed = await discover(c, co, [s["url"]] if s.get("url") else [])
        except FetchError as e:
            out.append({"ats": "error", "error": e})
            continue
        with store.db() as con:
            store.save_board(con, co["id"], discovered=json.dumps(got), discovered_at=store.now(), careers_page=landed)
        out += [dict(x, also=True) if s.get("also") else x for x in got]
    # Workday last: it is the platform most likely to refuse
    main = [s for s in out if not s.get("also")]
    main.sort(key=lambda s: s["ats"] == "workday")
    uniq, seen = [], set()
    for s in main + [s for s in out if s.get("also")]:
        k = json.dumps({a: str(b).lower() for a, b in s.items() if a not in ("also", "error")}, sort_keys=True)
        if k not in seen or s["ats"] == "error":
            seen.add(k)
            uniq.append(s)
    return uniq


async def _read(c: Client, src: dict, gate: WorkdayGate, cap: int) -> Found:
    if src["ats"] == "error":
        raise src["error"]
    if src["ats"] == "manual":
        raise FetchError("this career site has no search the app can read")
    if src["ats"] != "workday":
        return await SEARCH[src["ats"]](c, src, rules().plan, cap)
    gate.check()
    try:
        found = await SEARCH["workday"](c, src, rules().plan, cap)
    except Blocked:
        gate.refused()
        raise
    gate.ok()
    return found


def build_row(src: dict, job: Job, detailed: bool) -> dict | None:
    R = rules()
    cats = R.categories(job.title, job.description)
    if not job.url.startswith("https://"):
        return None
    raw = [str(x) for x in job.locations if x]
    labels, countries = parse_locations(raw)
    mode, why = work_mode(hint=job.hint, locations=raw, title=job.title, description=job.description)
    return {"ext_key": f"{src['ats']}:{job.id}", "platform": PLATFORM[src["ats"]], "title": job.title[:300], "url": job.url,
            "categories": cats, "work_mode": mode, "work_mode_why": why, "locations": labels, "countries": countries,
            "raw_locations": raw, "hint": json.dumps(job.hint) if job.hint else None, "posted": job.posted, "salary": job.salary,
            "description": job.description[:20000], "detailed": int(detailed), "matched": int(bool(cats)), "stamp": R.stamp}


async def _details(c: Client, src: dict, jobs: list[Job], have: dict, limit: int) -> set[str]:
    """Fill in descriptions, full locations and work mode from each posting's own page."""
    fn, done, misses = DETAIL.get(src["ats"], page_detail), set(), 0
    for job in jobs:
        old = have.get(f"{src['ats']}:{job.id}")
        job.posted = best_date(job.posted, old["posted"] if old else None)
        if old and old["detailed"]:  # already read on an earlier scan
            job.description = old["description"]
            job.hint = job.hint or (tuple(json.loads(old["hint"])) if old["hint"] else None)
            job.salary = job.salary or old["salary"]
            if len(json.loads(old["raw_locations"])) >= len(job.locations):
                job.locations = json.loads(old["raw_locations"])
            if job.extra.get("from_slug") or src["ats"] == "radancy":
                job.title = old["title"]
            done.add(job.id)
            continue
        if not job.needs_detail:
            done.add(job.id)
            continue
        if limit <= 0 or misses >= 3:
            continue
        limit -= 1
        try:
            d = await fn(c, src, job)
        except NotFound:
            continue
        except (Blocked, RobotsDisallowed):
            break
        except FetchError:
            misses += 1
            continue
        if d.get("title") and (job.extra.get("from_slug") or src["ats"] == "radancy"):
            job.title = d["title"]
        if len(d.get("description") or "") > len(job.description):
            job.description = d["description"]
        new_labels = parse_locations(d.get("locations") or [])[0]
        if new_labels and len(new_labels) >= len(parse_locations(job.locations)[0]):
            keep_mode = [x for x in job.locations if not parse_locations([x])[0]]  # e.g. a bare "Remote"
            job.locations = list(d["locations"]) + keep_mode
        job.hint = d.get("hint") or job.hint
        job.posted, job.salary = best_date(job.posted, d.get("posted")), d.get("salary") or job.salary
        done.add(job.id)
    return done


def _worst(errors: list[Exception]) -> tuple[str, str]:
    for kind, status in ((Blocked, "blocked"), (RobotsDisallowed, "robots")):
        e = next((e for e in errors if isinstance(e, kind)), None)
        if e:
            return status, str(e)
    e = next((e for e in errors if not isinstance(e, (EmptyBoard, NotFound))), errors[-1] if errors else FetchError("no source"))
    return "failed", str(e)


def next_plan(before: str | None, plan) -> tuple[dict, bool]:
    """Compare what this scan searches for with what earlier scans did. Returns (what to remember, narrowed).

    After a search term is removed, postings only it found will be missing from the results without being closed.
    While that is so, "not seen" must not mean "gone". The wider search is remembered for PARTIAL_DAYS, by which
    time anything that really wasn't seen has lapsed by itself."""
    wide, depth = {t.lower() for t in plan} | ({plan.broad.lower()} if plan.broad else set()), rules().depth
    now_plan = {"wide": sorted(wide), "depth": depth}
    old = json.loads(before) if before else None
    if not old or (set(old["wide"]) <= wide and old["depth"] <= depth):
        return now_plan, False
    since = old.get("narrowed_at") or store.now()
    if since < _days_ago(PARTIAL_DAYS):
        return now_plan, False
    return {"wide": sorted(wide | set(old["wide"])), "depth": max(depth, old["depth"]), "narrowed_at": since}, True


def _days_ago(n: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%SZ")


async def scan_company(c: Client, co: dict, gate: WorkdayGate, scan_id: int | None, cfg: dict) -> tuple[str, int, int]:
    with store.db() as con:
        board, have = store.board(con, co["id"]), store.known(con, co["id"])
    if co["sources"] and all(s["ats"] == "manual" for s in co["sources"]) and not board.get("user_url"):
        with store.db() as con:
            store.save_board(con, co["id"], status="manual", message="No search the app can read. Open the site to check it.",
                             source=json.dumps(co["sources"][0]), checked_at=store.now())
        return "manual", 0, 0

    sources = await _expand(c, co, board)
    R = rules()
    plan, narrowed = next_plan(board.get("plan"), R.plan)
    cap, limit = R.depth, int(cfg["details_per_company"])
    errors, notes, used, rows, listed, by_term, covered = [], [], [], [], {}, {}, set()
    main_done = False
    for src in sources:
        if main_done and not src.get("also"):
            continue
        async with gate.slot(src):
            try:
                found = await _read(c, src, gate, cap)
            except FetchError as e:
                errors.append(e)
                continue
            jobs = list(found.jobs.values())
            done = await _details(c, src, jobs, have, limit)
        main_done = main_done or not src.get("also")
        used.append(src)
        if not found.complete:
            notes.append(found.note)
        rows += [(src, j, j.id in done) for j in jobs]
        prefix = src["ats"] + ":"
        for j in found.seen.values():
            if j.id not in found.jobs and j.url.startswith("https://") and len(listed) < DROPPED_PER_COMPANY:
                listed.setdefault(prefix + j.id, (PLATFORM[src["ats"]], j.title[:300], j.url, [str(x) for x in j.locations if x], json.dumps(j.hint) if j.hint else None, j.posted))
        for term, ids in found.terms.items():
            by_term.setdefault(term.lower(), set()).update(prefix + i for i in ids)
        covered |= {t.lower() for t in found.covered}

    new = 0
    with store.db() as con:
        if not used:
            status, msg = _worst(errors)
            if any(isinstance(e, NotTried) for e in errors):
                gate.untried.add(co["id"])
            src = next((s for s in sources if s["ats"] == "workday"), None) or next((s for s in sources if s["ats"] not in ("error", "sitemap", "links")), None)
            store.save_board(con, co["id"], status=status, message=msg[:300], platform=PLATFORM.get(src["ats"]) if src else None,
                             source=json.dumps(src) if src else None, checked_at=store.now())
            return status, 0, 0
        # Sorted here, in one go, under the filters in force now: they may have been edited since the search ran.
        stamp = rules().stamp
        rows = [r for r in (build_row(*x) for x in rows) if r]
        kept = {r["ext_key"] for r in rows if r["matched"]}
        for r in rows:
            new += store.upsert_job(con, co["id"], scan_id, r) and r["matched"]
        keys = {r["ext_key"] for r in rows}
        store.upsert_dropped(con, co["id"], scan_id, stamp if stamp == R.stamp else "", [(k, *v) for k, v in listed.items() if k not in keys])
        keys |= listed.keys()
        status = "partial" if notes else "ok"
        if status == "ok" and not narrowed:  # only a complete read may retire postings that are gone
            con.executemany("UPDATE jobs SET active=0 WHERE company_id=? AND ext_key=?", [(co["id"], k) for k in have if k not in keys])
        else:  # otherwise not seeing a posting doesn't prove it is gone, so let it lapse after two weeks unseen
            con.execute("UPDATE jobs SET active=0 WHERE company_id=? AND last_seen<?", (co["id"], _days_ago(PARTIAL_DAYS)))
        con.execute("DELETE FROM jobs WHERE company_id=? AND active=0 AND matched=0 AND mark='' AND notes='' AND applied_on IS NULL", (co["id"],))
        con.execute("DELETE FROM term_hits WHERE company_id=?", (co["id"],))
        con.executemany("INSERT INTO term_hits(company_id,term,kept,only_this,covered) VALUES(?,?,?,?,?)", [
            *((co["id"], t, len(ids & kept), len((ids & kept) - set().union(*(o for u, o in by_term.items() if u != t))), 0) for t, ids in by_term.items()),
            *((co["id"], t, 0, 0, 1) for t in covered if t not in by_term)])
        store.save_board(con, co["id"], status=status, message="; ".join(n for n in notes if n)[:300], plan=json.dumps(plan), fails=0, fail_log=None,
                         platform=PLATFORM[used[0]["ats"]], source=json.dumps({k: v for k, v in used[0].items() if k != "also"}), checked_at=store.now())
    if rules().stamp != R.stamp:  # filters were saved while this company was being read
        await asyncio.to_thread(filters.reclassify)
    return status, len(kept), new


scanner = Scanner()
