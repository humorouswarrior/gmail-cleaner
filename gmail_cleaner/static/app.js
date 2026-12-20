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

// links the page may show: web pages, mail, and the app's own paths; never javascript:, data:, vbscript:, …
function safeUrl(v) {
  const u = String(v || "").trim();
  if (/^(https?:\/\/|mailto:)/i.test(u)) return true;
  return /^\/(?!\/)/.test(u) || /^#/.test(u);  // same-site path (not //host) or a fragment
}
const openSafe = (u) => { if (safeUrl(u) && !/^[/#]/.test(String(u).trim())) window.open(u, "_blank", "noopener,noreferrer"); };
function h(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if ((k === "href" || k === "src" || k === "action") && !safeUrl(v)) continue;  // never javascript:, data:, …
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
const ext = (href, text, title) => (safeUrl(href) && !/^[/#]/.test(String(href).trim())
  ? h("a", { href, target: "_blank", rel: "noopener noreferrer", title: title || null }, text) : null);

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
  if (!r.ok) {
    const err = Object.assign(new Error(j.error || r.statusText), { status: r.status });
    hostedCount(path, false, err);
    throw err;
  }
  hostedCount(path, true);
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
  $("#demo-banner").classList.toggle("hidden", !st.demo && !st.hosted);
  if (st.hosted) renderHosted();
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

// ---------- the hosted app: a demo mailbox per visitor, or a signed-in (allowlisted) Gmail account ----------
const HOSTED_AI = new Set(["ai/classify", "ai/test", "nl/command", "nl/filter", "nl/preview"]);
function aiLeft() {
  const st = S.status;
  return st && st.hosted && st.ai_per_day ? Math.max(0, st.ai_per_day - (st.ai_used_today || 0)) : null;
}
function renderHosted() {
  const st = S.status, demo = st.session !== "real";
  $("#auto-btn").classList.add("hidden");  // no background timers on a shared server
  const left = aiLeft();
  const quota = left === null ? null : h("span", { class: "hosted-quota", title: "Cloud AI requests this session can still make today" },
    left ? `AI requests left today: ${left} of ${st.ai_per_day}` : `No AI requests left today (the limit is ${st.ai_per_day}); try again tomorrow`);
  const banner = $("#demo-banner");
  banner.classList.toggle("signed-in", !demo);
  fill(banner, [icon("info"),
    h("span", {}, demo ? "Demo mailbox: synthetic mail. Nothing touches a real account." : `Signed in as ${st.email}. Changes apply to your real Gmail, with a preview first.`),
    quota ? h("span", { class: "muted" }, " · ") : null, quota,
    h("span", { class: "spacer" }),
    demo && st.can_sign_in ? h("a", { class: "btn sm", href: "/oauth/start" }, icon("user"), "Sign in with Google") : null]);
  const btn = $("#acct-btn"), menu = $("#acct-menu");
  btn.disabled = false;
  btn.setAttribute("aria-label", demo ? "Demo mailbox: start over or sign in" : `Account ${st.email}: sign out`);
  menu.replaceChildren(...[
    h("div", { class: "cur" }, demo ? "A demo mailbox, just for this browser" : "Signed in as " + st.email),
    demo && st.can_sign_in ? h("a", { role: "menuitem", class: "menu-link", href: "/oauth/start" }, icon("user"), "Sign in with Google") : null,
    h("div", { class: "sep" }),
    h("button", { role: "menuitem", type: "button", onclick: () => hostedSignOut(false) }, icon("logout"), demo ? "Start over with a fresh demo mailbox" : "Sign out"),
    demo ? null : h("button", { role: "menuitem", type: "button", onclick: () => hostedSignOut(true) }, icon("trash"), "Sign out and forget me"),
  ].filter(Boolean));
}
async function hostedSignOut(revoke) {
  toggleAcctMenu(false);
  const demo = S.status.session !== "real";
  const [title, text] = demo ? ["Start over?", "Your demo mailbox and everything done in it is discarded, and a fresh one is made."]
    : revoke ? ["Sign out and forget me?", "Signs you out, removes your saved sign-in and cached mail list from this server, and asks Google to revoke its access. Your Gmail itself is unchanged."]
      : ["Sign out?", "You'll need to sign in with Google again to come back to your mailbox."];
  if (!(await ask(title, [h("p", {}, text)], demo ? "Start over" : "Sign out", !demo))) return;
  try { await api("logout" + (revoke ? "?revoke=1" : ""), {}); } catch (e) { return toast(e.message); }
  location.replace("/");
}
// count a cloud request against the hosted daily limit as it's made (the server keeps the real count)
function hostedCount(path, ok, err) {
  const st = S.status;
  if (!st || !st.hosted || !HOSTED_AI.has(path.split("?")[0])) return;
  if (ok) st.ai_used_today = (st.ai_used_today || 0) + 1;
  else if (err && err.status === 429 && /AI requests/.test(err.message)) st.ai_used_today = st.ai_per_day;
  else return;
  renderHosted();
}

async function loadAccounts() {
  if (S.status && S.status.hosted) return;  // the hosted app has no account switcher (see renderHosted)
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
        h("div", { class: "why" + (s.ai ? " ai" : "") }, s.ai ? s.ai.summary : s.why), h("div", { class: "ss-slot", "data-addr": s.from_addr }, senderChip(s.from_addr))),
      h("td", { class: "row-actions" },
        u ? h("span", { class: "unsub-link" }, u) : null,
        ib("eye", "View their emails", () => openFilter({ from: s.from_addr })),
        ib("archive", "Archive", () => act("archive", [s.from_addr])),
        ib("move", "Move to a folder…", () => moveDialog({ senders: [s.from_addr] })),
        tagsMenu({ senders: [s.from_addr] }),
        s.has_unsubscribe ? ib("bell-off", "Unsubscribe in one click", () => unsubscribe(s.from_addr)) : null,
        ib("trash", "Move to Trash", () => act("trash", [s.from_addr]), "danger"),
        h("button", { class: "icon-btn row-caret" + (S.open.has(s.from_addr) ? " open" : ""), type: "button", "aria-expanded": String(S.open.has(s.from_addr)),
          title: "More about this sender", "aria-label": "More about " + s.from_addr, onclick: () => toggleDetail(s.from_addr) }, icon("chevron")))));
    if (S.open.has(s.from_addr)) rows.push(h("tr", { class: "detail", "data-detail": s.from_addr }, h("td", { colspan: 8 }, h("span", { class: "skel w40" }))));
  }
  tb.replaceChildren(...rows);
  for (const a of S.open) fillDetail(a);
  $("#senders-empty").classList.toggle("hidden", S.senders.length > 0);
  $("#sel-all").checked = S.senders.length > 0 && S.senders.every((s) => S.selected.has(s.from_addr));
  renderBulk();
  loadSenderSuggestions();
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
    senderDetailBox(addr, true, { samples: false }),
    rec ? h("div", { class: "suggest" }, icon("folder"), h("span", {}, "Suggested folder: ", h("b", {}, rec.folder)), sourcePill(rec.source),
      h("span", { class: "muted small" }, rec.reason), h("span", { class: "spacer" }),
      h("button", { class: "btn sm primary", type: "button", onclick: () => planApply({ kind: "move", target: { senders: [addr] }, label: rec.folder }) }, "Move to " + rec.folder)) : null,
    d.messages.length ? mailList(d.messages, { actions: true }) : h("p", { class: "muted" }, "No emails from them in the cache."),
    h("div", { class: "row" },
      h("button", { class: "btn sm", type: "button", onclick: () => act("read", [addr]) }, "Mark all read"),
      h("button", { class: "btn sm", type: "button", onclick: () => labelDialog({ senders: [addr] }) }, "Label…"),
      h("span", { class: "more-wrap" }, h("button", { class: "btn sm more-btn", type: "button", "aria-haspopup": "menu",
        onclick: (e) => openTagMenu(e.currentTarget.parentNode, { senders: [addr] }) }, icon("bookmark"), "Star, important, labels…")),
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
  starred: "You starred these.",
  important: "Gmail marked these important.",
  "people you write to": "You've written to these senders.",
  protected: "You protected these senders.",
  "your own sent mail": "Mail you sent from this account.",
};
// shown once a box is ticked: the categories worth a second look
const INCLUDE_CAUTION = { starred: "Starred emails are usually ones you wanted to keep.", sent: "These are emails you sent." };
const REASON_KEY = { starred: "starred", important: "important", protected: "protected", "people you write to": "people", "your own sent mail": "sent" };
const INCLUDE_LABEL = { starred: "starred", important: "important", protected: "protected", people: "people you write to", sent: "your own sent mail" };

// "N left alone — show": one line per reason, each with "Include these too" (ticking re-plans with that
// category in) and a link that expands to the emails themselves. Included categories stay listed, ticked,
// so they can be left alone again.
function leftAlonePanel(p, body) {
  const keys = { ...REASON_KEY, ...(p.include_keys || {}) };
  const included = new Set(p.included || body.include || []);
  const reasons = Object.entries(p.skipped || {}).filter(([why, n]) => n && !included.has(keys[why]));
  const extra = [...included].filter((k) => INCLUDE_LABEL[k]);
  if (!reasons.length && !extra.length) return null;
  const total = reasons.reduce((a, [, n]) => a + n, 0);
  const box = (key, checked) => key ? h("label", { class: "check small la-inc" },
    h("input", { type: "checkbox", checked, "data-include": key, onchange: () => closeDlg("inc:" + key) }), "Include these too") : null;
  const rows = h("div", { class: "la-rows" + (extra.length ? "" : " hidden") }, reasons.map(([why, n]) => {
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
    return h("div", { class: "la-row", "data-reason": why },
      h("div", { class: "la-line" }, h("span", {}, h("b", {}, fmtN(n)), ` ${why}`), box(keys[why], false), show),
      h("div", { class: "note-txt" }, SKIP_NOTES[why] || ""), list);
  }), extra.map((k) => h("div", { class: "la-row included", "data-reason": INCLUDE_LABEL[k] },
    h("div", { class: "la-line" }, h("span", {}, h("b", {}, "Included: "), INCLUDE_LABEL[k]), box(k, true)),
    h("div", { class: "note-txt" + (INCLUDE_CAUTION[k] ? " warn-txt" : "") }, INCLUDE_CAUTION[k] || "They're part of the count above."))));
  const toggle = h("button", { class: "linkish", type: "button", id: "dlg-left-alone", "aria-expanded": String(!!extra.length), onclick: () => {
    const hidden = rows.classList.toggle("hidden");
    toggle.textContent = hidden ? "show" : "hide";
    toggle.setAttribute("aria-expanded", String(!hidden));
  } }, extra.length ? "hide" : "show");
  const head = total ? `${plural(total, "email")} left alone` : "Nothing else left alone";
  return h("div", { class: "left-alone" }, h("div", { class: "la-head" }, icon("shield"), head, " — ", toggle), rows);
}

// what to include anyway; include_important is the older spelling of include: ["important"]
function includeOf(body) {
  const inc = new Set(body.include || []);
  if (body.include_important) inc.add("important");
  return [...inc];
}

async function planApply(body, opts = {}) {
  let p;
  const { include_important: _legacy, ...rest } = body;
  body = { ...rest, include: includeOf(body) };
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
      leftAlonePanel(p, body),
      danger && p.count ? h("p", { class: "muted small" }, "They go to Gmail's Trash and can be restored for 30 days, or undone from History.") : null,
      unsub ? h("label", { class: "check unsub-opt" }, unsub, `Also unsubscribe from these ${opts.unsubscribe.length} list${opts.unsubscribe.length === 1 ? "" : "s"} first (can't be undone)`) : null],
    p.count || unsub ? (danger ? "Move to Trash" : "Apply") : null, danger);
  if (typeof res === "string" && res.startsWith("inc:")) {  // a box was ticked: re-plan with that category in or out
    const key = res.slice(4);
    return planApply({ ...body, include: body.include.includes(key) ? body.include.filter((k) => k !== key) : [...body.include, key] }, opts);
  }
  if (res !== "ok") return null;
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
  return r || unsubRes;
}
const act = (kind, senders, extra = {}) => planApply({ kind, target: { senders }, ...extra });

function sourceSelect(id, value = "inbox") {
  const sel = h("select", { id }, h("option", { value: "inbox" }, "The inbox"), h("option", { value: "all" }, "All mail (out of every other folder)"),
    S.folders.map((f) => h("option", { value: f.id }, "Folder: " + f.name)));
  sel.value = value;
  return sel;
}
async function moveDialog(target, from = "inbox") {
  await loadFolders();
  const to = h("input", { list: "folder-list", placeholder: "Shopping/Amazon", required: true });
  const src = sourceSelect("dlg-src", from);
  const imp = h("input", { type: "checkbox" });
  const ok = await ask("Move to a folder", [h("label", {}, "To folder", to), h("label", {}, "From", src),
    h("label", { class: "check" }, imp, "Include mail Gmail marked important")], "Preview");
  if (ok && to.value.trim()) planApply({ kind: "move", target, label: to.value.trim(), source: src.value, include: imp.checked ? ["important"] : [] });
}
async function labelDialog(target) {
  await loadFolders();
  const to = h("input", { list: "folder-list", placeholder: "Receipts" });
  if (await ask("Add a label", [h("label", {}, "Label", to), h("p", { class: "muted small" }, "The mail stays where it is (inbox included).")], "Preview") && to.value.trim())
    planApply({ kind: "label", target, label: to.value.trim() });
}
async function unlabelDialog(target) {
  await loadFolders();
  const from = h("input", { list: "folder-list", placeholder: "Receipts", "aria-label": "Label to remove" });
  if (await ask("Remove a label", [h("label", {}, "Label", from), h("p", { class: "muted small" }, "Only these emails lose the label; the label itself (and its other emails) stay.")], "Preview") && from.value.trim())
    planApply({ kind: "unlabel", target, label: from.value.trim() });
}
// stars, importance, read state and labels: one small menu for any target (senders, chosen emails, a filter)
const TAG_ITEMS = [["star", "bookmark", "Star"], ["unstar", "bookmark", "Remove the star"], ["important", "info", "Mark important"], ["unimportant", "info", "Mark not important"],
  ["read", "check", "Mark read"], ["unread", "mail", "Mark unread"]];
function tagMenuItems(target) {
  const item = (ic, text, fn) => h("button", { type: "button", role: "menuitem", onclick: () => { closeFolderMenu(); fn(); } }, icon(ic), text);
  return [...TAG_ITEMS.map(([kind, ic, text]) => item(ic, text, () => planApply({ kind, target }))),
    h("div", { class: "sep" }),
    item("tag", "Add a label…", () => labelDialog(target)),
    item("tag", "Remove a label…", () => unlabelDialog(target))];
}
function openTagMenu(wrap, target, up = false) {
  const was = openMenu && openMenu.parentNode === wrap;
  closeFolderMenu();
  if (was) return;
  openMenu = h("div", { class: "menu fd-menu tag-menu" + (up ? " up" : ""), role: "menu" }, ...tagMenuItems(target));
  wrap.append(openMenu);
  $("button", openMenu).focus();
}
function tagsMenu(target, title = "Star, importance, labels…") {
  const wrap = h("span", { class: "more-wrap" });
  wrap.append(h("button", { class: "icon-btn more-btn", type: "button", title, "aria-label": title, "aria-haspopup": "menu", onclick: () => openTagMenu(wrap, target) }, icon("bookmark")));
  return wrap;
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
// The saved default (AI settings) is Local until the user picks Cloud there themselves. The sidebar toggle only chooses
// the model for this tab: using the cloud once never changes the default.
const aiDefault = () => (S.aiSettings && S.aiSettings.default_backend) || "local";
// the backend to ask for: only when this tab's choice differs from the default (so the default keeps its offline fallback)
const aiChoice = () => (S.ai && S.ai !== aiDefault() ? S.ai : undefined);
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
    b.setAttribute("aria-pressed", String(b.dataset.b === S.ai));
    b.title = b.dataset.b === "local" ? (st.ai.local ? "A model server on this machine: nothing leaves it" : "No local model server is running (see AI settings)")
      : (cloudReady ? "A cloud model: sender names, subjects and previews are sent" : "Set up cloud AI in AI settings first");
  }
  const none = !st.ai.local && !cloudReady;
  $("#ai-run").disabled = S.ai === "local" ? !st.ai.local : !cloudReady;
  const tabOnly = S.ai !== aiDefault() ? ` (this tab only; the default is ${aiDefault() === "cloud" ? "Cloud" : "Local"})` : "";
  $("#ai-note").textContent = none ? "No model available: start a local model server, or set up cloud AI in AI settings." :
    (S.ai === "cloud" ? "Cloud: sender names, subjects and previews go to the provider." : st.ai.local ? "Local: nothing leaves this machine." : "The local model server isn't running.") + tabOnly;
}
function setAiBackend(b) {
  if (b === "cloud" && !S.status.ai.cloud) return openAiSettings({ cloud: true });
  S.ai = b;
  sessionStorage.setItem("gc-ai", b);
  renderAiToggle();
}
// sending to the cloud is asked once per tab, whatever it's for
async function cloudOk(what) {
  if (sessionStorage.getItem("gc-cloud-ok")) return true;
  const ok = await ask("Use the cloud model?", [h("p", {}, what),
    h("p", { class: "muted small" }, "Full emails and attachments are never sent. The local model keeps everything on this machine. You're asked once per tab.")], "Use the cloud");
  if (ok) sessionStorage.setItem("gc-cloud-ok", "1");
  return ok;
}
// the backend a feature will use (this tab's choice, else the default), and an OK when that's the cloud
async function aiReady(what) {
  const b = S.ai || aiDefault();
  return b !== "cloud" || cloudOk(what);
}
async function classify() {
  const backend = S.ai;
  if (backend === "cloud" && !(await cloudOk("For each sender, the name and address, a few subject lines and Gmail's short previews are sent to the cloud provider."))) return;
  const senders = S.selected.size ? [...S.selected] : null;
  const r = await runJob(api("ai/classify", { backend, confirm_cloud: backend === "cloud", senders, min_count: 2, limit: 60 }));
  if (r) toast(`AI labelled ${r.classified} senders` + (r.failed.length ? `, ${r.failed.length} failed` : ""));
}

