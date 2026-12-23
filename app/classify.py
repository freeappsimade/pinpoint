"""Pure functions: which category a posting is in, where the office is, and how remote it is."""
from __future__ import annotations

import html
import json
import re
import unicodedata
from pathlib import Path

DEFAULTS = Path(__file__).resolve().parent.parent / "config" / "filters.default.json"


# ------------------------------------------------------------------ text

def clean(s) -> str:
    """Strip tags and entities, collapse whitespace."""
    if s is None:
        return ""
    s = html.unescape(str(s))
    if "<" in s:
        s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s)
        s = re.sub(r"(?i)<(br|/p|/li|/div|/h\d|/tr)\b[^>]*>", "\n", s)
        s = re.sub(r"<[^>]*>", " ", s)
        s = html.unescape(s)
    s = s.replace("​", "").replace("\xa0", " ")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r"\s*\n\s*", "\n", s).strip()


def one_line(s) -> str:
    return re.sub(r"\s+", " ", clean(s)).strip()


# ------------------------------------------------------------------ categories

def title_text(title: str) -> str:
    """A title as the phrases see it: one line, separators turned into spaces."""
    return re.sub(r"\s+", " ", re.sub(r"[,()\[\]|:;]+", " ", one_line(title))).strip()


def _phrase(p: str) -> str:
    """Regex source for one phrase: whole words, any mix of spaces, hyphens and slashes between them, * as a wildcard."""
    return r"[\s\-/]+".join(re.escape(w).replace(r"\*", r"\w*") for w in re.split(r"[\s\-]+", p.strip().lower()) if w.strip("*"))


def _phrase_rx(phrases) -> re.Pattern | None:
    parts = [x for x in map(_phrase, phrases) if x]
    return re.compile(r"(?<![\w])(?:" + "|".join(parts) + r")(?![\w])", re.I) if parts else None


_seen_text: dict[tuple, bool] = {}


def _two_different(rx: re.Pattern, text: str) -> bool:
    """Does the text hold two different phrases? One stray mention is noise. Remembered, because previews ask the same
    question of the same descriptions on every edit."""
    key = (rx.pattern, hash(text), len(text))
    if key not in _seen_text:
        first = None
        found = False
        for m in rx.finditer(text):
            w = m.group(0).lower()
            if first is None:
                first = w
            elif w != first:
                found = True
                break
        if len(_seen_text) > 200_000:
            _seen_text.clear()
        _seen_text[key] = found
    return _seen_text[key]


class Plan(list):
    """Search terms in order. `broad` is an optional wide word that is tried before them."""

    def __init__(self, terms=(), broad: str = ""):
        super().__init__(terms)
        self.broad = broad


class Rules:
    """A compiled, checked filter document (see filters.py for its shape)."""

    def __init__(self, doc: dict, rev: int = 0):
        self.doc, self.rev = doc, rev
        s = doc["search"]
        self.plan = Plan([t["term"] for t in s["terms"] if t["on"]], s["broad"]["term"] if s["broad"]["on"] else "")
        self.depth = int(s["depth"])
        self.cats = [c for c in doc["categories"] if c["on"]]
        self.labels = {c["id"]: c["label"] for c in self.cats}
        self.catch_all = {c["id"] for c in self.cats if c["catch_all"]}
        self.title = {c["id"]: _phrase_rx(c["title"]) for c in self.cats}
        self.weak = {c["id"]: _phrase_rx(c["needs_context"]) for c in self.cats}
        self.never = {c["id"]: _phrase_rx(c.get("not_title") or []) for c in self.cats}
        self.desc = {c["id"]: _phrase_rx(c["description"]) for c in self.cats}
        self.context = _phrase_rx(doc["context_words"])
        self.drop = _phrase_rx(doc["drop"])
        self.unless = _phrase_rx(doc["drop_unless"])

    @property
    def stamp(self) -> str:
        return f"{CLASSIFY_VERSION}.{self.rev}"

    def left_out(self, k: str, t: str) -> bool:
        """Is this title one the category leaves out? It can still be kept by another category."""
        return bool(self.never[k] and self.never[k].search(t))

    def title_hits(self, t: str) -> list[str]:
        """Categories whose phrases are in this title. Takes title_text() output."""
        if not t or self.drop and self.drop.search(t) and not (self.unless and self.unless.search(t)):
            return []
        hits = [k for k, rx in self.title.items() if rx and rx.search(t)]
        if self.context and self.context.search(t):
            hits += [k for k, rx in self.weak.items() if rx and k not in hits and rx.search(t)]
        return [k for k in hits if not self.left_out(k, t)]

    def finish(self, hits: list[str], description: str = "", t: str = "") -> list[str]:
        """Add categories the description supports, then let catch-alls give way to specific ones. t is title_text() output."""
        if not hits:
            return []
        if description:
            hits = hits + [k for k, rx in self.desc.items() if rx and k not in hits and not self.left_out(k, t) and _two_different(rx, description)]
        ordered = [k for k in self.title if k in hits]
        return [k for k in ordered if k not in self.catch_all] or ordered

    def categories(self, title: str, description: str = "") -> list[str]:
        t = title_text(title)
        return self.finish(self.title_hits(t), description, t)

    def explain(self, title: str) -> dict:
        """Why a title is kept or dropped, naming the phrases responsible."""
        t = title_text(title)
        found = lambda phrases: [p for p in phrases if (rx := _phrase_rx([p])) and rx.search(t)]  # noqa: E731
        out = {c["id"] for c in self.cats if self.left_out(c["id"], t)}
        strong = [{"category": c["id"], "phrase": p} for c in self.cats if c["id"] not in out for p in found(c["title"])]
        context = found(self.doc["context_words"])
        weak = [{"category": c["id"], "phrase": p} for c in self.cats if c["id"] not in out for p in found(c["needs_context"])]
        drop, unless = found(self.doc["drop"]), found(self.doc["drop_unless"])
        cats = self.categories(title)
        wanted = [c for c in self.cats if c["id"] in out and (found(c["title"]) or context and found(c["needs_context"]))]
        return {"kept": bool(cats), "categories": cats, "phrases": strong, "context_phrases": weak if context else [],
                "context": context, "needs_context": [] if context else weak, "dropped_by": [] if unless else drop, "rescued_by": unless if drop else [],
                "left_out": [{"category": c["id"], "phrase": p} for c in wanted for p in found(c["not_title"])]}


