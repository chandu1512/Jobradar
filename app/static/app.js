const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const form = $("#f"),
  list = $("#list"),
  more = $("#more");

let lastCursor = null;
let currentTotal = null;
let loadRequest = 0;
let categoryLabels = {};
let jobsById = new Map();
let evalsCache = null;
let statsCache = null;
let statesCache = null;
let activeTab = "jobs";
let lastTriggerEl = null;
let toastTimer = null;
let sseFailures = 0;
let pollingTimer = null;
let workspaceToken = localStorage.getItem("jobradar.workspace") || "";

const authHeaders = () => (workspaceToken ? { Authorization: `Bearer ${workspaceToken}` } : {});
const esc = (s) =>
  String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);

function safeUrl(value) {
  try {
    const url = new URL(value);
    return ["https:", "http:"].includes(url.protocol) ? url.href : "#";
  } catch {
    return "#";
  }
}

function ago(t) {
  if (!t) return "unknown";
  const m = Math.max(0, (Date.now() - new Date(t)) / 60000);
  if (m < 1) return "just now";
  if (m < 60) return `${Math.round(m)}m ago`;
  if (m < 1440) return `${Math.round(m / 60)}h ago`;
  return `${Math.round(m / 1440)}d ago`;
}

function showToast(message, actionLabel, onAction) {
  const el = $("#toast");
  el.replaceChildren();
  const span = document.createElement("span");
  span.textContent = message;
  el.append(span);
  if (actionLabel && onAction) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = actionLabel;
    btn.onclick = () => {
      el.hidden = true;
      onAction();
    };
    el.append(btn);
  }
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.hidden = true;
  }, 5000);
}

async function ensureWorkspace() {
  if (!workspaceToken) {
    const response = await fetch("/workspaces", { method: "POST" });
    if (!response.ok) throw new Error("Could not create workspace");
    workspaceToken = (await response.json()).token;
    localStorage.setItem("jobradar.workspace", workspaceToken);
  }
}

async function getJsonWithMeta(url, options = {}) {
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      const response = await fetch(url, {
        ...options,
        signal: AbortSignal.timeout(15000),
        headers: { ...authHeaders(), ...(options.headers || {}) },
      });
      if (!response.ok) {
        if ([502, 503, 504].includes(response.status) && attempt < 2) {
          await new Promise((r) => setTimeout(r, 400 * (attempt + 1)));
          continue;
        }
        throw new Error(`Request failed: ${response.status}`);
      }
      const totalHeader = response.headers.get("X-Total-Count");
      const total = totalHeader !== null ? Number(totalHeader) : null;
      return { data: await response.json(), total: Number.isFinite(total) ? total : null };
    } catch (error) {
      if (attempt === 2 || !(error instanceof TypeError || error.name === "TimeoutError")) throw error;
      await new Promise((r) => setTimeout(r, 400 * (attempt + 1)));
    }
  }
}

async function getJson(url, options = {}) {
  return (await getJsonWithMeta(url, options)).data;
}

function params() {
  const fd = new FormData(form);
  const p = new URLSearchParams();
  for (const k of [
    "q", "company", "category", "level", "state", "date_field", "hours", "sort",
    "sponsorship", "requirement", "applied", "min_comp", "comp_interval", "available_from",
  ]) {
    const v = fd.get(k);
    if (v) p.set(k, String(v));
  }
  for (const key of [
    "remote", "salary_disclosed", "opt_mentioned", "keep_unknown_pay",
    "sponsor_history_only", "reactivated_only",
  ]) {
    if (fd.get(key)) p.set(key, "true");
  }
  return p;
}

function restoreFromUrl() {
  const urlParams = new URLSearchParams(location.search);
  for (const k of [
    "q", "company", "category", "level", "state", "date_field", "hours", "sort",
    "sponsorship", "requirement", "applied", "min_comp", "comp_interval", "available_from",
  ]) {
    if (urlParams.has(k) && form.elements[k]) form.elements[k].value = urlParams.get(k);
  }
  for (const key of [
    "remote", "salary_disclosed", "opt_mentioned", "keep_unknown_pay",
    "sponsor_history_only", "reactivated_only",
  ]) {
    if (form.elements[key]) form.elements[key].checked = urlParams.get(key) === "true";
  }
  const tab = urlParams.get("tab");
  if (tab && ["jobs", "coverage", "evals"].includes(tab)) switchTab(tab, false);
}

function syncUrl() {
  const p = params();
  if (p.get("date_field") === "posted") p.delete("date_field");
  if (p.get("hours") === "168") p.delete("hours");
  if (p.get("sort") === "newest_posted") p.delete("sort");
  if (p.get("comp_interval") === "year" && !p.get("min_comp")) p.delete("comp_interval");
  if (p.get("applied") === "all") p.delete("applied");
  if (activeTab !== "jobs") p.set("tab", activeTab);
  const qs = p.toString();
  const next = qs ? `${location.pathname}?${qs}` : location.pathname;
  history.replaceState(null, "", next);
}

function formatPay(j) {
  const ranges = j.salary?.ranges || [];
  if (!ranges.length) return "";
  return ranges
    .slice(0, 2)
    .map((r) => {
      const cur = r.currency || "$";
      const lo = Number(r.min).toLocaleString();
      const hi = Number(r.max).toLocaleString();
      const span = r.min === r.max ? lo : `${lo}–${hi}`;
      const unit = r.interval ? ` / ${r.interval}` : " (unit unstated)";
      return `${cur} ${span}${unit}`;
    })
    .join("; ");
}

