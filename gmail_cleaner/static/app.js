"use strict";
// Gmail Cleaner page. Everything from the mailbox is inserted as text (textContent), never as HTML.
// The page's CSP forbids inline styles and scripts: sizes and colours are set through CSSOM (element.style).

const TOKEN = document.querySelector('meta[name="gc-token"]').content;
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const UI = JSON.parse(localStorage.getItem("gc-ui") || "{}");  // remembered filters, sort, group-by, tab
const saveUI = (patch) => { Object.assign(UI, patch); localStorage.setItem("gc-ui", JSON.stringify(UI)); };
const S = {
  status: null, senders: [], domains: [], selected: new Set(), folders: [], open: new Set(), groupBy: UI.groupBy || "sender",
  tab: "wins", ai: "local", aiSettings: null, allSenders: null, wins: [], winOpen: new Set(), winOut: new Map(), loaded: false,
  fl: { spec: {}, tog: {}, sort: UI.flSort || "date_desc", offset: 0, sel: new Set(), all: false, res: null, timer: null, seq: 0 },
  lg: { rows: [], sel: new Set() },
};
const PAGE = 100;

function h(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v === true) e.setAttribute(k, "");
    else e.setAttribute(k, v);
  }
  for (const k of kids.flat()) if (k != null && k !== false) e.append(k instanceof Node ? k : String(k));
  return e;
}
// replaceChildren, skipping null / false (which replaceChildren would print as text)
const fill = (el, ...kids) => el.replaceChildren(...kids.flat().filter((k) => k != null && k !== false));
const SVG = "http://www.w3.org/2000/svg";
function icon(name, cls = "") {
  const s = document.createElementNS(SVG, "svg");
  s.setAttribute("class", "i " + cls);
  s.setAttribute("aria-hidden", "true");
  const u = document.createElementNS(SVG, "use");
  u.setAttribute("href", "#i-" + name);
  s.append(u);
  return s;
}
// an icon-only button: the label is both the tooltip and the accessible name
const ib = (name, label, onclick, cls = "") => h("button", { class: "icon-btn " + cls, title: label, "aria-label": label, type: "button", onclick }, icon(name));
const ext = (href, text, title) => h("a", { href, target: "_blank", rel: "noopener noreferrer", title: title || null }, text);

const fmtN = (n) => Number(n || 0).toLocaleString();
const plural = (n, word, many = word + "s") => `${fmtN(n)} ${n === 1 ? word : many}`;
function fmtSize(b) {
  b = Number(b || 0);
  if (b >= 1e9) return (b / 1e9).toFixed(1) + " GB";
  if (b >= 1e6) return (b / 1e6).toFixed(1) + " MB";
  if (b >= 1e3) return Math.round(b / 1e3) + " KB";
  return b + " B";
}
function fmtDate(t) {
  if (!t) return "";
  const d = new Date(t * 1000), days = (Date.now() - d) / 864e5;
  if (days < 1) return "today";
  if (days < 2) return "yesterday";
  if (days < 45) return Math.floor(days) + " days ago";
  return d.toLocaleDateString(undefined, { year: "numeric", month: "short" });
}
function fmtAgo(t) {
  if (!t) return "never";
  const s = Date.now() / 1000 - t;
  if (s < 60) return "just now";
  if (s < 3600) return Math.floor(s / 60) + " min ago";
  if (s < 86400) return Math.floor(s / 3600) + " h ago";
  if (s < 86400 * 30) return plural(Math.floor(s / 86400), "day") + " ago";
  return new Date(t * 1000).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}
const exact = (t) => (t ? new Date(t * 1000).toLocaleString() : "");
function hue(s) { let x = 0; for (const c of s || "") x = (x * 31 + c.charCodeAt(0)) >>> 0; return x % 360; }
function initials(name, addr) {
  const words = (name || "").replace(/[^\p{L}\p{N} ]/gu, " ").trim().split(/\s+/).filter(Boolean);
  if (words.length >= 2) return (words[0][0] + words[1][0]).toUpperCase();
  if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
  return (addr || "?").slice(0, 2).toUpperCase();
}
function avatar(name, addr, domain) {
  const a = h("span", { class: "avatar", "aria-hidden": "true" }, initials(name, addr));
  a.style.background = `hsl(${hue(domain || (addr || "").split("@")[1])} 42% 42%)`;  // coloured by the domain
  return a;
}

