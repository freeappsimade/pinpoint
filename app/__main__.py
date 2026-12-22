"""python -m app            start the web app
python -m app scan [--top N] [--only "Name"]   scan from the terminal
python -m app report       print what the last scan could and could not read"""
from __future__ import annotations

import argparse
import asyncio
import collections
import json
import os
import socket
import sys
import threading
import urllib.request
import webbrowser

from . import __version__, store


def _taken(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if os.name != "nt":  # as the server itself does, so a quick restart isn't mistaken for a clash. On Windows it would hide one.
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
            return False
        except OSError:
            return True


def _ours(port: int) -> bool:
    """Is it this app that's already answering on that port?"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=2) as r:
            return json.loads(r.read()).get("app") == "pinpoint"
    except Exception:
        return False


def serve(open_browser: bool) -> None:
    import uvicorn
    cfg = store.settings()
    port = int(cfg["port"])
    host = cfg.get("host", "127.0.0.1")
    show = lambda p: f"http://127.0.0.1:{p}" if host == "127.0.0.1" else f"http://{(cfg.get('allowed_hosts') or [host])[0]}:{p}"  # noqa: E731
    # The set port, or the next free one. If this app is already answering on one of them (it may have moved on
    # an earlier start), open that instead: two copies on one database would run scheduled scans twice.
    want, use = port, None
    for p in range(port, port + 50):
        if not _taken(host, p):
            use = p
            break
        if _ours(p):
            print(f"pinpoint is already running. Open {show(p)}", flush=True)
            print("To restart it, press Ctrl+C in the terminal where it's running, then run ./run.sh again.", flush=True)
            if open_browser:
                webbrowser.open(show(p))
            return
    if use is None:
        sys.exit(f"Port {want} and the 49 after it are all in use by other programs. Set another \"port\" in config/settings.json.")
    if use != want:
        print(f"Port {want} is in use by another program, so this time the app uses port {use}.", flush=True)
    port = use
    url = show(port)
    print(f"pinpoint {__version__}. Open {url}   (Ctrl+C to quit)", flush=True)
    if open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run("app.main:app", host=host, port=port, log_level="warning")


def report() -> None:
    from . import filters
    store.init()
    filters.activate()
    names = {c["id"]: c["name"] for c in store.companies()}
    with store.db() as con:
        rows = con.execute("SELECT company_id,status,platform,message FROM boards WHERE checked_at IS NOT NULL ORDER BY status,company_id").fetchall()
        n = con.execute("SELECT COUNT(*) FROM jobs WHERE active=1 AND matched=1").fetchone()[0]
    print(f"{len(rows)} of {len(names)} companies checked, {n} open matching postings\n")
    by = collections.Counter((r["platform"] or "?", r["status"]) for r in rows)
    for (p, s), k in sorted(by.items()):
        print(f"  {p:24}{s:10}{k:5}")
    bad = [r for r in rows if r["status"] not in ("ok", "partial")]
    print(f"\nNot read ({len(bad)}):")
    for r in bad:
        print(f"  {names[r['company_id']]:38} {r['platform'] or '?':22} {r['status']:8} {r['message'][:110]}")


async def scan(top: int | None, only: str | None) -> None:
    from . import filters
    from .scan import Scanner
    store.init()
    filters.activate()
    cos = store.companies()
    if only:
        cos = [c for c in cos if only.lower() in c["name"].lower()]
    cos = cos[:top] if top else cos
    if not only:  # naming a company scans it even if it was left out or is unreachable
        with store.db() as con:
            out = store.passed_over(con)
        cos = [c for c in cos if c["id"] not in out]
    if not cos:
        sys.exit("No company matches.")
    s = Scanner()
    s.start(cos, "terminal")
    while s.running:
        st = s.snapshot()
        print(f"\r{st['done']}/{st['total']} companies, {st['found']} postings, {st['requests']} requests   ", end="", flush=True)
        await asyncio.wait({s.task}, timeout=1)
    print()
    if s.task.exception():
        raise s.task.exception()


def main() -> None:
    ap = argparse.ArgumentParser(prog="python -m app", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="serve", choices=["serve", "scan", "report"])
    ap.add_argument("--top", type=int, help="scan only the first N companies")
    ap.add_argument("--only", help="scan only companies whose name contains this")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser window")
    a = ap.parse_args()
    store.init()  # create or upgrade the database first: companies() below reads tables that newer versions add
    try:
        from .classify import rules
        rules(), store.settings(), store.companies()
    except (ValueError, KeyError, OSError) as e:
        sys.exit(f"A file in config/ could not be read: {e}\nFix the JSON there (or restore the original) and start again.")
    if a.command == "serve":
        serve(not a.no_browser)
    elif a.command == "scan":
        try:
            asyncio.run(scan(a.top, a.only))
        except KeyboardInterrupt:
            print("\nStopped. Everything read so far is saved.")
        report()
    else:
        report()


if __name__ == "__main__":
    main()
