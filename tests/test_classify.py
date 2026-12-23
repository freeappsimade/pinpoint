import json
import pytest
from app.classify import (DEFAULTS, Rules, rules, parse_location, parse_locations, work_mode, mode_from_description,
                          mode_from_field, mode_from_record, clean)

@pytest.mark.parametrize("title,want", [
    ("Vulnerability Management Analyst", ["vuln"]),
    ("Sr. Manager, Threat & Vulnerability Management", ["vuln"]),
    ("Senior Penetration Tester", ["vuln"]),
    ("Application Security Engineer II", ["appsec"]),
    ("AppSec Lead", ["appsec"]),
    ("DevSecOps Engineer", ["appsec"]),
    ("Product Security Architect", ["prodsec"]), ("PSIRT Engineer", ["prodsec"]), ("Product Cybersecurity Engineer", ["prodsec"]),
    ("Embedded Security Engineer", ["prodsec"]), ("Product Security Officer", ["prodsec"]), ("Secure by Design Lead", ["appsec"]),
    ("Director, Governance, Risk, and Compliance", ["grc"]),
    ("GRC Analyst", ["grc"]),
    ("IT Risk & Controls Manager", ["grc"]),
    ("Cybersecurity Compliance Analyst", ["grc"]),
    ("Information Security Audit Lead", ["grc"]),
    ("Technology Risk Officer", ["grc"]),
    ("Application Security Vulnerability Management Engineer", ["vuln", "appsec"]),
    ("Cloud Security Engineer", ["other"]),
    ("SOC Analyst", ["other"]), ("Software Engineer - Security", ["other"]), ("Staff Engineer, National Security", []),
    ("Information Security Officer", ["other"]),
    ("Information Systems Security Officer (ISSO)", ["other"]),
    ("Cybersecurity Incident Response Analyst", ["ir"]), ("Senior Incident Response Consultant", ["ir"]), ("Principal Consultant, DFIR", ["ir"]),
    ("Digital Forensic Examiner", ["ir"]), ("Senior Cybersecurity Incident Handler", ["ir"]), ("Security Engineer, Detection & Response", ["ir"]),
    ("Incident & Problem Management Engineer", []), ("Forensic Toxicology Scientist", []),
    # threat hunting is mid-level only: other levels fall back to "other"
    ("Threat Hunter", ["hunt"]), ("Security Engineer II, Threat Hunter", ["hunt"]), ("Cyber Threat-Hunting Analyst", ["hunt"]),
    ("Senior Threat Hunter", ["other"]), ("Sr. Threat Hunter", ["other"]), ("Threat Hunting Engineer Lead", ["other"]), ("Manager, Threat Hunting", ["other"]),
    ("Junior Threat Hunter", ["other"]), ("Threat Hunting & Incident Response Analyst", ["ir", "hunt"]), ("Senior Threat Hunter, Incident Response", ["ir"]),
    ("Hunting Department Associate", []), ("Store Manager Huntington", []),
    # not security work
    ("Security Guard", []), ("Armed Security Officer", []), ("Compliance Officer", []),
    ("Credit Risk Analyst", []), ("Social Security Specialist", []), ("Securities Operations Analyst", []),
    ("Loss Prevention Security Officer", []), ("Vice President, Risk Management", []),
    ("Physical Security Specialist", []), ("Software Engineer", []), ("Environmental Compliance Manager", []),
    ("Clinical Audit Nurse", []), ("Security Officer - Nights", []), ("Security Officer", []), ("Hospital Security Officer II", []),
    ("Chief Information Security Officer", ["other"]), ("Cyber Security Officer", ["other"]), ("", []),
])
def test_categories(title, want):
    assert rules().categories(title) == want

def test_left_out_titles_stay_out_whatever_the_description_says():
    doc = json.loads(DEFAULTS.read_text("utf-8"))
    next(c for c in doc["categories"] if c["id"] == "hunt")["description"] = ["threat hunting", "hypothesis"]
    r, text = Rules(doc), "Hypothesis driven threat hunting."
    assert r.categories("Security Analyst", text) == ["hunt"] and r.categories("Senior Security Analyst", text) == ["other"]
    e = r.explain("Senior Threat Hunter")
    assert e["kept"] and e["categories"] == ["other"] and e["left_out"] == [{"category": "hunt", "phrase": "senior"}]
    assert {"category": "hunt", "phrase": "threat hunt*"} not in e["phrases"]
    assert r.explain("Senior Cloud Security Engineer")["left_out"] == []


