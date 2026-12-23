"use strict";
/* Search settings. Edits go to a draft that lives here (and in this browser, so a reload keeps it). The server checks the
   draft on every change and says what saving it would do. Nothing is in force until it is saved. */
const S = { rev: 0, saved: null, draft: null, defaults: null, terms: {}, history: [], notice: "", fx: null, undo: [], typed: new Map(), notes: new Map(), open: new Set(), conflict: false, done: null, busy: false };
const copy = (x) => JSON.parse(JSON.stringify(x));
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const dirty = () => S.draft && !same(S.draft, S.saved);
const n$ = (n) => n.toLocaleString();

/* ---------- loading ---------- */
function take(r) { Object.assign(S, { rev: r.rev, saved: r.doc, defaults: r.defaults, terms: r.terms, history: r.history, notice: r.notice, limits: r.limits }); }
async function openSettings() {
  try {
    const first = !S.draft, edited = dirty(); take(await api("/api/filters"));
    if (first) {
      const kept = load("draft", null);
      S.draft = kept && kept.doc && kept.doc.version === 2 ? kept.doc : copy(S.saved);
      S.base = kept && dirty() ? kept.rev : S.rev; S.conflict = dirty() && S.base !== S.rev; S.wrote = kept;
    } else if (!edited) S.draft = copy(S.saved);  // nothing of yours in it, so follow whatever was saved elsewhere
    else if (S.base !== S.rev) S.conflict = true;
    if (!dirty()) { S.draft = copy(S.saved); S.base = S.rev; S.conflict = false; }
    drawEditor(); check(0);
  } catch (e) { toast(e.message); }
}
async function settingsAfterScan() { if (S.draft) { S.done = null; if (!$("#view-settings").hidden) await openSettings(); } }

/* ---------- changing the draft ---------- */
function edit(fn) {
  const was = JSON.stringify(S.draft); fn(S.draft); if (JSON.stringify(S.draft) === was) return;
  S.undo.push(was); if (S.undo.length > 100) S.undo.shift(); settled();
}
function settled() { S.done = null; S.conflict = S.conflict && dirty(); if (!dirty() && !S.conflict) S.base = S.rev; keep(); drawEditor(); check(); }
/* The browser's copy of unsaved edits. Two open tabs share it, so a tab only clears the copy it wrote. */
function keep() {
  if (dirty()) { S.wrote = { rev: S.base, doc: copy(S.draft) }; save("draft", S.wrote); }
  else if (!S.wrote || same(load("draft", null), S.wrote)) { S.wrote = null; save("draft", null); }
}
function replaceDraft(doc, msg) { const was = JSON.stringify(S.draft); S.undo.push(was); S.draft = copy(doc); S.typed.clear(); S.notes.clear(); settled(); toast(msg); }