CLASSIFY_VERSION = 3  # raise when the location or work-mode logic below changes, so stored postings are re-read
_active: Rules | None = None


def rules() -> Rules:
    """The filters in force. Falls back to the shipped defaults when none have been loaded (tests, scripts)."""
    global _active
    if _active is None:
        _active = Rules(json.loads(DEFAULTS.read_text("utf-8")))
    return _active


def set_rules(r: Rules) -> None:
    global _active
    _active = r


# ------------------------------------------------------------------ locations

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
    "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
    "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "PR": "Puerto Rico",
}
STATE_BY_NAME = {v.lower(): k for k, v in US_STATES.items()}
US_NAMES = {"us", "usa", "u.s.", "u.s.a.", "united states", "united states of america", "u.s", "estados unidos"}
COUNTRIES = {
    "india": "India", "ind": "India", "canada": "Canada", "can": "Canada", "mexico": "Mexico", "méxico": "Mexico",
    "mex": "Mexico", "united kingdom": "United Kingdom", "uk": "United Kingdom", "gbr": "United Kingdom",
    "gb": "United Kingdom", "england": "United Kingdom", "scotland": "United Kingdom", "northern ireland": "United Kingdom",
    "ireland": "Ireland", "irl": "Ireland", "germany": "Germany", "deu": "Germany", "deutschland": "Germany",
    "france": "France", "fra": "France", "spain": "Spain", "esp": "Spain", "italy": "Italy", "ita": "Italy",
    "poland": "Poland", "pol": "Poland", "netherlands": "Netherlands", "nld": "Netherlands", "belgium": "Belgium",
    "bel": "Belgium", "switzerland": "Switzerland", "che": "Switzerland", "austria": "Austria", "sweden": "Sweden",
    "swe": "Sweden", "denmark": "Denmark", "dnk": "Denmark", "norway": "Norway", "finland": "Finland",
    "portugal": "Portugal", "prt": "Portugal", "romania": "Romania", "rou": "Romania", "hungary": "Hungary",
    "hun": "Hungary", "czechia": "Czechia", "czech republic": "Czechia", "cze": "Czechia", "slovakia": "Slovakia",
    "bulgaria": "Bulgaria", "greece": "Greece", "ukraine": "Ukraine", "israel": "Israel", "isr": "Israel",
    "china": "China", "chn": "China", "hong kong": "Hong Kong", "taiwan": "Taiwan", "twn": "Taiwan",
    "japan": "Japan", "jpn": "Japan", "south korea": "South Korea", "korea": "South Korea", "kor": "South Korea",
    "singapore": "Singapore", "sgp": "Singapore", "malaysia": "Malaysia", "mys": "Malaysia",
    "philippines": "Philippines", "phl": "Philippines", "thailand": "Thailand", "vietnam": "Vietnam",
    "indonesia": "Indonesia", "australia": "Australia", "aus": "Australia", "new zealand": "New Zealand",
    "nzl": "New Zealand", "brazil": "Brazil", "brasil": "Brazil", "bra": "Brazil", "argentina": "Argentina",
    "chile": "Chile", "colombia": "Colombia", "peru": "Peru", "costa rica": "Costa Rica", "cri": "Costa Rica",
    "south africa": "South Africa", "egypt": "Egypt", "nigeria": "Nigeria", "kenya": "Kenya", "morocco": "Morocco",
    "uae": "United Arab Emirates", "united arab emirates": "United Arab Emirates", "saudi arabia": "Saudi Arabia",
    "qatar": "Qatar", "turkey": "Turkey", "türkiye": "Turkey", "pakistan": "Pakistan", "luxembourg": "Luxembourg",
    "dominican republic": "Dominican Republic", "guatemala": "Guatemala", "el salvador": "El Salvador",
    "panama": "Panama", "sri lanka": "Sri Lanka", "bangladesh": "Bangladesh", "serbia": "Serbia",
    "ecuador": "Ecuador", "uruguay": "Uruguay", "cyprus": "Cyprus", "malta": "Malta", "iceland": "Iceland",
    "slovenia": "Slovenia", "honduras": "Honduras", "nicaragua": "Nicaragua", "jamaica": "Jamaica", "trinidad and tobago": "Trinidad and Tobago",
    "jordan": "Jordan", "kuwait": "Kuwait", "bahrain": "Bahrain", "oman": "Oman", "tunisia": "Tunisia", "ghana": "Ghana",
    "kazakhstan": "Kazakhstan", "armenia": "Armenia", "moldova": "Moldova", "north macedonia": "North Macedonia",
    "cambodia": "Cambodia", "nepal": "Nepal", "lithuania": "Lithuania", "latvia": "Latvia", "estonia": "Estonia", "croatia": "Croatia",
    "maldives": "Maldives", "slovak republic": "Slovakia", "viet nam": "Vietnam", "bgr": "Bulgaria", "svk": "Slovakia",
    "idn": "Indonesia", "sau": "Saudi Arabia", "zaf": "South Africa", "grc": "Greece", "aut": "Austria", "fin": "Finland",
    "nor": "Norway", "hkg": "Hong Kong", "vnm": "Vietnam", "tha": "Thailand",
}
ISO2 = {"IN": "India", "CA": "Canada", "GB": "United Kingdom", "UK": "United Kingdom", "DE": "Germany",
        "MX": "Mexico", "IE": "Ireland", "FR": "France", "ES": "Spain", "IT": "Italy", "PL": "Poland",
        "NL": "Netherlands", "BE": "Belgium", "CH": "Switzerland", "SG": "Singapore", "JP": "Japan",
        "CN": "China", "BR": "Brazil", "AU": "Australia", "IL": "Israel", "PH": "Philippines", "MY": "Malaysia",
        "RO": "Romania", "HU": "Hungary", "CZ": "Czechia", "CR": "Costa Rica", "PT": "Portugal", "SE": "Sweden",
        "DK": "Denmark", "KR": "South Korea", "TW": "Taiwan", "HK": "Hong Kong", "AR": "Argentina",
        "CO": "Colombia", "CL": "Chile", "AE": "United Arab Emirates", "ZA": "South Africa", "TH": "Thailand",
        "NZ": "New Zealand", "AT": "Austria", "NO": "Norway", "FI": "Finland", "GR": "Greece", "SK": "Slovakia", "BG": "Bulgaria",
        "SA": "Saudi Arabia", "VN": "Vietnam", "EG": "Egypt", "TR": "Turkey", "PE": "Peru", "UY": "Uruguay", "LU": "Luxembourg"}