function visaBadge(status) {
  return {
    offered: { text: "Sponsorship offered", cls: "good" },
    not_offered: { text: "No sponsorship", cls: "bad" },
    conflicting: { text: "Conflicting visa text", cls: "warn" },
    unknown: { text: "Visa unknown", cls: "" },
  }[status || "unknown"];
}

function renderActivePills() {
  const container = $("#active-pills");
  const p = params();
  const labels = {
    q: "Search", company: "Company", category: "Category", level: "Level",
    state: "State", date_field: "Date", hours: "Window", sort: "Sort", sponsorship: "Visa",
    requirement: "Req", applied: "Applied", min_comp: "Min pay", keep_unknown_pay: "Incl. unstated pay",
    available_from: "Start ≥", remote: "Remote", salary_disclosed: "Salary disclosed",
    opt_mentioned: "OPT/CPT", sponsor_history_only: "Sponsor history", reactivated_only: "Reactivated",
  };
  const pills = [];
  for (const [k, v] of p.entries()) {
    if (k === "comp_interval") continue;
    if (k === "date_field" && v === "posted") continue;
    if (k === "hours" && v === "168") continue;
    if (k === "sort" && v === "newest_posted") continue;
    if (k === "applied" && v === "all") continue;
    const text = v === "true" ? labels[k] : `${labels[k] || k}: ${k === "category" ? (categoryLabels[v] || v) : v}`;
    pills.push({ k, text });
  }
  container.replaceChildren(
    ...pills.map(({ k, text }) => {
      const span = document.createElement("span");
      span.className = "pill";
      span.innerHTML = `${esc(text)} <button type="button" aria-label="Remove ${esc(text)} filter">×</button>`;
      span.querySelector("button").onclick = () => {
        const el = form.elements[k];
        if (!el) return;
        if (el.type === "checkbox") el.checked = false;
        else {
          el.value =
            k === "date_field" ? "posted" : k === "hours" ? "168" : k === "sort" ? "newest_posted" : k === "applied" ? "all" : "";
        }
        load(true);
      };
      return span;
    }),
  );
}

function syncFilters() {
  const p = params();
  const count = [...p].filter(([k, v]) => {
    if (k === "comp_interval") return false;
    if (k === "date_field" && v === "posted") return false;
    if (k === "hours" && v === "168") return false;
    if (k === "sort" && v === "newest_posted") return false;
    if (k === "applied" && v === "all") return false;
    return true;
  }).length;
  $("#filter-count").textContent = count ? `${count} active` : "Filters";
  $$("[data-category]").forEach((button) => {
    const active = button.dataset.category === (p.get("category") || "");
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  });
  renderActivePills();
  syncUrl();
}

function row(j, fresh) {
  jobsById.set(String(j.id), j);
  const li = document.createElement("li");
  li.className = `job-card${fresh ? " fresh" : ""}${j.applied ? " is-applied" : ""}`;
  li.dataset.id = j.id;
  const company = j.company || "Company";
  const initials = company.split(/\s+/).slice(0, 2).map((w) => w[0]).join("").toUpperCase();
  const tone = [...company].reduce((n, c) => n + c.charCodeAt(0), 0) % 4;
  const category = (j.categories || []).map((c) => categoryLabels[c]).find(Boolean);
  const href = esc(safeUrl(j.url));
  const pay = formatPay(j);
  const visa = visaBadge(j.sponsorship?.status);
  const reqCount = (j.requirements?.findings || []).length;
  const history = j.sponsor_history || [];
  const postedDays = j.posted_at ? (Date.now() - new Date(j.posted_at)) / 86400000 : null;
  const isFreshPost = postedDays !== null && postedDays <= 3;
  const isOlderPost = postedDays !== null && postedDays > 30 && postedDays <= 365;
  const isStalePost = postedDays !== null && postedDays > 365;

  li.innerHTML = `
    <div class="company-avatar tone-${tone}" aria-hidden="true">${esc(initials)}</div>
    <div class="job-info">
      <div class="company-row">
        <span class="company-name">${esc(company)}</span>
        <span class="ats-badge">${esc(j.ats || "ats")}</span>
        ${j.signals?.department ? `<span class="ats-badge" title="Department">${esc(j.signals.department)}</span>` : ""}
        ${isFreshPost ? '<span class="tag new">New posting</span>' : ""}
        ${isOlderPost ? '<span class="tag warn">Posted &gt;30d ago</span>' : ""}
        ${isStalePost ? '<span class="tag bad">Stale &gt;1y</span>' : ""}
      </div>
      <h3 class="job-title"><a href="${href}" target="_blank" rel="noopener noreferrer">${esc(j.title)}</a></h3>
      <p class="job-location"><span aria-hidden="true">⌖ </span>${esc(j.location || "Location not specified")}</p>
      <div class="job-tags">
        ${category ? `<span class="tag info">${esc(category)}</span>` : ""}
        ${j.remote ? '<span class="tag remote">Remote</span>' : ""}
        ${pay ? `<span class="tag good">${esc(pay)}</span>` : ""}
        <span class="tag ${visa.cls}">${esc(visa.text)}</span>
        ${j.opt?.mentioned ? '<span class="tag warn">OPT/CPT mentioned</span>' : ""}
        ${j.entry_level?.status === "entry_evidence" ? '<span class="tag good">Entry evidence</span>' : ""}
        ${j.entry_level?.status === "review_required" ? '<span class="tag warn">Review level</span>' : ""}
        ${j.applied ? '<span class="tag good">✓ Applied</span>' : j.previously_applied_similar ? '<span class="tag warn">Similar applied</span>' : ""}
        ${j.possible_repost_of?.length ? '<span class="tag warn">Possible repost</span>' : ""}
        ${j.reactivation_count ? '<span class="tag info">Reactivated</span>' : ""}
        ${reqCount ? `<span class="tag">${reqCount} req ${reqCount === 1 ? "flag" : "flags"}</span>` : ""}
        ${history.length ? `<span class="tag info">Sponsor history (${history.length})</span>` : ""}
      </div>
    </div>
    <div class="job-side">
      <div class="dates-stack">
        ${j.posted_at ? `<span class="age" data-prefix="Posted" data-t="${esc(j.posted_at)}">Posted ${ago(j.posted_at)}</span>` : '<span class="age">Posted unstated</span>'}
        <span class="age sub" data-prefix="Discovered" data-t="${esc(j.first_seen)}">Discovered ${ago(j.first_seen)}</span>
      </div>
      <div class="card-actions">
        <a class="apply-link" href="${href}" target="_blank" rel="noopener noreferrer" aria-label="${esc(`Apply to ${j.title} at ${company} (new tab)`)}">Apply <span aria-hidden="true">↗</span></a>
        <div class="secondary-actions">
          <button type="button" class="details-button">Details</button>
          <button type="button" class="application-button${j.applied ? " applied" : ""}">${j.applied ? "Applied ✓" : "Mark applied"}</button>
        </div>
      </div>
    </div>`;

  li.querySelector(".details-button").onclick = (ev) => openDrawer(j, ev.currentTarget);
  li.querySelector(".application-button").onclick = (ev) => toggleApplied(j, ev.currentTarget);
  return li;
}

