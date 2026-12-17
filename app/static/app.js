"use strict";
const $ = (s) => document.querySelector(s);
const MODES = [["remote", "Remote"], ["hybrid", "Hybrid"], ["onsite", "On-site"], ["unknown", "Not stated"]];
const MODE = Object.fromEntries(MODES);
const PAGE = 60;
const DEFAULTS = { q: "", mode: [], cat: [], place: "", country: "", age: "", mark: "", fresh: false, sort: "new" };
const state = { jobs: [], cats: {}, last: null, companies: [], company: null, shown: PAGE, open: new Set(), details: new Map(), cfilter: "all", scan: { running: false } };
let f = { ...DEFAULTS, ...load("filters", {}) };
const VIEWS = ["jobs", "applied", "companies", "settings"];

function load(k, d) { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } }
function save(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* private window */ } }

/* All scraped text goes in through textContent, never as HTML. */
function el(tag, props = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === "on") for (const [e, fn] of Object.entries(v)) n.addEventListener(e, fn);
    else if (k === "class") n.className = v;
    else n.setAttribute(k, v === true ? "" : v);
  }
  n.append(...kids.filter((x) => x != null && x !== false));
  return n;
}
const link = (url, text, cls) => (/^https:\/\//i.test(url) ? el("a", { href: url, target: "_blank", rel: "noopener noreferrer", class: cls }, text) : el("span", {}, text));

async function api(path, body) {
  const r = await fetch(path, body === undefined ? {} : { method: "POST", headers: { "content-type": "application/json", "x-app": "pinpoint" }, body: JSON.stringify(body) });
  if (!r.ok) { let d = {}; try { d = await r.json(); } catch { /* not JSON */ } throw Object.assign(new Error(d.error || `Request failed (${r.status})`), { status: r.status, data: d }); }
  return path === "/api/export" ? r.blob() : r.json();
}
let toastTimer;
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => (t.hidden = true), 5000); }

/* Home at one end, office at the other, and a marker for where this job sits between them. */
function track(mode) {
  const NS = "http://www.w3.org/2000/svg", svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", "0 0 58 16"); svg.setAttribute("class", "track"); svg.setAttribute("aria-hidden", "true");
  const add = (t, a) => { const e = document.createElementNS(NS, t); for (const k in a) e.setAttribute(k, a[k]); svg.append(e); };
  add("path", { class: "ends", d: "M1.5 8.5 6 4l4.500 4.500M3 7.500V13h6V7.500M48.500 13V3h7v10zM51 6h2M51 9h2" });
  add("path", { class: "rail" + (mode === "unknown" ? " maybe" : ""), d: "M14 10h31" });
  if (mode !== "unknown") add("circle", { class: "dot", cx: { remote: 17, hybrid: 29.5, onsite: 42 }[mode], cy: 10, r: 4.5 });
  return svg;
}

const DAY = 864e5;
function ago(iso) {
  if (!iso) return "";
  const d = Math.floor((Date.now() - new Date(iso.length > 10 ? iso : iso + "T12:00:00")) / DAY);
  if (d < 1) return "Today"; if (d === 1) return "Yesterday"; if (d < 31) return `${d} days ago`;
  return new Date(iso.length > 10 ? iso : iso + "T12:00:00").toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}
const day = (iso) => new Date(iso.length > 10 ? iso : iso + "T12:00:00").toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
const daysOld = (iso) => Math.floor((Date.now() - new Date(iso.length > 10 ? iso : iso + "T12:00:00")) / DAY);
const postedText = (j) => (!j.posted ? "No date given" : j.posted_over ? `Over ${daysOld(j.posted)} days ago` : ago(j.posted));
const isNew = (j) => state.newFrom != null && j.first_scan >= state.newFrom;
const plural = (n, one, many = one + "s") => `${n.toLocaleString()} ${n === 1 ? one : many}`;

/* ---------- filtering ---------- */
const usOnly = () => (state.general?.region || "us") === "us";
function passes(j, skip) {
  if (state.company != null && j.company_id !== state.company) return false;  // opened from a company's name on the Companies tab
  const out = { "": ["hidden"], open: ["hidden", "applied"] }[f.mark];  // "Everything except..." choices; the others show one kind of mark
  if (out ? out.includes(j.mark) : j.mark !== f.mark) return false;
  // USA only (Search settings): drop jobs known to be elsewhere, keep the ones that don't say where they are
  if (usOnly() && j.countries.length && !j.countries.includes("United States")) return false;
  if (skip !== "mode" && f.mode.length && !f.mode.includes(j.mode)) return false;
  if (skip !== "cat" && f.cat.length && !j.categories.some((c) => f.cat.includes(c))) return false;
  if (skip !== "country" && !usOnly() && f.country && j.countries.length && !j.countries.includes(f.country)) return false;
  if (f.place && !j.locations.some((l) => l.toLowerCase().includes(f.place.trim().toLowerCase()))) return false;
  if (f.fresh && !isNew(j)) return false;
  if (f.age) { const d = j.posted || j.first_seen; if (j.posted_over && daysOld(d) >= Number(f.age)) return false; if (Date.now() - new Date(d) > (Number(f.age) + 1) * DAY) return false; }
  if (f.q) { const hay = `${j.title} ${j.company} ${j.employer || ""} ${j.locations.join(" ")}`.toLowerCase(); if (!f.q.toLowerCase().split(/\s+/).filter(Boolean).every((w) => hay.includes(w) || state.hits?.has(j.id))) return false; }
  return true;
}
function results() {
  const r = state.jobs.filter((j) => passes(j)), date = (j) => j.posted || "", found = (a, b) => b.first_seen.slice(0, 10).localeCompare(a.first_seen.slice(0, 10));
  const co = (a, b) => a.company.localeCompare(b.company);
  const by = { new: (a, b) => date(b).localeCompare(date(a)) || found(a, b) || co(a, b), old: (a, b) => !a.posted - !b.posted || date(a).localeCompare(date(b)) || found(b, a) || co(a, b), found: (a, b) => found(a, b) || date(b).localeCompare(date(a)) || co(a, b), company: (a, b) => a.company.localeCompare(b.company) || a.title.localeCompare(b.title) };
  return r.sort(by[f.sort] || by.new);
}

