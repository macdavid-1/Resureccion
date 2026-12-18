/* Resurrección — mobile-first research instrument.
   Vanilla JS, no build step. Efficient: SSE-driven partial renders,
   bounded lists, no full-view re-renders per event. */
(() => {
  "use strict";

  const TOKEN_KEY = "resurreccion_token";
  // Who is signed in. "owner" sees the full instrument (browser, KDSpy Pro,
  // User 1 monitoring); "user" is User 1 and sees only their own research.
  const me = { username: "", role: "owner", user_id: 1 };
  const state = {
    sessions: [], current: null, counts: null,
    traceAfter: 0, view: "research",
    mode: "prompt", images: [],
    liveSessionId: null, recording: false,
    reportOpen: null,
    ws: { trace: new Map(), cands: [], opps: [], errors: [], thoughts: new Map(), open: new Set() },
    liveTimer: null, recTimer: null, elapsedTimer: null,
    elapsedAnchor: null, elapsedLive: false,
    lastRefresh: 0,
    // The open report conversation: its messages, its mini sessions, and the
    // poll that follows a running mini session back into the thread.
    chat: null,
  };

  // ---------- helpers ----------
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));
  const esc = (s) => String(s ?? "").replace(/[&<>\"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const THROTTLE_MS = 4000;

  function authHeaders() {
    const token = localStorage.getItem(TOKEN_KEY);
    return token ? { "X-Auth-Token": token } : {};
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, { ...opts, headers: { "Content-Type": "application/json", ...authHeaders(), ...(opts.headers || {}) } });
    // A 401 on the login call itself IS the answer ("Invalid credentials",
    // "Too many failed attempts", or a server-misconfiguration message);
    // routing it through the generic path hid why sign-in actually failed.
    if (res.status === 401 && !opts.isLogin) { showLogin(); throw new Error("Sign in required"); }
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail ?? detail; } catch {}
      throw new Error(detail);
    }
    return res.json();
  }

  let toastTimer = null;
  function toast(msg) {
    const t = $("#toast");
    t.textContent = msg; t.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.remove("show"), 2600);
  }

  function confirmModal(title, body, confirmLabel) {
    return new Promise((resolve) => {
      const root = $("#modal-root");
      root.innerHTML = `
        <div class="modal-veil">
          <div class="modal">
            <h3>${esc(title)}</h3><p>${esc(body)}</p>
            <div class="row">
              <button class="btn ghost" data-a="no">Cancel</button>
              <button class="btn danger" data-a="yes">${esc(confirmLabel || "Confirm")}</button>
            </div>
          </div>
        </div>`;
      root.querySelectorAll("button").forEach((b) =>
        b.addEventListener("click", () => { root.innerHTML = ""; resolve(b.dataset.a === "yes"); }));
    });
  }

  function fmtElapsed(s) {
    s = Math.max(0, Math.floor(s || 0));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
  }
  function fmtClock(iso) {
    try { return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }); }
    catch { return ""; }
  }
  const fmtChars = (n) => `${n >= 1000 ? (n / 1000).toFixed(1) : n}${n >= 1000 ? "k" : ""} chars`;
  const PHASE_LABEL = {
    initializing: "Initializing", discovery: "Discovery", exploration: "Exploration",
    verification: "Verification", synthesis: "Synthesis", reporting: "Reporting", done: "Complete",
  };

  // ---------- views / router ----------
  function showLogin() {
    $("#login-view").classList.add("active");
    $("#login-view").classList.remove("hidden");
    $("#app-view").style.display = "none";
    stopAllStreams();
  }

  function applyRole() {
    // One attribute drives every owner-only surface (see styles.css). The
    // backend enforces the same split; this only keeps the UI honest.
    document.body.dataset.role = me.role === "owner" ? "owner" : "user";
  }

  async function loadMe() {
    try {
      const data = await api("/api/auth/me");
      me.username = data.username || "";
      me.role = data.role === "user" ? "user" : "owner";
      me.user_id = Number(data.user_id) || 1;
    } catch { me.role = "owner"; }
    applyRole();
  }

  function showApp() {
    $("#login-view").classList.add("hidden");
    $("#login-view").classList.remove("active");
    $("#app-view").style.display = "flex";
    setView("research");
    refreshSessions();
    refreshSettings();
  }

  // The analyst chat lives in its own tab (Chats). It is not an overlay: the
  // normal top bar and tab bar stay visible around it.
  function closeChatScreen() {
    try { closeReplyMenu(); replySpeechStop(); } catch (e) { /* early boot */ }
    const el = $("#chat-screen");
    if (el) el.remove();
    const host = $("#chats-body");
    if (host) host.innerHTML = "";
  }

  // Switch the visible view and the active tab button (no data loading).
  function activateView(name) {
    state.view = name;
    $$(".view").forEach((v) => v.classList.remove("active"));
    $(name === "research" ? "#v-research" : `#v-${name}`).classList.add("active");
    $$("#tabbar button").forEach((b) => b.classList.toggle("active", b.dataset.view === name));
  }

  function setView(name) {
    // Leaving the Chats tab closes its open conversation and stops its polls.
    if (state.view === "chats" && name !== "chats") {
      chatVoiceTeardown();
      stopChatPolling();
      closeChatScreen();
      state.chat = null;
    }
    activateView(name);
    $("#tb-context").textContent =
      name === "research" && state.current ? state.current.name :
      name === "live" && state.liveSessionId ? liveSessionName() : "";
    if (name === "chats") {
      if (!$("#chat-screen")) openChatScreen({});
      else startChatPolling();
      return;
    }
    if (name === "sessions") renderSessionsView();
    if (name === "live") renderLiveView();
    if (name === "reports") renderReportsView();
    if (name === "settings") refreshSettings();
  }

  function liveSessionName() {
    const s = state.sessions.find((x) => x.id === state.liveSessionId);
    return s ? s.name : "";
  }

  // ---------- sessions ----------
  async function refreshSessions() {
    try {
      const data = await api("/api/sessions");
      state.sessions = data.sessions;
      if (state.view === "sessions") renderSessionsView();
      if (state.view === "live" && !state.liveSessionId) renderLiveView();
      if (state.current) {
        const s = state.sessions.find((x) => x.id === state.current.id);
        if (s) { state.current = { ...state.current, ...s }; updateWsHead(state.current); }
      }
    } catch {}
  }

  function statusChip(s) {
    const live = ["running", "queued", "verifying"].includes(s);
    return `<span class="chip ${esc(s)}${live ? " pulse" : ""}"><span class="dot"></span>${esc(s)}</span>`;
  }

  function renderSessionsView() {
    const el = $("#sess-list");
    if (!state.sessions.length) {
      el.innerHTML = `<div class="empty"><div class="mark">◈</div><p>No sessions yet.<br>Start your first research from the Research tab.</p></div>`;
      return;
    }
    el.innerHTML = state.sessions.map((s) => {
      const c = s.counts || {};
      return `
      <div class="sess-row" data-id="${esc(s.id)}">
        <div class="sess-main">
          <div class="sess-name">${esc(s.name)}</div>
          <div class="sess-meta">
            <span>${esc(PHASE_LABEL[s.phase] || s.phase)}</span>
            <span>${fmtElapsed(s.elapsed_seconds)}</span>
            <span>${esc((s.marketplaces || []).join(", ") || "auto")}</span>
          </div>
        </div>
        <div class="sess-side">
          ${statusChip(s.status)}
          <span class="sess-count">${c.verified ?? 0}✓ · ${c.discovered ?? 0}◇</span>
        </div>
      </div>`;
    }).join("");
    el.querySelectorAll(".sess-row").forEach((row) =>
      row.addEventListener("click", () => openSession(row.dataset.id, "research")));
  }

  async function openSession(id, targetView) {
    state.liveSessionId = id;
    state.ws = { trace: new Map(), cands: [], opps: [], errors: [], thoughts: new Map(), open: new Set() };
    state.traceAfter = 0;
    state.lastRefresh = 0;
    $("#ws-trace").innerHTML = "";
    $("#ws-thoughts").innerHTML = "";
    $("#ws-thoughts-empty").hidden = false;
    $("#th-count").textContent = "";
    $("#ws-now").hidden = true;
    $("#owner-msg-input").value = "";
    $("#owner-msg-hint").hidden = true;
    $("#start-pane").classList.add("hidden");
    $("#ws-pane").classList.remove("hidden");
    $("#research-empty").classList.add("hidden");
    setView(targetView || "research");
    const { session } = await api(`/api/sessions/${id}`);
    state.current = session;
    updateWsHead(session);
    renderCounts(session.counts || { discovered: 0, rejected: 0, verifying: 0, verified: 0, opportunities: 0, total: 0 });
    // Terminal sessions have nothing new to stream; skip the connection.
    if (!["completed", "failed", "cancelled"].includes(session.status)) connectStream(id);
    else state.lastRefresh = Date.now();
    // History first: SSE only carries entries produced WHILE connected, so
    // the feed (and the reasoning strip) are seeded from the durable trace.
    void loadTrace(id);
    // Same for the chain of thought: terminal sessions never open the SSE
    // stream, so the summaries must come from the store either way.
    void loadThoughts(id);
    // The intelligence layer: evidence audit, scores, critic, history,
    // watchlist. Durable state, so it renders for finished runs too.
    void loadIntelligence(id);
    // Amazon Ads Manager results (hidden for the other three modes).
    void loadAds(id);
    // Research that is actually moving shows its browser frames immediately.
    setLiveView(["running", "queued", "paused", "interrupted"].includes(session.status));
    try {
      const [cands, opps] = await Promise.all([
        api(`/api/sessions/${id}/candidates`),
        api(`/api/sessions/${id}/opportunities`),
      ]);
      renderCandidates(cands.candidates);
      renderOpportunities(opps.opportunities);
    } catch (e) { toast(e.message); }
  }

  // ---------- intelligence panel: evidence, scores, critic, history ----------
  // Everything here is durable state written by the intelligence layer, so a
  // finished run shows the same record a live one does.
  async function loadIntelligence(id) {
    const el = $("#ws-intel");
    if (!el) return;
    try {
      const data = await api(`/api/sessions/${id}/intelligence`);
      renderIntelligence(data);
    } catch (e) {
      el.innerHTML = `<p class="muted" style="font-size:0.82rem">${esc(e.message)}</p>`;
    }
  }

  function intelBasis(basis) {
    const b = String(basis || "inferred");
    const label = b === "measured" ? "measured" : b === "estimate" ? "estimate" : "inferred";
    return `<span class="chip" title="${esc(b === "measured" ? "derived from a page capture" : b === "estimate" ? "a third-party estimate, not an observation" : "a judgement with no measurement behind it")}">${esc(label)}</span>`;
  }

  function renderIntelligence(d) {
    const el = $("#ws-intel");
    if (!el) return;
    const c = d.confidence || {};
    const parts = [];

    parts.push(`<div class="set-d" style="font-size:0.8rem">`
      + `${c.evidence_audits_passed || 0}/${c.evidence_audits || 0} evidence audit(s) passed`
      + ` · avg score ${c.average_composite == null ? "—" : Number(c.average_composite).toFixed(2)}`
      + ` · ${c.average_measured_share == null ? "—" : Math.round(c.average_measured_share * 100) + "%"} measured`
      + ` · ${c.critic_challenges || 0} critic challenge(s)`
      + ` · ${c.dated_movements || 0} dated movement(s)`
      + ` · ${c.watchlist_reviews || 0} watchlist review(s)</div>`);

    const scores = d.scores || [];
    if (scores.length) {
      parts.push(`<h3 style="margin:12px 0 6px;font-size:0.9rem">Opportunity comparison</h3>`);
      for (const s of scores.slice(0, 8)) {
        const dims = Object.values(s.dimensions || {})
          .filter((x) => x && x.score != null)
          .map((x) => `${esc(x.label || x.name)} ${Number(x.score).toFixed(2)} ${intelBasis(x.basis)}`)
          .join(" · ");
        parts.push(`<div class="set-d" style="margin-bottom:6px">`
          + `<strong>${esc(s.niche || s.candidate_id)}</strong> — ${esc(s.verdict || "unscored")}`
          + ` (${s.composite == null ? "—" : Number(s.composite).toFixed(2)}, ${Math.round((s.measured_share || 0) * 100)}% measured)`
          + `<div class="muted" style="font-size:0.76rem">${dims || "not yet measured"}</div></div>`);
      }
    }

    const critic = d.critic || null;
    if (critic) {
      parts.push(`<h3 style="margin:12px 0 6px;font-size:0.9rem">Independent critic <span class="muted mono" style="font-size:0.72rem">${esc(critic.model || "")}</span></h3>`);
      if (critic.summary) parts.push(`<div class="set-d" style="font-size:0.82rem">${esc(critic.summary)}</div>`);
      const rows = [];
      for (const ch of (critic.challenges || []).slice(0, 5)) rows.push(`challenge: ${esc(ch)}`);
      for (const w of (critic.weaknesses || []).slice(0, 5)) rows.push(`weakness: ${esc(w)}`);
      for (const v of (critic.verdicts || []).slice(0, 6)) rows.push(`${esc(v.niche)} — ${esc(v.verdict)}${v.fatal ? " (sent back)" : ""}: ${esc(v.reason || "")}`);
      for (const a of (critic.assignments || []).slice(0, 6)) rows.push(`assigned: ${esc(a.action)} — ${esc(a.why || "")}`);
      if (rows.length) parts.push(`<ul class="muted" style="font-size:0.78rem;margin:4px 0 0 16px">${rows.map((r) => `<li>${r}</li>`).join("")}</ul>`);
    }

    const audits = d.evidence_audit || [];
    if (audits.length) {
      parts.push(`<h3 style="margin:12px 0 6px;font-size:0.9rem">Evidence integrity</h3>`);
      for (const a of audits.slice(0, 6)) {
        parts.push(`<div class="set-d" style="font-size:0.78rem">${a.outcome === "pass" ? "✔" : "✘"} ${esc(a.reason || a.outcome)}</div>`);
      }
    }

    const moves = d.movements || [];
    if (moves.length) {
      parts.push(`<h3 style="margin:12px 0 6px;font-size:0.9rem">Market movement over time</h3>`);
      for (const m of moves.slice(0, 8)) {
        parts.push(`<div class="set-d" style="font-size:0.78rem">${esc(m.niche || m.subject)} · ${esc(String(m.metric || "").replace(/_/g, " "))}: `
          + `${m.previous} → ${m.latest} ${m.pct == null ? "" : `(${m.pct > 0 ? "+" : ""}${m.pct}%, ${m.direction})`} `
          + `<span class="muted">${esc(m.previous_on || "")} → ${esc(m.latest_on || "")}${m.source === "estimate" ? " · estimate" : ""}</span></div>`);
      }
    }

    const act = (d.watchlist && d.watchlist.activity) || [];
    if (act.length) {
      parts.push(`<h3 style="margin:12px 0 6px;font-size:0.9rem">Watchlist activity</h3>`);
      for (const w of act.slice(0, 8)) {
        parts.push(`<div class="set-d" style="font-size:0.78rem">${esc(w.niche)} — ${esc(w.verdict)} ${(w.signals || []).map((s) => esc(s)).join("; ")}</div>`);
      }
    }

    const inv = d.investigation || {};
    if ((inv.directives || []).length) {
      parts.push(`<h3 style="margin:12px 0 6px;font-size:0.9rem">Where more research goes</h3>`);
      parts.push(`<ul class="muted" style="font-size:0.78rem;margin:4px 0 0 16px">${inv.directives.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`);
    }

    if (parts.length === 1) {
      parts.push(`<p class="muted" style="font-size:0.82rem">Nothing measured yet — the audit, scores and critic appear once verification runs.</p>`);
    }
    el.innerHTML = parts.join("");
  }

  // ---------- Amazon Ads Manager panel ----------
  // Everything is durable state (the ads ledger is a database table), so a
  // finished run renders exactly like a live one. Copy-all uses the
  // clipboard and falls back to a selectable textarea.
  async function loadAds(id) {
    const el = $("#ws-ads");
    const panel = $("#ads-panel");
    if (!el || !panel) return;
    panel.classList.add("hidden");
    try {
      const d = await api(`/api/sessions/${id}/ads`);
      // /ads always reports mode "ads"; the session's own mode decides
      // whether this panel belongs to the open run.
      const isAds = ((d.session || {}).mode === "ads") || (d.qualified || []).length > 0;
      panel.classList.toggle("hidden", !isAds);
      renderAds(d);
    } catch (e) {
      panel.classList.add("hidden");
      el.innerHTML = `<p class="muted" style="font-size:0.82rem">${esc(e.message)}</p>`;
    }
  }

  async function copyText(text, label) {
    const value = String(text || "");
    if (!value) { toast("Nothing to copy yet"); return; }
    try {
      await navigator.clipboard.writeText(value);
      toast(`${label} copied`);
      return;
    } catch {}
    // Clipboard API can be blocked (insecure context); show the text instead
    // of silently failing.
    const ta = document.createElement("textarea");
    ta.value = value;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch {}
    ta.remove();
    toast(ok ? `${label} copied` : "Copy blocked — select the text and copy it");
  }

  function adsCopyBlock(title, text, id) {
    const safe = esc(text || "");
    return `<div style="margin:8px 0">`
      + `<div class="row" style="justify-content:space-between;align-items:center;gap:8px">`
      + `<strong style="font-size:0.86rem">${esc(title)}</strong>`
      + `<button class="btn small ghost" data-copy="${esc(id)}">Copy all</button></div>`
      + `<pre class="mono" style="white-space:pre-wrap;font-size:0.76rem;max-height:160px;overflow:auto;margin:4px 0 0">${safe || "—"}</pre>`
      + `</div>`;
  }

  function renderAds(d) {
    const el = $("#ws-ads");
    if (!el) return;
    const q = d.qualification || {};
    const profile = d.profile || null;
    const parts = [];
    parts.push(`<div class="set-d" style="font-size:0.8rem">`
      + `ASIN <strong>${esc(d.asin || "—")}</strong> · `
      + `<strong>${q.qualified || 0}</strong> verified of ${q.minimum || 0} requested`
      + (q.shortfall ? ` · <span style="color:var(--warn,#e0a030)">shortfall ${q.shortfall}</span>` : " · target met")
      + ` · ${q.rejected || 0} rejected · ${(d.targets || []).length} targeting row(s)`
      + (q.exhausted ? ` · discovery exhausted` : "") + `</div>`);

    if (profile && (profile.title || profile.description)) {
      parts.push(`<h3 style="margin:12px 0 6px;font-size:0.9rem">Book profile</h3>`);
      parts.push(`<div class="set-d" style="font-size:0.8rem"><strong>${esc(profile.title || "—")}</strong>`
        + (profile.author ? ` · ${esc(profile.author)}` : "")
        + (profile.price ? ` · ${esc(profile.price)}` : "")
        + `</div>`);
      if ((profile.categories || []).length) {
        parts.push(`<div class="muted" style="font-size:0.76rem">categories: ${(profile.categories || []).map((c) => typeof c === "string" ? esc(c) : esc(c.name || JSON.stringify(c))).join(" › ")}</div>`);
      }
      if (profile.positioning) parts.push(`<div class="muted" style="font-size:0.76rem">positioning: ${esc(profile.positioning)}</div>`);
    }

    const qualified = d.qualified || [];
    if (qualified.length) {
      parts.push(`<h3 style="margin:12px 0 6px;font-size:0.9rem">Verified keywords by opportunity</h3>`);
      for (const [cls, rows] of Object.entries(d.by_classification || {})) {
        if (!rows || !rows.length) continue;
        parts.push(`<div class="set-d" style="font-size:0.8rem;margin-top:6px"><strong>${esc(cls)}</strong> (${rows.length})</div>`);
        parts.push(`<ul class="muted" style="font-size:0.78rem;margin:2px 0 0 16px">`
          + rows.slice(0, 40).map((k) => `<li><strong>${esc(k.keyword)}</strong> — score ${Number(k.score).toFixed(2)}`
            + ` · match: ${(k.match_types || []).join("/") || "—"}`
            + ((k.observations && k.observations.result_count != null) ? ` · ${Number(k.observations.result_count).toLocaleString()} printed results` : "")
            + ((k.evidence_ids || []).length ? ` · ${k.evidence_ids.length} evidence id(s)` : "")
            + `</li>`).join("") + `</ul>`);
      }
    } else {
      parts.push(`<p class="muted" style="font-size:0.82rem">No keyword has passed independent verification yet.</p>`);
    }

    const copy = d.copy || {};
    if ((qualified || []).length) {
      parts.push(`<h3 style="margin:12px 0 6px;font-size:0.9rem">Copy-ready lists</h3>`);
      parts.push(adsCopyBlock("Combined keyword list", copy.combined, "combined"));
      parts.push(adsCopyBlock("Exact match", copy.exact, "exact"));
      parts.push(adsCopyBlock("Phrase match", copy.phrase, "phrase"));
      parts.push(adsCopyBlock("Broad match", copy.broad, "broad"));
      // One copy-all control per opportunity group, too.
      for (const cls of ["high", "medium", "low"]) {
        if ((d.by_classification && d.by_classification[cls] || []).length) {
          parts.push(adsCopyBlock(`${cls} opportunity group`, copy[`group_${cls}`], `group_${cls}`));
        }
      }
    }
    const groups = [];
    for (const t of (d.competitor_asins || [])) groups.push(`competitor ASIN ${esc(t.value)} — ${esc(t.rationale)}`);
    for (const t of (d.categories || [])) groups.push(`category ${esc(t.value)} — ${esc(t.rationale)}`);
    for (const t of (d.negative_keywords || [])) groups.push(`negative ${esc(t.value)} — ${esc(t.rationale)}`);
    if (groups.length) {
      parts.push(`<h3 style="margin:12px 0 6px;font-size:0.9rem">Additional targeting</h3>`);
      parts.push(`<ul class="muted" style="font-size:0.78rem;margin:4px 0 0 16px">`
        + groups.slice(0, 60).map((g) => `<li>${g}</li>`).join("") + `</ul>`);
    }
    const rejected = d.rejected || [];
    if (rejected.length) {
      parts.push(`<h3 style="margin:12px 0 6px;font-size:0.9rem">Rejected keywords</h3>`);
      parts.push(`<ul class="muted" style="font-size:0.78rem;margin:4px 0 0 16px">`
        + rejected.slice(0, 40).map((k) => `<li>${esc(k.keyword)} — ${esc(k.rejection_reason)}</li>`).join("") + `</ul>`);
    }
    const honesty = d.honesty || {};
    if (honesty.shortfall) {
      parts.push(`<p class="muted" style="font-size:0.76rem;margin-top:8px">${esc(honesty.shortfall)}</p>`);
    }
    el.innerHTML = parts.join("");
    el.querySelectorAll("button[data-copy]").forEach((b) => {
      b.addEventListener("click", () => copyText(copy[b.dataset.copy], b.dataset.copy));
    });
  }

  function updateWsHead(s) {
    $("#ws-name").textContent = s.name || "—";
    $("#ws-mode").textContent = ({ prompt: "Directed", keywords: "Seeded", auto: "Autonomous", ads: "Amazon Ads" })[s.mode] || s.mode;
    // The header clock is LIVE: every server value re-anchors the ticker;
    // it never snaps the text — the durable counter only folds once per
    // model iteration, so writing it straight through froze the clock for
    // minutes at a time.
    reanchorElapsed(s);
    setLiveClock(s);
    // Per-run model spend — durable checkpoint from the runner (null before
    // the first call of a run). Cost shows only when the provider reports it.
    const u = s.usage;
    $("#ws-usage").textContent = u
      ? `${(u.prompt_tokens || 0).toLocaleString()}↑ ${(u.completion_tokens || 0).toLocaleString()}↓ tok`
        + (u.cost_usd > 0 ? ` · $${u.cost_usd.toFixed(4)}` : "")
      : "";
    const st = $("#ws-status");
    st.className = `chip ${esc(s.status)}${["running", "queued"].includes(s.status) ? " pulse" : ""}`;
    $("#ws-status-t").textContent = s.status;
    $("#ws-progress").style.width = `${Math.round((s.progress || 0) * 100)}%`;
    $("#ws-phase").textContent = PHASE_LABEL[s.phase] || s.phase;
    renderPauseBanner(s);
    $("#tb-context").textContent = state.view === "research" ? s.name : $("#tb-context").textContent;
    renderActions(s);
  }

  // ---------- live header clock ----------
  // #ws-elapsed counts live while a run moves. Every server render
  // re-anchors {counter, wall-clock}; the ticker extrapolates whole seconds
  // between pushes. An incoming server value is adopted ONLY when it is
  // ahead of the current estimate: the durable counter folds once per model
  // iteration so it lags between folds — snapping to it froze the clock,
  // and adopting a stale one would make time run backwards.
  function reanchorElapsed(s) {
    const incoming = Number(s.elapsed_seconds);
    if (!Number.isFinite(incoming)) return;
    const now = Date.now();
    const a = state.elapsedAnchor;
    // Anchor per session: opening another session must not inherit the
    // previous session's running total.
    if (!a || a.sid !== s.id) {
      state.elapsedAnchor = { sid: s.id, base: incoming, at: now };
      return;
    }
    const est = a.base + (now - a.at) / 1000;
    if (incoming > est) state.elapsedAnchor = { ...a, base: incoming, at: now };
  }

  function renderElapsed() {
    const a = state.elapsedAnchor;
    if (!a) return;
    const secs = a.base + (state.elapsedTimer ? (Date.now() - a.at) / 1000 : 0);
    $("#ws-elapsed").textContent = fmtElapsed(secs);
  }

  function setLiveClock(s) {
    const live = ["running", "queued", "verifying"].includes(s.status);
    if (state.elapsedLive && !live) {
      // Freezing (pause/finish): fold the extrapolation into the anchor so
      // the clock stops exactly where it stood, not at a staler counter.
      const a = state.elapsedAnchor;
      if (a) { a.base += (Date.now() - a.at) / 1000; a.at = Date.now(); }
    }
    state.elapsedLive = live;
    if (live && !state.elapsedTimer) state.elapsedTimer = setInterval(renderElapsed, 1000);
    if (!live && state.elapsedTimer) {
      clearInterval(state.elapsedTimer); state.elapsedTimer = null;
    }
    renderElapsed();
  }

  // Why research is not moving — always visible, never a bare "paused".
  function renderPauseBanner(s) {
    const el = $("#ws-error-banner");
    const reason = (s.error || "").trim();
    const showFor = ["paused", "failed", "interrupted"].includes(s.status);
    if (!showFor || !reason) { el.classList.add("hidden"); el.textContent = ""; return; }
    const failed = s.status === "failed";
    el.className = `pause-banner${failed ? " error" : ""}`;
    const friendly = reason.replace(/^model failure:\s*/i, "").replace(/^authentication required:\s*/i, "Amazon sign-in needed — ");
    el.innerHTML = `<span class="pb-k"></span>${esc(friendly)}`;
    el.querySelector(".pb-k").textContent = failed ? "Research failed" : "Research paused";
  }

  function renderActions(s) {
    const el = $("#ws-actions");
    const btns = [];
    if (s.status === "draft") btns.push(`<button class="btn primary small" data-act="start">Start research</button>`);
    if (["interrupted", "paused", "failed"].includes(s.status)) btns.push(`<button class="btn primary small" data-act="resume">Resume</button>`);
    if (s.status === "running") btns.push(`<button class="btn small" data-act="pause">Pause</button>`);
    if (!["completed", "cancelled"].includes(s.status)) btns.push(`<button class="btn small danger" data-act="cancel">Cancel</button>`);
    el.innerHTML = btns.join("");
    el.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => sessionAction(b.dataset.act)));
  }

  // ---------- owner → agent messages ----------
  function appendTraceLocal(id, kind, text) {
    const feed = $("#ws-trace");
    if (!feed || state.ws.trace.has(id)) return;
    state.ws.trace.set(id, { id, created_at: new Date().toISOString(), kind, text });
    const div = document.createElement("div");
    div.className = `trace-item ${esc(kind)}`;
    div.innerHTML = `<div class="trace-t">${esc(fmtClock(new Date().toISOString()))}</div>
      <div class="trace-x"><span class="k">${esc(kind)}</span>${esc(text)}</div>`;
    feed.appendChild(div);
    $("#ws-trace-empty").hidden = true;
    if (nearBottom(feed.parentElement)) feed.parentElement.scrollTop = feed.parentElement.scrollHeight;
  }

  async function sendOwnerMessage() {
    const input = $("#owner-msg-input");
    const text = (input.value || "").trim();
    const hint = $("#owner-msg-hint");
    if (!text || !state.current) return;
    const btn = $("#owner-msg-send");
    btn.disabled = true; input.disabled = true;
    try {
      const { message } = await api(`/api/sessions/${state.current.id}/messages`, {
        method: "POST",
        body: JSON.stringify({ text }),
      });
      input.value = "";
      hint.hidden = false;
      hint.textContent = `Sent — the agent reads it on its next iteration and keeps it for the rest of the session.`;
      appendTraceLocal(`local-${message.id}`, "owner", `You → agent: ${message.text}`);
      toast("Note delivered to the agent");
    } catch (e) {
      hint.hidden = false;
      hint.textContent = e.message;
    } finally {
      btn.disabled = false; input.disabled = false;
      input.focus();
    }
  }

  function bindOwnerMessages() {
    $("#owner-msg-send").addEventListener("click", sendOwnerMessage);
    $("#owner-msg-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendOwnerMessage(); }
    });
  }

  async function sessionAction(act) {
    const id = state.current?.id;
    if (!id) return;
    if (act === "cancel") {
      const ok = await confirmModal(
        "Cancel this session?",
        "The research stops permanently. Everything learned so far stays available.",
        "Cancel session");
      if (!ok) return;
    }
    try {
      const { session } = await api(`/api/sessions/${id}/${act}`, { method: "POST" });
      state.current = session;
      updateWsHead(session);
      toast(({ start: "Research started", pause: "Pausing at a safe boundary", resume: "Resuming", cancel: "Cancelled" })[act] || act);
      // A failed session's live stream was disconnected when it died;
      // resuming must re-attach it or the owner watches a frozen view.
      if (act === "resume") connectStream(id);
      refreshSessions();
    } catch (e) { toast(e.message); }
  }

  // ---------- SSE live stream ----------
  let es = null;
  function connectStream(sessionId) {
    stopStream();
    if (!window.EventSource) return;
    try {
      // Cookie-based SSE (EventSource can't send headers); backend also
      // accepts the query-token fallback for quirky mobile browsers.
      es = new EventSource(`/api/sessions/${sessionId}/stream`);
      es.onmessage = (ev) => { try { applySnapshot(JSON.parse(ev.data)); } catch {} };
      es.onerror = () => { /* EventSource auto-reconnects */ };
    } catch {}
  }
  function stopStream() { if (es) { es.close(); es = null; } }
  function stopAllStreams() {
    stopStream();
    clearInterval(state.liveTimer); state.liveTimer = null;
    clearInterval(state.recTimer); state.recTimer = null;
    clearInterval(state.elapsedTimer); state.elapsedTimer = null;
    state.recording = false;
    updateRecUI();
  }

  function applySnapshot(snap) {
    const s = snap.session;
    if (!state.current || s.id !== state.current.id) return;
    const prevStatus = state.current.status;
    state.current = { ...state.current, ...s };
    updateWsHead(state.current);
    renderCounts(snap.counts || state.current.counts);
    // Trace: incremental append only — never re-render the whole feed.
    if (snap.trace?.length) appendTrace(snap.trace);
    // Chain of thought: rows update in place; the streaming thought rides
    // along so an open row grows while the model reasons.
    if (snap.thoughts) applyThoughts(snap.thoughts, snap.live_thought || null);
    if (["completed", "failed", "cancelled"].includes(s.status) && state.liveTimer) {
      clearInterval(state.liveTimer); state.liveTimer = null;  // keep last frame, stop polling
    }
    if (snap.recent_errors?.length) {
      state.ws.errors = snap.recent_errors;
      $("#ws-errors").textContent = snap.recent_errors
        .map((e) => `[${fmtClock(e.created_at)}] ${e.severity}${e.recoverable ? " · recovered" : ""}: ${e.message}`)
        .join("\n");
    }
    // Status transitions fetch the heavier lists.
    if (s.status !== prevStatus || ["completed", "failed"].includes(s.status)) {
      refreshFindings(s.id);
      if (["completed", "failed", "cancelled"].includes(s.status) && state.recording) stopRecording();
    }
    const now = Date.now();
    if (now - state.lastRefresh > THROTTLE_MS) {
      state.lastRefresh = now;
      refreshSessions();
    }
  }

  function nearBottom(el) { return el.scrollHeight - el.scrollTop - el.clientHeight < 160; }

  async function loadTrace(id) {
    try {
      const { trace } = await api(`/api/sessions/${id}/activity?limit=50`);
      appendTrace(trace);
    } catch {}
  }

  async function loadThoughts(id) {
    try {
      const { thoughts } = await api(`/api/sessions/${id}/thoughts?limit=50`);
      applyThoughts(thoughts || [], null);
    } catch {}
  }

  // ---------- owner's chain of thought ----------
  // One row per model call, newest at the top. The summary line always
  // visible, the full
  // reasoning under it ONLY for the row the owner tapped. Rows are built
  // once and updated in place, so an open row keeps its scroll position and
  // its expanded state while the stream keeps pushing — tapping one row
  // never opens (or closes) another.
  function createThoughtRow(id) {
    const el = document.createElement("div");
    el.className = "thought";
    el.dataset.thought = String(id);
    el.innerHTML =
      '<button type="button" class="thought-head" aria-expanded="false">' +
        '<span class="thought-dot"></span>' +
        '<span class="thought-sum">Thinking…</span>' +
        '<span class="thought-meta"></span>' +
        '<span class="thought-caret">▾</span>' +
      "</button>" +
      '<div class="thought-body" hidden><pre class="thought-detail"></pre></div>';
    el.querySelector(".thought-head").addEventListener("click", () => toggleThought(id));
    return el;
  }

  // Newest first: rows are kept in descending thought id, so the thought the
  // agent just finished sits at the top instead of pushing the panel down.
  // Order-aware (not a plain prepend) because the seeded list and a thought
  // that starts streaming arrive from opposite ends.
  function placeThought(wrap, el, id) {
    for (const sib of wrap.children) {
      if (Number(sib.dataset.thought) < id) {
        wrap.insertBefore(el, sib);
        return;
      }
    }
    wrap.appendChild(el);
  }

  function setThoughtOpen(el, open) {
    el.classList.toggle("open", open);
    el.querySelector(".thought-head").setAttribute("aria-expanded", open ? "true" : "false");
    el.querySelector(".thought-body").hidden = !open;
  }

  function applyThoughts(list, live) {
    const wrap = $("#ws-thoughts");
    if (!wrap) return;
    const items = Array.isArray(list) ? list : [];
    const empty = $("#ws-thoughts-empty");
    if (empty) empty.hidden = items.length > 0;
    const count = $("#th-count");
    if (count) count.textContent = items.length ? `${items.length} thought${items.length > 1 ? "s" : ""}` : "";
    const seen = new Set();
    for (const t of items) {
      if (!t || t.id == null) continue;
      seen.add(t.id);
      // Merge, never replace: a detail fetched on tap (or streamed live)
      // survives the next summary-only snapshot.
      const rec = { ...(state.ws.thoughts.get(t.id) || {}), ...t };
      if (live && live.id === t.id && typeof live.detail === "string") rec.detail = live.detail;
      state.ws.thoughts.set(t.id, rec);
      let el = wrap.querySelector(`[data-thought="${t.id}"]`);
      if (!el) { el = createThoughtRow(t.id); placeThought(wrap, el, t.id); }
      updateThoughtRow(el, rec);
    }
    // The server keeps the newest rows only; drop what it no longer sends so
    // the panel cannot grow without bound on a six-hour run.
    Array.from(wrap.children).forEach((el) => {
      if (!seen.has(Number(el.dataset.thought))) el.remove();
    });
    if (state.ws.thoughts.size > 200) {
      let dropped = state.ws.thoughts.size - 200;
      for (const key of state.ws.thoughts.keys()) {
        if (dropped-- <= 0) break;
        state.ws.thoughts.delete(key);
      }
    }
  }

  function updateThoughtRow(el, rec) {
    const streaming = rec.status === "streaming";
    const label = String(rec.label || "").trim() || (streaming ? "Thinking…" : "Thought");
    const sum = el.querySelector(".thought-sum");
    if (sum.textContent !== label) sum.textContent = label;
    el.classList.toggle("streaming", streaming);
    el.classList.toggle("dead", rec.status === "failed" || rec.status === "interrupted");
    const meta = streaming
      ? `${fmtClock(rec.created_at)} · live`
      : `${fmtClock(rec.created_at)}${rec.chars ? ` · ${fmtChars(rec.chars)}` : ""}`;
    const metaEl = el.querySelector(".thought-meta");
    if (metaEl.textContent !== meta) metaEl.textContent = meta;
    if (rec.detail === undefined || rec.detail === null) return;
    const pre = el.querySelector(".thought-detail");
    if (pre.textContent === rec.detail) return;
    // Follow the stream only when the owner is already at its end — reading
    // an earlier part of the thought must never be yanked away.
    const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
    pre.textContent = rec.detail || (streaming ? "" : "(no reasoning recorded for this call)");
    if (atBottom) pre.scrollTop = pre.scrollHeight;
  }

  function toggleThought(id) {
    const el = document.querySelector(`[data-thought="${id}"]`);
    if (!el) return;
    if (state.ws.open.has(id)) {
      // Tap again → collapse back to the summary.
      state.ws.open.delete(id);
      setThoughtOpen(el, false);
      return;
    }
    state.ws.open.add(id);
    setThoughtOpen(el, true);
    const pre = el.querySelector(".thought-detail");
    const rec = state.ws.thoughts.get(id) || {};
    if (rec.detail !== undefined && rec.detail !== null) {
      pre.textContent = rec.detail || "(no reasoning recorded for this call)";
      if (rec.status === "streaming") pre.scrollTop = pre.scrollHeight;  // watch it grow
      return;
    }
    // Finished thought, not fetched yet: load its detail once, on tap.
    const sid = state.current?.id || state.liveSessionId;
    if (!sid) { pre.textContent = "(session not loaded)"; return; }
    pre.textContent = "…";
    api(`/api/sessions/${sid}/thoughts/${id}`)
      .then(({ thought }) => {
        const cur = state.ws.thoughts.get(id) || {};
        cur.detail = typeof thought.detail === "string" ? thought.detail : "";
        state.ws.thoughts.set(id, cur);
        if (state.ws.open.has(id)) {
          pre.textContent = cur.detail || "(no reasoning recorded for this call)";
        }
      })
      .catch((e) => { if (state.ws.open.has(id)) pre.textContent = e.message; });
  }

  // Shared by the SSE stream and the initial history load. Appends new rows
  // and lifts the agent's newest operational note into the reasoning strip.
  function appendTrace(entries) {
    if (!entries?.length) return;
    const feed = $("#ws-trace");
    const frag = document.createDocumentFragment();
    let lastNote = null;
    for (const t of entries) {
      if (state.ws.trace.has(t.id)) continue;
      state.ws.trace.set(t.id, t);
      const div = document.createElement("div");
      div.className = `trace-item ${esc(t.kind)}`;
      div.innerHTML = `<div class="trace-t">${esc(fmtClock(t.created_at))}</div>
        <div class="trace-x"><span class="k">${esc(t.kind)}</span>${esc(t.text)}</div>`;
      frag.appendChild(div);
      // The reasoning summary: the per-iteration activity_note (tagged by the
      // runner), falling back to any discovery line for older rows.
      if (t.kind === "discovery" || t.detail?.source === "activity_note") lastNote = t;
    }
    if (frag.childNodes.length) {
      feed.appendChild(frag);
      $("#ws-trace-empty").hidden = true;
      // Bound the feed in DOM and in the dedup map (6h sessions).
      while (feed.children.length > 120) feed.removeChild(feed.firstChild);
      if (state.ws.trace.size > 400) {
        const excess = state.ws.trace.size - 400;
        let dropped = 0;
        for (const key of state.ws.trace.keys()) {
          if (dropped++ >= excess) break;
          state.ws.trace.delete(key);
        }
      }
      if (nearBottom(feed.parentElement)) feed.parentElement.scrollTop = feed.parentElement.scrollHeight;
    }
    if (lastNote) showNowNote(lastNote);
  }

  // The "agent now" strip. The pulse only runs while research is actually
  // moving, so a stopped session never fakes liveness.
  function showNowNote(t) {
    const box = $("#ws-now");
    if (!box) return;
    $("#ws-now-text").textContent = t.text;
    $("#ws-now-label").textContent = "Agent now · " + fmtClock(t.created_at);
    box.hidden = false;
    box.classList.toggle("stale", !["running", "queued"].includes(state.current?.status || ""));
  }

  async function refreshFindings(id) {
    try {
      const [cands, opps] = await Promise.all([
        api(`/api/sessions/${id}/candidates`),
        api(`/api/sessions/${id}/opportunities`),
      ]);
      renderCandidates(cands.candidates);
      renderOpportunities(opps.opportunities);
    } catch {}
  }

  function renderCounts(c) {
    if (!c) return;
    // "Candidates" = every candidate the session actually researched (any
    // status) — a run whose candidates were all rejected did NOT research
    // zero candidates. Opportunities get their own number.
    const total = c.total ?? ((c.discovered ?? 0) + (c.rejected ?? 0) + (c.verifying ?? 0) + (c.verified ?? 0));
    $("#st-cand").textContent = total;
    $("#st-ver").textContent = c.verified ?? 0;
    $("#st-rej").textContent = c.rejected ?? 0;
    $("#st-opp").textContent = c.opportunities ?? 0;
  }

  function renderCandidates(cands) {
    state.ws.cands = cands;
    const el = $("#ws-cands");
    if (!cands.length) {
      el.innerHTML = `<div class="empty" style="padding:26px"><p class="muted" style="font-size:0.84rem;margin:0">No candidates yet — discovery runs first.</p></div>`;
      return;
    }
    el.innerHTML = cands.slice(0, 30).map((c) => `
      <div class="cand">
        <div><div class="n">${esc(c.niche)}</div>
        <div class="s">${esc(c.marketplace || "any market")}${c.rationale ? " — " + esc(c.rationale.slice(0, 90)) : ""}</div></div>
        <span class="st st-${esc(c.status)}" style="font-size:0.68rem;font-weight:700;letter-spacing:0.08em;text-transform:uppercase">${esc(c.status)}</span>
      </div>`).join("");
    $("#cand-more").textContent = cands.length > 30 ? `showing 30 of ${cands.length}` : "";
  }

  function renderOpportunities(opps) {
    state.ws.opps = opps;
    const el = $("#ws-opps");
    if (!opps.length) {
      el.innerHTML = `<div class="empty" style="padding:26px"><p class="muted" style="font-size:0.84rem;margin:0">Verified opportunities appear here after synthesis.</p></div>`;
      return;
    }
    el.innerHTML = opps.map((o) => {
      const m = o.meta || {};
      const conf = Math.round((o.confidence || 0) * 100);
      return `
      <div class="opp">
        <h3>${esc(o.title)}</h3>
        <div class="niche">${esc(o.niche)} · ${esc(o.marketplace || "")}</div>
        <dl class="kv">
          ${m.target_reader ? `<dt>Reader</dt><dd>${esc(m.target_reader)}</dd>` : ""}
          ${m.market_gap ? `<dt>Market gap</dt><dd>${esc(m.market_gap)}</dd>` : ""}
          ${m.differentiation ? `<dt>Edge</dt><dd>${esc(m.differentiation)}</dd>` : ""}
          ${o.keywords?.length ? `<dt>Keywords</dt><dd>${esc(o.keywords.join(", "))}</dd>` : ""}
          <dt>Verification</dt><dd class="${esc(m.verification_status || "").includes("reject") ? "error-text" : "ok-text"}">${esc(m.verification_status || "verified")}</dd>
        </dl>
        <div class="conf-bar"><i style="width:${conf}%"></i></div>
        <div class="muted" style="font-size:0.7rem;margin-top:4px">confidence ${conf}%</div>
      </div>`;
    }).join("");
  }

  // ---------- live view (browser frames) ----------
  // setLiveView owns the frame loop; the toggle button is just its inverse,
  // and opening a session that is actually researching turns it ON by default
  // — watching must not depend on finding a button.
  function setLiveView(on) {
    const img = $("#lv-img"), off = $("#lv-off"), btn = $("#lv-toggle");
    if (on) {
      if (img.classList.contains("hidden")) {
        img.classList.remove("hidden"); off.classList.add("hidden");
        btn.textContent = "Hide live view";
      }
      loadLiveFrame();
      if (!state.liveTimer) state.liveTimer = setInterval(loadLiveFrame, 2500);
    } else {
      if (!img.classList.contains("hidden")) {
        img.classList.add("hidden"); off.classList.remove("hidden");
        btn.textContent = "Show live view";
      }
      clearInterval(state.liveTimer); state.liveTimer = null;
    }
  }
  function toggleLiveView() { setLiveView($("#lv-img").classList.contains("hidden")); }
  async function loadLiveFrame() {
    const id = state.current?.id;
    if (!id) return;
    const img = $("#lv-img");
    try {
      const res = await fetch(`/api/sessions/${id}/live-view/frame`, { headers: authHeaders() });
      if (res.status === 200) {
        const blob = await res.blob();
        if (img.src) URL.revokeObjectURL(img.src);
        img.src = URL.createObjectURL(blob);
      }
    } catch {}
  }

  // ---------- recording ----------
  function updateRecUI() {
    const btn = $("#tb-record");
    btn.classList.toggle("hidden", !state.current || !["running", "queued", "paused"].includes(state.current.status));
    btn.classList.toggle("recording", state.recording);
    $("#tb-record-label").textContent = state.recording ? "Stop" : "Record";
    $("#rec-badge").classList.toggle("hidden", !state.recording);
  }

  async function toggleRecording() {
    const id = state.current?.id;
    if (!id) return;
    if (!state.recording) {
      if (state.current.status !== "running") {
        toast("Recording is available while research is running");
        return;
      }
      try {
        await api(`/api/sessions/${id}/recording/start`, { method: "POST" });
        state.recording = true;
        updateRecUI();
        toast("Recording — live view + trace are being captured");
        if (!$("#lv-img").classList.contains("hidden")) toggleLiveView();
      } catch (e) { toast(e.message); }
    } else {
      await stopRecording();
    }
  }

  async function stopRecording() {
    const id = state.current?.id;
    if (!id || !state.recording) return;
    try {
      const { recording } = await api(`/api/sessions/${id}/recording/stop`, { method: "POST" });
      state.recording = false;
      updateRecUI();
      if (recording?.artifact_id) toast("Recording saved to session artifacts");
      else toast("Recording ended (nothing captured)");
    } catch (e) {
      state.recording = false;
      updateRecUI();
      toast(e.message);
    }
  }

  // ---------- live tab ----------
  function renderLiveView() {
    const body = $("#live-body");
    const running = state.sessions.filter((s) => ["running", "queued", "paused"].includes(s.status));
    if (!running.length) {
      body.innerHTML = `<div class="panel"><div class="empty"><div class="mark">◈</div><p>No live sessions.<br>Research appears here the moment it starts.</p></div></div>`;
      return;
    }
    body.innerHTML = running.map((s) => `
      <div class="panel">
        <div class="sess-row" data-id="${esc(s.id)}">
          <div class="sess-main">
            <div class="sess-name">${esc(s.name)}</div>
            <div class="sess-meta"><span>${esc(PHASE_LABEL[s.phase] || s.phase)}</span><span>${fmtElapsed(s.elapsed_seconds)}</span></div>
          </div>
          ${statusChip(s.status)}
        </div>
      </div>`).join("");
    // Opening from Live lands in the Research workspace (the session's home).
    body.querySelectorAll(".sess-row").forEach((row) =>
      row.addEventListener("click", () => openSession(row.dataset.id, "research")));
  }

  // ---------- reports ----------
  async function renderReportsView() {
    // Leaving a report closes its conversation: stop following a mini session
    // in a panel that is no longer on screen.
    stopChatPolling();
    chatVoiceTeardown();
    closeChatScreen();
    reportSpeechStop();
    state.chat = null;
    const body = $("#reports-body");
    // Conversations are reachable without a report: they are grounded in the
    // run, and a run can be talked to before (or without) reading anything.
    const chatBar = `<div class="spread" style="margin-bottom:12px">
      <span class="muted" style="font-size:0.74rem">Reports</span>
      <button class="btn small primary" id="reports-chats">💬 Analyst chats</button>
    </div>`;
    const wireChatBar = () => {
      const btn = $("#reports-chats");
      if (btn) btn.addEventListener("click", () => openChatScreen({}));
    };
    if (!state.sessions.length) {
      body.innerHTML = chatBar + `<div class="panel"><div class="empty"><div class="mark">▤</div><p>No sessions yet.</p></div></div>`;
      wireChatBar();
      return;
    }
    body.innerHTML = `<div class="panel"><div class="empty"><div class="spinner"></div></div></div>`;
    const perSession = await Promise.all(state.sessions.map(async (s) => {
      try { return { s, reports: (await api(`/api/sessions/${s.id}/reports`)).reports }; }
      catch { return { s, reports: [] }; }
    }));
    const withReports = perSession.filter(({ reports }) => reports.length);
    if (!withReports.length) {
      body.innerHTML = chatBar + `<div class="panel"><div class="empty"><div class="mark">▤</div><p>Reports appear as sessions complete.</p></div></div>`;
      wireChatBar();
      return;
    }
    // One block per session: its reports plus the PDF export controls —
    // every report of the session in ONE combined PDF (default), or one
    // PDF per report when the owner ticks "separate".
    body.innerHTML = chatBar + withReports.map(({ s, reports }) => `
      <div class="panel">
        <div class="spread" style="margin-bottom:8px">
          <strong>${esc(s.name)}</strong>
          <span class="row" style="gap:8px">
            <label class="muted row" style="gap:4px"><input type="checkbox" class="rep-pdf-separate"> separate</label>
            <button class="btn small primary rep-pdf-all" data-sid="${esc(s.id)}">Export PDF${reports.length > 1 ? "s" : ""}</button>
          </span>
        </div>
        ${reports.map((r) => `
      <div class="rep-row" data-sid="${esc(s.id)}" data-rid="${esc(r.id)}">
        <div>
          <div class="rep-title">${esc(r.title)}${r.kind === "final" ? ' <span class="chip completed" style="margin-left:6px">final</span>' : ""}</div>
          <div class="rep-sub">${esc(fmtClock(r.created_at))}</div>
        </div>
        <span class="muted">›</span>
      </div>`).join("")}
      </div>`).join("");
    body.querySelectorAll(".rep-row").forEach((row) =>
      row.addEventListener("click", () => openReport(row.dataset.sid, row.dataset.rid, row.querySelector(".rep-title").textContent.trim())));
    body.querySelectorAll(".rep-pdf-all").forEach((btn) =>
      btn.addEventListener("click", () => exportAllPdf(btn.dataset.sid, btn)));
    wireChatBar();
  }

  // Only in-app paths, http(s) links and anchors become hrefs: a report is
  // model-authored text, so `javascript:` and friends never reach the DOM.
  function safeUrl(u) {
    const url = String(u || "").trim();
    return /^(\/(?!\/)|https?:\/\/|#)/i.test(url) ? url : "";
  }

  // Minimal, safe markdown → HTML for report bodies. Supports the pieces the
  // report writer actually emits: headings, lists, tables, quotes, links and
  // INLINE SCREENSHOT EVIDENCE (model-selected captures, served authenticated
  // by the artifact route) plus [ev:ID] citation chips.
  function mdToHtml(md) {
    const lines = String(md || "").split("\n");
    const out = [];
    let inUl = false, inOl = false, tableBuf = [], inQuote = false;
    const inline = (t) => esc(t)
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/\*([^*]+)\*/g, "<em>$1</em>")
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, (m, alt, url) => {
        const u = safeUrl(url.replace(/&amp;/g, "&"));
        return u ? `<img class="rep-inline-img" src="${esc(u)}" alt="${alt}" loading="lazy">` : alt;
      })
      .replace(/\[(ev:[^\]]+)\]\(([^)\s]+)(?:\s+&quot;.*?&quot;)?\)/g, (m, label, url) => {
        const u = safeUrl(url.replace(/&amp;/g, "&"));
        const id = label.replace(/^ev:/, "");
        return u ? `<a class="ev-ref" href="${esc(u)}" target="_blank" rel="noopener" title="Evidence ${esc(id)} — open the captured page behind this claim">evidence</a>` : "";
      })
      .replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;.*?&quot;)?\)/g, (m, text, url) => {
        const u = safeUrl(url.replace(/&amp;/g, "&"));
        return u ? `<a href="${esc(u)}" target="_blank" rel="noopener">${text}</a>` : text;
      });
    const flushTable = () => {
      if (!tableBuf.length) return;
      const rows = tableBuf.filter((r) => !/^\|[\s:|-]+\|$/.test(r.trim()));
      const cells = rows.map((r) => r.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim()));
      if (cells.length) {
        const [head, ...body] = cells;
        out.push('<div class="rtable-wrap"><table class="rt"><thead><tr>' +
          head.map((h) => `<th>${inline(h)}</th>`).join("") + "</tr></thead><tbody>" +
          body.map((r) => "<tr>" + r.map((c) => `<td>${inline(c)}</td>`).join("") + "</tr>").join("") +
          "</tbody></table></div>");
      }
      tableBuf = [];
    };
    const flushLists = () => {
      if (inUl) { out.push("</ul>"); inUl = false; }
      if (inOl) { out.push("</ol>"); inOl = false; }
      if (inQuote) { out.push("</blockquote>"); inQuote = false; }
    };
    for (const raw of lines) {
      const line = raw.trimEnd();
      if (/^\s*\|.*\|\s*$/.test(line)) { flushLists(); tableBuf.push(line); continue; }
      flushTable();
      if (!line.trim()) { flushLists(); continue; }
      const h = /^(#{1,4})\s+(.*)/.exec(line);
      if (h) { flushLists(); out.push(`<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`); continue; }
      if (/^---+\s*$/.test(line)) { flushLists(); out.push("<hr>"); continue; }
      // A screenshot on its own line becomes a figure with its caption — the
      // claim, the picture and the explanation stay together.
      const fig = /^!\[([^\]]*)\]\(([^)\s]+)\)\s*$/.exec(line.trim());
      if (fig) {
        flushLists();
        const u = safeUrl(fig[2].replace(/&amp;/g, "&"));
        if (u) out.push(`<figure class="rep-fig"><a href="${esc(u)}" target="_blank" rel="noopener"><img src="${esc(u)}" alt="${esc(fig[1] || "Research screenshot")}" loading="lazy"></a>${fig[1] ? `<figcaption>${inline(fig[1])}</figcaption>` : ""}</figure>`);
        continue;
      }
      const ul = /^[-*]\s+(.*)/.exec(line);
      if (ul) { if (inOl) { out.push("</ol>"); inOl = false; } if (!inUl) { out.push("<ul>"); inUl = true; } out.push(`<li>${inline(ul[1])}</li>`); continue; }
      const ol = /^\d+[.)]\s+(.*)/.exec(line);
      if (ol) { if (inUl) { out.push("</ul>"); inUl = false; } if (!inOl) { out.push("<ol>"); inOl = true; } out.push(`<li>${inline(ol[1])}</li>`); continue; }
      const q = /^>\s?(.*)/.exec(line);
      if (q) { if (!inQuote) { out.push('<blockquote>'); inQuote = true; } out.push(inline(q[1]) + "<br>"); continue; }
      flushLists();
      out.push(`<p>${inline(line)}</p>`);
    }
    flushTable(); flushLists();
    return out.join("\n");
  }

  async function openReport(sid, rid, title) {
    state.reportOpen = { sid, rid, title };
    // The conversation is a screen of its own: leaving it stops its polling.
    stopChatPolling();
    chatVoiceTeardown();
    closeChatScreen();
    reportSpeechStop();
    state.chat = null;
    const body = $("#reports-body");
    body.innerHTML = `<div class="panel"><div class="empty"><div class="spinner"></div></div></div>`;
    try {
      // The API returns { report, body_markdown }; v2 reports also carry a
      // structured model we expose as a download (editable source of truth).
      const data = await api(`/api/sessions/${sid}/reports/${rid}`);
      const report = data.report ?? {};
      const md = data.body_markdown ?? "";
      const meta = report.meta || {};
      const val = meta.validation || {};
      const failures = Array.isArray(val.failures) ? val.failures : [];
      const banner = val.mode === "provisional"
        ? `<div class="rep-banner"><strong>Provisional report</strong> — ${failures.length} validation ${failures.length === 1 ? "gate" : "gates"} did not pass. The findings are still shown, with the shortfall named.${failures.length ? `<ul>${failures.slice(0, 4).map((f) => `<li>${esc(f)}</li>`).join("")}</ul>` : ""}</div>`
        : "";
      // Every report is model-authored: the backend no longer writes one, and
      // a run whose model produced no usable draft fails instead of shipping a
      // generated stand-in. Legacy sessions simply carry no authorship note.
      const authorLine = meta.authored_by === "model"
        ? "Written by the research model from this run's complete research record."
        : "";
      const authored = authorLine
        ? `<div class="rep-note">${esc(authorLine)}${(meta.figures || []).length ? ` ${esc(String((meta.figures || []).length))} screenshot${(meta.figures || []).length === 1 ? "" : "s"} embedded as evidence.` : ""}</div>`
        : "";
      const sections = splitReportSections(md);
      body.innerHTML = `
        <div class="spread mt14" style="margin-bottom:10px">
          <button class="btn small ghost" id="rep-back">‹ All reports</button>
          <span class="row rep-actions">
            <button class="btn small primary" id="rep-chat-open">💬 Ask the analyst</button>
            <span id="rep-followup"></span>
            <button class="btn small" id="rep-listen">Listen</button>
            <button class="btn small" id="rep-audio-dl">Download audio</button>
            <a class="btn small ghost" href="/api/sessions/${esc(sid)}/reports/${esc(rid)}/model" target="_blank" rel="noopener">Model</a>
            <button class="btn small primary" id="rep-pdf">Export PDF</button>
            <a class="btn small" href="/api/sessions/${esc(sid)}/reports/${esc(rid)}/file" target="_blank" rel="noopener">Download</a>
          </span>
        </div>
        <div class="panel"><div class="panel-h"><h2 style="text-transform:none;letter-spacing:0">${esc(report.title || title)}</h2>
          <span class="chip ${esc(report.kind)}">${esc(report.kind)}</span></div>
        ${authored}${banner}
        <div class="section report-body" id="rep-body">${sections}</div></div>`;
      $("#rep-back").addEventListener("click", renderReportsView);
      $("#rep-pdf").addEventListener("click", () => exportPdf(sid, rid));
      const reportKey = `${sid}:${rid}`;
      const listenBtn = $("#rep-listen");
      const paintReportListen = (key, st) => {
        if (!listenBtn || !listenBtn.isConnected || key !== reportKey) return;
        listenBtn.disabled = st === "generating";
        listenBtn.textContent = st === "generating" ? "Generating…" : st === "playing" ? "Playing — tap to stop" : "Listen";
        listenBtn.classList.toggle("on", st === "playing");
      };
      paintReportListen(reportKey, reportSpeechState(reportKey));
      listenBtn.addEventListener("click", () => {
        void reportSpeechListen(sid, rid, paintReportListen);
      });
      const audioDlBtn = $("#rep-audio-dl");
      audioDlBtn.addEventListener("click", async () => {
        if (audioDlBtn.disabled) return;
        audioDlBtn.disabled = true;
        audioDlBtn.textContent = "Preparing…";
        try {
          await reportSpeechDownload(sid, rid);
          audioDlBtn.textContent = "Audio downloaded";
          toast("Audio download started");
        } catch (e) {
          audioDlBtn.disabled = false;
          audioDlBtn.textContent = "Download audio";
          toast(e.message || "Could not download the audio");
        }
      });
      $("#rep-chat-open").addEventListener(
        "click", () => openChatScreen({ sid, rid, title: report.title || title })
      );
      loadFollowupButton(sid);
      // Collapsible h2 sections for phone usability on long reports.
      $("#rep-body").querySelectorAll("h2").forEach((h) => {
        const wrap = document.createElement("div");
        h.parentNode.insertBefore(wrap, h);
        const det = document.createElement("details");
        det.className = "sect";
        const sum = document.createElement("summary");
        sum.textContent = h.textContent;
        const bd = document.createElement("div");
        bd.className = "sect-body";
        let n = h.nextSibling;
        while (n && !(n.nodeType === 1 && /^H[12]$/i.test(n.tagName))) {
          const next = n.nextSibling;
          bd.appendChild(n);
          n = next;
        }
        det.appendChild(sum); det.appendChild(bd);
        wrap.appendChild(det);
        det.open = true; // sections start expanded; owner collapses what's read
        h.remove();
      });
    } catch (e) {
      body.innerHTML = `<div class="panel"><div class="empty error-text">${esc(e.message)}</div></div>`;
    }
  }

  function splitReportSections(md) { return mdToHtml(md); }

  // The conversation gets the whole screen: a long report and a live analyst
  // thread do not fit in one scroll, and the thread is where the owner keeps
  // working after the report has been read.
  //
  // Chats are their own thing now: a run can hold many conversations, each with
  // its own durable thread, and the screen lists them so the owner can go back
  // into one and carry on. "New chat" asks which research run to connect to.
  function openChatScreen(opts = {}) {
    if (opts.sid && opts.rid) state.reportOpen = { sid: opts.sid, rid: opts.rid, title: opts.title || "" };
    else if (!opts.sid && !opts.chatId) state.reportOpen = null;
    const fromReport = Boolean(state.reportOpen && state.reportOpen.rid);
    closeChatScreen();
    reportSpeechStop();
    activateView("chats");
    const root = document.createElement("div");
    root.id = "chat-screen";
    root.className = "chat-screen-wrap";
    root.innerHTML = `
      <div class="chat-top">
        <button class="btn small ghost" id="chat-back">${fromReport ? "‹ Report" : "‹ Reports"}</button>
        <h2 class="chat-top-title" id="chat-title">Ask the analyst</h2>
        <span class="row chat-top-actions">
          <button class="btn small ghost" id="chat-history">Chats</button>
          <button class="btn small primary" id="chat-new" aria-label="New chat" title="New chat">+</button>
        </span>
      </div>
      <div class="chat-list" id="chat-list" hidden></div>
      <div class="panel chat-picker" id="chat-picker" hidden></div>
      <div class="panel chat-panel chat-screen" id="rep-chat">
        <div class="mini-monitor" id="mini-monitor" hidden>
          <div class="mini-monitor-head" id="mm-head"></div>
          <div class="mini-monitor-body">
            <div class="mm-goal" id="mm-goal"></div>
            <img id="mm-img" class="mini-live hidden" alt="Live browser view of the mini session">
            <div class="mini-steps" id="mm-steps"></div>
          </div>
        </div>
        <div class="chat-log" id="chat-log"><div class="chat-empty">Ask anything about this research — the books, the numbers, the buyers, what to do next. It remembers the conversation.</div></div>
        <div class="chat-mini" id="chat-mini"></div>
        <div class="vn-rec hidden" id="vn-rec" data-vn-key="rec">
          <div class="vn-head">
            <div class="vn-pill"><span class="vn-pill-ic" data-vn="pill-ic"></span><span data-vn="pill-t"></span></div>
            <button type="button" class="vn-discard" id="vn-discard" aria-label="Discard voice note" title="Discard">✕</button>
            <div class="vn-sub" data-vn="sub"></div>
          </div>
          <div class="vn-bubble">
            <div class="vn-bubble-top"><span class="vn-rec-dot" data-vn="dot" hidden></span><span class="vn-time" data-vn="time"></span></div>
            <div class="vn-controls">
              <button type="button" class="vn-circle vn-main" data-vn="main" data-vn-act="main" aria-label="Pause recording"></button>
              <div class="vn-wave" data-vn="wave"></div>
              <div class="vn-right">
                <button type="button" class="vn-circle vn-mic" data-vn="mic" data-vn-act="mic" aria-label="Continue recording" hidden><svg viewBox="0 0 24 24" class="vn-icon-stroke"><rect x="9" y="2.8" width="6" height="11" rx="3"/><path d="M5.2 11.2a6.8 6.8 0 0 0 13.6 0M12 18v3.2"/></svg></button>
                <button type="button" class="vn-circle vn-send" data-vn="send" data-vn-act="send" aria-label="Send voice note" hidden><svg viewBox="0 0 24 24" class="vn-icon-fill"><path d="M3.3 11.3 20.4 3.9c.75-.33 1.5.42 1.17 1.17l-7.4 17.1c-.33.76-1.4.72-1.68-.07l-2.13-6.1-6.1-2.13c-.78-.28-.82-1.35-.07-1.68z"/></svg></button>
                <button type="button" class="vn-speed" data-vn="speed" data-vn-act="speed" aria-label="Playback speed" hidden>1x</button>
              </div>
            </div>
            <div class="vn-progress" data-vn="progress" data-vn-act="progress" hidden><i data-vn="prog"></i></div>
            <div class="vn-hints" data-vn="hints"></div>
          </div>
        </div>
        <div class="chat-attach hidden" id="chat-attach" hidden></div>
        <form class="chat-form" id="chat-form">
          <button type="button" class="chat-plus" id="chat-plus" aria-label="Attach images" title="Attach images"><svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg></button>
          <span class="chat-div" aria-hidden="true"></span>
          <textarea id="chat-input" rows="1" maxlength="8000" placeholder="e.g. who exactly buys this, and what would make them choose a new book?"></textarea>
          <input type="file" id="chat-images" accept="image/png,image/jpeg,image/webp,image/gif" multiple class="hidden">
          <button class="chat-mic-btn" id="chat-mic" type="button" aria-label="Record voice note" title="Record voice note"><svg viewBox="0 0 24 24" class="vn-icon-stroke"><rect x="9" y="2.8" width="6" height="11" rx="3"/><path d="M5.2 11.2a6.8 6.8 0 0 0 13.6 0M12 18v3.2"/></svg></button>
          <button class="chat-send-btn" id="chat-send" type="submit" aria-label="Send" title="Send"><svg viewBox="0 0 24 24"><path d="M3.3 11.3 20.4 3.9c.75-.33 1.5.42 1.17 1.17l-7.4 17.1c-.33.76-1.4.72-1.68-.07l-2.13-6.1-6.1-2.13c-.78-.28-.82-1.35-.07-1.68z"/></svg></button>
        </form>
      </div>`;
    ($("#chats-body") || document.body).appendChild(root);
    chatVoiceTeardown();
    bindChatVoice();
    bindChatComposer();
    $("#chat-back").addEventListener("click", () => {
      chatVoiceTeardown();
      stopChatPolling();
      closeChatScreen();
      state.chat = null;
      const back = state.reportOpen;
      activateView("reports");
      if (back && back.rid) openReport(back.sid, back.rid, back.title);
      else renderReportsView();
    });
    $("#chat-history").addEventListener("click", () => toggleChatHistory());
    $("#chat-new").addEventListener("click", () => openChatPicker());
    if (opts.chatId) {
      loadChat(opts.chatId, { sid: opts.sid });
    } else if (opts.sid && opts.rid) {
      // The report's conversation IS its chat: the chat id is the report id.
      loadChat(opts.rid, { sid: opts.sid, reportTitle: opts.title });
    } else {
      // Opened on its own: the previous conversations are the way in, and
      // "+ New chat" asks which run to connect to.
      $("#chat-list").hidden = false;
      $("#chat-log").innerHTML = `<div class="chat-empty">Open a previous chat, or start a new one on any research run.</div>`;
      // Nothing to type into until a conversation is open.
      $("#chat-form").classList.add("hidden");
      $("#chat-title").textContent = "Analyst chats";
    }
    renderChatHistory();
  }

  // ---------- the owner's conversations, across every run ---------------
  function chatLabel(c) {
    const t = (c.title || "").trim();
    if (t) return t.length > 64 ? `${t.slice(0, 64)}…` : t;
    return c.report_title || c.session_name || "New conversation";
  }

  async function renderChatHistory() {
    const host = $("#chat-list");
    if (!host) return;
    try {
      const data = await api("/api/chats");
      const rows = Array.isArray(data.chats) ? data.chats : [];
      if (!rows.length) {
        host.innerHTML = `<div class="chat-list-empty">No conversations yet — start one with <strong>+ New chat</strong>.</div>`;
        return;
      }
      host.innerHTML = `<div class="chat-list-h">Previous chats</div>` + rows.map((c) => `
        <div class="chat-list-row${state.chat && state.chat.chatId === c.id ? " active" : ""}" data-id="${esc(c.id)}" data-sid="${esc(c.session_id)}">
          <div class="chat-list-main">
            <div class="chat-list-title">${esc(chatLabel(c))}</div>
            <div class="chat-list-sub">${esc(c.session_name || "run")} · ${c.message_count || 0} message${(c.message_count || 0) === 1 ? "" : "s"}${c.last_at ? ` · ${esc(fmtClock(c.last_at))}` : ""}</div>
          </div>
          <span class="muted">›</span>
        </div>`).join("");
      host.querySelectorAll(".chat-list-row").forEach((row) => row.addEventListener("click", () => {
        host.hidden = true;
        loadChat(row.dataset.id, { sid: row.dataset.sid });
      }));
    } catch (e) {
      host.innerHTML = `<div class="chat-list-empty error-text">${esc(e.message)}</div>`;
    }
  }

  function toggleChatHistory() {
    const host = $("#chat-list");
    const picker = $("#chat-picker");
    if (!host) return;
    host.hidden = !host.hidden;
    if (!host.hidden) {
      if (picker) picker.hidden = true;
      renderChatHistory();
    }
  }

  // "New chat" → which research run should this conversation connect to?
  async function openChatPicker() {
    const picker = $("#chat-picker");
    const history = $("#chat-list");
    if (!picker) return;
    if (history) history.hidden = true;
    picker.hidden = false;
    picker.innerHTML = `<div class="empty"><div class="spinner"></div></div>`;
    let sessions = state.sessions || [];
    if (!sessions.length) {
      try {
        const data = await api("/api/sessions");
        state.sessions = data.sessions || [];
        sessions = state.sessions;
      } catch (e) {
        picker.innerHTML = `<div class="empty error-text">${esc(e.message)}</div>`;
        return;
      }
    }
    picker.innerHTML = `
      <div class="panel-h"><h2 style="text-transform:none;letter-spacing:0">New chat</h2>
        <span class="muted" style="font-size:0.72rem">choose the research run it connects to</span></div>
      <div class="chat-pick-hint">The analyst answers from that run's whole record.</div>
      ${sessions.length ? sessions.map((s) => `
        <div class="chat-list-row" data-sid="${esc(s.id)}">
          <div class="chat-list-main">
            <div class="chat-list-title">${esc(s.name || "Untitled run")}</div>
            <div class="chat-list-sub">${esc(s.status || "")} · ${esc((s.marketplaces || []).join(", ") || "auto")} · ${esc(fmtClock(s.created_at))}</div>
          </div>
          <span class="muted">›</span>
        </div>`).join("") : `<div class="chat-list-empty">No research runs yet — start one from the Research tab.</div>`}
      <div class="row" style="justify-content:flex-end;margin-top:10px">
        <button class="btn small ghost" id="chat-pick-cancel">Cancel</button>
      </div>`;
    $("#chat-pick-cancel").addEventListener("click", () => { picker.hidden = true; });
    picker.querySelectorAll(".chat-list-row").forEach((row) => row.addEventListener("click", async () => {
      try {
        const data = await api("/api/chats", {
          method: "POST",
          body: JSON.stringify({ session_id: row.dataset.sid }),
        });
        picker.hidden = true;
        state.reportOpen = null;
        loadChat(data.chat.id, { sid: data.chat.session_id });
        renderChatHistory();
      } catch (e) {
        picker.insertAdjacentHTML("afterbegin", `<div class="chat-list-empty error-text">${esc(e.message)}</div>`);
      }
    }));
  }

  // ---------- talking to the analyst ---------------------------------------
  // A conversation is durable and belongs to one research run: the analyst
  // sees that run's whole record plus this thread's whole conversation on
  // every turn, so follow-ups keep their meaning and reopening a chat picks up
  // exactly where it stopped. Owner messages sit on the right, the analyst's
  // on the left, like any chat.
  // One chat turn: typed text, a voice note, or both together. Every send path
  // (the form's Send button and the voice recorder's send button) comes here.
  async function sendChatTurn(text, voice, attachments = []) {
    const chat = state.chat;
    if (!chat) return false;
    const input = $("#chat-input");
    const send = $("#chat-send");
    if (send.disabled) return false;
    const msg = String(text || "").trim();
    if (!msg && !voice && !attachments.length) return false;
    const meta = {};
    if (voice) meta.voice = { pending: true, duration_ms: voice.ms, waveform: voice.waveform };
    if (attachments.length) meta.images = attachments.map((a) => ({ pending: true, local_url: a.url }));
    const optimistic = { role: "owner", text: msg, created_at: new Date().toISOString(), meta };
    chat.messages.push(optimistic);
    renderChat();
    if (input) { input.value = ""; input.style.height = ""; }
    send.disabled = true;
    send.setAttribute("aria-busy", "true");
    const body = { message: msg };
    if (attachments.length) body.images = attachments.map((a) => a.dataUrl);
    if (voice) {
      body.audio_base64 = voice.b64;
      body.audio_format = "wav";
      body.audio_duration_ms = voice.ms;
      body.waveform = voice.waveform;
    }
    try {
      const data = await api(`/api/chats/${chat.chatId}`, {
        method: "POST",
        body: JSON.stringify(body),
      });
      if (Array.isArray(data.messages)) chat.messages = data.messages;
      // The first question names an untitled conversation; the header and
      // the history list both follow that name.
      if (data.chat) {
        chat.title = data.chat.title || chat.title;
        chat.sid = data.chat.session_id || chat.sid;
        chat.sessionName = data.chat.session_name || chat.sessionName;
        chat.rid = data.chat.report_id || chat.rid;
        const titleEl = $("#chat-title");
        if (titleEl) titleEl.textContent = chat.title || "Ask the analyst";
        const subEl = $("#chat-sub");
        if (subEl && chat.sessionName) subEl.textContent = `run: ${chat.sessionName}`;
      }
      // The analyst decided to go and look (or the message went to the
      // running session): open its monitor straight away.
      if (data.mini_session) chat.watchId = data.mini_session.id;
      if (data.delivered_to_mini_session) chat.watchId = data.delivered_to_mini_session;
      await refreshMinis();
      renderChat();
      await loadMiniDetail();
      return true;
    } catch (e) {
      // The server may have saved the owner's message before the model failed.
      try { await refreshChat(); } catch (err) { /* keep the optimistic thread */ }
      renderChat();
      appendChatError(e.message);
      return false;
    } finally {
      send.disabled = false;
      send.removeAttribute("aria-busy");
      if (input) input.focus();
    }
  }

  async function loadChat(chatId, opts = {}) {
    const log = $("#chat-log");
    const form = $("#chat-form");
    if (!log || !form || !chatId) return;
    form.classList.remove("hidden");
    chatVoiceTeardown();
    stopChatPolling();
    state.chat = {
      chatId, sid: opts.sid || "", rid: "", title: opts.reportTitle || "",
      messages: [], minis: [],
      watchId: null, detail: null, stepsKey: "",
      thoughts: new Map(), openThoughts: new Set(), hiddenWatches: new Set(),
      lastDone: new Set(),
      liveTimer: null, liveOn: false,
    };
    await refreshChat();
    form.onsubmit = async (ev) => {
      ev.preventDefault();
      const chat = state.chat;
      if (!chat) return;
      const input = $("#chat-input");
      const send = $("#chat-send");
      if (send.disabled) return;
      const text = String(input.value || "").trim();
      if (!text && !chatAttach.files.length && vn.state === "idle") return;
      if (vn.state !== "idle") {
        // A voice note is recording or paused: send it, with any typed text and images, together.
        await vnSend();
        return;
      }
      const atts = await collectChatAttachments();
      if (!atts) return;
      await sendChatTurn(text, null, atts);
    };
    startChatPolling();
  }

  function stopChatPolling() {
    if (state.chat && state.chat.timer) clearInterval(state.chat.timer);
    if (state.chat && state.chat.liveTimer) clearInterval(state.chat.liveTimer);
    if (state.chat) { state.chat.timer = null; state.chat.liveTimer = null; }
  }

  function startChatPolling() {
    const chat = state.chat;
    if (!chat) return;
    if (chat.timer) clearInterval(chat.timer);
    chat.timer = setInterval(() => {
      if (!state.chat || state.chat !== chat) { clearInterval(chat.timer); return; }
      refreshMinis().catch(() => {});
    }, 2000);
  }

  async function refreshChat() {
    const chat = state.chat;
    if (!chat) return;
    try {
      const q = chat.sid ? `?session_id=${encodeURIComponent(chat.sid)}` : "";
      const data = await api(`/api/chats/${chat.chatId}${q}`);
      if (!state.chat || state.chat !== chat) return;
      const info = data.chat || {};
      chat.sid = info.session_id || chat.sid;
      chat.rid = info.report_id || "";
      chat.title = info.title || chat.title;
      chat.sessionName = info.session_name || "";
      chat.messages = Array.isArray(info.messages) ? info.messages : [];
      chat.minis = Array.isArray(info.mini_sessions) ? info.mini_sessions : [];
      const titleEl = $("#chat-title");
      if (titleEl) titleEl.textContent = chat.title || "Ask the analyst";
      const subEl = $("#chat-sub");
      if (subEl) subEl.textContent = chat.sessionName ? `run: ${chat.sessionName}` : "answered from this run's whole record";
      for (const m of chat.minis) {
        if (m.status === "completed" || m.status === "failed" || m.status === "cancelled" || m.status === "interrupted") {
          chat.lastDone.add(m.id);
        }
      }
      renderChat();
    } catch (e) {
      if (state.chat === chat) appendChatError(e.message);
    }
  }

  // Poll the list every 2s; the watched (or running) session's steps every 2s
  // too, so the monitor moves while the model works — the same live view a
  // full research run gets.
  async function refreshMinis() {
    const chat = state.chat;
    if (!chat) return;
    const data = await api(`/api/chats/${chat.chatId}/mini-sessions`);
    if (!state.chat || state.chat !== chat) return;
    const before = new Map(chat.minis.map((m) => [m.id, m.status]));
    chat.minis = Array.isArray(data.mini_sessions) ? data.mini_sessions : [];
    const active = miniRunning();
    if (!chat.watchId && active && !chat.hiddenWatches.has(active.id)) chat.watchId = active.id;
    let finished = false;
    for (const m of chat.minis) {
      const was = before.get(m.id);
      if (was && was !== m.status && isFinalMini(m.status)) finished = true;
    }
    renderMiniStrip();
    if (chat.watchId) await loadMiniDetail();
    if (finished) await refreshChat();
  }

  function isFinalMini(status) {
    return ["completed", "failed", "cancelled", "interrupted"].includes(status);
  }

  function miniRunning() {
    const chat = state.chat;
    if (!chat) return null;
    return chat.minis.find((m) => m.status === "running" || m.status === "queued") || null;
  }

  function appendChatError(msg) {
    const log = $("#chat-log");
    if (!log) return;
    const err = document.createElement("div");
    err.className = "chat-row chat-ai";
    err.innerHTML = `<div class="chat-bubble error-text">${esc(msg)}</div>`;
    log.appendChild(err);
    scrollChat(log);
  }

  async function cancelMiniSession(miniId) {
    const chat = state.chat;
    if (!chat) return;
    try {
      await api(`/api/sessions/${chat.sid}/mini-sessions/${miniId}/cancel`, { method: "POST" });
      await refreshMinis();
      await loadMiniDetail();
    } catch (e) {
      appendChatError(e.message);
    }
  }

  function watchMini(miniId) {
    if (!state.chat) return;
    state.chat.hiddenWatches.delete(miniId);
    state.chat.watchId = miniId;
    state.chat.detail = null;
    state.chat.stepsKey = "";
    renderMiniStrip();
    renderMiniMonitor();
    loadMiniDetail().catch(() => {});
    const host = $("#mini-monitor");
    if (host) host.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  // The report conversation's monitor: the running (or last watched) mini
  // session, its step log, its result and — on tap — the reasoning behind any
  // step. The same idea as the session workspace's live view and thought feed.
  async function loadMiniDetail() {
    const chat = state.chat;
    if (!chat || !chat.watchId) return;
    const id = chat.watchId;
    let data;
    try {
      data = await api(`/api/sessions/${chat.sid}/mini-sessions/${id}`);
    } catch { return; }
    if (!state.chat || state.chat !== chat || chat.watchId !== id) return;
    chat.detail = data;
    renderMiniMonitor();
    const status = data.mini_session?.status;
    if ((status === "running" || status === "queued") && chat.liveOn) loadMiniFrame();
  }

  function renderMiniMonitor() {
    const host = $("#mini-monitor");
    const chat = state.chat;
    if (!host) return;
    const detail = chat && chat.detail;
    if (!chat || !detail) { host.hidden = true; return; }
    const mini = detail.mini_session;
    host.hidden = false;
    const running = mini.status === "running" || mini.status === "queued";
    host.className = `mini-monitor ${running ? "running" : mini.status}`;
    const head = $("#mm-head");
    head.innerHTML = `<span class="mini-dot"></span>`
      + `<span class="mm-title">${esc(mini.title || mini.goal)}</span>`
      + `<span class="chip">${esc(mini.status)}</span>`
      + (running ? `<button class="btn small ghost" type="button" id="mm-cancel">Cancel</button>` : "")
      + `<button class="btn small ${chat.liveOn ? "primary" : "ghost"}" type="button" id="mm-live">`
      + `${chat.liveOn ? "Hide live view" : "Live browser"}</button>`
      + `<button class="btn small ghost" type="button" id="mm-close">Close</button>`;
    const cancel = $("#mm-cancel");
    if (cancel) cancel.addEventListener("click", () => cancelMiniSession(mini.id));
    $("#mm-live").addEventListener("click", () => { setMiniLive(!chat.liveOn); renderMiniMonitor(); });
    $("#mm-close").addEventListener("click", () => {
      if (state.chat) {
        // Closing stays closed for THIS session: the poll must not pop the
        // monitor back open two seconds later.
        state.chat.hiddenWatches.add(mini.id);
        state.chat.watchId = null;
        state.chat.detail = null;
      }
      setMiniLive(false);
      host.hidden = true;
    });
    $("#mm-goal").textContent = mini.goal;
    $("#mm-img").classList.toggle("hidden", !chat.liveOn);
    renderMiniSteps();
  }

  function setMiniLive(on) {
    const chat = state.chat;
    if (!chat) return;
    chat.liveOn = !!on;
    if (chat.liveTimer) { clearInterval(chat.liveTimer); chat.liveTimer = null; }
    const img = $("#mm-img");
    if (chat.liveOn) {
      if (img) img.classList.remove("hidden");
      loadMiniFrame();
      chat.liveTimer = setInterval(loadMiniFrame, 2500);
    } else if (img) {
      img.classList.add("hidden");
      if (img.src) { URL.revokeObjectURL(img.src); img.removeAttribute("src"); }
    }
  }

  // A mini session drives the SAME browser as its research session, so the
  // full run's live-view endpoint shows exactly what it is looking at.
  async function loadMiniFrame() {
    const chat = state.chat;
    const img = $("#mm-img");
    if (!chat || !img || !chat.liveOn) return;
    try {
      const res = await fetch(`/api/sessions/${chat.sid}/live-view/frame`, { headers: authHeaders() });
      if (res.status !== 200) return;
      const blob = await res.blob();
      if (!state.chat || state.chat !== chat || !chat.liveOn) return;
      if (img.src) URL.revokeObjectURL(img.src);
      img.src = URL.createObjectURL(blob);
    } catch { /* no frame yet: the browser may still be opening */ }
  }

  function miniStepLabel(step) {
    const text = String(step.text || "");
    if (step.kind === "action") {
      const meta = step.meta || {};
      const summary = String(meta.summary || "").trim();
      const failed = String(meta.error || "").trim();
      return { title: text, sub: failed ? `failed: ${failed}` : summary, bad: !!failed };
    }
    if (step.kind === "owner") return { title: `You: ${text}`, sub: "", bad: false };
    if (step.kind === "answer") return { title: "Answered in the conversation", sub: "", bad: false };
    return { title: text, sub: "", bad: false };
  }

  function renderMiniSteps() {
    const chat = state.chat;
    const wrap = $("#mm-steps");
    if (!chat || !wrap) return;
    const steps = Array.isArray(chat.detail?.steps) ? chat.detail.steps : [];
    const key = steps.map((s) => `${s.id}:${s.kind}`).join("|")
      + `|${chat.detail?.mini_session?.status}`;
    if (key === chat.stepsKey) return;   // nothing new: keep open reasoning panels
    chat.stepsKey = key;
    wrap.innerHTML = "";
    if (!steps.length) {
      wrap.innerHTML = `<div class="muted mini-step-empty">Nothing yet — the analyst is reading the record before it acts.</div>`;
      return;
    }
    for (const step of steps) {
      const row = document.createElement("div");
      row.className = `mini-step ${step.kind}${(step.meta && step.meta.error) ? " bad" : ""}`;
      const label = miniStepLabel(step);
      row.innerHTML = `<div class="mini-step-top"><span class="mini-step-kind">${esc(step.kind)}</span>`
        + `<span class="mini-step-title">${esc(label.title)}</span>`
        + `<span class="mini-step-time">${esc(fmtClock(step.created_at))}</span></div>`
        + (label.sub ? `<div class="mini-step-sub${label.bad ? " error-text" : ""}">${esc(label.sub)}</div>` : "");
      const thoughtId = step.meta && step.meta.thought_id;
      if (thoughtId) row.appendChild(reasoningToggle(thoughtId));
      wrap.appendChild(row);
    }
    wrap.scrollTop = wrap.scrollHeight;
  }

  // "Reasoning" dropdown: the chain of thought behind one model call, fetched
  // on tap from the session's own thought store — the same owner-only feed the
  // session workspace shows.
  function reasoningToggle(thoughtId) {
    const id = Number(thoughtId);
    const chat = state.chat;
    const wrap = document.createElement("div");
    wrap.className = "reasoning";
    const open = !!(chat && chat.openThoughts.has(id));
    wrap.innerHTML = `<button type="button" class="reasoning-head" aria-expanded="${open ? "true" : "false"}">`
      + `<span class="reasoning-caret">▾</span> Reasoning</button>`
      + `<pre class="reasoning-body"${open ? "" : " hidden"}></pre>`;
    const btn = wrap.querySelector(".reasoning-head");
    const pre = wrap.querySelector(".reasoning-body");
    const paint = () => {
      const cached = state.chat && state.chat.thoughts.get(id);
      pre.textContent = cached?.detail ?? "Loading the model's reasoning…";
    };
    paint();
    btn.addEventListener("click", async () => {
      const c = state.chat;
      if (!c) return;
      if (c.openThoughts.has(id)) {
        c.openThoughts.delete(id);
        btn.setAttribute("aria-expanded", "false");
        pre.hidden = true;
        return;
      }
      c.openThoughts.add(id);
      btn.setAttribute("aria-expanded", "true");
      pre.hidden = false;
      if (c.thoughts.has(id)) { paint(); return; }
      try {
        const data = await api(`/api/sessions/${c.sid}/thoughts/${id}`);
        c.thoughts.set(id, data.thought || {});
        paint();
      } catch (e) {
        pre.textContent = `Reasoning unavailable: ${e.message}`;
      }
    });
    return wrap;
  }

  // Inline marker under the answer that started a mini session: the model's
  // own decision, not a prompt for the owner to approve.
  function miniStartedRow(mini) {
    const el = document.createElement("div");
    el.className = "chat-mini-started";
    el.innerHTML = `<span class="mini-dot"></span>`
      + `<span>Mini session started — <b>${esc(String(mini.goal || ""))}</b></span>`
      + `<button class="btn small ghost" type="button" data-act="watch">Watch</button>`;
    el.querySelector('[data-act="watch"]').addEventListener("click", () => watchMini(mini.id));
    return el;
  }

  // The strip above the input: which mini session is working right now.
  function renderMiniStrip() {
    const host = $("#chat-mini");
    const chat = state.chat;
    if (!host || !chat) return;
    const active = miniRunning();
    const input = $("#chat-input");
    const send = $("#chat-send");
    if (!active) {
      const last = chat.minis.find((m) => isFinalMini(m.status));
      host.className = "chat-mini";
      host.innerHTML = last
        ? `<span class="muted">Last mini session: ${esc(last.title || last.goal)} — ${esc(last.status)}</span>`
          + `<button class="btn small ghost" type="button" id="mini-last-watch">Watch</button>`
        : "";
      const watch = $("#mini-last-watch");
      if (watch) watch.addEventListener("click", () => watchMini(last.id));
      if (input) input.placeholder = "e.g. who exactly buys this, and what would make them choose a new book?";
      return;
    }
    host.className = "chat-mini running";
    host.innerHTML = `<span class="mini-dot"></span>`
      + `<span class="mini-goal"><strong>Mini session working:</strong> ${esc(active.goal)}</span>`
      + `<span class="chip">${esc(active.status)}</span>`
      + `<button class="btn small ghost" type="button" id="mini-watch">Watch</button>`
      + `<button class="btn small ghost" type="button" id="mini-cancel">Cancel</button>`;
    $("#mini-watch").addEventListener("click", () => watchMini(active.id));
    $("#mini-cancel").addEventListener("click", () => cancelMiniSession(active.id));
    if (input) input.placeholder = "Type to guide the mini session — it reads this on its next step…";
  }

  function scrollChat(log) {
    try { log.scrollTop = log.scrollHeight; } catch (e) { /* not scrollable */ }
  }

  function renderChat() {
    const log = $("#chat-log");
    const chat = state.chat;
    if (!log || !chat) return;
    try { closeReplyMenu(); } catch (e) { /* menu not built yet */ }
    log.innerHTML = "";
    if (!chat.messages.length) {
      log.innerHTML = `<div class="chat-empty">Ask anything about this research — the books, the numbers, the buyers, what to do next. It remembers the conversation.</div>`;
      renderMiniStrip();
      return;
    }
    for (const m of chat.messages) {
      const ai = m.role !== "owner";
      const meta = m.meta || {};
      const voice = !ai && meta.voice ? meta.voice : null;
      const row = document.createElement("div");
      row.className = `chat-row ${ai ? "chat-ai" : "chat-owner"}`;
      const stack = document.createElement("div");
      stack.className = "chat-stack";
      if (voice) {
        if (voice.pending) {
          const pending = document.createElement("div");
          pending.className = "chat-bubble vn-pending";
          const secs = voice.duration_ms ? ` · ${fmtElapsed(voice.duration_ms / 1000)}` : "";
          pending.textContent = `Voice note · sending…${secs}`;
          stack.appendChild(pending);
        } else {
          stack.appendChild(buildVoiceWrap(m));
        }
      }
      if (!ai && Array.isArray(meta.images) && meta.images.length) {
        stack.appendChild(buildChatImages(m));
      }
      const text = String(m.text || "");
      if (!voice || text) {
        const bubble = document.createElement("div");
        bubble.className = "chat-bubble";
        if (ai) {
          bubble.innerHTML = mdToHtml(text);
        } else {
          bubble.innerHTML = esc(text).replace(/\n/g, "<br>");
        }
        stack.appendChild(bubble);
        // Long-press (or right-click) an analyst reply for Copy / Listen /
        // Download transcript.
        if (ai && m.id) {
          bubble.classList.add("ai-reply");
          bindReplyPress(bubble, m);
        }
      }
      // The answer that decided to go and look: a marker, not a card.
      if (meta.mini_session && meta.mini_session.id) {
        stack.appendChild(miniStartedRow(meta.mini_session));
      }
      // The answer a mini session posted back into the thread.
      if (meta.mini_session_id) {
        const done = document.createElement("div");
        done.className = "chat-mini-result";
        done.innerHTML = `<span class="mini-dot"></span><span>From a mini session</span>`;
        stack.appendChild(done);
      }
      // The chain of thought behind this answer, on tap.
      if (ai && meta.thought_id) stack.appendChild(reasoningToggle(meta.thought_id));
      row.appendChild(stack);
      log.appendChild(row);
    }
    renderMiniStrip();
    scrollChat(log);
  }

  // ---------- spoken research reports ----------
  // Listen and Download audio on the full report use the same DeepInfra voice
  // as analyst replies; the server stores the MP3 after the first generation.
  const reportSpeech = { audio: null, url: "", key: "", busy: "", notify: null };

  function reportSpeechUrl(sid, rid) {
    return `/api/sessions/${encodeURIComponent(sid)}/reports/${encodeURIComponent(rid)}/speech`;
  }
  function reportSpeechState(key) {
    if (reportSpeech.busy === key) return "generating";
    if (reportSpeech.key === key) return "playing";
    return "idle";
  }
  function reportSpeechNotify(key) {
    const fn = reportSpeech.notify;
    if (fn) { try { fn(key, reportSpeechState(key)); } catch (e) { /* ignore */ } }
  }
  function reportSpeechStop() {
    const p = reportSpeech;
    const prevKey = p.key;
    if (p.audio) { try { p.audio.onended = null; p.audio.onerror = null; p.audio.pause(); } catch (e) { /* ignore */ } }
    if (p.url) { try { URL.revokeObjectURL(p.url); } catch (e) { /* ignore */ } }
    p.audio = null; p.url = ""; p.key = "";
    if (prevKey) reportSpeechNotify(prevKey);
  }
  async function reportSpeechListen(sid, rid, notify) {
    const key = `${sid}:${rid}`;
    reportSpeech.notify = notify;
    if (reportSpeech.key === key) { reportSpeechStop(); return; }
    if (reportSpeech.busy === key) return;
    reportSpeechStop();
    reportSpeech.busy = key;
    reportSpeechNotify(key);
    try {
      await api(reportSpeechUrl(sid, rid), { method: "POST" });
      const res = await fetch(reportSpeechUrl(sid, rid), { headers: authHeaders() });
      if (!res.ok) {
        let detail = res.statusText;
        try { detail = (await res.json()).detail ?? detail; } catch {}
        throw new Error(detail || "could not load the audio");
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      reportSpeech.busy = "";
      const audio = new Audio(url);
      reportSpeech.audio = audio; reportSpeech.url = url; reportSpeech.key = key;
      audio.onended = () => { if (reportSpeech.audio === audio) reportSpeechStop(); };
      audio.onerror = () => {
        if (reportSpeech.audio === audio) reportSpeechStop();
        toast("Could not play the voice audio");
      };
      reportSpeechNotify(key);
      try {
        await audio.play();
      } catch (err) {
        toast("Could not play the audio: " + (err.message || "playback blocked"));
        if (reportSpeech.audio === audio) reportSpeechStop();
      }
    } catch (e) {
      reportSpeech.busy = "";
      reportSpeechNotify(key);
      toast(e.message || "Could not generate the audio");
    }
  }
  async function reportSpeechDownload(sid, rid) {
    await api(reportSpeechUrl(sid, rid), { method: "POST" });
    const res = await fetch(`${reportSpeechUrl(sid, rid)}?download=1`, { headers: authHeaders() });
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail ?? detail; } catch {}
      throw new Error(detail || "could not download the audio");
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `research-report-${rid}.mp3`;
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => { try { URL.revokeObjectURL(url); } catch (e) { /* ignore */ } }, 30000);
  }

  // ---------- long-press menu on an analyst reply ----------
  // Copy the whole reply, Listen to it (spoken by DeepInfra's
  // XiaomiMiMo/MiMo-V2.5-tts-voicedesign; the server stores the MP3 after the
  // first generation and replays it), or Download transcript for that MP3.
  const replyMenu = { el: null, key: "", cleanup: null };
  const replySpeech = { audio: null, url: "", key: "", busy: "", notify: null };

  function replySpeechKey(chat, msg) { return `${chat.chatId}:${msg.id}`; }
  function replySpeechUrl(chatId, id) {
    return `/api/chats/${encodeURIComponent(chatId)}/messages/${encodeURIComponent(id)}/speech`;
  }

  function replySpeechState(key) {
    if (replySpeech.busy === key) return "generating";
    if (replySpeech.key === key) return "playing";
    return "idle";
  }

  function replySpeechNotify(key) {
    const fn = replySpeech.notify;
    if (fn) { try { fn(key, replySpeechState(key)); } catch (e) { /* ignore */ } }
  }

  function replySpeechStop() {
    const p = replySpeech;
    const prevKey = p.key;
    if (p.audio) { try { p.audio.onended = null; p.audio.onerror = null; p.audio.pause(); } catch (e) { /* ignore */ } }
    if (p.url) { try { URL.revokeObjectURL(p.url); } catch (e) { /* ignore */ } }
    p.audio = null; p.url = ""; p.key = "";
    if (prevKey) replySpeechNotify(prevKey);
  }

  async function replySpeechListen(chat, msg, notify) {
    const key = replySpeechKey(chat, msg);
    replySpeech.notify = notify;
    if (replySpeech.key === key) { replySpeechStop(); return; }
    if (replySpeech.busy === key) return;
    replySpeechStop();
    replySpeech.busy = key;
    replySpeechNotify(key);
    try {
      // POST generates on the first tap, then returns the stored MP3.
      await api(replySpeechUrl(chat.chatId, msg.id), { method: "POST" });
      const res = await fetch(replySpeechUrl(chat.chatId, msg.id), { headers: authHeaders() });
      if (!res.ok) {
        let detail = res.statusText;
        try { detail = (await res.json()).detail ?? detail; } catch {}
        throw new Error(detail || "could not load the audio");
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      replySpeech.busy = "";
      const audio = new Audio(url);
      replySpeech.audio = audio; replySpeech.url = url; replySpeech.key = key;
      audio.onended = () => { if (replySpeech.audio === audio) replySpeechStop(); };
      audio.onerror = () => {
        if (replySpeech.audio === audio) replySpeechStop();
        toast("Could not play the voice audio");
      };
      replySpeechNotify(key);
      try {
        await audio.play();
      } catch (err) {
        toast("Could not play the audio: " + (err.message || "playback blocked"));
        if (replySpeech.audio === audio) replySpeechStop();
      }
    } catch (e) {
      replySpeech.busy = "";
      replySpeechNotify(key);
      toast(e.message || "Could not generate the audio");
    }
  }

  async function replySpeechDownload(chat, msg) {
    await api(replySpeechUrl(chat.chatId, msg.id), { method: "POST" });
    const res = await fetch(`/api/chats/${encodeURIComponent(chat.chatId)}/messages/${encodeURIComponent(msg.id)}/speech?download=1`, { headers: authHeaders() });
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail ?? detail; } catch {}
      throw new Error(detail || "could not download the audio");
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `analyst-reply-${msg.id}.mp3`;
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => { try { URL.revokeObjectURL(url); } catch (e) { /* ignore */ } }, 30000);
  }

  function closeReplyMenu() {
    const el = replyMenu.el;
    if (!el) return;
    if (replyMenu.cleanup) { try { replyMenu.cleanup(); } catch (e) { /* ignore */ } }
    replyMenu.cleanup = null;
    try { el.remove(); } catch (e) { /* ignore */ }
    replyMenu.el = null;
    replyMenu.key = "";
    replySpeech.notify = null;
  }

  function openReplyMenu(msg, bubble, x, y) {
    const chat = state.chat;
    if (!chat || !msg || !msg.id) return;
    const key = replySpeechKey(chat, msg);
    // Already open for this reply (e.g. Android fires contextmenu right after
    // the long-press timer): keep it open instead of toggling it shut.
    if (replyMenu.el && replyMenu.key === key) return;
    closeReplyMenu();
    const el = document.createElement("div");
    el.className = "reply-menu";
    el.setAttribute("role", "menu");
    el.setAttribute("aria-label", "Reply actions");
    el.innerHTML = `
      <button type="button" role="menuitem" data-act="copy">
        <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
        <span class="reply-menu-label">Copy</span>
      </button>
      <button type="button" role="menuitem" data-act="listen">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M11 5 6 9H2v6h4l5 4z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9 9 0 0 1 0 13"/></svg>
        <span class="reply-menu-label">Listen</span>
      </button>
      <button type="button" role="menuitem" data-act="download">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v12M7 10l5 5 5-5M4 21h16"/></svg>
        <span class="reply-menu-label">Download transcript</span>
      </button>`;
    document.body.appendChild(el);
    // Near the press point, kept inside the screen.
    const pad = 8;
    const r = el.getBoundingClientRect();
    const left = Math.max(pad, Math.min(x - r.width / 2, window.innerWidth - r.width - pad));
    let top = y - r.height - 14;
    if (top < pad) top = Math.min(window.innerHeight - r.height - pad, y + 14);
    el.style.left = `${Math.round(left)}px`;
    el.style.top = `${Math.round(Math.max(pad, top))}px`;
    replyMenu.el = el;
    replyMenu.key = key;

    const listenBtn = el.querySelector('[data-act="listen"]');
    const listenLabel = listenBtn.querySelector(".reply-menu-label");
    const dlBtn = el.querySelector('[data-act="download"]');
    const dlLabel = dlBtn.querySelector(".reply-menu-label");
    const paintListen = (k, st) => {
      if (!el.isConnected || k !== key) return;
      listenBtn.disabled = st === "generating";
      listenLabel.textContent = st === "generating" ? "Generating…" : st === "playing" ? "Playing — tap to stop" : "Listen";
      listenBtn.classList.toggle("on", st === "playing");
    };
    paintListen(key, replySpeechState(key));
    el.querySelector('[data-act="copy"]').addEventListener("click", () => {
      const text = String(bubble.innerText || "").trim();
      copyText(text, "Reply");
      closeReplyMenu();
    });
    listenBtn.addEventListener("click", () => { void replySpeechListen(chat, msg, paintListen); });
    dlBtn.addEventListener("click", async () => {
      if (dlBtn.disabled) return;
      dlBtn.disabled = true;
      dlLabel.textContent = "Preparing…";
      try {
        await replySpeechDownload(chat, msg);
        if (el.isConnected) { dlLabel.textContent = "Downloaded"; toast("Voice download started"); }
      } catch (e) {
        if (el.isConnected) { dlBtn.disabled = false; dlLabel.textContent = "Download transcript"; }
        toast(e.message || "Could not download the audio");
      }
    });

    // Dismiss on outside tap, Escape or scroll. The press that opened the menu
    // must not close it, so the outside guard arms on a short delay.
    let armed = false;
    const outside = (ev) => {
      if (!armed) return;
      if (el.contains(ev.target)) return;
      closeReplyMenu();
    };
    const onKey = (ev) => { if (ev.key === "Escape") closeReplyMenu(); };
    const onScroll = () => { if (armed) closeReplyMenu(); };
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("touchstart", outside, true);
    document.addEventListener("keydown", onKey, true);
    document.addEventListener("scroll", onScroll, true);
    window.addEventListener("resize", onScroll);
    replyMenu.cleanup = () => {
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("touchstart", outside, true);
      document.removeEventListener("keydown", onKey, true);
      document.removeEventListener("scroll", onScroll, true);
      window.removeEventListener("resize", onScroll);
    };
    setTimeout(() => { armed = true; }, 80);
  }

  function bindReplyPress(bubble, msg) {
    let timer = null, sx = 0, sy = 0, suppressClick = false;
    const clear = () => { if (timer) { clearTimeout(timer); timer = null; } };
    bubble.addEventListener("touchstart", (ev) => {
      if (ev.touches.length !== 1) return;
      suppressClick = false;
      const t = ev.touches[0];
      sx = t.clientX; sy = t.clientY;
      clear();
      timer = setTimeout(() => {
        timer = null;
        suppressClick = true;
        try { if (navigator.vibrate) navigator.vibrate(12); } catch (e) { /* ignore */ }
        openReplyMenu(msg, bubble, sx, sy);
      }, 500);
    }, { passive: true });
    bubble.addEventListener("touchmove", (ev) => {
      if (!timer) return;
      const t = ev.touches[0];
      if (Math.abs(t.clientX - sx) > 10 || Math.abs(t.clientY - sy) > 10) clear();
    }, { passive: true });
    bubble.addEventListener("touchend", clear);
    bubble.addEventListener("touchcancel", clear);
    bubble.addEventListener("click", (ev) => {
      if (suppressClick) { suppressClick = false; ev.preventDefault(); ev.stopPropagation(); }
    }, true);
    bubble.addEventListener("contextmenu", (ev) => {
      ev.preventDefault();
      openReplyMenu(msg, bubble, ev.clientX, ev.clientY);
    });
  }

  // ---------- follow-up run (continues the WHOLE previous session) ----------
  // The new run inherits the previous session's complete record — report,
  // verified and rejected candidates, measured keywords/categories,
  // competitors, its own notes and reasoning excerpts and its operational
  // trace — not just the keywords. The owner may add a brief and/or reference
  // images, or add nothing at all and simply let it continue.
  async function loadFollowupButton(sid) {
    const host = $("#rep-followup");
    if (!host) return;
    // A run from another account (owner monitoring User 1) is read-only here:
    // a follow-up would be created FOR that account from the owner's session.
    if (me.role === "owner" && !state.sessions.some((s) => s.id === sid)) {
      host.innerHTML = "";
      return;
    }
    // The button exists even with an empty adjacency ledger: continuing a run
    // is about the run's record, not about one section of it.
    host.innerHTML = `<button class="btn small primary" id="rep-followup-btn">Start follow-up research</button>`;
    $("#rep-followup-btn").addEventListener("click", () => openFollowupDialog(sid));
  }

  function followupFiles(input) {
    const files = Array.from(input?.files || []);
    return files.filter((f) => /^image\//.test(f.type)).slice(0, 4);
  }

  async function openFollowupDialog(sid) {
    const root = $("#modal-root");
    const src = state.sessions.find((s) => s.id === sid);
    let digest = "its complete record";
    let threads = [];
    try {
      const preview = await api(`/api/sessions/${sid}/continuation`);
      if (preview?.digest) digest = preview.digest;
      threads = preview?.open_threads || [];
    } catch { /* the dialog still works without the preview */ }
    root.innerHTML = `
      <div class="modal-veil">
        <div class="modal fu-modal">
          <h3>Start follow-up research</h3>
          <p>Continues <b>${esc(src?.name || "this session")}</b> with its full
            record — ${esc(digest)}. Add instructions, attach images, or add
            nothing and let it continue where it left off.</p>
          ${threads.length ? `<p class="muted" style="font-size:0.78rem">Open threads it will pick up: ${esc(threads.slice(0, 6).join(" · "))}</p>` : ""}
          <div class="field">
            <label for="fu-prompt">New instructions <span class="muted">(optional)</span></label>
            <textarea id="fu-prompt" rows="4" placeholder="e.g. Go deeper on the grief niche for UK readers and price the top three titles…"></textarea>
          </div>
          <div class="field">
            <span class="field-label">Reference images <span class="muted">(optional)</span></span>
            <div class="row">
              <button type="button" id="fu-add-img" class="btn small ghost">+ Add image</button>
              <span class="muted" style="font-size:0.76rem" id="fu-img-count"></span>
            </div>
            <input type="file" id="fu-images" accept="image/png,image/jpeg,image/webp,image/gif" multiple class="hidden">
          </div>
          <div class="row fu-actions">
            <button class="btn ghost" data-a="cancel">Cancel</button>
            <button class="btn ghost" data-a="bare">Continue without new instructions</button>
            <button class="btn primary" data-a="start">Start follow-up</button>
          </div>
        </div>
      </div>`;
    const $m = (sel) => root.querySelector(sel);
    const files = [];
    const imgInput = $m("#fu-images");
    $m("#fu-add-img").addEventListener("click", () => imgInput.click());
    imgInput.addEventListener("change", () => {
      files.splice(0, files.length, ...followupFiles(imgInput));
      $m("#fu-img-count").textContent = files.length ? `${files.length} attached` : "";
    });
    const close = () => { root.innerHTML = ""; };
    root.querySelectorAll("[data-a]").forEach((b) => b.addEventListener("click", async () => {
      const action = b.dataset.a;
      if (action === "cancel") { close(); return; }
      const typed = action === "bare" ? "" : ($m("#fu-prompt").value || "").trim();
      const imgs = action === "bare" ? [] : files;
      root.querySelectorAll("button").forEach((x) => { x.disabled = true; });
      try {
        await startFollowup(sid, { prompt: typed, images: imgs });
        close();
      } catch (e) {
        toast(e.message);
        root.querySelectorAll("button").forEach((x) => { x.disabled = false; });
      }
    }));
  }

  async function startFollowup(sid, { prompt = "", images = [] } = {}) {
    const { session } = await api(`/api/sessions/${sid}/follow-up`, {
      method: "POST",
      body: JSON.stringify({ prompt, has_images: images.length > 0 }),
    });
    for (const f of images) {
      const fd = new FormData();
      fd.append("file", f);
      const up = await fetch(`/api/sessions/${session.id}/uploads`, {
        method: "POST", headers: authHeaders(), body: fd,
      });
      if (!up.ok) {
        let detail = up.statusText;
        try { detail = (await up.json()).detail ?? detail; } catch {}
        throw new Error(`Reference image upload failed: ${detail}`);
      }
    }
    await refreshSessions();
    await openSession(session.id, "research");
    await sessionAction("start");
    toast(prompt || images.length
      ? "Follow-up research started with your new input"
      : "Follow-up research started from the previous run's record");
  }

  // The server bounds its own PDF work (EXPORT_DEADLINE_SECONDS = 320s); this
  // sits just above it, so the owner gets the SERVER's reason rather than a
  // generic client abort. Together they mean an export can never leave a
  // spinner running forever.
  const EXPORT_TIMEOUT_MS = 335000;
  const DOWNLOAD_TIMEOUT_MS = 120000;

  // Run `make(signal)` with a hard deadline. An aborted request becomes a
  // clear message instead of a promise that never settles.
  async function withTimeout(make, ms, message) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), ms);
    try {
      return await make(ctrl.signal);
    } catch (e) {
      if (ctrl.signal.aborted) throw new Error(message);
      throw e;
    } finally {
      clearTimeout(timer);
    }
  }

  // A working spinner: the label counts seconds, so a long export is visibly
  // alive. Returns the restore function the caller runs in `finally`.
  function busyButton(btn, label) {
    const original = btn.textContent;
    btn.disabled = true;
    const started = Date.now();
    const paint = () => {
      const secs = Math.round((Date.now() - started) / 1000);
      btn.innerHTML = `<span class="spinner"></span> ${label}${secs >= 3 ? ` ${secs}s` : ""}`;
    };
    paint();
    const timer = setInterval(paint, 1000);
    return () => {
      clearInterval(timer);
      btn.disabled = false;
      btn.textContent = original;
    };
  }

  // Authenticated file download: fetch WITH the header token, then hand the
  // browser a blob URL. A plain <a href> download depends on the HttpOnly
  // cookie being present AND on the browser honouring `download` for a
  // programmatic click — on a phone that silently does nothing, which is how
  // "export" can report success while no file ever arrives.
  async function downloadArtifact(url, filename, timeoutMs = DOWNLOAD_TIMEOUT_MS) {
    const res = await withTimeout(
      (signal) => fetch(url, { headers: authHeaders(), signal }),
      timeoutMs,
      "The file download timed out — check your connection and try again.",
    );
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail ?? detail; } catch {}
      throw new Error(detail);
    }
    const href = URL.createObjectURL(await res.blob());
    const a = document.createElement("a");
    a.href = href;
    a.download = filename || "download";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(href), 60000);
  }

  async function exportAllPdf(sid, btn) {
    // Default: every report of this session in ONE combined PDF. Ticking
    // "separate" opts into one PDF per report.
    const separate = btn.closest(".spread")?.querySelector(".rep-pdf-separate")?.checked === true;
    const done = busyButton(btn, "Rendering…");
    try {
      const res = await withTimeout(
        (signal) => api(`/api/sessions/${sid}/reports/export-pdf`, {
          method: "POST",
          body: JSON.stringify({ separate }),
          signal,
        }),
        EXPORT_TIMEOUT_MS,
        "The export timed out before the server finished. Try again — if it "
          + "keeps failing, download the report as markdown instead.",
      );
      for (const p of res.pdfs || []) {
        await downloadArtifact(
          `/api/sessions/${sid}/artifacts/${p.pdf.id}/file`,
          p.pdf.path ? p.pdf.path.split("/").pop() : "report.pdf",
        );
      }
      toast(separate
        ? `${(res.pdfs || []).length} PDF(s) exported — one per report`
        : "Combined PDF exported — every report in one 6×9 file");
    } catch (e) {
      toast(e.message);
    } finally {
      done();
    }
  }

  async function exportPdf(sid, rid) {
    const btn = $("#rep-pdf");
    const done = busyButton(btn, "Rendering…");
    try {
      const res = await withTimeout(
        (signal) => api(`/api/sessions/${sid}/reports/${rid}/export-pdf`, {
          method: "POST",
          signal,
        }),
        EXPORT_TIMEOUT_MS,
        "The export timed out before the server finished. Try again — if it "
          + "keeps failing, download the report as markdown instead.",
      );
      await downloadArtifact(
        `/api/sessions/${sid}/artifacts/${res.pdf.id}/file`,
        res.pdf.path ? res.pdf.path.split("/").pop() : "report.pdf",
      );
      toast("PDF exported — 6×9 report saved to your device");
    } catch (e) {
      toast(e.message);
    } finally {
      done();
    }
  }

  // ---------- start research ----------
  function bindStartResearch() {
    $$("#mode-row .mode-btn").forEach((b) => b.addEventListener("click", () => {
      $$("#mode-row .mode-btn").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      state.mode = b.dataset.mode;
      const wrap = $("#f-prompt-wrap"), ta = $("#ns-prompt");
      const adsWrap = $("#f-ads-wrap");
      if (adsWrap) adsWrap.classList.toggle("hidden", state.mode !== "ads");
      if (state.mode === "prompt") {
        wrap.classList.remove("hidden"); $("#ns-prompt-label").textContent = "Research brief";
        ta.placeholder = "e.g. Low-content journals for competitive swimmers recovering from injury…";
        ta.rows = 5;
      } else if (state.mode === "keywords") {
        wrap.classList.remove("hidden"); $("#ns-prompt-label").textContent = "Keywords, ideas, rough concepts";
        ta.placeholder = "grief journal, estate planner, first marathon…";
        ta.rows = 3;
      } else if (state.mode === "ads") {
        // The ASIN IS the brief; the textarea takes optional owner notes.
        wrap.classList.remove("hidden"); $("#ns-prompt-label").textContent = "Notes for the agent (optional)";
        ta.placeholder = "e.g. focus on UK marketplace; the book is a workbook, not a trade book…";
        ta.rows = 2;
      } else {
        wrap.classList.add("hidden");
      }
      // Voice notes belong to the Directed brief only.
      const briefBox = $("#brief-vn-box");
      if (briefBox) briefBox.classList.toggle("hidden", state.mode !== "prompt");
      if (state.mode !== "prompt" && briefVn.state !== "idle") briefVnReset();
      $("#ns-create-label").textContent =
        state.mode === "auto" ? "Start Autonomous Discovery"
          : state.mode === "ads" ? "Start Ads Research" : "Start Research";
    }));

    bindBriefVoice();
    $("#ns-add-img").addEventListener("click", () => $("#ns-images").click());
    $("#ns-images").addEventListener("change", () => {
      for (const f of $("#ns-images").files) {
        if (state.images.length >= 6) break;
        state.images.push(f);
      }
      $("#ns-images").value = "";
      renderImgThumbs();
    });
    $("#ns-create").addEventListener("click", createSession);
  }

  function renderImgThumbs() {
    const row = $("#ns-img-row");
    row.innerHTML = "";
    state.images.forEach((f, i) => {
      const d = document.createElement("div");
      d.className = "img-thumb";
      const img = document.createElement("img");
      img.src = URL.createObjectURL(f);
      img.onload = () => URL.revokeObjectURL(img.src);
      const x = document.createElement("button");
      x.textContent = "×";
      x.addEventListener("click", () => { state.images.splice(i, 1); renderImgThumbs(); });
      d.appendChild(img); d.appendChild(x);
      row.appendChild(d);
    });
    $("#ns-img-count").textContent = state.images.length ? `${state.images.length} attached` : "";
  }

  async function createSession() {
    const btn = $("#ns-create");
    const prompt = $("#ns-prompt").value.trim();
    if (state.mode === "prompt" && !prompt && briefVn.state === "idle") {
      toast("Enter a research brief or record a voice note first"); return;
    }
    if (state.mode === "keywords" && !prompt && !state.images.length) { toast("Add keywords or a reference image"); return; }
    const asin = state.mode === "ads" ? ($("#ns-asin").value || "").trim() : "";
    const minKeywords = state.mode === "ads" ? Number($("#ns-min-kw").value || 0) : 0;
    if (state.mode === "ads") {
      if (!asin) { toast("Enter the book's ASIN (or paste its Amazon URL)"); return; }
      if (!Number.isFinite(minKeywords) || minKeywords < 1) {
        toast("Set the minimum number of verified keywords (at least 1)");
        return;
      }
    }
    btn.disabled = true;
    try {
      // Directed briefs can carry a voice note, typed text, images, or all
      // three. The server transcribes the voice note into the brief text.
      let voice = null;
      if (state.mode === "prompt") {
        voice = await briefVoicePayload();
        if (!prompt && !voice) { toast("Enter a research brief or record a voice note first"); return; }
      }
      const { session } = await api("/api/sessions", {
        method: "POST",
        body: JSON.stringify({
          mode: state.mode,
          prompt: state.mode === "auto" ? "" : prompt,
          objective: $("#ns-objective").value.trim(),
          marketplaces: $("#ns-marketplaces").value.split(",").map((s) => s.trim()).filter(Boolean),
          has_images: state.images.length > 0,
          asin,
          min_keywords: minKeywords,
          ...(voice || {}),
        }),
      });
      for (const f of state.images) {
        const fd = new FormData();
        fd.append("file", f);
        const up = await fetch(`/api/sessions/${session.id}/uploads`, { method: "POST", headers: authHeaders(), body: fd });
        if (!up.ok) {
          // Never start research silently missing its reference images —
          // surface the failure and leave the inputs intact for a retry.
          let detail = up.statusText;
          try { detail = (await up.json()).detail ?? detail; } catch {}
          throw new Error(`Reference image upload failed: ${detail}`);
        }
      }
      state.images = []; renderImgThumbs();
      briefVnReset();
      $("#ns-prompt").value = ""; $("#ns-objective").value = ""; $("#ns-marketplaces").value = "";
      if ($("#ns-asin")) $("#ns-asin").value = "";
      await refreshSessions();
      await openSession(session.id, "research");
      sessionAction("start");
    } catch (e) { toast(e.message); }
    finally { btn.disabled = false; }
  }

  // ---------- interactive remote browser (sign-in / KDSpy setup) ----------
  const rb = {
    session: null, timer: null, pollTimer: null, busy: false, signedInNotified: false,
    zoom: 1,
    // owner = the shared research browser; user1 = User 1's isolated profile.
    scope: "owner",
  };

  const RB_HINT_DEFAULT = "Tap to click · swipe to scroll · pinch or ＋/− to zoom";

  function rbShow(session, scope = "owner") {
    rb.session = session;
    rb.scope = scope === "user1" ? "user1" : "owner";
    rb.signedInNotified = false;
    $("#rbrowser").classList.remove("hidden");
    document.body.style.overflow = "hidden";
    $("#rb-url").textContent = session?.url || "—";
    $("#rb-hint").textContent = session?.purpose === "amazon_signin"
      ? "Root domain — find and tap the site's own Sign in link · swipe to scroll, pinch or ＋/− to zoom"
      : RB_HINT_DEFAULT;
    // A fresh session starts at 100% with the frame at its top-left.
    rb.zoom = 1;
    const rimg = $("#rb-frame");
    rimg.style.width = "";
    rimg.style.maxHeight = "";
    $("#rb-zoom-pct").textContent = "100%";
    $("#rb-frame-wrap").scrollLeft = 0;
    $("#rb-frame-wrap").scrollTop = 0;
    renderRbTabs();
    if (!rb.timer) rb.timer = setInterval(rbTick, 1200);
    rbTick();
  }

  // Tabs the SITE opened (target=_blank) — kdspy.com's Login opens its
  // member form in a new tab; without a switcher it sits there invisible.
  function renderRbTabs() {
    const wrap = $("#rb-tabs");
    const tabs = rb.session?.tabs || [];
    if (tabs.length <= 1) { wrap.classList.add("hidden"); wrap.innerHTML = ""; return; }
    wrap.classList.remove("hidden");
    wrap.innerHTML = tabs.map((u, i) =>
      `<button class="rb-tab ${i === (rb.session?.active_tab ?? 0) ? "active" : ""}" data-i="${i}">${esc(shortHost(u, i))}</button>`).join("");
    wrap.querySelectorAll(".rb-tab").forEach((b) =>
      b.addEventListener("click", async () => {
        const { session } = await api("/api/browser/interactive/action", {
          method: "POST",
          body: JSON.stringify({
            action: "switch_tab", args: { index: +b.dataset.i }, scope: rb.scope,
          }),
        });
        rb.session = session;
        renderRbTabs();
        rbTick();
      }));
  }

  function shortHost(u, i) {
    try { return `Tab ${i + 1} · ${new URL(u).hostname.replace(/^www\./, "")}`; }
    catch { return `Tab ${i + 1}`; }
  }

  function rbHide() {
    rb.session = null;
    $("#rbrowser").classList.add("hidden");
    document.body.style.overflow = "";
    clearInterval(rb.timer); rb.timer = null;
    clearInterval(rb.pollTimer); rb.pollTimer = null;
  }

  async function rbTick() {
    if (!rb.session || rb.busy) return;
    rb.busy = true;
    try {
      const res = await fetch(`/api/browser/interactive/frame?scope=${rb.scope}`, { headers: authHeaders() });
      if (res.ok) {
        const { frame } = await res.json();
        const img = $("#rb-frame");
        img.src = "data:image/jpeg;base64," + frame;
        img.classList.remove("hidden");
        $("#rb-off").classList.add("hidden");
      } else {
        $("#rb-frame").classList.add("hidden");
        $("#rb-off").classList.remove("hidden");
        $("#rb-off").textContent = res.status === 404 ? "Remote browser is off." : "Reconnecting…";
      }
      // Refresh TTL + URL from state endpoint (cheap, no image).
      const st = await fetch(`/api/browser/interactive/state?scope=${rb.scope}`, { headers: authHeaders() }).then((r) => r.json()).catch(() => null);
      if (st?.session) {
        const prevTabCount = rb.session?.tabs?.length ?? 0;
        rb.session = st.session;
        // The server retires a session whose pages died (a KDSpy install
        // relaunches the browser and closes every open tab). Close the
        // overlay instead of streaming "Remote browser is off." until the
        // TTL runs out.
        if (st.session.status && st.session.status !== "open") {
          if (st.session.status === "expired") toast("Interactive session ended");
          rbDone();
          return;
        }
        $("#rb-url").textContent = st.session.url || "—";
        if ((st.session.tabs?.length ?? 0) !== prevTabCount) renderRbTabs();
        const secs = st.session.seconds_remaining ?? 0;
        $("#rb-timer-t").textContent = fmtElapsed(secs) + " left";
        if (secs <= 0) { toast("Interactive session expired"); rbDone(); }
        // Live sign-in progress: while an Amazon sign-in runs, say what the
        // page is doing; the moment the server sees the marketplace page
        // (durable state flips to confirmed) confirm it — before the owner
        // closes the overlay, not only on the next Settings refresh.
        if (st.session.purpose === "amazon_signin") {
          try {
            // Durable status vocabulary: the auth store persists "authenticated"
            // (AUTH_CONFIRMED) — compare against that, never "confirmed".
            const az = await api("/api/browser/auth/amazon");
            if (az.auth?.status === "authenticated") {
              if (!rb.signedInNotified) {
                rb.signedInNotified = true;
                $("#rb-hint").textContent = "✓ Signed in — session saved. You can close now.";
                toast("Amazon signed in — saved to the persistent profile");
              }
            } else {
              $("#rb-hint").textContent = "Tap the site's own Sign in link to begin (captcha/OTP if asked) · swipe to scroll, pinch or ＋/− to zoom. Detected automatically when done.";
            }
          } catch {}
        } else {
          // Non-signin purposes always show the plain usage hint.
          $("#rb-hint").textContent = RB_HINT_DEFAULT;
        }
      } else {
        rbDone();
      }
    } catch {} finally { rb.busy = false; }
  }

  async function rbAct(action, args) {
    if (!rb.session) return;
    try {
      const data = await api("/api/browser/interactive/action", {
        method: "POST", body: JSON.stringify({ action, args, scope: rb.scope }),
      });
      rb.session = data.session;
      $("#rb-url").textContent = data.session.url || "—";
      renderRbTabs();
      rbTick();
    } catch (e) {
      toast(e.message);
      if (String(e.message).includes("expired") || String(e.message).includes("no open")) rbDone();
    }
  }

  // Immediate visual acknowledgment between tap and the next streamed frame.
  function rbFlash(clientX, clientY) {
    const img = $("#rb-frame");
    const wrap = $("#rb-frame-wrap");
    const r = img.getBoundingClientRect();
    const wr = wrap.getBoundingClientRect();
    const d = document.createElement("div");
    d.className = "rb-tap";
    // The wrap scrolls when zoomed: place through its scroll origin too.
    d.style.left = `${clientX - wr.left + wrap.scrollLeft}px`;
    d.style.top = `${clientY - wr.top + wrap.scrollTop}px`;
    wrap.appendChild(d);
    setTimeout(() => d.remove(), 420);
  }

  async function rbDone() {
    if (!rb.session) { rbHide(); return; }
    const id = rb.session.id;
    rbHide();
    void id;
    try { await api("/api/browser/interactive/complete", { method: "POST", body: JSON.stringify({ outcome: "completed", scope: rb.scope }) }); } catch {}
    refreshSettings();
  }

  // ---------- zoom: full-PC pages watched on a phone screen ----------
  const RB_ZOOM_STEPS = [0.5, 0.75, 1, 1.5, 2, 3, 4];

  function rbApplyZoom(z, anchorX, anchorY) {
    const img = $("#rb-frame"), wrap = $("#rb-frame-wrap");
    z = Math.max(RB_ZOOM_STEPS[0], Math.min(RB_ZOOM_STEPS[RB_ZOOM_STEPS.length - 1], z));
    const wr = wrap.getBoundingClientRect();
    if (anchorX == null) {
      anchorX = wr.left + wr.width / 2;
      anchorY = wr.top + wr.height / 2;
    }
    // Keep the image point under the anchor pinned while the scale changes.
    const before = img.getBoundingClientRect();
    const contentX = anchorX - before.left;
    const contentY = anchorY - before.top;
    const ratio = rb.zoom ? z / rb.zoom : 1;
    rb.zoom = z;
    img.style.width = (100 * z) + "%";
    img.style.maxHeight = z > 1 ? "none" : "100%";
    const after = img.getBoundingClientRect();
    wrap.scrollLeft += (after.left + contentX * ratio) - anchorX;
    wrap.scrollTop += (after.top + contentY * ratio) - anchorY;
    $("#rb-zoom-pct").textContent = Math.round(z * 100) + "%";
  }

  function rbStepZoom(dir) {
    const steps = RB_ZOOM_STEPS;
    const target = dir > 0
      ? steps.find((s) => s > rb.zoom + 1e-6)
      : [...steps].reverse().find((s) => s < rb.zoom - 1e-6);
    if (target != null) rbApplyZoom(target);
  }

  function rbBind() {
    $("#rb-back").addEventListener("click", rbDone);
    // The control pill is DRAGGABLE so it never sits on top of the spot the
    // owner wants to tap (it starts over Amazon's account/sign-in links).
    // A real drag (≥8px) suppresses the pill's buttons on release.
    const pill = $("#rb-zoom"), stage = $("#rb-stage");
    let pillDrag = null, pillDragMoved = false;
    const suppressIfDragged = (fn) => () => { if (!pillDragMoved) fn(); };
    $("#rb-zoom-in").addEventListener("click", suppressIfDragged(() => rbStepZoom(1)));
    $("#rb-zoom-out").addEventListener("click", suppressIfDragged(() => rbStepZoom(-1)));
    // Page up/down: scroll the REMOTE page (works at any zoom — at common
    // zoom levels the frame itself has no vertical overflow, so dragging
    // alone can never reach content below the fold).
    $("#rb-page-up").addEventListener("click", suppressIfDragged(() => rbAct("scroll", { dy: -500 })));
    $("#rb-page-down").addEventListener("click", suppressIfDragged(() => rbAct("scroll", { dy: 500 })));
    // Ctrl/⌘+wheel zooms the viewer; a plain wheel scrolls the zoomed frame.
    $("#rb-frame").addEventListener("wheel", (e) => {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      rbApplyZoom(rb.zoom * (e.deltaY < 0 ? 1.15 : 1 / 1.15), e.clientX, e.clientY);
    }, { passive: false });
    const pillMove = (e) => {
      if (!pillDrag) return;
      if (!pillDragMoved &&
          Math.hypot(e.clientX - pillDrag.x0, e.clientY - pillDrag.y0) > 8) {
        pillDragMoved = true;
      }
      if (!pillDragMoved) return;
      const sr = pillDrag.sr;
      const pw = pill.offsetWidth, ph = pill.offsetHeight;
      const left = Math.max(0, Math.min(e.clientX - pillDrag.dx - sr.left, sr.width - pw));
      const top = Math.max(0, Math.min(e.clientY - pillDrag.dy - sr.top, sr.height - ph));
      pill.style.left = `${left}px`;
      pill.style.top = `${top}px`;
    };
    const pillRelease = () => {
      pillDrag = null;
      window.removeEventListener("pointermove", pillMove);
      window.removeEventListener("pointerup", pillRelease);
      window.removeEventListener("pointercancel", pillRelease);
    };
    pill.addEventListener("pointerdown", (e) => {
      if (!e.isPrimary) return;
      pillDragMoved = false;
      // Pin the pill's current spot as explicit left/top (it starts
      // right-anchored) so the drag can override the anchor cleanly.
      const pr = pill.getBoundingClientRect(), sr = stage.getBoundingClientRect();
      pill.style.left = `${pr.left - sr.left}px`;
      pill.style.top = `${pr.top - sr.top}px`;
      pill.style.right = "auto";
      pillDrag = { dx: e.clientX - pr.left, dy: e.clientY - pr.top, sr,
                   x0: e.clientX, y0: e.clientY };
      // Window-level move/up: touch pointers are implicitly captured to the
      // pill and mouse drags keep tracking outside it — WITHOUT explicit
      // capture, so a plain tap still fires its button's click.
      window.addEventListener("pointermove", pillMove);
      window.addEventListener("pointerup", pillRelease);
      window.addEventListener("pointercancel", pillRelease);
    });
    pill.addEventListener("contextmenu", (e) => e.preventDefault());
    // Tap-to-click on the live frame: phone px → 1440×900 page px.
    // object-fit: contain letterboxes the JPEG inside the element box; only
    // the rendered image area accepts taps, and coordinates scale through the
    // actual drawn rect — otherwise landscape taps land far off-target.
    const img = $("#rb-frame");
    let lastTapAt = 0, lastTapX = -1, lastTapY = -1;
    const doClick = (clientX, clientY) => {
      const r = img.getBoundingClientRect();
      const natW = img.naturalWidth || 1440, natH = img.naturalHeight || 900;
      const scale = Math.min(r.width / natW, r.height / natH);
      const drawW = natW * scale, drawH = natH * scale;
      const offX = (r.width - drawW) / 2, offY = (r.height - drawH) / 2;
      const px = clientX - r.left - offX, py = clientY - r.top - offY;
      if (px < 0 || py < 0 || px > drawW || py > drawH) return; // letterbox tap
      rbFlash(clientX, clientY);
      rbAct("click", { x: Math.round(px / scale), y: Math.round(py / scale) });
    };
    // One pointer path: pointerup fires for touch AND mouse, replacing the
    // legacy click/touchend pair that double-fired and raced a 30ms de-dupe.
    // Any real movement (swipe, pan, pinch) is NOT a tap: never turn the
    // end of a gesture into a stray click on the page.
    // DECLARED HERE, before every reader/writer: an undeclared assignment
    // throws ReferenceError under this file's "use strict", which killed the
    // pointerup handler (taps did nothing) AND aborted rbBind() itself, taking
    // the touch gestures and everything bound after it down with it.
    let gestureMoved = false;
    let downX = 0, downY = 0;
    img.addEventListener("pointerdown", (e) => {
      if (!e.isPrimary) return;
      gestureMoved = false;
      downX = e.clientX; downY = e.clientY;
    });
    img.addEventListener("pointermove", (e) => {
      if (e.pointerType === "mouse" && e.buttons === 0) return;
      if (Math.hypot(e.clientX - downX, e.clientY - downY) > 14) gestureMoved = true;
    });
    img.addEventListener("pointerup", (e) => {
      if (!e.isPrimary) return;
      e.preventDefault();
      if (gestureMoved) { gestureMoved = false; return; }
      const now = Date.now();
      const sameSpot = Math.abs(e.clientX - lastTapX) < 28 && Math.abs(e.clientY - lastTapY) < 28;
      // Same spot within 350ms = accidental double-fire (synthetic click after
      // touch), NOT a second intentional tap — deliberate double-taps pass.
      if (now - lastTapAt < 350 && sameSpot) return;
      lastTapAt = now; lastTapX = e.clientX; lastTapY = e.clientY;
      doClick(e.clientX, e.clientY);
    });
    $("#rb-send").addEventListener("click", () => {
      const v = $("#rb-text").value;
      if (!v) return;
      rbAct("type", { text: v });
      $("#rb-text").value = "";
    });
    $("#rb-text").addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); $("#rb-send").click(); }
    });
    $("#rb-key").addEventListener("click", () => {
      const v = prompt("Key to send (e.g. Enter, Tab, Backspace, a, 1):");
      if (v) rbAct("key", { key: v });
    });
    $$("#rbrowser .rb-key-row button").forEach((b) =>
      b.addEventListener("click", () => rbAct("key", { key: b.dataset.key })));
    // Gestures: tap → click; one-finger swipe → remote scroll at 100%
    // (batched per 120ms so a long flick is ONE round-trip instead of a
    // storm competing with frame polling) or local pan while zoomed;
    // two-finger pinch → zoom around the pinch midpoint.
    let touchY = null, touchX = null, lastScrollAt = 0, pendingDy = 0;
    let pinch = null;
    gestureMoved = false;  // (declared above — reset for the touch path)
    img.addEventListener("touchstart", (e) => {
      gestureMoved = false;
      if (e.touches.length === 2) {
        const [a, b] = e.touches;
        pinch = {
          d: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1,
          z: rb.zoom,
          midX: (a.clientX + b.clientX) / 2,
          midY: (a.clientY + b.clientY) / 2,
        };
        touchY = null; touchX = null;
        return;
      }
      touchY = e.touches[0].clientY;
      touchX = e.touches[0].clientX;
    }, { passive: true });
    img.addEventListener("touchmove", (e) => {
      if (pinch && e.touches.length === 2) {
        const [a, b] = e.touches;
        const d = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1;
        const midX = (a.clientX + b.clientX) / 2;
        const midY = (a.clientY + b.clientY) / 2;
        const wrap = $("#rb-frame-wrap");
        // Two-finger drag PANS the zoomed frame with the fingers — left,
        // right, up, down — so nothing stays cut off at any zoom level.
        wrap.scrollLeft -= midX - pinch.midX;
        wrap.scrollTop -= midY - pinch.midY;
        // …and the pinch scales around the live midpoint, keeping the
        // content that was under the fingers under them.
        rbApplyZoom(pinch.z * (d / pinch.d), midX, midY);
        pinch.midX = midX; pinch.midY = midY;
        gestureMoved = true;
        return;
      }
      if (touchY === null || e.touches.length !== 1) return;
      const x = e.touches[0].clientX, y = e.touches[0].clientY;
      if (Math.abs(x - (touchX ?? x)) + Math.abs(y - touchY) > 14) gestureMoved = true;
      if (rb.zoom > 1) {
        // Zoomed: horizontal drag pans the frame locally. Vertical drag
        // pans locally while the frame has room, then CONTINUES as a remote
        // page scroll — at common zoom levels the frame has no vertical
        // overflow at all, so chaining is the only way a swipe can reach
        // content below the fold.
        const wrap = $("#rb-frame-wrap");
        wrap.scrollLeft -= x - (touchX ?? x);
        const finger = touchY - y; // >0: finger moved up → reveal lower
        const maxTop = Math.max(0, wrap.scrollHeight - wrap.clientHeight);
        const before = wrap.scrollTop;
        wrap.scrollTop = Math.max(0, Math.min(before + finger, maxTop));
        const leftover = finger - (wrap.scrollTop - before);
        if (Math.abs(leftover) > 0.5) {
          // Screen px → page px through the current zoom scale so the page
          // moves at finger speed.
          const r = img.getBoundingClientRect();
          const natW = img.naturalWidth || r.width;
          const sc = (r.width / natW) || 1;
          pendingDy += leftover / sc;
          const now = Date.now();
          if (Math.abs(pendingDy) > 24 && now - lastScrollAt >= 120) {
            rbAct("scroll", { dy: Math.round(pendingDy) });
            pendingDy = 0;
            lastScrollAt = now;
          }
        }
        touchX = x; touchY = y;
        return;
      }
      pendingDy += touchY - y;
      touchX = x; touchY = y;
      const now = Date.now();
      if (Math.abs(pendingDy) > 24 && now - lastScrollAt >= 120) {
        rbAct("scroll", { dy: Math.round(pendingDy * 2) });
        pendingDy = 0;
        lastScrollAt = now;
      }
    }, { passive: true });
    img.addEventListener("touchend", (e) => {
      if (e.touches.length < 2) pinch = null;
      if (e.touches.length === 0) {
        touchY = null; touchX = null;
      } else {
        // A finger remains after a pinch lifts: re-anchor it, or the next
        // pan would jump by the stale pre-pinch delta.
        touchY = e.touches[0].clientY;
        touchX = e.touches[0].clientX;
      }
    }, { passive: true });
  }

  async function openInteractive(purpose, marketplace, scope = "owner") {
    try {
      const data = await api("/api/browser/interactive/start", {
        method: "POST",
        body: JSON.stringify({ purpose, marketplace: marketplace || "us", scope }),
      });
      rbShow(data.session, scope);
    } catch (e) { toast(e.message); }
  }

  // ---------- settings ----------
  async function refreshSettings() {
    try {
      // Owner-only state. User 1's account never calls these (the backend
      // refuses them anyway): their Settings shows no KDSpy Pro login or note.
      const isOwner = me.role === "owner";
      const [az, kd, bs] = isOwner
        ? await Promise.all([
          api("/api/browser/auth/amazon").catch(() => null),
          api("/api/browser/extensions/kdspy").catch(() => null),
          api("/api/browser/extensions/book-scout").catch(() => null),
        ])
        : [null, null, null];
      const setChip = (id, ok, warn) => {
        const c = $(id);
        c.textContent = ok ? "ready" : warn ? "attention" : "—";
        c.className = `chip ${ok ? "completed" : warn ? "paused" : ""}`;
      };
      // Seven differentiated Sign-in buttons — one per marketplace, each
      // labeled with its base domain. Served by the catalog endpoint so the
      // frontend can never drift from the real domains.
      const mktByCode = {};
      // The Amazon session lives in the OWNER's browser profile; User 1 must
      // never be offered a button into it (nor the KDSpy controls below).
      if (isOwner) {
        try {
          const opts = await api("/api/browser/auth/amazon/signin-options");
          const list = opts.options || [];
          list.forEach((o) => { mktByCode[o.code] = o.domain; });
          const wrap = $("#set-amazon-signins");
          wrap.innerHTML = list.map((o) =>
            `<button class="btn small signin-mkt" data-mkt="${esc(o.code)}" title="Sign in to ${esc(o.name)}">${esc(o.domain)}</button>`
          ).join("");
          wrap.querySelectorAll(".signin-mkt").forEach((b) =>
            b.addEventListener("click", () => openInteractive("amazon_signin", b.dataset.mkt)));
        } catch {}
      }
      if (az) {
        const ok = az.auth?.status === "authenticated";
        // Where the owner actually signed in (marker survives later walls).
        const signedCode = az.auth?.detail?.signed_in_marketplace
          || (ok ? az.auth?.detail?.marketplace : "") || "";
        const signedDomain = mktByCode[signedCode] || "";
        $("#set-amazon-state").textContent =
          ok ? (signedDomain
            ? `Signed in on ${signedDomain} — sessions are per-domain; sign in on any store you research`
            : "Signed in — persistent profile active") :
          az.auth?.status ? `Status: ${az.auth.status}` : "Not signed in yet";
        setChip("#set-amazon-chip", ok, !!az.auth?.status && !ok);
      }
      if (kd) {
        const st = kd.extension?.status;
        const ok = st === "validated" || st === "installed";
        $("#set-kdspy-state").textContent =
          st === "validated" ? `Loaded in browser${kd.extension.version ? ` · v${kd.extension.version}` : ""}` :
          st === "installed" ? "Installed — loads on next browser launch" :
          st === "failed" ? `Problem: ${kd.extension.detail?.error || kd.extension.detail?.reason || "invalid extension"}` :
          "Not installed yet";
        setChip("#set-kdspy-chip", ok, !!st && !ok);
        // Keep the HTML label (“Install from Web Store”) — only the suffix
        // changes once the extension is present. Never clobber the handler's
        // primary action wording here.
        const kdBtn = $("#set-kdspy-open");
        if (!kdBtn.disabled) kdBtn.textContent = ok ? "Update" : "Install from Web Store";
        // Firefox add-on (loads natively on the camoufox engine).
        const fx = kd.firefox_addon || {};
        const fxOk = fx.status === "validated" || fx.status === "installed";
        $("#set-kdspy-fx-state").textContent =
          fx.status === "validated" ? `Loaded in browser${fx.version ? ` · v${fx.version}` : ""}` :
          fx.status === "installed" ? "Installed — loads on next browser launch" :
          fx.status === "failed" ? `Problem: ${fx.detail?.error || fx.detail?.reason || "invalid add-on"}` :
          "Not installed — upload the KDSpy XPI";
        setChip("#set-kdspy-fx-chip", fxOk, !!fx.status && !fxOk);
        // Engine note: on camoufox the Chromium MV3 build cannot load; the
        // Firefox add-on is the supported path there.
        const note = $("#set-kdspy-engine-note");
        if (kd.engine === "camoufox" && !fxOk) {
          note.hidden = false;
          note.textContent = "Chromium MV3 build can't run on this engine — use the Firefox add-on below.";
        } else if (kd.engine === "camoufox" && fxOk) {
          note.hidden = false;
          note.textContent = "Firefox add-on active for research — no Chromium needed.";
        } else {
          note.hidden = true;
        }
        // The primary install button follows the engine: camoufox fetches the
        // Firefox add-on from Mozilla Add-ons (one tap, like the Web Store
        // path on chromium); the sign-in browser opens after either.
        kdBtn.dataset.engine = kd.engine || "camoufox";
        if (kd.engine === "camoufox" && !fxOk && !kdBtn.textContent.startsWith("Install Firefox")) {
          kdBtn.textContent = "Install Firefox Add-on";
        } else if (kd.engine !== "camoufox" && kdBtn.textContent.startsWith("Install Firefox")) {
          kdBtn.textContent = "Install from Web Store";
        }
      }
      if (bs) {
        const st = bs.firefox_addon?.status || bs.extension?.status;
        const ok = st === "validated" || st === "installed";
        const v = bs.firefox_addon?.version || bs.extension?.version;
        $("#set-bs-state").textContent =
          st === "validated" ? `Loaded in browser${v ? ` · v${v}` : ""} — BSR appears on search results` :
          st === "installed" ? "Installed — loads on next browser launch" :
          st === "failed" ? `Problem: ${bs.firefox_addon?.detail?.error || "invalid add-on"}` :
          "Optional — BSR capture works without it (each result's product page is read directly)";
        setChip("#set-bs-chip", ok, !!st && !ok);
        const btn = $("#set-bs-install");
        if (!btn.disabled) btn.textContent = ok ? "Update add-on" : "Install add-on";
      }
      try {
        const sys = await api("/api/system");
        const mOk = !!sys.model?.api_key_set;
        $("#set-model-state").textContent = mOk
          ? `${sys.model.model} ready${sys.model.vision ? " · vision on" : ""}`
          : "API key missing — add MODEL_API_KEY in the environment";
        setChip("#set-model-chip", mOk, !mOk);
      } catch {}
    } catch {}
    try {
      const m = await api("/api/methodology");
      $("#set-version").textContent = `${m.title || "9-phase methodology"} · Resurrección`;
    } catch {}
    if (me.role === "owner") loadMonitor();
  }

  // ---------- owner-only: monitored User 1 activity ----------
  // Every run with its initial prompt/mode, token spend and reports, between
  // any two dates. User 1 never sees or calls this.
  async function loadMonitor() {
    if (me.role !== "owner") return;
    const qs = new URLSearchParams();
    const from = $("#mon-from")?.value || "";
    const to = $("#mon-to")?.value || "";
    if (from) qs.set("from", from);
    if (to) qs.set("to", to);
    const list = $("#mon-list");
    if (!list) return;
    try {
      const data = await api(`/api/owner/runs?${qs.toString()}`);
      const s = data.summary || {};
      $("#mon-runs").textContent = s.runs ?? 0;
      $("#mon-tokens").textContent = Number(s.tokens || 0).toLocaleString();
      $("#mon-cost").textContent = `$${Number(s.cost_usd || 0).toFixed(4)}`;
      $("#mon-range-note").textContent =
        `${s.runs || 0} run(s) · ${s.model_calls || 0} model calls · `
        + (from || to
          ? `from ${from || "the beginning"} to ${to || "now"}`
          : "all time");
      const runs = data.runs || [];
      list.innerHTML = runs.map((r) => {
        const u = r.usage || {};
        const tokens = Number(u.prompt_tokens || 0) + Number(u.completion_tokens || 0);
        const prompt = r.initial_prompt
          || (r.mode === "auto" ? "(autonomous run — no brief given)" : "(no brief)");
        const reports = (r.reports || []).map((rep) =>
          `<button class="btn small ghost mon-rep" data-sid="${esc(r.id)}" data-rid="${esc(rep.id)}" data-title="${esc(rep.title)}">${esc(String(rep.title || "Report").slice(0, 42))}</button>`
        ).join("");
        return `<div class="mon-run">
          <div class="mon-top"><span class="mon-name">${esc(r.name)}</span>${statusChip(r.status)}</div>
          <div class="mon-meta">${esc(PHASE_LABEL[r.phase] || r.phase)} · ${esc(r.mode)} · ${esc(fmtClock(r.created_at))} · ${fmtElapsed(r.elapsed_seconds)} · ${tokens.toLocaleString()} tok${Number(u.cost_usd || 0) > 0 ? ` · $${Number(u.cost_usd).toFixed(4)}` : ""}</div>
          <details><summary>Initial prompt</summary><pre>${esc(prompt)}</pre></details>
          ${reports ? `<div class="mon-reports">${reports}</div>` : `<div class="muted" style="font-size:0.72rem;margin-top:6px">No reports yet</div>`}
        </div>`;
      }).join("") || `<p class="muted" style="font-size:0.8rem;margin:10px 0 0">No runs in this range.</p>`;
      list.querySelectorAll(".mon-rep").forEach((b) =>
        b.addEventListener("click", () => {
          setView("reports");
          openReport(b.dataset.sid, b.dataset.rid, b.dataset.title);
        }));
    } catch (e) {
      list.innerHTML = `<p class="error-text" style="font-size:0.8rem">${esc(e.message)}</p>`;
    }
  }

  function bindMonitor() {
    $("#mon-apply").addEventListener("click", loadMonitor);
    $("#mon-reset").addEventListener("click", () => {
      $("#mon-from").value = "";
      $("#mon-to").value = "";
      loadMonitor();
    });
  }

  // ---------- Scrivy Book Scout: install + live verification ----------
  // The add-on is the only honest source of BSR on a search results page, so
  // the settings row offers a one-tap AMO install and a button that actually
  // opens a search in the real browser and reports what the add-on rendered.
  function bindBookScout() {
    const note = $("#set-bs-note");
    const say = (msg) => { note.hidden = !msg; note.textContent = msg || ""; };

    $("#set-bs-install").addEventListener("click", async () => {
      const btn = $("#set-bs-install");
      const label = btn.textContent;
      btn.disabled = true;
      btn.innerHTML = '<span class="spinner"></span> Fetching…';
      say("Installing Scrivy Book Scout from the bundled package…");
      try {
        const res = await fetch("/api/browser/extensions/book-scout/install-bundled", {
          method: "POST", headers: authHeaders(),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || res.statusText);
        say(`Installed${data.manifest?.version ? ` v${data.manifest.version}` : ""} — the browser restarts to load it.`);
        await refreshSettings();
      } catch (err) {
        say("");
        toast(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = label;
      }
    });

    $("#set-bs-verify").addEventListener("click", async () => {
      const btn = $("#set-bs-verify");
      const label = btn.textContent;
      btn.disabled = true;
      btn.innerHTML = '<span class="spinner"></span> Checking…';
      say("Opening a real Amazon book search in the browser — this takes a minute…");
      try {
        const res = await fetch("/api/browser/extensions/book-scout/verify", {
          method: "POST", headers: { ...authHeaders(), "Content-Type": "application/json" },
          body: JSON.stringify({ query: "grief memoir" }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || res.statusText);
        const c = data.counts || {};
        const niche = (data.niche || []).slice(0, 4)
          .map((s) => `${s.label} ${s.value}`).join(" · ");
        const first = (data.sample || [])[0];
        const via = data.source === "addon" ? "add-on" : "product pages (no add-on needed)";
        say(`Live via ${via}: ${c.with_bsr}/${c.badges} results carry a BSR`
          + (first ? ` — first: ${first.bsr} on ${first.asin}${first.category ? ` (${first.category})` : ""}` : "")
          + (niche ? ` · ${niche}` : ""));
      } catch (err) {
        say(`Verification failed: ${err.message}`);
      } finally {
        btn.disabled = false;
        btn.textContent = label;
      }
    });
  }

  function bindKdspyUpload() {
    const installStatus = $("#kdspy-upload-status");
    const status = (msg) => { installStatus.textContent = msg; };

    // Primary: one-tap install — engine-aware. On camoufox the Firefox
    // add-on comes from Mozilla Add-ons; on chromium the MV3 build comes
    // from the Chrome Web Store. Both then open the sign-in browser.
    $("#set-kdspy-open").addEventListener("click", async () => {
      const btn = $("#set-kdspy-open");
      const label = btn.textContent;
      const onCamoufox = (btn.dataset.engine || "camoufox") === "camoufox";
      const url = onCamoufox
        ? "/api/browser/extensions/kdspy/install-amo"
        : "/api/browser/extensions/kdspy/install-store";
      btn.disabled = true;
      btn.innerHTML = '<span class="spinner"></span> Fetching…';
      status(onCamoufox
        ? "Downloading KDSpy Firefox add-on from Mozilla Add-ons…"
        : "Downloading KDSpy from the Chrome Web Store…");
      try {
        const res = await fetch(url, {
          method: "POST", headers: authHeaders(),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || res.statusText);
        status("");
        await finishInstall(onCamoufox
          ? `KDSpy Firefox add-on ${data.manifest?.version || ""}`.trim()
          : `KDSpy ${data.manifest?.version || ""}`.trim());
      } catch (err) {
        status("");
        toast(err.message);
        // Network problems (e.g. no egress) — reveal the manual fallback row.
        $("#kdspy-upload-row").hidden = false;
      } finally {
        btn.disabled = false;
        btn.textContent = label;
      }
    });

    $("#kdspy-pick-zip").addEventListener("click", () => $("#kdspy-zip-input").click());
    $("#kdspy-pick-files").addEventListener("click", () => $("#kdspy-files-input").click());
    $("#kdspy-pick-xpi").addEventListener("click", () => $("#kdspy-xpi-input").click());

    // KDSpy Firefox add-on (XPI) — the engine-native path on camoufox.
    $("#kdspy-xpi-input").addEventListener("change", async (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      status(`Uploading ${f.name}…`);
      const fd = new FormData();
      fd.append("file", f);
      try {
        const res = await fetch("/api/browser/extensions/kdspy/install-xpi", {
          method: "POST", headers: authHeaders(), body: fd,
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || res.statusText);
        await finishInstall(`KDSpy Firefox add-on ${data.manifest?.version || ""}`.trim());
      } catch (err) { status(""); toast(err.message); }
      finally { e.target.value = ""; }
    });

    async function finishInstall(label) {
      status(label + " installed. Relaunching browser…");
      await refreshSettings();
      status(label + " installed.");
      toast("KDSpy installed — opening setup browser");
      openInteractive("kdspy_setup");
    }

    $("#kdspy-zip-input").addEventListener("change", async (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      status(`Uploading ${f.name}…`);
      const fd = new FormData();
      fd.append("file", f);
      try {
        const res = await fetch("/api/browser/extensions/kdspy/install", {
          method: "POST", headers: authHeaders(), body: fd,
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || res.statusText);
        await finishInstall(`KDSpy ${data.manifest?.version || ""}`.trim());
      } catch (err) { status(""); toast(err.message); }
      finally { e.target.value = ""; }
    });

    $("#kdspy-files-input").addEventListener("change", async (e) => {
      const files = Array.from(e.target.files || []);
      if (!files.length) return;
      status(`Uploading ${files.length} files…`);
      const fd = new FormData();
      let paths = "";
      for (const f of files) {
        fd.append("files", f);
        // webkitdirectory-relative path when available, else bare name.
        const rel = f.webkitRelativePath || f.name;
        paths += rel + "\n";
      }
      fd.append("paths", paths);
      try {
        const res = await fetch("/api/browser/extensions/kdspy/install-files", {
          method: "POST", headers: authHeaders(), body: fd,
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || res.statusText);
        await finishInstall(`KDSpy ${data.manifest?.version || ""}`.trim());
      } catch (err) { status(""); toast(err.message); }
      finally { e.target.value = ""; }
    });
  }

  // ---------- login ----------
  function bindAuth() {
    // Eye at the end of the password field: tap to read what you typed (or
    // are typing), tap again to hide it.
    const eye = $("#login-pw-eye");
    if (eye) eye.addEventListener("click", () => {
      const input = $("#login-password");
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      eye.setAttribute("aria-pressed", show ? "true" : "false");
      eye.setAttribute("aria-label", show ? "Hide password" : "Show password");
      eye.title = show ? "Hide password" : "Show password";
      input.focus();
    });
    $("#login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const err = $("#login-error");
      err.hidden = true;
      try {
        const data = await api("/api/auth/login", {
          method: "POST",
          isLogin: true,
          body: JSON.stringify({ username: $("#login-username").value, password: $("#login-password").value }),
        });
        localStorage.setItem(TOKEN_KEY, data.token);
        // The account decides which surfaces exist (owner vs User 1).
        await loadMe();
        showApp();
      } catch (ex) { err.textContent = ex.message; err.hidden = false; }
    });
    $("#logout-btn").addEventListener("click", async () => {
      try { await api("/api/auth/logout", { method: "POST" }); } catch {}
      localStorage.removeItem(TOKEN_KEY);
      state.current = null; state.sessions = []; state.liveSessionId = null;
      me.username = "";
      showLogin();
      $("#login-password").value = "";
    });
  }

  // ---------- chat voice notes (record, pause, send, replay) ----------
  // The owner can record a voice note instead of typing, type instead, or send
  // both together. The browser records, converts to 16 kHz mono WAV (PCM16),
  // and sends it with the chat turn; the server stores it so the bubble in the
  // thread can replay it later. The UI follows the four states: Recording,
  // Paused, Sent and Playing.
  const VN_RATE = 16000;
  const VN_BARS = 22;
  const VN_WAVE_BASE = [
    0.28, 0.42, 0.36, 0.62, 0.5, 0.78, 0.58, 0.95, 0.68, 0.82, 0.5,
    0.9, 0.72, 0.55, 0.84, 0.6, 0.38, 0.66, 0.44, 0.32, 0.4, 0.26,
  ];
  const VN_ICON = {
    play: '<svg viewBox="0 0 24 24" class="vn-icon-fill"><path d="M8 5.2v13.6L19.4 12z"/></svg>',
    pause: '<svg viewBox="0 0 24 24" class="vn-icon-fill"><rect x="6.5" y="5" width="3.8" height="14" rx="1.6"/><rect x="13.7" y="5" width="3.8" height="14" rx="1.6"/></svg>',
    mic: '<svg viewBox="0 0 24 24" class="vn-icon-stroke"><rect x="9" y="2.8" width="6" height="11" rx="3"/><path d="M5.2 11.2a6.8 6.8 0 0 0 13.6 0M12 18v3.2"/></svg>',
    send: '<svg viewBox="0 0 24 24" class="vn-icon-fill"><path d="M3.3 11.3 20.4 3.9c.75-.33 1.5.42 1.17 1.17l-7.4 17.1c-.33.76-1.4.72-1.68-.07l-2.13-6.1-6.1-2.13c-.78-.28-.82-1.35-.07-1.68z"/></svg>',
    bars: '<svg viewBox="0 0 24 24" class="vn-icon-fill"><rect x="3.5" y="9" width="2.6" height="8" rx="1.3"/><rect x="8" y="5.5" width="2.6" height="14" rx="1.3"/><rect x="12.5" y="3" width="2.6" height="18" rx="1.3"/><rect x="17" y="7" width="2.6" height="11" rx="1.3"/></svg>',
    checkCircle: '<svg viewBox="0 0 24 24" class="vn-icon-stroke"><circle cx="12" cy="12" r="8.6"/><path d="m8.2 12.4 2.7 2.7 4.9-5.4"/></svg>',
    check: '<svg viewBox="0 0 24 24" class="vn-icon-stroke"><path d="M2.6 12.6 6.8 16.8 12.3 10"/><path d="M10.6 14.8 14 18.2 21 9.6"/></svg>',
  };

  function vnSetIcon(el, name) {
    if (!el) return;
    if (el.dataset.ic === name) return;
    el.dataset.ic = name;
    el.innerHTML = VN_ICON[name] || "";
  }

  // One playback at a time across the whole chat screen. key is "rec" for the
  // recorder preview or "msg-<id>" for a sent voice note.
  const vp = { key: null, audio: null, url: null, raf: 0, rate: 1, onEnd: null, loading: false, t: 0 };
  const vnUrls = new Map();

  function vpStop() {
    if (vp.raf) { cancelAnimationFrame(vp.raf); vp.raf = 0; }
    if (vp.audio) { try { vp.audio.pause(); } catch (e) { /* already stopped */ } }
  }

  function vpReset() {
    vpStop();
    if (vp.audio) { try { vp.audio.src = ""; } catch (e) { /* ignore */ } }
    vp.key = null; vp.audio = null; vp.url = null; vp.rate = 1;
    vp.onEnd = null; vp.loading = false; vp.t = 0;
  }

  function vpStartLoop() {
    if (vp.raf) cancelAnimationFrame(vp.raf);
    const tick = () => {
      if (!vp.audio || vp.audio.paused) { vp.raf = 0; return; }
      vp.t = vp.audio.currentTime || 0;
      paintVoice();
      vp.raf = requestAnimationFrame(tick);
    };
    vp.raf = requestAnimationFrame(tick);
  }

  async function vpPlay(key, getSrc, onEnd) {
    vpReset();
    vp.key = key; vp.onEnd = onEnd || null; vp.loading = true; vp.rate = 1;
    paintVoice();
    let url;
    try {
      url = await getSrc();
    } catch (e) {
      if (vp.key === key) {
        vpReset();
        paintVoice();
        toast("Voice note could not be loaded: " + (e.message || "unknown error"));
      }
      return;
    }
    if (vp.key !== key) return;
    const audio = new Audio(url);
    vp.audio = audio; vp.url = url; vp.loading = false;
    audio.playbackRate = vp.rate;
    audio.onended = () => {
      vp.t = audio.duration || 0;
      if (vp.raf) { cancelAnimationFrame(vp.raf); vp.raf = 0; }
      if (vp.onEnd) vp.onEnd();
      paintVoice();
    };
    audio.ontimeupdate = () => { vp.t = audio.currentTime || 0; };
    try {
      await audio.play();
    } catch (e) {
      if (vp.key === key) { vpReset(); paintVoice(); }
      return;
    }
    if (vp.key === key) { vpStartLoop(); paintVoice(); }
  }

  async function vnMessageUrl(chatId, msgId) {
    const key = `${chatId}:${msgId}`;
    if (vnUrls.has(key)) return vnUrls.get(key);
    const res = await fetch(`/api/chats/${encodeURIComponent(chatId)}/voice/${msgId}`, { headers: authHeaders() });
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail ?? detail; } catch (e) { /* keep status text */ }
      throw new Error(detail || "voice note could not be loaded");
    }
    const url = URL.createObjectURL(await res.blob());
    vnUrls.set(key, url);
    return url;
  }

  function vnToggleMsgPlay(msg, chat) {
    const key = `msg-${msg.id}`;
    if (vp.key === key && vp.loading) { vpReset(); paintVoice(); return; }
    if (vp.key === key && vp.audio) {
      if (vp.audio.paused) {
        if (vp.audio.ended || vp.audio.currentTime >= (vp.audio.duration || 0) - 0.05) vp.audio.currentTime = 0;
        vp.audio.play().catch(() => {});
        vpStartLoop();
      } else {
        vp.audio.pause();
      }
      paintVoice();
      return;
    }
    void vpPlay(key, () => vnMessageUrl(chat.chatId, msg.id), () => paintVoice());
  }

  function vnCycleSpeed(key) {
    if (vp.key !== key || !vp.audio) return;
    vp.rate = vp.rate === 1 ? 1.5 : vp.rate === 1.5 ? 2 : 1;
    vp.audio.playbackRate = vp.rate;
    paintVoice();
  }

  function vnSeek(ev, el, key, durSec) {
    if (vp.key !== key || !vp.audio) return;
    const rect = el.getBoundingClientRect();
    if (!rect.width) return;
    const frac = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
    const dur = vp.audio.duration || durSec || 0;
    if (dur > 0) vp.audio.currentTime = frac * dur;
    paintVoice();
  }

  // Browser audio (webm/opus/mp4 or picked file) to mono PCM at 16 kHz.
  async function audioBlobToPcm(blob) {
    const arr = await blob.arrayBuffer();
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) throw new Error("audio decoding is not supported in this browser");
    const ctx = new AC();
    let decoded;
    try { decoded = await ctx.decodeAudioData(arr); }
    finally { try { await ctx.close(); } catch (e) { /* ignore */ } }
    const OAC = window.OfflineAudioContext || window.webkitOfflineAudioContext;
    if (!OAC) throw new Error("audio rendering is not supported in this browser");
    const frames = Math.max(1, Math.ceil((decoded.duration || 0.05) * VN_RATE));
    const off = new OAC(1, frames, VN_RATE);
    const src = off.createBufferSource();
    src.buffer = decoded;
    src.connect(off.destination);
    src.start(0);
    const rendered = await off.startRendering();
    return rendered.getChannelData(0).slice(0);
  }

  function concatPcm(chunks) {
    const list = (chunks || []).filter((c) => c && c.length);
    let total = 0;
    for (const c of list) total += c.length;
    const out = new Float32Array(total);
    let at = 0;
    for (const c of list) { out.set(c, at); at += c.length; }
    return out;
  }

  function encodeWavPcm(samples, sr) {
    const n = samples.length;
    const out = new ArrayBuffer(44 + n * 2);
    const dv = new DataView(out);
    const ws = (o, s) => { for (let i = 0; i < s.length; i++) dv.setUint8(o + i, s.charCodeAt(i)); };
    ws(0, "RIFF"); dv.setUint32(4, 36 + n * 2, true); ws(8, "WAVE");
    ws(12, "fmt "); dv.setUint32(16, 16, true); dv.setUint16(20, 1, true); dv.setUint16(22, 1, true);
    dv.setUint32(24, sr, true); dv.setUint32(28, sr * 2, true); dv.setUint16(32, 2, true); dv.setUint16(34, 16, true);
    ws(36, "data"); dv.setUint32(40, n * 2, true);
    let o = 44;
    for (let i = 0; i < n; i++) {
      const s = Math.max(-1, Math.min(1, samples[i] || 0));
      dv.setInt16(o, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      o += 2;
    }
    return new Blob([out], { type: "audio/wav" });
  }

  function waveformOf(samples) {
    const out = new Array(VN_BARS).fill(0.14);
    if (!samples || !samples.length) return out;
    const size = Math.max(1, Math.floor(samples.length / VN_BARS));
    let max = 0;
    for (let i = 0; i < VN_BARS; i++) {
      let peak = 0;
      const start = i * size;
      const end = Math.min(samples.length, start + size);
      for (let j = start; j < end; j++) {
        const a = Math.abs(samples[j] || 0);
        if (a > peak) peak = a;
      }
      out[i] = peak;
      if (peak > max) max = peak;
    }
    const floor = max > 0.001 ? Math.max(max, 0.25) : 1;
    return out.map((v) => Math.max(0.14, Math.min(1, v / floor)));
  }

  function b64FromBlob(blob) {
    return new Promise((res, rej) => {
      const r = new FileReader();
      r.onload = () => { const s = String(r.result || ""); res(s.slice(s.indexOf(",") + 1)); };
      r.onerror = () => rej(new Error("could not read the recording"));
      r.readAsDataURL(blob);
    });
  }

  function paintWave(waveEl, heights, progress) {
    if (!waveEl) return;
    const list = (heights && heights.length) ? heights : VN_WAVE_BASE;
    if (waveEl.children.length !== list.length) {
      waveEl.innerHTML = list.map(() => "<i></i>").join("");
    }
    for (let i = 0; i < list.length; i++) {
      const bar = waveEl.children[i];
      const h = Math.max(4, Math.round(4 + Math.max(0, Math.min(1, list[i])) * 19));
      if (bar.dataset.h !== String(h)) { bar.dataset.h = String(h); bar.style.height = `${h}px`; }
      const on = progress > 0 && (i + 0.5) / list.length <= progress;
      if (bar.classList.contains("on") !== on) bar.classList.toggle("on", on);
    }
  }

  // ---------- recorder state ----------
  const vn = {
    state: "idle", stream: null, rec: null, chunks: [], segDone: null, segStart: 0,
    pcm: [], elapsedMs: 0, timer: null, audioCtx: null, analyser: null,
    heights: [], waveformCache: null, previewUrl: null, previewSec: 0, sending: false,
  };

  function vnStopTimer() {
    if (vn.timer) { clearInterval(vn.timer); vn.timer = null; }
  }

  function vnElapsed() {
    return vn.elapsedMs + (vn.state === "recording" && vn.segStart ? Date.now() - vn.segStart : 0);
  }

  function vnReleaseMic() {
    if (vn.stream) { try { vn.stream.getTracks().forEach((t) => t.stop()); } catch (e) { /* ignore */ } }
    vn.stream = null;
    vn.analyser = null;
    if (vn.audioCtx) { try { vn.audioCtx.close(); } catch (e) { /* ignore */ } }
    vn.audioCtx = null;
  }

  function vnReset() {
    vnStopTimer();
    if (vn.rec && vn.rec.state !== "inactive") { try { vn.rec.stop(); } catch (e) { /* ignore */ } }
    vn.rec = null;
    vnReleaseMic();
    if (vn.previewUrl) { URL.revokeObjectURL(vn.previewUrl); vn.previewUrl = null; }
    if (vp.key === "rec") vpReset();
    vn.state = "idle"; vn.pcm = []; vn.chunks = []; vn.segDone = null;
    vn.elapsedMs = 0; vn.segStart = 0; vn.heights = [];
    vn.waveformCache = null; vn.previewSec = 0; vn.sending = false;
    const root = $("#vn-rec");
    if (root) root.classList.add("hidden");
  }

  function chatVoiceTeardown() {
    vnReset();
    vpReset();
    vnUrls.forEach((u) => { try { URL.revokeObjectURL(u); } catch (e) { /* ignore */ } });
    vnUrls.clear();
    chatClearAttach();
    chatImgUrls.forEach((u) => { try { URL.revokeObjectURL(u); } catch (e) { /* ignore */ } });
    chatImgUrls.clear();
  }

  async function vnAcquire() {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    vn.stream = stream;
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      vn.audioCtx = new AC();
      vn.analyser = vn.audioCtx.createAnalyser();
      vn.analyser.fftSize = 256;
      const src = vn.audioCtx.createMediaStreamSource(stream);
      src.connect(vn.analyser);
    } catch (e) {
      vn.analyser = null;
    }
  }

  function vnBeginSegment() {
    const rec = new MediaRecorder(vn.stream);
    vn.rec = rec;
    vn.chunks = [];
    vn.segDone = new Promise((resolve) => {
      rec.ondataavailable = (e) => { if (e.data && e.data.size) vn.chunks.push(e.data); };
      rec.onstop = () => resolve(new Blob(vn.chunks, { type: rec.mimeType || "audio/webm" }));
    });
    rec.start(250);
    vn.segStart = Date.now();
  }

  async function vnEndSegment() {
    if (vn.rec && vn.segStart) {
      vn.elapsedMs += Date.now() - vn.segStart;
      vn.segStart = 0;
    }
    const rec = vn.rec;
    if (!rec || rec.state === "inactive") { vn.rec = null; return null; }
    const done = vn.segDone;
    try { rec.stop(); } catch (e) { /* ignore */ }
    vn.rec = null;
    try { return await done; } catch (e) { return null; }
  }

  function vnSampleWave() {
    if (vn.heights.length !== VN_BARS) vn.heights = VN_WAVE_BASE.slice();
    let level = 0.2;
    try {
      if (vn.analyser) {
        const data = new Uint8Array(vn.analyser.frequencyBinCount);
        vn.analyser.getByteFrequencyData(data);
        let sum = 0;
        for (let i = 2; i < 40 && i < data.length; i++) sum += data[i] || 0;
        level = Math.max(0.16, Math.min(1, (sum / 38) / 150));
      } else {
        level = 0.25 + Math.random() * 0.45;
      }
    } catch (e) { level = 0.2; }
    vn.heights.push(level);
    vn.heights.shift();
  }

  function vnStartTimer() {
    vnStopTimer();
    vn.timer = setInterval(() => {
      if (vn.state !== "recording") return;
      vnSampleWave();
      paintVoice();
    }, 120);
  }

  async function vnStart() {
    if (vn.state !== "idle" || vn.sending) return;
    if (!state.chat) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === "undefined") {
      toast("Recording is not supported in this browser.");
      return;
    }
    chatVoiceTeardown();
    try {
      await vnAcquire();
      vn.pcm = []; vn.elapsedMs = 0; vn.heights = VN_WAVE_BASE.slice();
      vn.state = "recording";
      vnBeginSegment();
      vnStartTimer();
      paintVoice();
      const log = $("#chat-log");
      if (log) scrollChat(log);
    } catch (e) {
      vnReset();
      toast("Microphone not available: " + (e.message || e.name || "denied"));
    }
  }

  async function vnPause() {
    if (vn.state !== "recording") return;
    vn.state = "pausing";
    paintVoice();
    const blob = await vnEndSegment();
    vnReleaseMic();
    if (blob && blob.size) {
      try { vn.pcm.push(await audioBlobToPcm(blob)); }
      catch (e) { toast("Could not convert the recording: " + (e.message || "unknown error")); }
    }
    const pcm = concatPcm(vn.pcm);
    vn.waveformCache = waveformOf(pcm);
    vn.previewSec = pcm.length / VN_RATE;
    if (vp.key === "rec") vpReset();
    if (vn.previewUrl) { URL.revokeObjectURL(vn.previewUrl); vn.previewUrl = null; }
    vn.state = "paused";
    paintVoice();
  }

  async function vnResume() {
    if (vn.state !== "paused") return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === "undefined") {
      toast("Recording is not supported in this browser.");
      return;
    }
    try {
      await vnAcquire();
      if (vp.key === "rec") vpReset();
      if (vn.previewUrl) { URL.revokeObjectURL(vn.previewUrl); vn.previewUrl = null; }
      vn.state = "recording";
      vnBeginSegment();
      vnStartTimer();
      paintVoice();
    } catch (e) {
      toast("Microphone not available: " + (e.message || e.name || "denied"));
    }
  }

  function vnPreviewToggle() {
    if (vn.state === "preview") {
      vpStop();
      vn.state = "paused";
      paintVoice();
      return;
    }
    if (vn.state !== "paused") return;
    const pcm = concatPcm(vn.pcm);
    if (!pcm.length) { toast("Nothing recorded yet."); return; }
    if (!vn.previewUrl) vn.previewUrl = URL.createObjectURL(encodeWavPcm(pcm, VN_RATE));
    vn.state = "preview";
    if (vp.key === "rec" && vp.audio) {
      if (vp.audio.ended || vp.audio.currentTime >= (vp.audio.duration || 0) - 0.05) vp.audio.currentTime = 0;
      vp.audio.play().catch(() => {});
      vpStartLoop();
      paintVoice();
      return;
    }
    void vpPlay("rec", () => Promise.resolve(vn.previewUrl), () => { vn.state = "paused"; paintVoice(); });
  }

  async function vnSend() {
    if (vn.sending || vn.state === "idle" || vn.state === "pausing") return;
    if (!state.chat) return;
    vn.sending = true;
    const before = vn.state;
    if (before === "preview") vpStop();
    if (vp.key === "rec") vpReset();
    vn.state = "sending";
    paintVoice();
    if (before === "recording") {
      const blob = await vnEndSegment();
      vnReleaseMic();
      if (blob && blob.size) {
        try { vn.pcm.push(await audioBlobToPcm(blob)); }
        catch (e) { toast("Could not convert the recording: " + (e.message || "unknown error")); }
      }
    }
    const pcm = concatPcm(vn.pcm);
    if (!pcm.length) {
      toast("No audio was recorded.");
      vn.sending = false;
      vnReset();
      return;
    }
    const wav = encodeWavPcm(pcm, VN_RATE);
    const durationMs = Math.round((pcm.length / VN_RATE) * 1000);
    const waveform = waveformOf(pcm);
    const input = $("#chat-input");
    const text = String((input && input.value) || "").trim();
    const atts = await collectChatAttachments();
    if (!atts) { vn.sending = false; vn.state = "paused"; paintVoice(); return; }
    try {
      const b64 = await b64FromBlob(wav);
      await sendChatTurn(text, { b64, ms: durationMs, waveform }, atts);
    } catch (e) {
      toast("Could not send the voice note: " + (e.message || "unknown error"));
    }
    vn.sending = false;
    vnReset();
  }

  // ---------- painting the recorder panel and sent voice bubbles ----------
  function paintRec() {
    const root = $("#vn-rec");
    if (!root) return;
    if (vn.state === "idle") { root.classList.add("hidden"); return; }
    root.classList.remove("hidden");
    const recording = vn.state === "recording";
    const preview = vn.state === "preview";
    const sending = vn.state === "sending";
    const paused = vn.state === "paused" || vn.state === "pausing";
    const recSec = Math.max(0.1, vnElapsed() / 1000);
    const totalSec = preview ? Math.max(0.1, vn.previewSec || recSec) : recSec;
    const cur = preview && vp.audio ? Math.min(totalSec, vp.audio.currentTime || 0) : 0;
    const q = (n) => root.querySelector(`[data-vn="${n}"]`);
    let title = "Recording", sub = "Speak now...", icon = "dot";
    if (paused) { title = "Paused"; sub = "Recording paused"; icon = "pause"; }
    else if (preview) { title = "Playing"; sub = "Playing your voice note"; icon = "bars"; }
    else if (sending) { title = "Sending"; sub = "Sending your voice note..."; icon = "bars"; }
    q("pill-t").textContent = title;
    q("sub").textContent = sub;
    const pic = q("pill-ic");
    const icKey = `pill:${icon}`;
    if (pic && pic.dataset.ic !== icKey) {
      pic.dataset.ic = icKey;
      pic.innerHTML = icon === "dot" ? '<span class="vn-pill-dot"></span>' : (VN_ICON[icon] || "");
    }
    const dot = q("dot");
    if (dot) dot.hidden = !recording;
    q("time").textContent = preview ? `${fmtElapsed(cur)} / ${fmtElapsed(totalSec)}` : fmtElapsed(recSec);
    const main = q("main");
    if (main) {
      main.hidden = sending;
      vnSetIcon(main, recording || preview ? "pause" : "play");
      main.setAttribute("aria-label", recording ? "Pause recording" : preview ? "Pause playback" : "Listen to recording");
    }
    const micBtn = q("mic");
    if (micBtn) micBtn.hidden = !paused || vn.state === "pausing";
    const sendBtn = q("send");
    if (sendBtn) sendBtn.hidden = !(recording || paused) || vn.state === "pausing";
    const speed = q("speed");
    if (speed) { speed.hidden = !preview; speed.textContent = `${vp.rate}x`; }
    const check = q("check");
    if (check) check.hidden = true;
    const prog = q("progress");
    if (prog) {
      prog.hidden = !preview;
      const fill = q("prog");
      if (fill && preview) fill.style.width = `${Math.round((cur / totalSec) * 100)}%`;
    }
    const heights = recording ? vn.heights : (vn.waveformCache || vn.heights);
    paintWave(q("wave"), heights, preview ? cur / totalSec : 0);
    q("hints").textContent = recording
      ? "Pause recording · Send voice note"
      : preview
        ? "Pause playback · Playback progress · Playback speed"
        : sending ? "Sending your voice note" : "Listen to recording · Continue recording · Send voice note";
  }

  function paintMsgVoice(el, msg) {
    const voice = (msg.meta || {}).voice || {};
    const dur = Math.max(0.1, (Number(voice.duration_ms) || 0) / 1000);
    const key = `msg-${msg.id}`;
    const mine = vp.key === key;
    const loading = mine && vp.loading;
    const playing = mine && vp.audio && !vp.audio.paused && !vp.audio.ended;
    const t = mine && vp.audio ? Math.min(dur, vp.audio.currentTime || 0) : 0;
    const ended = mine && vp.audio && (vp.audio.ended || t >= dur - 0.04);
    const started = t > 0.04 && !ended;
    const active = playing || loading || started;
    const q = (n) => el.querySelector(`[data-vn="${n}"]`);
    q("pill-t").textContent = active ? "Playing" : "Sent";
    q("sub").textContent = active ? (loading ? "Loading your voice note..." : "Playing your voice note") : "Voice note sent";
    const pic = q("pill-ic");
    const icKey = active ? "pill:bars" : "pill:checkCircle";
    if (pic && pic.dataset.ic !== icKey) {
      pic.dataset.ic = icKey;
      pic.innerHTML = VN_ICON[active ? "bars" : "checkCircle"] || "";
    }
    const dot = q("dot");
    if (dot) dot.hidden = true;
    q("time").textContent = active ? `${fmtElapsed(t)} / ${fmtElapsed(dur)}` : fmtElapsed(dur);
    const main = q("main");
    if (main) {
      vnSetIcon(main, playing || loading ? "pause" : "play");
      main.setAttribute("aria-label", playing ? "Pause playback" : "Play voice note");
    }
    const micBtn = q("mic");
    if (micBtn) micBtn.hidden = true;
    const sendBtn = q("send");
    if (sendBtn) sendBtn.hidden = true;
    const speed = q("speed");
    if (speed) { speed.hidden = !(playing || started); speed.textContent = `${vp.rate}x`; }
    const check = q("check");
    if (check) check.hidden = active;
    const prog = q("progress");
    if (prog) {
      prog.hidden = !(playing || started);
      const fill = q("prog");
      if (fill && !prog.hidden) fill.style.width = `${Math.round((t / dur) * 100)}%`;
    }
    const heights = (Array.isArray(voice.waveform) && voice.waveform.length) ? voice.waveform : VN_WAVE_BASE;
    paintWave(q("wave"), heights, (playing || started) ? t / dur : 0);
    q("hints").textContent = active
      ? "Pause playback · Playback progress · Playback speed"
      : "Play voice note · Delivered (seen)";
  }

  function paintVoice() {
    paintRec();
    if (vp.key && vp.key.startsWith("msg-")) {
      const el = document.querySelector(`.vn-msg[data-vn-key="${vp.key}"]`);
      const chat = state.chat;
      if (el && chat) {
        const id = Number(vp.key.slice(4));
        const msg = chat.messages.find((m) => Number(m.id) === id);
        if (msg) paintMsgVoice(el, msg);
      }
    }
  }

  function buildVoiceWrap(msg) {
    const el = document.createElement("div");
    el.className = "vn-wrap vn-msg";
    el.dataset.vnKey = `msg-${msg.id}`;
    el.innerHTML = `
      <div class="vn-head">
        <div class="vn-pill"><span class="vn-pill-ic" data-vn="pill-ic"></span><span data-vn="pill-t"></span></div>
        <div class="vn-sub" data-vn="sub"></div>
      </div>
      <div class="vn-bubble">
        <div class="vn-bubble-top"><span class="vn-rec-dot" data-vn="dot" hidden></span><span class="vn-time" data-vn="time"></span></div>
        <div class="vn-controls">
          <button type="button" class="vn-circle vn-main" data-vn="main" data-vn-act="main" aria-label="Play voice note"></button>
          <div class="vn-wave" data-vn="wave"></div>
          <div class="vn-right">
            <button type="button" class="vn-circle vn-mic" data-vn="mic" data-vn-act="mic" aria-label="Continue recording" hidden>${VN_ICON.mic}</button>
            <button type="button" class="vn-circle vn-send" data-vn="send" data-vn-act="send" aria-label="Send voice note" hidden>${VN_ICON.send}</button>
            <button type="button" class="vn-speed" data-vn="speed" data-vn-act="speed" aria-label="Playback speed" hidden>1x</button>
            <span class="vn-check" data-vn="check" aria-label="Delivered">${VN_ICON.check}</span>
          </div>
        </div>
        <div class="vn-progress" data-vn="progress" data-vn-act="progress" hidden><i data-vn="prog"></i></div>
        <div class="vn-hints" data-vn="hints"></div>
      </div>`;
    paintMsgVoice(el, msg);
    return el;
  }

  // ---------- chat image attachments (the + button) ----------
  const CHAT_IMG_MAX = 4;
  const chatAttach = { files: [] };
  const chatImgUrls = new Set();

  function chatRevokeUrl(u) {
    if (!u) return;
    try { URL.revokeObjectURL(u); chatImgUrls.delete(u); } catch (e) { /* ignore */ }
  }

  function chatClearAttach() {
    chatAttach.files.forEach((it) => chatRevokeUrl(it.url));
    chatAttach.files = [];
    renderChatAttach();
  }

  function chatAttachAdd(fileList) {
    const incoming = Array.from(fileList || []).filter((f) => /^image\//.test(f.type || ""));
    if (!incoming.length) {
      toast("Only image files can be attached.");
      return;
    }
    let skipped = 0;
    for (const f of incoming) {
      if (chatAttach.files.length >= CHAT_IMG_MAX) { skipped += 1; continue; }
      const url = URL.createObjectURL(f);
      chatImgUrls.add(url);
      chatAttach.files.push({ file: f, url });
    }
    if (skipped) toast(`You can attach up to ${CHAT_IMG_MAX} images.`);
    renderChatAttach();
  }

  function renderChatAttach() {
    const host = $("#chat-attach");
    if (!host) return;
    if (!chatAttach.files.length) { host.hidden = true; host.classList.add("hidden"); host.innerHTML = ""; return; }
    host.hidden = false;
    host.classList.remove("hidden");
    host.innerHTML = chatAttach.files.map((it, i) => `
      <div class="chat-attach-item">
        <img src="${it.url}" alt="Attached image ${i + 1}">
        <button type="button" class="chat-attach-x" data-i="${i}" aria-label="Remove image">✕</button>
      </div>`).join("");
  }

  function chatImageDataUrl(file) {
    return new Promise((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.onload = () => {
        try {
          const max = 1600;
          const w = img.naturalWidth || 1;
          const h = img.naturalHeight || 1;
          const scale = Math.min(1, max / Math.max(w, h));
          const c = document.createElement("canvas");
          c.width = Math.max(1, Math.round(w * scale));
          c.height = Math.max(1, Math.round(h * scale));
          const ctx = c.getContext("2d");
          ctx.fillStyle = "#ffffff";
          ctx.fillRect(0, 0, c.width, c.height);
          ctx.drawImage(img, 0, 0, c.width, c.height);
          URL.revokeObjectURL(url);
          resolve(c.toDataURL("image/jpeg", 0.86));
        } catch (e) {
          URL.revokeObjectURL(url);
          reject(e);
        }
      };
      img.onerror = () => { URL.revokeObjectURL(url); reject(new Error("Could not read that image.")); };
      img.src = url;
    });
  }

  // Convert pending attachments to data URLs and take them off the composer.
  // Their preview URLs stay alive for the optimistic bubble until teardown.
  async function collectChatAttachments() {
    const items = chatAttach.files.slice();
    if (!items.length) return [];
    const out = [];
    try {
      for (const it of items) {
        out.push({ dataUrl: await chatImageDataUrl(it.file), url: it.url });
      }
    } catch (e) {
      toast(e.message || "Could not attach that image.");
      return null;
    }
    chatAttach.files = [];
    renderChatAttach();
    return out;
  }

  function buildChatImages(msg) {
    const imgs = ((msg.meta || {}).images || []);
    const wrap = document.createElement("div");
    wrap.className = "chat-imgs";
    imgs.forEach((im, idx) => {
      const cell = document.createElement("div");
      cell.className = "chat-img";
      const setImg = (src) => {
        const el = document.createElement("img");
        el.src = src;
        el.alt = `Attached image ${idx + 1}`;
        cell.innerHTML = "";
        cell.appendChild(el);
      };
      if (im.pending && im.local_url) {
        setImg(im.local_url);
      } else {
        cell.innerHTML = '<div class="spinner"></div>';
        const chat = state.chat;
        if (chat) {
          const url = `/api/chats/${encodeURIComponent(chat.chatId)}/images/${msg.id}/${idx}`;
          fetch(url, { headers: authHeaders() })
            .then((r) => { if (!r.ok) throw new Error("image"); return r.blob(); })
            .then((b) => { const u = URL.createObjectURL(b); chatImgUrls.add(u); setImg(u); })
            .catch(() => { cell.innerHTML = '<span class="muted" style="font-size:.68rem">image</span>'; });
        }
      }
      wrap.appendChild(cell);
    });
    return wrap;
  }

  function bindChatComposer() {
    const plus = $("#chat-plus");
    const fileInput = $("#chat-images");
    if (plus && fileInput) {
      plus.addEventListener("click", () => fileInput.click());
      fileInput.addEventListener("change", () => {
        chatAttachAdd(fileInput.files);
        fileInput.value = "";
      });
    }
    const attachHost = $("#chat-attach");
    if (attachHost) attachHost.addEventListener("click", (ev) => {
      const x = ev.target.closest(".chat-attach-x");
      if (!x) return;
      const i = Number(x.dataset.i);
      const it = chatAttach.files[i];
      if (!it) return;
      chatRevokeUrl(it.url);
      chatAttach.files.splice(i, 1);
      renderChatAttach();
    });
    const input = $("#chat-input");
    if (input) {
      input.addEventListener("input", () => {
        input.style.height = "auto";
        input.style.height = `${Math.min(96, Math.max(22, input.scrollHeight))}px`;
      });
    }
  }

  function bindChatVoice() {
    const mic = $("#chat-mic");
    if (mic) mic.addEventListener("click", () => {
      if (vn.state === "idle") void vnStart();
      else { const input = $("#chat-input"); if (input) input.focus(); }
    });
    const root = $("#vn-rec");
    if (root) {
      root.querySelector('[data-vn-act="main"]').addEventListener("click", () => {
        if (vn.state === "recording") void vnPause();
        else if (vn.state === "paused" || vn.state === "preview") vnPreviewToggle();
      });
      root.querySelector('[data-vn-act="mic"]').addEventListener("click", () => void vnResume());
      root.querySelector('[data-vn-act="send"]').addEventListener("click", () => void vnSend());
      const discard = root.querySelector("#vn-discard");
      if (discard) discard.addEventListener("click", () => { vnReset(); paintVoice(); });
      root.querySelector('[data-vn-act="speed"]').addEventListener("click", () => vnCycleSpeed("rec"));
      const prog = root.querySelector('[data-vn-act="progress"]');
      if (prog) prog.addEventListener("click", (ev) => vnSeek(ev, prog, "rec", vn.previewSec || 0));
    }
    const log = $("#chat-log");
    if (log) log.addEventListener("click", (ev) => {
      const act = ev.target.closest("[data-vn-act]");
      if (!act) return;
      const wrap = act.closest(".vn-msg[data-vn-key]");
      const chat = state.chat;
      if (!wrap || !chat) return;
      const key = wrap.dataset.vnKey;
      const id = Number(key.slice(4));
      const msg = chat.messages.find((m) => Number(m.id) === id);
      if (!msg) return;
      const kind = act.dataset.vnAct;
      if (kind === "main") vnToggleMsgPlay(msg, chat);
      else if (kind === "speed") vnCycleSpeed(key);
      else if (kind === "progress") {
        const durSec = (Number(((msg.meta || {}).voice || {}).duration_ms) || 0) / 1000;
        vnSeek(ev, act, key, durSec);
      }
    });
  }

  // ---------- boot ----------
  // ---------- voice note for the Directed research brief ----------
  // Same recorder design as the chat voice note, but the clip attaches to the
  // research brief and is sent with POST /api/sessions. The server turns it
  // into the brief text so it can drive a Directed research run.
  const briefVn = {
    state: "idle", stream: null, rec: null, chunks: [], pcm: [],
    startMs: 0, elapsedMs: 0, timer: null, heights: [],
    waveform: [], wavBlob: null, previewUrl: null, audio: null,
  };

  function briefVnReleaseMic() {
    if (briefVn.stream) { try { briefVn.stream.getTracks().forEach((t) => t.stop()); } catch (e) { /* ignore */ } }
    briefVn.stream = null;
  }

  function briefVnPaint() {
    const root = $("#brief-vn");
    if (!root) return;
    const st = briefVn.state;
    if (st === "idle") { root.classList.add("hidden"); return; }
    root.classList.remove("hidden");
    const recording = st === "recording";
    const playing = st === "playing";
    const total = Math.max(0.1, (briefVn.pcm.length || 0) / VN_RATE);
    const cur = playing && briefVn.audio ? Math.min(total, briefVn.audio.currentTime || 0) : 0;
    const elapsed = recording ? (briefVn.elapsedMs + Date.now() - briefVn.startMs) / 1000 : total;
    const set = (id, text) => { const el = $(id); if (el) el.textContent = text; };
    set("#bvn-pill-t", recording ? "Recording" : playing ? "Playing" : "Voice note ready");
    set("#bvn-sub", recording ? "Speak your research brief..." : playing ? "Playing your voice note" : "Will be sent with this research brief");
    const ic = $("#bvn-ic");
    if (ic) {
      const key = recording ? "dot" : playing ? "bars" : "checkCircle";
      if (ic.dataset.ic !== key) {
        ic.dataset.ic = key;
        ic.innerHTML = key === "dot" ? '<span class="vn-pill-dot"></span>' : (VN_ICON[key] || "");
      }
    }
    const dot = $("#bvn-dot"); if (dot) dot.hidden = !recording;
    const main = $("#bvn-main");
    if (main) {
      main.hidden = recording;
      main.innerHTML = playing ? VN_ICON.pause : VN_ICON.play;
      main.setAttribute("aria-label", playing ? "Pause voice note" : "Play voice note");
    }
    const stop = $("#bvn-stop"); if (stop) stop.hidden = !recording;
    set("#bvn-time", recording ? fmtElapsed(elapsed) : playing ? `${fmtElapsed(cur)} / ${fmtElapsed(total)}` : fmtElapsed(total));
    paintWave($("#bvn-wave"), recording ? briefVn.heights : briefVn.waveform, playing ? cur / total : 0);
    set("#bvn-hints", recording ? "Stop recording · Discard" : playing ? "Pause playback · Discard" : "Play voice note · Discard");
  }

  function briefVnReset() {
    if (briefVn.timer) { clearInterval(briefVn.timer); briefVn.timer = null; }
    if (briefVn.rec && briefVn.rec.state !== "inactive") { try { briefVn.rec.stop(); } catch (e) { /* ignore */ } }
    briefVn.rec = null;
    briefVnReleaseMic();
    if (briefVn.audio) { try { briefVn.audio.pause(); } catch (e) { /* ignore */ } briefVn.audio = null; }
    if (briefVn.previewUrl) { URL.revokeObjectURL(briefVn.previewUrl); briefVn.previewUrl = null; }
    briefVn.state = "idle"; briefVn.chunks = []; briefVn.pcm = [];
    briefVn.startMs = 0; briefVn.elapsedMs = 0; briefVn.heights = [];
    briefVn.waveform = []; briefVn.wavBlob = null;
    briefVnPaint();
  }

  async function briefVnStart() {
    if (briefVn.state === "recording") return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === "undefined") {
      toast("Recording is not supported in this browser.");
      return;
    }
    briefVnReset();
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      briefVn.stream = stream;
      const rec = new MediaRecorder(stream);
      briefVn.rec = rec;
      briefVn.chunks = [];
      rec.ondataavailable = (e) => { if (e.data && e.data.size) briefVn.chunks.push(e.data); };
      rec.start(250);
      briefVn.state = "recording";
      briefVn.startMs = Date.now();
      briefVn.elapsedMs = 0;
      briefVn.heights = VN_WAVE_BASE.slice();
      briefVn.timer = setInterval(() => {
        if (briefVn.state !== "recording") return;
        briefVn.heights.push(0.25 + Math.random() * 0.55);
        briefVn.heights.shift();
        briefVnPaint();
      }, 120);
      briefVnPaint();
    } catch (e) {
      briefVnReset();
      toast("Microphone not available: " + (e.message || e.name || "denied"));
    }
  }

  async function briefVnStop() {
    if (briefVn.state !== "recording") return;
    if (briefVn.timer) { clearInterval(briefVn.timer); briefVn.timer = null; }
    if (briefVn.startMs) { briefVn.elapsedMs += Date.now() - briefVn.startMs; briefVn.startMs = 0; }
    const rec = briefVn.rec;
    let blob = null;
    if (rec && rec.state !== "inactive") {
      blob = await new Promise((resolve) => {
        rec.onstop = () => resolve(new Blob(briefVn.chunks, { type: rec.mimeType || "audio/webm" }));
        try { rec.stop(); } catch (e) { resolve(null); }
      });
    }
    briefVn.rec = null;
    briefVn.chunks = [];
    briefVnReleaseMic();
    if (!blob || !blob.size) { briefVnReset(); toast("No audio was recorded."); return; }
    try {
      const pcm = await audioBlobToPcm(blob);
      if (!pcm.length) { briefVnReset(); toast("No audio was recorded."); return; }
      briefVn.pcm = pcm;
      briefVn.waveform = waveformOf(pcm);
      briefVn.wavBlob = encodeWavPcm(pcm, VN_RATE);
      if (briefVn.previewUrl) URL.revokeObjectURL(briefVn.previewUrl);
      briefVn.previewUrl = URL.createObjectURL(briefVn.wavBlob);
      briefVn.state = "recorded";
      briefVnPaint();
    } catch (e) {
      briefVnReset();
      toast("Could not convert the recording: " + (e.message || "unknown error"));
    }
  }

  function briefVnToggle() {
    if (briefVn.state !== "recorded" && briefVn.state !== "playing") return;
    if (!briefVn.audio) {
      if (!briefVn.previewUrl) return;
      const audio = new Audio(briefVn.previewUrl);
      briefVn.audio = audio;
      audio.onended = () => { briefVn.state = "recorded"; briefVnPaint(); };
      audio.ontimeupdate = () => briefVnPaint();
    }
    if (briefVn.state === "playing") {
      briefVn.audio.pause();
      briefVn.state = "recorded";
    } else {
      briefVn.state = "playing";
      briefVn.audio.play().catch(() => { briefVn.state = "recorded"; });
    }
    briefVnPaint();
  }

  async function briefVoicePayload() {
    if (briefVn.state === "idle") return null;
    if (briefVn.state === "recording") await briefVnStop();
    if (briefVn.state === "idle" || !briefVn.wavBlob) return null;
    const b64 = await b64FromBlob(briefVn.wavBlob);
    return {
      audio_base64: b64,
      audio_format: "wav",
      audio_duration_ms: Math.round((briefVn.pcm.length / VN_RATE) * 1000),
      waveform: briefVn.waveform,
    };
  }

  function bindBriefVoice() {
    const mic = $("#brief-mic");
    if (!mic) return;
    mic.addEventListener("click", () => {
      if (briefVn.state === "idle") void briefVnStart();
      else { const ta = $("#ns-prompt"); if (ta) ta.focus(); }
    });
    const main = $("#bvn-main"); if (main) main.addEventListener("click", briefVnToggle);
    const stop = $("#bvn-stop"); if (stop) stop.addEventListener("click", () => void briefVnStop());
    const disc = $("#bvn-discard"); if (disc) disc.addEventListener("click", briefVnReset);
    briefVnPaint();
  }

  function bindTabbar() {
    $$("#tabbar button").forEach((b) => b.addEventListener("click", () => setView(b.dataset.view)));
    $("#lv-toggle").addEventListener("click", toggleLiveView);
    $("#intel-refresh").addEventListener("click", () => {
      if (state.liveSessionId) void loadIntelligence(state.liveSessionId);
    });
    $("#ads-refresh").addEventListener("click", () => {
      if (state.liveSessionId) void loadAds(state.liveSessionId);
    });
    $("#ads-download").addEventListener("click", async () => {
      if (!state.liveSessionId) return;
      try {
        await downloadArtifact(
          `/api/sessions/${state.liveSessionId}/ads/plan.md`,
          `amazon-ads-${state.liveSessionId.slice(0, 8)}.md`,
        );
      } catch (e) { toast(e.message); }
    });
    $("#tb-record").addEventListener("click", toggleRecording);
    rbBind();
    bindKdspyUpload();
    bindBookScout();
    bindOwnerMessages();
    bindMonitor();
    // Second KDSpy Pro sign-in: User 1's own isolated browser.
    const u1 = $("#set-kdspy-user1");
    if (u1) u1.addEventListener("click", () => openInteractive("kdspy_setup", null, "user1"));
  }

  async function init() {
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
    bindAuth(); bindTabbar(); bindStartResearch();
    if (!localStorage.getItem(TOKEN_KEY)) { showLogin(); return; }
    try {
      await api("/api/auth/me");
      await loadMe();
      showApp();
    } catch { localStorage.removeItem(TOKEN_KEY); showLogin(); }
  }

  init();
})();