async function api(path, body) {
  const r = await fetch("/api/" + path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "X-GC-Token": TOKEN, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const j = await r.json().catch(() => ({ error: r.status + " " + r.statusText }));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
async function download(path, body, fallback) {
  const r = await fetch("/api/" + path, { method: body ? "POST" : "GET", headers: { "X-GC-Token": TOKEN, "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined });
  if (!r.ok) return toast("Export failed: " + ((await r.json().catch(() => ({}))).error || r.status));
  const name = (r.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/)?.[1] || fallback;
  const url = URL.createObjectURL(await r.blob());
  const a = h("a", { href: url, download: name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

// ---------- toasts: bottom right, with Undo when there's something to undo ----------
function toast(msg, action) {
  const box = $("#toasts");
  const t = h("div", { class: "toast" }, h("span", {}, msg));
  const close = () => { t.classList.add("out"); setTimeout(() => t.remove(), 200); };
  if (action) t.append(h("button", { type: "button", onclick: () => { close(); action.fn(); } }, action.label));
  t.append(h("button", { type: "button", class: "x", "aria-label": "Dismiss", onclick: close }, "×"));
  box.append(t);
  while (box.children.length > 3) box.firstChild.remove();
  setTimeout(close, action ? 9000 : 4500);
}

// ---------- background jobs: several at once, a thin bar each at the top, and a tray ----------
const JOBS = { list: [], waiting: new Map(), timer: null, dismissed: new Set(), seen: new Set() };
const live = (j) => j.status === "running" || j.status === "queued";

// Start a job and wait for it (other jobs keep running, and the page stays usable meanwhile).
async function runJob(start) {
  let job;
  try { job = await start; } catch (e) { toast(e.message); return null; }
  const done = new Promise((resolve) => JOBS.waiting.set(job.id, resolve));
  JOBS.list = JOBS.list.filter((j) => j.id !== job.id).concat(job);
  renderJobs();
  pollJobs();
  job = await done;
  if (job.status === "error") return null;  // the tray shows the message until dismissed
  return job.result;
}

async function pollJobs() {
  clearTimeout(JOBS.timer);
  try { JOBS.list = (await api("jobs")).jobs; } catch (e) { /* keep the last view; try again */ }
  let finishedNow = false;
  for (const j of JOBS.list) {
    if (!live(j) && JOBS.waiting.has(j.id)) { JOBS.waiting.get(j.id)(j); JOBS.waiting.delete(j.id); }
    if (!live(j) && !JOBS.seen.has(j.id)) { JOBS.seen.add(j.id); finishedNow = true; if (j.status === "done") fadeLater(j.id); }
  }
  renderJobs();
  if (finishedNow && S.loaded) refreshAll();  // views refresh once a job finishes
  if (JOBS.list.some(live) || JOBS.waiting.size) JOBS.timer = setTimeout(pollJobs, 700);
}

function fadeLater(id) {
  setTimeout(() => { JOBS.dismissed.add(id); renderJobs(); }, 4500);
}

function jobMeta(j) {
  if (j.status === "queued") return "queued";
  if (j.status === "error") return "failed";
  if (j.status === "done") return j.total ? `${fmtN(j.total)} done` : "done";
  if (j.total) return `${fmtN(j.done)} of ${fmtN(j.total)} · ${j.percent ?? 0}%`;
  return j.done ? `${fmtN(j.done)} so far` : "working…";
}

function renderJobs() {
  const shown = JOBS.list.filter((j) => !JOBS.dismissed.has(j.id) && (live(j) || JOBS.seen.has(j.id) || j.status !== "done"));
  // the thin bars: one per job still working, stacked at the very top
  // reuse each job's bar element, so the width animates smoothly from poll to poll
  const bars = $("#topbars");
  const keep = new Set(JOBS.list.filter(live).map((j) => j.id));
  for (const el of [...bars.children]) {
    if (keep.has(el.dataset.id) || el.classList.contains("finishing")) continue;
    el.classList.remove("indeterminate");
    el.classList.add("finishing");  // run to the end, then fade out
    el.firstChild.style.width = "100%";
    setTimeout(() => el.remove(), 700);
  }
  for (const j of JOBS.list.filter(live)) {
    let el = bars.querySelector(`[data-id="${j.id}"]`);
    if (!el) { el = h("div", { class: "tb", "data-id": j.id }, h("i")); bars.append(el); }
    el.classList.toggle("indeterminate", j.percent == null);
    el.firstChild.style.width = j.percent == null ? "" : Math.max(2, j.percent) + "%"; // CSSOM: allowed by the CSP
  }
  $("#jobtray").replaceChildren(...shown.map((j) =>
    h("div", { class: `jt ${j.status}`, title: j.message || j.label },
      h("span", { class: "jt-dot" }),
      h("span", { class: "jt-label" }, j.label),
      h("span", { class: "jt-meta" }, jobMeta(j)),
      j.status === "error" ? h("span", { class: "jt-err" }, j.message) : null,
      live(j) ? null : h("button", { class: "jt-x", "aria-label": "Dismiss", onclick: () => { JOBS.dismissed.add(j.id); renderJobs(); } }, "×"))));
  const busy = JOBS.list.some((j) => live(j) && j.kind === "sync");
  $("#sync-btn").disabled = busy;
  $("#sync-btn span").textContent = busy ? "Syncing…" : "Sync now";
}

// ---------- dialog: one shared confirm / preview dialog (Esc closes it) ----------
// resolves with the dialog's returnValue: "ok", "cancel", "" (Esc) or whatever closeDlg() was given
function askRaw(title, body, okText = "Confirm", danger = false) {
  const dlg = $("#dlg");
  if (dlg.open) dlg.close("cancel");
  $("#dlg-title").textContent = title;
  $("#dlg-body").replaceChildren(...[body].flat(Infinity).filter((x) => x != null && x !== false));
  const ok = $("#dlg-ok");
  ok.textContent = okText || "";
  ok.className = "btn " + (danger ? "danger" : "primary");
  ok.classList.toggle("hidden", !okText);
  $("#dlg-cancel").textContent = okText ? "Cancel" : "Close";
  return new Promise((resolve) => {
    dlg.onclose = () => resolve(dlg.returnValue);
    dlg.returnValue = "";
    dlg.showModal();
    const first = $("input:not([type=checkbox]), select", dlg);
    if (first) first.focus();
    else if (okText) ok.focus();
  });
}
const ask = async (...a) => (await askRaw(...a)) === "ok";
const closeDlg = (value) => $("#dlg").close(value);

// ---------- status, overview, account ----------
async function refreshStatus() {
  S.status = await api("status");
  const st = S.status;
  $("#who").textContent = st.me;
  $("#acct-avatar").textContent = initials("", st.me);
  $("#demo-banner").classList.toggle("hidden", !st.demo);
  renderLastSync();
  const o = st.overview;
  const cards = [["mail", "Messages", fmtN(o.n), "big"], ["drive", "Space used", fmtSize(o.size), "big"], ["mail", "Unread", fmtN(o.unread)],
    ["inbox", "In the inbox", fmtN(o.inbox)], ["users", "Senders", fmtN(o.senders)], ["bell-off", "From mailing lists", fmtN(o.subscriptions)]];
  $("#overview").replaceChildren(...cards.map(([ic, k, v, big]) => h("div", { class: "card" + (big ? " big" : "") },
    h("div", { class: "k" }, icon(ic), k), h("div", { class: "v" }, v))));
  renderAiToggle();
}
function renderLastSync() {
  const t = S.status && S.status.last_sync;
  const el = $("#last-sync");
  el.textContent = "Last synced: " + fmtAgo(t);
  el.title = exact(t);
}

async function loadAccounts() {
  let a;
  try { a = await api("accounts"); } catch (e) { return; }
  const btn = $("#acct-btn"), menu = $("#acct-menu");
  btn.disabled = !!a.demo;  // the demo has a single, fake account: no switcher
  btn.setAttribute("aria-label", a.demo ? `Demo account ${a.current}` : `Account ${a.current}: switch or sign out`);
  if (a.demo) { menu.classList.add("hidden"); return; }
  const others = (a.accounts || []).filter((x) => x.email !== a.current);
  menu.replaceChildren(
    h("div", { class: "cur" }, "Signed in as " + a.current),
    others.map((x) => h("button", { role: "menuitem", type: "button", onclick: () => switchAccount(x.email) }, icon("user"), x.email)),
    h("div", { class: "sep" }),
    h("button", { role: "menuitem", type: "button", onclick: addAccount }, icon("plus"), "Add another account"),
    h("button", { role: "menuitem", type: "button", onclick: () => signOut(a.current) }, icon("logout"), "Sign out of this account"));
}
function toggleAcctMenu(open) {
  const menu = $("#acct-menu"), btn = $("#acct-btn");
  if (btn.disabled) open = false;
  open = open ?? menu.classList.contains("hidden");
  menu.classList.toggle("hidden", !open);
  btn.setAttribute("aria-expanded", String(open));
  if (open) $("button", menu)?.focus();
}
async function switchAccount(email) {
  toggleAcctMenu(false);
  try { await api("accounts/switch", { email }); location.reload(); } catch (e) { toast(e.message); }
}
async function addAccount() {
  toggleAcctMenu(false);
  const r = await runJob(api("accounts/add", {}));
  if (r && r.email) { toast(`Added ${r.email}`, { label: "Switch to it", fn: () => switchAccount(r.email) }); loadAccounts(); }
}
async function signOut(email) {
  toggleAcctMenu(false);
  if (!(await ask("Sign out?", [h("p", {}, `Sign ${email} out of Gmail Cleaner? Its saved sign-in is removed from this machine; the local cache is kept.`)], "Sign out", true))) return;
  try {
    const r = await api("accounts/remove", { email });
    if (r.signed_out) toast("Signed out. Run gmail-cleaner again to sign in.");
    else location.reload();
  } catch (e) { toast(e.message); }
}

async function sync(full = false) {
  const r = await runJob(api("sync", { full }));
  if (r) toast(r.fetched !== undefined ? `Synced: ${fmtN(r.listed)} messages, ${fmtN(r.fetched)} new` : `Synced: ${r.added} new, ${r.removed} gone, ${r.relabelled} changed`);
}

// ---------- skeletons ----------
const skelRows = (cols, n = 6) => Array.from({ length: n }, () => h("tr", {}, Array.from({ length: cols }, (_, i) =>
  h("td", {}, h("span", { class: "skel " + ["w20", "w80", "w40", "w60"][i % 4] })))));
function showSkeletons() {
  $("#wins").replaceChildren(...Array.from({ length: 4 }, () => h("div", { class: "skel skel-card" })));
  $("#overview").replaceChildren(...Array.from({ length: 6 }, (_, i) => h("div", { class: "card skeleton" + (i < 2 ? " big" : "") },
    h("span", { class: "skel w40" }), h("p", {}), h("span", { class: "skel w60" }))));
  $("#senders-table tbody").replaceChildren(...skelRows(8));
}

// ---------- senders ----------
function senderQuery() {
  return new URLSearchParams({ search: $("#f-search").value, sort: $("#f-sort").value, min_count: $("#f-min").value || 1,
    older_than_days: $("#f-older").value || 0, subscriptions_only: $("#f-subs").checked ? 1 : 0 }).toString();
}
async function loadSenders() {
  S.senders = (await api("senders?" + senderQuery())).senders;
  const known = new Set(S.senders.map((s) => s.from_addr));
  for (const s of [...S.selected]) if (!known.has(s)) S.selected.delete(s);
  renderSenders();
}
const pill = (kind, text, title) => h("span", { class: `pill ${kind}`, title: title || null }, text);
function unsubLinks(url, mailto) {
  if (url) return ext(url, "Unsubscribe ↗", "Open their unsubscribe page in a new tab");
  if (mailto) return ext(mailto, "Unsubscribe by email ↗", "Write the unsubscribe email in your mail app");
  return null;
}
function meter(rate) {
  const m = h("span", { class: "meter" + (rate < 0.25 ? " low" : "") }, h("i"));
  m.firstChild.style.width = Math.round(rate * 100) + "%";
  return m;
}
function renderSenders() {
  const tb = $("#senders-table tbody");
  const rows = [];
  for (const s of S.senders) {
    const sel = S.selected.has(s.from_addr);
    const pct = Math.round(s.read_rate * 100);
    const u = unsubLinks(s.unsub_url, s.unsub_mailto);
    rows.push(h("tr", { class: "sender" + (sel ? " sel" : ""), "data-addr": s.from_addr, onclick: (e) => { if (!e.target.closest("input,button,a")) toggleDetail(s.from_addr); } },
      h("td", { class: "cb" }, h("input", { type: "checkbox", checked: sel, "aria-label": "Select " + s.from_addr,
        onchange: (e) => { e.target.checked ? S.selected.add(s.from_addr) : S.selected.delete(s.from_addr); e.target.closest("tr").classList.toggle("sel", e.target.checked); renderBulk(); } })),
      h("td", {}, h("div", { class: "who" }, avatar(s.name, s.from_addr, s.domain),
        h("div", { class: "who-text" }, h("div", { class: "name" }, s.name || s.from_addr, s.protected ? icon("shield", "lock") : null),
          h("div", { class: "addr" }, s.from_addr), h("div", { class: "addr" }, gmailLink(s.gmail_url))))),
      h("td", { class: "r" }, fmtN(s.n), s.inbox ? h("div", { class: "addr" }, fmtN(s.inbox) + " in inbox") : null),
      h("td", {}, h("span", { class: "opened", title: `You opened ${pct}% of their emails` }, meter(s.read_rate), pct + "%")),
      h("td", { class: "r" }, fmtSize(s.size)),
      h("td", { class: "when" }, fmtDate(s.newest)),
      h("td", {}, pill(s.suggestion, s.suggestion, s.why), s.ai ? pill("ai", "AI: " + s.ai.suggestion, "From the " + (s.ai.model || "AI") + " model") : null,
        h("div", { class: "why" + (s.ai ? " ai" : "") }, s.ai ? s.ai.summary : s.why)),
      h("td", { class: "row-actions" },
        u ? h("span", { class: "unsub-link" }, u) : null,
        ib("eye", "View their emails", () => openFilter({ from: s.from_addr })),
        ib("archive", "Archive", () => act("archive", [s.from_addr])),
        ib("move", "Move to a folder…", () => moveDialog({ senders: [s.from_addr] })),
        s.has_unsubscribe ? ib("bell-off", "Unsubscribe in one click", () => unsubscribe(s.from_addr)) : null,
        ib("trash", "Move to Trash", () => act("trash", [s.from_addr]), "danger"))));
    if (S.open.has(s.from_addr)) rows.push(h("tr", { class: "detail", "data-detail": s.from_addr }, h("td", { colspan: 8 }, h("span", { class: "skel w40" }))));
  }
  tb.replaceChildren(...rows);
  for (const a of S.open) fillDetail(a);
  $("#senders-empty").classList.toggle("hidden", S.senders.length > 0);
  $("#sel-all").checked = S.senders.length > 0 && S.senders.every((s) => S.selected.has(s.from_addr));
  renderBulk();
}
function toggleDetail(addr) { S.open.has(addr) ? S.open.delete(addr) : S.open.add(addr); renderSenders(); }
const SOURCE = { history: ["history", "From your filing"], rule: ["rule", "Your rule"], ai: ["ai", "AI"], "rules-of-thumb": ["", "Suggested"] };
function sourcePill(src) { const [cls, text] = SOURCE[src] || ["", src || ""]; return text ? pill(cls, text) : null; }
function labelBadges(m) {
  return [m.unread ? h("span", { class: "badge unread" }, "unread") : null, m.starred ? h("span", { class: "badge starred" }, "starred") : null,
    m.important ? h("span", { class: "badge important" }, "important") : null];
}
// a list of emails: subject, badges, date and size, Open in Gmail, and (optionally) per-email Archive / Trash
function mailList(msgs, { actions = false, from = false } = {}) {
  return h("ul", { class: "mails" }, msgs.map((m) => h("li", {},
    h("div", { class: "subj-wrap" }, h("div", { class: "subj" + (m.unread ? " unread" : "") }, m.subject || "(no subject)"),
      from ? h("div", { class: "from" }, m.from_name ? `${m.from_name} <${m.from_addr}>` : m.from_addr) : null),
    h("span", { class: "meta" }, labelBadges(m), fmtDate(m.date), m.size ? " · " + fmtSize(m.size) : ""),
    h("span", { class: "acts" },
      m.gmail_url ? h("a", { class: "icon-btn gmail-link", href: m.gmail_url, target: "_blank", rel: "noopener noreferrer", title: "Open in Gmail", "aria-label": "Open in Gmail" }, icon("external")) : null,
      actions ? ib("archive", "Archive this email", () => planApply({ kind: "archive", target: { ids: [m.id] } })) : null,
      actions ? ib("trash", "Trash this email", () => planApply({ kind: "trash", target: { ids: [m.id] } }), "danger") : null))));
}
async function fillDetail(addr) {
  const d = await api("sender?addr=" + encodeURIComponent(addr));
  const cell = $(`tr[data-detail="${CSS.escape(addr)}"] td`);
  if (!cell) return;
  const rec = d.recommendation;
  cell.replaceChildren(h("div", { class: "detail-grid" },
    rec ? h("div", { class: "suggest" }, icon("folder"), h("span", {}, "Suggested folder: ", h("b", {}, rec.folder)), sourcePill(rec.source),
      h("span", { class: "muted small" }, rec.reason), h("span", { class: "spacer" }),
      h("button", { class: "btn sm primary", type: "button", onclick: () => planApply({ kind: "move", target: { senders: [addr] }, label: rec.folder }) }, "Move to " + rec.folder)) : null,
    d.messages.length ? mailList(d.messages, { actions: true }) : h("p", { class: "muted" }, "No emails from them in the cache."),
    h("div", { class: "row" },
      h("button", { class: "btn sm", type: "button", onclick: () => act("read", [addr]) }, "Mark all read"),
      h("button", { class: "btn sm", type: "button", onclick: () => labelDialog({ senders: [addr] }) }, "Label…"),
      h("button", { class: "btn sm", type: "button", onclick: () => filterDialog(addr) }, "Skip inbox from now on…"),
      h("button", { class: "btn sm", type: "button", onclick: () => protect(addr, !d.protected) }, d.protected ? "Unprotect" : "Protect"),
      h("button", { class: "btn sm", type: "button", onclick: () => { showTab("rules"); $("#r-pattern").value = addr; $("#r-pattern").focus(); } }, "Make a rule…"),
      h("button", { class: "btn sm ghost", type: "button", onclick: () => openFilter({ from: addr }) }, "View all in Filter"),
      d.messages.length >= 50 ? h("span", { class: "muted small" }, "Showing the 50 most recent") : null)));
}

// ---------- the bulk bar: one bar for every page with ticked rows ----------
function selection() {
  if (S.tab === "filter") {
    const n = S.fl.all ? (S.fl.res ? S.fl.res.total : 0) : S.fl.sel.size;
    return { n, noun: "email", target: S.fl.all ? { filter: S.fl.spec } : { ids: [...S.fl.sel] } };
  }
  if (S.tab === "largest") return { n: S.lg.sel.size, noun: "email", target: { ids: [...S.lg.sel] } };
  if (S.tab === "senders" && S.groupBy === "sender") return { n: S.selected.size, noun: "sender", target: { senders: [...S.selected] } };
  return { n: 0 };
}
function renderBulk() {
  const s = selection();
  const bar = $("#bulk");
  bar.classList.toggle("show", s.n > 0);
  bar.setAttribute("aria-hidden", String(!s.n));
  $$("button", bar).forEach((b) => { b.tabIndex = s.n ? 0 : -1; });
  if (s.n) $("#bulk-count").textContent = `${plural(s.n, s.noun)} selected`;
}
function clearSelection() {
  S.selected.clear(); S.fl.sel.clear(); S.fl.all = false; S.lg.sel.clear();
}

// ---------- plan → preview (with what's left alone) → apply ----------
function gmailLink(url) {
  return url ? h("a", { class: "gmail-link", href: url, target: "_blank", rel: "noopener noreferrer", title: "Open these emails in Gmail" }, "Open in Gmail ↗") : null;
}

async function unsubscribeMany(senders) {
  // one job, with a progress bar: one-click where the sender supports it; the rest are listed with their link
  return (await runJob(api("unsubscribe_many", { senders }))) || { done: 0, failed: senders.length, manual: [] };
}

function showUnsubscribeResults(res) {
  if (!res.manual.length) return;
  askRaw("Finish unsubscribing", [h("p", {}, `${res.done} unsubscribed in one click. These need you to confirm on their side:`),
    h("ul", { class: "plan-notes" }, res.manual.map((m) => h("li", {}, m.s + ": ",
      m.url ? ext(m.url, "open their unsubscribe page ↗") : m.mailto ? ext(m.mailto, "unsubscribe by email ↗") : (m.error || "no link"))))], null);
}

const SKIP_NOTES = {
  starred: "Starred emails are never changed: that's what the star is for.",
  important: "Gmail marked these important.",
  "people you write to": "You've written to these senders, so their mail is kept.",
  protected: "You protected these senders.",
  "your own sent mail": "Mail you sent yourself is kept.",
};
// "N left alone — show": one line per reason; each expands to the emails themselves
function leftAlonePanel(p, body) {
  const reasons = Object.entries(p.skipped || {}).filter(([, n]) => n);
  if (!reasons.length) return null;
  const total = reasons.reduce((a, [, n]) => a + n, 0);
  const rows = h("div", { class: "la-rows hidden" }, reasons.map(([why, n]) => {
    const list = h("div", {});
    let open = false;
    const show = h("button", { class: "linkish", type: "button", onclick: async () => {
      open = !open;
      show.textContent = open ? "Hide" : "Show emails";
      if (!open) return list.replaceChildren();
      list.replaceChildren(h("span", { class: "skel w60" }));
      try {
        const r = await api(`skipped?plan_id=${encodeURIComponent(p.plan_id)}&reason=${encodeURIComponent(why)}`);
        fill(list, mailList(r.messages, { from: true }), r.total > r.messages.length ? h("p", { class: "muted small" }, `Showing ${fmtN(r.messages.length)} of ${fmtN(r.total)}`) : null);
      } catch (e) { list.replaceChildren(h("p", { class: "muted small" }, e.message)); }
    } }, "Show emails");
    const include = why === "important" ? h("label", { class: "check small" },
      h("input", { type: "checkbox", id: "dlg-include", onchange: () => closeDlg("replan") }), "Include these too") : null;
    return h("div", { class: "la-row", "data-reason": why },
      h("div", { class: "la-line" }, h("span", {}, h("b", {}, fmtN(n)), ` ${why}`), include, show),
      h("div", { class: "note-txt" }, SKIP_NOTES[why] || ""), list);
  }));
  const toggle = h("button", { class: "linkish", type: "button", id: "dlg-left-alone", "aria-expanded": "false", onclick: () => {
    const hidden = rows.classList.toggle("hidden");
    toggle.textContent = hidden ? "show" : "hide";
    toggle.setAttribute("aria-expanded", String(!hidden));
  } }, "show");
  return h("div", { class: "left-alone" }, h("div", { class: "la-head" }, icon("shield"), `${plural(total, "email")} left alone`, " — ", toggle), rows);
}

async function planApply(body, opts = {}) {
  let p;
  try { p = await api("plan", body); } catch (e) { return toast(e.message); }
  const unsub = opts.unsubscribe && opts.unsubscribe.length
    ? h("input", { type: "checkbox", checked: true, id: "dlg-unsub" }) : null;
  const who = (p.senders || []).filter((s) => !s.startsWith("search:") && !(p.refused || {})[s]);
  const refused = Object.entries(p.refused || {}).map(([w, why]) => `${w}: ${why}`);
  const danger = p.kind === "trash";
  const res = await askRaw(p.count ? "Preview" : "Nothing to change",
    [h("div", { class: "plan-count" }, fmtN(p.count), h("small", {}, p.count === 1 ? "email" : "emails")), h("p", { class: "plan-desc" }, p.description),
      who.length > 1 ? h("p", { class: "muted small" }, "From: " + who.slice(0, 8).join(", ") + (who.length > 8 ? ` and ${who.length - 8} more` : "")) : null,
      refused.length ? h("ul", { class: "plan-notes" }, refused.map((n) => h("li", {}, n))) : null,
      body.include_important ? h("p", { class: "muted small" }, "Important emails are included. Starred emails always stay excluded.",
        " ", h("button", { class: "linkish", type: "button", onclick: () => closeDlg("replan") }, "Leave important ones alone")) : null,
      leftAlonePanel(p, body),
      danger && p.count ? h("p", { class: "muted small" }, "They go to Gmail's Trash and can be restored for 30 days, or undone from History.") : null,
      unsub ? h("label", { class: "check unsub-opt" }, unsub, `Also unsubscribe from these ${opts.unsubscribe.length} list${opts.unsubscribe.length === 1 ? "" : "s"} first (can't be undone)`) : null],
    p.count || unsub ? (danger ? "Move to Trash" : "Apply") : null, danger);
  if (res === "replan") return planApply({ ...body, include_important: !body.include_important }, opts);
  if (res !== "ok") return;
  let unsubRes = null;
  if (unsub && unsub.checked) unsubRes = await unsubscribeMany(opts.unsubscribe);
  const r = p.count ? await runJob(api("apply", { plan_id: p.plan_id })) : null;
  const parts = [];
  if (unsubRes) parts.push(`unsubscribed from ${unsubRes.done}`);
  if (r) parts.push(`${plural(r.changed, "email")} done`);
  if (parts.length) toast("Done: " + parts.join(", "), r && r.action_id ? { label: "Undo", fn: () => undo(r.action_id) } : null);
  if (unsubRes) showUnsubscribeResults(unsubRes);
  clearSelection();
  renderBulk();
}
const act = (kind, senders, extra = {}) => planApply({ kind, target: { senders }, ...extra });

function sourceSelect(id, value = "inbox") {
  const sel = h("select", { id }, h("option", { value: "inbox" }, "The inbox"), h("option", { value: "all" }, "All mail (out of every other folder)"),
    S.folders.map((f) => h("option", { value: f.id }, "Folder: " + f.name)));
  sel.value = value;
  return sel;
}
async function moveDialog(target) {
  await loadFolders();
  const to = h("input", { list: "folder-list", placeholder: "Shopping/Amazon", required: true });
  const src = sourceSelect("dlg-src");
  const imp = h("input", { type: "checkbox" });
  const ok = await ask("Move to a folder", [h("label", {}, "To folder", to), h("label", {}, "From", src),
    h("label", { class: "check" }, imp, "Include mail Gmail marked important")], "Preview");
  if (ok && to.value.trim()) planApply({ kind: "move", target, label: to.value.trim(), source: src.value, include_important: imp.checked });
}
async function labelDialog(target) {
  await loadFolders();
  const to = h("input", { list: "folder-list", placeholder: "Receipts" });
  if (await ask("Add a label", [h("label", {}, "Label", to), h("p", { class: "muted small" }, "The mail stays where it is (inbox included).")], "Preview") && to.value.trim())
    planApply({ kind: "label", target, label: to.value.trim() });
}
async function filterDialog(addr) {
  await loadFolders();
  const to = h("input", { list: "folder-list", placeholder: "optional folder" });
  const read = h("input", { type: "checkbox" });
  if (!(await ask("New mail from " + addr, [h("p", {}, "From now on their mail skips the inbox."), h("label", {}, "Also file it in", to),
    h("label", { class: "check" }, read, "and mark it read")], "Create filter"))) return;
  try { const r = await api("filter", { sender: addr, label: to.value.trim() || null, mark_read: read.checked }); toast(r.description, { label: "Undo", fn: () => undo(r.action_id) }); }
  catch (e) { toast(e.message); }
  refreshHistory();
}
async function unsubscribe(addr) {
  if (!(await ask("Unsubscribe", [h("p", {}, `Unsubscribe from ${addr}? Their past mail is not touched. An unsubscribe can't be undone from here.`)], "Unsubscribe"))) return;
  try {
    const r = await api("unsubscribe", { sender: addr });
    if (r.method === "one-click") toast(r.ok ? "Unsubscribed" : "The sender's unsubscribe service failed; try their link instead");
    else if (r.url) askRaw("Unsubscribe on their site", [h("p", {}, "This sender needs you to confirm on their page:"), h("p", {}, ext(r.url, "Open their unsubscribe page ↗"))], null);
    else if (r.mailto) askRaw("Unsubscribe by email", [h("p", {}, "This sender unsubscribes you by email:"), h("p", {}, ext(r.mailto, "Unsubscribe by email ↗"))], null);
  } catch (e) { toast(e.message); }
  refreshHistory();
}
async function protect(addr, on) {
  await api("protect", { sender: addr, on });
  toast(on ? `${addr} is protected: cleaning actions skip it` : `${addr} is no longer protected`);
  await loadSenders();
}
async function undo(aid) {
  const r = await runJob(api("undo", { action_id: aid }));
  if (r) toast(`Undone (${plural(r.messages, "email")})`);
}

// ---------- AI: the Local / Cloud toggle, classification, settings ----------
function renderAiToggle() {
  const st = S.status;
  if (!st) return;
  const cloudReady = !!st.ai.cloud;
  if (S.ai === "cloud" && !cloudReady) S.ai = "local";
  for (const b of $$("#ai-backend button")) {
    const off = b.dataset.b === "cloud" && !cloudReady;
    b.setAttribute("aria-disabled", String(off));  // aria-disabled, not disabled: the tooltip still shows on hover
    b.classList.toggle("off", off);
    b.classList.toggle("on", b.dataset.b === S.ai);
    b.title = b.dataset.b === "local" ? (st.ai.local ? "A model server on this machine: nothing leaves it" : "No local model server is running (see AI settings)")
      : (cloudReady ? "A cloud model: sender names, subjects and previews are sent" : "Set up cloud AI in Settings");
  }
  const none = !st.ai.local && !cloudReady;
  $("#ai-run").disabled = S.ai === "local" ? !st.ai.local : !cloudReady;
  $("#ai-note").textContent = none ? "No model available: start a local model server, or set up cloud AI in AI settings." :
    S.ai === "cloud" ? "Cloud: sender names, subjects and previews go to the provider." : st.ai.local ? "Local: nothing leaves this machine." : "The local model server isn't running.";
}
async function setAiBackend(b) {
  if (b === "cloud" && !S.status.ai.cloud) return openAiSettings();
  S.ai = b;
  renderAiToggle();
  try { S.aiSettings = await api("ai/settings", { default_backend: b }); } catch (e) { toast(e.message); }
}
async function classify() {
  const backend = S.ai;
  if (backend === "cloud" && !sessionStorage.getItem("gc-cloud-ok")) {
    const ok = await ask("Use the cloud model?", [h("p", {}, "For each sender, the name and address, a few subject lines and Gmail's short previews are sent to the cloud provider. Full emails and attachments are never sent."),
      h("p", { class: "muted small" }, "The local model keeps everything on this machine. You're asked once per session.")], "Send and classify");
    if (!ok) return;
    sessionStorage.setItem("gc-cloud-ok", "1");
  }
  const senders = S.selected.size ? [...S.selected] : null;
  const r = await runJob(api("ai/classify", { backend, confirm_cloud: backend === "cloud", senders, min_count: 2, limit: 60 }));
  if (r) toast(`AI labelled ${r.classified} senders` + (r.failed.length ? `, ${r.failed.length} failed` : ""));
}

const AI = { def: "local" };
async function openAiSettings() {
  let s;
  try { s = await api("ai/settings"); } catch (e) { return toast(e.message); }
  S.aiSettings = s;
  AI.def = s.default_backend;
  const lp = $("#ai-l-preset"), cp = $("#ai-c-provider");
  lp.replaceChildren(...[...Object.keys(s.presets.local), "custom"].map((k) => h("option", { value: k }, k)));
  cp.replaceChildren(...Object.keys(s.presets.cloud).map((k) => h("option", { value: k }, k)));
  lp.value = s.local.preset; $("#ai-l-url").value = s.local.base_url || "";
  cp.value = s.cloud.provider; $("#ai-c-url").value = s.cloud.base_url || ""; $("#ai-c-model").value = s.cloud.model || "";
  $("#ai-l-res").textContent = ""; $("#ai-c-res").textContent = "";
  renderKeyBox(s.cloud);
  renderAiDefault();
  const dlg = $("#ai-dlg");
  if (!dlg.open) dlg.showModal();
  await loadLocalModels(s.local.model);
}
function renderAiDefault() {
  const keySet = S.aiSettings && S.aiSettings.cloud.key_set;
  if (AI.def === "cloud" && !keySet) AI.def = "local";
  for (const b of $$("#ai-default button")) {
    b.classList.toggle("on", b.dataset.b === AI.def);
    b.disabled = b.dataset.b === "cloud" && !keySet;
    b.title = b.disabled ? "Save a cloud API key first" : "";
  }
}
function renderKeyBox(cloud) {
  const box = $("#ai-c-keybox");
  const entry = () => {
    // a password field, never pre-filled: the saved key is never sent back to the page
    const inp = h("input", { type: "password", id: "ai-c-key", placeholder: cloud.key_set ? "Paste the new key" : "Paste the API key", autocomplete: "off", spellcheck: "false", "aria-label": "Cloud API key" });
    const save = h("button", { class: "btn sm", type: "button", onclick: async () => {
      try { S.aiSettings = await api("ai/key", { key: inp.value }); inp.value = ""; renderKeyBox(S.aiSettings.cloud); renderAiDefault(); toast("API key saved"); refreshStatus(); }
      catch (e) { toast(e.message); }
    } }, "Save key");
    return h("label", {}, "API key", h("div", { class: "keyline" }, inp, save));
  };
  if (!cloud.key_set) return box.replaceChildren(entry());
  box.replaceChildren(h("div", { class: "keyline" }, icon("check"), "Key saved ", h("code", {}, cloud.key_hint),
    h("span", { class: "spacer" }),
    h("button", { class: "btn sm", type: "button", onclick: () => box.replaceChildren(entry()) }, "Replace"),
    h("button", { class: "btn sm danger", type: "button", onclick: async () => {
      try { S.aiSettings = await api("ai/key", { remove: true }); renderKeyBox(S.aiSettings.cloud); renderAiDefault(); toast("API key removed"); refreshStatus(); }
      catch (e) { toast(e.message); }
    } }, "Remove")));
}
async function loadLocalModels(current) {
  const sel = $("#ai-l-model");
  const url = $("#ai-l-url").value.trim();
  const r = await api("ai/models" + (url ? "?base_url=" + encodeURIComponent(url) : "")).catch((e) => ({ models: [], error: e.message }));
  const names = (r.models || []).map((m) => (typeof m === "string" ? m : m.id || m.name)).filter(Boolean);
  if (current && !names.includes(current)) names.unshift(current);
  sel.replaceChildren(h("option", { value: "" }, r.error && !names.length ? "Server not reachable: uses its loaded model" : "Whatever the server has loaded"),
    ...names.map((n) => h("option", { value: n }, n)));
  sel.value = current || "";
}
function aiForm() {
  const cloud = { provider: $("#ai-c-provider").value };
  if ($("#ai-c-url").value.trim()) cloud.base_url = $("#ai-c-url").value.trim();
  if ($("#ai-c-model").value.trim()) cloud.model = $("#ai-c-model").value.trim();
  return { default_backend: AI.def, local: { preset: $("#ai-l-preset").value, base_url: $("#ai-l-url").value.trim(), model: $("#ai-l-model").value }, cloud };
}
async function saveAi(quiet) {
  try {
    S.aiSettings = await api("ai/settings", aiForm());
    S.ai = S.aiSettings.default_backend;
    if (!quiet) toast("AI settings saved");
    await refreshStatus();
    return true;
  } catch (e) { toast(e.message); return false; }
}
async function testAi(backend) {
  const out = $(backend === "local" ? "#ai-l-res" : "#ai-c-res");
  out.className = "small muted";
  out.textContent = "Testing…";
  if (!(await saveAi(true))) { out.textContent = ""; return; }
  const r = await api("ai/test", { backend }).catch((e) => ({ ok: false, error: e.message }));
  out.className = "small " + (r.ok ? "res-ok" : "res-bad");
  out.textContent = r.ok ? `Works: ${r.model} answered in ${fmtN(r.latency_ms)} ms` : r.error;
}

// ---------- organize ----------
async function loadFolders() {
  S.folders = (await api("folders")).folders;
  $("#folder-list").replaceChildren(...S.folders.map((f) => h("option", { value: f.name })));
  const tree = $("#folder-tree");
  tree.replaceChildren(...(S.folders.length ? S.folders.map((f) => h("li", {},
    folderName(f),
    h("span", { class: "cnt" }, fmtN(f.total) + (f.unread ? ` · ${fmtN(f.unread)} unread` : "")),
    ib("eye", `View the emails in ${f.name}`, () => openFilter({ label_ids: [f.id] })),
    ib("tag", "Rename", () => renameFolder(f)),
    ib("move", "Merge into another folder…", () => mergeFolder(f)),
    ib("trash", "Delete folder", () => deleteFolder(f), "danger"))) : [h("li", { class: "muted" }, "No folders yet.")]));
  const cur = $("#mv-source").value || "inbox";
  $("#mv-source").replaceWith(sourceSelect("mv-source", cur));
  const fl = $("#fl-label"), keep = fl.value || ((S.fl.spec.label_ids || [])[0] || "");
  fl.replaceChildren(h("option", { value: "" }, "Any"), ...S.folders.map((f) => h("option", { value: f.id }, f.name)));
  fl.value = keep;
}
function folderName(f) {
  const i = f.name.lastIndexOf("/");
  const el = h("span", { class: "fname" }, icon("folder"), h("span", {}, i > 0 ? h("span", { class: "muted" }, f.name.slice(0, i + 1)) : null, f.name.slice(i + 1)));
  el.style.paddingLeft = f.depth * 16 + "px"; // CSSOM: allowed by the page's CSP, unlike inline style attributes
  return el;
}
async function renameFolder(f) {
  const name = h("input", { value: f.name });
  if (!(await ask("Rename folder", [h("label", {}, "New name", name), h("p", { class: "muted small" }, "Sub-folders move with it; rules are updated.")], "Rename"))) return;
  try { await api("folders/rename", { id: f.id, name: name.value }); toast("Renamed"); } catch (e) { toast(e.message); }
  await loadFolders();
}
async function mergeFolder(f) {
  const dst = h("select", {}, S.folders.filter((x) => x.id !== f.id).map((x) => h("option", { value: x.id }, x.name)));
  if (!dst.options.length) return toast("Create another folder first");
  if (!(await ask(`Merge "${f.name}"`, [h("label", {}, `Move its ${plural(f.total, "email")} into`, dst), h("p", { class: "muted small" }, `"${f.name}" is deleted afterwards. This can't be undone automatically.`)], "Merge"))) return;
  const r = await runJob(api("folders/merge", { src: f.id, dst: dst.value }));
  if (r) toast(r.description);
}
async function deleteFolder(f) {
  const msg = f.total ? `Its ${plural(f.total, "email")} are kept (in All Mail and any other folders); only the folder goes. This can't be undone.` : "It's empty.";
  if (!(await ask(`Delete "${f.name}"?`, [h("p", {}, msg)], "Delete folder", true))) return;
  try { await api("folders/delete", { id: f.id, force: f.total > 0 }); toast("Folder deleted"); } catch (e) { toast(e.message); }
  await refreshAll();
}
async function loadStructure() {
  const box = $("#structure");
  box.replaceChildren(...Array.from({ length: 3 }, () => h("div", { class: "skel skel-card" })));
  const st = (await api("structure?min_count=3")).folders;
  if (!st.length) { box.replaceChildren(h("div", { class: "empty" }, icon("folder"), h("b", {}, "No suggestions"), h("span", {}, "Sync first, or there's nothing obvious to file."))); return; }
  // folders learnt from your own filing come first (the server sorts them so)
  box.replaceChildren(...st.map((f) => {
    const learnt = (f.source_counts || {}).history;
    return h("div", { class: "st-folder" },
      h("div", { class: "st-head" }, h("input", { class: "st-name", value: f.folder, "aria-label": "Folder name" }),
        h("span", { class: "muted small" }, plural(f.count, "email")), learnt ? pill("history", "Learnt from your filing") : null,
        h("label", { class: "switch sm", title: "A rule and a Gmail filter per sender: new mail is filed here as it arrives" },
          h("input", { type: "checkbox", class: "st-auto", role: "switch", checked: $("#st-filters").checked }), h("span", { class: "track-sw", "aria-hidden": "true" }), "Auto-file")),
      h("div", { class: "st-senders" }, f.senders.map((s) => h("label", { class: "check" },
        h("input", { type: "checkbox", checked: true, "data-sender": s.address }),
        h("span", { class: "st-who" }, h("span", {}, `${s.name || s.address} `, h("span", { class: "muted small" }, `(${fmtN(s.count)})`), " ", sourcePill(s.source)),
          h("span", { class: "st-why" }, s.reason))))));
  }));
  $("#st-actions").classList.remove("hidden");
  stCount();
}
// what Apply structure will create: a rule and a Gmail filter per sender in each auto-filed folder
function stPlan() {
  const mapping = {}, auto = [];
  let rules = 0;
  for (const f of $$("#structure .st-folder")) {
    const name = $(".st-name", f).value.trim();
    const senders = $$("input[data-sender]:checked", f).map((i) => i.dataset.sender);
    if (!name || !senders.length) continue;
    mapping[name] = (mapping[name] || []).concat(senders);
    if ($(".st-auto", f).checked) { auto.push(name); rules += senders.length; }
  }
  return { mapping, auto, rules };
}
function stCount() {
  const { mapping, rules } = stPlan();
  const ns = Object.values(mapping).reduce((a, x) => a + x.length, 0);
  $("#st-count").textContent = ns ? `${plural(ns, "sender")} · ${rules ? `${plural(rules, "rule")} + ${plural(rules, "Gmail filter")}` : "no rules"}` : "";
}
async function applyStructure() {
  const { mapping, auto, rules } = stPlan();
  const nf = Object.keys(mapping).length, ns = Object.values(mapping).reduce((a, s) => a + s.length, 0);
  if (!nf) return toast("Nothing selected");
  const skip = $("#st-skip").checked;
  if (!(await ask("Apply structure", [h("div", { class: "plan-count" }, fmtN(ns), h("small", {}, ns === 1 ? "sender" : "senders")),
    h("p", { class: "plan-desc" }, `into ${plural(nf, "folder")}. ` + (skip ? "Their mail is moved out of the inbox into the folders." : "Their mail is labelled; the inbox is left alone.")),
    rules ? h("p", {}, h("b", {}, `${plural(rules, "rule")} and ${plural(rules, "Gmail filter")}`), ` will be created (${plural(auto.length, "folder")} auto-filed), so new mail is filed as it arrives. They're listed under Rules.`)
      : h("p", { class: "muted small" }, "Only the existing mail is moved: no rules or Gmail filters are created, so new mail lands as before.")], "Apply"))) return;
  const r = await runJob(api("structure/apply", { mapping, skip_inbox: skip, create_filters: rules > 0, auto_folders: auto }));
  if (r) toast(`Organised: ${r.folders} folders, ${r.senders} senders, ${plural(r.messages, "email")}` + (r.rules ? `, ${plural(r.rules, "rule")}` : ""));
  $("#structure").replaceChildren();
  $("#st-actions").classList.add("hidden");
}

// ---------- tidy folders: merge similar, tiny or overlapping folders ----------
async function loadMerges() {
  let r;
  try { r = await api("merges"); } catch (e) { return; }
  const panel = $("#tidy-panel"), box = $("#tidy");
  S.merges = r.suggestions;
  panel.classList.toggle("hidden", !(r.folders > 12 || r.suggestions.length));
  $("#tidy-note").textContent = `You have ${plural(r.folders, "folder")}.` + (r.suggestions.length ? " Suggested merges:" : " No merges to suggest.");
  fill(box, r.suggestions.map((m, i) => {
    const into = h("select", { "aria-label": "Merge into", class: "tidy-into" },
      [m.into, ...m.merge].map((f) => h("option", { value: f.id }, f.name)),
      S.folders.filter((f) => f.id !== m.into.id && !m.merge.some((x) => x.id === f.id)).map((f) => h("option", { value: f.id }, f.name)));
    into.value = m.into.id;
    return h("div", { class: "tidy-item", "data-i": i },
      h("input", { type: "checkbox", class: "tidy-sel", "aria-label": "Select this merge", onchange: tidySel }),
      h("div", {},
        h("div", { class: "from" }, "Merge ", m.merge.map((f) => pill("", `${f.name} · ${fmtN(f.count)}`))),
        h("div", { class: "into" }, "into", into),
        h("div", { class: "reason" }, m.reason)),
      h("button", { class: "btn sm", type: "button", onclick: () => mergeGroups([tidyGroup(i)]) }, icon("move"), "Merge"));
  }));
  tidySel();
}
function tidyGroup(i) {
  const m = S.merges[i];
  const into = $(`.tidy-item[data-i="${i}"] .tidy-into`).value;
  const all = [m.into, ...m.merge];
  return { into, from: all.filter((f) => f.id !== into).map((f) => f.id), names: all.filter((f) => f.id !== into),
    intoName: (all.find((f) => f.id === into) || S.folders.find((f) => f.id === into) || {}).name || into };
}
function tidySel() {
  const n = $$("#tidy .tidy-sel:checked").length;
  $("#tidy-merge-sel").disabled = !n;
  $("#tidy-merge-sel").textContent = n ? `Merge selected (${n})` : "Merge selected";
}
async function mergeGroups(groups) {
  const count = (id) => { const f = S.folders.find((x) => x.id === id); return f ? f.total : 0; };
  const moved = groups.reduce((a, g) => a + g.from.reduce((b, id) => b + count(id), 0), 0);
  const gone = groups.flatMap((g) => g.names.map((f) => f.name));
  if (!(await ask(groups.length > 1 ? `Merge ${groups.length} groups of folders` : `Merge into "${groups[0].intoName}"`,
    [h("div", { class: "plan-count" }, fmtN(moved), h("small", {}, moved === 1 ? "email moved" : "emails moved")),
      h("ul", { class: "plan-notes" }, groups.map((g) => h("li", {}, `${g.names.map((f) => f.name).join(", ")} → ${g.intoName}`))),
      h("p", {}, `${plural(gone.length, "folder")} deleted afterwards. Rules that file into them are pointed at the new folder.`),
      h("p", { class: "muted small" }, "This can't be undone automatically.")], "Merge", true))) return;
  const r = await runJob(api("folders/merge_many", { groups: groups.map(({ into, from }) => ({ into, from })) }));
  if (r) toast(r.description || `Merged: ${plural(r.moved, "email")} moved`);
}

// ---------- rules ----------
async function loadRules() {
  const rules = (await api("rules")).rules;
  $("#rules-table tbody").replaceChildren(...rules.map((r) => h("tr", {},
    h("td", {}, pill("", r.match)), h("td", {}, r.pattern), h("td", {}, r.folder || "—"), h("td", {}, r.skip_inbox ? "skips" : "stays", r.mark_read ? ", read" : ""),
    h("td", {}, r.retention_days ? `${r.retention_action} after ${r.retention_days} days` : "—"),
    h("td", { class: "r" }, h("button", { class: "btn sm danger", type: "button", onclick: () => deleteRule(r) }, "Stop")))));
  $("#rules-empty").classList.toggle("hidden", rules.length > 0);
  $("#rules-table").closest(".table-wrap").classList.toggle("hidden", !rules.length);
}
async function deleteRule(r) {
  if (!(await ask("Stop this rule?", [h("p", {}, `New mail matching ${r.pattern} won't be filed any more. Mail already filed stays where it is.`)], "Stop rule", true))) return;
  try { await api("rules/delete", { id: r.id }); } catch (e) { toast(e.message); }
  loadRules();
}
async function retentionPreview() {
  const res = (await api("retention", { dry_run: true })).results;
  const box = $("#retention");
  if (!res.length) { box.replaceChildren(h("p", { class: "muted" }, "No rule has a clean-up period.")); return; }
  const total = res.reduce((a, r) => a + r.count, 0);
  box.replaceChildren(h("h3", {}, "Clean-up preview"),
    h("ul", {}, res.map((r) => h("li", {}, `${r.folder}: ${plural(r.count, "email")} older than ${r.older_than_days} days → ${r.action}`))),
    total ? h("button", { class: "btn primary", type: "button", onclick: runRetention }, `Clean up ${plural(total, "email")}`) : h("p", { class: "muted" }, "Nothing to clean up."));
}
async function runRetention() {
  const r = await runJob(api("retention", { dry_run: false }));
  if (r) toast(`Cleaned up ${plural(r.reduce((a, x) => a + x.count, 0), "email")}`);
  $("#retention").replaceChildren();
}

// ---------- largest ----------
function largestSpec() {
  const spec = {};
  const mb = parseFloat($("#lg-min").value), days = parseInt($("#lg-older").value, 10);
  if (mb > 0) spec.larger_mb = mb;
  if (days > 0) spec.older_than_days = days;
  return spec;
}
async function loadLargest() {
  const s = largestSpec();
  const q = new URLSearchParams({ limit: 100 });
  if (s.larger_mb) q.set("min_mb", s.larger_mb);
  if (s.older_than_days) q.set("older_than_days", s.older_than_days);
  const r = await api("largest?" + q);
  S.lg.rows = r.messages;
  const ids = new Set(r.messages.map((m) => m.id));
  for (const id of [...S.lg.sel]) if (!ids.has(id)) S.lg.sel.delete(id);
  $("#lg-summary").textContent = `${plural(r.total, "email")} · ${fmtSize(r.total_bytes)}` + (r.total > r.messages.length ? ` · showing the ${r.messages.length} largest` : "");
  $("#largest-table tbody").replaceChildren(...r.messages.map((m) => {
    const sel = S.lg.sel.has(m.id);
    const t = { ids: [m.id] };
    return h("tr", { class: sel ? "sel" : "" },
      h("td", { class: "cb" }, h("input", { type: "checkbox", checked: sel, "aria-label": "Select " + (m.subject || "email"),
        onchange: (e) => { e.target.checked ? S.lg.sel.add(m.id) : S.lg.sel.delete(m.id); e.target.closest("tr").classList.toggle("sel", e.target.checked); renderBulk(); } })),
      h("td", { class: "subject-cell" }, h("div", { class: "s" }, labelBadges(m), m.subject || "(no subject)"), m.snippet ? h("div", { class: "snip" }, m.snippet) : null),
      h("td", {}, h("div", { class: "name" }, m.from_name || m.from_addr), m.from_name ? h("div", { class: "addr" }, m.from_addr) : null),
      h("td", { class: "r" }, fmtSize(m.size)), h("td", { class: "when", title: exact(m.date) }, fmtDate(m.date)),
      h("td", { class: "row-actions" },
        h("a", { class: "icon-btn gmail-link", href: m.gmail_url, target: "_blank", rel: "noopener noreferrer", title: "Open in Gmail", "aria-label": "Open in Gmail" }, icon("external")),
        ib("archive", "Archive", () => planApply({ kind: "archive", target: t })),
        ib("move", "Move to a folder…", () => moveDialog(t)),
        ib("tag", "Label…", () => labelDialog(t)),
        ib("trash", "Move to Trash", () => planApply({ kind: "trash", target: t }), "danger")));
  }));
  $("#largest-empty").classList.toggle("hidden", r.messages.length > 0);
  $("#largest-table").closest(".table-wrap").classList.toggle("hidden", !r.messages.length);
  $("#lg-sel-all").checked = r.messages.length > 0 && r.messages.every((m) => S.lg.sel.has(m.id));
  renderBulk();
}

// ---------- history: a timeline with the details of every step ----------
const KIND_ICON = { archive: "archive", trash: "trash", move: "move", label: "tag", read: "check", filter: "filter", unsubscribe: "bell-off", structure: "folder", rule: "bolt", untrash: "undo" };
async function refreshHistory() {
  const q = new URLSearchParams();
  if ($("#h-kind").value) q.set("kind", $("#h-kind").value);
  if ($("#h-days").value) q.set("days", $("#h-days").value);
  const acts = (await api("history?" + q)).actions;
  const name = (id) => (id === "INBOX" ? "Inbox" : (S.folders.find((f) => f.id === id) || {}).name || id);
  $("#history-list").replaceChildren(...acts.map((a) => {
    const m = a.meta || {};
    const skipped = Object.entries(m.skipped || {}).map(([why, n]) => `${fmtN(n)} ${why}`);
    const search = (a.target || "").startsWith("search: ") ? a.target.slice(8) : null;
    const list = h("div", {});
    let open = false;
    const showBtn = a.count ? h("button", { class: "btn sm ghost", type: "button", "aria-expanded": "false", onclick: async () => {
      open = !open;
      showBtn.setAttribute("aria-expanded", String(open));
      showBtn.lastChild.textContent = open ? "Hide emails" : `Show ${plural(a.count, "email")}`;
      if (!open) return list.replaceChildren();
      list.replaceChildren(h("span", { class: "skel w60" }));
      try {
        const d = await api("history/" + a.id);
        fill(list, d.messages.length ? mailList(d.messages, { from: true }) : h("p", { class: "muted small" }, "The emails weren't recorded for this step."),
          d.count > d.messages_shown ? h("p", { class: "muted small" }, `Showing ${fmtN(d.messages_shown)} of ${fmtN(d.count)}`) : null);
      } catch (e) { list.replaceChildren(h("p", { class: "muted small" }, e.message)); }
    } }, icon("chevron"), h("span", {}, `Show ${plural(a.count, "email")}`)) : null;
    return h("li", { class: "tl" },
      h("span", { class: "tl-ic " + a.kind, title: a.kind }, icon(KIND_ICON[a.kind] || "clock")),
      h("div", { class: "tl-card" + (a.undone_at ? " undone" : "") },
        h("div", { class: "tl-top" }, h("div", { class: "tl-title" }, a.detail), h("span", { class: "tl-when", title: exact(a.at) }, fmtAgo(a.at))),
        h("div", { class: "tl-meta" },
          h("span", {}, "Kind ", h("b", {}, a.kind)),
          a.count ? h("span", {}, h("b", {}, plural(a.count, "email"))) : null,
          m.label ? h("span", {}, "Folder ", h("b", {}, m.label)) : null,
          m.source ? h("span", {}, "From ", h("b", {}, name(m.source))) : null,
          m.target ? h("span", {}, "Target ", h("b", {}, m.target)) : null,
          search ? h("span", {}, "Search ", h("code", {}, search)) : null,
          skipped.length ? h("span", {}, "Left alone ", h("b", {}, skipped.join(", "))) : null,
          a.undone_at ? pill("bad", "undone " + fmtAgo(a.undone_at)) : a.undoable ? pill("keep", "can be undone") : null),
        (m.senders || []).length > 1 ? h("div", { class: "tl-chips" }, m.senders.slice(0, 10).map((s) => pill("", s)),
          m.senders.length > 10 ? pill("", `+${m.senders.length - 10} more`) : null) : null,
        (showBtn || a.undoable) ? h("div", { class: "tl-acts" }, a.undoable ? h("button", { class: "btn sm", type: "button", onclick: () => undo(a.id) }, icon("undo"), "Undo") : null, showBtn) : null,
        list));
  }));
  $("#history-empty").classList.toggle("hidden", acts.length > 0);
}

// ---------- quick wins, storage ----------
const WIN_ICON = { "tidy-folders": ["folder", "move"], "ignored-lists": ["bell-off", "trash"], "dead-lists": ["calendar", "trash"], "old-promotions": ["tag", "trash"], "inbox-notifications": ["inbox", ""],
  "finance-to-folder": ["bank", "move"], "old-read-inbox": ["archive", ""], "big-old": ["drive", ""] };
// the quick wins that are plain criteria: "View emails" opens them in Filter
const WIN_SPEC = { "old-promotions": { category: "promotions", older_than_days: 365, starred: false },
  "old-read-inbox": { in_inbox: true, unread: false, starred: false, older_than_days: 180 }, "big-old": { larger_mb: 5, older_than_days: 365, starred: false } };
async function allSenders() {
  if (!S.allSenders) S.allSenders = new Map((await api("senders?min_count=1&limit=2000")).senders.map((s) => [s.from_addr, s]));
  return S.allSenders;
}
async function loadWins() {
  S.wins = (await api("wins")).wins;
  $("#wins").replaceChildren(...S.wins.map(winCard));
  $("#wins-empty").classList.toggle("hidden", S.wins.length > 0);
  for (const id of S.winOpen) fillWinSenders(id);
}
const winCount = (w, out) => (out.size ? `${w.senders.length - out.size} of ${w.senders.length} senders` : plural(w.senders.length, "sender"));
function winCard(w) {
  const [ic, tone] = WIN_ICON[w.id] || ["spark", ""];
  const out = S.winOut.get(w.id) || new Set();
  const n = (w.senders || []).length;
  const open = S.winOpen.has(w.id);
  return h("div", { class: "win", "data-win": w.id },
    h("div", { class: "win-row" },
      h("span", { class: "win-ic " + tone }, icon(ic)),
      h("div", { class: "win-main" }, h("h3", {}, w.title), h("p", {}, w.detail)),
      h("div", { class: "win-nums" }, h("div", { class: "v" }, w.bytes ? fmtSize(w.bytes) : fmtN(w.messages)),
        h("div", { class: "k" }, w.bytes ? `to free · ${plural(w.messages, "email")}` : (w.messages === 1 ? "email" : "emails"))),
      h("div", { class: "win-acts" },
        h("button", { class: "btn primary", type: "button", onclick: () => reviewWin(w) }, w.action ? "Review" : "Show me"),
        n ? h("button", { class: "btn ghost win-toggle", type: "button", "aria-expanded": String(open), onclick: () => toggleWin(w.id) },
          h("span", {}, winCount(w, out)), icon("chevron")) : null,
        WIN_SPEC[w.id] && w.action ? ib("eye", "View these emails in Filter", () => openFilter(WIN_SPEC[w.id])) : null)),
    open ? h("div", { class: "win-senders" }, h("span", { class: "skel w40" })) : null);
}
function toggleWin(id) {
  S.winOpen.has(id) ? S.winOpen.delete(id) : S.winOpen.add(id);
  const w = S.wins.find((x) => x.id === id);
  $(`.win[data-win="${CSS.escape(id)}"]`).replaceWith(winCard(w));
  if (S.winOpen.has(id)) fillWinSenders(id);
}
// the checklist of a quick win's senders: unticked senders are left out of its preview
async function fillWinSenders(id) {
  const w = S.wins.find((x) => x.id === id);
  const sel = `.win[data-win="${CSS.escape(id)}"]`;
  const box = $(sel + " .win-senders");
  if (!w || !box) return;
  const rows = await allSenders();
  if (!S.winOut.has(id)) S.winOut.set(id, new Set());
  const out = S.winOut.get(id);
  const count = () => { const c = $(sel + " .win-toggle span"); if (c) c.textContent = winCount(w, out); };
  box.replaceChildren(
    h("div", { class: "wl-head" }, h("span", {}, "Untick a sender to leave them out of this clean-up."), h("span", { class: "spacer" }),
      h("button", { class: "linkish", type: "button", onclick: () => { out.clear(); $$("input", box).forEach((i) => { i.checked = true; }); count(); } }, "Tick all"),
      h("button", { class: "linkish", type: "button", onclick: () => { w.senders.forEach((s) => out.add(s)); $$("input", box).forEach((i) => { i.checked = false; }); count(); } }, "Untick all")),
    h("ul", { class: "wl" }, w.senders.map((addr) => {
      const r = rows.get(addr) || {};
      return h("li", {},
        h("label", { class: "check", title: addr }, h("input", { type: "checkbox", checked: !out.has(addr), "data-sender": addr,
          onchange: (e) => { e.target.checked ? out.delete(addr) : out.add(addr); count(); } }), h("span", {}, r.name || addr)),
        h("span", { class: "n" }, r.n ? fmtN(r.n) : ""),
        w.unsubscribe ? h("span", { class: "unsub-link small" }, unsubLinks(r.unsub_url, r.unsub_mailto)) : null);
    })));
}
function showTab(name) {
  const b = $(`.tabs button[data-tab="${name}"]`);
  if (b) b.click();
}
function reviewWin(w) {
  if (w.tidy) { showTab("organize"); return loadMerges().then(() => $("#tidy-panel").scrollIntoView({ behavior: "smooth", block: "start" })); }
  if (!w.action) return WIN_SPEC[w.id] ? openFilter(WIN_SPEC[w.id], "size_desc") : showTab("largest");
  if (w.action.query) return planApply({ kind: w.action.kind, target: { query: w.action.query }, label: w.action.label || null });
  const out = S.winOut.get(w.id) || new Set();
  const senders = w.action.senders.filter((s) => !out.has(s));
  if (!senders.length) return toast("Every sender is unticked: tick at least one");
  planApply({ kind: w.action.kind, target: { senders }, label: w.action.label || null }, { unsubscribe: w.unsubscribe ? senders : null });
}
function bars(el, rows, label, value) {
  const max = Math.max(1, ...rows.map(value));
  el.replaceChildren(...(rows.length ? rows.map((r) => {
    const fill = h("span", { class: "fill" });
    fill.style.width = Math.max(1, (100 * value(r)) / max) + "%"; // CSSOM: allowed by the CSP, unlike style attributes
    return h("div", { class: "sbar" }, h("span", { class: "bl", title: label(r) }, label(r)), h("span", { class: "track" }, fill), h("span", { class: "bv" }, fmtSize(value(r))));
  }) : [h("p", { class: "muted small" }, "No data yet.")]));
}
async function loadStorage() {
  const s = await api("storage");
  $("#storage-total").textContent = fmtSize(s.total_bytes) + " in this cache";
  bars($("#st-years"), s.by_year, (r) => r.year || "?", (r) => r.bytes);
  bars($("#st-cats"), s.by_category, (r) => r.category, (r) => r.bytes);
  bars($("#st-domains"), s.by_domain, (r) => r.domain, (r) => r.size);
}

// ---------- domains view ----------
async function loadDomains() {
  const sort = { count: "count", size: "size", unread: "unread", name: "name" }[$("#f-sort").value] || "count";
  S.domains = (await api("domains?sort=" + sort)).domains;
  renderDomains();
}
function domainUnsub(d) {
  const list = (d.unsubscribe || []).filter((u) => u.url || u.mailto);
  if (list.length === 1) return unsubLinks(list[0].url, list[0].mailto);
  if (!list.length) return null;
  return h("button", { class: "linkish", type: "button", onclick: () => askRaw(`Unsubscribe links at ${d.domain}`,
    h("ul", { class: "plan-notes" }, list.map((u) => h("li", {}, u.sender, " — ", unsubLinks(u.url, u.mailto)))), null) }, `Unsubscribe (${list.length}) ↗`);
}
function renderDomains() {
  const q = $("#f-search").value.trim().toLowerCase(), min = parseInt($("#f-min").value || "1", 10);
  const rows = S.domains.filter((d) => d.n >= min && (!q || d.domain.includes(q) || d.addresses.some((a) => a.includes(q))));
  $("#domains-table tbody").replaceChildren(...rows.map((d) => {
    const u = domainUnsub(d);
    return h("tr", {},
      h("td", {}, h("div", { class: "who" }, avatar(d.domain, d.domain, d.domain),
        h("div", { class: "who-text" }, h("div", { class: "name" }, d.domain),
          h("div", { class: "addr" }, d.addresses.slice(0, 3).join(", ") + (d.addresses.length > 3 ? ` +${d.addresses.length - 3}` : ""), " · ", gmailLink(d.gmail_url))))),
      h("td", { class: "r" }, fmtN(d.senders)),
      h("td", { class: "r" }, fmtN(d.n), d.inbox ? h("div", { class: "addr" }, fmtN(d.inbox) + " in inbox") : null),
      h("td", { class: "r" }, fmtN(d.unread)),
      h("td", { class: "r" }, fmtSize(d.size)),
      h("td", { class: "when" }, fmtDate(d.newest)),
      h("td", { class: "row-actions" },
        u ? h("span", { class: "unsub-link" }, u) : null,
        ib("eye", "View their emails", () => openFilter({ domain: d.domain })),
        ib("archive", "Archive", () => planApply({ kind: "archive", target: { domain: d.domain } })),
        ib("move", "Move to a folder…", () => moveDialog({ domain: d.domain })),
        d.mailing_lists.length ? ib("bell-off", `Unsubscribe from all ${d.mailing_lists.length} in one click`, () => unsubscribeDomain(d)) : null,
        ib("trash", "Move to Trash", () => planApply({ kind: "trash", target: { domain: d.domain } }), "danger")));
  }));
  $("#senders-empty").classList.toggle("hidden", S.domains.length > 0);
}
async function unsubscribeDomain(d) {
  const n = d.mailing_lists.length;
  if (!(await ask("Unsubscribe", [h("p", {}, `Unsubscribe from ${plural(n, "mailing list")} at ${d.domain}: ${d.mailing_lists.join(", ")}?`),
    h("p", { class: "muted small" }, "Past mail is not touched. An unsubscribe can't be undone from here.")], "Unsubscribe"))) return;
  const res = await unsubscribeMany(d.mailing_lists);
  toast(`Unsubscribed from ${res.done}` + (res.manual.length ? `; ${res.manual.length} need a step on their side` : ""));
  showUnsubscribeResults(res);
}
function setGroupBy(g) {
  S.groupBy = g;
  saveUI({ groupBy: g });
  $$("#group-by button").forEach((b) => b.classList.toggle("on", b.dataset.g === g));
  const dom = g === "domain";
  $("#senders-table").closest(".table-wrap").classList.toggle("hidden", dom);
  $("#domains-wrap").classList.toggle("hidden", !dom);
  $("#f-subs").closest("label").classList.toggle("hidden", dom);
  renderBulk();
  return dom ? loadDomains() : loadSenders();
}
function reloadList() { return S.groupBy === "domain" ? loadDomains() : loadSenders(); }

// ---------- filter page ----------
const TOGGLES = [["unread", "Unread"], ["starred", "Starred"], ["important", "Important"], ["in_inbox", "In the inbox"], ["has_unsubscribe", "Mailing list"], ["wrote_to", "You wrote to them"]];
const FL_INPUTS = ["fl-from", "fl-domain", "fl-subject", "fl-older", "fl-newer", "fl-larger", "fl-smaller", "fl-category", "fl-label", "fl-suggestion", "fl-ai"];
const KEY_NAMES = { from: "From", domain: "Domain", subject: "Subject", older_than_days: "Older than", newer_than_days: "Newer than", larger_mb: "Larger than",
  smaller_mb: "Smaller than", category: "Category", label_ids: "Folder", suggestion: "Suggestion", ai_category: "AI category" };
function readSpec() {
  const spec = {};
  for (const id of FL_INPUTS) {
    const el = $("#" + id), k = el.dataset.k, v = el.value.trim();
    if (!v) continue;
    if (k === "label") spec.label_ids = [v];
    else if (el.type === "number") { const n = Number(v); if (n > 0) spec[k] = k.endsWith("_days") ? Math.round(n) : n; }
    else spec[k] = v;
  }
  for (const [k] of TOGGLES) if (typeof S.fl.tog[k] === "boolean") spec[k] = S.fl.tog[k];
  return spec;
}
function writeSpec(spec) {
  for (const id of FL_INPUTS) {
    const el = $("#" + id), k = el.dataset.k;
    if (k === "label") {
      const lid = (spec.label_ids || [])[0] || "";
      if (lid && ![...el.options].some((o) => o.value === lid)) el.append(h("option", { value: lid }, lid));  // folders not loaded yet
      el.value = lid;
    } else el.value = spec[k] ?? "";
  }
  S.fl.tog = {};
  for (const [k] of TOGGLES) if (typeof spec[k] === "boolean") S.fl.tog[k] = spec[k];
  renderToggles();
}
function renderToggles() {
  $("#fl-toggles").replaceChildren(...TOGGLES.map(([k, label]) => {
    const v = S.fl.tog[k];
    return h("button", { class: "tog" + (v === true ? " yes" : v === false ? " no" : ""), type: "button", "data-k": k, "aria-pressed": v == null ? "false" : "true",
      title: v == null ? `${label}: either (click for yes)` : v ? `${label}: yes (click for no)` : `${label}: no (click for either)`,
      onclick: () => { if (v == null) S.fl.tog[k] = true; else if (v) S.fl.tog[k] = false; else delete S.fl.tog[k]; renderToggles(); filterChanged(0); } },
    v === false ? "Not " + label.toLowerCase() : label);
  }));
}
function chipText(k, v) {
  if (k === "label_ids") return "Folder: " + ((S.folders.find((f) => f.id === v[0]) || {}).name || v[0]);
  const t = TOGGLES.find(([x]) => x === k);
  if (t) return v ? t[1] : "Not " + t[1].toLowerCase();
  const unit = k.endsWith("_days") ? " days" : k.endsWith("_mb") ? " MB" : "";
  return `${KEY_NAMES[k] || k}: ${v}${unit}`;
}
function renderChips() {
  const spec = S.fl.spec, keys = Object.keys(spec);
  $("#fl-chips").replaceChildren(...(keys.length ? keys.map((k) => h("span", { class: "chip" }, chipText(k, spec[k]),
    h("button", { type: "button", "aria-label": "Remove " + chipText(k, spec[k]), onclick: () => { const s = { ...spec }; delete s[k]; writeSpec(s); filterChanged(0); } }, icon("x"))))
    : [h("span", { class: "none" }, "No criteria yet: every email in the cache (except your own sent mail).")]));
  $("#fl-clear").classList.toggle("hidden", !keys.length);
}
function filterChanged(delay = 300) {
  clearTimeout(S.fl.timer);
  S.fl.timer = setTimeout(() => { S.fl.offset = 0; S.fl.sel.clear(); S.fl.all = false; runFilter(); }, delay);
}
async function runFilter() {
  S.fl.spec = readSpec();
  saveUI({ flSpec: S.fl.spec, flSort: S.fl.sort });
  renderChips();
  const seq = ++S.fl.seq;
  let r;
  try { r = await api("filter/run", { spec: S.fl.spec, sort: S.fl.sort, limit: PAGE, offset: S.fl.offset }); }
  catch (e) { if (seq === S.fl.seq) $("#fl-summary").replaceChildren(h("span", { class: "res-bad" }, e.message)); return; }
  if (seq !== S.fl.seq) return;  // a newer search finished first
  S.fl.res = r;
  renderFilter();
}
function renderFilter() {
  const r = S.fl.res;
  if (!r) return;
  $("#fl-summary").replaceChildren(plural(r.total, "email"), " ", h("span", { class: "muted" }, "· " + fmtSize(r.total_bytes)));
  const rule = $("#fl-rule");
  const why = r.unexpressible && r.unexpressible.length ? `Can't be a Gmail rule: ${r.unexpressible.join(", ")} can't be expressed in Gmail search`
    : !r.gmail_query ? "Add a criterion first: a rule needs something to match" : "";
  rule.disabled = !!why;
  rule.title = why || "File these emails now, and new ones like them through a Gmail filter";
  fill($("#fl-gmail"), r.gmail_query && !why ? h("span", {}, "Gmail search: ", h("code", {}, r.gmail_query)) : why);
  $$("#filter-table .sort").forEach((b) => {
    const on = S.fl.sort.startsWith(b.dataset.sort);
    b.classList.toggle("on", on);
    b.classList.toggle("asc", S.fl.sort.endsWith("_asc") || S.fl.sort === "sender");
    b.closest("th").setAttribute("aria-sort", on ? (S.fl.sort.endsWith("_asc") || S.fl.sort === "sender" ? "ascending" : "descending") : "none");
  });
  $("#filter-table tbody").replaceChildren(...r.rows.map((m) => {
    const sel = S.fl.all || S.fl.sel.has(m.id);
    return h("tr", { class: sel ? "sel" : "" },
      h("td", { class: "cb" }, h("input", { type: "checkbox", checked: sel, disabled: S.fl.all, "aria-label": "Select " + (m.subject || "email"),
        onchange: (e) => { e.target.checked ? S.fl.sel.add(m.id) : S.fl.sel.delete(m.id); e.target.closest("tr").classList.toggle("sel", e.target.checked); renderSelbar(); renderBulk(); } })),
      h("td", {}, h("div", { class: "name" }, m.from_name || m.from_addr), m.from_name ? h("div", { class: "addr" }, m.from_addr) : null),
      h("td", { class: "subject-cell" }, h("div", { class: "s" + (m.unread ? " name" : "") }, labelBadges(m), m.subject || "(no subject)"), m.snippet ? h("div", { class: "snip" }, m.snippet) : null),
      h("td", { class: "r" }, fmtSize(m.size)),
      h("td", { class: "when", title: exact(m.date) }, fmtDate(m.date)),
      h("td", { class: "r" }, h("a", { class: "icon-btn gmail-link", href: m.gmail_url, target: "_blank", rel: "noopener noreferrer", title: "Open in Gmail", "aria-label": "Open in Gmail" }, icon("external"))));
  }));
  $("#fl-empty").classList.toggle("hidden", r.total > 0);
  $("#filter-table").closest(".table-wrap").classList.toggle("hidden", r.total === 0);
  const from = r.total ? S.fl.offset + 1 : 0, to = S.fl.offset + r.rows.length;
  $("#fl-pager").replaceChildren(...(r.total > PAGE ? [h("span", {}, `${fmtN(from)}–${fmtN(to)} of ${fmtN(r.total)}`),
    h("button", { class: "btn sm", type: "button", disabled: S.fl.offset === 0, onclick: () => { S.fl.offset = Math.max(0, S.fl.offset - PAGE); runFilter(); } }, "Previous"),
    h("button", { class: "btn sm", type: "button", disabled: to >= r.total, onclick: () => { S.fl.offset += PAGE; runFilter(); } }, "Next")] : []));
  renderSelbar();
  renderBulk();
}
function renderSelbar() {
  const r = S.fl.res, bar = $("#fl-selbar");
  const pageAll = r && r.rows.length > 0 && r.rows.every((m) => S.fl.sel.has(m.id));
  $("#fl-sel-page").checked = S.fl.all || pageAll;
  if (S.fl.all) {
    bar.replaceChildren(h("span", {}, `All ${plural(r.total, "email")} matching this filter are selected.`),
      h("button", { type: "button", onclick: () => { S.fl.all = false; S.fl.sel.clear(); renderFilter(); } }, "Clear selection"));
  } else if (pageAll && r.total > r.rows.length) {
    bar.replaceChildren(h("span", {}, `All ${fmtN(r.rows.length)} on this page are selected.`),
      h("button", { type: "button", id: "fl-select-all", onclick: () => { S.fl.all = true; renderFilter(); } }, `Select all ${plural(r.total, "email")} matching`));
  } else return bar.classList.add("hidden");
  bar.classList.remove("hidden");
}
function openFilter(spec, sort) {
  writeSpec(spec || {});
  if (sort) S.fl.sort = sort;
  S.fl.offset = 0; S.fl.sel.clear(); S.fl.all = false;
  showTab("filter");
  runFilter();
}
async function loadViews() {
  const views = (await api("views")).views;
  $("#views-nav").replaceChildren(...(views.length ? views.map((v) => h("li", {},
    h("button", { class: "v", type: "button", title: v.name, onclick: () => openFilter(v.spec) }, icon("bookmark"), h("span", {}, v.name)),
    ib("x", `Delete the view "${v.name}"`, async () => {
      if (!(await ask("Delete view?", [h("p", {}, `Delete the saved view "${v.name}"? The emails aren't touched.`)], "Delete", true))) return;
      await api("views/delete", { name: v.name }).catch((e) => toast(e.message));
      loadViews();
    }))) : [h("li", { class: "none" }, "Save a filter to see it here.")]));
}
async function saveView() {
  const name = h("input", { placeholder: "e.g. Old newsletters", maxlength: "100" });
  if (!(await ask("Save this filter as a view", [h("label", {}, "Name", name), h("p", { class: "muted small" }, "It's listed in the sidebar.")], "Save")) || !name.value.trim()) return;
  try { await api("views/save", { name: name.value.trim(), spec: S.fl.spec }); toast("View saved"); loadViews(); } catch (e) { toast(e.message); }
}
async function filterRule() {
  await loadFolders();
  const to = h("input", { list: "folder-list", placeholder: "optional folder" });
  const skip = h("input", { type: "checkbox", checked: true }), read = h("input", { type: "checkbox" });
  if (!(await ask("Make a rule from this filter", [h("p", {}, "Gmail search: ", h("code", {}, S.fl.res.gmail_query)), h("label", {}, "File into folder", to),
    h("label", { class: "check" }, skip, "Skip the inbox"), h("label", { class: "check" }, read, "Mark read"),
    h("p", { class: "muted small" }, "Emails already matching are filed now; new ones through a Gmail filter.")], "Make rule"))) return;
  const r = await runJob(api("filter/rule", { spec: S.fl.spec, folder: to.value.trim() || null, skip_inbox: skip.checked, mark_read: read.checked }));
  if (r) toast(r.description || "Rule added");
}

// ---------- menus, theme ----------
function closeMenu() {
  $("#side").classList.remove("open");
  $("#menu-btn").setAttribute("aria-expanded", "false");
}
function applyTheme(t) {
  document.documentElement.dataset.theme = t;
  $("#theme-label").textContent = t === "dark" ? "Light mode" : "Dark mode";
}

async function refreshAll() {
  await refreshStatus();
  S.allSenders = null;
  const jobs = [reloadList(), loadFolders().then(loadMerges), loadRules(), loadLargest(), refreshHistory(), loadWins(), loadStorage(), loadViews()];
  if (S.tab === "filter") jobs.push(runFilter());
  await Promise.all(jobs);
}

// ---------- wiring ----------
applyTheme(localStorage.getItem("gc-theme") || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light"));
$("#theme-btn").onclick = () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  applyTheme(next);
  localStorage.setItem("gc-theme", next);
};
$$(".tabs button").forEach((b) => b.onclick = () => {
  S.tab = b.dataset.tab;
  saveUI({ tab: S.tab });
  $$(".tabs button").forEach((x) => { x.classList.toggle("on", x === b); x.setAttribute("aria-selected", String(x === b)); });
  $$(".tab").forEach((t) => t.classList.toggle("hidden", t.id !== "tab-" + b.dataset.tab));
  if (S.tab === "filter" && !S.fl.res) runFilter();
  renderBulk();
  closeMenu();
});
$("#menu-btn").onclick = () => {
  const open = $("#side").classList.toggle("open");
  $("#menu-btn").setAttribute("aria-expanded", String(open));
};
$("#acct-btn").onclick = (e) => { e.stopPropagation(); toggleAcctMenu(); };
document.addEventListener("click", (e) => { if (!e.target.closest(".acct")) toggleAcctMenu(false); });
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!$("#acct-menu").classList.contains("hidden")) { toggleAcctMenu(false); $("#acct-btn").focus(); }
  else if ($("#side").classList.contains("open") && !document.querySelector("dialog[open]")) closeMenu();
});
// Enter in a dialog's text field confirms (rather than hitting the first button, Cancel)
$("#dlg-form").addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || e.target.tagName !== "INPUT" || e.target.type === "checkbox") return;
  e.preventDefault();
  if (!$("#dlg-ok").classList.contains("hidden")) $("#dlg-ok").click();
});
$("#ai-form").addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target.tagName === "INPUT") e.preventDefault(); });
$("#sync-btn").onclick = () => sync(false);