/* ---------- jobs view ---------- */
const catText = (j) => j.categories.map((c) => state.cats[c] || c).join("; ");
function placeText(j) {
  if (j.mode === "remote") return j.locations.length ? `Based in ${j.locations[0]}${j.locations.length > 1 ? ` or ${j.locations.length - 1} more` : ""}` : "No office listed";
  if (!j.locations.length) return "Office not listed";
  return j.locations.length > 2 ? `${j.locations.slice(0, 2).join("; ")} and ${j.locations.length - 2} more` : j.locations.join("; ");
}
function row(j) {
  const open = state.open.has(j.id);
  const setMark = (m) => async () => {
    const next = j.mark === m ? "" : m, was = j.mark; j.mark = next; drawJobs();
    try { j.applied_on = (await api(`/api/jobs/${j.id}/mark`, { mark: next })).applied_on; drawJobs(); } catch (e) { j.mark = was; drawJobs(); toast(e.message); }
  };
  const markBtn = (m, label) => el("button", { type: "button", "aria-pressed": String(j.mark === m), on: { click: setMark(m) } }, label);
  const li = el("li", { class: "job" + (open ? " open" : ""), "data-id": j.id },
    el("div", { class: "line" },
      el("div", {},
        el("button", { type: "button", class: "title", "aria-expanded": String(open), on: { click: () => toggle(j) } }, j.title),
        el("p", { class: "who" }, el("b", {}, j.employer || j.company), j.employer ? `, part of ${j.company}` : "", `, ${catText(j)}`, j.active ? null : ", no longer listed")),
      el("div", { class: "where" }, el("span", { class: `mode ${j.mode}` }, track(j.mode), MODE[j.mode]), el("span", {}, placeText(j))),
      el("div", { class: "when" }, el("span", { class: "lbl" }, "Posted: "), el("span", {}, postedText(j)),
        el("small", {}, j.posted ? (!j.posted_over && daysOld(j.posted) < 31 ? day(j.posted) : "") : `First found ${ago(j.first_seen).toLowerCase()}`), isNew(j) ? el("span", { class: "new" }, "New since last scan") : null),
      el("div", { class: "acts" }, j.mark === "hidden" ? null : markBtn(j.mark === "applied" ? "applied" : "saved", j.mark === "applied" ? "Applied" : j.mark === "saved" ? "Saved" : "Save"), markBtn("hidden", j.mark === "hidden" ? "Unhide" : "Hide"))));
  if (open) li.append(detail(j, markBtn));
  return li;
}
function detail(j, markBtn) {
  const d = state.details.get(j.id), dl = el("dl");
  const add = (k, v) => v && dl.append(el("dt", {}, k), el("dd", {}, v));
  add("Work mode", `${MODE[j.mode]}. ${j.why}`);
  add(j.locations.length > 1 ? "Offices" : "Office", j.locations.join("; "));
  add("Pay", j.salary);
  add("Date posted", j.posted_over ? `${postedText(j)}. The company's site doesn't give the exact date` : j.posted ? `${day(j.posted)}, as given by the company` : "The company's site doesn't give one");
  add("First found", `${day(j.first_seen)}, by this app`);
  add("Last seen", `${ago(j.last_seen)} on ${j.employer || j.company}'s career site (${j.platform})`);
  return el("div", { class: "more" }, dl,
    el("div", { class: "do-row" }, link(j.url, `Open posting at ${j.employer || j.company}`, "go"), markBtn("applied", j.mark === "applied" ? "Marked as applied" : "Mark as applied")),
    d === undefined ? el("p", {}, "Loading description…") : el("div", { class: "desc", tabindex: "0" }, d || "The description wasn't read in the last scan. Open the posting to see it."),
    el("div", { class: "do-row" }, el("button", { type: "button", "aria-label": `Collapse ${j.title}`, on: { click: () => collapse(j) } }, "Collapse")));  // so a long description needn't be scrolled back up
}
async function toggle(j) {
  if (state.open.has(j.id)) state.open.delete(j.id);
  else {
    state.open.add(j.id);
    if (!state.details.has(j.id)) api(`/api/jobs/${j.id}`).then((d) => state.details.set(j.id, d.description), (e) => state.details.set(j.id, e.message)).then(() => swap(j));
  }
  swap(j);
}
function collapse(j) {  // fold the job up and bring its title back into view if the description had pushed it off screen
  toggle(j);
  const t = document.querySelector(`.job[data-id="${j.id}"]`);
  if (t && t.getBoundingClientRect().top < 0) t.scrollIntoView({ block: "start" });
}
function swap(j) { const old = document.querySelector(`.job[data-id="${j.id}"]`); if (!old) return; const n = row(j); old.replaceWith(n); n.querySelector(".title").focus({ preventScroll: true }); }