const AI = { def: "local" };
// a field the server fixes (environment variables of a hosted copy): shown, read-only, "set by the server"
function aiLocked(...names) {
  const locked = (S.aiSettings && S.aiSettings.locked_by_env) || [];
  return names.some((n) => locked.some((x) => x === n || x.replace(/[._]/g, "") === n.replace(/[._]/g, "")));
}
function lockField(el, on) {
  if (!el) return;
  if (el.tagName === "SELECT") el.disabled = on; else el.readOnly = on;
  el.classList.toggle("locked", on);
  el.title = on ? "Set by the server" : "";
  const lab = el.closest("label");
  if (lab) {
    let tag = lab.querySelector(".lock-note");
    if (on && !tag) lab.append(tag = h("span", { class: "lock-note" }, icon("shield"), "set by the server"));
    if (!on && tag) tag.remove();
  }
}
async function openAiSettings(opts = {}) {
  let s;
  try { s = await api("ai/settings"); } catch (e) { return toast(e.message); }
  S.aiSettings = s;
  AI.def = s.default_backend;
  const lp = $("#ai-l-preset"), cp = $("#ai-c-provider");
  lp.replaceChildren(...[...Object.keys(s.presets.local), "custom"].map((k) => h("option", { value: k }, k)));
  cp.replaceChildren(...Object.keys(s.presets.cloud).map((k) => h("option", { value: k }, k)));
  lp.value = s.local.preset; $("#ai-l-url").value = s.local.base_url || "";
  cp.value = s.cloud.provider; $("#ai-c-url").value = s.cloud.base_url || ""; $("#ai-c-model").value = s.cloud.model || "";
  $("#ai-l-res").textContent = ""; fill($("#ai-c-res"));
  lockField($("#ai-l-url"), aiLocked("local.base_url", "LLM_BASE_URL"));
  lockField($("#ai-l-model"), aiLocked("local.model", "LLM_MODEL"));
  lockField($("#ai-c-url"), aiLocked("cloud.base_url", "LLM_CLOUD_URL"));
  lockField($("#ai-c-model"), aiLocked("cloud.model", "LLM_CLOUD_MODEL"));
  lockField(cp, aiLocked("cloud.provider") || (aiLocked("cloud.base_url") && aiLocked("cloud.model")));
  renderKeyBox(s.cloud);
  renderAiDefault();
  const hosted = !!(S.status && S.status.hosted);  // the server's settings: shown, never changed
  $("#ai-save").classList.toggle("hidden", hosted);
  if (hosted) {
    for (const el of $$("#ai-dlg input, #ai-dlg select, #ai-dlg fieldset button, #ai-default button")) el.disabled = true;
    for (const el of $$("#ai-c-keybox")) el.classList.add("hidden");
    $("#ai-default-note").textContent = "AI settings are fixed on the hosted app: it uses the cloud model, with a daily limit per visitor.";
  }
  const dlg = $("#ai-dlg");
  if (!dlg.open) dlg.showModal();
  if (opts.cloud) {  // came from "Cloud" in the sidebar: straight to the key
    $("#ai-cloud-box").scrollIntoView({ block: "nearest" });
    const k = $("#ai-c-key");
    if (k) k.focus();
  }
  await loadLocalModels(s.local.model);
}
function renderAiDefault() {
  const locked = aiLocked("default_backend", "LLM_BACKEND");
  for (const b of $$("#ai-default button")) {
    b.classList.toggle("on", b.dataset.b === AI.def);
    b.setAttribute("aria-checked", String(b.dataset.b === AI.def));
    b.disabled = locked;
    b.title = locked ? "Set by the server" : "";
  }
  const keySet = S.aiSettings && S.aiSettings.cloud.key_set;
  const typed = $("#ai-c-key") && $("#ai-c-key").value.trim();
  $("#ai-default-note").textContent = locked ? `Set by the server: ${AI.def === "cloud" ? "Cloud" : "Local"}.`
    : AI.def === "cloud" && !keySet && !typed ? "Paste the cloud API key above first." : AI.def === "cloud" ? "AI features use the cloud model unless you pick Local in the sidebar."
      : "AI features use the local model. You can still pick Cloud for one tab from the sidebar.";
  $("#ai-default-note").classList.toggle("warn-txt", AI.def === "cloud" && !keySet && !typed && !locked);
}
function renderKeyBox(cloud) {
  const box = $("#ai-c-keybox");
  if (aiLocked("cloud_key", "cloud.key", "key", "LLM_CLOUD_KEY", "LLM_CLOUD_KEY_FILE")) {
    return box.replaceChildren(h("div", { class: "keyline" }, icon("shield"), cloud.key_set ? "Key set by the server" : "No key: the server sets it", h("span", { class: "lock-note" }, "set by the server")));
  }
  const entry = () => {
    // write-only: a password field, never pre-filled; the saved key is never sent back to the page
    const inp = h("input", { type: "password", id: "ai-c-key", placeholder: cloud.key_set ? "Paste the new key" : "Paste the API key", autocomplete: "off", spellcheck: "false",
      "aria-label": "Cloud API key", oninput: renderAiDefault });
    inp.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); saveTypedKey(true); } });
    const save = h("button", { class: "btn sm", type: "button", id: "ai-c-keysave", onclick: () => saveTypedKey(true) }, "Save key");
    return h("label", {}, "API key", h("div", { class: "keyline" }, inp, save),
      h("span", { class: "muted small" }, "Saved on this machine only (readable just by you), never shown again. Saving it doesn't change your default."));
  };
  if (!cloud.key_set) return box.replaceChildren(entry());
  box.replaceChildren(h("div", { class: "keyline" }, icon("check"), "Key saved ", h("code", {}, cloud.key_hint),
    h("span", { class: "spacer" }),
    h("button", { class: "btn sm", type: "button", onclick: () => { box.replaceChildren(entry()); $("#ai-c-key").focus(); } }, "Replace"),
    h("button", { class: "btn sm danger", type: "button", onclick: async () => {
      try { S.aiSettings = await api("ai/key", { remove: true }); renderKeyBox(S.aiSettings.cloud); renderAiDefault(); toast("API key removed"); refreshStatus(); }
      catch (e) { toast(e.message); }
    } }, "Remove")));
}
// the key typed in the box, if any, saved on its own (the default backend is left as it is)
async function saveTypedKey(announce = false) {
  const inp = $("#ai-c-key");
  const key = inp ? inp.value.trim() : "";
  if (!key) { if (announce) { toast("Paste the API key first"); if (inp) inp.focus(); } return !announce; }
  try {
    const def = AI.def;
    S.aiSettings = await api("ai/key", { key });
    inp.value = "";
    AI.def = def;  // unchanged: what's picked in the dialog stays picked, and nothing is saved as the default here
    renderKeyBox(S.aiSettings.cloud);
    renderAiDefault();
    if (announce) toast("API key saved");
    await refreshStatus();
    return true;
  } catch (e) { toast(e.message); return false; }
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
// the settings to save; withDefault: false for a Test (testing never changes the default)
function aiForm(withDefault = true) {
  const cloud = aiLocked("cloud.provider") ? {} : { provider: $("#ai-c-provider").value };
  if (!aiLocked("cloud.base_url", "LLM_CLOUD_URL") && $("#ai-c-url").value.trim()) cloud.base_url = $("#ai-c-url").value.trim();
  if (!aiLocked("cloud.model", "LLM_CLOUD_MODEL") && $("#ai-c-model").value.trim()) cloud.model = $("#ai-c-model").value.trim();
  const local = { preset: $("#ai-l-preset").value };
  if (!aiLocked("local.base_url", "LLM_BASE_URL")) local.base_url = $("#ai-l-url").value.trim();
  if (!aiLocked("local.model", "LLM_MODEL")) local.model = $("#ai-l-model").value;
  const out = { local, cloud };
  if (withDefault && !aiLocked("default_backend", "LLM_BACKEND")) out.default_backend = AI.def;
  return out;
}
async function saveAi(quiet, withDefault = true) {
  if (!(await saveTypedKey())) return false;
  if (withDefault && AI.def === "cloud" && !S.aiSettings.cloud.key_set && !aiLocked("default_backend", "LLM_BACKEND")) {
    toast("Paste and save the cloud API key first, or keep Local as the default");
    const k = $("#ai-c-key");
    if (k) k.focus();
    return false;
  }
  try {
    S.aiSettings = await api("ai/settings", aiForm(withDefault));
    if (withDefault) { S.ai = S.aiSettings.default_backend; sessionStorage.removeItem("gc-ai"); }
    if (!quiet) toast("AI settings saved");
    await refreshStatus();
    return true;
  } catch (e) { toast(e.message); return false; }
}
async function testAi(backend) {
  const out = $(backend === "local" ? "#ai-l-res" : "#ai-c-res");
  out.className = "small muted";
  out.textContent = "Testing…";
  if (!(await saveAi(true, false))) { out.textContent = ""; return; }
  const r = await api("ai/test", { backend }).catch((e) => ({ ok: false, error: e.message }));
  out.className = "small " + (r.ok ? "res-ok" : "res-bad");
  fill(out, r.ok ? `Works: ${r.model} answered in ${fmtN(r.latency_ms)} ms` : r.error,
    r.ok && backend === "cloud" && AI.def !== "cloud" && !aiLocked("default_backend", "LLM_BACKEND")
      ? [" · ", h("button", { class: "linkish", type: "button", id: "ai-make-default", onclick: () => { AI.def = "cloud"; renderAiDefault(); out.lastChild.remove(); toast("Cloud picked as the default: press Save to keep it"); } }, "Make cloud the default")] : null);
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
      h("div", { class: "st-senders" }, f.senders.map((s) => {
        const slot = h("div", { class: "st-more-slot" });
        const more = h("button", { class: "icon-btn st-more", type: "button", "aria-expanded": "false", title: "More about this sender", "aria-label": "More about " + s.address,
          onclick: () => {
            const open = more.getAttribute("aria-expanded") !== "true";
            more.setAttribute("aria-expanded", String(open));
            more.classList.toggle("open", open);
            open ? fill(slot, senderDetailBox(s.address)) : slot.replaceChildren();
          } }, icon("chevron"));
        return h("div", { class: "st-s" }, h("div", { class: "st-s-row" }, h("label", { class: "check" },
          h("input", { type: "checkbox", checked: true, "data-sender": s.address }),
          h("span", { class: "st-who" }, h("span", {}, `${s.name || s.address} `, h("span", { class: "muted small" }, `(${fmtN(s.count)})`), " ", sourcePill(s.source)),
            h("span", { class: "st-why" }, s.reason))), more), slot);
      })));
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
  const [r] = await Promise.all([api("largest?" + q), loadLargestHints()]);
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
      h("td", { class: "subject-cell" }, h("div", { class: "s" }, labelBadges(m), m.subject || "(no subject)"), m.snippet ? h("div", { class: "snip" }, m.snippet) : null, largestHint(m)),
      h("td", {}, h("div", { class: "name" }, m.from_name || m.from_addr), m.from_name ? h("div", { class: "addr" }, m.from_addr) : null),
      h("td", { class: "r" }, fmtSize(m.size)), h("td", { class: "when", title: exact(m.date) }, fmtDate(m.date)),
      h("td", { class: "row-actions" },
        h("a", { class: "icon-btn gmail-link", href: m.gmail_url, target: "_blank", rel: "noopener noreferrer", title: "Open in Gmail", "aria-label": "Open in Gmail" }, icon("external")),
        ib("archive", "Archive", () => planApply({ kind: "archive", target: t })),
        ib("move", "Move to a folder…", () => moveDialog(t)),
        ib("tag", "Label…", () => labelDialog(t)),
        tagsMenu(t),
        ib("trash", "Move to Trash", () => planApply({ kind: "trash", target: t }), "danger")));
  }));
  $("#largest-empty").classList.toggle("hidden", r.messages.length > 0);
  $("#largest-table").closest(".table-wrap").classList.toggle("hidden", !r.messages.length);
  $("#lg-sel-all").checked = r.messages.length > 0 && r.messages.every((m) => S.lg.sel.has(m.id));
  renderSafeButton();
  renderBulk();
}