WORLD_CITIES = {  # cities that sites list with no country
    "bangalore": "India", "bengaluru": "India", "hyderabad": "India", "pune": "India", "chennai": "India",
    "mumbai": "India", "gurgaon": "India", "gurugram": "India", "noida": "India", "london": "United Kingdom",
    "dublin": "Ireland", "toronto": "Canada", "vancouver": "Canada", "montreal": "Canada", "singapore": "Singapore",
    "krakow": "Poland", "warsaw": "Poland", "manila": "Philippines", "tel aviv": "Israel", "mexico city": "Mexico",
    "sydney": "Australia", "tokyo": "Japan", "bucharest": "Romania", "budapest": "Hungary", "paris": "France",
    "berlin": "Germany", "munich": "Germany", "madrid": "Spain", "amsterdam": "Netherlands",
    # India
    "delhi": "India", "new delhi": "India", "kolkata": "India", "ahmedabad": "India", "kochi": "India", "chandigarh": "India",
    "coimbatore": "India", "jaipur": "India", "indore": "India", "nagpur": "India", "trivandrum": "India", "thiruvananthapuram": "India",
    "mysore": "India", "mysuru": "India", "vadodara": "India", "visakhapatnam": "India", "bhubaneswar": "India", "lucknow": "India",
    "mohali": "India", "navi mumbai": "India", "thane": "India", "gandhinagar": "India",
    # Canada
    "calgary": "Canada", "ottawa": "Canada", "edmonton": "Canada", "mississauga": "Canada", "winnipeg": "Canada",
    "halifax": "Canada", "markham": "Canada", "brampton": "Canada", "quebec city": "Canada",
    # elsewhere
    "kuala lumpur": "Malaysia", "cebu": "Philippines", "taguig": "Philippines", "makati": "Philippines", "quezon city": "Philippines",
    "sao paulo": "Brazil", "rio de janeiro": "Brazil", "campinas": "Brazil", "bogota": "Colombia", "medellin": "Colombia",
    "buenos aires": "Argentina", "lima": "Peru", "guadalajara": "Mexico", "monterrey": "Mexico", "heredia": "Costa Rica",
    "shanghai": "China", "beijing": "China", "shenzhen": "China", "guangzhou": "China", "seoul": "South Korea", "taipei": "Taiwan",
    "bangkok": "Thailand", "ho chi minh city": "Vietnam", "hanoi": "Vietnam", "jakarta": "Indonesia",
    "canberra": "Australia", "brisbane": "Australia", "north sydney": "Australia", "auckland": "New Zealand",
    "cape town": "South Africa", "johannesburg": "South Africa", "dubai": "United Arab Emirates", "abu dhabi": "United Arab Emirates",
    "riyadh": "Saudi Arabia", "doha": "Qatar", "cairo": "Egypt", "lisbon": "Portugal", "prague": "Czechia", "brno": "Czechia",
    "bratislava": "Slovakia", "vienna": "Austria", "zurich": "Switzerland", "geneva": "Switzerland", "stockholm": "Sweden",
    "copenhagen": "Denmark", "oslo": "Norway", "helsinki": "Finland", "milan": "Italy", "milano": "Italy", "rome": "Italy",
    "barcelona": "Spain", "frankfurt": "Germany", "hamburg": "Germany", "stuttgart": "Germany", "edinburgh": "United Kingdom",
    "glasgow": "United Kingdom", "belfast": "United Kingdom", "farnborough": "United Kingdom", "cheltenham": "United Kingdom",
    "cork": "Ireland", "galway": "Ireland", "limerick": "Ireland", "kilkenny": "Ireland", "wroclaw": "Poland", "gdansk": "Poland",
    "cluj-napoca": "Romania", "iasi": "Romania", "sofia": "Bulgaria", "belgrade": "Serbia", "kyiv": "Ukraine",
    "petah tikva": "Israel", "haifa": "Israel", "herzliya": "Israel",
}
# states and provinces of other countries. Matched only after the city, so "Victoria, TX" and "Ontario, CA" stay American.
REGIONS = {
    "karnataka": "India", "maharashtra": "India", "telangana": "India", "tamil nadu": "India", "haryana": "India",
    "uttar pradesh": "India", "gujarat": "India", "kerala": "India", "west bengal": "India", "madhya pradesh": "India",
    "andhra pradesh": "India", "rajasthan": "India", "punjab": "India", "odisha": "India",
    "ontario": "Canada", "quebec": "Canada", "british columbia": "Canada", "alberta": "Canada", "manitoba": "Canada",
    "saskatchewan": "Canada", "nova scotia": "Canada", "new brunswick": "Canada", "newfoundland and labrador": "Canada",
    "new south wales": "Australia", "victoria": "Australia", "queensland": "Australia", "jabodetabek": "Indonesia",
}
REGION_CODES = {"AB": "Canada", "BC": "Canada", "MB": "Canada", "NB": "Canada", "NS": "Canada", "ON": "Canada", "QC": "Canada",
                "PE": "Canada", "NSW": "Australia", "VIC": "Australia", "QLD": "Australia"}