function drawJobs() {
  const r = results(), companies = new Set(r.map((j) => j.company_id)).size;
  const applied = state.jobs.filter((j) => j.mark === "applied").length; $("#applied-n").textContent = applied ? String(applied) : "";
  const co = state.company != null && state.companies.find((c) => c.id === state.company);
  if (!state.jobs.length) $("#count").replaceChildren();
  else if (state.company == null) $("#count").replaceChildren(`${plural(r.length, "job")} at ${plural(companies, "company", "companies")}`);
  else $("#count").replaceChildren(`${plural(r.length, "job")} at ${co ? co.name : "this company"}`,
    el("button", { type: "button", class: "clear-co", title: "Show every company", "aria-label": `Stop showing only ${co ? co.name : "one company"}`, on: { click: () => go("#jobs") } }, "×"));
  $("#heads").hidden = !r.length; $("#age-note").hidden = !f.age;
  drawSorter();
  $("#list").replaceChildren(...r.slice(0, state.shown).map(row));
  const left = r.length - state.shown; $("#more").hidden = left <= 0; $("#more").textContent = `Show ${Math.min(left, PAGE)} more`;
  $("#export").disabled = !r.length; $("#export").hidden = !state.jobs.length; document.querySelector(".bar .inline").hidden = !state.jobs.length;
  for (const [id, key, names] of [["#f-mode", "mode", MODES], ["#f-cat", "cat", Object.entries(state.cats)]]) {
    const pool = state.jobs.filter((j) => passes(j, key));
    for (const [k] of names) { const n = document.querySelector(`${id} [data-k="${k}"] .num`); if (n) n.textContent = pool.filter((j) => (key === "mode" ? j.mode === k : j.categories.includes(k))).length.toLocaleString(); }
  }
  const e = $("#empty"); e.hidden = r.length > 0;
  if (!r.length) {
    if (state.company != null && !state.jobs.some((j) => j.company_id === state.company))
      e.replaceChildren(el("h2", {}, "No jobs from this company"), el("p", {}, "The last scan found none that match your search terms."), el("button", { type: "button", on: { click: () => go("#jobs") } }, "Show every company"));
    else if (state.jobs.length) e.replaceChildren(el("h2", {}, "No jobs match these filters"), el("p", {}, f.mode.length === 1 && f.mode[0] === "remote" ? "Many postings don't say whether they are remote. Tick “Not stated” to see those too." : "Widen the country, date or type of work, or reset the filters."), el("button", { type: "button", on: { click: reset } }, "Reset filters"));
    else if (state.scan.running) e.replaceChildren(el("h2", {}, "Scanning"), el("p", {}, "Jobs appear here as each company is read. You can keep this tab open or come back later."));
    else e.replaceChildren(el("h2", {}, "Welcome to pinpoint"),
      el("p", {}, `pinpoint searches the career sites of ${state.companies.length.toLocaleString()} companies for the jobs you choose: America's 500 largest, ${groupSize(TECH)} tech and security companies, and any you add. Everything it finds stays on this computer.`),
      el("ol", { class: "welcome" },
        el("li", {}, el("b", {}, "Check what it looks for. "), `It comes set up for security jobs${Object.keys(state.cats).length ? ` (${Object.values(state.cats).join(", ").toLowerCase()})` : ""}. To look for other work, change the search terms on `, el("a", { href: "#settings" }, "Search settings"), "."),
        el("li", {}, el("b", {}, "Add companies you care about (optional). "), "Paste a list on ", el("a", { href: "#settings/companies" }, "Search settings"), ". A spreadsheet or an AI chat can make one for you."),
        el("li", {}, el("b", {}, "Run a first scan. "), `The ${groupSize(TECH)} tech and security companies make a quick start. A first scan of all of them can take over an hour, because every matching posting is opened once. You can use the app while it runs.`)),
      el("div", { class: "do-row" },
        el("button", { type: "button", class: "primary", on: { click: () => startScan("group", TECH) } }, "Scan tech & security first"), el("button", { type: "button", on: { click: () => startScan("all") } }, `Scan all ${state.companies.length.toLocaleString()}`)));
  }
  drawGap();
}
/* The arrows beside "Date posted": the lit one shows the direction, and a click flips it. */
function drawSorter() {
  const b = $("#sort-date"), dir = f.sort === "old" ? "up" : f.sort === "new" ? "down" : "";
  b.dataset.dir = dir;
  b.setAttribute("aria-label", dir === "up" ? "Date posted, oldest first. Sort newest first" : dir === "down" ? "Date posted, newest first. Sort oldest first" : "Sort by date posted, newest first");
}
/* ---------- applied view ---------- */
const today = () => new Date().toLocaleDateString("en-CA");  // YYYY-MM-DD in local time
function drawApplied() {
  const list = state.jobs.filter((j) => j.mark === "applied").sort((a, b) => (b.applied_on || "").localeCompare(a.applied_on || "") || a.company.localeCompare(b.company));
  $("#a-count").textContent = list.length ? plural(list.length, "application") : "";
  $("#a-empty").hidden = list.length > 0; $("#a-table").hidden = !list.length;
  $("#a-body").replaceChildren(...list.map((j) => {
    const when = el("input", { type: "date", max: today(), "aria-label": `Date you applied for ${j.title}` }); when.value = j.applied_on || "";
    when.addEventListener("change", () => setApp(j, { applied_on: when.value || null }));
    return el("tr", {}, el("td", {}, link(j.url, j.title, "jt"), el("div", { class: "sub" }, `${j.employer ? `${j.employer}, part of ${j.company}` : j.company}${j.active ? "" : ", no longer listed"}`)),
      el("td", {}, when), el("td", {}, yesNo(j, "contacted", "Contacted by company")), el("td", {}, yesNo(j, "interview", "Interview")));
  }));
}
/* Two square buttons; the one that holds is highlighted. */
function yesNo(j, key, label) {
  const group = el("div", { class: "yn", role: "group", "aria-label": `${label}, ${j.title}` });
  const b = (v, text) => el("button", { type: "button", class: v ? "yes" : "no", "aria-pressed": String(j[key] === v), on: { click: () => {
    if (j[key] === v) return;
    for (const x of group.children) x.setAttribute("aria-pressed", String(x === group.children[v ? 0 : 1]));
    setApp(j, { [key]: v });
  } } }, text);
  group.append(b(true, "Yes"), b(false, "No"));
  return group;
}
$("#a-backup").addEventListener("click", async () => {
  try {
    const b = await api("/api/marks/backup"), url = URL.createObjectURL(new Blob([JSON.stringify(b, null, 1) + "\n"], { type: "application/json" }));
    el("a", { href: url, download: `pinpoint-backup-${today()}.json` }).click(); setTimeout(() => URL.revokeObjectURL(url), 5000);
    toast(`Backup downloaded: ${plural(b.jobs.length, "marked job")}.`);
  } catch (e) { toast(e.message); }
});
$("#a-restore").addEventListener("click", () => $("#a-file").click());
$("#a-file").addEventListener("change", async () => {
  const x = $("#a-file").files[0]; $("#a-file").value = ""; if (!x) return;
  try {
    if (x.size > 5e5) throw new Error("That file is too large to be a backup from this tab.");
    let raw; try { raw = JSON.parse(await x.text()); } catch { throw new Error("That file isn't a backup from this tab."); }
    const r = await api("/api/marks/restore", raw); await refresh(); drawApplied();
    toast(`Restored: ${plural(r.updated + r.added, "job")}${r.added ? `, ${r.added} of them added back from the backup` : ""}${r.skipped ? `. ${r.skipped} couldn't be read` : ""}.`);
  } catch (e) { toast(`Not restored. ${e.message}`); }
});
async function setApp(j, change) {
  const was = Object.fromEntries(Object.keys(change).map((k) => [k, j[k]])); Object.assign(j, change);
  try { await api(`/api/jobs/${j.id}/application`, change); } catch (e) { Object.assign(j, was); drawApplied(); toast(`Not saved. ${e.message}`); }
}

const OFF = new Set(["blocked", "robots", "failed", "manual"]);
function drawGap() {
  const n = state.companies.filter((c) => OFF.has(c.status) && !c.skip).length, g = $("#gap");
  g.hidden = !n || state.scan.running || state.company != null; if (g.hidden) return;  // not while one company is shown
  g.replaceChildren(`${plural(n, "company isn't", "companies aren't")} included here because their career site couldn't be read. `, el("a", { href: "#companies/off" }, "Check them by hand"));
}

/* ---------- filters ---------- */
function buildFilters() {
  const mk = (box, key, items) => {
    const fs = $(box); fs.querySelectorAll(".check").forEach((x) => x.remove());
    for (const [k, label] of items) {
      const i = el("input", { type: "checkbox" }); i.checked = f[key].includes(k);
      i.addEventListener("change", () => { f[key] = i.checked ? [...f[key], k] : f[key].filter((x) => x !== k); changed(); });
      fs.append(el("label", { class: "check", "data-k": k }, i, key === "mode" ? el("span", { class: `mode ${k}` }, track(k), label) : el("span", {}, label), el("span", { class: "num" }, "0")));
    }
  };
  mk("#f-mode", "mode", MODES); mk("#f-cat", "cat", Object.entries(state.cats));
  const form = $("#f"), tally = {};
  for (const j of state.jobs) for (const c of j.countries) tally[c] = (tally[c] || 0) + 1;
  const names = [...new Set(["United States", ...Object.keys(tally).sort((a, b) => tally[b] - tally[a])])];
  if (f.country && !names.includes(f.country)) names.push(f.country);
  form.country.replaceChildren(el("option", { value: "" }, "Any country"), ...names.map((n) => el("option", { value: n }, n)));
  for (const k of ["q", "place", "country", "age", "mark"]) form[k].value = f[k];
  form.country.closest("label").hidden = usOnly(); $("#region-note").hidden = !usOnly();
  if (state.newFrom == null) f.fresh = false; form.fresh.checked = f.fresh; form.fresh.closest("label").hidden = state.newFrom == null; if (!["new", "old", "found", "company"].includes(f.sort)) f.sort = "new"; $("#sort").value = f.sort;
}
let searchSeq = 0;
async function textSearch() {
  const seq = ++searchSeq;
  state.hits = null;
  if (f.q.trim().length >= 3) { try { const r = await api(`/api/search?q=${encodeURIComponent(f.q.trim())}`); if (seq === searchSeq) state.hits = new Set(r.ids); } catch { /* title search still works */ } }
  if (seq === searchSeq) drawJobs();
}
function changed() { save("filters", f); state.shown = PAGE; drawJobs(); }
/* Categories can be added, renamed and removed in Search settings. Keep this page's ticks in step with them. */
function syncCats(list) {
  state.cats = Object.fromEntries(list.map((c) => [c.id, c.label])); state.shownCats = list.filter((c) => c.shown).map((c) => c.id);
  const known = load("cats", load("filters", null) ? ["vuln", "appsec", "grc", "other"] : []), ids = list.map((c) => c.id);
  f.cat = [...f.cat.filter((c) => ids.includes(c)), ...state.shownCats.filter((c) => !known.includes(c) && !f.cat.includes(c))];
  if (JSON.stringify(known) !== JSON.stringify(ids)) { save("cats", ids); save("filters", f); }
}
function reset() { f = { ...DEFAULTS, cat: [...state.shownCats], sort: f.sort }; state.hits = null; buildFilters(); changed(); }

/* ---------- companies view ---------- */
const STATUS = { ok: ["Read", "ok"], partial: ["Partly read", "partial"], blocked: ["Refused", "off"], robots: ["Asks not to be crawled", "off"], failed: ["Couldn't be read", "off"], manual: ["No readable search", "off"], never: ["Not scanned yet", "never"] };
const GROUPS = [["all", "All", () => true], ["read", "Read", (c) => c.status === "ok" || c.status === "partial"], ["off", "Check by hand", (c) => OFF.has(c.status) && !c.skip], ["never", "Not scanned", (c) => c.status === "never" && !c.skip], ["left", "Left out", (c) => c.skip]];
function drawCompanies() {
  $("#c-filter").replaceChildren(...GROUPS.map(([k, label, fn]) => el("button", { type: "button", "aria-pressed": String(state.cfilter === k), on: { click: () => { state.cfilter = k; history.replaceState(null, "", k === "all" ? "#companies" : `#companies/${k}`); drawCompanies(); } } }, label + " ", el("span", { class: "num" }, String(state.companies.filter(fn).length)))));
  const note = $("#c-note"); note.hidden = state.cfilter !== "off";
  note.textContent = "These sites turned the scanner away or have no search it can read. Each link opens the company's own job search in your browser with the term filled in. If a link goes nowhere, paste the right page with “Set page”.";
  const fn = GROUPS.find((g) => g[0] === state.cfilter)[2], q = $("#c-q").value.trim().toLowerCase();
  const gs = groups(), gsel = $("#c-group"), gwas = gsel.value;
  gsel.replaceChildren(el("option", { value: "" }, "All groups"), ...gs.map((g) => el("option", { value: g }, `${g} (${groupSize(g)})`)));
  gsel.value = gs.includes(gwas) ? gwas : "";
  const list = state.companies.filter((c) => fn(c) && c.name.toLowerCase().includes(q) && (!gsel.value || c.group === gsel.value));
  const ins = list.filter((c) => !c.skip), outs = list.filter((c) => c.skip), what = q || state.cfilter !== "all" ? "shown" : "";
  $("#c-bulk").replaceChildren(
    el("button", { type: "button", disabled: !outs.length, on: { click: () => leaveOut(outs, false) } }, `Include ${what ? `all ${what}` : "all"}${outs.length ? ` (${outs.length})` : ""}`),
    el("button", { type: "button", disabled: !ins.length, on: { click: () => leaveOut(ins, true) } }, `Leave out ${what ? `all ${what}` : "all"}${ins.length ? ` (${ins.length})` : ""}`));
  $("#c-body").replaceChildren(...list.map((c) => {
    const [label, cls] = STATUS[c.status] || STATUS.never;
    const box = el("input", { type: "checkbox", "aria-label": `Include ${c.name} in scans` }); box.checked = !c.skip;
    box.addEventListener("change", () => leaveOut([c], !box.checked));
    return el("tr", { class: c.skip ? "skipped" : null }, el("td", { class: "pick" }, box), el("td", {}, el("a", { class: "co-name", href: `#jobs/company/${c.id}`, title: `Show only ${c.name} jobs` }, el("b", {}, c.name)), el("div", { class: "sub" }, c.user_url || c.platform)), el("td", { class: "grp" }, c.group),
      el("td", {}, el("span", { class: `st ${cls}` }, label), c.checked_at ? `, ${ago(c.checked_at).toLowerCase()}` : null, c.message ? el("div", { class: "sub" }, c.message) : null),
      el("td", { class: "n" }, c.jobs ? String(c.jobs) : ""), el("td", { class: "links" }, ...c.links.map((l) => link(l.url, l.label))),
      el("td", { class: "do" }, el("button", { type: "button", on: { click: () => setPage(c) } }, "Set page"), c.added ? el("button", { type: "button", "aria-label": `Remove ${c.name}`, on: { click: () => removeCompany(c) } }, "Remove") : null, el("button", { type: "button", disabled: state.scan.running, on: { click: () => startScan("one", c.id) } }, "Scan")));
  }));
}
async function leaveOut(list, skip) {
  const was = list.map((c) => c.skip);
  list.forEach((c) => (c.skip = skip)); drawCompanies(); drawScope();
  try {
    await api("/api/companies/skip", { ids: list.map((c) => c.id), skip });
    if (list.length > 1) toast(`${plural(list.length, "company", "companies")} ${skip ? "left out of" : "put back in"} scans.`);
    await refresh();
  } catch (e) { list.forEach((c, i) => (c.skip = was[i])); drawCompanies(); drawScope(); toast(e.message); }
}
/* The scan menu: everything, each group of companies, and your scan lists, with how many each covers once some are left out. */
const LARGEST = "Largest US companies", TECH = "Tech & security";
const groupSize = (g) => state.companies.filter((c) => c.group === g).length;
function groups() {
  const order = (g) => (g === LARGEST ? 0 : g === TECH ? 1 : 2);
  return [...new Set(state.companies.map((c) => c.group))].sort((a, b) => order(a) - order(b) || a.localeCompare(b));
}
function drawScope() {
  const sel = $("#scope"), was = load("scope", sel.value || "all"), skip = new Set(state.companies.filter((c) => c.skip).map((c) => c.id));
  const count = (ids) => { const n = ids.filter((i) => !skip.has(i)).length; return { n, text: n === ids.length ? n.toLocaleString() : `${n} of ${ids.length}, ${ids.length - n} left out` }; };
  const opt = (value, name, ids) => { const k = count(ids); return el("option", { value, disabled: !k.n }, `${name} (${k.n ? k.text : "all left out"})`); };
  sel.replaceChildren(opt("all", "All companies", state.companies.map((c) => c.id)),
    el("optgroup", { label: "Groups" }, ...groups().map((g) => opt(`group:${g}`, g, state.companies.filter((c) => c.group === g).map((c) => c.id)))),
    el("option", { value: "unread" }, "Only ones not read yet"));
  if (state.lists?.length) sel.append(el("optgroup", { label: "Your scan lists" }, ...state.lists.map((l) => opt(`list:${l.id}`, l.name, l.companies))));
  sel.value = [...sel.options].some((x) => x.value === was && !x.disabled) ? was : "all";
}
let editing;
function setPage(c) { editing = c; $("#src-title").textContent = `Careers page for ${c.name}`; $("#src-url").value = c.user_url || ""; $("#src-err").textContent = ""; $("#src").showModal(); }

/* ---------- scanning ---------- */
async function startScan(scope, id) {
  try { state.scan = await api("/api/scan", scope === "group" ? { scope, group: id } : { scope, id }); drawScan(); drawJobs(); if (!$("#view-companies").hidden) drawCompanies(); poll(); } catch (e) { toast(e.message); }
}
/* ---------- adding companies ---------- */
const AI_PROMPT = "List 50 [kind of] companies in [country or area] that hire [kind of work]. Answer only with CSV that has these columns: name,website,careers_page,group. Use each company's main website. Leave careers_page empty unless you are sure of the exact page. Put \"[a group name]\" in the group column.";
const imp = { text: "", result: null, busy: false };
const VERDICT = { new: ["New", "ok"], listed: ["Already listed", "never"], repeat: ["Repeated", "never"], problem: ["Problem", "off"] };
function drawImport() {
  if (!state.companies.length) return;
  const mine = state.companies.filter((c) => c.added), gs = [...new Set(mine.map((c) => c.group))];
  const box = el("textarea", { id: "imp-text", rows: 7, spellcheck: "false", "aria-label": "Companies to add, one per line", placeholder: "name,website,careers_page,group\nCrowdStrike,crowdstrike.com,,Tech & security\nAcme Credit Union,acmecu.org,,My list" });
  box.value = imp.text;
  box.addEventListener("input", () => {
    imp.text = box.value;
    if (imp.result) { imp.result = null; drawImport(); $("#imp-text").focus(); } else $("#imp-check").disabled = imp.busy || !imp.text.trim();  // a changed list must be checked again
  });
  const file = el("input", { type: "file", accept: ".csv,.tsv,.txt,text/csv,text/plain", class: "sr", tabindex: "-1", "aria-hidden": "true" });
  file.addEventListener("change", async () => { const f = file.files[0]; if (!f) return; if (f.size > 500000) { toast("That file is too large. Add up to 1,000 companies at a time."); return; } imp.text = await f.text(); imp.result = null; drawImport(); checkImport(); });
  const r = imp.result, copy = el("button", { type: "button", on: { click: () => navigator.clipboard.writeText(AI_PROMPT).then(() => toast("Copied. Fill in the brackets and paste it into any AI chat."), () => toast("Couldn't copy. Select the text instead.")) } }, "Copy");
  $("#set-companies").replaceChildren(...[
    el("p", { class: "hint" }, `pinpoint always scans America's 500 largest companies and ${groupSize(TECH)} tech and security companies. `,
      mine.length ? `You've added ${plural(mine.length, "company", "companies")}${gs.length ? ` in ${gs.length === 1 ? `the group “${gs[0]}”` : `${gs.length} groups`}` : ""}. Remove one from its row on the ` : "Companies you add show up on the ", el("a", { href: "#companies" }, "Companies tab"), "."),
    el("p", {}, "Give a name and a website for each company, one per line. A careers page and a group name are optional: pinpoint finds the careers page itself, and companies without a group go into “My companies”."),
    el("details", { class: "ai" }, el("summary", {}, "Get a list from an AI chat or a spreadsheet"),
      el("p", {}, "Ask any AI chat with this, after filling in the brackets:"),
      el("div", { class: "prompt" }, el("p", {}, AI_PROMPT), copy),
      el("p", { class: "hint" }, "From a spreadsheet, keep columns called name and website (careers_page and group are optional), save it as CSV and choose the file below. AI lists can contain mistakes: the check below catches missing or invalid websites, but not a wrong company.")),
    box,
    el("div", { class: "do-row" },
      el("button", { type: "button", id: "imp-check", disabled: imp.busy || !imp.text.trim(), on: { click: checkImport } }, "Check the list"),
      el("button", { type: "button", on: { click: () => file.click() } }, "Choose a CSV file"), file,
      imp.text ? el("button", { type: "button", on: { click: () => { imp.text = ""; imp.result = null; drawImport(); } } }, "Clear") : null),
    el("p", { class: "err", id: "imp-err", role: "alert" }),
    r ? el("div", { class: "imp-result" },
      el("p", { role: "status" }, el("b", {}, plural(r.counts.new, "new company", "new companies")), [r.counts.listed && `${r.counts.listed} already listed`, r.counts.repeat && `${r.counts.repeat} repeated`, r.counts.problem && plural(r.counts.problem, "problem")].filter(Boolean).map((x) => `, ${x}`).join(""), ". Only new ones are added."),
      el("div", { class: "scroll" }, el("table", { class: "imp" }, el("thead", {}, el("tr", {}, el("th", { class: "n" }, "Line"), el("th", {}, "Company"), el("th", {}, "Group"), el("th", {}, "Result"))),
        el("tbody", {}, ...r.rows.map((x) => el("tr", {}, el("td", { class: "n" }, String(x.line)), el("td", {}, el("b", {}, x.name || "—"), el("div", { class: "sub" }, [x.domain || x.website, x.careers_page].filter(Boolean).join(" · "))),
          el("td", {}, x.group), el("td", {}, el("span", { class: `st ${VERDICT[x.status][1]}` }, VERDICT[x.status][0]), x.note ? el("div", { class: "sub" }, x.note) : null)))))),
      el("div", { class: "do-row" }, el("button", { type: "button", class: "primary", disabled: imp.busy || !r.counts.new, on: { click: addImport } }, r.counts.new ? `Add ${plural(r.counts.new, "company", "companies")}` : "Nothing new to add"))) : null].filter(Boolean));
}
async function checkImport() {
  imp.busy = true; drawImport();
  try { imp.result = await api("/api/companies/check", { text: imp.text }); } catch (e) { imp.result = null; imp.busy = false; drawImport(); $("#imp-err").textContent = e.message; return; }
  imp.busy = false; drawImport();
}
async function addImport() {
  imp.busy = true; drawImport();
  try {
    const r = await api("/api/companies/add", { text: imp.text });
    imp.text = ""; imp.result = null; imp.busy = false;
    await refresh(); drawImport();
    toast(`${plural(r.added, "company", "companies")} added. They're read on the next scan that includes them.`);
  } catch (e) { imp.busy = false; drawImport(); $("#imp-err").textContent = e.message; }
}
async function removeCompany(c) {
  if (!confirm(`Remove ${c.name}?\n\nIt won't be scanned and its jobs stop showing, except ones you saved or applied to. You can add it again later.`)) return;
  try { await api("/api/companies/remove", { id: c.id }); toast(`${c.name} removed.`); await refresh(); if (!$("#view-companies").hidden) drawCompanies(); } catch (e) { toast(e.message); }
}
/* ---------- search links ---------- */
const genTyped = { label: "", term: "" };
const REGION = { us: "USA only", world: "Whole world" };
function drawRegion() {
  const g = state.general; if (!g) return;
  $("#set-region").replaceChildren(...Object.entries(REGION).map(([k, label]) => el("button", { type: "button", "aria-pressed": String(g.region === k), on: { click: () => setRegion(k) } }, label)));
  $("#region-text").textContent = g.region === "us"
    ? "Jobs with every office outside the US are left out. Jobs that don't say where they are stay in, so you can judge them."
    : "Every job is listed. The Country filter on the Jobs tab narrows it down.";
}
async function setRegion(region) {
  try {
    state.general = await api("/api/general", { region });
    f.country = ""; save("filters", f);
    drawRegion(); buildFilters(); drawJobs(); toast(region === "us" ? "Showing jobs in the USA." : "Showing jobs from the whole world.");
  } catch (e) { toast(`Not changed. ${e.message}`); }
}
function drawGeneral() {
  const g = state.general; if (!g) return;
  drawRegion();
  const label = el("input", { type: "text", maxlength: 20, autocomplete: "off", placeholder: "Short name, like AppSec", "aria-label": "Link name" }); label.value = genTyped.label;
  const term = el("input", { type: "text", maxlength: 60, autocomplete: "off", placeholder: "Words to search for", "aria-label": "Words to search for" }); term.value = genTyped.term;
  for (const [k, i] of [["label", label], ["term", term]]) {
    i.addEventListener("input", () => (genTyped[k] = i.value));
    i.addEventListener("keydown", (e) => { if (e.key === "Enter") add(); });
  }
  const add = () => { if (label.value.trim() && term.value.trim()) saveGeneral({ links: [...g.links, { label: label.value, term: term.value }] }, "Link added.", true); else $("#gen-err").textContent = "Fill in both the link's name and the words to search for."; };
  const same = JSON.stringify(g.links) === JSON.stringify(g.defaults.links);
  $("#set-general").replaceChildren(
    el("p", { class: "hint" }, "Each company gets one link per entry. It opens that company's own job search with the words filled in, so you can check a site by hand."),
    g.links.length ? el("ul", { class: "terms links" }, ...g.links.map((x, i) => el("li", {}, el("b", {}, x.label), el("span", { class: "stat" }, x.term),
      el("button", { type: "button", class: "x", title: "Remove", "aria-label": `Remove the ${x.label} link`, on: { click: () => saveGeneral({ links: g.links.filter((_, n) => n !== i) }, `Removed ${x.label}.`) } }, "×"))))
      : el("p", { class: "hint" }, "No search links. Companies show their careers page, or a web search, instead."),
    el("div", { class: "addline gen-add" }, label, term, el("button", { type: "button", on: { click: add } }, "Add")),
    el("p", { class: "err", id: "gen-err", role: "alert" }),
    el("div", { class: "do-row" },
      el("button", { type: "button", disabled: !g.links.length, on: { click: () => saveGeneral({ links: [] }, "All search links cleared.") } }, "Clear all links"),
      el("button", { type: "button", disabled: same, on: { click: () => saveGeneral({ links: g.defaults.links }, "Search links set back to the defaults.") } }, "Use the defaults")));
}
async function saveGeneral(change, msg, added) {
  const g = state.general;
  try {
    state.general = await api("/api/general", { links: g.links, ...change });
    if (added) { genTyped.label = ""; genTyped.term = ""; }
    drawGeneral(); toast(msg); refresh();
  } catch (e) { drawGeneral(); $("#gen-err").textContent = e.message; }
}

/* ---------- scan lists ---------- */
let listEdit = null;  // { id, name, ids: Set, q, only } while a list is open for editing
function drawLists() {
  const box = $("#set-lists");
  if (listEdit || !state.lists) return;  // the open editor keeps its own state; the lists come with the first refresh
  const byId = new Map(state.companies.map((c) => [c.id, c]));
  box.replaceChildren(
    state.lists.length ? el("ul", { class: "lists" }, ...state.lists.map((l) => {
      const names = l.companies.map((i) => byId.get(i)?.name).filter(Boolean), out = l.companies.filter((i) => byId.get(i)?.skip).length;
      return el("li", {}, el("div", {}, el("b", {}, l.name), el("p", { class: "hint" }, `${plural(l.companies.length, "company", "companies")}: ${names.slice(0, 6).join(", ")}${names.length > 6 ? ` and ${names.length - 6} more` : ""}${out ? `. ${out} left out of scans, so skipped.` : ""}`)),
        el("div", { class: "do-row" }, el("button", { type: "button", on: { click: () => openList(l) } }, "Edit"),
          el("button", { type: "button", on: { click: () => deleteList(l) } }, "Delete")));
    })) : el("p", { class: "hint" }, "No lists yet."),
    el("button", { type: "button", class: "primary", on: { click: () => openList(null) } }, "New scan list"));
}
function openList(l) {
  listEdit = { id: l?.id ?? null, ids: new Set(l?.companies || []), q: "", only: false };
  const name = el("input", { type: "text", maxlength: 60, autocomplete: "off", placeholder: "Banks" }); name.value = l?.name || "";
  const find = el("input", { type: "search", autocomplete: "off", placeholder: "Company name" });
  const only = el("input", { type: "checkbox" });
  const rows = el("ul", { class: "picker" }), count = el("p", { class: "hint", role: "status" }), err = el("p", { class: "err", role: "alert" });
  const shown = () => state.companies.filter((c) => c.name.toLowerCase().includes(listEdit.q) && (!listEdit.only || listEdit.ids.has(c.id)));
  const fill = () => {
    const list = shown();
    rows.replaceChildren(...list.map((c) => {
      const box = el("input", { type: "checkbox" }); box.checked = listEdit.ids.has(c.id);
      box.addEventListener("change", () => { if (box.checked) listEdit.ids.add(c.id); else listEdit.ids.delete(c.id); tally(); });
      return el("li", {}, el("label", { class: "check" }, box, el("span", {}, c.name), c.skip ? el("small", {}, "left out of scans") : null));
    }), ...(list.length ? [] : [el("li", { class: "hint" }, "No company matches.")]));
    tally();
  };
  const tally = () => { count.textContent = `${plural(listEdit.ids.size, "company", "companies")} picked`; };
  const all = (on) => { for (const c of shown()) if (on) listEdit.ids.add(c.id); else listEdit.ids.delete(c.id); fill(); };
  find.addEventListener("input", () => { listEdit.q = find.value.trim().toLowerCase(); fill(); });
  only.addEventListener("change", () => { listEdit.only = only.checked; fill(); });
  const close = () => { listEdit = null; drawLists(); };
  const keep = async () => {
    err.textContent = "";
    try {
      const r = await api("/api/lists", { id: listEdit.id, name: name.value, companies: [...listEdit.ids] });
      state.lists = r.lists; listEdit = null; save("scope", `list:${r.id}`); drawLists(); drawScope();
      toast(`Saved “${r.lists.find((x) => x.id === r.id).name}”. It's selected in the menu next to Scan.`);
    } catch (e) { err.textContent = e.message; }
  };
  $("#set-lists").replaceChildren(el("div", { class: "box listedit" },
    el("h4", {}, l ? `Edit “${l.name}”` : "New scan list"),
    el("label", { class: "field" }, el("span", {}, "Name"), name),
    el("label", { class: "field" }, el("span", {}, "Find companies"), find),
    el("div", { class: "do-row" }, el("button", { type: "button", on: { click: () => all(true) } }, "Pick all shown"), el("button", { type: "button", on: { click: () => all(false) } }, "Unpick all shown"),
      el("label", { class: "check" }, only, el("span", {}, "Show picked only"))),
    rows, count, err,
    el("div", { class: "do-row" }, el("button", { type: "button", class: "primary", on: { click: keep } }, "Save list"), el("button", { type: "button", on: { click: close } }, "Cancel"))));
  fill(); name.focus();
}
async function deleteList(l) {
  if (!confirm(`Delete the scan list “${l.name}”? The companies themselves aren't affected.`)) return;
  try { state.lists = (await api("/api/lists/delete", { id: l.id })).lists; drawLists(); drawScope(); toast(`Deleted “${l.name}”.`); } catch (e) { toast(e.message); }
}

/* ---------- scan schedule ---------- */
const EVERY = { 0: "Manually", 4: "Every 4 hours", 8: "Every 8 hours", 12: "Every 12 hours", 24: "Every 24 hours" };
function until(iso) {
  const m = Math.round((new Date(iso) - Date.now()) / 6e4);
  return m <= 1 ? "within a minute" : m < 60 ? `in ${m} minutes` : m < 90 ? "in an hour" : `in ${Math.round(m / 60)} hours`;
}
function clock(iso) {
  const d = new Date(iso), t = d.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }), days = Math.round((new Date(d).setHours(0, 0, 0, 0) - new Date().setHours(0, 0, 0, 0)) / DAY);
  return days <= 0 ? `today at ${t}` : days === 1 ? `tomorrow at ${t}` : `${d.toLocaleDateString(undefined, { weekday: "long" })} at ${t}`;
}
function drawSchedule() {
  const s = state.schedule; if (!s) return;
  $("#set-sched").replaceChildren(...s.choices.map((h) => el("button", { type: "button", "aria-pressed": String(s.hours === h), on: { click: () => setSchedule(h) } }, EVERY[h] || `Every ${h} hours`)));
  $("#sched-text").textContent = !s.hours ? "Scans run only when you press Scan."
    : state.scan.running ? `A scan is running now. The next one starts ${s.hours === 1 ? "an hour" : `${s.hours} hours`} after it ends.`
    : new Date(s.next) <= Date.now() + 6e4 ? "The next scan starts within a minute." : `Next scan ${clock(s.next)}, ${until(s.next)}.`;
}
async function setSchedule(hours) {
  try {
    state.schedule = await api("/api/schedule", { hours }); drawSchedule(); drawScan();
    toast(hours ? `Scans will run ${EVERY[hours].toLowerCase()}.` : "Scans will run only when you press Scan.");
  } catch (e) { toast(`Not changed. ${e.message}`); }
}
/* A scheduled scan starts without this page knowing, so look now and then. */
setInterval(async () => {
  if (polling || document.hidden) return;
  try {
    const s = await api("/api/scan");
    if (s.running) { state.scan = s; drawScan(); poll(); } else { state.schedule = await api("/api/schedule"); drawScan(); drawSchedule(); }
  } catch { /* the app may be restarting */ }
}, 30000);

