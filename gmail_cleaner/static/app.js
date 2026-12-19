"use strict";
// Gmail Cleaner page. Everything from the mailbox is inserted as text (textContent), never as HTML.

const TOKEN = document.querySelector('meta[name="gc-token"]').content;
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const S = { status: null, senders: [], domains: [], selected: new Set(), folders: [], ai: localStorage.getItem("gc-ai") || "local", open: new Set(),
  groupBy: "sender" };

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
const fmtN = (n) => Number(n || 0).toLocaleString();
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

function toast(msg, action) {
  const t = $("#toast");
  t.replaceChildren(h("span", {}, msg), action ? h("button", { onclick: () => { t.classList.add("hidden"); action.fn(); } }, action.label) : null);
  t.classList.remove("hidden");
  clearTimeout(toast.t);
  toast.t = setTimeout(() => t.classList.add("hidden"), action ? 9000 : 4000);
}

// ---------- background jobs ----------
async function runJob(start) {
  let job;
  try { job = await start; } catch (e) { toast(e.message); return null; }
  const box = $("#job");
  box.classList.remove("hidden");
  while (job.status === "running") {
    $("#job-text").textContent = job.label + (job.progress ? " · " + job.progress : "");
    await new Promise((r) => setTimeout(r, 600));
    try { job = await api("job?id=" + job.id); } catch (e) { break; }
  }
  box.classList.add("hidden");
  if (job.status === "error") { toast(job.error); return null; }
  return job.result;
}

// ---------- dialog ----------
function ask(title, body, okText = "Confirm", danger = false) {
  const dlg = $("#dlg");
  $("#dlg-title").textContent = title;
  $("#dlg-body").replaceChildren(...[body].flat(Infinity).filter((x) => x != null && x !== false));
  const ok = $("#dlg-ok");
  ok.textContent = okText;
  ok.className = "btn " + (danger ? "danger" : "primary");
  ok.classList.toggle("hidden", !okText);
  return new Promise((resolve) => {
    dlg.onclose = () => resolve(dlg.returnValue === "ok");
    dlg.returnValue = "";
    dlg.showModal();
    const first = $("input:not([type=checkbox]), select", dlg);
    if (first) first.focus();
  });
}

// ---------- status, overview ----------
async function refreshStatus() {
  S.status = await api("status");
  const st = S.status;
  $("#who").textContent = st.me;
  $("#demo-banner").classList.toggle("hidden", !st.demo);
  const o = st.overview;
  const cards = [["Messages", fmtN(o.n)], ["Space", fmtSize(o.size)], ["Unread", fmtN(o.unread)], ["In the inbox", fmtN(o.inbox)],
    ["Senders", fmtN(o.senders)], ["From mailing lists", fmtN(o.subscriptions)]];
  $("#overview").replaceChildren(...cards.map(([k, v]) => h("div", { class: "card" }, h("div", { class: "v" }, v), h("div", { class: "k" }, k))));
  for (const b of $$("#ai-backend button")) {
    b.disabled = !st.ai[b.dataset.b];
    b.title = b.dataset.b === "local" ? (st.ai.local ? "a model server on this machine" : "no local model server is running")
      : (st.ai.cloud ? "a cloud model (subjects and previews are sent)" : "set LLM_CLOUD_KEY_FILE to use a cloud model");
  }
  if (!st.ai[S.ai]) S.ai = st.ai.local ? "local" : st.ai.cloud ? "cloud" : "local";
  $$("#ai-backend button").forEach((b) => b.classList.toggle("on", b.dataset.b === S.ai));
  $("#ai-run").disabled = !st.ai.local && !st.ai.cloud;
  $("#ai-note").textContent = !st.ai.local && !st.ai.cloud ? "No model available: start a local model server, or set a cloud key." :
    S.ai === "cloud" ? "Cloud: sender names, subjects and previews go to the provider." : "Local: nothing leaves this machine.";
}

async function sync(full = false) {
  const r = await runJob(api("sync", { full }));
  if (r) toast(r.fetched !== undefined ? `Synced: ${fmtN(r.listed)} messages, ${fmtN(r.fetched)} new` : `Synced: ${r.added} new, ${r.removed} gone, ${r.relabelled} changed`);
  await refreshAll();
}