# American places that sites list without a state and that are not known by that name abroad
US_ONLY = {"quincy", "richmond", "arlington", "columbia", "springfield", "burlington", "concord", "warren", "englewood", "laurel",
           "hampton", "maplewood", "clifton", "columbus", "greenville", "fayetteville", "lexington", "jacksonville"}
US_CITIES = {  # large cities that sites list with no state
    "new york city": "New York, NY", "nyc": "New York, NY", "new york": "New York, NY", "chicago": "Chicago, IL",
    "san francisco": "San Francisco, CA", "los angeles": "Los Angeles, CA", "seattle": "Seattle, WA",
    "boston": "Boston, MA", "atlanta": "Atlanta, GA", "dallas": "Dallas, TX", "houston": "Houston, TX",
    "austin": "Austin, TX", "denver": "Denver, CO", "phoenix": "Phoenix, AZ", "minneapolis": "Minneapolis, MN",
    "philadelphia": "Philadelphia, PA", "san diego": "San Diego, CA", "san jose": "San Jose, CA",
    "plano": "Plano, TX", "mclean": "McLean, VA", "reston": "Reston, VA", "detroit": "Detroit, MI",
    "nashville": "Nashville, TN", "charlotte": "Charlotte, NC", "raleigh": "Raleigh, NC", "miami": "Miami, FL", "tampa": "Tampa, FL",
    "orlando": "Orlando, FL", "pittsburgh": "Pittsburgh, PA", "cleveland": "Cleveland, OH", "cincinnati": "Cincinnati, OH",
    "indianapolis": "Indianapolis, IN", "st. louis": "St. Louis, MO", "salt lake city": "Salt Lake City, UT", "las vegas": "Las Vegas, NV",
    "sacramento": "Sacramento, CA", "san antonio": "San Antonio, TX", "fort worth": "Fort Worth, TX", "milwaukee": "Milwaukee, WI",
    "baltimore": "Baltimore, MD", "omaha": "Omaha, NE", "scottsdale": "Scottsdale, AZ", "palo alto": "Palo Alto, CA",
    "mountain view": "Mountain View, CA", "sunnyvale": "Sunnyvale, CA", "santa clara": "Santa Clara, CA", "menlo park": "Menlo Park, CA",
    "bellevue": "Bellevue, WA", "redmond": "Redmond, WA", "boulder": "Boulder, CO", "irvine": "Irvine, CA", "brooklyn": "Brooklyn, NY",
    "huntsville": "Huntsville, AL", "chantilly": "Chantilly, VA", "annapolis junction": "Annapolis Junction, MD",
    "bethesda": "Bethesda, MD", "odenton": "Odenton, MD", "suitland": "Suitland, MD", "adelphi": "Adelphi, MD",
    "linthicum heights": "Linthicum Heights, MD", "linthicum": "Linthicum, MD", "gaithersburg": "Gaithersburg, MD",
    "fort george meade": "Fort Meade, MD", "fort meade": "Fort Meade, MD", "lanham": "Lanham, MD", "herndon": "Herndon, VA",
    "ashburn": "Ashburn, VA", "fairfax": "Fairfax, VA", "falls church": "Falls Church, VA", "quantico": "Quantico, VA",
    "fort belvoir": "Fort Belvoir, VA", "lawton": "Lawton, OK", "tucson": "Tucson, AZ", "el paso": "El Paso, TX",
    "eden prairie": "Eden Prairie, MN", "rock hill": "Rock Hill, SC", "delray beach": "Delray Beach, FL",
    "west palm beach": "West Palm Beach, FL", "palm beach gardens": "Palm Beach Gardens, FL", "thousand oaks": "Thousand Oaks, CA",
    "berkeley": "Berkeley, CA", "wichita": "Wichita, KS", "memphis": "Memphis, TN", "oklahoma city": "Oklahoma City, OK",
    "albuquerque": "Albuquerque, NM", "sleepy hollow": "Sleepy Hollow, NY", "pearl harbor": "Pearl Harbor, HI",
    "scott air force base": "Scott Air Force Base, IL", "hill air force base": "Hill Air Force Base, UT", "el segundo": "El Segundo, CA",
    "beavercreek": "Beavercreek, OH", "burbank": "Burbank, CA", "san juan": "San Juan, PR", "colorado springs": "Colorado Springs, CO",
    "mooresville": "Mooresville, NC", "dearborn": "Dearborn, MI", "kirkland": "Kirkland, WA", "rahway": "Rahway, NJ",
    "fort mill": "Fort Mill, SC", "washington dc": "Washington, DC",
}
_MODE_WORDS = re.compile(
    r"(?i)\b(fully\s+|100%\s+)?(remote|virtual|hybrid|on-?\s?site|in-?office|home[ -]?based|home office|telework|"
    r"telecommute|work(?:ing)? (?:from|at) home|wfh|flexible|teleworker|field[ -]based)(?:[- ]first)?(\s+(position|role|work|worker|employee|eligible|opportunity|location|office|in|within|from))*\b")
