/* Colony Greetings dashboard: plain JavaScript, no build step. Every value that came
   from the database goes through esc() before it is placed in HTML. */
const state = { user: null, tab: "today", tz: "Asia/Kolkata" };
const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const TYPE_LABEL = { birthday: "Birthday", anniversary: "Wedding anniversary" };
const STATUS_LABEL = { pending: "Waiting to send", queued: "Sending", submitted: "Handed to phone", sent: "Sent", delivered: "Delivered", failed: "Failed", cancelled: "Cancelled" };

// ---------- helpers ----------
function errorText(data, fallback) {
  if (!data || !data.detail) return fallback;
  if (typeof data.detail === "string") return data.detail;
  return data.detail.map((d) => `${(d.loc || []).slice(1).join(" ")}: ${d.msg}`).join("; ");
}
async function api(path, { method = "GET", body } = {}) {
  const res = await fetch("/api" + path, {
    method, credentials: "same-origin",
    headers: body !== undefined ? { "Content-Type": "application/json" } : {},
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => null);
  if (res.status === 401 && !path.startsWith("/auth/login")) { state.user = null; renderLogin(); throw new Error("Please sign in again"); }
  if (!res.ok) throw new Error(errorText(data, res.statusText));
  return data;
}
let toastTimer;
function toast(msg, bad = false) {
  const t = $("#toast"); t.textContent = msg; t.className = "show" + (bad ? " bad" : "");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => (t.className = ""), bad ? 6000 : 3500);
}
const fail = (e) => toast(e.message, true);
const fmtDate = (iso, opts = { day: "numeric", month: "short", year: "numeric" }) => new Date(iso + "T12:00:00").toLocaleDateString("en-IN", opts);
const fmtWhen = (iso) => iso ? new Date(iso).toLocaleString("en-IN", { timeZone: state.tz, day: "numeric", month: "short", hour: "numeric", minute: "2-digit" }) : "";
const chip = (status) => `<span class="chip ${esc(status)}">${esc(STATUS_LABEL[status] || status)}</span>`;
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

function openDialog(html, onMount) {
  const dlg = $("#dlg"); dlg.innerHTML = html;
  dlg.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => dlg.close()));
  if (!dlg.open) dlg.showModal();
  onMount && onMount(dlg);
}
const closeDialog = () => $("#dlg").close();
function confirmDialog(title, message, okLabel, danger = false) {
  return new Promise((resolve) => {
    openDialog(`<div class="dlg-body"><h2>${esc(title)}</h2><p style="margin-top:.7rem">${esc(message)}</p></div>
      <div class="dlg-foot"><button class="btn" data-close>Cancel</button><button class="btn ${danger ? "danger" : "primary"}" id="ok">${esc(okLabel)}</button></div>`,
      (dlg) => { $("#ok", dlg).onclick = () => { resolve(true); dlg.close(); }; dlg.addEventListener("close", () => resolve(false), { once: true }); });
  });
}