// ---------- senders ----------
function filters() {
  const p = new URLSearchParams({ search: $("#f-search").value, sort: $("#f-sort").value, min_count: $("#f-min").value || 1,
    older_than_days: $("#f-older").value || 0, subscriptions_only: $("#f-subs").checked ? 1 : 0 });
  return p.toString();
}
async function loadSenders() {
  S.senders = (await api("senders?" + filters())).senders;
  const known = new Set(S.senders.map((s) => s.from_addr));
  for (const s of [...S.selected]) if (!known.has(s)) S.selected.delete(s);
  renderSenders();
}
function badge(kind, text, cls = "") { return h("span", { class: `badge ${kind} ${cls}` }, text); }
function renderSenders() {
  const tb = $("#senders-table tbody");
  const rows = [];
  for (const s of S.senders) {
    const sel = S.selected.has(s.from_addr);
    const pct = Math.round(s.read_rate * 100);
    const sug = h("td", {}, badge(s.suggestion, s.suggestion), s.ai ? badge(s.ai.suggestion, "AI: " + s.ai.suggestion, "ai") : null,
      h("div", { class: "why" }, s.ai ? s.ai.summary : s.why));
    rows.push(h("tr", { class: "sender", "data-addr": s.from_addr, onclick: (e) => { if (!e.target.closest("input,button,a")) toggleDetail(s.from_addr); } },
      h("td", { class: "cb" }, h("input", { type: "checkbox", checked: sel, "aria-label": "Select " + s.from_addr,
        onchange: (e) => { e.target.checked ? S.selected.add(s.from_addr) : S.selected.delete(s.from_addr); renderBulk(); } })),
      h("td", {}, h("div", { class: "name" }, s.name || s.from_addr, s.protected ? " 🔒" : ""),
        h("div", { class: "addr" }, s.from_addr, " ", gmailLink(s.gmail_url))),
      h("td", { class: "r" }, fmtN(s.n), s.inbox ? h("div", { class: "addr" }, fmtN(s.inbox) + " in inbox") : null),
      h("td", { class: "r" }, pct + "%"),
      h("td", { class: "r" }, fmtSize(s.size)),
      h("td", { class: "when" }, fmtDate(s.newest)),
      sug,
      h("td", { class: "row-actions" },
        h("button", { class: "btn sm", onclick: () => act("archive", [s.from_addr]) }, "Archive"),
        h("button", { class: "btn sm", onclick: () => moveDialog({ senders: [s.from_addr] }) }, "Move"),
        s.has_unsubscribe ? h("button", { class: "btn sm", onclick: () => unsubscribe(s.from_addr) }, "Unsubscribe") : null,
        h("button", { class: "btn sm danger", onclick: () => act("trash", [s.from_addr]) }, "Trash"))));
    if (S.open.has(s.from_addr)) rows.push(h("tr", { class: "detail", "data-detail": s.from_addr }, h("td", { colspan: 8 }, h("span", { class: "muted" }, "Loading…"))));
  }
  tb.replaceChildren(...rows);
  for (const a of S.open) fillDetail(a);
  $("#senders-empty").classList.toggle("hidden", S.senders.length > 0);
  $("#sel-all").checked = S.senders.length > 0 && S.senders.every((s) => S.selected.has(s.from_addr));
  renderBulk();
}
function toggleDetail(addr) { S.open.has(addr) ? S.open.delete(addr) : S.open.add(addr); renderSenders(); }
async function fillDetail(addr) {
  const d = await api("sender?addr=" + encodeURIComponent(addr));
  const cell = $(`tr[data-detail="${CSS.escape(addr)}"] td`);
  if (!cell) return;
  cell.replaceChildren(
    h("ul", { class: "subjects" }, d.messages.map((m) => h("li", {}, m.subject || "(no subject)", h("span", { class: "addr" }, "  · " + fmtDate(m.date) + " · " + fmtSize(m.size))))),
    h("div", { class: "row" },
      h("button", { class: "btn sm", onclick: () => act("read", [addr]) }, "Mark all read"),
      h("button", { class: "btn sm", onclick: () => labelDialog([addr]) }, "Label…"),
      h("button", { class: "btn sm", onclick: () => filterDialog(addr) }, "Skip inbox from now on…"),
      h("button", { class: "btn sm", onclick: () => protect(addr, !d.protected) }, d.protected ? "Unprotect" : "Protect"),
      h("button", { class: "btn sm", onclick: () => { $$(".tabs button").find((b) => b.dataset.tab === "rules").click(); $("#r-pattern").value = addr; } }, "Make a rule…")));
}
function renderBulk() {
  const n = S.selected.size;
  $("#bulk").classList.toggle("hidden", n === 0);
  $("#bulk-count").textContent = `${n} sender${n === 1 ? "" : "s"} selected`;
}