const tidy = (s, title = true) => (title ? s.replace(/[,()[\]|:;]+/g, " ") : s).replace(/\s+/g, " ").trim().toLowerCase();
function phraseProblem(q) {
  if (q.length > S.limits.length) return `Keep phrases under ${S.limits.length} characters.`;
  if ((q.match(/[\p{L}\p{N}]/gu) || []).length < 2) return "Use at least two letters or numbers, or it would match almost anything.";
  if ((q.match(/\*/g) || []).length > 3 || q.includes("**")) return "Use up to three * per phrase, not side by side.";
  return "";
}
function addPhrases(key, pick, text, title) {
  const bad = []; let dupes = 0, added = 0; S.typed.delete(key); S.notes.delete(key);
  edit((d) => { const list = pick(d); for (const line of text.split(/\r?\n/)) { const q = tidy(line, title); if (!q) continue; const p = phraseProblem(q); if (p) { bad.push([line.trim(), p]); continue; } if (list.includes(q)) { dupes++; continue; } list.push(q); added++; } });
  leftover(key, bad, dupes, added);
}
function termProblem(q) {
  if (q.length > S.limits.length || (q.match(/[\p{L}\p{N}]/gu) || []).length < 2) return `Use 2 to ${S.limits.length} characters.`;
  if (q.includes("*")) return "Career sites don't understand *. Wildcards only work in the title phrases below.";
  if (/[^\p{L}\p{N}_\s&+#./'’-]/u.test(q)) return "Use letters, numbers, spaces and & + # . / - ' only.";
  return "";
}
function addTerms(text) {
  const bad = []; let dupes = 0, added = 0; S.typed.delete("terms"); S.notes.delete("terms");
  edit((d) => { for (const line of text.split(/\r?\n/)) { const q = line.replace(/\s+/g, " ").trim(); if (!q) continue; const p = termProblem(q); if (p) { bad.push([q, p]); continue; } if (d.search.terms.some((t) => t.term.toLowerCase() === q.toLowerCase())) { dupes++; continue; } d.search.terms.push({ term: q, on: true }); added++; } });
  leftover("terms", bad, dupes, added);
}
/* Whatever couldn't be added goes back in the box, with the reason under it. */
function leftover(key, bad, dupes, added) {
  if (bad.length) S.typed.set(key, bad[0][0]);
  const more = bad.length > 1 ? ` ${bad.length - 1} more of the lines you pasted couldn't be added: ${bad.slice(1, 6).map((b) => `“${b[0].slice(0, 40)}”`).join(", ")}${bad.length > 6 ? "…" : "."}` : "";
  note(key, bad.length ? bad[0][1] + more : dupes ? (added ? `${dupes} already in this list.` : "Already in this list.") : "", bad.length > 0);
  if (bad.length || dupes) { S.focus = key; drawEditor(); }
}
const note = (key, text, bad) => (text ? S.notes.set(key, { text, bad }) : S.notes.delete(key));

/* ---------- pieces of the editor ---------- */
function addRow(key, label, hint, onAdd) {
  const input = el("input", { type: "text", "data-key": key, "aria-label": label, placeholder: hint, autocomplete: "off", spellcheck: "false" });
  input.value = S.typed.get(key) || "";
  const go = () => { if (input.value.trim()) { S.focus = key; onAdd(input.value); } };
  input.addEventListener("input", () => { S.typed.set(key, input.value); if (S.notes.delete(key)) msg.textContent = ""; drawBar(); });
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); go(); } });
  input.addEventListener("paste", (e) => { const t = e.clipboardData.getData("text"); if (/\n/.test(t.trim())) { e.preventDefault(); S.focus = key; onAdd(t); } });
  const nt = S.notes.get(key), msg = el("p", { class: nt?.bad ? "err" : "hint", role: "status" }, nt?.text || "");
  return el("div", { class: "add" }, el("div", { class: "addline" }, input, el("button", { type: "button", on: { click: go } }, "Add")), msg);
}
function phraseBox(key, pick, title, label, help, countKey, isTitle = true) {
  const list = pick(S.draft), old = pick(S.saved) || [];
  const chips = list.map((p) => el("li", { class: "chip" + (old.includes(p) ? "" : " fresh") }, p, el("span", { class: "num", "data-count": countKey ? `${countKey}|${p}` : null }),
    el("button", { type: "button", "aria-label": `Remove ${p}`, title: "Remove", on: { click: () => { S.focus = key; note(key, ""); edit((d) => { const l = pick(d); l.splice(l.indexOf(p), 1); }); } } }, "×")));
  return el("div", { class: "box", "data-path": key }, el("h4", {}, title), help ? el("p", { class: "hint" }, help) : null,
    chips.length ? el("ul", { class: "chips" }, ...chips) : el("p", { class: "hint" }, "None yet."), addRow(key, label, "Add a phrase", (t) => addPhrases(key, pick, t, isTitle)), el("p", { class: "err", "data-err": key }));
}
function tick(key, label, checked, fn, help) {
  const i = el("input", { type: "checkbox", "data-key": key }); i.checked = checked; i.addEventListener("change", () => { S.focus = key; edit((d) => fn(d, i.checked)); });
  return el("label", { class: "check" }, i, el("span", {}, label, help ? el("small", {}, help) : null));
}
function textField(key, label, value, max, fn) {
  const i = el("input", { type: "text", "data-key": key, maxlength: max, autocomplete: "off" }); i.value = value;
  i.addEventListener("change", () => edit((d) => fn(d, i.value.replace(/\s+/g, " ").trim())));
  i.addEventListener("keydown", (e) => { if (e.key === "Enter") i.blur(); });
  return el("label", { class: "field" }, el("span", {}, label), i, el("p", { class: "err", "data-err": key }));
}