def test_description_adds_category_only_with_two_signals():
    r = rules()
    assert r.categories("Security Engineer", "You will own SAST and DAST tooling.") == ["appsec"]
    assert r.categories("Security Engineer", "Familiarity with OWASP.") == ["other"]
    assert r.categories("Accountant", "SAST DAST OWASP") == []

@pytest.mark.parametrize("raw,label,country", [
    ("Austin, TX", "Austin, TX", "United States"),
    ("Austin, Texas, United States", "Austin, TX", "United States"),
    ("US-TX-Austin", "Austin, TX", "United States"),
    ("US, TX, Austin", "Austin, TX", "United States"),
    ("US, WA, Bellevue", "Bellevue, WA", "United States"),
    ("Texas-Austin", "Austin, TX", "United States"),
    ("United States-Texas-Austin", "Austin, TX", "United States"),
    ("New York, New York, United States", "New York, NY", "United States"),
    ("New York, NY", "New York, NY", "United States"),
    ("Washington, DC", "Washington, DC", "United States"),
    ("Washington, District of Columbia, USA", "Washington, DC", "United States"),
    ("Carmel, IN", "Carmel, IN", "United States"),
    ("IN, KA, Bangalore", "Bangalore, India", "India"),
    ("Bengaluru, Karnataka, India", "Bengaluru, India", "India"),
    ("Hyderabad, IND", "Hyderabad, India", "India"),
    ("Toronto, ON, Canada", "Toronto, Canada", "Canada"),
    ("CA, ON, Toronto", "Toronto, Canada", "Canada"),
    ("London, United Kingdom", "London, United Kingdom", "United Kingdom"),
    ("Chicago", "Chicago, IL", "United States"),
    ("Remote - United States", "United States", "United States"),
    ("Winston-Salem, NC", "Winston-Salem, NC", "United States"),
    ("St. Louis, MO 63101", "St. Louis, MO", "United States"),
    ("Hybrid - Charlotte, NC", "Charlotte, NC", "United States"),
    ("Illinois", "Illinois", "United States"),
    ("USA - TX - Plano", "Plano, TX", "United States"),
    ("CHARLOTTE, North Carolina", "Charlotte, NC", "United States"),
    ("Nashville, TN United States", "Nashville, TN", "United States"),
    ("CH-Zurich-Observe", "Zurich, Switzerland", "Switzerland"),
    ("New York City, US (Hybrid)", "New York, NY", "United States"),
    ("Philippines (Remote-First)", "Philippines", "Philippines"),
    ("US-VA-McLean", "McLean, VA", "United States"),
    # a code that is both a country and a US state: the city decides
    ("Gurugram, IN", "Gurugram, India", "India"),
    ("Bengaluru, KA, IN", "Bengaluru, India", "India"),
    ("Karnataka, Karnātaka, IN", "Karnataka, India", "India"),
    ("Hyderabad, TS, IN", "Hyderabad, India", "India"),
    ("Chennai, TN, IN", "Chennai, India", "India"),
    ("Toronto, CA", "Toronto, Canada", "Canada"),
    ("Mississauga, ON, CA", "Mississauga, Canada", "Canada"),
    ("Bogota, CO", "Bogota, Colombia", "Colombia"),
    ("Berlin, BE, DE", "Berlin, Germany", "Germany"),
    ("Tel Aviv, 05, IL", "Tel Aviv, Israel", "Israel"),
    ("London, ON", "London, Canada", "Canada"),
    ("Fort Wayne, IN", "Fort Wayne, IN", "United States"),
    ("Indianapolis, IN", "Indianapolis, IN", "United States"),
    ("Dublin, CA", "Dublin, CA", "United States"),
    ("Denver, CO", "Denver, CO", "United States"),
    ("Ontario, CA", "Ontario, CA", "United States"),
    ("Victoria, TX", "Victoria, TX", "United States"),
    ("London, KY", "London, KY", "United States"),
    # American formats that used to come out with no country
    ("USA VA McLean - Customer Proprietary (VAC393)", "McLean, VA", "United States"),
    ("USA DC Washington", "Washington, DC", "United States"),
    ("(USA) ISD Office - DGTC AR BENTONVILLE Home Office", "Bentonville, AR", "United States"),
    ("(USA) HERNDON, VA TECH FACILITY VA Herndon Home Office", "Herndon, VA", "United States"),
    ("(USA) TX DALLAS 11571 HOME OFFICE", "Dallas, TX", "United States"),
    ("remote (any state)", "United States", "United States"),
    ("Washington D C", "Washington, DC", "United States"),
    ("Durham NC", "Durham, NC", "United States"),
    ("Stamford Engagement Hub CT", "Stamford, CT", "United States"),
    ("The Woodlands, Texa, Un", "The Woodlands, TX", "United States"),
    ("Annapolis Junction", "Annapolis Junction, MD", "United States"),
    ("Quincy", "Quincy", "United States"),
    # and elsewhere
    ("SG", "Singapore", "Singapore"),
    ("BGR - SOFIA", "Sofia, Bulgaria", "Bulgaria"),
    ("Las Rozas, Madrid, 28232", "Las Rozas, Spain", "Spain"),
    ("Barueri, São Paulo, N/A", "Barueri, Brazil", "Brazil"),
    ("Canberra", "Canberra, Australia", "Australia"),
])
def test_location(raw, label, country):
    assert parse_location(raw) == {"label": label, "country": country}