// ---------- plan → confirm → apply ----------
function gmailLink(url) {
  return url ? h("a", { class: "gmail-link", href: url, target: "_blank", rel: "noopener noreferrer", title: "Open these emails in Gmail" }, "Open in Gmail ↗") : null;
}

async function unsubscribeMany(senders) {
  // one-click where the sender supports it; the rest are listed with their link or address
  const manual = [];
  let done = 0, failed = 0;
  for (const s of senders) {
    try {
      const r = await api("unsubscribe", { sender: s });
      if (r.method === "one-click") r.ok ? done++ : (failed++, manual.push({ s, url: r.url }));
      else manual.push({ s, url: r.url, mailto: r.mailto });
    } catch (e) { failed++; manual.push({ s, error: e.message }); }
  }
  return { done, failed, manual };
}

function showUnsubscribeResults(res) {
  if (!res.manual.length) return;
  ask("Finish unsubscribing", [h("p", {}, `${res.done} unsubscribed in one click. These need you to confirm on their side:`),
    h("ul", { class: "plan-notes" }, res.manual.map((m) => h("li", {}, m.s + ": ",
      m.url ? h("a", { href: m.url, target: "_blank", rel: "noopener noreferrer" }, "open their unsubscribe page") :
      m.mailto ? h("code", {}, m.mailto.replace(/^mailto:/, "")) : (m.error || "no link"))))], null);
}