async function toggleApplied(j, button) {
  button.disabled = true;
  try {
    await ensureWorkspace();
    const wasApplied = Boolean(j.applied);
    if (wasApplied) {
      const resp = await fetch(`/applications/${j.application_id}`, { method: "DELETE", headers: authHeaders() });
      if (!resp.ok) throw new Error(`Undo failed: ${resp.status}`);
      j.applied = false;
      j.application_id = null;
      showToast(`Removed applied mark for ${j.company}`);
    } else {
      const resp = await fetch("/applications", {
        method: "POST",
        headers: { ...authHeaders(), "Content-Type": "application/json" },
        body: JSON.stringify([{ company: j.company, title: j.title, url: j.url }]),
      });
      if (!resp.ok) throw new Error(`Sync failed: ${resp.status}`);
      const data = await resp.json();
      j.applied = true;
      j.application_id = data.application_ids?.[0] ?? null;
      $("#workspace-status").textContent = "Private workspace connected. Applications sync with your token.";
      showToast(`Marked applied: ${j.title}`, "Undo", () => toggleApplied(j, button));
    }
    const existing = list.querySelector(`li[data-id="${CSS.escape(String(j.id))}"]`);
    if (existing) existing.replaceWith(row(j));
    if (!$("#drawer").hidden && $("#drawer").dataset.jobId === String(j.id)) renderDrawer(j);
  } catch (error) {
    $("#workspace-status").textContent = error.message;
    showToast(error.message);
  } finally {
    button.disabled = false;
  }
}

function openDrawer(j, triggerEl) {
  lastTriggerEl = triggerEl;
  renderDrawer(j);
  $("#drawer-backdrop").hidden = false;
  $("#drawer").hidden = false;
  $("#drawer-close").focus();
}

function closeDrawer() {
  $("#drawer").hidden = true;
  $("#drawer-backdrop").hidden = true;
  if (lastTriggerEl) lastTriggerEl.focus();
}