_COUNT_ONLY = re.compile(r"(?i)^\d+\s+locations?$|^multiple( locations| cities)?$|^various( locations)?$|^n/?a$|^(all|any) locations?$|^unavailable$")


def _key(t: str) -> str:
    """For looking a place up: lower case, accents off ("Bogotá", "Karnātaka")."""
    return unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower().strip()


_USA_FIRST = re.compile(r"^USA\s+([A-Z]{2})\s+(.+?)(?:\s+-\s+.*)?$")  # "USA VA McLean - Customer Proprietary (VAC393)"
_USA_SITE = re.compile(r"^\(USA\)\s*(.*?)\s*(?i:home\s+office)?\s*$")  # "(USA) ISD Office - DGTC AR BENTONVILLE Home Office"
_LAST_STATE = re.compile(r".*\b([A-Z]{2})\s+([^\d]+?)(?:\s+\d+)?\s*$")
_NO_COMMA_STATE = re.compile(r"^([A-Za-z][A-Za-z .'-]*?)\s+([A-Z]{2})$")  # "Durham NC"


def _us_forms(s: str) -> str:
    """Rewrite the American formats that the general parser can't split into 'City, ST, United States'."""
    tidy = lambda c: c.title() if c.isupper() else c  # noqa: E731
    m = _USA_FIRST.match(s)
    if m and m.group(1) in US_STATES:
        return f"{tidy(m.group(2).strip())}, {m.group(1)}, United States"
    m = _USA_SITE.match(s)
    if m:
        last = _LAST_STATE.match(m.group(1))
        if last and last.group(1) in US_STATES:
            return f"{tidy(last.group(2).strip())}, {last.group(1)}, United States"
        return "United States"
    if re.search(r"(?i)\bany\s+(us\s+)?state\b", s):
        return "United States"
    s = re.sub(r"(?i)\s*\b(engagement\s+)?hub\b", "", s).strip()  # "Stamford Engagement Hub CT"
    s = re.sub(r"\bD\.?\s?C\.?$", "DC", s)  # "Washington D C"
    m = _NO_COMMA_STATE.match(s)
    if m and m.group(2) in US_STATES:
        return f"{m.group(1)}, {m.group(2)}"
    return s