async function planApply(body, opts = {}) {
  let p;
  try { p = await api("plan", body); } catch (e) { return toast(e.message); }
  const unsub = opts.unsubscribe && opts.unsubscribe.length
    ? h("input", { type: "checkbox", checked: true, id: "dlg-unsub" }) : null;
  const notes = Object.entries(p.skipped || {}).filter(([, n]) => n).map(([why, n]) => `${fmtN(n)} ${why} message${n === 1 ? "" : "s"} left alone`);
  const who = (p.senders || []).filter((s) => !s.startsWith("search:") && !(p.refused || {})[s]);
  for (const [who, why] of Object.entries(p.refused || {})) notes.push(`${who}: ${why}`);
  const danger = p.kind === "trash";
  const ok = await ask(p.count ? "Preview" : "Nothing to change",
    [h("div", { class: "plan-count" }, fmtN(p.count) + " message" + (p.count === 1 ? "" : "s")), h("p", {}, p.description),
      who.length > 1 ? h("p", { class: "muted small" }, "From: " + who.slice(0, 8).join(", ") + (who.length > 8 ? ` and ${who.length - 8} more` : "")) : null,
      notes.length ? h("ul", { class: "plan-notes" }, notes.map((n) => h("li", {}, n))) : null,
      danger && p.count ? h("p", { class: "muted small" }, "They go to Gmail's Trash and can be restored for 30 days, or undone from History.") : null,
      unsub ? h("label", { class: "check unsub-opt" }, unsub, `Also unsubscribe from these ${opts.unsubscribe.length} list${opts.unsubscribe.length === 1 ? "" : "s"} first (can't be undone)`) : null],
    p.count || unsub ? (danger ? "Move to Trash" : "Apply") : null, danger);
  if (!ok) return;
  let unsubRes = null;
  if (unsub && unsub.checked) {
    $("#job").classList.remove("hidden");
    $("#job-text").textContent = `Unsubscribing from ${opts.unsubscribe.length} lists…`;
    unsubRes = await unsubscribeMany(opts.unsubscribe);
    $("#job").classList.add("hidden");
  }
  const r = p.count ? await runJob(api("apply", { plan_id: p.plan_id })) : null;
  const parts = [];
  if (unsubRes) parts.push(`unsubscribed from ${unsubRes.done}`);
  if (r) parts.push(`${fmtN(r.changed)} message(s) done`);
  if (parts.length) toast("Done: " + parts.join(", "), r && r.action_id ? { label: "Undo", fn: () => undo(r.action_id) } : null);
  if (unsubRes) showUnsubscribeResults(unsubRes);
  S.selected.clear();
  await refreshAll();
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
  const ok = await ask("Move to a folder", [h("label", {}, "To folder ", to), h("p", {}), h("label", {}, "From ", src), h("p", {}),
    h("label", { class: "check" }, imp, "Include mail Gmail marked important")], "Preview");
  if (ok && to.value.trim()) planApply({ kind: "move", target, label: to.value.trim(), source: src.value, include_important: imp.checked });
}
async function labelDialog(senders) {
  await loadFolders();
  const to = h("input", { list: "folder-list", placeholder: "Receipts" });
  if (await ask("Add a label", [h("label", {}, "Label ", to), h("p", { class: "muted small" }, "The mail stays where it is (inbox included).")], "Preview") && to.value.trim())
    act("label", senders, { label: to.value.trim() });
}
async function filterDialog(addr) {
  await loadFolders();
  const to = h("input", { list: "folder-list", placeholder: "optional folder" });
  const read = h("input", { type: "checkbox" });
  if (!(await ask("New mail from " + addr, [h("p", {}, "From now on their mail skips the inbox."), h("label", {}, "Also file it in ", to), h("p", {}),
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
    else if (r.url) ask("Unsubscribe on their site", [h("p", {}, "This sender needs you to confirm on their page:"),
      h("p", {}, h("a", { href: r.url, target: "_blank", rel: "noopener noreferrer" }, r.url))], null);
    else ask("Unsubscribe by email", [h("p", {}, "Send an email to: "), h("code", {}, (r.mailto || "").replace(/^mailto:/, ""))], null);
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
  if (r) toast(`Undone (${fmtN(r.messages)} messages)`);
  await refreshAll();
}

// ---------- AI ----------
async function classify() {
  const backend = S.ai;
  let confirm_cloud = false;
  if (backend === "cloud") {
    confirm_cloud = await ask("Use the cloud model?", [h("p", {}, "For each sender, the name and address, a few subject lines and Gmail's short previews are sent to the cloud provider. Full emails and attachments are never sent."),
      h("p", { class: "muted small" }, "The local model keeps everything on this machine.")], "Send and classify");
    if (!confirm_cloud) return;
  }
  const senders = S.selected.size ? [...S.selected] : null;
  const r = await runJob(api("ai/classify", { backend, confirm_cloud, senders, min_count: 2, limit: 60 }));
  if (r) toast(`AI labelled ${r.classified} senders` + (r.failed.length ? `, ${r.failed.length} failed` : ""));
  await loadSenders();
}

// ---------- organize ----------
async function loadFolders() {
  S.folders = (await api("folders")).folders;
  $("#folder-list").replaceChildren(...S.folders.map((f) => h("option", { value: f.name })));
  const tree = $("#folder-tree");
  tree.replaceChildren(...(S.folders.length ? S.folders.map((f) => h("li", {},
    folderName(f),
    h("span", { class: "cnt" }, fmtN(f.total) + (f.unread ? ` · ${fmtN(f.unread)} unread` : "")),
    h("button", { class: "btn sm", onclick: () => renameFolder(f) }, "Rename"),
    h("button", { class: "btn sm", onclick: () => mergeFolder(f) }, "Merge…"),
    h("button", { class: "btn sm danger", onclick: () => deleteFolder(f) }, "Delete"))) : [h("li", { class: "muted" }, "No folders yet.")]));
  const cur = $("#mv-source").value || "inbox";
  $("#mv-source").replaceWith(sourceSelect("mv-source", cur));
}
function folderName(f) {
  const i = f.name.lastIndexOf("/");
  const el = h("span", { class: "fname" }, i > 0 ? h("span", { class: "muted" }, f.name.slice(0, i + 1)) : null, f.name.slice(i + 1));
  el.style.paddingLeft = f.depth * 14 + "px"; // CSSOM: allowed by the page's CSP, unlike inline style attributes
  return el;
}
async function renameFolder(f) {
  const name = h("input", { value: f.name });
  if (!(await ask("Rename folder", [h("label", {}, "New name ", name), h("p", { class: "muted small" }, "Sub-folders move with it; rules are updated.")], "Rename"))) return;
  try { await api("folders/rename", { id: f.id, name: name.value }); toast("Renamed"); } catch (e) { toast(e.message); }
  await loadFolders();
}
async function mergeFolder(f) {
  const dst = h("select", {}, S.folders.filter((x) => x.id !== f.id).map((x) => h("option", { value: x.id }, x.name)));
  if (!dst.options.length) return toast("Create another folder first");
  if (!(await ask(`Merge "${f.name}"`, [h("p", {}, `Move its ${fmtN(f.total)} messages into:`), dst, h("p", { class: "muted small" }, `"${f.name}" is deleted afterwards. This can't be undone automatically.`)], "Merge"))) return;
  const r = await runJob(api("folders/merge", { src: f.id, dst: dst.value }));
  if (r) toast(r.description);
  await refreshAll();
}
async function deleteFolder(f) {
  const msg = f.total ? `Its ${fmtN(f.total)} messages are kept (in All Mail and any other folders); only the folder goes. This can't be undone.` : "It's empty.";
  if (!(await ask(`Delete "${f.name}"?`, [h("p", {}, msg)], "Delete folder", true))) return;
  try { await api("folders/delete", { id: f.id, force: f.total > 0 }); toast("Folder deleted"); } catch (e) { toast(e.message); }
  await refreshAll();
}
async function loadStructure() {
  const st = (await api("structure?min_count=3")).folders;
  const box = $("#structure");
  if (!st.length) { box.replaceChildren(h("p", { class: "empty" }, "No suggestions: sync first, or there's nothing obvious to file.")); return; }
  box.replaceChildren(...st.map((f) => h("div", { class: "st-folder" },
    h("div", { class: "st-head" }, h("input", { class: "st-name", value: f.folder, "aria-label": "Folder name" }), h("span", { class: "muted" }, `${fmtN(f.count)} messages`)),
    h("div", { class: "st-senders" }, f.senders.map((s) => h("label", { class: "check", title: s.reason },
      h("input", { type: "checkbox", checked: true, "data-sender": s.address }), `${s.name || s.address} (${fmtN(s.count)})`))))));
  $("#st-actions").classList.remove("hidden");
}
async function applyStructure() {
  const mapping = {};
  for (const f of $$("#structure .st-folder")) {
    const name = $(".st-name", f).value.trim();
    const senders = $$("input[data-sender]:checked", f).map((i) => i.dataset.sender);
    if (name && senders.length) mapping[name] = (mapping[name] || []).concat(senders);
  }
  const nf = Object.keys(mapping).length, ns = Object.values(mapping).reduce((a, s) => a + s.length, 0);
  if (!nf) return toast("Nothing selected");
  const skip = $("#st-skip").checked, filters = $("#st-filters").checked;
  if (!(await ask("Apply structure", [h("p", {}, `${nf} folders, ${ns} senders.`), h("p", { class: "muted small" },
    (skip ? "Their mail is moved out of the inbox into the folders. " : "Their mail is labelled; the inbox is left alone. ") + (filters ? "Gmail filters file their new mail too." : ""))], "Apply"))) return;
  const r = await runJob(api("structure/apply", { mapping, skip_inbox: skip, create_filters: filters }));
  if (r) toast(`Organised: ${r.folders} folders, ${r.senders} senders, ${fmtN(r.messages)} messages`);
  $("#structure").replaceChildren();
  $("#st-actions").classList.add("hidden");
  await refreshAll();
}

// ---------- rules ----------
async function loadRules() {
  const rules = (await api("rules")).rules;
  $("#rules-table tbody").replaceChildren(...rules.map((r) => h("tr", {},
    h("td", {}, r.match), h("td", {}, r.pattern), h("td", {}, r.folder || "—"), h("td", {}, r.skip_inbox ? "skips" : "stays", r.mark_read ? ", read" : ""),
    h("td", {}, r.retention_days ? `${r.retention_action} after ${r.retention_days} days` : "—"),
    h("td", { class: "r" }, h("button", { class: "btn sm danger", onclick: () => deleteRule(r) }, "Stop")))));
  $("#rules-empty").classList.toggle("hidden", rules.length > 0);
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
    h("ul", {}, res.map((r) => h("li", {}, `${r.folder}: ${fmtN(r.count)} message(s) older than ${r.older_than_days} days → ${r.action}`))),
    total ? h("button", { class: "btn primary", onclick: runRetention }, `Clean up ${fmtN(total)} messages`) : h("p", { class: "muted" }, "Nothing to clean up."));
}
async function runRetention() {
  const r = await runJob(api("retention", { dry_run: false }));
  if (r) toast(`Cleaned up ${fmtN(r.reduce((a, x) => a + x.count, 0))} messages`);
  $("#retention").replaceChildren();
  await refreshAll();
}

// ---------- largest, history ----------
async function loadLargest() {
  const ms = (await api("largest?limit=60")).messages;
  $("#largest-table tbody").replaceChildren(...ms.map((m) => h("tr", {}, h("td", {}, m.subject || "(no subject)"), h("td", {}, m.from_addr),
    h("td", { class: "r" }, fmtSize(m.size)), h("td", {}, fmtDate(m.date)))));
}
async function refreshHistory() {
  const acts = (await api("history")).actions;
  $("#history-table tbody").replaceChildren(...acts.map((a) => h("tr", {},
    h("td", {}, new Date(a.at * 1000).toLocaleString()), h("td", {}, a.kind), h("td", {}, a.detail, a.undone_at ? h("span", { class: "badge" }, "undone") : null),
    h("td", { class: "r" }, a.count ? fmtN(a.count) : ""),
    h("td", { class: "r" }, a.undoable ? h("button", { class: "btn sm", onclick: () => undo(a.id) }, "Undo") : null))));
  $("#history-empty").classList.toggle("hidden", acts.length > 0);
}

// ---------- quick wins, storage ----------
async function loadWins() {
  const wins = (await api("wins")).wins;
  $("#wins").replaceChildren(...wins.map((w) => h("div", { class: "win" },
    h("div", { class: "win-main" }, h("h3", {}, w.title), h("p", { class: "muted" }, w.detail)),
    h("div", { class: "win-nums" }, h("div", { class: "v" }, fmtN(w.messages)), h("div", { class: "k" }, w.messages === 1 ? "email" : "emails"),
      w.bytes ? h("div", { class: "v sm" }, fmtSize(w.bytes)) : null),
    h("button", { class: "btn primary", onclick: () => reviewWin(w) }, w.action ? "Review" : "Show me"))));
  $("#wins-empty").classList.toggle("hidden", wins.length > 0);
}
function showTab(name) { $$(".tabs button").find((b) => b.dataset.tab === name).click(); }
function reviewWin(w) {
  if (!w.action) return showTab("largest");
  const target = w.action.query ? { query: w.action.query } : { senders: w.action.senders };
  planApply({ kind: w.action.kind, target, label: w.action.label || null }, { unsubscribe: w.unsubscribe ? w.senders : null });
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
function renderDomains() {
  const q = $("#f-search").value.trim().toLowerCase(), min = parseInt($("#f-min").value || "1", 10);
  const rows = S.domains.filter((d) => d.n >= min && (!q || d.domain.includes(q) || d.addresses.some((a) => a.includes(q))));
  $("#domains-table tbody").replaceChildren(...rows.map((d) => h("tr", {},
    h("td", {}, h("div", { class: "name" }, d.domain), h("div", { class: "addr" }, d.addresses.slice(0, 3).join(", ") + (d.addresses.length > 3 ? ` +${d.addresses.length - 3}` : ""), " ", gmailLink(d.gmail_url))),
    h("td", { class: "r" }, fmtN(d.senders)),
    h("td", { class: "r" }, fmtN(d.n), d.inbox ? h("div", { class: "addr" }, fmtN(d.inbox) + " in inbox") : null),
    h("td", { class: "r" }, fmtN(d.unread)),
    h("td", { class: "r" }, fmtSize(d.size)),
    h("td", {}, fmtDate(d.newest)),
    h("td", { class: "row-actions" },
      h("button", { class: "btn sm", onclick: () => planApply({ kind: "archive", target: { domain: d.domain } }) }, "Archive"),
      h("button", { class: "btn sm", onclick: () => moveDialog({ domain: d.domain }) }, "Move"),
      d.mailing_lists.length ? h("button", { class: "btn sm", onclick: () => unsubscribeDomain(d) }, "Unsubscribe all") : null,
      h("button", { class: "btn sm danger", onclick: () => planApply({ kind: "trash", target: { domain: d.domain } }) }, "Trash")))));
  $("#senders-empty").classList.toggle("hidden", S.domains.length > 0);
}
async function unsubscribeDomain(d) {
  const n = d.mailing_lists.length;
  if (!(await ask("Unsubscribe", [h("p", {}, `Unsubscribe from ${n} mailing list${n === 1 ? "" : "s"} at ${d.domain}: ${d.mailing_lists.join(", ")}?`),
    h("p", { class: "muted small" }, "Past mail is not touched. An unsubscribe can't be undone from here.")], "Unsubscribe"))) return;
  const res = await unsubscribeMany(d.mailing_lists);
  toast(`Unsubscribed from ${res.done}` + (res.manual.length ? `; ${res.manual.length} need a step on their side` : ""));
  showUnsubscribeResults(res);
  refreshHistory();
}
function setGroupBy(g) {
  S.groupBy = g;
  $$("#group-by button").forEach((b) => b.classList.toggle("on", b.dataset.g === g));
  const dom = g === "domain";
  $("#senders-table").closest(".table-wrap").classList.toggle("hidden", dom);
  $("#domains-wrap").classList.toggle("hidden", !dom);
  $("#bulk").classList.toggle("hidden", dom || S.selected.size === 0);
  $("#f-subs").closest("label").classList.toggle("hidden", dom);
  dom ? loadDomains() : loadSenders();
}
function reloadList() { return S.groupBy === "domain" ? loadDomains() : loadSenders(); }

async function exportCsv() {
  const r = await fetch("/api/export.csv", { headers: { "X-GC-Token": TOKEN } });
  if (!r.ok) return toast("Export failed: " + r.status);
  const name = (r.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/)?.[1] || "gmail-senders.csv";
  const url = URL.createObjectURL(await r.blob());
  const a = h("a", { href: url, download: name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

async function refreshAll() {
  await refreshStatus();
  await Promise.all([reloadList(), loadFolders(), loadRules(), loadLargest(), refreshHistory(), loadWins(), loadStorage()]);
}

// ---------- wiring ----------
const saved = localStorage.getItem("gc-theme");
if (saved) document.documentElement.dataset.theme = saved;
$("#theme-btn").onclick = () => {
  const dark = (document.documentElement.dataset.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light")) === "dark";
  document.documentElement.dataset.theme = dark ? "light" : "dark";
  localStorage.setItem("gc-theme", dark ? "light" : "dark");
};
if (!saved && matchMedia("(prefers-color-scheme: dark)").matches) document.documentElement.dataset.theme = "dark";
$$(".tabs button").forEach((b) => b.onclick = () => {
  $$(".tabs button").forEach((x) => x.classList.toggle("on", x === b));
  $$(".tab").forEach((t) => t.classList.toggle("hidden", t.id !== "tab-" + b.dataset.tab));
});
$("#sync-btn").onclick = () => sync(false);
let searchT;
$("#f-search").oninput = () => { clearTimeout(searchT); searchT = setTimeout(reloadList, 250); };
for (const id of ["#f-sort", "#f-min", "#f-subs", "#f-older"]) $(id).onchange = reloadList;
$$("#group-by button").forEach((b) => b.onclick = () => setGroupBy(b.dataset.g));
$("#export-btn").onclick = exportCsv;
$("#sel-all").onchange = (e) => { S.senders.forEach((s) => e.target.checked ? S.selected.add(s.from_addr) : S.selected.delete(s.from_addr)); renderSenders(); };
$("#bulk-clear").onclick = () => { S.selected.clear(); renderSenders(); };
$$("[data-bulk]").forEach((b) => b.onclick = () => {
  const who = [...S.selected];
  if (b.dataset.bulk === "move") return moveDialog({ senders: who });
  if (b.dataset.bulk === "label") return labelDialog(who);
  act(b.dataset.bulk, who);
});
$$("#ai-backend button").forEach((b) => b.onclick = () => { if (b.disabled) return; S.ai = b.dataset.b; localStorage.setItem("gc-ai", S.ai); refreshStatus(); });
$("#ai-run").onclick = classify;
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
$("#r-match").onchange = () => { $("#r-pattern").placeholder = { sender: "news@example.com", domain: "example.com", query: "from:example.com has:attachment" }[$("#r-match").value]; };
$("#rule-form").onsubmit = async (e) => {
  e.preventDefault();
  const days = parseInt($("#r-days").value || "0", 10);
  const r = await runJob(api("rules/add", { match: $("#r-match").value, pattern: $("#r-pattern").value, folder: $("#r-folder").value.trim() || null,
    skip_inbox: $("#r-skip").checked, mark_read: $("#r-read").checked, retention_days: days || null, retention_action: days ? $("#r-ret").value : null }));
  if (r) { toast(r.description + (r.applied ? ` · ${fmtN(r.applied.changed)} messages filed now` : "")); $("#rule-form").reset(); }
  await refreshAll();
};
$("#ret-preview").onclick = retentionPreview;

refreshAll().then(() => { if (!S.status.synced) sync(false); }).catch((e) => toast(e.message));