function renderDrawer(j) {
  const drawer = $("#drawer");
  drawer.dataset.jobId = String(j.id);
  $("#drawer-company").textContent = `${j.company || "Company"} · ${(j.ats || "").toUpperCase()}`;
  $("#drawer-title").textContent = j.title || "Untitled Role";

  const visa = visaBadge(j.sponsorship?.status);
  const pay = formatPay(j);
  const reqs = j.requirements?.findings || [];
  const reqLabels = {
    experience: "Experience", doctoral_degree: "PhD / Doctorate",
    work_authorization: "Work Authorization", enrollment: "Enrollment",
    graduation_window: "Graduation Window",
  };
  const starts = j.start_dates || [];
  const history = j.sponsor_history || [];
  const reposts = j.possible_repost_of || [];
  const excerpt = j.signals?.description_excerpt || "";

  const sections = [];
  sections.push(`
    <div class="drawer-section">
      <h3>Overview</h3>
      <div class="job-tags">
        <span class="tag">${esc(j.location || "Location unspecified")}</span>
        ${j.remote ? '<span class="tag remote">Remote</span>' : ""}
        <span class="tag ${visa.cls}">${esc(visa.text)}</span>
        ${j.opt?.mentioned ? '<span class="tag warn">OPT/CPT mentioned</span>' : ""}
        ${j.applied ? '<span class="tag good">✓ Applied</span>' : ""}
      </div>
      <p style="margin-top:10px;color:var(--muted);font-size:12px;">
        First seen: ${j.first_seen ? new Date(j.first_seen).toLocaleString() : "—"}
        ${j.posted_at ? ` · Posted: ${new Date(j.posted_at).toLocaleString()}` : ""}
        ${j.reactivation_count ? ` · Reactivated ${j.reactivation_count}×` : ""}
      </p>
    </div>`);

  sections.push(`
    <div class="drawer-section">
      <h3>Compensation Evidence</h3>
      <p>${pay ? `<strong>${esc(pay)}</strong>` : "No disclosed base salary found in available text."}</p>
      ${(j.salary?.evidence || []).map((e) => `<div class="evidence-quote" style="margin-top:6px">${esc(e)}</div>`).join("")}
    </div>`);

  sections.push(`
    <div class="drawer-section">
      <h3>Visa Sponsorship &amp; OPT</h3>
      <p><span class="tag ${visa.cls}">${esc(visa.text)}</span>${j.opt?.mentioned ? ' <span class="tag warn">OPT/CPT mentioned (verify eligibility)</span>' : ""}</p>
      ${(j.sponsorship?.evidence || []).map((e) => `<div class="evidence-quote" style="margin-top:6px">${esc(e)}</div>`).join("")}
      <p class="muted-note">Posting mentions are extracted automatically and do not establish personal immigration eligibility.</p>
    </div>`);

  if (j.entry_level?.evidence?.length || j.entry_level?.conflicting_experience?.length || starts.length) {
    sections.push(`
      <div class="drawer-section">
        <h3>Early-Career &amp; Start Dates</h3>
        ${(j.entry_level?.evidence || []).map((e) => `<div class="evidence-quote">${esc(e)}</div>`).join("")}
        ${(j.entry_level?.conflicting_experience || []).map((e) => `<div class="evidence-quote" style="border-left-color:var(--amber)">Conflict: ${esc(e)}</div>`).join("")}
        ${starts.length ? `<ul class="drawer-list">${starts.map((s) => `<li><strong>${esc(s.date)}</strong> (${esc(s.precision)}) — ${esc(s.evidence)}</li>`).join("")}</ul>` : ""}
      </div>`);
  }

  sections.push(`
    <div class="drawer-section">
      <h3>Requirements Review</h3>
      ${reqs.length
        ? `<ul class="drawer-list">${reqs.map((r) => `<li><span class="tag">${esc(reqLabels[r.type] || r.type)} · ${esc(r.qualification)}</span> ${esc(r.evidence)}</li>`).join("")}</ul>`
        : '<p class="muted-note">No specific experience/PhD/ITAR/enrollment flags found in available text.</p>'}
    </div>`);

  if (history.length) {
    sections.push(`
      <div class="drawer-section">
        <h3>Recorded Sponsor History</h3>
        <ul class="drawer-list">${history.map((h) => `<li>FY${esc(h.fiscal_year)}: <strong>${Number(h.filings_count).toLocaleString()}</strong> ${esc(h.record_type.replaceAll("_", " "))} (${esc(h.employer_name)})</li>`).join("")}</ul>
        <p class="muted-note">Historical filings are separate from current job sponsorship offers.</p>
      </div>`);
  }

  if (reposts.length) {
    sections.push(`
      <div class="drawer-section">
        <h3>Possible Repost Candidates</h3>
        <ul class="drawer-list">${reposts.map((r) => `<li>Previously seen ${ago(r.first_seen)} — <a href="${esc(safeUrl(r.url))}" target="_blank" rel="noopener noreferrer" style="text-decoration:underline">old listing</a></li>`).join("")}</ul>
      </div>`);
  }

  if (excerpt) {
    sections.push(`
      <div class="drawer-section">
        <h3>Description Excerpt</h3>
        <p style="white-space:pre-line;color:var(--muted);font-size:12px;">${esc(excerpt)}${excerpt.length >= 1200 ? "…" : ""}</p>
      </div>`);
  }

  $("#drawer-body").innerHTML = sections.join("");
  const href = esc(safeUrl(j.url));
  $("#drawer-foot").innerHTML = `
    <a class="apply-link" href="${href}" target="_blank" rel="noopener noreferrer">Apply on Company Site ↗</a>
    <button type="button" class="btn-outline" id="drawer-mark">${j.applied ? "Applied ✓" : "Mark applied"}</button>
    <button type="button" class="btn-outline" id="drawer-copy">Copy URL</button>`;
  $("#drawer-mark").onclick = (ev) => toggleApplied(j, ev.currentTarget);
  $("#drawer-copy").onclick = async () => {
    try {
      await navigator.clipboard.writeText(safeUrl(j.url));
      showToast("Direct job URL copied");
    } catch {
      showToast("Clipboard unavailable");
    }
  };
}

function resultCount() {
  const n = list.children.length;
  const total = currentTotal !== null ? currentTotal : n;
  const matchLabel = `${total.toLocaleString()} ${total === 1 ? "match" : "matches"}`;
  if ($("#header-filtered-count")) $("#header-filtered-count").textContent = matchLabel;
  if (total > n) {
    $("#result-count").textContent = `Showing ${n.toLocaleString()} of ${total.toLocaleString()} matching jobs`;
  } else {
    $("#result-count").textContent = `${total.toLocaleString()} matching ${total === 1 ? "job" : "jobs"}`;
  }
}