/* ---------- the editor ---------- */
/* Rarely needed controls stay hidden until "Show advanced options" is ticked. */
const adv = (n) => { n.classList.add("adv-only"); return n; };
function showAdvanced(on) { $("#view-settings").classList.toggle("adv", on); $("#set-adv").checked = on; save("advanced", on); }
$("#set-adv").addEventListener("change", (e) => showAdvanced(e.target.checked));
showAdvanced(load("advanced", false));
function termStat(term) {
  const t = S.terms[term.toLowerCase()]; if (!t) return "Not searched yet";
  if (!t.sites) return `Not needed: the broad search covered all ${plural(t.covered, "site")}`;
  const more = t.covered ? `, and the broad search covered ${n$(t.covered)} more` : "";
  return t.kept ? `${plural(t.kept, "job")}, ${t.only === t.kept ? "all" : t.only ? n$(t.only) : "none"} found only by this term` : `Nothing kept from ${plural(t.sites, "site")}${more}`;
}
function drawTerms() {
  const s = S.draft.search, old = S.saved.search;
  const depths = [...new Set([50, 100, 200, 300, 500, 1000, s.depth])].sort((a, b) => a - b), dep = el("select", { "data-key": "search.depth" }, ...depths.map((n) => el("option", { value: n }, `${n}`)));
  dep.value = s.depth; dep.addEventListener("change", () => edit((d) => { d.search.depth = Number(dep.value); }));
  $("#set-terms").replaceChildren(
    el("ul", { class: "terms" }, ...s.terms.map((t, i) => {
      const box = el("input", { type: "checkbox", "data-key": `term.${t.term}` }); box.checked = t.on; box.addEventListener("change", () => { S.focus = `term.${t.term}`; edit((d) => { d.search.terms[i].on = box.checked; }); });
      return el("li", { class: (t.on ? "" : "off ") + (old.terms.some((o) => o.term === t.term) ? "" : "fresh") }, el("label", { class: "check" }, box, el("span", {}, t.term)), el("span", { class: "stat" }, termStat(t.term)),
        el("button", { type: "button", class: "x", "aria-label": `Remove ${t.term}`, title: "Remove", on: { click: () => { S.focus = "terms"; edit((d) => d.search.terms.splice(i, 1)); } } }, "×"));
    })),
    addRow("terms", "New search term", "Add a search term", addTerms), el("p", { class: "err", "data-err": "search.terms" }),
    el("div", { class: "pair adv-only" },
      el("div", {}, tick("broad.on", "Try one broad word first", s.broad.on, (d, v) => { d.search.broad.on = v; if (v && !d.search.broad.term) d.search.broad.term = "security"; },
        "Searches each site for this one word first. If the site's whole list for it fits within the limit, terms containing the word are skipped there. Big sites fall back to the terms above."),
      s.broad.on ? textField("search.broad", "Broad word", s.broad.term, S.limits.length, (d, v) => { d.search.broad.term = v; }) : null, s.broad.on ? el("p", { class: "hint" }, termStat(s.broad.term)) : null),
      el("label", { class: "field" }, el("span", {}, "Results to read per search"), dep, el("p", { class: "hint" }, "A search reads on past this, up to 1,000, while it keeps finding jobs no other search found. Higher reads deeper everywhere and makes scans slower."), el("p", { class: "err", "data-err": "search.depth" }))));
}
const catOf = (d, id) => (d?.categories || []).find((c) => c.id === id);
function drawCats() {
  const box = $("#set-cats"), cats = S.draft.categories;
  box.replaceChildren(...cats.map((c, i) => {
    const pick = (k) => (d) => catOf(d, c.id)?.[k] || [], key = `categories.${i}`, set = (k) => (d, v) => { catOf(d, c.id)[k] = v; };
    const dt = el("details", { class: "cat" + (c.on ? "" : " off") + (catOf(S.saved, c.id) ? "" : " fresh") },
      el("summary", {}, el("span", { class: "name" }, c.label || "Unnamed"), el("span", { class: "num", "data-cat": c.id }, c.on ? "" : "Off")),
      el("div", { class: "catbody" },
        textField(`${key}.label`, "Name", c.label, S.limits.label, set("label")),
        el("div", { class: "ticks adv-only" }, tick(`${key}.on`, "Use this type of work", c.on, set("on")), tick(`${key}.shown`, "Ticked by default on the Jobs page", c.shown, set("shown")),
          tick(`${key}.catch`, "Only when no other type fits", c.catch_all, set("catch_all"))),
        phraseBox(`${key}.title`, pick("title"), "Keep a title with any of these", `New title phrase for ${c.label}`, null, `${c.id}.title`),
        adv(phraseBox(`${key}.not_title`, pick("not_title"), "But not when the title also has one of these", `New phrase that keeps a title out of ${c.label}`, "For narrowing by level, such as senior or intern. The job can still be kept by another type of work.", null)),
        adv(phraseBox(`${key}.needs_context`, pick("needs_context"), "Keep these only beside a context word", `New phrase for ${c.label} that needs a context word`, "For words that mean other things elsewhere, such as risk or audit. The context words are listed at the end of this section.", `${c.id}.needs_context`)),
        adv(phraseBox(`${key}.description`, pick("description"), "Also count a kept job as this type when its description has two of these", `New description phrase for ${c.label}`, "Only for postings already kept by their title.", null, false)),
        el("p", { class: "err", "data-err": key }), el("button", { type: "button", on: { click: () => { S.open.delete(c.id); edit((d) => { d.categories = d.categories.filter((x) => x.id !== c.id); }); toast(`Deleted ${c.label}. “Undo last change” brings it back.`); } } }, "Delete this type of work")));
    dt.open = S.open.has(c.id); dt.addEventListener("toggle", () => (dt.open ? S.open.add(c.id) : S.open.delete(c.id)));
    return dt;
  }),
  el("p", { class: "err", "data-err": "categories" }),
  el("div", { class: "box newcat" }, el("h4", {}, "Add a type of work"), el("p", { class: "hint" }, "Its name becomes its first phrase. Open it afterwards to add more."), addRow("newcat", "Name of the new type of work", "Privacy", addCategory)),
  (() => { const d = el("details", { class: "cat adv-only" }, el("summary", {}, el("span", { class: "name" }, "Context words"), el("span", { class: "num" }, n$(S.draft.context_words.length))),
    el("div", { class: "catbody" }, phraseBox("context_words", (x) => x.context_words, "These make a vague phrase count", "New context word", "“Risk analyst” is dropped. “Technology risk analyst” is kept, because technology is on this list.", null)));
    d.open = S.open.has("_ctx"); d.addEventListener("toggle", () => (d.open ? S.open.add("_ctx") : S.open.delete("_ctx"))); return d; })());
}
function addCategory(text) {
  const label = text.replace(/\s+/g, " ").trim(), q = tidy(label), taken = S.draft.categories.some((c) => c.label.toLowerCase() === label.toLowerCase());
  const bad = label.length > S.limits.label ? `Keep the name under ${S.limits.label} characters.` : taken ? `There is already a type of work called “${label}”.` : S.draft.categories.length >= S.limits.categories ? `The limit is ${S.limits.categories} types of work.` : phraseProblem(q);
  if (bad) { note("newcat", bad, true); S.typed.set("newcat", label); drawEditor(); return; }
  const stem = q.replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 24) || "category"; let id = stem, i = 2;
  while (catOf(S.draft, id) || catOf(S.saved, id)) id = `${stem}-${i++}`;
  S.typed.delete("newcat"); S.notes.delete("newcat"); S.open.add(id);
  const cat = { id, label, on: true, shown: true, catch_all: false, title: [q], not_title: [], needs_context: [], description: [] };
  edit((d) => { const at = d.categories.findIndex((c) => c.catch_all); d.categories.splice(at < 0 ? d.categories.length : at, 0, cat); });
}
function drawVersions() {
  const file = el("input", { type: "file", accept: ".json,application/json", class: "sr", id: "set-file", tabindex: "-1", "aria-hidden": "true" });
  file.addEventListener("change", async () => {
    const x = file.files[0]; file.value = ""; if (!x) return;
    try { if (x.size > 5e5) throw new Error("That file is too large to be a settings file."); let raw; try { raw = JSON.parse(await x.text()); } catch { throw new Error("That file isn't valid JSON."); }
      replaceDraft((await api("/api/filters/file", raw)).doc, `Loaded ${x.name}. Check what it changes, then save.`); } catch (e) { toast(`Couldn't load the file. ${e.message}`); }
  });
  const when = (t) => new Date(t).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  const d = el("details", { class: "cat" }, el("summary", {}, el("span", { class: "name" }, "Earlier versions"), el("span", { class: "num" }, n$(S.history.length))),
    el("ul", { class: "vers" }, ...S.history.map((h) => el("li", {}, el("div", {}, el("b", {}, when(h.saved_at)), el("p", {}, h.summary || "Saved")),
      h.rev === S.rev ? el("span", { class: "hint" }, "In use") : el("button", { type: "button", on: { click: async () => { try { replaceDraft((await api(`/api/filters/version/${h.rev}`)).doc, "Loaded that version. Check what it changes, then save."); } catch (e) { toast(e.message); } } } }, "Load")))));
  d.open = S.open.has("_vers"); d.addEventListener("toggle", () => (d.open ? S.open.add("_vers") : S.open.delete("_vers")));
  $("#set-vers").replaceChildren(d, el("div", { class: "do-row" }, file,
    el("button", { type: "button", on: { click: () => replaceDraft(S.defaults, "Loaded the defaults. Check what they change, then save.") } }, "Use defaults"),
    el("button", { type: "button", on: { click: () => { const url = URL.createObjectURL(new Blob([JSON.stringify(S.draft, null, 2) + "\n"], { type: "application/json" })); el("a", { href: url, download: `search-settings-${new Date().toISOString().slice(0, 10)}.json` }).click(); setTimeout(() => URL.revokeObjectURL(url), 5000); } } }, "Download a backup"),
    el("button", { type: "button", on: { click: () => file.click() } }, "Load a backup")));
}
/* Redraws the editor and puts the cursor back where it was. */
function drawEditor() {
  if (!S.draft) return;
  const a = document.activeElement, key = S.focus || a?.dataset?.key, at = !S.focus && a?.selectionStart; S.focus = null;
  const nb = $("#set-notice"); nb.hidden = !S.notice; nb.textContent = S.notice;
  drawTerms(); drawCats(); drawVersions();
  const plain = (l) => l.find((x) => !x.includes("*")) || l[0];
  const keepEx = plain(S.draft.categories.filter((c) => c.on).flatMap((c) => c.title)), dropEx = plain(S.draft.drop);
  $("#ex-keep").textContent = keepEx ? `, such as “${keepEx}”` : ""; $("#ex-drop").textContent = dropEx ? `, such as “${dropEx}”` : "";
  $("#set-drop").replaceChildren(phraseBox("drop", (d) => d.drop, "Throw out a title with any of these", "New phrase to throw out", null, "drop"),
    phraseBox("drop_unless", (d) => d.drop_unless, "Exceptions", "New exception", "Keep a title anyway when it also has one of these. Useful when a throw-out phrase is part of a longer title you want.", null));
  if (key) { const n = document.querySelector(`#view-settings [data-key="${CSS.escape(key)}"]`); if (n) { n.focus({ preventScroll: true }); if (at != null && n.type === "text") try { n.setSelectionRange(at, at); } catch { /* fine */ } } }
  paint();
}