def parse_location(raw: str) -> dict | None:
    """'US-TX-Austin' / 'Austin, Texas, United States' -> {'label': 'Austin, TX', 'country': 'United States'}."""
    s = one_line(raw)
    if not s or _COUNT_ONLY.match(s):
        return None
    s = _us_forms(s)
    s = _MODE_WORDS.sub(" ", s)
    s = re.sub(r"\(\s*[-,/]*\s*\)|\[\s*\]", " ", s)
    s = re.sub(r"\b\d{5}(-\d{4})?\b", " ", s)
    s = re.sub(r"(?i)(\S)\s+(united states(?: of america)?|usa)$", r"\1, \2", s.strip())  # "Nashville, TN United States"
    s = re.sub(r"\s+", " ", s).strip(" ,-–—/|·:;()@")
    if not s:
        return None
    hyphened = re.match(r"(?i)^(us|usa|united states(?: of america)?|[A-Z]{2,3})\s*-\s*\S", s) or (
        s.split("-")[0].strip().lower() in STATE_BY_NAME and "," not in s)
    tokens = [t.strip(" ()") for t in re.split(r"\s*[,|>;]\s*|\s+[-–—/]\s+" + (r"|-" if hyphened else ""), s)]
    tokens = [t for t in tokens if t and not re.fullmatch(r"[\d\W_]+", t)]
    if not tokens:
        return None
    country, state, rest = None, None, []
    n = len(tokens)
    low = [t.lower() for t in tokens]
    for i, t in enumerate(tokens):
        lo = low[i]
        if lo in US_NAMES:
            country = "United States"
        elif lo in COUNTRIES and not (lo == "can" and n > 1 and i == 0):
            country = country or COUNTRIES[lo]
        else:
            rest.append(t)
    # two-letter codes: a leading code followed by two more parts is a country ("IN, KA, Bangalore")
    if country is None and n >= 3 and tokens[0] in ISO2 and len(tokens[1]) <= 3 and tokens[1] not in US_STATES:
        country = ISO2[tokens[0]]
        rest = tokens[2:] + [tokens[1]]
    elif country is None and n >= 2 and tokens[0] in ISO2 and tokens[0] not in US_STATES:
        country = ISO2[tokens[0]]
        rest = tokens[1:]
    elif country is None and n >= 2 and tokens[-1] in ISO2 and tokens[-1] not in US_STATES:
        country = ISO2[tokens[-1]]
        rest = tokens[:-1]
    elif country is None and n == 1 and tokens[0] in ISO2 and tokens[0] not in US_STATES:  # "SG", "AU"
        country, rest = ISO2[tokens[0]], []
    # A code that is both a country and a US state (IN, CA, CO...): the city decides. "Gurugram, IN" is India, "Fort Wayne, IN" Indiana.
    if country is None and n >= 2 and tokens[-1] in ISO2 and WORLD_CITIES.get(_key(tokens[0])) == ISO2[tokens[-1]]:
        country, rest = ISO2[tokens[-1]], [t for t in rest if t != tokens[-1]]
    # "Bengaluru, KA, IN": a region code that is no US state, then a country code
    elif country is None and n >= 3 and tokens[-1] in ISO2 and re.fullmatch(r"[A-Z]{2,3}", tokens[-2]) and tokens[-2] not in US_STATES:
        country, rest = ISO2[tokens[-1]], [t for t in rest if t not in (tokens[-1], tokens[-2])]
    if country is None:  # a state or province of another country, after the city ("London, ON", "Pune, Maharashtra")
        for t in tokens[1:]:
            hit = REGION_CODES.get(t) or REGIONS.get(_key(t))
            if hit:
                country, rest = hit, [r for r in rest if r != t]
                break
    if country is None and len(rest) >= 2 and _key(rest[-1]) in ("un", "uni", "unit", "unite", "united"):  # cut short: "Kennesaw, Geor, Un"
        cut = [k for k, v in US_STATES.items() if len(rest[-2]) >= 4 and v.lower().startswith(rest[-2].lower())]
        if len(cut) == 1:
            rest, country = rest[:-2] + [cut[0]], "United States"
    if country in (None, "United States") and len(rest) == 1 and rest[0].lower() == "new york" and n == 1:
        return {"label": "New York, NY", "country": "United States"}
    if country in (None, "United States"):
        for i, t in enumerate(list(rest)):
            code = t.upper() if len(t) == 2 and t.upper() in US_STATES else None
            name = STATE_BY_NAME.get(t.lower())
            if not (code or name):
                continue
            # "New York, New York" / "New York, NY": the first is the city
            if name and not state and len(rest) > 1 and i == 0 and t.lower() in ("new york", "washington"):
                others = [x for x in rest[1:] if STATE_BY_NAME.get(x.lower()) or x.upper() in US_STATES]
                if others:
                    continue
            state = code or name
            rest = rest[:i] + rest[i + 1:]
            country = "United States"
            break
    rest = [r for k, r in enumerate(rest) if r.lower() not in {x.lower() for x in rest[:k]}]
    city = rest[0] if rest else None
    key = _key(city or "")
    if country in (None, "United States") and not state and key in US_CITIES:
        return {"label": US_CITIES[key], "country": "United States"}
    if country is None and key in WORLD_CITIES:
        country = WORLD_CITIES[key]
    if country is None and key in US_ONLY:
        country = "United States"
    if country is None:  # "Las Rozas, Madrid": a known city further along
        country = next((WORLD_CITIES[_key(r)] for r in rest[1:] if _key(r) in WORLD_CITIES), None)
    if city and city.isupper() and len(city) > 3:
        city = city.title()
    if country == "United States":
        if city and state:
            label = f"{city}, {state}"
        elif state:
            label = US_STATES[state]
        else:
            label = city or "United States"
    elif country:
        label = f"{city}, {country}" if city and city.lower() != country.lower() else country
    else:
        label = ", ".join(rest[:3])
    return {"label": label[:90], "country": country}


def _split_places(raw: str) -> list[str]:
    parts = [p for p in re.split(r"(?i)\s*(?:;|·|\||\n| / | or | & |<br\s*/?>)\s*", raw) if p.strip()]
    out = []
    for p in parts:  # "Seattle, San Francisco, New York": a plain list of cities
        bits = [b.strip() for b in p.split(",") if b.strip() and not _MODE_WORDS.fullmatch(b.strip())]
        cities = [b for b in bits if b.lower() in US_CITIES or b.lower() in WORLD_CITIES]
        # "New York, New York" is one place, so a repeated name does not count as a list
        out += bits if len(bits) > 1 and len(cities) == len(bits) and len({b.lower() for b in bits}) == len(bits) else [p]
    return out


def parse_locations(raws) -> tuple[list[str], list[str]]:
    """Return (display labels, countries), de-duplicated and in order."""
    labels, countries = [], []
    parts = [part for raw in raws or [] for part in _split_places(str(raw))]
    found = [parse_location(part) for part in parts]
    abroad = {x["country"] for x in found if x and x["country"] not in (None, "United States")}
    for part, loc in zip(parts, found):
        code = one_line(part).strip().upper()
        if code in US_STATES and ISO2.get(code) in abroad:  # a bare "IL" listed with offices in Israel is Israel, not Illinois
            loc = {"label": ISO2[code], "country": ISO2[code]}
        if not loc:
            continue
        if loc["label"] and loc["label"] not in labels:
            labels.append(loc["label"])
        if loc["country"] and loc["country"] not in countries:
            countries.append(loc["country"])
    if len(labels) > 1 and "United States" in labels:
        labels.remove("United States")
    return labels[:25], countries


# ------------------------------------------------------------------ work mode

REMOTE, HYBRID, ONSITE, UNKNOWN = "remote", "hybrid", "onsite", "unknown"

_F_HYBRID = re.compile(r"(?i)\bhybrid\b|partial(ly)? remote|flex(ible)? hybrid")
_F_ONSITE = re.compile(r"(?i)\bon-?\s?site\b|\bin-?\s?(office|person)\b|not remote|non-?remote|no remote|\boffice[- ](based|worker)\b|\bat (the )?office\b")
_F_REMOTE = re.compile(r"(?i)\bremote\b|\bvirtual\b|tele-?commut|tele-?work|work(ing)? (from|at) home|\bwfh\b|home[- ]?based")
# words that make "remote"/"hybrid"/"virtual" in a TITLE about technology, not about where you sit
_TITLE_TECH = re.compile(r"(?i)\bremote (access|sensing|monitoring|support|desktop|sites?)\b|\bhybrid (cloud|infrastructure|it|platform|mesh|network)\b|\bvirtual(ization| machine| desktop| network| infrastructure)")