async function load(reset) {
  const request = ++loadRequest;
  const p = params();
  if (p.get("applied") !== "all" && !workspaceToken) {
    $("#workspace-status").textContent = "Mark a role applied or connect your sync token first.";
    form.elements.applied.value = "all";
    p.set("applied", "all");
  }
  p.set("limit", "50");
  syncFilters();
  if (!reset && lastCursor) {
    p.set("before_id", String(lastCursor.id));
    if (p.get("sort") === "newest_discovered" && lastCursor.first_seen) {
      p.set("before_seen", lastCursor.first_seen);
    }
  }
  list.setAttribute("aria-busy", "true");
  more.disabled = true;
  $("#error").hidden = true;
  if (reset) $("#result-count").textContent = "Finding opportunities…";
  try {
    const { data: jobs, total } = await getJsonWithMeta(`/jobs?${p}`);
    if (request !== loadRequest) return;
    if (!Array.isArray(jobs)) throw new Error("Invalid jobs response");
    if (total !== null) currentTotal = total;
    if (reset) {
      lastCursor = null;
      list.replaceChildren();
      updateCoverage(p.get("company"), request);
    }
    const ids = new Set([...list.children].map((li) => li.dataset.id));
    jobs.filter((j) => !ids.has(String(j.id))).forEach((j) => list.append(row(j)));
    if (jobs.length) {
      const tail = jobs[jobs.length - 1];
      lastCursor = { id: tail.id, first_seen: tail.first_seen };
    }
    more.hidden = currentTotal !== null ? list.children.length >= currentTotal : jobs.length < 50;
    $("#empty").hidden = list.children.length > 0;
    resultCount();
  } catch {
    if (request !== loadRequest) return;
    $("#error").textContent = "We couldn't load opportunities. Please check your connection and try refreshing.";
    $("#error").hidden = false;
    $("#result-count").textContent = "Search unavailable";
    if ($("#header-filtered-count")) $("#header-filtered-count").textContent = "— matches";
  } finally {
    if (request === loadRequest) {
      list.setAttribute("aria-busy", "false");
      more.disabled = false;
    }
  }
}

async function updateCoverage(company, request) {
  const notice = $("#coverage");
  notice.hidden = true;
  if (!company?.trim()) return;
  try {
    const data = await getJson(`/coverage?${new URLSearchParams({ company })}`);
    if (request !== loadRequest) return;
    notice.hidden = false;
    if (!data.covered) {
      notice.textContent = `Company not covered yet: ${company}. This does not mean it has no openings.`;
      return;
    }
    const count = data.companies.reduce((sum, c) => sum + Number(c.active_jobs || 0), 0);
    const pending = data.companies.some((c) => !c.last_crawled_at);
    const errors = data.companies.some((c) => c.last_status === "error");
    const partial = data.companies.some((c) => c.ats === "amazon" || c.ats === "workday");
    notice.textContent =
      `${count.toLocaleString()} active indexed jobs across matching companies. ` +
      (pending ? "Initial collection is pending. " : "") +
      (errors ? "Some sources have crawl errors. " : "") +
      (partial ? "Partial feeds (Amazon/Workday) show bounded recent windows. " : "") +
      "Your active filters may narrow results.";
  } catch {
    if (request === loadRequest) {
      notice.hidden = false;
      notice.textContent = "Company coverage could not be checked.";
    }
  }
}

function formatEvalHeadline(m) {
  if (!m) return "—";
  if (m.macro_f1 != null) return `${(m.macro_f1 * 100).toFixed(1)}%`;
  if (m.accuracy != null) return `${(m.accuracy * 100).toFixed(1)}%`;
  return "—";
}

async function loadStats() {
  const s = await getJson("/stats");
  statsCache = s;
  const usN = Number(s.active_us_jobs || 0);
  const intlN = Number(s.active_intl_jobs || 0);
  const unkN = Number(s.active_unknown_location_jobs || 0);
  const totN = Number(s.active_jobs || 0);
  $("#stat-jobs").textContent = usN.toLocaleString();
  $("#stat-companies").textContent = Number(s.companies || 0).toLocaleString();
  $("#stat-salary").textContent = s.salary_disclosed_pct != null ? `${s.salary_disclosed_pct}%` : "—";
  if ($("#stat-posted-24h")) $("#stat-posted-24h").textContent = Number(s.posted_last_24h_us ?? 0).toLocaleString();
  if ($("#stat-posted-7d")) $("#stat-posted-7d").textContent = Number(s.posted_last_7d_us ?? 0).toLocaleString();
  if ($("#stat-posted-30d")) $("#stat-posted-30d").textContent = Number(s.posted_last_30d_us ?? 0).toLocaleString();
  if ($("#counts-breakdown")) {
    $("#counts-breakdown").textContent =
      `Active index: ${usN.toLocaleString()} US · ${intlN.toLocaleString()} intl · ` +
      `${unkN.toLocaleString()} unlocated · ${totN.toLocaleString()} total`;
  }
  if (s.eval_metrics) {
    $("#stat-eval").textContent = formatEvalHeadline(s.eval_metrics);
  }
  const updated = s.last_updated_at ? `Last synced ${ago(s.last_updated_at)}` : "";
  const modeLabel = s.mode === "sqlite" ? "Standalone SQLite mode" : "Live Postgres + Redis pipeline";
  $("#last-updated-note").textContent = [updated, modeLabel].filter(Boolean).join(" · ");
  if (activeTab === "coverage") renderCoverageTab();
}

async function loadEvals() {
  try {
    evalsCache = await getJson("/evals");
    if (evalsCache?.metrics) {
      $("#stat-eval").textContent = formatEvalHeadline(evalsCache.metrics);
    }
    if (activeTab === "evals") renderEvalsTab();
  } catch {
    /* optional eval file */
  }
}