/* ---------- what it would do ---------- */
let checkTimer, checkSeq = 0;
function check(wait = 250) {
  clearTimeout(checkTimer); const seq = ++checkSeq; S.checking = true;
  checkTimer = setTimeout(async () => {
    try { const r = await api("/api/filters/preview", { doc: S.draft }); if (seq !== checkSeq) return; S.fx = r; S.checking = false; paint(); tryTitle(); drawLost(); }
    catch (e) { if (seq === checkSeq) { S.checking = false; S.fx = { errors: [{ path: "", message: e.message }] }; paint(); } }
  }, wait);
}
function paint() {
  const fx = S.fx, errs = fx?.errors || [];
  for (const n of document.querySelectorAll("#view-settings [data-err]")) n.textContent = errs.filter((e) => e.path === n.dataset.err).map((e) => e.message).join(" ");
  if (fx && !errs.length) {
    for (const n of document.querySelectorAll("#view-settings [data-count]")) { const i = n.dataset.count.indexOf("|"), c = fx.phrases[n.dataset.count.slice(0, i)]?.[n.dataset.count.slice(i + 1)]; n.textContent = fx.pool && c != null ? n$(c) : ""; }
    for (const n of document.querySelectorAll("#view-settings [data-cat]")) if (catOf(S.draft, n.dataset.cat)?.on) n.textContent = fx.pool ? plural(fx.categories[n.dataset.cat] || 0, "job") : "";
  }
  drawFx(); drawBar();
}
function listing(label, part, how) {
  if (!part.total) return null;
  return el("details", { class: "fxlist" }, el("summary", {}, label), el("ul", {}, ...part.sample.map((x) => el("li", {}, x.title, el("small", {}, how(x)))), part.total > part.sample.length ? el("li", {}, `and ${n$(part.total - part.sample.length)} more`) : null));
}
function drawFx() {
  const fx = S.fx, box = $("#set-fx"), out = [];
  if (S.done) out.push(el("div", { class: "done" }, el("b", {}, "Saved and in use."), ...S.done.map((x) => (typeof x === "string" ? el("p", {}, x) : x))));
  if (!fx) out.push(el("p", {}, "Checking…"));
  else if (fx.errors.length) out.push(el("p", { class: "err" }, "This can't be saved yet:"), el("ul", { class: "plain" }, ...fx.errors.slice(0, 8).map((e) => el("li", {}, e.message))));
  else {
    if (!fx.pool) out.push(el("p", {}, "Nothing has been scanned yet, so there are no postings to compare against. You can still try titles below."));
    else if (!dirty()) out.push(el("p", {}, `${n$(fx.after)} of the ${n$(fx.pool)} postings seen so far are kept.`), el("p", { class: "hint" }, "Make a change to see which jobs it adds or removes."));
    else {
      const a = fx.added.total, r = fx.removed.total, m = fx.moved.total;
      out.push(el("p", { class: "big" }, a || r ? [a ? `${plural(a, "job")} added` : "", r ? `${a ? n$(r) : plural(r, "job")} removed` : ""].filter(Boolean).join(", ") : "No jobs added or removed"), el("p", { class: "hint" }, `Compared with the ${n$(fx.pool)} postings seen so far.`),
        listing(`Added (${n$(a)})`, fx.added, (x) => `${x.company}, ${x.to.join("; ")}`), listing(`Removed (${n$(r)})`, fx.removed, (x) => `${x.company}, was ${x.from.join("; ")}`),
        listing(`Changed category (${n$(m)})`, fx.moved, (x) => `${x.company}: ${x.from.join("; ")} to ${x.to.join("; ")}`));
      if (newTerms().length) out.push(el("p", {}, `Jobs from ${newTerms().length === 1 ? `“${newTerms()[0]}”` : "new search terms"} will only show up after the next scan.`));
    }
    for (const w of fx.warnings) out.push(el("p", { class: "warn" }, w));
  }
  const open = new Set([...box.querySelectorAll("details[open] > summary")].map((x) => x.textContent.replace(/\(.*/, "")));
  box.replaceChildren(...out.filter(Boolean)); for (const s of box.querySelectorAll("summary")) if (open.has(s.textContent.replace(/\(.*/, ""))) s.parentNode.open = true;
}
function newTerms() {
  const on = (s) => [...s.terms.filter((t) => t.on).map((t) => t.term), ...(s.broad.on ? [s.broad.term] : [])], old = on(S.saved.search).map((t) => t.toLowerCase());
  return on(S.draft.search).filter((t) => !old.includes(t.toLowerCase()));
}

/* ---------- try a title ---------- */
let trySeq = 0;
async function tryTitle() {
  const t = $("#try").value.trim(), out = $("#try-out"), seq = ++trySeq;
  if (!t) { out.replaceChildren(el("p", { class: "hint" }, "See whether a title would be kept, and which phrase decides it.")); return; }
  let r; try { r = await api("/api/filters/try", { doc: S.draft, title: t }); } catch (e) { r = { errors: [{ message: e.message }] }; }
  if (seq !== trySeq) return;
  if (r.errors.length) { out.replaceChildren(el("p", { class: "hint" }, "Fix the problem listed above first.")); return; }
  const name = (id) => catOf(S.draft, id)?.label || id, q = (xs) => [...new Set(xs)].map((x) => `“${x}”`).join(", ");
  if (r.kept) { out.replaceChildren(el("p", { class: "verdict yes" }, `Kept in ${r.categories.map(name).join("; ")}`), el("p", {}, `Because of ${q([...r.phrases, ...r.context_phrases].map((x) => x.phrase))}${r.context_phrases.length && !r.phrases.length ? ` beside ${q(r.context)}` : ""}.`), r.rescued_by.length ? el("p", {}, `The exception ${q(r.rescued_by)} stopped it being dropped.`) : "", r.left_out.length ? el("p", {}, `Not in ${name(r.left_out[0].category)}, which leaves out titles with ${q(r.left_out.map((x) => x.phrase))}.`) : ""); return; }
  const why = r.dropped_by.length ? `${q(r.dropped_by)} ${r.dropped_by.length > 1 ? "are" : "is"} in the titles to drop.` : r.left_out.length ? `${name(r.left_out[0].category)} leaves out titles with ${q(r.left_out.map((x) => x.phrase))}.` : r.needs_context.length ? `${q(r.needs_context.map((x) => x.phrase))} ${new Set(r.needs_context.map((x) => x.phrase)).size > 1 ? "only count" : "only counts"} beside a context word, and there isn't one.` : "No phrase matches it.";
  const phrase = el("input", { type: "text", "aria-label": "Phrase to add", maxlength: S.limits.length }); phrase.value = tidy(t).slice(0, S.limits.length);
  const where = el("select", { "aria-label": "Add it to" }, ...(r.dropped_by.length ? [el("option", { value: "_unless" }, "Exceptions")] : S.draft.categories.filter((c) => c.on).map((c) => el("option", { value: c.id }, c.label))));
  if (!r.dropped_by.length && r.needs_context.length) where.value = r.needs_context[0].category;
  const msg = el("p", { class: "err", role: "status" });
  out.replaceChildren(el("p", { class: "verdict no" }, "Dropped"), el("p", {}, why), el("p", { class: "hint" }, "To keep titles like this, shorten the phrase to the part that matters:"), phrase,
    el("div", { class: "addline" }, where, el("button", { type: "button", on: { click: () => {
      const p = tidy(phrase.value), bad = phraseProblem(p); if (bad) { msg.textContent = bad; return; }
      edit((d) => { const l = where.value === "_unless" ? d.drop_unless : catOf(d, where.value).title; if (!l.includes(p)) l.push(p); });
    } } }, "Keep titles with this")), msg);
}

/* ---------- dropped titles ---------- */
let lostSeq = 0;
async function drawLost() {
  const seq = ++lostSeq, q = $("#lost-q").value.trim(), box = $("#lost"); let r;
  try { r = await api("/api/filters/dropped", { doc: S.draft, q }); } catch { return; }
  if (seq !== lostSeq || r.errors.length) return;
  if (!r.total && !q) { box.replaceChildren(el("p", { class: "hint" }, S.fx?.pool ? "Nothing seen so far is being thrown out." : "Fills in after the next scan. It lists every title the scan saw and didn't keep.")); return; }
  box.replaceChildren(el("p", { class: "hint" }, q ? `${plural(r.matching, "title")} found.` : `${plural(r.total, "posting")} not kept. These are the ones that share a word with your search terms. Click one to see why.`),
    el("ul", { class: "lost" }, ...r.titles.map((t) => el("li", {}, el("button", { type: "button", class: "text", on: { click: () => { $("#try").value = t.title; tryTitle(); $("#try").focus(); } } }, t.title), el("small", {}, `${n$(t.count)}${t.dropped_by.length ? `, thrown out by “${t.dropped_by[0]}”` : ""}`)))));
}

/* ---------- saving ---------- */
const typedLeft = () => [...S.typed].filter(([k, v]) => v.trim() && k !== "newcat");
function drawBar() {
  const on = dirty() || typedLeft().length > 0, t = $("#save-text"); $("#savebar").hidden = !on && !S.conflict; $("#set-dot").hidden = !dirty();
  $("#set-undo").disabled = !S.undo.length; $("#set-save").disabled = S.busy; $("#set-save").textContent = S.conflict ? "Save mine over it" : "Save changes"; $("#set-discard").textContent = S.conflict ? "Use the newer version" : "Discard all";
  t.textContent = S.conflict ? "These settings were saved somewhere else after you started editing." : S.fx?.errors.length && dirty() ? S.fx.errors[0].message : dirty() ? "Unsaved changes" : "You have typed something that isn't added yet";
}
async function saveDraft() {
  if (S.busy) return;
  for (const [k, v] of typedLeft()) { const b = document.querySelector(`#view-settings [data-key="${CSS.escape(k)}"]`)?.closest(".addline")?.querySelector("button"); if (b) b.click(); else S.typed.delete(k); }  // text typed but not added yet
  if (typedLeft().length) { toast("One of the phrases you typed can't be added. See the note under it."); return; }
  if (!dirty()) { drawBar(); return; }
  S.busy = true; drawBar(); const was = S.saved;
  try {
    const r = await api("/api/filters", { doc: S.draft, base_rev: S.conflict ? S.rev : S.base });
    take(r); S.draft = copy(r.doc); S.base = r.rev; S.undo = []; S.conflict = false; keep();
    for (const c of r.doc.categories) { const o = catOf(was, c.id); if (o && o.shown !== c.shown) f.cat = c.shown ? [...new Set([...f.cat, c.id])] : f.cat.filter((x) => x !== c.id); }
    save("filters", f);
    const go = (text, scope) => el("button", { type: "button", class: "primary", on: { click: () => { S.done = null; startScan(scope); drawFx(); } } }, text), done = [];
    if (r.added || r.removed) done.push(`${plural(r.added, "job")} added, ${n$(r.removed)} removed.`);
    if (r.scanning) done.push("A scan is running. Companies it hasn't reached yet will use these settings.");
    else if (r.rescan) done.push("Scan again to use the new search terms.", go("Scan all 500", "all"));
    else if (r.details) done.push("The added jobs haven't been opened yet, so some show no work mode.", go("Read their descriptions", "details"));
    S.done = done; drawEditor(); check(0); await refresh();
  } catch (e) {
    if (e.status === 409) { S.conflict = true; take(await api("/api/filters")); }
    else if (e.status === 422) S.fx = { errors: e.data.errors };
    else toast(`Not saved. ${e.message}`);
  } finally { S.busy = false; paint(); }
}
$("#set-save").addEventListener("click", saveDraft);

/* ---------- new types of work that came with an update ---------- */
const listOf = (xs) => (xs.length < 2 ? xs.join("") : `${xs.slice(0, -1).join(", ")} and ${xs.at(-1)}`);
let offered = "";
async function drawOffer() {
  const box = $("#offer"); let n; try { n = await api("/api/filters/new"); } catch { return; }
  if (JSON.stringify(n) === offered) return; offered = JSON.stringify(n);  // nothing changed, so leave the buttons (and the cursor) alone
  box.hidden = !n.types.length && !n.terms.length; if (box.hidden) { box.replaceChildren(); return; }
  const terms = `the search ${n.terms.length === 1 ? "term" : "terms"} ${listOf(n.terms.map((t) => `“${t}”`))}`;
  const what = n.types.length ? `the ${n.types.length === 1 ? "type" : "types"} of work ${listOf(n.types)}${n.terms.length ? `, with ${terms}` : ""}` : terms;
  const button = (text, add, cls) => el("button", { type: "button", class: cls, on: { click: () => answerOffer(add) } }, text);
  box.replaceChildren(el("p", {}, el("b", {}, "New in this version: "), `${what}. Adding ${n.types.length + n.terms.length === 1 ? "it" : "them"} changes nothing else in your settings.`), button("Add to my settings", true, "primary"), button("No thanks", false, null));
}
async function answerOffer(add) {
  if (S.busy) return;  // a save is on its way
  const box = $("#offer"); for (const b of box.querySelectorAll("button")) { b.disabled = true; if (add && b.classList.contains("primary")) b.textContent = "Adding, this takes a few seconds…"; }
  S.busy = true; if (S.draft) drawBar();  // nothing can be saved over it meanwhile
  try {
    const r = await api("/api/filters/new", { add });
    // Unsaved edits, on screen or kept from an earlier visit, get the additions too. Otherwise saving them would take these out again.
    const join = (d) => {
      const at = d.categories.findIndex((c) => c.catch_all); d.categories.splice(at < 0 ? d.categories.length : at, 0, ...copy(r.types.filter((c) => !catOf(d, c.id))));
      d.search.terms.push(...copy(r.new_terms.filter((t) => !d.search.terms.some((x) => x.term.toLowerCase() === t.term.toLowerCase()))));
    };
    const kept = load("draft", null);
    if (S.draft && dirty() && S.base === r.was) { join(S.draft); S.undo = []; S.base = r.rev; S.wrote = { rev: S.base, doc: copy(S.draft) }; save("draft", S.wrote); }
    else if (!S.draft && kept?.doc && kept.rev === r.was) { join(kept.doc); save("draft", { ...kept, rev: r.rev }); }
    await refresh(); if (S.draft) { S.undo = []; if (!$("#view-settings").hidden) await openSettings(); }
    toast(!add ? "Okay. “Use defaults” in Search settings still has them." : `Added.${r.added ? ` ${plural(r.added, "more job")} from earlier scans.` : ""}${r.rescan ? r.scanning ? " A scan is running. Companies it hasn't reached yet will use the new search terms." : " Scan again to use the new search terms." : ""}`);
  } catch (e) { toast(e.message); } finally { S.busy = false; if (S.draft) drawBar(); }
  offered = ""; await drawOffer();
}

/* ---------- reset everything ---------- */
$("#reset-all").addEventListener("click", () => { $("#reset-lists").checked = false; $("#reset-err").textContent = ""; $("#reset-dlg").showModal(); $("#reset-cancel").focus(); });
$("#reset-cancel").addEventListener("click", () => $("#reset-dlg").close());
$("#reset-dlg form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const go = $("#reset-go"); go.disabled = true;
  try {
    const r = await api("/api/settings/reset", { lists: $("#reset-lists").checked });
    $("#reset-dlg").close();
    Object.assign(S, { draft: null, undo: [], conflict: false, done: null, wrote: null }); S.typed.clear(); S.notes.clear(); save("draft", null);
    showAdvanced(false); listEdit = null;
    await openSettings(); await refresh(); drawLists(); drawGeneral(); drawSchedule();
    toast(`All settings reset.${r.added || r.removed ? ` ${plural(r.added, "job")} added, ${n$(r.removed)} removed.` : ""}${r.rescan ? " Scan again to use the default search terms." : ""}`);
  } catch (err) { $("#reset-err").textContent = err.message; } finally { go.disabled = false; }
});
$("#set-undo").addEventListener("click", () => { if (S.undo.length) { S.draft = JSON.parse(S.undo.pop()); S.notes.clear(); settled(); } });
$("#set-discard").addEventListener("click", () => { S.undo.push(JSON.stringify(S.draft)); S.draft = copy(S.saved); S.base = S.rev; S.conflict = false; S.typed.clear(); S.notes.clear(); settled(); toast("Changes discarded."); });
let tryTimer, lostTimer;
$("#try").addEventListener("input", () => { clearTimeout(tryTimer); tryTimer = setTimeout(tryTitle, 180); });
$("#lost-q").addEventListener("input", () => { clearTimeout(lostTimer); lostTimer = setTimeout(drawLost, 250); });
{ const d = load("draft", null); if (d && d.doc) $("#set-dot").hidden = false; }