def test_location_empty():
    for x in ("2 Locations", "Remote", "", None, "Multiple Locations", "Fully Remote"):
        assert parse_location(x) is None

def test_locations_split():
    assert parse_locations(["Seattle, San Francisco, New York"])[0] == ["Seattle, WA", "San Francisco, CA", "New York, NY"]
    assert parse_locations(["New York, New York"])[0] == ["New York, NY"]
    assert parse_locations(["San Francisco, CA or Remote - US"])[0] == ["San Francisco, CA"]
    assert parse_locations(["US-CO-Boulder | US-MA-Boston"])[0] == ["Boulder, CO", "Boston, MA"]

def test_bare_code_read_by_the_other_offices():
    assert parse_locations(["IL", "Herzliya, Tel Aviv District, IL"])[1] == ["Israel"]
    assert parse_locations(["IL", "Chicago, IL"])[1] == ["United States"]
    assert parse_locations(["CA"])[1] == ["United States"]

def test_locations_list():
    assert parse_locations(["Plano, TX; McLean, VA", "Plano, TX"]) == (["Plano, TX", "McLean, VA"], ["United States"])

@pytest.mark.parametrize("text,mode", [
    ("This is a hybrid role based in Charlotte.", "hybrid"),
    ("You will work 3 days per week in the office.", "hybrid"),
    ("Employees are expected in the office at least three days a week.", "hybrid"),
    ("Requires working on-site 2-3 days per week.", "hybrid"),
    ("in our Dallas office 4 days per week", "hybrid"),
    ("This position is on-site 5 days per week.", "onsite"),
    ("This role is fully remote within the United States.", "remote"),
    ("This position can be remote.", "remote"),
    ("Location: Remote", "remote"),
    ("This is not a remote position.", "onsite"),
    ("Remote work is not available for this role.", "onsite"),
    ("This position is not eligible for remote work.", "onsite"),
    ("Open to remote or hybrid.", "remote"),
    ("This is an onsite role.", "onsite"),
    # technology, not work location
    ("Secure hybrid cloud and on-prem environments and remote access VPNs.", None),
    ("Investigate remote code execution vulnerabilities.", None),
    ("Protect remote sites, remote users and hybrid environments.", None),
    ("Support a remote workforce of 5,000.", None),
    ("", None),
])
def test_description_mode(text, mode):
    got = mode_from_description(text)
    assert (got[0] if got else None) == mode, got

def test_fields():
    assert mode_from_field("Office Worker (NOT Remote)") == "onsite"
    assert mode_from_field("ORA_REMOTE") == "remote"
    assert mode_from_field("ORA_HYBRID") == "hybrid"
    assert mode_from_field("ORA_ON_SITE") == "onsite"
    assert mode_from_field("remote_local") == "remote"
    assert mode_from_field("Full time") is None
    assert mode_from_record({"title": "x", "remoteType": "Hybrid"})[0] == "hybrid"
    assert mode_from_record({"isRemote": "false", "city": "Remote, OR"}) is None
    assert mode_from_record({"isRemote": True})[0] == "remote"

def test_work_mode_precedence():
    assert work_mode(title="Hybrid Cloud Security Engineer")[0] == "unknown"
    assert work_mode(title="GRC Analyst (Remote)")[0] == "remote"
    assert work_mode(locations=["Remote, US"], description="")[0] == "remote"
    # tagged remote, but the text demands office days
    assert work_mode(hint=("remote", "remoteType: Remote"), description="3 days per week in the office")[0] == "hybrid"
    assert work_mode(hint=("onsite", "x: Onsite"), description="We offer remote position options")[0] == "onsite"
    assert work_mode()[0] == "unknown"

def test_clean():
    assert clean("<p>R&amp;D &lt;b&gt;x&lt;/b&gt;</p><script>alert(1)</script>").startswith("R&D")
    assert "alert" not in clean("<script>alert(1)</script>ok")