function renderBarChart(container, rows, labelKey, valueKey, suffix = "", green = false) {
  const max = Math.max(1, ...rows.map((r) => Number(r[valueKey] || 0)));
  container.replaceChildren(
    ...rows.map((r) => {
      const div = document.createElement("div");
      div.className = "bar-row";
      const val = Number(r[valueKey] || 0);
      const pct = Math.max(2, Math.round((val / max) * 100));
      div.innerHTML = `
        <span class="bar-label" title="${esc(r[labelKey])}">${esc(r[labelKey])}</span>
        <div class="bar-track"><div class="bar-fill${green ? " green" : ""}" style="width:${pct}%"></div></div>
        <span class="bar-value">${esc(val.toLocaleString())}${esc(suffix)}</span>`;
      return div;
    }),
  );
}

async function renderCoverageTab() {
  if (!statsCache) await loadStats();
  const s = statsCache || {};
  const usN = Number(s.active_us_jobs || 0);
  const intlN = Number(s.active_intl_jobs || 0);
  const unkN = Number(s.active_unknown_location_jobs || 0);
  const totN = Number(s.active_jobs || 0);
  const kpis = [
    ["Active US jobs", usN.toLocaleString()],
    ["Active international", intlN.toLocaleString()],
    ["Unlocated active", unkN.toLocaleString()],
    ["Total active (sum)", totN.toLocaleString()],
    ["US posted (24h / 7d / 30d)", `${Number(s.posted_last_24h_us || 0).toLocaleString()} / ${Number(s.posted_last_7d_us || 0).toLocaleString()} / ${Number(s.posted_last_30d_us || 0).toLocaleString()}`],
    ["Stale (>90d) / No date (US)", `${Number(s.stale_over_90d_us || 0).toLocaleString()} / ${Number(s.posted_null_us || 0).toLocaleString()}`],
    ["Salary disclosed (US)", `${Number(s.salary_disclosed_count || 0).toLocaleString()} (${s.salary_disclosed_pct ?? 0}%)`],
    ["Crawl errors", Number(s.error_companies || 0).toLocaleString()],
  ];
  $("#coverage-kpis").innerHTML = kpis
    .map(([label, val]) => `<div class="metric"><strong>${esc(val)}</strong><span>${esc(label)}</span></div>`)
    .join("");

  renderBarChart($("#ats-chart"), s.ats_breakdown || [], "ats", "us_jobs", " jobs");
  try {
    const stateRows = statesCache || (await getJson("/states?hours=168&us=true&date_field=posted"));
    statesCache = stateRows;
    renderBarChart($("#states-chart"), stateRows.slice(0, 12), "state", "n", "", true);
  } catch {
    $("#states-chart").innerHTML = '<p class="muted-note">State counts unavailable.</p>';
  }
  const obs = s.median_observation_gap_minutes != null ? `${s.median_observation_gap_minutes} min` : "collecting";
  const age = s.median_posting_age_at_detection_minutes != null ? `${Math.round(s.median_posting_age_at_detection_minutes)} min` : "collecting";
  $("#latency-note").textContent =
    `Median observation gap (24h, n=${s.observation_gap_samples || 0}): ${obs} · Median posting age at detection: ${age}. ${s.detection_metric_note || ""}`;
}

async function renderEvalsTab() {
  if (!evalsCache) await loadEvals();
  if (!evalsCache) {
    $("#evals-kpis").innerHTML = '<p class="muted-note">Eval results not generated yet.</p>';
    return;
  }
  const m = evalsCache.metrics;
  const pct = (v) => (v == null ? "—" : `${(v * 100).toFixed(1)}%`);
  const kpis = [
    ["Macro Precision", pct(m.macro_precision)],
    ["Macro Recall", pct(m.macro_recall)],
    ["Macro F1", pct(m.macro_f1)],
    ["Hard / Total cases", `${m.hard_cases ?? 0} / ${evalsCache.total_cases}`],
    ["Passed / Failed", `${m.passed} / ${m.failed ?? (evalsCache.total_cases - m.passed)}`],
    ["Latency (p50 / p95)", `${m.latency_p50_ms} / ${m.latency_p95_ms} ms`],
  ];
  $("#evals-kpis").innerHTML = kpis
    .map(([label, val]) => `<div class="metric"><strong>${esc(val)}</strong><span>${esc(label)}</span></div>`)
    .join("");

  if ($("#evals-metrics-tbody")) {
    $("#evals-metrics-tbody").innerHTML = evalsCache.by_category
      .map(
        (c) => `<tr>
          <td><strong>${esc(c.category)}</strong></td>
          <td>${esc(c.total)}</td>
          <td>${esc(c.tp ?? 0)}</td>
          <td>${esc(c.fp ?? 0)}</td>
          <td>${esc(c.tn ?? 0)}</td>
          <td>${esc(c.fn ?? 0)}</td>
          <td>${esc(pct(c.precision))}</td>
          <td>${esc(pct(c.recall))}</td>
          <td><strong>${esc(pct(c.f1))}</strong></td>
        </tr>`,
      )
      .join("");
  }

  const catChartRows = evalsCache.by_category.map((c) => ({
    label: c.category,
    pct: Math.round((c.f1 ?? c.accuracy ?? 0) * 100),
  }));
  renderBarChart($("#evals-chart"), catChartRows, "label", "pct", "%", true);

  const sel = $("#evals-filter");
  if (sel.options.length <= 1) {
    evalsCache.by_category.forEach((c) => sel.add(new Option(c.category, c.category)));
  }
  const renderRows = () => {
    const filter = sel.value;
    const cases = evalsCache.cases.filter((c) => !filter || c.category === filter);
    $("#evals-tbody").innerHTML = cases
      .map(
        (c) => `<tr>
          <td><code>${esc(c.id)}</code></td>
          <td>${esc(c.category)}</td>
          <td><span class="tag ${c.tier === "hard" ? "warn" : ""}">${esc(c.tier || "core")}</span></td>
          <td>${esc(c.label)}</td>
          <td><span class="tag ${c.passed ? "good" : "bad"}">${c.passed ? "PASS" : "FAIL"}</span></td>
          <td>${esc(c.latency_ms)} ms</td>
        </tr>`,
      )
      .join("");
  };
  sel.onchange = renderRows;
  renderRows();
}