def mode_from_field(value) -> str | None:
    """Read a short structured value such as 'Hybrid', 'ORA_REMOTE', 'Office Worker (NOT Remote)'."""
    if value is True:
        return REMOTE
    if not isinstance(value, str) or not value.strip() or len(value) > 120:
        return None
    v = value.replace("_", " ")
    days = re.search(r"(?i)\b(\d)\+?\s*days?\s*(?:/|per|a)\s*week", v)  # Microsoft: "3 days / week in-office"
    if days and re.search(r"(?i)office|on-?\s?site", v):
        n = int(days.group(1))
        return REMOTE if n == 0 else ONSITE if n >= 5 else HYBRID
    if re.search(r"(?i)\bnot remote|non-?remote|no remote", v):
        return ONSITE
    if _F_HYBRID.search(v):
        return HYBRID
    if _F_REMOTE.search(v):
        return REMOTE
    if _F_ONSITE.search(v):
        return ONSITE
    return None


_MODE_KEY = re.compile(r"(?i)remote|work_?place|work_?type|work_?location_?(type|option)|work_?arrangement|work_?model|work_?mode|work_?site|work_?setting|on_?site|flexib|telecommut|virtual|home_?office")


def mode_from_record(rec: dict) -> tuple[str, str] | None:
    """Look through a job record's own fields for one that states the work mode."""
    for k, v in (rec or {}).items():
        if not _MODE_KEY.search(str(k)):
            continue
        if isinstance(v, (list, tuple)):
            v = ", ".join(str(x) for x in v if isinstance(x, str))
        if isinstance(v, str) and v.strip().lower() in ("true", "yes", "y"):
            v = True if re.search(r"(?i)remote|telecommut", k) else None
        if v is True and re.search(r"(?i)hybrid", k):
            return HYBRID, f"{k}: yes"
        m = mode_from_field(v)
        if m:
            return m, f"{k}: {v if isinstance(v, str) else 'yes'}"
    return None


_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "1": 1, "2": 2, "3": 3, "4": 4, "5": 5}
_N = r"(one|two|three|four|five|[1-5])"
_OFFICE = r"(?:in|at|from|to)\s+(?:(?:the|our|an?|your|assigned|local|nearest|designated)\s+){0,3}(?:[\w&.'-]+\s+){0,3}?(?:office|on-?site|campus|workplace|worksite|hub)s?"
_DAYS = [
    re.compile(rf"(?i)\b{_N}\s*(?:\(\d\)\s*)?(?:(?:-|to|–|or)\s*{_N}\s*)?(?:\+\s*)?(?:full\s+)?days?\s*(?:a|per|each|/|every)\s*(?:work\s*)?week\s+(?:\w+\s+){{0,3}}?(?:{_OFFICE}|on-?site|in-?\s?(?:office|person))"),
    re.compile(rf"(?i)(?:{_OFFICE}|on-?site|in-?\s?(?:office|person))\s+(?:\w+\s+){{0,5}}?{_N}\s*(?:\(\d\)\s*)?(?:(?:-|to|–|or)\s*{_N}\s*)?(?:\+\s*)?(?:full\s+)?days?\s*(?:a|per|each|/|every)\s*(?:work\s*)?week"),
    re.compile(rf"(?i)\b{_N}\s*(?:\(\d\)\s*)?(?:(?:-|to|–|or)\s*{_N}\s*)?days?\s+(?:on-?site|in-?\s?office|in-?\s?person|{_OFFICE})"),
]
_D_NOT_REMOTE = [
    r"\b(?:is|are|this is|it is)\s+not\s+(?:an?\s+)?(?:fully\s+)?(?:remote|eligible for (?:fully )?remote|a work[- ]from[- ]home)\b",
    r"\bnot (?:be )?(?:eligible|available|considered|open) (?:for|to) (?:fully |100% )?(?:remote|telework|virtual)\b",
    r"\bremote (?:work|option|arrangement|employment|candidate)s?\s+(?:is|are|will)\s+not\b",
    r"\b(?:no|non)[- ]remote\b(?! code)",
    r"\bcannot be (?:performed|done|worked) remotely\b",
    r"\b(?:does not|do not|unable to|cannot) (?:offer|support|allow|accommodate) (?:fully )?remote\b",
]
_D_REMOTE_OR_HYBRID = [r"\b(?:fully )?remote (?:or|/) hybrid\b", r"\bhybrid (?:or|/) (?:fully )?remote\b"]
_D_HYBRID = [
    r"\bhybrid[- ](?:work(?:ing|place|force)?|role|position|schedule|model|arrangement|opportunity|office|basis|setting|remote|flexib\w*|job|policy|eligible|work environment)\b",
    r"\b(?:role|position|job|opportunity|schedule|work (?:model|arrangement|type|style|location)|workplace type|this)\s*(?:is|will be|:|offers|–|-)\s*(?:an?\s+)?hybrid\b",
    r"\bhybrid\s*[:–(-]\s*(?:\d|in[- ]office|on-?site|this)",
    r"\bsplit (?:their |your )?time between (?:home|remote|working from home)\b",
]
_D_REMOTE = [
    r"\b(?:fully|100%|completely|permanently|primarily) remote\b",
    r"\b(?:role|position|job|opportunity|schedule|work (?:model|arrangement|type|style|location)|workplace type|this)\s*(?:is|can be|may be|will be|:)\s*(?:an?\s+)?(?:open to |eligible for |designated )?(?:fully |100% |us[- ])?(?:remote|virtual|work[- ]from[- ]home)\b(?! (?:access|site|code|desktop|monitor))",
    r"\bremote (?:role|position|job|opportunity|eligible|first|friendly|employee|worker)\b",
    r"\bremote work (?:is )?(?:available|eligible|permitted|allowed|option|arrangement|authorized)",
    r"\beligible for (?:full[- ]time |fully )?(?:remote|telework|telecommut\w*|virtual)\b",
    r"\bwork (?:remotely|from home|from anywhere)\s*(?:from|within|in|anywhere|full|100%|,|\.|with|opportunity|position)",
    r"\bremote\s*[-–,(]\s*(?:us|usa|u\.s\.|united states|nationwide|anywhere)\b",
    r"\blocation\s*:\s*(?:us\s*[-,]?\s*)?remote\b",
    r"\bremote (?:within|in|from|anywhere in|across) the (?:us|u\.s\.|united states|continental)\b",
]
_D_ONSITE = [
    r"\b(?:role|position|job|opportunity|work (?:model|arrangement|type|location)|workplace type|this)\s*(?:is|will be|:|requires)\s*(?:an?\s+)?(?:fully |100% |full[- ]time )?(?:on-?site|in-?office|in-?person)\b",
    r"\b(?:fully|100%) (?:on-?site|in-?office|in-?person)\b",
    r"\b(?:on-?site|in-?office) (?:role|position|job|presence (?:is )?required|work (?:is )?required)\b",
    r"\bmust (?:work|be) (?:on-?site|in[- ]office)\b",
]
_rx = lambda ps: [re.compile("(?i)" + p) for p in ps]  # noqa: E731
_D_NOT_REMOTE, _D_REMOTE_OR_HYBRID, _D_HYBRID, _D_REMOTE, _D_ONSITE = map(
    _rx, (_D_NOT_REMOTE, _D_REMOTE_OR_HYBRID, _D_HYBRID, _D_REMOTE, _D_ONSITE))