// senders: restore the remembered filters, then wire them
if (UI.search) $("#f-search").value = UI.search;
if (UI.sort) $("#f-sort").value = UI.sort;
if (UI.min) $("#f-min").value = UI.min;
if (UI.older) $("#f-older").value = UI.older;
if (UI.subs) $("#f-subs").checked = true;
$$("#group-by button").forEach((b) => b.classList.toggle("on", b.dataset.g === S.groupBy));
$("#senders-table").closest(".table-wrap").classList.toggle("hidden", S.groupBy === "domain");
$("#domains-wrap").classList.toggle("hidden", S.groupBy !== "domain");
const rememberSenders = () => saveUI({ search: $("#f-search").value, sort: $("#f-sort").value, min: $("#f-min").value, older: $("#f-older").value, subs: $("#f-subs").checked });
let searchT;
$("#f-search").oninput = () => { clearTimeout(searchT); searchT = setTimeout(() => { rememberSenders(); reloadList(); }, 250); };
$("#f-search").onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); clearTimeout(searchT); rememberSenders(); reloadList(); } };
for (const id of ["#f-sort", "#f-min", "#f-subs", "#f-older"]) $(id).onchange = () => { rememberSenders(); reloadList(); };
$$("#group-by button").forEach((b) => b.onclick = () => setGroupBy(b.dataset.g));
$("#export-btn").onclick = () => download("export.csv", null, "gmail-senders.csv");
$("#sel-all").onchange = (e) => { S.senders.forEach((s) => e.target.checked ? S.selected.add(s.from_addr) : S.selected.delete(s.from_addr)); renderSenders(); };
$("#bulk-clear").onclick = () => {
  clearSelection();
  renderBulk();
  if (S.tab === "senders") renderSenders(); else if (S.tab === "filter") renderFilter(); else if (S.tab === "largest") loadLargest();
};
$$("[data-bulk]").forEach((b) => b.onclick = () => {
  const s = selection();
  if (!s.n) return;
  if (b.dataset.bulk === "move") return moveDialog(s.target);
  if (b.dataset.bulk === "label") return labelDialog(s.target);
  planApply({ kind: b.dataset.bulk, target: s.target });
});
$$("#ai-backend button").forEach((b) => b.onclick = () => setAiBackend(b.dataset.b));
$("#ai-run").onclick = classify;
$("#ai-settings-btn").onclick = () => { closeMenu(); openAiSettings(); };
$("#ai-l-preset").onchange = () => {
  const p = S.aiSettings.presets.local[$("#ai-l-preset").value];
  if (p) $("#ai-l-url").value = p.base_url;
  loadLocalModels("");
};
$("#ai-l-url").onchange = () => loadLocalModels($("#ai-l-model").value);
$("#ai-c-provider").onchange = () => {
  const p = S.aiSettings.presets.cloud[$("#ai-c-provider").value];
  if (p) { $("#ai-c-url").value = p.base_url; $("#ai-c-model").value = p.model; }
};
$$("#ai-default button").forEach((b) => b.onclick = () => { if (b.disabled) return; AI.def = b.dataset.b; renderAiDefault(); });
$("#ai-l-test").onclick = () => testAi("local");
$("#ai-c-test").onclick = () => testAi("cloud");
$("#ai-save").onclick = async () => { if (await saveAi()) $("#ai-dlg").close(); };

