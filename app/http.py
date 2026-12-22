"""HTTP client used for every outbound request.

Rules it enforces, so adapters don't have to:
  * honest, constant User-Agent (no browser impersonation, no rotation, no proxies)
  * one request at a time per host, with a minimum gap
  * robots.txt is honoured (config: respect_robots)
  * a bot challenge is reported as Blocked and never retried or worked around
  * https only, public addresses only, capped redirects and body size
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import random
import re
import socket
import time
from urllib.parse import urljoin, urlsplit

import httpx

from . import __version__

USER_AGENT = f"Mozilla/5.0 (compatible; pinpoint-jobsearch/{__version__}; personal job search, runs locally)"
MAX_BODY = 12 * 1024 * 1024
MAX_REDIRECTS = 5
REQUEST_LIMIT = 120  # seconds for one complete response

# Hosts that are many tenants behind one front door share one lane.
FAMILIES = (
    ("myworkdayjobs.com", 1.0),
    ("api.smartrecruiters.com", 0.4),
    ("boards-api.greenhouse.io", 0.4),
)


class FetchError(Exception):
    """The site could not be read (network, HTTP status, unexpected body)."""


class Blocked(FetchError):
    """The site refused an automated client (bot challenge or WAF page)."""


class RobotsDisallowed(FetchError):
    """robots.txt asks crawlers not to read this path."""


class NotFound(FetchError):
    """404/410: the board has moved or never existed."""


CHALLENGE_MARKERS = (
    "just a moment...", "cf-challenge", "challenge-platform", "attention required! | cloudflare",
    "px-captcha", "_incapsula_resource", "pardon our interruption", "datadome",
    "errors.edgesuite.net", "request unsuccessful. incapsula",
)


def family_of(host: str) -> tuple[str, float | None]:
    host = host.lower()
    for suffix, delay in FAMILIES:
        if host == suffix or host.endswith("." + suffix):
            return suffix, delay
    return host, None


def challenge_header(headers) -> bool:
    """Cloudflare and Amazon both name a bot check in a header, even when the page itself is empty."""
    return headers.get("cf-mitigated", "").lower() == "challenge" or headers.get("x-amzn-waf-action", "").lower() in ("challenge", "captcha")


def looks_challenged(status: int, headers, body: str) -> bool:
    if challenge_header(headers):
        return True
    if status in (401, 403, 405, 406, 429, 503):
        low = body[:20000].lower()
        return any(m in low for m in CHALLENGE_MARKERS)
    if status == 200 and len(body) < 20000:
        low = body.lower()
        return any(m in low for m in ("just a moment...", "px-captcha", "_incapsula_resource", "pardon our interruption"))
    return False


# ---------------------------------------------------------------- robots.txt

def parse_robots(text: str, agent: str = "pinpoint-jobsearch") -> tuple[list[tuple[str, bool]], list[str]]:
    """Return (rules for our agent, or '*' when not named; sitemap URLs)."""
    groups: dict[str, list[tuple[str, bool]]] = {}
    sitemaps: list[str] = []
    current: list[str] = []
    in_rules = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, val = (p.strip() for p in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if in_rules:
                current, in_rules = [], False
            current.append(val.lower())
            groups.setdefault(val.lower(), [])
        elif key in ("allow", "disallow"):
            in_rules = True
            if val:
                for a in current:
                    groups[a].append((val, key == "allow"))
        elif key == "sitemap" and val.startswith("http"):
            sitemaps.append(val)
    for name, rules in groups.items():
        if name != "*" and name and name in agent:
            return rules, sitemaps
    return groups.get("*", []), sitemaps


def robots_allows(rules: list[tuple[str, bool]], path: str) -> bool:
    """Longest matching rule wins; allow wins ties (RFC 9309)."""
    best_len, verdict = -1, True
    for pattern, allow in rules:
        rx = re.escape(pattern).replace(r"\*", ".*")
        if rx.endswith(r"\$"):
            rx = rx[:-2] + "$"
        if re.match(rx, path) and (len(pattern) > best_len or (len(pattern) == best_len and allow)):
            best_len, verdict = len(pattern), allow
    return verdict


class Client:
    def __init__(self, *, min_delay: float = 0.6, timeout: float = 30.0, respect_robots: bool = True,
                 transport: httpx.AsyncBaseTransport | None = None, check_dns: bool = True):
        self.min_delay = min_delay
        self.respect_robots = respect_robots
        self.check_dns = check_dns
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=15.0),
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
            follow_redirects=False, transport=transport,
            limits=httpx.Limits(max_connections=60, max_keepalive_connections=30),
        )
        self._lanes: dict[str, asyncio.Lock] = {}
        self._next_at: dict[str, float] = {}
        self._robots: dict[str, asyncio.Future] = {}
        self._dns_ok: dict[str, bool] = {}
        self.requests = 0
        self.answered = False  # has any site answered at all? If not, it's probably our own connection that is down

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- guards
    async def _assert_public(self, url: str) -> None:
        p = urlsplit(url)
        if p.scheme != "https" or not p.hostname or p.username or p.password or p.port not in (None, 443):
            raise FetchError(f"refusing non-https or unusual URL: {url[:120]}")
        host = p.hostname.lower()
        if not self.check_dns or self._dns_ok.get(host):
            return
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except socket.gaierror:
            raise NotFound(f"{host} does not resolve") from None
        for info in infos:
            if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
                raise FetchError(f"{host} resolves to a non-public address")
        self._dns_ok[host] = True

    async def robots(self, origin: str) -> tuple[list[tuple[str, bool]], list[str]]:
        fut = self._robots.get(origin)
        if fut is None:
            fut = self._robots[origin] = asyncio.get_running_loop().create_future()
            try:
                status, headers, body, _ = await self._send("GET", origin + "/robots.txt")
                # A bot challenge covers the whole site. Any other 4xx means "no rules" (RFC 9309): Oracle's
                # firewall, for one, answers 403 for robots.txt while serving the job search normally.
                if challenge_header(headers):
                    raise Blocked(f"{urlsplit(origin).hostname} answers automated clients with a bot check")
                ok = status == 200 and "<html" not in body[:500].lower()
                fut.set_result(parse_robots(body) if ok else ([], []))
            except Blocked as e:
                fut.set_exception(e)
                fut.exception()  # mark as retrieved
            except FetchError:
                fut.set_result(([], []))
            except BaseException:
                # cancelled (timeout or Stop): release anyone else waiting on this host, without cancelling them
                self._robots.pop(origin, None)
                if not fut.done():
                    fut.set_exception(FetchError("robots.txt check was interrupted"))
                    fut.exception()
                raise
        return await asyncio.shield(fut)

    # -- transport
    async def _exchange(self, method: str, url: str, body, headers, max_body: int):
        async with self._http.stream(method, url, content=body, headers=headers) as r:
            self.answered = True
            chunks, size = [], 0
            async for c in r.aiter_bytes():
                size += len(c)
                if size > max_body:
                    raise FetchError(f"response over {max_body // 1048576} MB from {url[:100]}")
                chunks.append(c)
            return r.status_code, r.headers, b"".join(chunks), r.charset_encoding or "utf-8"

    async def _send(self, method: str, url: str, *, body=None, headers=None, max_body: int = MAX_BODY):
        """One exchange, following safe redirects. Returns (status, headers, text, final_url)."""
        for _hop in range(MAX_REDIRECTS + 1):
            await self._assert_public(url)
            fam, fam_delay = family_of(urlsplit(url).hostname or "")
            lane = self._lanes.setdefault(fam, asyncio.Lock())
            async with lane:
                wait = self._next_at.get(fam, 0) - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                try:
                    self.requests += 1
                    status, hdrs, raw, enc = await asyncio.wait_for(self._exchange(method, url, body, headers, max_body), REQUEST_LIMIT)
                except asyncio.TimeoutError:
                    raise FetchError(f"no complete answer from {urlsplit(url).hostname} in {REQUEST_LIMIT} seconds") from None
                except httpx.HTTPError as e:
                    raise FetchError(f"{type(e).__name__} from {urlsplit(url).hostname}") from None
                finally:
                    gap = (fam_delay or self.min_delay) * random.uniform(0.9, 1.3)
                    self._next_at[fam] = time.monotonic() + gap
            if status in (301, 302, 303, 307, 308) and hdrs.get("location"):
                url = urljoin(url, hdrs["location"])
                if url.startswith("http://"):
                    url = "https://" + url[7:]
                url = re.sub(r"^(https://[^/?#:]+):443(?=[/?#]|$)", r"\1", url)  # some sites refuse their own name with the port on it
                if status == 303 or (status in (301, 302) and method == "POST"):
                    method, body = "GET", None
                continue
            if raw[:2] == b"\x1f\x8b":
                import zlib
                d = zlib.decompressobj(31)
                raw = d.decompress(raw, max_body)
            try:
                text = raw.decode(enc, "replace")
            except LookupError:
                text = raw.decode("utf-8", "replace")
            return status, hdrs, text, url
        raise FetchError(f"too many redirects from {url[:100]}")

    async def request(self, method: str, url: str, *, body=None, headers=None, max_body: int = MAX_BODY,
                      robots: bool = True) -> tuple[str, str]:
        """Fetch text. Returns (text, final_url); raises Blocked / NotFound / FetchError."""
        p = urlsplit(url)
        if robots and self.respect_robots:
            rules, _ = await self.robots(f"{p.scheme}://{p.netloc}")
            if not robots_allows(rules, (p.path or "/") + (f"?{p.query}" if p.query else "")):
                raise RobotsDisallowed(f"robots.txt on {p.hostname} disallows {p.path[:60]}")
        for attempt in range(3):
            status, hdrs, text, final = await self._send(method, url, body=body, headers=headers, max_body=max_body)
            if looks_challenged(status, hdrs, text):
                raise Blocked(f"{urlsplit(final).hostname} answers automated clients with a bot check")
            if status < 300:
                return text, final
            if status in (404, 410):
                raise NotFound(f"HTTP {status} from {urlsplit(final).hostname}")
            if status in (429, 500, 502, 503, 504) and attempt < 2:
                ra = hdrs.get("retry-after", "")
                await asyncio.sleep(min(float(ra), 45) if ra.isdigit() else 3 * (attempt + 1))
                continue
            if status in (401, 403):
                raise Blocked(f"HTTP {status} from {urlsplit(final).hostname}")
            raise FetchError(f"HTTP {status} from {urlsplit(final).hostname}")
        raise FetchError("unreachable")

    async def text(self, url: str, **kw) -> str:
        return (await self.request("GET", url, **kw))[0]

    async def json(self, url: str, payload=None, headers=None, **kw):
        h = {"Accept": "application/json", **(headers or {})}
        if payload is None:
            text, final = await self.request("GET", url, headers=h, **kw)
        else:
            h["Content-Type"] = "application/json"
            text, final = await self.request("POST", url, body=json.dumps(payload).encode(), headers=h, **kw)
        try:
            return json.loads(text)
        except ValueError:
            raise FetchError(f"{urlsplit(final).hostname} returned a page instead of data") from None