function drawScan() {
  const s = state.scan, on = s.running;
  $("#scan-go").hidden = on; $("#scope").hidden = on; $("#scan-stop").hidden = !on; $("#scan-bar").hidden = !on;
  if (on) {
    $("#scan-bar").max = s.total; $("#scan-bar").value = s.done;
    $("#scan-text").textContent = `${s.done} of ${s.total} companies, ${plural(s.new, "new job")}`;
    $("#scan-text").title = s.active?.length ? `Reading now: ${s.active.slice(0, 12).join(", ")}` : "";
  } else {
    const nxt = state.schedule?.hours ? `next scan ${until(state.schedule.next)}` : "";
    $("#scan-text").textContent = state.last ? `Last scan ${ago(state.last.finished).toLowerCase()}${nxt ? `, ${nxt}` : `, ${plural(state.last.new_jobs || 0, "new job")}`}` : nxt ? `Next scan ${until(state.schedule.next)}` : "";
  }
  drawSchedule();
}
let polling = false;
async function poll() {
  if (polling) return; polling = true;
  let n = 0;
  try {
    do {
      await new Promise((r) => setTimeout(r, 1500));
      const before = state.scan.done; state.scan = await api("/api/scan"); drawScan();
      if (++n % 4 === 0 && state.scan.done !== before && !state.open.size) await refresh();
    } while (state.scan.running);
    await refresh(); drawScan(); drawGap(); settingsAfterScan();
    const s = state.scan; if (s.scope !== "one") toast(s.stopped ? "Scan stopped. Everything read so far is saved." : `${s.scope === "auto" ? "Scheduled scan" : "Scan"} finished: ${plural(s.new, "new job")}.`);
    else { const c = s.status || {}; toast(c.ok || c.partial ? `Read. ${plural(s.found, "matching job")} found.` : "That site still couldn't be read. See the reason in the list."); }
  } catch { toast("Lost contact with the app. Is it still running in the terminal?"); } finally { polling = false; }
}
async function refresh() {
  const [a, b, c, d, g] = await Promise.all([api("/api/jobs"), api("/api/companies"), api("/api/schedule"), api("/api/lists"), api("/api/general")]);
  state.schedule = c; state.lists = d.lists; state.general = g; state.jobs = a.jobs; syncCats(a.categories); state.last = a.last_scan; state.newFrom = a.new_from; state.companies = b.companies.sort((x, y) => x.name.localeCompare(y.name)); drawScope();
  if (document.activeElement?.form !== $("#f")) buildFilters();
  drawJobs(); if (!$("#view-companies").hidden) drawCompanies(); if (!$("#view-settings").hidden && !$("#set-companies").contains(document.activeElement)) drawImport();
  if (!$("#view-applied").hidden && !$("#view-applied").contains(document.activeElement)) drawApplied();
  if (!$("#view-settings").hidden) { drawLists(); drawGeneral(); }
}
/* Each view has its own address (#jobs, #companies/off, #settings), so links to them can be opened in a new tab. */
function route() {
  const [view, sub, id] = location.hash.slice(1).split("/");
  if (view === "companies") state.cfilter = GROUPS.some((g) => g[0] === sub) ? sub : "all";
  if (view === "jobs" || !view) {  // #jobs/company/42 shows one company's jobs; plain #jobs shows them all
    const co = sub === "company" && /^\d+$/.test(id || "") ? Number(id) : null;
    if (co !== state.company) { state.company = co; state.shown = PAGE; scrollTo(0, 0); }
    document.querySelector('[data-view="jobs"]').setAttribute("href", co == null ? "#jobs" : `#jobs/company/${co}`);  // the tab keeps the choice until it's cleared
  }
  show(VIEWS.includes(view) ? view : "jobs");
  if (view === "settings" && sub === "companies") $("#h-companies").scrollIntoView({ block: "start" });
}
function go(hash) { if (location.hash === hash) route(); else location.hash = hash; }
function show(view) {
  for (const v of VIEWS) { const on = v === view, tab = document.querySelector(`[data-view="${v}"]`); $(`#view-${v}`).hidden = !on; if (on) tab.setAttribute("aria-current", "page"); else tab.removeAttribute("aria-current"); }
  if (view === "companies") drawCompanies(); else if (view === "settings") { openSettings(); drawSchedule(); drawLists(); drawGeneral(); drawImport(); } else if (view === "applied") drawApplied(); else drawJobs();
}