$("#folder-create").onsubmit = async (e) => {
  e.preventDefault();
  try { await api("folders/create", { name: $("#folder-name").value }); $("#folder-name").value = ""; toast("Folder created"); } catch (err) { toast(err.message); }
  loadFolders();
};
$("#mv-target").onchange = () => { $("#mv-value").placeholder = { domain: "amazon.com", query: "older_than:1y category:promotions", senders: "a@x.com, b@y.com" }[$("#mv-target").value]; };
$("#move-form").onsubmit = (e) => {
  e.preventDefault();
  const kind = $("#mv-target").value, v = $("#mv-value").value.trim();
  const target = kind === "senders" ? { senders: v.split(",").map((s) => s.trim()).filter(Boolean) } : { [kind]: v };
  planApply({ kind: "move", target, label: $("#mv-to").value.trim(), source: $("#mv-source").value, include_important: $("#mv-important").checked });
};
$("#st-load").onclick = loadStructure;
$("#st-apply").onclick = applyStructure;
// the main switch sets every folder's Auto-file; any change updates the count of rules to be created
$("#st-filters").onchange = () => { $$("#structure .st-auto").forEach((i) => { i.checked = $("#st-filters").checked; }); stCount(); };
$("#structure").addEventListener("change", stCount);
$("#structure").addEventListener("input", stCount);
$("#tidy-merge-sel").onclick = () => mergeGroups($$("#tidy .tidy-sel:checked").map((c) => tidyGroup(Number(c.closest(".tidy-item").dataset.i))));
$("#r-match").onchange = () => { $("#r-pattern").placeholder = { sender: "news@example.com", domain: "example.com", query: "from:example.com has:attachment" }[$("#r-match").value]; };
$("#rule-form").onsubmit = async (e) => {
  e.preventDefault();
  const days = parseInt($("#r-days").value || "0", 10);
  const r = await runJob(api("rules/add", { match: $("#r-match").value, pattern: $("#r-pattern").value, folder: $("#r-folder").value.trim() || null,
    skip_inbox: $("#r-skip").checked, mark_read: $("#r-read").checked, retention_days: days || null, retention_action: days ? $("#r-ret").value : null }));
  if (r) { toast(r.description + (r.applied ? ` · ${plural(r.applied.changed, "email")} filed now` : "")); $("#rule-form").reset(); }
};
$("#ret-preview").onclick = retentionPreview;