def _snip(text: str, m: re.Match, pad: int = 45) -> str:
    a, b = max(0, m.start() - pad), min(len(text), m.end() + pad)
    while a > 0 and not text[a - 1].isspace():
        a -= 1
    while b < len(text) and not text[b].isspace():
        b += 1
    return ("…" if a else "") + re.sub(r"\s+", " ", text[a:b]).strip() + ("…" if b < len(text) else "")


def mode_from_description(desc: str) -> tuple[str, str] | None:
    if not desc:
        return None

    def first(rxs):
        ms = [m for m in (r.search(desc) for r in rxs) if m]
        return min(ms, key=lambda m: m.start()) if ms else None

    m = first(_DAYS)
    if m:
        nums = [_NUM[g.lower()] for g in m.groups() if g and g.lower() in _NUM]
        return (ONSITE if nums and min(nums) >= 5 else HYBRID), _snip(desc, m)
    neg = first(_D_NOT_REMOTE)
    hyb = first(_D_HYBRID)
    if hyb:
        both = first(_D_REMOTE_OR_HYBRID)
        return (REMOTE if both and not neg else HYBRID), _snip(desc, both or hyb)
    both = first(_D_REMOTE_OR_HYBRID)
    if both and not neg:
        return REMOTE, _snip(desc, both)
    if neg:
        return ONSITE, _snip(desc, neg)
    rem, ons = first(_D_REMOTE), first(_D_ONSITE)
    if rem and (not ons or rem.start() <= ons.start()):
        return REMOTE, _snip(desc, rem)
    if ons:
        return ONSITE, _snip(desc, ons)
    return None


def work_mode(*, hint=None, locations=(), title: str = "", description: str = "") -> tuple[str, str]:
    """Return (mode, evidence). Never guesses: with no evidence the mode is 'unknown'.

    Order of trust: what the title/location says, the site's own field, then the description.
    A remote/on-site field is overridden when the description spells out office days, because
    sites often tag hybrid jobs 'Remote'.
    """
    t = _TITLE_TECH.sub(" ", one_line(title))
    loc = " ; ".join(one_line(x) for x in locations or [])
    for text, where in ((t, "Title"), (loc, "Location")):
        if not text:
            continue
        if re.search(r"(?i)\bnot remote|non-?remote|no remote", text):
            return ONSITE, f"{where}: {text[:140]}"
        if _F_HYBRID.search(text):
            return HYBRID, f"{where}: {text[:140]}"
        if _F_REMOTE.search(text):
            if where == "Location" and description:
                d = mode_from_description(description)
                if d and d[0] == HYBRID and _days_in(description):
                    return HYBRID, f"Description: {d[1]}"
            return REMOTE, f"{where}: {text[:140]}"
        if re.search(r"(?i)\bon-?site\b|\bin-?office\b", text):
            return ONSITE, f"{where}: {text[:140]}"
    d = mode_from_description(description)
    if hint and hint[0] in (REMOTE, HYBRID, ONSITE):
        if d and d[0] == HYBRID and hint[0] != HYBRID and _days_in(description):
            return HYBRID, f"Description: {d[1]}"
        return hint[0], f"Listed as {hint[1]}"[:200]
    if d:
        return d[0], f"Description: {d[1]}"
    return UNKNOWN, "The posting does not say"


def _days_in(desc: str) -> bool:
    return any(r.search(desc) for r in _DAYS)