// ---------- history: a timeline with the details of every step ----------
const KIND_ICON = { archive: "archive", trash: "trash", move: "move", label: "tag", read: "check", filter: "filter", unsubscribe: "bell-off", structure: "folder", rule: "bolt", untrash: "undo",
  star: "bookmark", unstar: "bookmark", important: "info", unimportant: "info", unlabel: "tag", unread: "mail" };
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
      h("div", { class: "win-main" }, h("h3", {}, h("button", { class: "linkish win-title", type: "button", title: "Details: senders, unsubscribe links, a sample", onclick: () => openWinDetail(w) }, w.title)), h("p", {}, w.detail)),
      h("div", { class: "win-nums" }, h("div", { class: "v" }, w.bytes ? fmtSize(w.bytes) : fmtN(w.messages)),
        h("div", { class: "k" }, w.bytes ? `to free · ${plural(w.messages, "email")}` : (w.messages === 1 ? "email" : "emails"))),
      h("div", { class: "win-acts" },
        h("button", { class: "btn primary", type: "button", onclick: () => reviewWin(w) }, w.action ? "Review" : "Show me"),
        w.tidy ? null : h("button", { class: "btn win-details", type: "button", onclick: () => openWinDetail(w) }, icon("eye"), "Details"),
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
  if (w.action.query) return planApply({ kind: w.action.kind, target: { query: w.action.query }, label: w.action.label || null, include: [...(S.winInc.get(w.id) || [])] });
  const out = S.winOut.get(w.id) || new Set();
  const senders = w.action.senders.filter((s) => !out.has(s));
  if (!senders.length) return toast("Every sender is unticked: tick at least one");
  const include = [...(S.winInc.get(w.id) || [])];
  planApply({ kind: w.action.kind, target: { senders }, label: w.action.label || null, include }, { unsubscribe: w.unsubscribe ? senders : null });
}
function bars(el, rows, label, value, fmt = fmtSize) {
  const max = Math.max(1, ...rows.map(value));
  el.replaceChildren(...(rows.length ? rows.map((r) => {
    const fill = h("span", { class: "fill" });
    fill.style.width = Math.max(1, (100 * value(r)) / max) + "%"; // CSSOM: allowed by the CSP, unlike style attributes
    return h("div", { class: "sbar" }, h("span", { class: "bl", title: label(r) }, label(r)), h("span", { class: "track" }, fill), h("span", { class: "bv" }, fmt(value(r))));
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
  const jobs = [reloadList(), loadFolders().then(loadMerges), loadRules(), loadLargest(), refreshHistory(), loadWins(), loadStorage(), loadViews(), loadFolderPage()];
  if (S.tab === "cleanup") jobs.push(loadCleanup());
  if (S.tab === "filter") jobs.push(runFilter());
  if (S.tab === "rules") jobs.push(loadRuleSuggestions());
  if (S.tab === "wins") jobs.push(loadAiPicks());
  if ($("#fp-dlg").open && S.fp.data) jobs.push(api("folders/panel?id=" + encodeURIComponent(S.fp.data.folder.id)).then((d) => { S.fp.data = d; renderFolderPanel(d); }).catch(() => {}));
  await Promise.all(jobs);
}

// ---------- folders: every folder in a tree, with rename, move, merge and delete ----------
S.fd = { rows: [], sel: new Set(), closed: new Set(), q: "", sort: UI.fdSort || "name", editing: null, suggestions: [] };

async function loadFolderPage() {
  let r;
  try { r = await api("folders/manage"); } catch (e) { return fill($("#fd-tree"), h("li", { class: "muted" }, e.message)); }
  S.fd.rows = r.folders;
  S.fd.suggestions = r.suggestions || [];
  const ids = new Set(r.folders.map((f) => f.id));
  for (const id of [...S.fd.sel]) if (!ids.has(id)) S.fd.sel.delete(id);
  const o = r.overview;
  const unread = r.folders.reduce((a, f) => a + (f.unread || 0), 0);
  const emptyBtn = o.empty ? h("button", { class: "btn sm", type: "button", id: "fd-del-empty", onclick: () => deleteFolders(o.empty_ids, `Delete ${plural(o.empty, "empty folder")}?`) },
    icon("trash"), `Delete ${fmtN(o.empty)} empty`) : null;
  fill($("#fd-cards"),
    h("div", { class: "card" }, h("div", { class: "k" }, icon("folders"), "Folders"), h("div", { class: "v" }, fmtN(o.count))),
    h("div", { class: "card" }, h("div", { class: "k" }, icon("folder"), "Empty folders"), h("div", { class: "v card-v-row" }, fmtN(o.empty), emptyBtn)),
    h("div", { class: "card" }, h("div", { class: "k" }, icon("folder"), "Small folders"), h("div", { class: "v" }, fmtN(o.small)), h("div", { class: "sub" }, "1–3 emails each")),
    h("div", { class: "card" }, h("div", { class: "k" }, icon("mail"), "Unread in folders"), h("div", { class: "v" }, fmtN(unread))));
  renderFolderSuggestions();
  renderFolderTree();
}

function renderFolderSuggestions() {
  const list = S.fd.suggestions;
  $("#fd-sugg-panel").classList.toggle("hidden", !list.length);
  fill($("#fd-sugg"), list.map((m) => h("div", { class: "tidy-item no-cb" },
    h("div", {},
      h("div", { class: "from" }, "Merge ", m.merge.map((f) => pill("", `${f.name} · ${fmtN(f.count)}`))),
      h("div", { class: "into" }, "into ", h("b", {}, m.into.name)),
      h("div", { class: "reason" }, m.reason)),
    h("button", { class: "btn sm", type: "button", onclick: () => folderOp({ op: "merge_many", ids: m.merge.map((f) => f.id), into: m.into.id }) }, icon("move"), "Merge"))));
}

// the rows to show: the tree (siblings sorted), or the matches when searching
function folderRows() {
  const q = S.fd.q.trim().toLowerCase();
  const rows = S.fd.rows;
  const cmp = { name: (a, b) => a.leaf.localeCompare(b.leaf, undefined, { sensitivity: "base" }),
    count: (a, b) => (b.total || 0) - (a.total || 0) || a.leaf.localeCompare(b.leaf), size: (a, b) => (b.size || 0) - (a.size || 0) || a.leaf.localeCompare(b.leaf) }[S.fd.sort];
  if (q) return rows.filter((f) => f.name.toLowerCase().includes(q)).sort(cmp).map((f) => ({ f, flat: true }));
  const names = new Set(rows.map((f) => f.name));
  const kids = new Map();
  for (const f of rows) {
    const parent = f.parent && names.has(f.parent) ? f.parent : "";  // a parent Gmail lost: show it at the top
    if (!kids.has(parent)) kids.set(parent, []);
    kids.get(parent).push(f);
  }
  const out = [];
  const walk = (parent, depth) => {
    for (const f of (kids.get(parent) || []).sort(cmp)) {
      out.push({ f, depth, hasKids: kids.has(f.name) });
      if (!S.fd.closed.has(f.name)) walk(f.name, depth + 1);
    }
  };
  walk("", 0);
  return out;
}

function renderFolderTree() {
  const rows = folderRows();
  $("#fd-empty").classList.toggle("hidden", rows.length > 0);
  $("#fd-empty b").textContent = S.fd.rows.length ? "No folder matches" : "No folders yet";
  fill($("#fd-tree"), rows.map(({ f, depth, hasKids, flat }) => {
    const sel = S.fd.sel.has(f.id);
    const caret = hasKids ? h("button", { class: "icon-btn caret" + (S.fd.closed.has(f.name) ? " shut" : ""), type: "button",
      "aria-label": (S.fd.closed.has(f.name) ? "Expand " : "Collapse ") + f.name, "aria-expanded": String(!S.fd.closed.has(f.name)),
      onclick: () => { S.fd.closed.has(f.name) ? S.fd.closed.delete(f.name) : S.fd.closed.add(f.name); renderFolderTree(); } }, icon("chevron"))
      : h("span", { class: "caret-gap" });
    const editing = S.fd.editing === f.id;
    const name = editing ? renameEditor(f) : h("button", { class: "fd-name", type: "button", title: `Organize ${f.name}`, onclick: () => openFolderPanel(f) }, icon("folder"),
      flat && f.parent ? h("span", { class: "muted" }, f.parent + "/") : null, h("span", { class: "leaf" }, f.leaf));
    const ind = h("div", { class: "fd-main" }, h("input", { type: "checkbox", checked: sel, "aria-label": "Select " + f.name,
      onchange: (e) => { e.target.checked ? S.fd.sel.add(f.id) : S.fd.sel.delete(f.id); e.target.closest("li").classList.toggle("sel", e.target.checked); fdSelBar(); } }),
      caret, name);
    ind.style.paddingLeft = (flat ? 0 : depth * (innerWidth <= 560 ? 12 : 20)) + "px";  // CSSOM: allowed by the CSP, unlike style attributes
    return h("li", { class: "fd-row" + (sel ? " sel" : ""), "data-folder": f.name },
      ind,
      h("span", { class: "fd-num", title: "Emails" }, fmtN(f.total || 0)),
      h("span", { class: "fd-num fd-unread" + (f.unread ? "" : " zero"), title: "Unread" }, f.unread ? fmtN(f.unread) : "–"),
      h("span", { class: "fd-num hide-sm", title: "Size" }, f.size ? fmtSize(f.size) : "–"),
      h("span", { class: "fd-when hide-sm", title: f.newest ? exact(f.newest) : "" }, f.newest ? fmtDate(f.newest) : "–"),
      h("span", { class: "row-actions fd-actions" },
        h("a", { class: "icon-btn gmail-link hide-sm", href: f.gmail_url, target: "_blank", rel: "noopener noreferrer", title: "Open in Gmail", "aria-label": `Open ${f.name} in Gmail` }, icon("external")),
        ib("eye", `Show the emails in ${f.name}`, () => openFilter({ label_ids: [f.id] }), "hide-sm"),
        ib("tag", `Rename ${f.name}`, () => { S.fd.editing = f.id; renderFolderTree(); }),
        moreMenu(f)));
  }));
  const shown = new Set(rows.map((r) => r.f.id));
  $("#fd-sel-all").checked = rows.length > 0 && rows.every((r) => S.fd.sel.has(r.f.id));
  $("#fd-sel-all").indeterminate = !$("#fd-sel-all").checked && [...S.fd.sel].some((id) => shown.has(id));
  fdSelBar();
  const ed = $("#fd-tree .fd-edit input");
  if (ed) { ed.focus(); ed.select(); }
}

function renameEditor(f) {
  const input = h("input", { value: f.name, "aria-label": "New name for " + f.name });
  const save = async () => {
    const v = input.value.trim().replace(/\/+$/, "");
    S.fd.editing = null;
    if (!v || v === f.name) return renderFolderTree();
    renderFolderTree();
    await folderOp({ op: "rename", id: f.id, name: v });
  };
  input.onkeydown = (e) => {
    if (e.key === "Enter") { e.preventDefault(); save(); }
    if (e.key === "Escape") { e.preventDefault(); S.fd.editing = null; renderFolderTree(); }
  };
  return h("span", { class: "fd-edit" }, input,
    h("button", { class: "btn sm primary", type: "button", onclick: save }, "Save"),
    h("button", { class: "btn sm", type: "button", onclick: () => { S.fd.editing = null; renderFolderTree(); } }, "Cancel"),
    f.children ? h("span", { class: "muted small" }, `also renames ${plural(f.children, "sub-folder")}`) : null);
}

// the ⋯ menu: the rarer actions
let openMenu = null;
function closeFolderMenu() { if (openMenu) { openMenu.remove(); openMenu = null; } }
document.addEventListener("click", (e) => { if (openMenu && !openMenu.contains(e.target) && !e.target.closest(".more-btn")) closeFolderMenu(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeFolderMenu(); });
function moreMenu(f) {
  const wrap = h("span", { class: "more-wrap" });
  const btn = h("button", { class: "icon-btn more-btn", type: "button", title: "More", "aria-label": `More for ${f.name}`, "aria-haspopup": "menu", onclick: () => {
    const was = openMenu && openMenu.parentNode === wrap;
    closeFolderMenu();
    if (was) return;
    const item = (ic, text, fn, cls = "") => h("button", { type: "button", role: "menuitem", class: cls, onclick: () => { closeFolderMenu(); fn(); } }, icon(ic), text);
    openMenu = h("div", { class: "menu fd-menu", role: "menu" },
      item("spark", "Organize this folder", () => openFolderPanel(f)),
      item("external", "Open in Gmail", () => openSafe(f.gmail_url)),
      item("eye", "Show emails", () => openFilter({ label_ids: [f.id] })),
      item("plus", "New sub-folder", () => newFolder(f.name + "/")),
      item("move", "Move into…", () => moveFolderInto(f)),
      item("folders", "Merge into…", () => mergeFolderInto(f)),
      h("div", { class: "sep" }),
      item("trash", "Delete", () => deleteFolders([f.id]), "danger-txt"));
    wrap.append(openMenu);
    $("button", openMenu).focus();
  } }, icon("more"));
  wrap.append(btn);
  return wrap;
}

function fdSelBar() {
  const n = S.fd.sel.size;
  $("#fd-selbar").classList.toggle("hidden", !n);
  $("#fd-sel-n").textContent = `${plural(n, "folder")} selected`;
}

async function folderOp(body) {
  const r = await runJob(api("folders/run", body));
  if (r) toast(r.description || "Done");
  S.fd.sel.clear();
  await loadFolderPage();
  return r;
}

function folderSelect(exclude, extra) {
  const sel = h("select", {}, extra || null, S.fd.rows.filter((x) => !exclude(x)).map((x) => h("option", { value: x.id }, x.name)));
  return sel;
}

async function newFolder(prefix = "") {
  const name = h("input", { value: prefix, placeholder: "Shopping/Amazon", "aria-label": "Folder name" });
  const p = askRaw(prefix ? "New sub-folder" : "New folder", [h("label", {}, "Name", name), h("p", { class: "muted small" }, "Use / to nest: Travel/2026 makes Travel too if it's missing.")], "Create");
  name.focus();
  name.setSelectionRange(name.value.length, name.value.length);
  if ((await p) !== "ok" || !name.value.trim().replace(/\/+$/, "")) return;
  await folderOp({ op: "create", name: name.value.trim().replace(/\/+$/, "") });
}

async function moveFolderInto(f) {
  const to = folderSelect((x) => x.id === f.id || x.name.startsWith(f.name + "/") || x.name === f.parent, h("option", { value: "" }, "(Top level)"));
  if (!f.parent) to.querySelector('option[value=""]').remove();
  if (!to.options.length) return toast("There's no other folder to move it into");
  if (!(await ask(`Move "${f.name}"`, [h("label", {}, "Into", to),
    h("p", { class: "muted small" }, `It keeps its name (${f.leaf})` + (f.children ? ` and takes its ${plural(f.children, "sub-folder")} along.` : "."))], "Move"))) return;
  await folderOp({ op: "move", id: f.id, parent: to.value });
}

async function mergeFolderInto(f) {
  const to = folderSelect((x) => x.id === f.id);
  if (!to.options.length) return toast("Create another folder first");
  if (!(await ask(`Merge "${f.name}"`, [h("label", {}, `Move its ${plural(f.total || 0, "email")} into`, to),
    h("p", { class: "muted small" }, `"${f.name}" is deleted afterwards. This can't be undone automatically.`)], "Merge"))) return;
  await folderOp({ op: "merge", id: f.id, into: to.value });
}

async function mergeSelected() {
  const ids = [...S.fd.sel];
  const to = folderSelect((x) => ids.includes(x.id));
  if (!to.options.length) return toast("Leave at least one folder unticked to merge into");
  if (!(await ask(`Merge ${plural(ids.length, "folder")}`, [h("label", {}, "Into", to),
    h("p", { class: "muted small" }, "Their emails move into it, then the merged folders are deleted. This can't be undone automatically.")], "Merge"))) return;
  await folderOp({ op: "merge_many", ids, into: to.value });
}

// delete: the mail is kept (it only loses the folder); a folder with mail in it needs an explicit tick
async function deleteFolders(ids, title) {
  const fs = ids.map((id) => S.fd.rows.find((x) => x.id === id)).filter(Boolean);
  if (!fs.length) return;
  const mail = fs.reduce((a, f) => a + (f.total || 0), 0);
  const full = fs.filter((f) => f.total);
  const sure = full.length ? h("input", { type: "checkbox", id: "fd-del-sure" }) : null;
  const p = askRaw(title || (fs.length === 1 ? `Delete "${fs[0].name}"?` : `Delete ${plural(fs.length, "folder")}?`), [
    fs.length > 1 ? h("ul", { class: "plan-notes" }, fs.slice(0, 8).map((f) => h("li", {}, `${f.name} (${plural(f.total || 0, "email")})`)), fs.length > 8 ? h("li", {}, `and ${fs.length - 8} more`) : null) : null,
    h("p", {}, mail ? `The ${plural(mail, "email")} in ${fs.length === 1 ? "it are" : "them are"} kept, in All Mail and any other folders: they only lose this label.` : (fs.length === 1 ? "It's empty." : "They're all empty.")),
    fs.some((f) => f.children && !ids.includes(S.fd.rows.find((x) => x.parent === f.name)?.id)) ? h("p", { class: "muted small" }, "Sub-folders stay, at their current names.") : null,
    h("p", { class: "muted small" }, "Deleting a folder can't be undone."),
    sure ? h("label", { class: "check warn-txt" }, sure, `Yes, delete ${full.length === 1 ? "this folder" : "these folders"} even though ${full.length === 1 ? "it holds" : "they hold"} mail`) : null,
  ], fs.length === 1 ? "Delete folder" : `Delete ${fs.length} folders`, true);
  const ok = $("#dlg-ok");
  if (sure) { ok.disabled = true; sure.onchange = () => { ok.disabled = !sure.checked; }; }
  const res = await p;
  ok.disabled = false;
  if (res !== "ok") return;
  await folderOp(fs.length === 1 ? { op: "delete", id: fs[0].id, force: !!full.length } : { op: "delete_many", ids: fs.map((f) => f.id), force: !!full.length });
}

// ---------- archive & trash ----------
S.ct = { view: UI.ct === "trash" ? "trash" : "archive", arRows: [], arSel: new Set(), trRows: [], trSel: new Set(), trToken: null, trSeq: 0 };

// days in an age bucket's lower bound: the engine's own number, else read from the label ("1–2 years" → 365)
function bucketDays(b) {
  for (const k of ["older_than_days", "min_days", "days"]) if (Number.isFinite(b[k])) return b[k];
  const t = String(b.bucket || "").toLowerCase();
  if (/^(<|under|less|last|within|newer)/.test(t)) return 0;
  const m = t.match(/(\d+(?:\.\d+)?)\s*(?:[-–]\s*\d+(?:\.\d+)?\s*|\+\s*)?(d|day|w|week|m|mo|month|y|yr|year)/);
  if (!m) return null;
  const unit = { d: 1, w: 7, m: 30, y: 365 }[m[2][0]];
  return Math.round(parseFloat(m[1]) * unit);
}

function showCleanup(view) {
  S.ct.view = view;
  saveUI({ ct: view });
  $$("#ct-seg button").forEach((b) => { const on = b.dataset.ct === view; b.classList.toggle("on", on); b.setAttribute("aria-selected", String(on)); });
  $("#ct-archive").classList.toggle("hidden", view !== "archive");
  $("#ct-trash").classList.toggle("hidden", view !== "trash");
  return view === "archive" ? loadArchive() : loadTrash();
}
const loadCleanup = () => showCleanup(S.ct.view);

async function loadArchive() {
  let s;
  try { s = await api("archive/summary"); } catch (e) { return fill($("#ar-cards"), h("div", { class: "card" }, h("div", { class: "k" }, icon("info"), "Archive"), h("div", { class: "sub" }, e.message))); }
  const only = s.only_archived || { count: 0, bytes: 0 };
  const ages = (s.by_age || []).map((b) => ({ ...b, days: bucketDays(b) }));
  const olderYear = ages.filter((b) => b.days != null && b.days >= 365).reduce((a, b) => a + b.count, 0);
  fill($("#ar-cards"),
    h("div", { class: "card big" }, h("div", { class: "k" }, icon("archive"), "Archived emails"), h("div", { class: "v" }, fmtN(s.total)), h("div", { class: "sub" }, "Out of the inbox, not in Trash")),
    h("div", { class: "card big" }, h("div", { class: "k" }, icon("drive"), "Space they use"), h("div", { class: "v" }, fmtSize(s.bytes))),
    h("div", { class: "card" }, h("div", { class: "k" }, icon("folder"), "In no folder"), h("div", { class: "v" }, fmtN(only.count)),
      h("div", { class: "sub" }, fmtSize(only.bytes), only.count ? [" · ", h("button", { class: "linkish", type: "button", id: "ar-file", onclick: () => showTab("organize") }, "File the unfiled")] : null)),
    h("div", { class: "card" }, h("div", { class: "k" }, icon("calendar"), "Over a year old"), h("div", { class: "v" }, fmtN(olderYear))));
  // age bars: each with Show in Filter when the bucket has a lower bound
  const max = Math.max(1, ...ages.map((b) => b.count));
  fill($("#ar-age"), ages.length ? ages.map((b) => {
    const f = h("span", { class: "fill" });
    f.style.width = Math.max(1, (100 * b.count) / max) + "%";
    return h("div", { class: "sbar ar-sbar" }, h("span", { class: "bl", title: b.bucket }, b.bucket), h("span", { class: "track" }, f),
      h("span", { class: "bv" }, `${fmtN(b.count)} · ${fmtSize(b.bytes)}`),
      b.days != null && b.count ? h("button", { class: "linkish small", type: "button", onclick: () => openFilter({ in_inbox: false, ...(b.days ? { older_than_days: b.days } : {}) }, "date_asc") }, "Show") : h("span", {}));
  }) : h("p", { class: "muted small" }, "No archived mail."));
  // shortcuts: trash old archived mail in one go (through the usual preview)
  const count = (days) => ages.filter((b) => b.days != null && b.days >= days).reduce((a, b) => a + b.count, 0);
  fill($("#ar-shortcuts"), [[365, "1 year"], [730, "2 years"], [1825, "5 years"]].map(([days, txt]) => h("div", { class: "ct-shortcut" },
    icon("trash"), h("span", { class: "t" }, `Trash archived mail older than ${txt}`, h("small", {}, ages.length ? `about ${plural(count(days), "email")}` : "")),
    h("button", { class: "linkish small", type: "button", onclick: () => openFilter({ in_inbox: false, older_than_days: days }, "date_asc") }, "Show in Filter"),
    h("button", { class: "btn sm danger", type: "button", "data-days": days, onclick: () => planApply({ kind: "trash", target: { filter: { in_inbox: false, older_than_days: days } } }) }, "Preview"))),
  only.count ? h("div", { class: "ct-shortcut" }, icon("folder"), h("span", { class: "t" }, "File the unfiled", h("small", {}, `${plural(only.count, "email")} in no folder: Organize suggests where they go`)),
    h("button", { class: "btn sm", type: "button", onclick: () => showTab("organize") }, "Organize")) : null);
  S.ct.arRows = s.by_sender || [];
  const have = new Set(S.ct.arRows.map((r) => r.from_addr));
  for (const a of [...S.ct.arSel]) if (!have.has(a)) S.ct.arSel.delete(a);
  renderArchiveSenders();
}

function renderArchiveSenders() {
  const rows = S.ct.arRows;
  $("#ar-empty").classList.toggle("hidden", rows.length > 0);
  $("#ar-table").closest(".table-wrap").classList.toggle("hidden", !rows.length);
  $("#ar-table tbody").replaceChildren(...rows.map((r) => {
    const sel = S.ct.arSel.has(r.from_addr);
    const t = { archived_from: [r.from_addr] };
    return h("tr", { class: sel ? "sel" : "" },
      h("td", { class: "cb" }, h("input", { type: "checkbox", checked: sel, "aria-label": "Select " + (r.name || r.from_addr),
        onchange: (e) => { e.target.checked ? S.ct.arSel.add(r.from_addr) : S.ct.arSel.delete(r.from_addr); e.target.closest("tr").classList.toggle("sel", e.target.checked); arSelInfo(); } })),
      h("td", {}, h("div", { class: "sender-cell" }, avatar(r.name, r.from_addr), h("div", { class: "who" }, h("div", { class: "name" }, r.name || r.from_addr), r.name ? h("div", { class: "addr" }, r.from_addr) : null))),
      h("td", { class: "r" }, fmtN(r.count)), h("td", { class: "r" }, fmtSize(r.bytes)),
      h("td", { class: "when hide-sm", title: r.newest ? exact(r.newest) : "" }, r.newest ? fmtDate(r.newest) : ""),
      h("td", { class: "row-actions" },
        r.gmail_url ? h("a", { class: "icon-btn gmail-link", href: r.gmail_url, target: "_blank", rel: "noopener noreferrer", title: "Open in Gmail", "aria-label": "Open in Gmail" }, icon("external")) : null,
        ib("eye", "Show in Filter", () => openFilter({ from: r.from_addr, in_inbox: false })),
        ib("move", "Move to a folder…", () => moveDialog(t, "all")),
        ib("trash", "Move their archived mail to Trash", () => planApply({ kind: "trash", target: t }), "danger")));
  }));
  $("#ar-sel-all").checked = rows.length > 0 && rows.every((r) => S.ct.arSel.has(r.from_addr));
  arSelInfo();
}
function arSelInfo() {
  const n = S.ct.arSel.size;
  $("#ar-sel-info").textContent = n ? `${plural(n, "sender")} selected` : "Tick senders to trash or move their archived mail";
  $("#ar-trash").disabled = $("#ar-move").disabled = !n;
}

async function loadTrash(more = false) {
  const seq = ++S.ct.trSeq;
  if (!more) {
    S.ct.trToken = null;
    api("trash/summary").then((s) => seq === S.ct.trSeq && renderTrashHead(s)).catch((e) => fill($("#tr-head"), h("p", { class: "muted" }, e.message)));
    loadTrashSenders();
  }
  let r;
  try {
    const q = new URLSearchParams({ limit: 50 });
    if (more && S.ct.trToken) q.set("token", S.ct.trToken);
    r = await api("trash/page?" + q);
  } catch (e) { return toast(e.message); }
  if (seq !== S.ct.trSeq) return;
  S.ct.trRows = more ? S.ct.trRows.concat(r.rows) : r.rows;
  S.ct.trToken = r.next_page_token || null;
  const have = new Set(S.ct.trRows.map((m) => m.id));
  for (const id of [...S.ct.trSel]) if (!have.has(id)) S.ct.trSel.delete(id);
  renderTrashRows();
}

function renderTrashHead(s) {
  const days = s.auto_delete_days || 30;
  fill($("#tr-head"),
    h("div", { class: "th-main" },
      h("div", { class: "th-n" }, `${fmtN(s.count)} ${s.count === 1 ? "email" : "emails"} in Trash`, s.unread ? h("small", {}, `${fmtN(s.unread)} unread`) : null),
      h("p", {}, `Gmail deletes them permanently after ${days} days.`),
      h("div", { class: "th-note" }, icon("info"), "This app never deletes mail permanently, by design: emptying Trash happens in Gmail, where you can see what goes.")),
    s.gmail_url ? h("a", { class: "btn danger", id: "tr-empty-gmail", href: s.gmail_url, target: "_blank", rel: "noopener noreferrer" }, icon("external"), "Empty Trash in Gmail ↗") : null);
}

function renderTrashRows() {
  const rows = S.ct.trRows;
  $("#tr-empty").classList.toggle("hidden", rows.length > 0);
  $("#tr-table").closest(".table-wrap").classList.toggle("hidden", !rows.length);
  $("#tr-more").classList.toggle("hidden", !S.ct.trToken);
  $("#tr-table tbody").replaceChildren(...rows.map((m) => {
    const sel = S.ct.trSel.has(m.id);
    return h("tr", { class: sel ? "sel" : "" },
      h("td", { class: "cb" }, h("input", { type: "checkbox", checked: sel, "aria-label": "Select " + (m.subject || "email"),
        onchange: (e) => { e.target.checked ? S.ct.trSel.add(m.id) : S.ct.trSel.delete(m.id); e.target.closest("tr").classList.toggle("sel", e.target.checked); trSelInfo(); } })),
      h("td", { class: "subject-cell" }, h("div", { class: "s" }, m.subject || "(no subject)"), h("div", { class: "snip show-sm" }, m.from_name || m.from_addr)),
      h("td", { class: "hide-sm" }, h("div", { class: "name" }, m.from_name || m.from_addr), m.from_name ? h("div", { class: "addr" }, m.from_addr) : null),
      h("td", { class: "r hide-sm" }, m.size ? fmtSize(m.size) : ""), h("td", { class: "when", title: exact(m.date) }, fmtDate(m.date)),
      h("td", { class: "row-actions" },
        m.gmail_url ? h("a", { class: "icon-btn gmail-link", href: m.gmail_url, target: "_blank", rel: "noopener noreferrer", title: "Open in Gmail", "aria-label": "Open in Gmail" }, icon("external")) : null,
        h("button", { class: "btn sm", type: "button", onclick: () => restoreTrash([m.id]) }, icon("undo"), "Restore")));
  }));
  $("#tr-sel-all").checked = rows.length > 0 && rows.every((m) => S.ct.trSel.has(m.id));
  trSelInfo();
}
function trSelInfo() {
  const n = S.ct.trSel.size;
  $("#tr-sel-info").textContent = n ? `${plural(n, "email")} selected` : "";
  $("#tr-restore").disabled = !n;
  $("#tr-restore").lastChild.textContent = n ? `Restore ${fmtN(n)}` : "Restore";
}

async function restoreTrash(ids) {
  const r = await runJob(api("trash/restore", { ids }));
  if (!r) return;
  S.ct.trSel.clear();
  toast(`Restored ${plural(r.restored, "email")}`, r.action_id ? { label: "Undo", fn: () => undo(r.action_id) } : null);
  loadTrash();
}

async function loadTrashSenders() {
  let r;
  try { r = await api("trash/senders"); } catch (e) { r = { available: false, senders: [] }; }
  $("#tr-senders-panel").classList.toggle("hidden", !r.available || !r.senders.length);
  if (r.available) bars($("#tr-senders"), r.senders.slice(0, 10), (s) => s.from_addr, (s) => s.count, (n) => plural(n, "email"));
}

// ---------- suggestions: one-click set-up wherever they show ----------
const SUGG_SRC = { activity: ["history", "From your activity"], history: ["history", "From your activity"], ai: ["ai", "AI"], "rules-of-thumb": ["", "Rule of thumb"] };
function suggSource(src) { const [cls, text] = SUGG_SRC[src] || ["", src || ""]; return text ? pill(cls, text) : null; }
function confidence(c) {
  if (c == null || c === "") return null;
  const text = typeof c === "number" ? `${Math.round(c <= 1 ? c * 100 : c)}% sure` : `${c} confidence`;
  return h("span", { class: "conf", title: "How sure the suggestion is" }, text);
}
function ruleText(r) {
  if (!r) return "";
  const what = { sender: "From", domain: "Anyone at", query: "Matching" }[r.match] || r.match;
  const head = r.folder ? `${what} ${r.pattern} → ${r.folder}` : `${what} ${r.pattern}`;
  const parts = [head, r.skip_inbox ? "skips the inbox" : null, r.mark_read ? "marked read" : null,
    r.retention_days ? `${r.retention_action === "trash" ? "trashed" : "archived"} after ${r.retention_days} days` : null];
  return parts.filter(Boolean).join(" · ");
}
// an action's target as /api/plan takes it (a bare address or search is accepted too)
function planTarget(t) {
  if (t && typeof t === "object") return t;
  const s = String(t || "");
  return s.includes("@") && !s.includes(" ") ? { senders: [s] } : { query: s };
}
async function createRule(rule) {
  const r = await runJob(api("rules/create", { rule }));
  if (!r) return null;
  const a = r.applied;
  toast((r.description || "Rule created") + (a && a.changed ? ` · ${plural(a.changed, "email")} filed now` : ""), a && a.action_id ? { label: "Undo filing", fn: () => undo(a.action_id) } : null);
  loadRules();
  return r;
}
// a suggestion runs as it is: an action opens the usual preview, several actions are previewed in turn, a merge
// goes through the folder job, and a rule is set up (the engine checks it again first)
async function applySuggestionRule(s) {
  const r = await runJob(api("suggestions/apply", { suggestion: s }));
  if (!r) return null;
  const a = r.applied;
  toast((r.description || `Set up: ${s.title}`) + (a && a.changed ? ` · ${plural(a.changed, "email")} filed now` : ""), a && a.action_id ? { label: "Undo filing", fn: () => undo(a.action_id) } : null);
  loadRules();
  return r;
}
async function runAction(a) {
  if (a.kind === "filter" || a.kind === "show") return openFilter(a.target && a.target.filter || {});
  const t = planTarget(a.target);
  if (a.kind === "unsubscribe") return (t.senders || []).length === 1 ? unsubscribe(t.senders[0]) : null;
  return planApply({ kind: a.kind, target: t, label: a.label || null, ...(a.source ? { source: a.source } : {}) });
}
async function runSuggestion(s) {
  if (s.action) return runAction(s.action);
  if (s.actions && s.actions.length) {
    let done = 0;
    for (const a of s.actions) { if (!(await runAction(a))) break; done += 1; }
    if (done === s.actions.length && (s.rules || []).length && await ask("File their new mail there too?",
      [h("p", {}, `Set up ${plural(s.rules.length, "rule")} so new mail from these senders goes straight into the new sub-folders.`)], "Set up rules")) {
      for (const rule of s.rules) await applySuggestionRule({ title: ruleText(rule), rule });
    }
    return done;
  }
  if (s.merge) {
    const n = s.merge.from.length;
    if (!(await ask(s.title, [h("p", {}, s.why || ""), h("p", { class: "muted small" }, `${plural(n, "folder")} deleted afterwards; their mail moves into the other. This can't be undone automatically.`)], "Merge", true))) return null;
    return folderOp({ op: "merge_many", ids: s.merge.from, into: s.merge.into });
  }
  if (s.rule) return applySuggestionRule(s);
  toast("Nothing to set up for this one");
  return null;
}

// ---------- suggested rules (Rules page) ----------
S.rs = { ai: false, list: [], loading: false };
async function loadRuleSuggestions() {
  const box = $("#rs-list");
  if (!S.rs.list.length) fill(box, Array.from({ length: 2 }, () => h("div", { class: "skel skel-card" })));
  let r;
  if (S.rs.ai && !(await aiReady("Statistics about your top senders (names, addresses, counts, how often you open them, folders) are sent to the cloud provider. Never emails."))) { S.rs.ai = false; const t = $("#rs-ai"); if (t) t.checked = false; }
  try { r = await api("suggestions/rules?ai=" + (S.rs.ai ? 1 : 0) + (S.rs.ai && S.ai ? "&backend=" + S.ai : "")); }
  catch (e) { return fill(box, h("p", { class: "muted small" }, e.message)); }
  S.rs.list = r.suggestions || [];
  $("#rs-backend").textContent = r.ai ? "Using: " + r.backend_label : "";
  $("#rs-note").textContent = r.note || "";
  $("#rs-note").classList.toggle("hidden", !r.note);
  renderRuleSuggestions();
}
function renderRuleSuggestions() {
  const list = S.rs.list;
  fill($("#rs-list"), list.length ? list.map(ruleSuggCard)
    : h("div", { class: "empty slim" }, icon("check"), h("b", {}, "No suggestions right now"), h("span", {}, S.rs.ai ? "The AI had nothing to add either." : "Sync more mail, or try Ask AI for more.")));
}
function ruleSuggCard(s) {
  const n = (s.affects || {}).existing || 0, bytes = (s.affects || {}).bytes || 0;
  return h("div", { class: "sugg", "data-sugg": s.id },
    h("span", { class: "win-ic move" }, icon(s.rule && s.rule.retention_days ? "clock" : s.rule && s.rule.folder ? "folder" : "bolt")),
    h("div", { class: "sugg-main" },
      h("div", { class: "sugg-title" }, s.title),
      s.why ? h("div", { class: "sugg-why" }, s.why) : null,
      s.rule ? h("div", { class: "sugg-rule" }, ruleText(s.rule)) : null,
      h("div", { class: "sugg-meta" }, suggSource(s.source), confidence(s.confidence),
        h("span", { class: "muted small" }, n ? `affects ${plural(n, "existing email")}` + (bytes ? ` · ${fmtSize(bytes)}` : "") : "for new mail only"))),
    h("div", { class: "sugg-acts" },
      h("button", { class: "btn sm primary", type: "button", onclick: () => setupRuleSuggestion(s) }, icon("bolt"), "Set up"),
      h("button", { class: "btn sm ghost", type: "button", onclick: () => dismissRuleSuggestion(s) }, "Dismiss")));
}
async function setupRuleSuggestion(s) {
  const card = $(`.sugg[data-sugg="${CSS.escape(String(s.id))}"]`);
  if (card) card.classList.add("busy");
  const r = await runJob(api("suggestions/rules/apply", { id: s.id }));
  if (card) card.classList.remove("busy");
  if (!r) return;
  const a = r.applied;
  toast(`Set up: ${s.title}` + (a && a.changed ? ` · ${plural(a.changed, "email")} filed now` : ""), a && a.action_id ? { label: "Undo filing", fn: () => undo(a.action_id) } : null);
  S.rs.list = S.rs.list.filter((x) => x.id !== s.id);
  renderRuleSuggestions();
  loadRules();
}
async function dismissRuleSuggestion(s) {
  try { await api("suggestions/rules/dismiss", { id: s.id }); } catch (e) { return toast(e.message); }
  S.rs.list = S.rs.list.filter((x) => x.id !== s.id);
  renderRuleSuggestions();
  toast("Dismissed: it won't be suggested again", { label: "Undo", fn: async () => { await api("suggestions/rules/dismiss", { id: s.id, undo: true }).catch(() => {}); loadRuleSuggestions(); } });
}
function goSuggestedRules() {
  showTab("rules");
  loadRuleSuggestions();
  $("#rs-panel").scrollIntoView({ behavior: "smooth", block: "start" });
}

// ---------- sender rows: a "Suggested: …" chip, fetched for the rows on screen ----------
S.ss = new Map();
async function loadSenderSuggestions() {
  const want = S.senders.slice(0, 80).map((s) => s.from_addr).filter((a) => !S.ss.has(a));
  if (want.length) {
    let r;
    try { r = await api("suggestions/senders?addrs=" + encodeURIComponent(want.join(","))); } catch (e) { return; }
    for (const a of want) S.ss.set(a, r.suggestions[a] || null);
  }
  for (const slot of $$("#senders-table .ss-slot")) fill(slot, senderChip(slot.dataset.addr));
}
function senderChip(addr) {
  const s = S.ss.get(addr);
  if (!s || !s.title) return null;
  return h("button", { class: "ss-chip", type: "button", title: [s.why, s.source === "ai" ? "(AI)" : ""].filter(Boolean).join(" ") || "One click",
    onclick: (e) => { e.stopPropagation(); runSuggestion(s); } }, icon(s.rule ? "bolt" : "spark"), h("span", {}, "Suggested: " + s.title));
}

// ---------- the folder panel ----------
S.fp = { stack: [], data: null };
async function openFolderPanel(f, push = false) {
  const dlg = $("#fp-dlg");
  if (!push) S.fp.stack = [];
  else if (S.fp.data) S.fp.stack.push(S.fp.data.folder);
  $("#fp-title").textContent = f.name || "";
  $("#fp-back").classList.toggle("hidden", !S.fp.stack.length);
  fill($("#fp-body"), h("div", { class: "fp-cards" }, Array.from({ length: 4 }, () => h("div", { class: "skel skel-card" }))));
  if (!dlg.open) dlg.showModal();
  await loadFolders().catch(() => {});
  let d;
  try { d = await api("folders/panel?id=" + encodeURIComponent(f.id)); }
  catch (e) { return fill($("#fp-body"), h("div", { class: "empty" }, icon("info"), h("b", {}, "Couldn't open this folder"), h("span", {}, e.message))); }
  S.fp.data = d;
  renderFolderPanel(d);
}
function fpBack() {
  const prev = S.fp.stack.pop();
  S.fp.data = null;
  if (prev) openFolderPanel(prev, false).then(() => {});
}
function fpSection(title, extra, ...body) {
  return h("section", { class: "fp-sec" }, h("div", { class: "fp-sec-head" }, h("h4", {}, title), extra || null), ...body);
}
function renderFolderPanel(d) {
  const f = d.folder || {};
  $("#fp-title").textContent = f.name || "";
  const name = (x) => x.name || x.leaf || x.id;
  const subs = d.subfolders || [], senders = d.top_senders || [], ages = d.by_age || [], rules = d.rules || [], sugg = d.suggestions || [];
  const stat = (k, v, sub) => h("div", { class: "card" }, h("div", { class: "k" }, k), h("div", { class: "v" }, v), sub ? h("div", { class: "sub" }, sub) : null);
  const ageMax = Math.max(1, ...ages.map((b) => b.count || 0));
  fill($("#fp-body"),
    h("div", { class: "fp-cards cards" },
      stat("Emails", fmtN(f.count)), stat("Unread", fmtN(f.unread)), stat("Size", fmtSize(f.bytes)),
      stat("Oldest", f.oldest ? fmtDate(f.oldest) : "–", f.newest ? "newest " + fmtDate(f.newest) : null)),
    h("div", { class: "fp-acts" },
      h("button", { class: "btn sm primary", type: "button", id: "fp-show", onclick: () => { $("#fp-dlg").close(); openFilter({ label_ids: [f.id] }); } }, icon("eye"), "Show emails"),
      f.gmail_url ? h("a", { class: "btn sm", href: f.gmail_url, target: "_blank", rel: "noopener noreferrer" }, icon("external"), "Open in Gmail") : null,
      h("button", { class: "btn sm", type: "button", onclick: () => { $("#fp-dlg").close(); newFolder(f.name + "/"); } }, icon("plus"), "New sub-folder"),
      h("button", { class: "btn sm", type: "button", onclick: () => { $("#fp-dlg").close(); showTab("rules"); $("#r-folder").value = f.name; $("#r-pattern").focus(); } }, icon("bolt"), "Add a rule")),
    fpSection("Suggestions", h("span", { class: "muted small" }, sugg.length ? "one click each; mail changes are previewed first" : ""),
      sugg.length ? h("div", { class: "sugg-list" }, sugg.map((s) => h("div", { class: "sugg compact" },
        h("div", { class: "sugg-main" }, h("div", { class: "sugg-title" }, s.title), s.why ? h("div", { class: "sugg-why" }, s.why) : null,
          h("div", { class: "sugg-meta" }, suggSource(s.source), confidence(s.confidence))),
        h("div", { class: "sugg-acts" }, h("button", { class: "btn sm primary fp-sugg-go", type: "button", onclick: () => runSuggestion(s) },
          s.merge ? icon("folders") : s.action || s.actions ? icon("check") : icon("bolt"), s.merge ? "Merge" : s.action || s.actions ? "Apply" : "Set up")))))
        : h("p", { class: "muted small" }, "Nothing to suggest: this folder looks tidy.")),
    subs.length ? fpSection("Sub-folders", null, h("ul", { class: "fp-subs" }, subs.map((s) => h("li", {},
      h("button", { class: "linkish fp-sub", type: "button", onclick: () => openFolderPanel({ id: s.id, name: s.name }, true) }, icon("folder"), (s.name || "").split("/").pop() || name(s)),
      h("span", { class: "muted small" }, plural(s.count ?? s.total ?? 0, "email")))))) : null,
    fpSection("Top senders", null, senders.length ? h("ul", { class: "fp-senders" }, senders.map((s) => {
      const addr = s.from_addr;
      return h("li", {},
        h("div", { class: "who" }, avatar(s.name, addr), h("div", { class: "who-text" }, h("div", { class: "name" }, s.name || addr), s.name ? h("div", { class: "addr" }, addr) : null)),
        h("span", { class: "fp-n" }, fmtN(s.count ?? s.n), s.bytes || s.size ? h("small", {}, fmtSize(s.bytes || s.size)) : null),
        h("span", { class: "fp-sacts" },
          h("button", { class: "btn sm", type: "button", title: "Move their mail in this folder somewhere else", onclick: () => moveDialog({ senders: [addr] }, f.id) }, "Move out"),
          h("button", { class: "btn sm", type: "button", onclick: () => moveToSubfolder(f, s) }, "Move to sub-folder")));
    })) : h("p", { class: "muted small" }, "Empty.")),
    ages.length ? fpSection("By age", null, h("div", { class: "bars" }, ages.map((b) => {
      const fl = h("span", { class: "fill" });
      fl.style.width = Math.max(1, (100 * (b.count || 0)) / ageMax) + "%";
      return h("div", { class: "sbar" }, h("span", { class: "bl", title: b.bucket || b.label }, b.bucket || b.label), h("span", { class: "track" }, fl), h("span", { class: "bv" }, fmtN(b.count) + (b.bytes ? " · " + fmtSize(b.bytes) : "")));
    }))) : null,
    fpSection("Rules filing here", null, rules.length ? h("ul", { class: "fp-rules" }, rules.map((r) => h("li", {}, icon("bolt"), h("span", {}, ruleText(r)),
      h("button", { class: "btn sm ghost danger", type: "button", onclick: async () => { await deleteRule(r); openFolderPanel(f); } }, "Stop"))))
      : h("p", { class: "muted small" }, "No rule files mail here yet.")));
}
async function moveToSubfolder(f, s) {
  const addr = s.from_addr;
  const guess = (s.name || addr.split("@")[1] || "").split(/[.@ ]/)[0];
  const to = h("input", { list: "folder-list", value: `${f.name}/${guess ? guess[0].toUpperCase() + guess.slice(1) : ""}`, "aria-label": "Sub-folder" });
  if (!(await ask(`Move ${s.name || addr} into a sub-folder`, [h("label", {}, "Sub-folder", to), h("p", { class: "muted small" }, `Their mail in ${f.name} moves there; it's made if it doesn't exist.`)], "Preview")) || !to.value.trim()) return;
  planApply({ kind: "move", target: { senders: [addr] }, label: to.value.trim(), source: f.id });
}

// ---------- largest: hints ----------
async function loadLargestHints() {
  let r;
  try { r = await api("suggestions/largest?limit=200"); } catch (e) { S.lg.hints = {}; return; }
  S.lg.hints = r.hints || {};
}
const isSafe = (x) => x && (x.hint === "trash" || String(x.hint).startsWith("likely safe"));
function largestHint(m) {
  const x = (S.lg.hints || {})[m.id];
  if (!x || !x.hint) return null;
  const reason = String(x.reason || "").replace(/^likely safe to trash:\s*/, "");
  return h("span", { class: "lg-hint" }, pill(isSafe(x) ? "trash" : "keep", isSafe(x) ? "likely safe to trash" : "keep", x.reason), reason ? h("span", { class: "muted small" }, reason) : null);
}
function renderSafeButton() {
  const ids = Object.entries(S.lg.hints || {}).filter(([, x]) => isSafe(x)).map(([id]) => id);
  $("#lg-safe").classList.toggle("hidden", !ids.length);
  $("#lg-safe span").textContent = `Trash all likely-safe (${fmtN(ids.length)})`;
  return ids;
}

// ---------- the command bar ----------
const CMD_KIND = { archive: "Archive", trash: "Move to Trash", move: "Move", label: "Label", read: "Mark read", unsubscribe: "Unsubscribe", filter: "Show emails", show: "Show emails",
  create_folder: "Create folder", rename_folder: "Rename folder", delete_folder: "Delete folder", merge_folders: "Merge folders", mark_unread: "Mark unread",
  star: "Star", unstar: "Unstar", retention: "Clean-up rule", protect: "Protect", plan: "Several steps", rule: "New rule",
  important: "Mark important", unimportant: "Mark not important", unlabel: "Remove label", unread: "Mark unread", combo: "Several actions" };
const STEP_ICON = { create_folder: "plus", rename_folder: "folder", delete_folder: "trash", merge_folders: "folders", mark_unread: "mail", star: "bookmark", unstar: "bookmark",
  retention: "timer", protect: "shield", rule: "bolt", important: "info", unimportant: "info", unlabel: "tag" };
// the plain actions keep the full preview dialog; everything else (folders, stars, several steps, …) is previewed step by step in the bar
const FOLDERISH = new Set(["create_folder", "rename_folder", "delete_folder", "merge_folders", "protect", "retention", "rule"]);
const CLASSIC = new Set(["archive", "trash", "move", "label", "read"]);
const CMD_EXAMPLES = ["Make a Shopping folder and move Amazon, Flipkart there", "Trash promotions older than 6 months", "Mark everything from LinkedIn read", "Merge Travel and Trips"];
function openCommand() {
  const dlg = $("#cmd-dlg");
  if (document.querySelector("dialog[open]") && !dlg.open) return;
  if (!dlg.open) dlg.showModal();
  if (!S.cmd) fill($("#cmd-res"), cmdHelp());
  $("#cmd-input").focus();
  $("#cmd-input").select();
}
function cmdHelp() {
  return h("div", { class: "cmd-help" }, h("div", { class: "muted small" }, "Try:"),
    h("div", { class: "cmd-chips" }, CMD_EXAMPLES.map((t) => h("button", { class: "chip cmd-chip", type: "button", onclick: () => { $("#cmd-input").value = t; runCommand(); } }, t))),
    h("div", { class: "muted small" }, "It can file, archive, trash, star, mark read or unread, create, rename, merge and delete folders, set up rules and clean-ups, several steps at once. Nothing changes until you confirm the preview. Opens with / or Ctrl+K anywhere."));
}
async function runCommand() {
  const text = $("#cmd-input").value.trim();
  if (!text) return;
  const res = $("#cmd-res");
  fill(res, h("div", { class: "cmd-card" }, h("span", { class: "skel w60" }), h("p", {}), h("span", { class: "skel w40" })));
  let r;
  if (!(await aiReady("Your command, your folder names and a short list of your top senders are sent to the cloud provider to work out what you mean."))) return fill(res, cmdHelp());
  try { r = await api("nl/command", { text, backend: aiChoice() }); }
  catch (e) { S.cmd = null; return fill(res, h("div", { class: "cmd-err" }, icon("info"), h("div", {}, h("b", {}, "Hmm, that didn't work"), h("p", {}, e.message), h("p", { class: "muted small" }, "Try rephrasing, e.g. “archive emails from news@example.com older than 30 days”.")))); }
  S.cmd = { ...r, text };
  renderCommand(r);
}
function unsureList(u) {
  if (!u) return [];
  if (u === true) return ["I'm not completely sure I understood: check the preview."];
  return [u].flat().filter(Boolean).map(String);
}
const isClassic = (r) => !r.rule && (CLASSIC.has(r.kind) || r.kind === "filter" || r.kind === "show");
function renderCommand(r) {
  if (!isClassic(r) && !r.rule) return renderSteps(r);
  const unsure = unsureList(r.unsure);
  const isRule = !!r.rule;
  const kind = isRule ? "New rule" : CMD_KIND[r.kind] || r.kind || "Action";
  const go = isRule ? "Create rule" : r.kind === "filter" || r.kind === "show" ? "Show emails" : "Preview";
  fill($("#cmd-res"), h("div", { class: "cmd-card" },
    h("div", { class: "cmd-k" }, icon(isRule ? "bolt" : KIND_ICON[r.kind] || "spark"), kind, r.label ? h("span", { class: "muted" }, " → " + r.label) : null),
    h("p", { class: "cmd-expl" }, r.explanation || ""),
    isRule ? h("p", { class: "sugg-rule" }, ruleText(r.rule)) : null,
    unsure.length ? h("ul", { class: "cmd-unsure" }, unsure.map((u) => h("li", {}, icon("info"), h("span", {}, u)))) : null,
    h("div", { class: "cmd-foot" }, h("span", { class: "muted small" }, [r.backend_label, r.note].filter(Boolean).join(" · ")), h("span", { class: "spacer" }),
      h("button", { class: "btn primary", type: "button", id: "cmd-go", onclick: () => doCommand(r) }, go))));
}
async function doCommand(r) {
  $("#cmd-dlg").close();
  if (r.rule) return createRule(r.rule);
  const t = planTarget(r.target);
  if (r.kind === "filter" || r.kind === "show") return openFilter(t.filter || {});
  if (r.kind === "unsubscribe") {
    const who = t.senders || [];
    if (who.length === 1) return unsubscribe(who[0]);
    if (!who.length) return toast("Name the sender to unsubscribe from");
    const res = await unsubscribeMany(who);
    toast(`Unsubscribed from ${res.done}`);
    return showUnsubscribeResults(res);
  }
  planApply({ kind: r.kind, target: t, label: r.label || null, ...(r.source ? { source: r.source } : {}) });
}

// several steps (or a folder / star / clean-up command): every step previewed with its numbers, then one "Do it"
const cmdFoot = (r, ...btns) => h("div", { class: "cmd-foot" }, h("span", { class: "muted small" }, [r.backend_label, r.note].filter(Boolean).join(" · ")), h("span", { class: "spacer" }), ...btns);
async function renderSteps(r) {
  const unsure = unsureList(r.unsure);
  const head = [h("div", { class: "cmd-k" }, icon(r.kind === "plan" ? "cards" : STEP_ICON[r.kind] || KIND_ICON[r.kind] || "spark"), CMD_KIND[r.kind] || r.kind),
    h("p", { class: "cmd-expl" }, r.explanation || ""),
    unsure.length ? h("ul", { class: "cmd-unsure" }, unsure.map((u) => h("li", {}, icon("info"), h("span", {}, u)))) : null];
  const box = h("div", { class: "cmd-steps" }, h("span", { class: "skel w60" }), h("span", { class: "skel w40" }));
  fill($("#cmd-res"), h("div", { class: "cmd-card" }, ...head, box, h("div", { id: "cmd-foot-slot" })));
  let pv;
  try { pv = await api("nl/preview", { cmd_id: r.cmd_id }); }
  catch (e) { return fill(box, h("div", { class: "cmd-err" }, icon("info"), h("div", {}, h("b", {}, "Couldn't preview that"), h("p", {}, e.message)))); }
  if (S.cmd && S.cmd.cmd_id !== r.cmd_id) return;  // a newer command replaced this one
  const steps = pv.steps || [];
  fill(box, h("ol", { class: "cmd-step-list" }, steps.map((st, i) => stepCard(st, i))));
  const runnable = steps.some((st) => st.kind !== "unsubscribe");
  const go = runnable ? h("button", { class: "btn " + (pv.danger ? "danger" : "primary"), type: "button", id: "cmd-do", onclick: () => doSteps(r, pv) },
    pv.danger ? "Yes, do it" : "Do it", pv.total ? h("small", { class: "cmd-do-n" }, " · " + plural(pv.total, "email")) : null) : null;
  fill($("#cmd-foot-slot"), pv.danger && runnable ? h("p", { class: "cmd-danger" }, icon("info"),
    h("span", {}, steps.some((st) => st.kind === "delete_folder") ? "This deletes a folder: its emails stay in All Mail, only the label goes. "
      : pv.over_cap ? `This changes ${plural(pv.total, "email")}, more than ${fmtN(pv.cap)} at once. ` : "This is a big change. ",
      "Most steps can be undone from History.")) : null,
    cmdFoot(r, h("button", { class: "btn ghost", type: "button", onclick: () => $("#cmd-dlg").close() }, "Cancel"), go));
}
function stepCard(st, i) {
  const samples = (st.samples || []).slice(0, 3);
  const left = Object.entries(st.left_alone || {}).map(([why, v]) => [why, typeof v === "object" && v ? v.count ?? 0 : v]).filter(([, n]) => n);
  const links = (st.links || []).filter((l) => l.url || l.mailto);
  return h("li", { class: "cmd-step" + (st.danger ? " danger" : ""), "data-kind": st.kind },
    h("div", { class: "cmd-step-head" }, h("span", { class: "cmd-step-n" }, String(i + 1)), icon(STEP_ICON[st.kind] || KIND_ICON[st.kind] || "spark"),
      h("b", {}, st.summary || CMD_KIND[st.kind] || st.kind), h("span", { class: "spacer" }),
      st.count != null && st.kind !== "unsubscribe" && !(FOLDERISH.has(st.kind) && !st.count) ? h("span", { class: "cmd-step-count" }, plural(st.count, "email"), st.bytes ? " · " + fmtSize(st.bytes) : "") : null),
    samples.length ? h("ul", { class: "cmd-step-samples" }, samples.map((m) => h("li", {}, typeof m === "string" ? m : [m.subject || "(no subject)", m.from_addr ? h("span", { class: "muted" }, " · " + m.from_addr) : null]))) : null,
    left.length ? h("div", { class: "muted small" }, icon("shield"), " Left alone: " + left.map(([w, n]) => `${fmtN(n)} ${w}`).join(", ")) : null,
    st.kind === "unsubscribe" ? h("div", { class: "cmd-unsub" }, h("span", { class: "muted small" }, links.length ? "Click to unsubscribe on their side (nothing is sent for you):" : "No unsubscribe link found for these senders."),
      links.length ? h("ul", {}, links.map((l) => h("li", {}, h("span", {}, l.sender + " "), unsubCell(l)))) : null) : null,
    st.error ? h("div", { class: "res-bad small" }, st.error) : null);
}
async function doSteps(r, pv) {
  const btn = $("#cmd-do");
  if (btn) { btn.disabled = true; btn.textContent = "Working…"; }
  const res = await runJob(api("nl/execute", { cmd_id: r.cmd_id, big: !!pv.over_cap }));
  if (!res) { if (btn) { btn.disabled = false; btn.textContent = "Try again"; } return; }
  const results = res.results || [];
  const undoIds = (res.undo_ids || []).filter(Boolean);
  const ok = results.filter((x) => x.ok).length;
  fill($("#cmd-res"), h("div", { class: "cmd-card cmd-done" },
    h("div", { class: "cmd-k" }, icon("check"), `Done: ${ok} of ${plural(results.length, "step")}`),
    h("ol", { class: "cmd-step-list" }, results.map((x, i) => h("li", { class: "cmd-step " + (x.ok ? "ok" : "failed"), "data-kind": x.kind },
      h("div", { class: "cmd-step-head" }, h("span", { class: "cmd-step-n" }, String(i + 1)), icon(x.ok ? "check" : "info"), h("span", {}, x.summary || CMD_KIND[x.kind] || x.kind)),
      (x.unsubscribe || []).length ? h("ul", { class: "cmd-unsub" }, x.unsubscribe.map((l) => h("li", {}, h("span", {}, l.sender + " "), unsubCell(l)))) : null,
      x.error && x.error !== x.summary ? h("div", { class: "res-bad small" }, x.error) : null))),
    cmdFoot(r, undoIds.length ? h("button", { class: "btn", type: "button", id: "cmd-undo", onclick: () => undoSteps(undoIds) }, icon("undo"), "Undo all") : null,
      h("button", { class: "btn primary", type: "button", onclick: () => $("#cmd-dlg").close() }, "Close"))));
  S.cmd = null;
  toast(`Done: ${ok} of ${plural(results.length, "step")}`, undoIds.length ? { label: "Undo", fn: () => undoSteps(undoIds) } : null);
  refreshAll().catch(() => {});
}
async function undoSteps(ids) {
  const b = $("#cmd-undo");
  if (b) b.disabled = true;
  let n = 0;
  for (const id of [...ids].reverse()) {  // newest first
    const r = await runJob(api("undo", { action_id: id }));
    if (r) n += 1;
  }
  toast(`Undid ${plural(n, "step")}`);
  if (b) b.textContent = "Undone";
  refreshAll().catch(() => {});
}

// ---------- filter: describe it ----------
async function describeFilter() {
  const text = $("#fl-describe").value.trim();
  const out = $("#fl-describe-res");
  if (!text) return;
  out.classList.remove("hidden");
  fill(out, h("span", { class: "skel w60" }));
  let r;
  if (!(await aiReady("Your description and your folder names are sent to the cloud provider to fill in the filter."))) return fill(out);
  try { r = await api("nl/filter", { text, backend: aiChoice() }); }
  catch (e) { return fill(out, h("span", { class: "res-bad" }, e.message)); }
  writeSpec(r.spec || {});
  filterChanged(0);
  const unsure = unsureList(r.unsure);
  fill(out, icon("check"), h("span", {}, r.explanation || "Filled in."), unsure.length ? h("span", { class: "warn-txt" }, " " + unsure.join(" ")) : null,
    h("span", { class: "muted small" }, " · " + (r.backend_label || "")));
}

// ---------- triage: one sender at a time ----------
S.tg = { queue: [], i: 0, total: 0, hist: [], pending: null, loaded: false };
const TG_KEYS = { k: "keep", a: "archive", u: "unsubscribe", m: "move", n: "new", t: "trash", s: "skip" };
const TG_DEFAULT = [["keep", "Keep"], ["archive", "Archive"], ["unsubscribe", "Unsubscribe"], ["move", "Move"], ["new", "New folder…"], ["trash", "Trash"], ["skip", "Skip"]];
const TG_ICON = { keep: "check", archive: "archive", unsubscribe: "bell-off", move: "move", new: "plus", trash: "trash", skip: "chevron" };
async function loadTriage() {
  fill($("#tg-card"), h("div", { class: "skel skel-card tg-skel" }));
  let r;
  try { r = await api("triage/queue?limit=40"); }
  catch (e) { return fill($("#tg-card"), h("div", { class: "empty" }, icon("info"), h("b", {}, "Triage isn't available"), h("span", {}, e.message))); }
  Object.assign(S.tg, { queue: r.queue || [], i: 0, total: (r.queue || []).length, remaining: r.remaining, hist: [], pending: null, loaded: true });
  renderTriage();
}
const TG_LETTER = { k: "keep", a: "archive", u: "unsubscribe", m: "move", n: "new", t: "trash", s: "skip" };
// an option's decision ("archive"), whether it's given as a decision or a shortcut letter
const tgKey = (x) => { if (x && typeof x === "object" && (x.new_folder || x.key === "n")) return "new"; const k = (typeof x === "string" ? x : x && (x.decision || x.key || x.kind)) || ""; return TG_LETTER[k] || k; };
// the decision a suggestion amounts to: its action's kind, or "move" for a filing rule
function tgSuggested(s) {
  const g = s.suggestion;
  if (!g) return "";
  if (typeof g === "string") return tgKey(g);
  if (g.action) return tgKey(g.action.kind);
  if (g.rule) return g.rule.folder ? "move" : "archive";
  return g.title && /^keep/i.test(g.title) ? "keep" : "";
}
function tgOptions(s) {
  const opts = (s.options && s.options.length ? s.options : TG_DEFAULT.map(([key, label]) => ({ key, label }))).map((o) => ({ ...o, key: tgKey(o) }));
  if (!opts.some((o) => o.key === "new")) {
    const at = opts.findIndex((o) => o.key === "trash");
    opts.splice(at < 0 ? opts.length : at, 0, { key: "new", label: "New folder…", new_folder: true });
  }
  if (!opts.some((o) => o.key === "skip")) opts.push({ key: "skip", label: "Skip" });
  return opts;
}
function renderTriage() {
  const t = S.tg, s = t.queue[t.i];
  $("#tg-count").textContent = t.total ? `${fmtN(Math.min(t.i + 1, t.total))} of ${plural(t.total, "sender")}` + (t.remaining > t.total ? ` (${fmtN(t.remaining)} in all)` : "") : "";
  $("#tg-bar").style.width = (t.total ? (100 * Math.min(t.i, t.total)) / t.total : 0) + "%";
  $("#tg-undo").disabled = !t.hist.length;
  if (!s) {
    return fill($("#tg-card"), h("div", { class: "empty" }, icon("check"), h("b", {}, t.total ? "All done" : "Nothing to triage"),
      h("span", {}, t.total ? `You went through ${plural(t.total, "sender")}.` : "No big senders in the inbox right now."),
      h("button", { class: "btn", type: "button", onclick: resetTriage }, "Start over")));
  }
  const sug = tgSuggested(s), why = s.suggestion && typeof s.suggestion === "object" ? s.suggestion.why || s.suggestion.reason : "";
  const sugTitle = s.suggestion && typeof s.suggestion === "object" ? s.suggestion.title : "";
  const ai = s.ai && typeof s.ai === "object" ? s.ai.summary : s.ai;
  const opts = tgOptions(s);
  const shortcut = (k) => Object.entries(TG_KEYS).find(([, v]) => v === k)?.[0];
  const subjects = (s.subjects || []).slice(0, 5);
  fill($("#tg-card"), h("article", { class: "tg-card", "data-sender": s.sender },
    h("div", { class: "tg-top" }, avatar(s.name, s.sender, s.domain),
      h("div", { class: "tg-who" }, h("div", { class: "tg-name" }, s.name || s.sender), h("div", { class: "addr" }, s.sender, s.gmail_url ? [" · ", gmailLink(s.gmail_url)] : null)),
      h("div", { class: "tg-nums" }, h("div", {}, h("b", {}, fmtN(s.count_in_inbox)), h("span", {}, "in inbox")), h("div", {}, h("b", {}, fmtN(s.unread)), h("span", {}, "unread")),
        s.newest ? h("div", {}, h("b", {}, fmtDate(s.newest)), h("span", {}, "latest")) : null)),
    subjects.length ? h("ul", { class: "tg-subjects" }, subjects.map((x) => h("li", {}, typeof x === "string" ? x : x.subject || ""))) : null,
    ai ? h("div", { class: "tg-ai" }, icon("spark"), h("span", {}, ai)) : null,
    tgMore(s),
    sug || sugTitle ? h("div", { class: "tg-sug" }, icon("spark"), "Suggested: ", h("b", {}, sugTitle || (opts.find((o) => o.key === sug) || {}).label || sug), why ? h("span", { class: "muted" }, " — " + why) : null) : null,
    h("div", { class: "tg-btns" }, opts.map((o) => h("button", { class: "btn tg-btn" + (o.key === sug ? " suggested" : "") + (o.key === "trash" ? " danger" : ""), type: "button", "data-key": o.key,
      onclick: () => triageDecide(o.key) }, icon(TG_ICON[o.key] || "spark"), h("span", {}, o.label || o.key), shortcut(o.key) ? h("kbd", {}, shortcut(o.key).toUpperCase()) : null))),
    tgIncludeRow(s),
    tgComboBox(s, opts),
    h("div", { id: "tg-confirm" })));
}
// ---- starred and important mail: left alone unless ticked (a move takes them along unless you untick)
const TG_HELD = [["starred", "starred"], ["important", "important"]];
function tgHeld(s, k) { const hd = s.held || {}; return hd[k] || 0; }
function tgIncludeRow(s) {
  s._inc = s._inc || {};
  const boxes = TG_HELD.filter(([k]) => tgHeld(s, k)).map(([k, word]) => {
    const box = h("input", { type: "checkbox", id: "tg-inc-" + k, checked: s._inc[k] === true, onchange: (e) => {
      s._inc[k] = e.target.checked;
      const pend = S.tg.pending;
      if (pend && pend.rerun) pend.rerun();
    } });
    return h("label", { class: "check small" }, box, `Include ${word} (${fmtN(tgHeld(s, k))})`);
  });
  if (!boxes.length) return null;
  return h("div", { class: "tg-inc" }, icon("shield"), h("span", { class: "muted small" }, "Starred and important mail is left alone unless included:"), ...boxes,
    h("span", { class: "muted small tg-inc-note" }, "Moves include them unless you untick."));
}
// what to include for these actions: your ticks, else starred + important come along on a move (harmless) only
function tgInclude(s, kinds) {
  s._inc = s._inc || {};
  const movey = kinds.some((k) => k === "move" || k === "new");
  const out = [];
  for (const [k] of TG_HELD) {
    if (s._inc[k] === undefined && movey && tgHeld(s, k)) { s._inc[k] = true; const b = $("#tg-inc-" + k); if (b) b.checked = true; }
    if (s._inc[k]) out.push(k);
  }
  return out;
}
// ---- several actions at once: unsubscribe + trash, move + mark read, …
const TG_COMBO = [
  ["unsubscribe", "bell-off", "Unsubscribe", "u"], ["read", "check", "Mark read", "r"], ["star", "bookmark", "Star", "s"], ["unstar", "bookmark", "Unstar", ""],
  ["important", "info", "Important", "i"], ["unimportant", "info", "Not important", ""], ["label", "tag", "Add label", "l"], ["unlabel", "tag", "Remove label", ""],
  ["move", "move", "Move to", "m"], ["archive", "archive", "Archive", "a"], ["trash", "trash", "Trash", "t"]];
const TG_NEEDS_LABEL = new Set(["label", "unlabel", "move"]);
// picking one of these turns the others off (they'd contradict it or be undone by it)
const TG_CLASH = { trash: ["move", "label", "unlabel", "star", "unstar", "important", "unimportant", "archive"], move: ["trash", "archive"], archive: ["trash", "move"],
  read: [], star: ["unstar", "trash"], unstar: ["star", "trash"], important: ["unimportant", "trash"], unimportant: ["important", "trash"], label: ["trash"], unlabel: ["trash"] };
function tgComboKinds(s) { return [...(s._combo || new Map()).keys()]; }
function tgComboToggle(s, kind) {
  s._combo = s._combo || new Map();
  if (s._combo.has(kind)) s._combo.delete(kind);
  else {
    for (const k of TG_CLASH[kind] || []) s._combo.delete(k);
    for (const [k, list] of Object.entries(TG_CLASH)) if (list.includes(kind)) s._combo.delete(k);
    const g = s.suggestion && typeof s.suggestion === "object" ? s.suggestion : {};
    const def = kind === "move" ? ((tgOptions(s).find((o) => o.key === "move") || {}).folder || (g.rule && g.rule.folder) || "") : "";
    s._combo.set(kind, def);
  }
  renderTgCombo(s);
  if (TG_NEEDS_LABEL.has(kind) && s._combo.has(kind) && !s._combo.get(kind)) { const inp = $(`#tg-cl-${kind}`); if (inp) inp.focus(); }
}
function tgComboBox(s, opts) {
  const box = h("div", { class: "tg-combo", id: "tg-combo" });
  queueMicrotask(() => renderTgCombo(s, opts));
  return box;
}
function renderTgCombo(s) {
  const box = $("#tg-combo");
  if (!box) return;
  s._combo = s._combo || new Map();
  const hasUnsub = tgOptions(s).some((o) => o.key === "unsubscribe");
  const chips = TG_COMBO.filter(([k]) => k !== "unsubscribe" || hasUnsub).map(([k, ic, text, key]) => h("button", {
    class: "chip tg-chip" + (s._combo.has(k) ? " on" : "") + (k === "trash" ? " danger" : ""), type: "button", "data-combo": k, "aria-pressed": String(s._combo.has(k)),
    title: key ? `Shift+${key.toUpperCase()}` : "", onclick: () => tgComboToggle(s, k) }, icon(ic), text));
  const inputs = [...s._combo.entries()].filter(([k]) => TG_NEEDS_LABEL.has(k)).map(([k, v]) => h("label", { class: "tg-cl" },
    { label: "Add label", unlabel: "Remove label", move: "Move to" }[k],
    h("input", { id: `tg-cl-${k}`, list: "folder-list", value: v || "", placeholder: k === "move" ? "Folder, e.g. Shopping/Amazon" : "Label", autocomplete: "off",
      oninput: (e) => s._combo.set(k, e.target.value), onkeydown: (e) => { if (e.key === "Enter") { e.preventDefault(); triageComboPreview(s); } } })));
  const n = s._combo.size;
  const scope = h("select", { id: "tg-scope", "aria-label": "Which of their emails", onchange: (e) => { s._scope = e.target.value; } },
    h("option", { value: "inbox", selected: (s._scope || "inbox") === "inbox" }, "their inbox mail"), h("option", { value: "all", selected: s._scope === "all" }, "all their mail"));
  box.replaceChildren(
    h("div", { class: "tg-combo-head" }, h("b", {}, "Do several at once"), h("span", { class: "muted small" }, "Pick actions (or Shift + their key), then Do all. Unsubscribe runs first, trash or archive last.")),
    h("div", { class: "tg-chips" }, chips),
    inputs.length ? h("div", { class: "tg-cls" }, inputs) : null,
    h("div", { class: "tg-combo-foot" }, h("span", { class: "muted small" }, "On "), scope, h("span", { class: "spacer" }),
      h("button", { class: "btn sm primary", type: "button", id: "tg-do-all", disabled: !n, onclick: () => triageComboPreview(s) }, icon("bolt"), n ? `Do all (${n})` : "Do all")));
}
function tgComboSteps(s) {
  return [...(s._combo || new Map()).entries()].map(([kind, label]) => (TG_NEEDS_LABEL.has(kind) ? { kind, label: (label || "").trim() } : { kind }));
}
async function triageComboPreview(s) {
  const t = S.tg;
  const steps = tgComboSteps(s);
  if (!steps.length) return;
  const missing = steps.find((x) => TG_NEEDS_LABEL.has(x.kind) && !x.label);
  if (missing) { const inp = $(`#tg-cl-${missing.kind}`); toast(missing.kind === "move" ? "Which folder?" : "Which label?"); if (inp) inp.focus(); return; }
  if (steps.some((x) => x.kind === "move")) await loadFolders().catch(() => {});
  const body = { sender: s.sender, actions: steps, include: tgInclude(s, steps.map((x) => x.kind)), scope: s._scope || "inbox" };
  let p;
  try { p = await api("triage/preview", body); } catch (e) { return toast(e.message); }
  const danger = steps.some((x) => x.kind === "trash");
  const left = Object.entries(p.left_alone || {}).filter(([, n]) => n).map(([why, n]) => `${fmtN(n)} ${why}`);
  const u = p.unsubscribe;
  t.pending = { s, key: "combo", combo: body, rerun: () => triageComboPreview(s) };
  fill($("#tg-confirm"), h("div", { class: "tg-confirm tg-combo-confirm" + (danger ? " danger" : "") },
    h("div", { class: "grow" }, h("b", {}, `${plural(p.steps.length, "step")} for ${s.name || s.sender}`),
      h("ol", { class: "tg-steps" }, p.steps.map((st) => h("li", {}, icon(KIND_ICON[st.kind] || STEP_ICON[st.kind] || "spark"), h("b", {}, CMD_KIND[st.kind] || st.kind), st.label ? [{ move: " to ", label: " ", unlabel: " " }[st.kind] || " ", h("b", {}, st.label)] : "",
        st.kind === "unsubscribe"
          ? h("span", { class: "muted small" }, u ? (u.one_click ? " · in one click" : u.url || u.mailto ? " · their link opens for you (nothing is sent for you)" : "") : " · no unsubscribe link found")
          : h("span", { class: "muted small" }, ` · ${plural(st.count, "email")}`)))),
      left.length ? h("div", { class: "muted small" }, icon("shield"), " Left alone: " + left.join(", ")) : null,
      (p.included || []).length ? h("div", { class: "muted small" }, icon("check"), " Including: " + p.included.join(", ")) : null),
    h("span", { class: "spacer" }),
    h("button", { class: "btn sm ghost", type: "button", onclick: triageCancel }, "Cancel", h("kbd", {}, "Esc")),
    h("button", { class: "btn sm " + (danger ? "danger solid" : "primary"), type: "button", id: "tg-ok", onclick: triageConfirm }, "Do all", h("kbd", {}, "Enter"))));
  $("#tg-ok").focus();
}
async function triageDecide(key) {
  const t = S.tg, s = t.queue[t.i];
  if (!s || t.busy) return;
  if (t.pending) return;  // answer the open confirm first
  const opt = tgOptions(s).find((o) => o.key === key) || { key };
  if (key === "keep" || key === "skip") return triageRecord(s, key, null);
  if (key === "unsubscribe") {
    t.busy = true;
    let r;
    try { r = await api("triage/decide", { sender: s.sender, decision: "unsubscribe", run: true }); } catch (e) { t.busy = false; return toast(e.message); }
    t.busy = false;
    const u = r.unsubscribe || {};
    if (u.method === "one-click") toast(u.ok ? `Unsubscribed from ${s.name || s.sender}` : "Their unsubscribe service failed; try their link");
    else if (u.url || u.mailto) toast("This one needs a step on their side", { label: "Open their page", fn: () => openSafe(u.url || u.mailto) });
    return triageNext(s, key, null);
  }
  if (key === "new") return triageNewFolder(s, opt);
  // archive / trash / move: a compact preview right in the card
  const a = opt.action || {};
  const g = s.suggestion && typeof s.suggestion === "object" ? s.suggestion : {};
  const label = a.label || opt.folder || (g.rule && g.rule.folder) || (g.action && g.action.label) || null;
  if (key === "move") {
    await loadFolders().catch(() => {});
    if (!label) return triageFolderForm(s, { title: "Move to a folder", value: "", go: "Preview", onGo: (name) => triagePreview(s, key, a, name) });
  }
  return triagePreview(s, key, a, label);
}
// the folder picker inside the card: any existing folder (type to search), or a new name
// "More about this sender": the numbers, unsubscribe link, folders and recent emails, opened in place
function tgMore(s) {
  const slot = h("div", { class: "tg-more-slot" });
  const btn = h("button", { class: "linkish small tg-more", type: "button", "aria-expanded": "false", onclick: () => {
    const open = btn.getAttribute("aria-expanded") !== "true";
    btn.setAttribute("aria-expanded", String(open));
    btn.lastChild.textContent = open ? "Less about this sender" : "More about this sender";
    open ? fill(slot, senderDetailBox(s.sender)) : slot.replaceChildren();
  } }, icon("info"), h("span", {}, "More about this sender"));
  return h("div", { class: "tg-more-wrap" }, btn, slot);
}
function triageFolderForm(s, { title, value, go, hint, rule, onGo }) {
  const t = S.tg;
  const inp = h("input", { id: "tg-folder", list: "folder-list", value: value || "", placeholder: "Folder, e.g. Shopping/Amazon", "aria-label": "Folder", autocomplete: "off" });
  const box = rule ? h("input", { type: "checkbox", id: "tg-rule", checked: true }) : null;
  const submit = () => { const name = inp.value.trim().replace(/^\/+|\/+$/g, ""); if (!name) return inp.focus(); onGo(name, box ? box.checked : false); };
  inp.onkeydown = (e) => {
    if (e.key === "Enter") { e.preventDefault(); submit(); }
    if (e.key === "Escape") { e.preventDefault(); triageCancel(); }
  };
  t.pending = { form: true, s };
  fill($("#tg-confirm"), h("div", { class: "tg-confirm tg-form" },
    h("div", { class: "tg-form-main" }, h("b", {}, title),
      h("div", { class: "tg-form-row" }, inp, h("button", { class: "btn sm primary", type: "button", id: "tg-form-go", onclick: submit }, go)),
      box ? h("label", { class: "check small" }, box, "Also file future mail from them here") : null,
      hint ? h("div", { class: "muted small" }, hint) : null),
    h("button", { class: "btn sm ghost", type: "button", onclick: triageCancel }, "Cancel", h("kbd", {}, "Esc"))));
  inp.focus();
  inp.select();
}
function tgLeft(p) { return Object.entries(p.skipped || {}).filter(([, n]) => n).map(([why, n]) => `${fmtN(n)} ${why}`); }
async function triagePreview(s, key, a, label) {
  const t = S.tg;
  const body = { kind: a.kind || key, target: a.target ? planTarget(a.target) : { senders: [s.sender] }, label: key === "move" ? label : null, ...(a.source ? { source: a.source } : {}),
    include: tgInclude(s, [key]) };
  let p;
  try { p = await api("plan", body); } catch (e) { return toast(e.message); }
  const left = tgLeft(p);
  t.pending = { p, s, key, rerun: () => triagePreview(s, key, a, label) };
  const change = key === "move" ? h("button", { class: "linkish small", type: "button", id: "tg-change",
    onclick: () => triageFolderForm(s, { title: "Move to a folder", value: label, go: "Preview", onGo: (name) => triagePreview(s, key, a, name) }) }, "change folder") : null;
  fill($("#tg-confirm"), h("div", { class: "tg-confirm" + (body.kind === "trash" ? " danger" : "") },
    h("div", {}, h("b", {}, `${CMD_KIND[body.kind] || body.kind} ${plural(p.count, "email")}`), body.label ? [" to ", h("b", {}, body.label)] : "", "?", change ? [" ", change] : null,
      left.length ? h("div", { class: "muted small" }, icon("shield"), " Left alone: " + left.join(", ")) : null),
    h("span", { class: "spacer" }),
    h("button", { class: "btn sm ghost", type: "button", onclick: triageCancel }, "Cancel", h("kbd", {}, "Esc")),
    h("button", { class: "btn sm " + (body.kind === "trash" ? "danger solid" : "primary"), type: "button", id: "tg-ok", onclick: triageConfirm, disabled: !p.count }, p.count ? "Confirm" : "Nothing to do", h("kbd", {}, "Enter"))));
  $("#tg-ok").focus();
}
// N: name a new folder (nested under an existing one if you like), move their inbox mail there, and file future mail too
function tgFolderGuess(s, opt) {
  if (opt && opt.suggested_name) return opt.suggested_name;
  const g = s.suggestion && typeof s.suggestion === "object" ? s.suggestion : {};
  const brand = (s.name || (s.domain || s.sender.split("@")[1] || "").split(".")[0] || "").replace(/[^\p{L}\p{N} &'-]/gu, "").trim();
  const base = (g.rule && g.rule.folder) || "";
  return base && brand && !base.toLowerCase().includes(brand.toLowerCase()) ? `${base}/${brand}` : base || brand;
}
async function triageNewFolder(s, opt) {
  await loadFolders().catch(() => {});
  triageFolderForm(s, { title: "New folder for " + (s.name || s.sender), value: tgFolderGuess(s, opt), go: "Preview", rule: true,
    hint: "Type a name; pick an existing folder and add /Name to nest it.", onGo: (name, rule) => triageNewPreview(s, name, rule) });
}
async function triageNewPreview(s, name, rule) {
  const t = S.tg;
  let p;
  const include = tgInclude(s, ["new"]);
  try { p = await api("plan", { kind: "move", target: { senders: [s.sender] }, label: name, include }); } catch (e) { return toast(e.message); }
  const exists = (S.folders || []).some((f) => f.name.toLowerCase() === name.toLowerCase());
  const left = tgLeft(p);
  t.pending = { s, key: "new", newFolder: { name, rule, include }, rerun: () => triageNewPreview(s, name, rule) };
  fill($("#tg-confirm"), h("div", { class: "tg-confirm" },
    h("div", {}, h("b", {}, `${exists ? "Move" : "Create"} `), exists ? "" : [h("b", {}, name), " and move "], h("b", {}, plural(p.count, "email")), exists ? [" to ", h("b", {}, name)] : " there", "?",
      " ", h("button", { class: "linkish small", type: "button", onclick: () => triageFolderForm(s, { title: "New folder for " + (s.name || s.sender), value: name, go: "Preview", rule: true,
        onGo: (n, r) => triageNewPreview(s, n, r) }) }, "change"),
      rule ? h("div", { class: "muted small" }, icon("bolt"), " Future mail from them is filed there too (a rule and a Gmail filter).") : null,
      left.length ? h("div", { class: "muted small" }, icon("shield"), " Left alone: " + left.join(", ")) : null),
    h("span", { class: "spacer" }),
    h("button", { class: "btn sm ghost", type: "button", onclick: triageCancel }, "Cancel", h("kbd", {}, "Esc")),
    h("button", { class: "btn sm primary", type: "button", id: "tg-ok", onclick: triageConfirm, disabled: !p.count && !rule },
      exists ? "Move" : "Create & move", h("kbd", {}, "Enter"))));
  $("#tg-ok").focus();
}
function triageCancel() { S.tg.pending = null; const c = $("#tg-confirm"); if (c) c.replaceChildren(); }
async function triageConfirm() {
  const pend = S.tg.pending;
  if (!pend || pend.form) return;
  S.tg.pending = null;
  if (pend.newFolder) {  // the server makes the folder, moves the mail and (optionally) adds the rule, then records the decision
    const { name, rule, include } = pend.newFolder;
    const job = runJob(api("triage/new_folder", { sender: pend.s.sender, name, rule, include }));
    job.then((r) => { if (r) { toast(`Moved ${pend.s.name || pend.s.sender} to ${r.folder || name}`, r.action_id ? { label: "Undo", fn: () => undo(r.action_id) } : null); loadFolders().catch(() => {}); } });
    return triageNext(pend.s, "new", job);
  }
  if (pend.combo) {  // the server runs every step in order (and records the decision), as one job
    const who = pend.s.name || pend.s.sender;
    const job = runJob(api("triage/combo", pend.combo));
    job.then((r) => {
      if (!r) return;
      const bad = (r.steps || []).filter((x) => !x.ok);
      const u = r.unsubscribe || {};
      if (u && !u.error && u.method !== "one-click" && (u.url || u.mailto)) toast(`${who}: finish unsubscribing on their side`, { label: "Open their page", fn: () => openSafe(u.url || u.mailto) });
      else toast(bad.length ? `${who}: ${bad.map((x) => (CMD_KIND[x.kind] || x.kind) + " failed (" + (x.error || "?") + ")").join("; ")}`
        : `${who}: ${plural((r.steps || []).length, "step")} done`, r.action_ids && r.action_ids.length ? { label: "Undo", fn: () => comboUndo(r, pend.s.sender) } : null);
    });
    return triageNext(pend.s, "combo", job);
  }
  const job = runJob(api("apply", { plan_id: pend.p.plan_id }));  // runs in the background; the next card shows at once
  job.then((r) => { if (r) toast(`${CMD_KIND[pend.p.kind] || pend.p.kind}: ${plural(r.changed, "email")} from ${pend.s.name || pend.s.sender}`, r.action_id ? { label: "Undo", fn: () => undo(r.action_id) } : null); });
  triageRecord(pend.s, pend.key, job);
}
async function triageRecord(s, key, job) {
  try { await api("triage/decide", { sender: s.sender, decision: key }); } catch (e) { return toast(e.message); }
  triageNext(s, key, job);
}
function triageNext(s, key, job) {
  S.tg.hist.push({ s, key, i: S.tg.i, job });
  S.tg.i += 1;
  renderTriage();
}
async function comboUndo(r, sender) {
  const u = await runJob(api("triage/combo_undo", { action_ids: r.action_ids, sender }));
  if (u) toast(`Undone: ${plural((u.undone || []).length, "step")}` + ((r.unsubscribe && r.unsubscribe.method === "one-click") ? " (the unsubscribe can't be taken back)" : ""));
}
async function triageUndo() {
  const t = S.tg, last = t.hist.pop();
  if (!last) return;
  triageCancel();
  if (last.job) { const r = await last.job; if (r && r.action_ids) await comboUndo(r, last.s.sender); else if (r && r.action_id) await undo(r.action_id); }
  await api("triage/decide", { sender: last.s.sender, decision: "undo" }).catch(() => {});
  t.i = last.i;
  if (last.key === "unsubscribe") toast("Back to that sender (an unsubscribe can't be taken back)");
  renderTriage();
}
async function resetTriage() {
  try { await api("triage/reset", {}); } catch (e) { return toast(e.message); }
  loadTriage();
}
function triageKeys(e) {
  if (S.tab !== "triage" || document.querySelector("dialog[open]") || e.ctrlKey || e.metaKey || e.altKey || inField(e.target)) return;
  if (S.tg.pending) {
    if (S.tg.pending.form) { if (e.key === "Escape") { e.preventDefault(); triageCancel(); } return; }
    if (e.key === "Enter") { e.preventDefault(); triageConfirm(); }
    if (e.key === "Escape") { e.preventDefault(); triageCancel(); }
    return;
  }
  if (e.key === "z" || e.key === "Backspace") { e.preventDefault(); return triageUndo(); }
  if (e.shiftKey) {
    const hit = TG_COMBO.find(([, , , k]) => k && k === e.key.toLowerCase());
    const sc = S.tg.queue[S.tg.i];
    if (hit && sc && (hit[0] !== "unsubscribe" || tgOptions(sc).some((o) => o.key === "unsubscribe"))) { e.preventDefault(); tgComboToggle(sc, hit[0]); }
    return;
  }
  const key = TG_KEYS[e.key.toLowerCase()];
  const s = S.tg.queue[S.tg.i];
  if (key && s && tgOptions(s).some((o) => o.key === key)) { e.preventDefault(); triageDecide(key); }
}
const inField = (el) => !!el && (el.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName));

// ---------- quick wins: the AI picks card ----------
async function loadAiPicks() {
  const [rs, tg] = await Promise.all([api("suggestions/rules").catch(() => null), api("triage/queue?limit=40").catch(() => null)]);
  const parts = [];
  if (tg && tg.queue.length) parts.push(`${plural(tg.queue.length, "big sender")} to go through, one key each`);
  if (rs && rs.suggestions.length) parts.push(`${plural(rs.suggestions.length, "rule")} suggested from your activity`);
  $("#ai-picks").classList.toggle("hidden", !tg && !rs);
  if (parts.length) $("#ai-picks-text").textContent = parts.join(" · ") + ".";
  fill($("#ai-picks .win-nums"), rs && rs.suggestions.length ? [h("div", { class: "v" }, fmtN(rs.suggestions.length)), h("div", { class: "k" }, "suggested rules")] : null);
}

// ---------- keep it tidy automatically ----------
async function openAutomation() {
  closeMenu();
  const dlg = $("#auto-dlg");
  if (!dlg.open) dlg.showModal();
  await loadAutomation();
}
async function loadAutomation() {
  let st;
  try { st = await api("automation"); }
  catch (e) { $("#auto-on").disabled = true; $("#auto-run").disabled = true; $("#auto-note").textContent = e.message; return fill($("#auto-status")); }
  S.auto = st;
  $("#auto-on").checked = !!st.enabled;
  $("#auto-on").disabled = !!st.demo || st.supported === false;
  $("#auto-run").disabled = false;
  if (st.time) $("#auto-time").value = st.time;
  $("#auto-note").textContent = st.demo ? "The demo mailbox can't be tidied on a schedule: run Gmail Cleaner on your own account." : st.supported === false ? (st.reason || "Not available on this system.") : "";
  const result = st.last_result;
  const resText = !result ? "–" : typeof result === "string" ? result : result.description || result.summary || (result.error ? "Failed: " + result.error : Object.entries(result).map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`).join(", "));
  const when = (v) => (!v ? "never" : typeof v === "number" ? `${fmtAgo(v)} (${exact(v)})` : String(v));
  const rows = [["Status", st.enabled ? `On: ${st.schedule || "every day at " + (st.time || $("#auto-time").value)}` : "Off"], ["Last run", when(st.last_run)], ["Last result", resText]];
  if (st.enabled && st.account) rows.push(["Account", st.account]);
  if (st.next_run) rows.push(["Next run", typeof st.next_run === "number" ? exact(st.next_run) : String(st.next_run)]);
  fill($("#auto-status"), rows.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));
}
async function setAutomation(enabled) {
  const sw = $("#auto-on");
  if (enabled && !(await ask("Turn on daily tidying?", [h("p", {}, "Installs a daily background job (systemd user timer) that syncs and runs your retention rules. You can turn it off any time."),
    h("p", { class: "muted small" }, `It runs at ${$("#auto-time").value} each day, even when this page is closed.`)], "Turn on"))) { sw.checked = false; return; }
  try { await api("automation", { enabled, time: $("#auto-time").value }); toast(enabled ? "Daily tidying is on" : "Daily tidying is off"); }
  catch (e) { sw.checked = !enabled; toast(e.message); }
  loadAutomation();
}
async function runAutomationNow() {
  const r = await runJob(api("automation/run", {}));
  if (r) toast(r.description || "Tidied: synced and ran the retention rules");
  loadAutomation();
}

// ---------- history: undo everything from today ----------
async function undoToday() {
  let d;
  try { d = await api("history/undo_today", { dry_run: true }); } catch (e) { return toast(e.message); }
  if (!d.count) return toast("Nothing from today can be undone");
  if (!(await ask("Undo everything from today?", [h("div", { class: "plan-count" }, fmtN(d.count), h("small", {}, d.count === 1 ? "step" : "steps")),
    h("p", { class: "plan-desc" }, `${plural(d.emails, "email")} go back to where they were, newest step first.`),
    h("ul", { class: "plan-notes" }, d.actions.slice(0, 8).map((a) => h("li", {}, a.detail)), d.actions.length > 8 ? h("li", {}, `and ${d.actions.length - 8} more`) : null),
    h("p", { class: "muted small" }, "Unsubscribes and folder changes aren't undone.")], "Undo all", true))) return;
  const r = await runJob(api("history/undo_today", {}));
  if (r) toast(r.description + (r.failed.length ? `; ${r.failed.length} couldn't be undone` : ""));
  refreshHistory();
}

// ---------- a sender's whole story: numbers, unsubscribe link, folders, recent emails (Senders, Triage, Organize, quick wins) ----------
// opened share: the engine's 0–100 (or a 0–1 fraction)
const pctOf = (v) => (v == null ? null : Math.round(v <= 1 && !Number.isInteger(v) ? v * 100 : v));
const dateRange = (a, b) => (a && b && fmtDate(a) !== fmtDate(b) ? `${fmtDate(a)} – ${fmtDate(b)}` : fmtDate(b || a));
function unsubCell(u) {
  if (!u) return h("span", { class: "muted small" }, "none");
  return h("span", { class: "unsub-cell" },
    u.url ? ext(u.url, "Unsubscribe ↗", "Open their unsubscribe page in a new tab") : u.mailto ? ext(u.mailto, "By email ↗", "Write the unsubscribe email in your mail app") : null,
    u.one_click ? pill("keep", "one-click", "They support one-click unsubscribe: the app can do it for you") : null);
}
function folderChips(list) {
  const names = (list || []).map((f) => (typeof f === "string" ? { name: f } : f)).filter((f) => f && f.name);
  return names.length ? h("span", { class: "sd-folders" }, names.slice(0, 6).map((f) => h("span", { class: "chip" }, icon("folder"), f.name, f.count ? h("small", {}, " " + fmtN(f.count)) : null))) : null;
}
function aiText(ai) { return !ai ? "" : typeof ai === "string" ? ai : ai.summary || ""; }
function senderFacts(d, { samples: showSamples = true } = {}) {
  const pct = pctOf(d.opened_pct ?? (d.read_rate != null ? d.read_rate * 100 : null));
  const kpi = (k, v) => h("div", { class: "sd-kpi" }, h("span", {}, k), h("b", {}, v));
  const subjects = (d.sample_subjects || []).slice(0, 6);
  const samples = showSamples ? (d.samples || []).filter((m) => m && typeof m === "object").slice(0, 8) : [];
  if (!showSamples) subjects.length = 0;
  return h("div", { class: "sd" },
    h("div", { class: "sd-kpis" }, kpi("Emails", fmtN(d.count)), kpi("Unread", fmtN(d.unread)), pct != null ? kpi("Opened", pct + "%") : null,
      kpi("Size", fmtSize(d.bytes)), kpi("First – last", dateRange(d.first, d.last) || "–")),
    aiText(d.ai) || d.category ? h("div", { class: "sd-line" }, icon("spark"), d.category ? pill("", d.category) : null, h("span", {}, aiText(d.ai))) : null,
    (d.in_folders || []).length ? h("div", { class: "sd-line" }, icon("folder"), h("span", { class: "muted" }, "In "), folderChips(d.in_folders)) : null,
    h("div", { class: "sd-line" }, icon("bell-off"), h("span", { class: "muted" }, "Unsubscribe: "), unsubCell(d.unsubscribe)),
    samples.length ? mailList(samples) : subjects.length ? h("ul", { class: "sd-subjects" }, subjects.map((x) => h("li", {}, typeof x === "string" ? x : x.subject || ""))) : null,
    d.gmail_url ? h("div", { class: "sd-line" }, gmailLink(d.gmail_url)) : null);
}
// a box that fills itself in; quiet: on an error it disappears (the rest of the view still works)
function senderDetailBox(addr, quiet = false, opts = {}) {
  const box = h("div", { class: "sd-box", "data-sd": addr }, h("span", { class: "skel w60" }), h("span", { class: "skel w40" }));
  api("senders/detail?addr=" + encodeURIComponent(addr)).then((d) => fill(box, senderFacts(d, opts)))
    .catch((e) => (quiet ? box.remove() : fill(box, h("p", { class: "muted small" }, e.message))));
  return box;
}

// ---------- quick win details: who, how much, unsubscribe links, the newest emails, what's left alone ----------
S.wd = null;
S.wdOpen = new Set();
S.winInc = new Map();  // quick win → the left-alone categories to include anyway
async function openWinDetail(w) {
  const dlg = $("#wd-dlg");
  $("#wd-title").textContent = w.title;
  fill($("#wd-body"), h("div", { class: "fp-cards cards" }, Array.from({ length: 4 }, () => h("div", { class: "skel skel-card" }))));
  fill($("#wd-foot"));
  S.wdOpen.clear();
  if (!dlg.open) dlg.showModal();
  let d;
  try { d = await api("wins/detail?id=" + encodeURIComponent(w.id)); }
  catch (e) { return fill($("#wd-body"), h("div", { class: "empty" }, icon("info"), h("b", {}, "Couldn't load the details"), h("span", {}, e.message))); }
  S.wd = { w, d };
  renderWinDetail();
}
function wdSelInfo() {
  const { w, d } = S.wd;
  const out = S.winOut.get(w.id) || new Set();
  const senders = d.senders || [];
  const kept = senders.filter((s) => !out.has(s.from_addr));
  const n = kept.reduce((a, s) => a + (s.count || 0), 0);
  const el = $("#wd-sel");
  if (el) el.textContent = out.size ? `${kept.length} of ${plural(senders.length, "sender")} · ${plural(n, "email")}` : `All ${plural(senders.length, "sender")}`;
  const c = $(`.win[data-win="${CSS.escape(w.id)}"] .win-toggle span`);
  if (c) c.textContent = winCount(w, out);
  const go = $("#wd-go");
  if (go) go.disabled = !!(w.action && w.action.senders && !kept.length);
}
function renderWinDetail() {
  const { w, d } = S.wd;
  if (!S.winOut.has(w.id)) S.winOut.set(w.id, new Set());
  if (!S.winInc.has(w.id)) S.winInc.set(w.id, new Set());
  const out = S.winOut.get(w.id), inc = S.winInc.get(w.id);
  const t = d.totals || {};
  const senders = d.senders || [], samples = (d.samples || []).slice(0, 10);
  const pickable = !!(w.action && w.action.senders);
  const unsubCol = senders.some((s) => s.unsubscribe);
  const stat = (k, v, sub) => h("div", { class: "card" }, h("div", { class: "k" }, k), h("div", { class: "v" }, v), sub ? h("div", { class: "sub" }, sub) : null);
  const cols = 6 + (pickable ? 1 : 0) + (unsubCol ? 1 : 0);
  const rows = [];
  for (const s of senders) {
    const addr = s.from_addr, open = S.wdOpen.has(addr), pct = pctOf(s.opened_pct);
    rows.push(h("tr", { class: "wd-row" + (out.has(addr) ? " off" : ""), "data-addr": addr },
      pickable ? h("td", { class: "cb" }, h("input", { type: "checkbox", checked: !out.has(addr), "aria-label": "Include " + addr, onchange: (e) => {
        e.target.checked ? out.delete(addr) : out.add(addr);
        e.target.closest("tr").classList.toggle("off", !e.target.checked);
        wdSelInfo();
      } })) : null,
      h("td", {}, h("div", { class: "who" }, avatar(s.name, addr, s.domain), h("div", { class: "who-text" }, h("div", { class: "name" }, s.name || addr),
        h("div", { class: "addr" }, addr), s.gmail_url ? h("div", { class: "addr" }, ext(s.gmail_url, "Preview in Gmail ↗", "Their emails in Gmail")) : null,
        h("div", { class: "wd-what" }, s.category ? pill("", s.category) : null, aiText(s.ai) ? h("span", { class: "why ai" }, aiText(s.ai)) : null, folderChips(s.in_folders))))),
      h("td", { class: "r" }, fmtN(s.count), s.unread ? h("div", { class: "addr" }, fmtN(s.unread) + " unread") : null),
      h("td", {}, pct != null ? h("span", { class: "opened", title: `You opened ${pct}% of their emails` }, meter(pct / 100), pct + "%") : "–"),
      h("td", { class: "r" }, fmtSize(s.bytes)),
      h("td", { class: "when" }, dateRange(s.first, s.last)),
      unsubCol ? h("td", {}, unsubCell(s.unsubscribe)) : null,
      h("td", { class: "r" }, h("button", { class: "icon-btn wd-more" + (open ? " open" : ""), type: "button", "aria-expanded": String(open), title: open ? "Less" : "Recent emails and more",
        "aria-label": "More about " + addr, onclick: () => { open ? S.wdOpen.delete(addr) : S.wdOpen.add(addr); renderWinDetail(); } }, icon("chevron")))));
    if (open) {
      rows.push(h("tr", { class: "detail" }, h("td", { colspan: cols }, senderDetailBox(addr))));
    }
  }
  const left = Object.entries(d.left_alone || {}).map(([why, v]) => [why, typeof v === "object" && v ? v.count ?? v.n ?? 0 : v]).filter(([, n]) => n);
  const keys = { ...REASON_KEY };
  fill($("#wd-body"),
    w.detail ? h("p", { class: "muted wd-desc" }, w.detail) : null,
    h("div", { class: "fp-cards cards" }, stat("Emails", fmtN(t.emails ?? w.messages)), stat("Senders", fmtN(t.senders ?? senders.length)),
      stat("Size", fmtSize(t.bytes ?? w.bytes)), stat("Unread", fmtN(t.unread), t.oldest ? dateRange(t.oldest, t.newest) : null)),
    senders.length ? fpSection("Senders", h("span", { class: "muted small", id: "wd-sel" }),
      pickable ? h("div", { class: "wl-head" }, h("span", {}, "Untick a sender to leave them out."), h("span", { class: "spacer" }),
        h("button", { class: "linkish", type: "button", onclick: () => { out.clear(); renderWinDetail(); } }, "Tick all"),
        h("button", { class: "linkish", type: "button", onclick: () => { senders.forEach((s) => out.add(s.from_addr)); renderWinDetail(); } }, "Untick all")) : null,
      h("div", { class: "table-wrap" }, h("table", { class: "grid wd-tbl" },
        h("thead", {}, h("tr", {}, pickable ? h("th", { class: "cb" }) : null, h("th", {}, "Sender"), h("th", { class: "r" }, "Emails"), h("th", {}, "Opened"), h("th", { class: "r" }, "Size"),
          h("th", {}, "First – last"), unsubCol ? h("th", {}, "Unsubscribe") : null, h("th", {}))),
        h("tbody", {}, rows)))) : null,
    samples.length ? fpSection("Newest emails", h("span", { class: "muted small" }, "a sample of what this clean-up touches"), mailList(samples, { from: true })) : null,
    left.length ? fpSection("Left alone", h("span", { class: "muted small" }, "kept out of this clean-up unless you include them"),
      h("div", { class: "wd-left" }, left.map(([why, n]) => h("div", { class: "la-row", "data-reason": why },
        h("div", { class: "la-line" }, h("span", {}, h("b", {}, fmtN(n)), ` ${why}`),
          keys[why] && w.action ? h("label", { class: "check small la-inc" }, h("input", { type: "checkbox", checked: inc.has(keys[why]), "data-include": keys[why],
            onchange: (e) => { e.target.checked ? inc.add(keys[why]) : inc.delete(keys[why]); } }), "Include these too") : null),
        h("div", { class: "note-txt" + (INCLUDE_CAUTION[keys[why]] && inc.has(keys[why]) ? " warn-txt" : "") }, SKIP_NOTES[why] || ""))))) : null);
  const label = !w.action ? (WIN_SPEC[w.id] ? "View these emails" : "Show me") : `Preview: ${CMD_KIND[w.action.kind] || w.action.kind}`;
  fill($("#wd-foot"), h("span", { class: "spacer" }),
    h("button", { class: "btn ghost", type: "button", onclick: () => $("#wd-dlg").close() }, "Close"),
    h("button", { class: "btn primary", type: "button", id: "wd-go", onclick: () => { $("#wd-dlg").close(); reviewWin(w); } }, label));
  wdSelInfo();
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
  if (S.tab === "cleanup") loadCleanup();
  if (S.tab === "folders") loadFolderPage();
  if (S.tab === "rules") loadRuleSuggestions();
  if (S.tab === "triage" && !S.tg.loaded) loadTriage();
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
$("#bulk-more").onclick = () => { const s = selection(); if (s.n) openTagMenu($("#bulk-more-wrap"), s.target, true); };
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
$$("#ai-default button").forEach((b) => b.onclick = () => {
  if (b.disabled) return;
  AI.def = b.dataset.b;
  renderAiDefault();
  if (AI.def === "cloud" && !S.aiSettings.cloud.key_set && $("#ai-c-key")) $("#ai-c-key").focus();
});
$("#wd-close").onclick = () => $("#wd-dlg").close();
$("#wd-dlg").addEventListener("click", (e) => { if (e.target === e.currentTarget) e.currentTarget.close(); });  // the backdrop
// Enter in a field never closes the dialog (its first button is Close): it saves the key, or does nothing
$("#ai-form").addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target.tagName === "INPUT") e.preventDefault(); });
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
  planApply({ kind: "move", target, label: $("#mv-to").value.trim(), source: $("#mv-source").value, include: $("#mv-important").checked ? ["important"] : [] });
};
$("#st-load").onclick = loadStructure;
// archive & trash
$$("#ct-seg button").forEach((b) => b.onclick = () => showCleanup(b.dataset.ct));
$("#ar-sel-all").onchange = (e) => { S.ct.arRows.forEach((r) => e.target.checked ? S.ct.arSel.add(r.from_addr) : S.ct.arSel.delete(r.from_addr)); renderArchiveSenders(); };
$("#ar-trash").onclick = () => planApply({ kind: "trash", target: { archived_from: [...S.ct.arSel] } });
$("#ar-move").onclick = () => moveDialog({ archived_from: [...S.ct.arSel] }, "all");
$("#tr-sel-all").onchange = (e) => { S.ct.trRows.forEach((m) => e.target.checked ? S.ct.trSel.add(m.id) : S.ct.trSel.delete(m.id)); renderTrashRows(); };
$("#tr-restore").onclick = () => S.ct.trSel.size && restoreTrash([...S.ct.trSel]);
$("#tr-more").onclick = () => loadTrash(true);
// folders
$("#fd-search").oninput = (e) => { S.fd.q = e.target.value; renderFolderTree(); };
$("#fd-sort").value = S.fd.sort;
$("#fd-sort").onchange = (e) => { S.fd.sort = e.target.value; saveUI({ fdSort: S.fd.sort }); renderFolderTree(); };
$("#fd-new").onclick = () => newFolder();
$("#fd-sel-all").onchange = (e) => { folderRows().forEach(({ f }) => e.target.checked ? S.fd.sel.add(f.id) : S.fd.sel.delete(f.id)); renderFolderTree(); };
$("#fd-merge-sel").onclick = mergeSelected;
$("#fd-del-sel").onclick = () => deleteFolders([...S.fd.sel]);
$("#fd-sel-clear").onclick = () => { S.fd.sel.clear(); renderFolderTree(); };
$("#org-manage").onclick = () => showTab("folders");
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

// suggestions, the folder panel, the command bar, triage, automation, undo all
$("#rs-ai").onchange = (e) => { S.rs.ai = e.target.checked; S.rs.list = []; loadRuleSuggestions(); };
$("#org-rules").onclick = goSuggestedRules;
$("#ai-picks-triage").onclick = () => showTab("triage");
$("#ai-picks-rules").onclick = goSuggestedRules;
$("#lg-safe").onclick = () => { const ids = renderSafeButton(); if (ids.length) planApply({ kind: "trash", target: { ids } }); };
$("#fp-close").onclick = () => $("#fp-dlg").close();
$("#fp-back").onclick = fpBack;
$("#fp-dlg").addEventListener("click", (e) => { if (e.target === $("#fp-dlg")) $("#fp-dlg").close(); });  // a click on the backdrop
$("#cmd-open").onclick = openCommand;
$("#cmd-form").addEventListener("submit", (e) => { e.preventDefault(); runCommand(); });
$("#cmd-input").addEventListener("keydown", (e) => {
  if (e.key !== "Enter") return;
  e.preventDefault();
  if (S.cmd && S.cmd.text === $("#cmd-input").value.trim() && $("#cmd-go")) return $("#cmd-go").click();  // Enter again: go
  runCommand();
});
$("#cmd-dlg").addEventListener("click", (e) => { if (e.target === $("#cmd-dlg")) $("#cmd-dlg").close(); });
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); return openCommand(); }
  if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey && !inField(e.target) && !document.querySelector("dialog[open]")) { e.preventDefault(); return openCommand(); }
  triageKeys(e);
});
$("#fl-describe-go").onclick = describeFilter;
$("#fl-describe").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); describeFilter(); } });
$("#tg-undo").onclick = triageUndo;
$("#tg-reset").onclick = resetTriage;
$("#auto-btn").onclick = openAutomation;
$("#auto-on").onchange = (e) => setAutomation(e.target.checked);
$("#auto-time").onchange = () => { if ($("#auto-on").checked) api("automation", { enabled: true, time: $("#auto-time").value }).then(loadAutomation).catch((e) => toast(e.message)); };
$("#auto-run").onclick = runAutomationNow;
$("#h-undo-today").onclick = undoToday;

// start
renderToggles();
if (UI.flSpec) writeSpec(UI.flSpec);
setInterval(renderLastSync, 60000);
showSkeletons();
pollJobs();  // pick up jobs already running (e.g. after a reload)
loadAccounts();
api("ai/settings").then((s) => { S.aiSettings = s; S.ai = sessionStorage.getItem("gc-ai") || s.default_backend; renderAiToggle(); }).catch(() => {});
if (UI.tab && UI.tab !== "wins") showTab(UI.tab);
refreshAll().then(() => {
  S.loaded = true;
  const st = S.status;
  // first run: read the mailbox; otherwise catch up when the last sync was over an hour ago
  if (!st.synced || !st.last_sync || Date.now() / 1000 - st.last_sync > 3600) sync(false);
}).catch((e) => toast(e.message));