// largest
let lgT;
for (const id of ["#lg-min", "#lg-older"]) $(id).oninput = () => { clearTimeout(lgT); lgT = setTimeout(loadLargest, 300); };
$("#lg-sel-all").onchange = (e) => { S.lg.rows.forEach((m) => e.target.checked ? S.lg.sel.add(m.id) : S.lg.sel.delete(m.id)); loadLargest(); };
$("#lg-filter").onclick = () => openFilter(Object.keys(largestSpec()).length ? largestSpec() : { larger_mb: 1 }, "size_desc");

// history
$("#h-kind").onchange = refreshHistory;
$("#h-days").onchange = refreshHistory;

// filter: every control re-runs the search, debounced
for (const id of FL_INPUTS) {
  const el = $("#" + id);
  el.addEventListener(el.tagName === "SELECT" ? "change" : "input", () => filterChanged());
  if (el.tagName === "INPUT") el.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); filterChanged(0); } });
}
$("#fl-clear").onclick = () => { writeSpec({}); filterChanged(0); };
$("#fl-sel-page").onchange = (e) => {
  if (!S.fl.res) return;
  if (!e.target.checked) { S.fl.all = false; S.fl.sel.clear(); } else S.fl.res.rows.forEach((m) => S.fl.sel.add(m.id));
  renderFilter();
};
$$("#filter-table .sort").forEach((b) => b.onclick = () => {
  const k = b.dataset.sort;
  S.fl.sort = k === "sender" ? "sender" : S.fl.sort === `${k}_desc` ? `${k}_asc` : `${k}_desc`;
  S.fl.offset = 0;
  runFilter();
});
$("#fl-save").onclick = saveView;
$("#fl-rule").onclick = filterRule;
$("#fl-export").onclick = () => download("filter/export", { spec: S.fl.spec }, "filtered-emails.csv");

// start
renderToggles();
if (UI.flSpec) writeSpec(UI.flSpec);
setInterval(renderLastSync, 60000);
showSkeletons();
pollJobs();  // pick up jobs already running (e.g. after a reload)
loadAccounts();
api("ai/settings").then((s) => { S.aiSettings = s; S.ai = s.default_backend; renderAiToggle(); }).catch(() => {});
if (UI.tab && UI.tab !== "wins") showTab(UI.tab);
refreshAll().then(() => {
  S.loaded = true;
  const st = S.status;
  // first run: read the mailbox; otherwise catch up when the last sync was over an hour ago
  if (!st.synced || !st.last_sync || Date.now() / 1000 - st.last_sync > 3600) sync(false);
}).catch((e) => toast(e.message));