// ---------- shell ----------
const TABS = [["today", "Today"], ["residents", "Residents"], ["upcoming", "Coming up"], ["messages", "Messages"], ["templates", "Greetings text"], ["settings", "Settings"]];
function renderLogin() {
  $("#app").innerHTML = `<div class="login"><h1>Colony Greetings</h1><p class="hint">Sign in to manage birthday and anniversary messages.</p>
    <form id="lf"><label>Username<input type="text" id="u" autocomplete="username" required></label>
    <label>Password<input type="password" id="p" autocomplete="current-password" required></label>
    <div class="err" id="le"></div><button class="btn primary">Sign in</button></form></div>`;
  $("#lf").onsubmit = async (e) => {
    e.preventDefault();
    try { await api("/auth/login", { method: "POST", body: { username: $("#u").value, password: $("#p").value } }); await boot(); }
    catch (err) { $("#le").textContent = err.message; }
  };
}
function renderShell() {
  $("#app").innerHTML = `<header class="topbar"><div class="topbar-inner"><span class="brand">Colony Greetings</span>
    <nav class="tabs" aria-label="Sections">${TABS.map(([k, l]) => `<button data-tab="${k}">${l}</button>`).join("")}</nav>
    <span class="who">${esc(state.user)}<button id="logout">Sign out</button></span></div></header><main id="view"></main>`;
  document.querySelectorAll("[data-tab]").forEach((b) => b.addEventListener("click", () => go(b.dataset.tab)));
  $("#logout").onclick = async () => { await api("/auth/logout", { method: "POST" }); state.user = null; renderLogin(); };
}
async function go(tab) {
  state.tab = tab;
  document.querySelectorAll("[data-tab]").forEach((b) => {
    if (b.dataset.tab === tab) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
  const view = $("#view"); view.innerHTML = `<p class="hint">Loading…</p>`;
  try { await ({ today: viewToday, residents: viewResidents, upcoming: viewUpcoming, messages: viewMessages, templates: viewTemplates, settings: viewSettings })[tab](view); }
  catch (e) { if (state.user) view.innerHTML = `<div class="banner bad">${esc(e.message)}</div>`; }
}
async function boot() {
  try { const me = await api("/auth/me"); state.user = me.username; state.tz = me.timezone; renderShell(); go(state.tab); }
  catch { renderLogin(); }
}

// ---------- Today ----------
async function viewToday(view) {
  const [d, gw] = await Promise.all([api("/dashboard"), api("/gateway/status")]);
  state.tz = d.timezone;
  const c = d.counts;
  const gwClass = !gw.ok ? "off" : gw.mode === "simulation" ? "sim" : "";
  const entries = d.celebrations.map((e) => `<div class="entry"><div><div class="who-name">${esc(e.name)}</div>
      <div class="meta">${esc(TYPE_LABEL[e.occasion_type])}${e.house_number ? " · House " + esc(e.house_number) : ""}${e.detail ? " · " + esc(e.detail) : ""}</div></div>
      <div>${e.status ? chip(e.status) : `<span class="chip">Not sent</span>`}</div></div>`).join("");
  const next = d.upcoming[0];
  const emptyMsg = next ? `No birthdays or anniversaries today. Next up: ${esc(next.name)} on ${fmtDate(next.date, { day: "numeric", month: "long" })}.` : "No birthdays or anniversaries today.";
  view.innerHTML = `
    <div class="pagehead"><div><h1>${esc(d.colony_name)}</h1><p class="sub"><span class="gwdot ${gwClass}"></span>${esc(gw.detail)}</p></div>
      <div class="actions"><button class="btn" id="dry">Preview today's messages</button><button class="btn primary" id="run">Send today's messages now</button></div></div>
    ${d.automation_enabled ? "" : `<div class="banner bad">Automatic sending is paused. Nothing will go out at ${esc(d.send_time)} until you turn it on in Settings.</div>`}
    ${gw.mode === "simulation" ? `<div class="banner">Simulation mode: messages are recorded here but no real SMS is sent. Switch SMS_GATEWAY to android in .env when the phone is ready.</div>` : ""}
    ${gw.mode !== "simulation" && !gw.ok ? `<div class="banner bad">The SMS phone is not reachable. Messages will be retried automatically.</div>` : ""}
    <div class="register"><div class="register-head"><span class="date">${fmtDate(d.date, { weekday: "long", day: "numeric", month: "long" })}</span>
      <span class="hint">Messages go out automatically at ${esc(d.send_time)}</span></div>
      ${entries || `<div class="empty">${emptyMsg}</div>`}</div>
    <div class="figures">
      <div class="figure"><b>${c.submitted}</b><span>handed to the phone today</span></div>
      <div class="figure"><b>${c.delivered}</b><span>confirmed delivered</span></div>
      <div class="figure ${c.failed ? "warn" : ""}"><b>${c.failed}</b><span>failed</span></div>
      <div class="figure"><b>${c.residents_active}</b><span>active residents</span></div>
      <div class="figure"><b>${c.occasions_active}</b><span>occasions tracked</span></div></div>
    <section><h2>Coming up this week</h2>${upcomingTable(d.upcoming)}</section>`;
  $("#dry").onclick = () => runNow(true);
  $("#run").onclick = async () => { if (await confirmDialog("Send today's messages?", "Anyone who already received today's greeting will not get a second one.", "Send now")) runNow(false); };
}
function summaryText(s) {
  const bits = [`${plural(s.queued, "message", "messages")} queued`];
  if (s.duplicates) bits.push(`${s.duplicates} already sent earlier`);
  if (s.skipped_no_consent) bits.push(`${s.skipped_no_consent} skipped (no consent)`);
  if (s.skipped_inactive) bits.push(`${s.skipped_inactive} skipped (inactive)`);
  if (s.skipped_no_template) bits.push(`${s.skipped_no_template} skipped (no active greeting text)`);
  if (s.dispatch) bits.push(`${s.dispatch.submitted} handed to the phone`, ...(s.dispatch.failed + s.dispatch.retry_scheduled ? [`${s.dispatch.failed + s.dispatch.retry_scheduled} failed`] : []));
  return bits.join(", ");
}
async function runNow(dry) {
  try {
    const s = await api("/run-now", { method: "POST", body: { dry_run: dry } });
    if (!dry) { toast(summaryText(s)); return go("today"); }
    const items = s.would_send.map((w) => `<div class="would"><b>${esc(w.name)}</b> <span class="hint">${esc(w.number)}</span> ${w.already_sent ? chip("delivered").replace("Delivered", "Already sent today") : ""}<p class="hint" style="margin-top:.2rem">${esc(w.message)}</p></div>`).join("");
    const skipped = s.skipped_no_consent + s.skipped_inactive + s.skipped_no_template + s.skipped_bad_number;
    openDialog(`<div class="dlg-body"><h2>Preview for today</h2><p class="hint" style="margin:.4rem 0 1rem">Nothing has been sent.${skipped ? ` ${plural(skipped, "person is", "people are")} skipped (no consent, inactive or no greeting text).` : ""}</p>${items || "<p>No messages would be sent today.</p>"}</div>
      <div class="dlg-foot"><button class="btn primary" data-close>Close</button></div>`);
  } catch (e) { fail(e); }
}
function upcomingTable(rows) {
  if (!rows.length) return `<div class="table-wrap"><div class="empty">Nothing in this period.</div></div>`;
  return `<div class="table-wrap"><table><thead><tr><th>Date</th><th>Name</th><th>Occasion</th><th>SMS</th></tr></thead><tbody>${rows.map((r) => `<tr>
    <td>${fmtDate(r.date, { weekday: "short", day: "numeric", month: "short" })}<small>${r.days_away === 0 ? "today" : r.days_away === 1 ? "tomorrow" : "in " + r.days_away + " days"}</small></td>
    <td class="name">${esc(r.name)}${r.house_number ? `<small>House ${esc(r.house_number)}</small>` : ""}</td>
    <td>${esc(TYPE_LABEL[r.occasion_type])}${r.observed_early ? `<small>29 Feb, sent on 28 Feb this year</small>` : ""}</td>
    <td>${r.consent ? "Will be sent" : `<span class="chip cancelled">No consent</span>`}</td></tr>`).join("")}</tbody></table></div>`;
}

// ---------- Residents ----------
async function viewResidents(view, q = "", showInactive = true) {
  const rows = await api(`/residents?q=${encodeURIComponent(q)}&include_inactive=${showInactive}`);
  const occText = (r) => r.occasions.filter((o) => o.is_active).map((o) => `${o.occasion_type === "birthday" ? "Birthday" : "Anniversary"} ${o.occasion_day} ${MONTHS[o.occasion_month - 1].slice(0, 3)}`).join(", ") || "None";
  view.innerHTML = `<div class="pagehead"><div><h1>Residents</h1><p class="sub">${plural(rows.length, "person", "people")} shown</p></div>
    <div class="actions"><button class="btn" id="imp">Import from CSV</button><button class="btn primary" id="add">Add resident</button></div></div>
    <div class="toolbar"><input type="search" id="q" placeholder="Search name, number or house" value="${esc(q)}">
    <label class="check" style="margin:0"><input type="checkbox" id="inact" ${showInactive ? "checked" : ""}>Show inactive</label></div>
    <div class="table-wrap"><table><thead><tr><th>Name</th><th>Mobile</th><th>Occasions</th><th>SMS consent</th></tr></thead><tbody>
    ${rows.map((r) => `<tr class="clickable ${r.is_active ? "" : "faded"}" data-id="${r.resident_id}">
      <td class="name">${esc(r.full_name)}${r.house_number ? `<small>House ${esc(r.house_number)}</small>` : ""}${r.is_active ? "" : "<small>Inactive</small>"}</td>
      <td>${esc(r.mobile_number)}${r.shared_number ? `<small style="color:var(--red)">Number shared with another resident</small>` : ""}</td>
      <td>${esc(occText(r))}</td><td>${r.consent_status ? "Yes" : `<span class="chip cancelled">No</span>`}</td></tr>`).join("") || `<tr><td colspan="4" class="empty">No residents yet. Add one, or import a CSV file.</td></tr>`}
    </tbody></table></div>`;
  let timer; $("#q").oninput = (e) => { clearTimeout(timer); timer = setTimeout(() => viewResidents(view, e.target.value, $("#inact").checked).then(() => { const i = $("#q"); i.focus(); i.setSelectionRange(i.value.length, i.value.length); }), 300); };
  $("#inact").onchange = (e) => viewResidents(view, $("#q").value, e.target.checked);
  $("#add").onclick = () => residentDialog(null);
  $("#imp").onclick = importDialog;
  view.querySelectorAll("tr.clickable").forEach((tr) => (tr.onclick = () => residentDialog(rows.find((r) => r.resident_id == tr.dataset.id))));
}
function occRow(o = { occasion_type: "birthday", occasion_day: "", occasion_month: 1, occasion_year: "" }) {
  return `<div class="occ-row" data-id="${o.occasion_id || ""}">
    <select aria-label="Occasion type"><option value="birthday" ${o.occasion_type === "birthday" ? "selected" : ""}>Birthday</option><option value="anniversary" ${o.occasion_type === "anniversary" ? "selected" : ""}>Wedding anniversary</option></select>
    <input type="number" min="1" max="31" placeholder="Day" aria-label="Day" value="${esc(o.occasion_day)}">
    <select aria-label="Month">${MONTHS.map((m, i) => `<option value="${i + 1}" ${o.occasion_month == i + 1 ? "selected" : ""}>${m}</option>`).join("")}</select>
    <input type="number" min="1900" placeholder="Year (optional)" aria-label="Year, optional" value="${esc(o.occasion_year ?? "")}">
    <button type="button" class="btn small danger rm" aria-label="Remove occasion">Remove</button></div>`;
}
function residentDialog(r) {
  const isNew = !r;
  openDialog(`<form id="rf"><div class="dlg-body"><h2>${isNew ? "Add resident" : "Edit resident"}</h2><div style="margin-top:1rem">
    <label>Full name<input type="text" id="rn" required maxlength="120" value="${esc(r?.full_name)}"></label>
    <div class="row"><label>Mobile number<input type="text" id="rm" required inputmode="tel" value="${esc(r?.mobile_number)}"><small>10 digits, or with country code</small></label>
    <label>House number (optional)<input type="text" id="rh" maxlength="40" value="${esc(r?.house_number)}"></label></div>
    <label class="check"><input type="checkbox" id="rc" ${r?.consent_status ? "checked" : ""}><span>This resident has agreed to receive greetings by SMS<small>No message is sent without this.</small></span></label>
    <label class="check"><input type="checkbox" id="ra" ${r?.is_active === false ? "" : "checked"}><span>Active</span></label>
    <h3 style="margin:1rem 0 .2rem">Birthdays and anniversaries</h3><p class="hint" style="margin-bottom:.6rem">Leave the year empty if unknown. 29 February is celebrated on 28 February in other years.</p>
    <div id="occs">${(r?.occasions || []).map(occRow).join("")}</div>
    <button type="button" class="btn small" id="addocc">Add occasion</button><div class="err" id="re" style="margin-top:.8rem"></div></div></div>
    <div class="dlg-foot">${isNew ? "" : `<button type="button" class="btn danger spacer" id="del">Remove…</button>`}<button type="button" class="btn" data-close>Cancel</button><button class="btn primary">Save</button></div></form>`,
    (dlg) => {
      const occs = $("#occs", dlg);
      if (isNew) occs.insertAdjacentHTML("beforeend", occRow());
      dlg.addEventListener("click", (e) => { if (e.target.classList.contains("rm")) e.target.closest(".occ-row").remove(); });
      $("#addocc", dlg).onclick = () => occs.insertAdjacentHTML("beforeend", occRow({ occasion_type: "anniversary", occasion_day: "", occasion_month: 1, occasion_year: "" }));
      $("#rf", dlg).onsubmit = async (e) => {
        e.preventDefault();
        const occasions = [...occs.querySelectorAll(".occ-row")].filter((row) => row.querySelectorAll("input")[0].value).map((row) => {
          const [type, month] = row.querySelectorAll("select"), [day, year] = row.querySelectorAll("input");
          return { occasion_id: row.dataset.id ? +row.dataset.id : null, occasion_type: type.value, occasion_day: +day.value, occasion_month: +month.value, occasion_year: year.value ? +year.value : null };
        });
        const body = { full_name: $("#rn", dlg).value, mobile_number: $("#rm", dlg).value, house_number: $("#rh", dlg).value, consent_status: $("#rc", dlg).checked, is_active: $("#ra", dlg).checked, occasions };
        try { await api(isNew ? "/residents" : `/residents/${r.resident_id}`, { method: isNew ? "POST" : "PUT", body }); closeDialog(); toast("Saved"); go("residents"); }
        catch (err) { $("#re", dlg).textContent = err.message; }
      };
      if (!isNew) $("#del", dlg).onclick = () => removeDialog(r);
    });
}
function removeDialog(r) {
  openDialog(`<div class="dlg-body"><h2>Remove ${esc(r.full_name)}</h2><p style="margin-top:.7rem">Deactivating keeps their records but stops all messages. Deleting permanently erases the resident, their dates and their message history.</p></div>
    <div class="dlg-foot"><button class="btn" data-close>Cancel</button><button class="btn" id="deact">Deactivate</button><button class="btn danger" id="perm">Delete permanently</button></div>`,
    (dlg) => {
      const act = (perm) => async () => { try { await api(`/residents/${r.resident_id}${perm ? "?permanent=true" : ""}`, { method: "DELETE" }); closeDialog(); toast(perm ? "Deleted" : "Deactivated"); go("residents"); } catch (e) { fail(e); } };
      $("#deact", dlg).onclick = act(false); $("#perm", dlg).onclick = act(true);
    });
}
function importDialog() {
  openDialog(`<div class="dlg-body"><h2>Import residents from CSV</h2><p class="hint" style="margin:.5rem 0 1rem">Save your spreadsheet as CSV with these column headings: <b>name, mobile, house, consent, birthday, anniversary</b>. Dates look like 14-03 or 14-03-1985. Put <b>yes</b> in consent only for residents who agreed to receive SMS. Residents already in the list are skipped.</p>
    <label>CSV file<input type="file" id="csvf" accept=".csv,text/csv"></label><div id="impres"></div></div>
    <div class="dlg-foot"><button class="btn" data-close>Close</button><button class="btn primary" id="doimp" disabled>Import</button></div>`,
    (dlg) => {
      let text = "";
      $("#csvf", dlg).onchange = async (e) => { text = e.target.files[0] ? await e.target.files[0].text() : ""; $("#doimp", dlg).disabled = !text; };
      $("#doimp", dlg).onclick = async () => {
        try {
          const r = await api("/residents/import", { method: "POST", body: { csv: text } });
          $("#impres", dlg).innerHTML = `<div class="banner good">${plural(r.created, "resident", "residents")} added${r.skipped_existing ? `, ${r.skipped_existing} already existed` : ""}.</div>` +
            (r.errors.length ? `<div class="banner bad"><b>${plural(r.errors.length, "row needs", "rows need")} fixing:</b><br>${r.errors.map((x) => `Row ${x.row}: ${esc(x.error)}`).join("<br>")}</div>` : "");
          $("#doimp", dlg).disabled = true; go("residents");
        } catch (e) { fail(e); }
      };
    });
}

// ---------- Coming up ----------
async function viewUpcoming(view, days = 30) {
  const rows = await api(`/occasions/upcoming?days=${days}`);
  view.innerHTML = `<div class="pagehead"><div><h1>Coming up</h1><p class="sub">${plural(rows.length, "occasion", "occasions")} in the next ${days} days</p></div>
    <select id="days" aria-label="Period" style="width:auto">${[30, 60, 90, 365].map((n) => `<option value="${n}" ${n == days ? "selected" : ""}>Next ${n === 365 ? "year" : n + " days"}</option>`).join("")}</select></div>${upcomingTable(rows)}`;
  $("#days").onchange = (e) => viewUpcoming(view, +e.target.value);
}

// ---------- Messages ----------
async function viewMessages(view, status = "", date = "") {
  const qs = new URLSearchParams({ limit: 150, ...(status && { status }), ...(date && { scheduled_date: date }) });
  const data = await api("/logs?" + qs);
  const acts = (l) => [
    ["failed", "pending"].includes(l.status) ? `<button class="btn small" data-act="retry" data-id="${l.log_id}">Retry</button>` : "",
    ["failed", "pending"].includes(l.status) ? `<button class="btn small" data-act="cancel" data-id="${l.log_id}">Cancel</button>` : "",
    !["pending", "queued"].includes(l.status) ? `<button class="btn small" data-act="resend" data-id="${l.log_id}">Send again</button>` : ""].join(" ");
  const detail = (l) => {
    const bits = [];
    if (l.failure_reason) bits.push(esc(l.failure_reason));
    if (l.status === "failed" && !l.permanent_failure && l.next_retry_at) bits.push(`Retry ${l.retry_count} at ${fmtWhen(l.next_retry_at)}`);
    if (l.delivered_at) bits.push("Delivered " + fmtWhen(l.delivered_at)); else if (l.submitted_at) bits.push("Handed to phone " + fmtWhen(l.submitted_at));
    if (l.message_type === "manual_resend") bits.push("Sent again by an administrator");
    return bits.join("<br>");
  };
  view.innerHTML = `<div class="pagehead"><div><h1>Messages</h1><p class="sub">${data.total} in total, newest first</p></div><div class="actions"><button class="btn" id="retryall">Retry today's failed messages</button></div></div>
    <div class="toolbar"><select id="fs" aria-label="Status"><option value="">All statuses</option>${Object.keys(STATUS_LABEL).map((s) => `<option value="${s}" ${s === status ? "selected" : ""}>${STATUS_LABEL[s]}</option>`).join("")}</select>
    <input type="date" id="fd" value="${esc(date)}" aria-label="Date"></div>
    <div class="table-wrap"><table><thead><tr><th>Date</th><th>Resident</th><th>Message</th><th>Status</th><th>Details</th><th></th></tr></thead><tbody>
    ${data.items.map((l) => `<tr><td>${fmtDate(l.scheduled_date, { day: "numeric", month: "short" })}</td><td class="name">${esc(l.resident_name)}<small>${esc(l.recipient_number)}</small></td>
      <td class="msg">${esc(l.message_content)}<small>${esc(l.encoding)}, ${plural(l.segments, "SMS", "SMS")}</small></td><td>${chip(l.status)}</td><td class="hint">${detail(l)}</td><td class="acts">${acts(l)}</td></tr>`).join("") || `<tr><td colspan="6" class="empty">No messages match.</td></tr>`}
    </tbody></table></div>`;
  $("#fs").onchange = () => viewMessages(view, $("#fs").value, $("#fd").value);
  $("#fd").onchange = () => viewMessages(view, $("#fs").value, $("#fd").value);
  $("#retryall").onclick = async () => { try { const r = await api("/logs/retry-failed", { method: "POST" }); toast(`${plural(r.retried, "message", "messages")} retried`); viewMessages(view, status, date); } catch (e) { fail(e); } };
  view.querySelectorAll("[data-act]").forEach((b) => (b.onclick = async () => {
    const { act, id } = b.dataset;
    if (act === "resend" && !(await confirmDialog("Send this message again?", "The resident will receive the same greeting a second time.", "Send again"))) return;
    try { await api(`/logs/${id}/${act}`, { method: "POST" }); toast("Done"); viewMessages(view, status, date); } catch (e) { fail(e); }
  }));
}

// ---------- Greeting texts ----------
async function viewTemplates(view) {
  const list = await api("/templates");
  view.innerHTML = `<div class="pagehead"><div><h1>Greeting text</h1><p class="sub">If several texts are active for an occasion, one is picked at random each time.</p></div><button class="btn primary" id="newt">Add greeting text</button></div>
    <div class="table-wrap"><table><thead><tr><th>Name</th><th>For</th><th>Text</th><th>In use</th></tr></thead><tbody>
    ${list.map((t) => `<tr class="clickable ${t.is_active ? "" : "faded"}" data-id="${t.template_id}"><td class="name">${esc(t.template_name)}</td><td>${esc(TYPE_LABEL[t.occasion_type])}</td><td class="msg">${esc(t.message_content)}</td><td>${t.is_active ? "Yes" : "No"}</td></tr>`).join("")}
    </tbody></table></div>`;
  $("#newt").onclick = () => templateDialog(null);
  view.querySelectorAll("tr.clickable").forEach((tr) => (tr.onclick = () => templateDialog(list.find((t) => t.template_id == tr.dataset.id))));
}
function templateDialog(t) {
  openDialog(`<form id="tf"><div class="dlg-body"><h2>${t ? "Edit greeting text" : "Add greeting text"}</h2><div style="margin-top:1rem">
    <div class="row"><label>Name<input type="text" id="tn" required maxlength="80" value="${esc(t?.template_name)}"></label>
    <label>For<select id="tt"><option value="birthday" ${t?.occasion_type === "birthday" ? "selected" : ""}>Birthday</option><option value="anniversary" ${t?.occasion_type === "anniversary" ? "selected" : ""}>Wedding anniversary</option></select></label></div>
    <label>Message<textarea id="tc" required maxlength="1000">${esc(t?.message_content)}</textarea><small>You can use {name}, {occasion} and {colony_name}.</small></label>
    <div class="preview" id="pv"></div><label class="check"><input type="checkbox" id="ta" ${t?.is_active === false ? "" : "checked"}><span>Use this text</span></label><div class="err" id="te"></div></div></div>
    <div class="dlg-foot">${t ? `<button type="button" class="btn danger spacer" id="dt">Delete</button>` : ""}<button type="button" class="btn" data-close>Cancel</button><button class="btn primary">Save</button></div></form>`,
    (dlg) => {
      let timer; const refresh = () => { clearTimeout(timer); timer = setTimeout(async () => {
        try { const p = await api("/templates/preview", { method: "POST", body: { message_content: $("#tc", dlg).value, occasion_type: $("#tt", dlg).value } });
          $("#pv", dlg).innerHTML = `${esc(p.text) || "<span class='hint'>Type a message to see it here.</span>"}<small>${p.info.encoding}, ${p.info.length} characters, ${plural(p.info.segments, "SMS", "SMS")}${p.info.encoding === "UCS-2" ? " (non-English characters make each SMS shorter)" : ""}${p.unknown_placeholders.length ? ` · unknown: ${esc(p.unknown_placeholders.join(", "))}` : ""}</small>`; } catch {} }, 250); };
      $("#tc", dlg).oninput = refresh; $("#tt", dlg).onchange = refresh; refresh();
      $("#tf", dlg).onsubmit = async (e) => { e.preventDefault();
        const body = { template_name: $("#tn", dlg).value, occasion_type: $("#tt", dlg).value, message_content: $("#tc", dlg).value, is_active: $("#ta", dlg).checked };
        try { await api(t ? `/templates/${t.template_id}` : "/templates", { method: t ? "PUT" : "POST", body }); closeDialog(); toast("Saved"); go("templates"); } catch (err) { $("#te", dlg).textContent = err.message; } };
      if (t) $("#dt", dlg).onclick = async () => { if (await confirmDialog("Delete this greeting text?", "This cannot be undone.", "Delete", true)) { try { await api(`/templates/${t.template_id}`, { method: "DELETE" }); toast("Deleted"); go("templates"); } catch (e) { fail(e); } } };
    });
}

// ---------- Settings ----------
async function viewSettings(view) {
  const [s, audit] = await Promise.all([api("/settings"), api("/audit?limit=30")]);
  view.innerHTML = `<div class="pagehead"><h1>Settings</h1></div>
    <form id="sf" style="max-width:34rem"><label>Colony name<small>Used in messages as {colony_name}.</small><input type="text" id="sc" required maxlength="60" value="${esc(s.colony_name)}"></label>
    <div class="row"><label>Daily send time<input type="time" id="st" required value="${esc(s.send_time)}"></label><label>Time zone<input type="text" id="sz" required value="${esc(s.timezone)}"></label></div>
    <div class="row"><label>Retries for a failed message<small>0 to 10</small><input type="number" id="sr" min="0" max="10" value="${s.max_retries}"></label><label>Minutes between retries<input type="number" id="sd" min="1" max="1440" value="${s.retry_delay_minutes}"></label></div>
    <label class="check"><input type="checkbox" id="sa" ${s.automation_enabled ? "checked" : ""}><span>Send greetings automatically every day<small>Turn this off to pause everything. You can still send manually from the Today page.</small></span></label>
    <div class="err" id="se"></div><button class="btn primary">Save settings</button></form>
    <section><h2>Change password</h2><form id="pf" style="max-width:24rem"><label>Current password<input type="password" id="pc" autocomplete="current-password" required></label>
    <label>New password<small>At least 8 characters.</small><input type="password" id="pn" minlength="8" autocomplete="new-password" required></label><div class="err" id="pe"></div><button class="btn">Change password</button></form></section>
    <section><h2>Recent administrator activity</h2><div class="table-wrap"><table><thead><tr><th>When</th><th>Who</th><th>Action</th><th>Details</th></tr></thead><tbody>
    ${audit.map((a) => `<tr><td>${fmtWhen(a.created_at)}</td><td>${esc(a.admin)}</td><td>${esc(a.action.replaceAll("_", " "))}</td><td class="hint">${esc(a.detail)}</td></tr>`).join("")}</tbody></table></div></section>`;
  $("#sf").onsubmit = async (e) => { e.preventDefault();
    try { const r = await api("/settings", { method: "PUT", body: { colony_name: $("#sc").value, send_time: $("#st").value, timezone: $("#sz").value, max_retries: +$("#sr").value, retry_delay_minutes: +$("#sd").value, automation_enabled: $("#sa").checked } }); state.tz = r.timezone; $("#se").textContent = ""; toast("Settings saved"); }
    catch (err) { $("#se").textContent = err.message; } };
  $("#pf").onsubmit = async (e) => { e.preventDefault();
    try { await api("/auth/change-password", { method: "POST", body: { current_password: $("#pc").value, new_password: $("#pn").value } }); $("#pf").reset(); $("#pe").textContent = ""; toast("Password changed"); }
    catch (err) { $("#pe").textContent = err.message; } };
}

boot();