/* ---------- wiring ---------- */
addEventListener("hashchange", route);
addEventListener("DOMContentLoaded", route);  // after settings.js has loaded
$("#scope").addEventListener("change", (e) => save("scope", e.target.value));
$("#scan-go").addEventListener("click", () => { const v = $("#scope").value; if (v.startsWith("list:")) startScan("list", v.slice(5)); else if (v.startsWith("group:")) startScan("group", v.slice(6)); else startScan(v); });
$("#scan-stop").addEventListener("click", async () => { try { await api("/api/scan/stop", {}); } catch (e) { toast(e.message); } });
$("#more").addEventListener("click", () => { state.shown += PAGE; drawJobs(); });
$("#reset").addEventListener("click", reset);
$("#sort").addEventListener("change", (e) => { f.sort = e.target.value; changed(); });
$("#sort-date").addEventListener("click", () => { f.sort = f.sort === "new" ? "old" : "new"; $("#sort").value = f.sort; changed(); });
$("#c-q").addEventListener("input", drawCompanies);
$("#c-group").addEventListener("change", drawCompanies);
$("#f").addEventListener("submit", (e) => e.preventDefault());
let typing;
$("#f").addEventListener("input", (e) => {
  const n = e.target.name; if (!n) return;
  f[n] = n === "fresh" ? e.target.checked : e.target.value; changed();
  if (n === "q") { clearTimeout(typing); typing = setTimeout(textSearch, 250); }
});
$("#export").addEventListener("click", async () => {
  try {
    const url = URL.createObjectURL(await api("/api/export", { ids: results().map((j) => j.id) }));
    el("a", { href: url, download: `pinpoint-jobs-${new Date().toISOString().slice(0, 10)}.csv` }).click(); setTimeout(() => URL.revokeObjectURL(url), 5000);
  } catch (e) { toast(e.message); }
});
$("#src-cancel").addEventListener("click", () => $("#src").close());
$("#src form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try { await api(`/api/companies/${editing.id}/source`, { url: $("#src-url").value }); $("#src").close(); await refresh(); if (state.scan.running) toast("Saved. It will be used in the next scan."); else startScan("one", editing.id); } catch (err) { $("#src-err").textContent = err.message; }
});
if (matchMedia("(max-width: 52rem)").matches) $("#filters").open = false;

(async () => {
  try {
    api("/api/version").then((v) => { $("#about").textContent = `pinpoint, version ${v.version}. Mention this number when reporting a problem.`; }, () => {});
    state.scan = await api("/api/scan"); await refresh(); drawScan(); if (f.q) textSearch(); if (state.scan.running) poll();
  } catch (e) { toast(e.message); }
})();