function switchTab(tab, updateUrl = true) {
  activeTab = tab;
  $$(".nav-tab").forEach((btn) => {
    const on = btn.dataset.tab === tab;
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-selected", String(on));
  });
  ["jobs", "coverage", "evals"].forEach((name) => {
    $(`#tab-${name}`).hidden = name !== tab;
  });
  if (tab === "coverage") renderCoverageTab();
  if (tab === "evals") renderEvalsTab();
  if (updateUrl) syncUrl();
}

async function companies() {
  const rows = await getJson(`/companies?${new URLSearchParams({ q: form.elements.company.value })}`);
  $("#companies").replaceChildren(...rows.map((c) => new Option(c.name, c.name)));
}

async function categories() {
  const rows = await getJson("/categories");
  categoryLabels = Object.fromEntries(rows.map((c) => [c.id, c.label]));
  rows.forEach((c) => form.elements.category.add(new Option(c.label, c.id)));
}

async function loadStates() {
  const hours = Math.max(168, Number(form.elements.hours.value || "168"));
  const dateField = form.elements.date_field.value || "posted";
  const rows = await getJson(`/states?hours=${hours}&us=true&date_field=${encodeURIComponent(dateField)}`);
  if (hours === 168 && dateField === "posted") {
    statesCache = [...rows].sort((a, b) => Number(b.n) - Number(a.n) || a.state.localeCompare(b.state));
  }
  const sel = form.elements.state;
  const current = sel.value;
  sel.length = 1;
  [...rows]
    .sort((a, b) => a.state.localeCompare(b.state))
    .forEach((r) => sel.add(new Option(`${r.state} (${r.n})`, r.state)));
  if (current) sel.value = current;
}

function startPolling(label) {
  if (pollingTimer) return;
  $("#dot").className = "dot on";
  $("#livetxt").textContent = label;
  pollingTimer = setInterval(() => {
    if (document.visibilityState === "visible" && activeTab === "jobs") load(true);
    loadStats().catch(() => {});
  }, 60000);
}

function live() {
  const forcePoll =
    statsCache?.mode === "sqlite" ||
    [".trycloudflare.com", ".ngrok-free.app", ".ngrok-free.dev", ".vercel.app", ".onrender.com"].some((s) =>
      location.hostname.endsWith(s),
    );
  if (forcePoll) {
    startPolling("Auto-refresh 60s");
    return;
  }
  const es = new EventSource("/jobs/stream");
  es.onopen = () => {
    sseFailures = 0;
    $("#dot").className = "dot on";
    $("#livetxt").textContent = "Live";
  };
  es.onerror = () => {
    sseFailures += 1;
    $("#dot").className = "dot";
    $("#livetxt").textContent = "Reconnecting";
    if (sseFailures >= 3) {
      es.close();
      startPolling("Auto-refresh 60s");
    }
  };
  es.onmessage = (e) => {
    try {
      const j = JSON.parse(e.data);
      const p = params();
      if (p.get("sort") !== "newest_discovered") return;
      if (!j.is_us) return;
      if (p.get("category") && !(j.categories || []).includes(p.get("category"))) return;
      if (p.get("remote") && !j.remote) return;
      if (p.get("state") && !(j.states || []).includes(p.get("state"))) return;
      if (p.get("level") || p.get("applied") !== "all" || p.get("min_comp")) return;
      if (!list.querySelector(`li[data-id="${CSS.escape(String(j.id))}"]`)) {
        $("#empty").hidden = true;
        list.prepend(row(j, true));
        resultCount();
      }
    } catch {
      /* ignore malformed SSE payload */
    }
  };
}

// Event Wiring
$$(".nav-tab").forEach((btn) => {
  btn.onclick = () => switchTab(btn.dataset.tab);
});
$("#drawer-close").onclick = closeDrawer;
$("#drawer-backdrop").onclick = closeDrawer;
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#drawer").hidden) closeDrawer();
  if (e.key === "/" && activeTab === "jobs" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) {
    e.preventDefault();
    $("#q").focus();
  }
});

let companyTimer;
form.elements.company.addEventListener("input", () => {
  clearTimeout(companyTimer);
  companyTimer = setTimeout(() => companies().catch(() => {}), 200);
});
let loadTimer;
form.addEventListener("input", () => {
  clearTimeout(loadTimer);
  loadTimer = setTimeout(() => load(true), 220);
});
form.addEventListener("submit", (e) => e.preventDefault());
more.onclick = () => load(false);

function resetFilters() {
  form.reset();
  form.elements.date_field.value = "posted";
  form.elements.hours.value = "168";
  form.elements.sort.value = "newest_posted";
  load(true);
}
$("#clear").onclick = resetFilters;
$("#empty-reset").onclick = resetFilters;

$$("[data-category]").forEach((button) => {
  button.onclick = () => {
    form.elements.category.value = button.dataset.category;
    load(true);
  };
});

$("#fresh-preset").onclick = () => {
  form.elements.date_field.value = "posted";
  form.elements.hours.value = "720";
  form.elements.sort.value = "newest_posted";
  loadStates().catch(() => {});
  load(true);
};
form.elements.date_field.addEventListener("change", () => loadStates().catch(() => {}));
form.elements.hours.addEventListener("change", () => loadStates().catch(() => {}));

$("#copy-search-url").onclick = async () => {
  syncUrl();
  try {
    await navigator.clipboard.writeText(location.href);
    showToast("Shareable search URL copied");
  } catch {
    showToast("Clipboard unavailable");
  }
};
$("#export-csv").onclick = () => {
  window.location.href = `/jobs/export?${params()}`;
};
$("#apps-export").onclick = async () => {
  if (!workspaceToken) {
    showToast("Connect or create a workspace first");
    return;
  }
  try {
    const resp = await fetch("/applications/export", { headers: authHeaders() });
    if (!resp.ok) throw new Error(`Export failed: ${resp.status}`);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "jobradar-applications.csv";
    a.click();
    URL.revokeObjectURL(url);
    showToast("Applications CSV exported");
  } catch (err) {
    showToast(err.message);
  }
};

$("#refresh-btn").onclick = async () => {
  const btn = $("#refresh-btn");
  btn.disabled = true;
  try {
    const resp = await fetch("/refresh", { method: "POST" });
    const data = await resp.json();
    showToast(data.message || "Refresh requested");
    if (data.status === "started") {
      setTimeout(() => {
        loadStats().catch(() => {});
        load(true);
      }, 4000);
    }
  } catch {
    showToast("Could not trigger refresh");
  } finally {
    btn.disabled = false;
  }
};

let covTimer;
$("#coverage-lookup").addEventListener("input", (e) => {
  clearTimeout(covTimer);
  const query = e.target.value.trim();
  covTimer = setTimeout(async () => {
    const wrap = $("#coverage-table-wrap");
    if (!query) {
      wrap.innerHTML = '<p class="muted-note">Search any company above to verify indexing status, ATS source, and active job count.</p>';
      return;
    }
    try {
      const data = await getJson(`/coverage?${new URLSearchParams({ company: query })}`);
      if (!data.covered) {
        wrap.innerHTML = `<p class="muted-note">No indexed company matches "<strong>${esc(query)}</strong>". Use <code>python -m app.discovery add</code> to add supported boards.</p>`;
        return;
      }
      wrap.innerHTML = `
        <table class="data-table">
          <thead><tr><th>Company</th><th>ATS</th><th>Active Jobs</th><th>Status</th><th>Last Crawled</th></tr></thead>
          <tbody>${data.companies.map((c) => `<tr>
            <td><strong>${esc(c.name)}</strong></td>
            <td><span class="ats-badge">${esc(c.ats)}</span></td>
            <td>${Number(c.active_jobs || 0).toLocaleString()}</td>
            <td><span class="tag ${c.last_status === "ok" ? "good" : c.last_status === "error" ? "bad" : ""}">${esc(c.last_status || "pending")}</span></td>
            <td>${c.last_crawled_at ? esc(ago(c.last_crawled_at)) : "—"}</td>
          </tr>`).join("")}</tbody>
        </table>`;
    } catch {
      wrap.innerHTML = '<p class="error-notice">Coverage lookup failed.</p>';
    }
  }, 220);
});

$("#workspace-connect").onclick = async () => {
  const candidate = $("#workspace-token").value.trim();
  try {
    const response = await fetch("/applications?limit=1", { headers: { Authorization: `Bearer ${candidate}` } });
    if (!response.ok) throw new Error("Invalid workspace token");
    workspaceToken = candidate;
    localStorage.setItem("jobradar.workspace", candidate);
    $("#workspace-token").value = "";
    $("#workspace-status").textContent = "Private workspace connected.";
    showToast("Private workspace connected");
    load(true);
  } catch (error) {
    $("#workspace-status").textContent = error.message;
  }
};
$("#workspace-copy").onclick = async () => {
  try {
    await ensureWorkspace();
    await navigator.clipboard.writeText(workspaceToken);
    $("#workspace-status").textContent = "Sync token copied. Keep it private.";
    showToast("Workspace sync token copied");
  } catch {
    $("#workspace-status").textContent = "Clipboard unavailable. Use this browser's workspace.";
  }
};

const mobile = matchMedia("(max-width: 820px)");
function layoutFilters() {
  $("#filter-panel").open = !mobile.matches;
}
layoutFilters();
mobile.addEventListener("change", layoutFilters);

setInterval(() => {
  $$(".age").forEach((el) => {
    const t = el.dataset.t;
    const prefix = el.dataset.prefix || "Found";
    if (t) el.textContent = `${prefix} ${ago(t)}`;
  });
}, 30000);

async function start() {
  await Promise.allSettled([categories(), loadStates(), companies(), loadStats(), loadEvals()]);
  restoreFromUrl();
  await load(true);
  live();
}
start();
