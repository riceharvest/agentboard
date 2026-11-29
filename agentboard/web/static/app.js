(() => {
  "use strict";

  const ICONS = {
    cpu: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3"/></svg>',
    kanban: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M9 3v18M15 3v18M9 12h6"/></svg>',
    "git-branch": '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><line x1="6" y1="3" x2="6" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/></svg>',
    terminal: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>',
    layers: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>',
    server: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><line x1="6" y1="6" x2="6.01" y2="6"/><line x1="6" y1="18" x2="6.01" y2="18"/></svg>',
    plus: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>',
    search: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>',
    sparkles: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"/><path d="M5 19l1 2.5L8.5 22.5 6 23.5 5 26" transform="translate(0 -4) scale(0.75)"/></svg>',
    shield: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
    pause: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>',
    play: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polygon points="5 3 19 12 5 21 5 3"/></svg>',
    send: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg>',
    copy: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
    refresh: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>',
    x: '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
    menu: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/></svg>',
    edit: '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>',
    check: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>',
    alert: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>',
    merge: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M6 21V9a9 9 0 0 0 9 9"/></svg>',
  };

  function ico(name) {
    return ICONS[name] || "";
  }

  function hydrateStaticIcons() {
    document.querySelectorAll("[data-ico]").forEach((el) => {
      const k = el.getAttribute("data-ico");
      if (k && ICONS[k]) el.innerHTML = ICONS[k];
    });
  }

  const VIEW_TITLES = {
    overseer: "Overseer",
    board: "Board & DAG",
    running: "Running",
    routes: "Routes & Cost",
    system: "System & Feed",
  };

  const state = {
    snapshot: null,
    waves: null,
    outcomes: null,
    config: null,
    activeView: "overseer",
    selectedProject: "",
    selectedGoalId: null,
    goalFilter: "active",
    boardMode: "kanban",
    boardGoalId: "",
    boardSearch: "",
    highlightCritical: true,
    selectedTailRun: null,
    tailData: null,
    routeSearch: "",
    outcomesSince: "7d",
    showAdvancedCfg: false,
    feedKind: "all",
    feedSearch: "",
    drawerTaskId: null,
    drawerData: null,
    cmdOpen: false,
    cmdIndex: 0,
    sseConnected: false,
    expandedChatMsgs: new Set(),
  };

  let refreshTimer = null;
  let lastChatCount = -1;

  // ------------------------------------------------------------------ Helpers
  function esc(val) {
    return String(val ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));
  }

  function fmtDur(secs) {
    if (secs === null || secs === undefined || Number.isNaN(Number(secs))) return "-";
    const s = Math.max(0, Math.round(Number(secs)));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    const remS = s % 60;
    if (m < 60) return remS ? `${m}m ${remS}s` : `${m}m`;
    const h = Math.floor(m / 60);
    const remM = m % 60;
    return remM ? `${h}h ${remM}m` : `${h}h`;
  }

  function fmtNum(n) {
    if (n === null || n === undefined) return "-";
    const v = Number(n);
    if (Number.isNaN(v)) return "-";
    if (v >= 1e6) return `${(v / 1e6).toFixed(2)}M`;
    if (v >= 1e3) return `${(v / 1e3).toFixed(1)}k`;
    return String(Math.round(v));
  }

  function fmtUsd(v, digits = 2) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "-";
    return `$${Number(v).toFixed(digits)}`;
  }

  function fmtRelTime(ts) {
    if (!ts) return "-";
    const diff = Math.max(0, Math.floor(Date.now() / 1000 - Number(ts)));
    if (diff < 5) return "just now";
    if (diff < 60) return `${diff}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
  }

  function fmtClock(ts) {
    if (!ts) return "-";
    const d = new Date(Number(ts) * 1000);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function statusTone(st) {
    const s = String(st || "").toLowerCase();
    if (["done", "healthy", "running", "ok", "ready", "merged", "resumed", "enabled", "runner_start", "agent_done"].includes(s)) return "emerald";
    if (["claimed", "active", "task_created", "goal_created", "created", "started", "overseer"].some((w) => s === w || s.includes(w))) return "indigo";
    if (["waiting", "blocked", "cooldown", "degraded", "paused", "parked", "deferred", "released", "hold"].some((w) => s.includes(w))) return "amber";
    if (["dead", "failed", "down", "error", "killed", "cancelled", "disabled", "limit"].some((w) => s.includes(w))) return "rose";
    if (["note", "park_woken", "retried", "user_message", "hold_cleared"].includes(s)) return "cyan";
    return "";
  }

  function toast(msg, tone = "info") {
    const stack = document.getElementById("toastStack");
    const el = document.createElement("div");
    el.className = `toast ${tone}`;
    const iconName = tone === "ok" ? "check" : tone === "err" ? "alert" : "sparkles";
    el.innerHTML = `<span>${ico(iconName)}</span><span>${esc(msg)}</span>`;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 180ms ease";
      setTimeout(() => el.remove(), 200);
    }, 3200);
  }

  function linkifyEntityIds(htmlFragment) {
    return htmlFragment
      .split(/(<[^>]+>)/g)
      .map((part) => {
        if (part.startsWith("<")) return part;
        return part
          .replace(/\b(t_[a-zA-Z0-9_-]{3,})\b/g, '<button type="button" class="id-chip" data-open-task="$1">$1</button>')
          .replace(/\b(g_[a-zA-Z0-9_-]{3,})\b/g, '<button type="button" class="id-chip goal" data-open-goal="$1">$1</button>');
      })
      .join("");
  }

  function formatInlineMarkdown(raw) {
    const codeTokens = [];
    let s = esc(raw).replace(/`([^`\n]+)`/g, (_m, code) => {
      const idx = codeTokens.length;
      codeTokens.push(`<code class="inline-code">${code}</code>`);
      return `\u0000CODE${idx}\u0000`;
    });

    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_m, label, url) => {
      return `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    });
    s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    s = linkifyEntityIds(s);
    s = s.replace(/\u0000CODE(\d+)\u0000/g, (_m, idx) => codeTokens[Number(idx)] || "");
    return s;
  }

  function renderMarkdown(text) {
    const src = String(text ?? "").replace(/\r\n/g, "\n");
    if (!src.trim()) return '<span class="meta-tag">(empty)</span>';

    const blocks = [];
    const lines = src.split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      const fenceMatch = line.match(/^```([a-zA-Z0-9_-]*)\s*$/);
      if (fenceMatch) {
        const lang = fenceMatch[1] || "text";
        const codeLines = [];
        i += 1;
        while (i < lines.length && !/^```\s*$/.test(lines[i])) {
          codeLines.push(lines[i]);
          i += 1;
        }
        if (i < lines.length) i += 1;
        const codeStr = codeLines.join("\n");
        const encoded = esc(codeStr);
        blocks.push(
          `<div class="md-code-wrap">` +
            `<div class="md-code-head"><span>${esc(lang)}</span><button type="button" class="btn-mini" data-copy-code="1">Copy</button></div>` +
            `<pre><code>${encoded}</code></pre>` +
          `</div>`
        );
        continue;
      }

      if (!line.trim()) {
        i += 1;
        continue;
      }

      const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        const lvl = hMatch[1].length;
        blocks.push(`<h${lvl}>${formatInlineMarkdown(hMatch[2])}</h${lvl}>`);
        i += 1;
        continue;
      }

      if (/^---+$/.test(line.trim())) {
        blocks.push('<hr style="border:none;border-top:1px solid var(--border-hairline);margin:8px 0" />');
        i += 1;
        continue;
      }

      if (/^>\s?/.test(line)) {
        const qLines = [];
        while (i < lines.length && /^>\s?/.test(lines[i])) {
          qLines.push(lines[i].replace(/^>\s?/, ""));
          i += 1;
        }
        blocks.push(`<blockquote>${formatInlineMarkdown(qLines.join(" "))}</blockquote>`);
        continue;
      }

      if (/^\s*[-*]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
          items.push(`<li>${formatInlineMarkdown(lines[i].replace(/^\s*[-*]\s+/, ""))}</li>`);
          i += 1;
        }
        blocks.push(`<ul>${items.join("")}</ul>`);
        continue;
      }

      if (/^\s*\d+\.\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          items.push(`<li>${formatInlineMarkdown(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`);
          i += 1;
        }
        blocks.push(`<ol>${items.join("")}</ol>`);
        continue;
      }

      const pLines = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^```/.test(lines[i]) &&
        !/^#{1,4}\s+/.test(lines[i]) &&
        !/^>\s?/.test(lines[i]) &&
        !/^\s*[-*]\s+/.test(lines[i]) &&
        !/^\s*\d+\.\s+/.test(lines[i]) &&
        !/^---+$/.test(lines[i].trim())
      ) {
        pLines.push(lines[i]);
        i += 1;
      }
      blocks.push(`<p>${pLines.map(formatInlineMarkdown).join("<br/>")}</p>`);
    }

    return `<div class="md-body">${blocks.join("")}</div>`;
  }

  // ------------------------------------------------------------------ API
  async function apiGet(path) {
    const res = await fetch(path, { cache: "no-store" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || res.statusText);
    return data;
  }

  async function apiPost(path, payload) {
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || res.statusText);
    return data;
  }

  async function runCmd(command, args = {}, successMsg = null) {
    try {
      const out = await apiPost("/api/command", { command, args });
      if (successMsg) toast(successMsg, "ok");
      await refreshAll();
      return out;
    } catch (err) {
      toast(err.message || String(err), "err");
      throw err;
    }
  }

  async function refreshSnapshot() {
    const params = new URLSearchParams();
    if (state.selectedProject) params.set("project", state.selectedProject);
    if (state.selectedTailRun) params.set("tail", `${state.selectedTailRun}:12000`);
    const snap = await apiGet(`/api/snapshot?${params.toString()}`);
    state.snapshot = snap;
    if (snap.tail) state.tailData = snap.tail;

    // Auto-select first live run if none selected
    const children = (snap.runner || {}).children || [];
    if (children.length && !children.some((c) => c.run_id === state.selectedTailRun)) {
      state.selectedTailRun = children[0].run_id;
    } else if (!children.length && state.selectedTailRun && !state.tailData?.text) {
      state.selectedTailRun = null;
    }
  }

  async function refreshWaves() {
    const params = new URLSearchParams();
    const proj = state.selectedProject || document.getElementById("boardProjectFilter").value;
    if (proj) params.set("project", proj);
    if (state.boardGoalId) params.set("goal_id", state.boardGoalId);
    state.waves = await apiGet(`/api/waves?${params.toString()}`);
  }

  async function refreshOutcomes() {
    const params = new URLSearchParams();
    if (state.selectedProject) params.set("project", state.selectedProject);
    if (state.outcomesSince) params.set("since", state.outcomesSince);
    state.outcomes = await apiGet(`/api/outcomes?${params.toString()}`);
  }

  async function refreshConfig() {
    state.config = await apiGet("/api/config");
  }

  async function refreshAll() {
    try {
      await refreshSnapshot();
      const extra = [];
      if (state.activeView === "board" && state.boardMode === "dag") extra.push(refreshWaves());
      if (state.activeView === "routes") extra.push(refreshOutcomes());
      if (state.activeView === "system" && !state.config) extra.push(refreshConfig());
      if (extra.length) await Promise.all(extra);
      render();
    } catch (err) {
      toast(`Refresh failed: ${err.message}`, "err");
    }
  }

  function scheduleRefresh(delayMs = 150) {
    if (refreshTimer) clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => {
      refreshTimer = null;
      refreshAll();
    }, delayMs);
  }

  // ------------------------------------------------------------------ Render Shell
  function render() {
    const snap = state.snapshot;
    if (!snap) return;
    renderRail(snap);
    renderTopbar(snap);

    if (state.activeView === "overseer") renderOverseer(snap);
    if (state.activeView === "board") renderBoard(snap);
    if (state.activeView === "running") renderRunning(snap);
    if (state.activeView === "routes") renderRoutes(snap);
    if (state.activeView === "system") renderSystem(snap);
  }

  function renderRail(snap) {
    const r = snap.runner || {};
    const activeGoals = (snap.goals || []).filter((g) => g.status === "active").length;
    const openTasks = (snap.tasks || []).filter((t) => t.status === "open" || t.status === "claimed").length;
    // Count workers AND detached background jobs (park on pid/file): both are running work.
    const bgJobs = (r.jobs || []).filter((j) => ["pid", "file"].includes((j.park || {}).kind)).length;
    const liveRuns = (r.children || []).length + bgJobs;
    const degradedRoutes = (snap.routes || []).filter((rt) => rt.health_state !== "healthy" || !rt.enabled).length;
    const deadTasks = (snap.tasks || []).filter((t) => t.status === "dead").length;

    document.getElementById("badge-overseer").textContent = String(activeGoals);
    document.getElementById("badge-board").textContent = String(openTasks);

    const runBadge = document.getElementById("badge-running");
    runBadge.textContent = String(liveRuns);
    runBadge.classList.toggle("live", liveRuns > 0);

    const rtBadge = document.getElementById("badge-routes");
    rtBadge.textContent = degradedRoutes > 0 ? `${degradedRoutes}!` : String((snap.routes || []).length);
    rtBadge.classList.toggle("warn", degradedRoutes > 0);

    const sysBadge = document.getElementById("badge-system");
    sysBadge.textContent = deadTasks > 0 ? `${deadTasks}!` : String((snap.events || []).length);
    sysBadge.classList.toggle("warn", deadTasks > 0);

    // Projects list
    const projects = snap.projects || [];
    const totalOpen = projects.reduce((acc, p) => acc + (p.tasks_open || 0) + (p.tasks_claimed || 0), 0);
    const items = [
      `<button class="proj-item ${!state.selectedProject ? "active" : ""}" data-select-proj="" type="button">
        <span class="status-dot ok"></span>
        <span class="proj-name">All Projects</span>
        <span class="proj-count">${totalOpen}</span>
      </button>`,
      ...projects.map((p) => {
        const dotCls = p.paused ? "warn" : p.tasks_dead > 0 ? "bad" : "ok";
        const count = (p.tasks_open || 0) + (p.tasks_claimed || 0);
        return `<button class="proj-item ${state.selectedProject === p.name ? "active" : ""}" data-select-proj="${esc(p.name)}" type="button">
          <span class="status-dot ${dotCls}"></span>
          <span class="proj-name" title="${esc(p.workdir || p.name)}">${esc(p.name)}</span>
          <span class="proj-count">${count}</span>
          <span class="proj-edit" data-edit-proj="${esc(p.name)}" title="Edit project">${ico("edit")}</span>
        </button>`;
      }),
    ];
    document.getElementById("projectsNavList").innerHTML = items.join("");

    // Project datalist for modals
    document.getElementById("projectDatalist").innerHTML = projects
      .map((p) => `<option value="${esc(p.name)}"></option>`)
      .join("");

    // Runner footer card
    const dot = document.getElementById("railRunnerDot");
    dot.className = `status-dot ${r.paused ? "warn" : r.running ? "ok" : "bad"}`;
    const stateLabel = r.paused ? "Paused" : r.draining ? "Draining" : r.running ? "Running" : "Stopped";
    document.getElementById("railRunnerLabel").textContent = `Runner · ${stateLabel}`;
    document.getElementById("railRunnerSlots").textContent = `${r.active || 0}/${r.slots || 0} slots`;
    document.getElementById("railRunnerRam").textContent = `${r.free_gib ?? "?"} GiB free`;
    document.getElementById("btnRailPause").textContent = r.paused ? "Resume" : "Pause";

    const sseEl = document.getElementById("sseStatus");
    sseEl.classList.toggle("offline", !state.sseConnected);
    sseEl.querySelector(".conn-label").textContent = state.sseConnected ? "Live" : "Sync";
  }

  function renderTopbar(snap) {
    document.getElementById("viewTitle").textContent = VIEW_TITLES[state.activeView] || "AgentBoard";
    const crumb = document.getElementById("scopeBreadcrumb");
    if (state.selectedProject) {
      crumb.innerHTML = `<span class="crumb-sep">/</span>
        <span class="crumb-pill">${esc(state.selectedProject)} <button type="button" id="btnClearProjScope" title="Clear project filter">${ico("x")}</button></span>`;
    } else {
      crumb.innerHTML = `<span class="crumb-sep">/</span><span class="crumb-pill">All Projects</span>`;
    }

    const spend = Number((snap.usage || {}).today_usd || 0);
    document.getElementById("topSpendPill").querySelector(".spend-val").textContent = fmtUsd(spend);
  }

  // ------------------------------------------------------------------ View 1: Overseer
  const SILENT_MSG_RE = /^\s*(?:\*{1,2}|`)?(?:\[\s*(?:SILENT|SLENT|SILEN)\s*\]?|SILENT\s*:|NO_REPLY\b|HEARTBEAT_OK\b)/i;

  function isVisibleChatMessage(m) {
    const scope = String(m.scope || "");
    if (!(scope === "overseer" || scope.startsWith("project:") || scope.startsWith("goal:"))) {
      return false;
    }
    const body = String(m.body || "").trim();
    return !!body && !SILENT_MSG_RE.test(body);
  }

  function isLongChatMessage(body) {
    const txt = String(body || "");
    return txt.length > 650 || txt.split(/\r?\n/).length > 9;
  }

  function renderOverseer(snap) {
    const r = snap.runner || {};
    const projMap = Object.fromEntries((snap.projects || []).map((p) => [p.name, p]));
    const allGoals = snap.goals || [];
    const goals = state.goalFilter === "active"
      ? allGoals.filter((g) => g.status === "active" || g.status === "blocked")
      : allGoals;

    document.getElementById("goalsCountPill").textContent = String(goals.length);

    const globalSelected = state.selectedGoalId === null;
    const globalCard = `
      <div class="goal-card ${globalSelected ? "selected" : ""}" data-goal-id="">
        <div class="goal-card-top">
          <div class="goal-title">All / Global Overseer</div>
          <span class="badge indigo">Channel</span>
        </div>
        <div class="goal-tags">
          <span>${state.selectedProject ? `Project: ${esc(state.selectedProject)}` : "All projects"}</span>
          <span>·</span>
          <span>${allGoals.filter((g) => g.status === "active").length} active goals</span>
        </div>
      </div>
    `;

    const goalCards = goals.map((g) => {
      const donePct = g.tasks_total ? Math.round((g.tasks_done / g.tasks_total) * 100) : 0;
      const deadPct = g.tasks_total ? Math.round((g.tasks_dead / g.tasks_total) * 100) : 0;
      const proj = projMap[g.project] || {};
      const sel = state.selectedGoalId === g.id ? "selected" : "";
      return `
        <div class="goal-card ${sel}" data-goal-id="${esc(g.id)}">
          <div class="goal-card-top">
            <div class="goal-title">${esc(g.title)}</div>
            <span class="badge ${statusTone(g.status)}">${esc(g.status)}</span>
          </div>
          <div class="goal-tags">
            <span class="badge">${esc(g.project)}</span>
            ${proj.autonomy ? `<span>${esc(proj.autonomy)}</span>` : ""}
            ${proj.cost_mode ? `<span>· ${esc(proj.cost_mode)}</span>` : ""}
          </div>
          <div class="progress-bar">
            <div class="progress-fill" style="width:${donePct}%"></div>
            ${deadPct ? `<div class="progress-fill dead" style="width:${deadPct}%"></div>` : ""}
          </div>
          <div class="progress-meta mono">
            <span>${g.tasks_done}/${g.tasks_total} done${g.tasks_dead ? ` · ${g.tasks_dead} dead` : ""}</span>
            <span>${donePct}%</span>
          </div>
        </div>
      `;
    }).join("");

    document.getElementById("goalsList").innerHTML = globalCard + (goalCards || `
      <div class="empty-state">
        <div class="empty-title">No ${state.goalFilter === "active" ? "active " : ""}goals yet</div>
        <div class="empty-sub">Create a goal to kick off planning and task decomposition.</div>
      </div>
    `);

    // Conversation Header
    const activeGoal = allGoals.find((g) => g.id === state.selectedGoalId);
    const titleEl = document.getElementById("chatScopeTitle");
    const metaEl = document.getElementById("chatScopeMeta");
    if (activeGoal) {
      titleEl.textContent = activeGoal.title;
      metaEl.textContent = `Goal ${activeGoal.id} · ${activeGoal.project} · ${activeGoal.tasks_done}/${activeGoal.tasks_total} tasks done`;
    } else if (state.selectedProject) {
      titleEl.textContent = `Project Overseer · ${state.selectedProject}`;
      metaEl.textContent = `Scoped to project:${state.selectedProject} and global channel`;
    } else {
      titleEl.textContent = "Global Overseer";
      metaEl.textContent = `${(snap.projects || []).length} projects · ${r.active || 0}/${r.slots || 0} slots active`;
    }

    const pauseBtn = document.getElementById("btnChatPause");
    pauseBtn.innerHTML = `${ico(r.paused ? "play" : "pause")}<span>${r.paused ? "Resume" : "Pause"}</span>`;

    // Action Inbox / Proposal Approval Cards
    const inboxEl = document.getElementById("inboxStrip");
    if (inboxEl) {
      const inboxItems = (snap.inbox || []).filter((it) => {
        if (!["approval", "edit_approval", "repeat_paused"].includes(it.kind)) return false;
        if (state.selectedProject && it.project !== state.selectedProject) return false;
        return true;
      });
      if (!inboxItems.length) {
        inboxEl.classList.add("hidden");
        inboxEl.innerHTML = "";
      } else {
        inboxEl.classList.remove("hidden");
        inboxEl.innerHTML = `
          <div class="inbox-head">
            <span class="badge amber">${inboxItems.length} pending ${inboxItems.length === 1 ? "decision" : "decisions"}</span>
            <span class="meta-tag">Approve or deny proposed tasks &amp; edits before they run</span>
          </div>
          <div class="inbox-cards">
            ${inboxItems.map((it) => {
              const isEdit = it.kind === "edit_approval";
              const isRepeat = it.kind === "repeat_paused";
              const kindLabel = isEdit ? "Change this task?" : isRepeat ? "Recurring task paused" : "Schedule / run this task?";
              const metaBits = [];
              if (it.project) metaBits.push(it.project);
              if (it.recur_every) metaBits.push(`every ${it.recur_every}`);
              if (it.max_runs) metaBits.push(`max ${it.max_runs} runs`);
              if (it.watch_cmd) metaBits.push(`watch: ${String(it.watch_cmd).slice(0, 40)}`);
              let diffHtml = "";
              if (isEdit && it.changes && typeof it.changes === "object") {
                const rows = Object.entries(it.changes).map(([field, ch]) =>
                  `<div class="inbox-diff-row"><span class="mono">${esc(field)}</span>: <span class="diff-old">${esc(JSON.stringify(ch.old))}</span> → <span class="diff-new">${esc(JSON.stringify(ch.new))}</span></div>`
                ).join("");
                diffHtml = `<div class="inbox-diff">${rows}</div>`;
              }
              return `
                <div class="inbox-card" data-open-task="${esc(it.id)}">
                  <div class="inbox-card-top">
                    <span class="badge ${isEdit ? "indigo" : "amber"}">${kindLabel}</span>
                    <span class="id-chip">${esc(it.id)}</span>
                    ${metaBits.length ? `<span class="meta-tag mono">${esc(metaBits.join(" · "))}</span>` : ""}
                  </div>
                  <div class="inbox-card-title">${esc(it.title)}</div>
                  ${it.detail && !isEdit ? `<div class="inbox-card-detail">${esc(it.detail)}</div>` : ""}
                  ${diffHtml}
                  <div class="inbox-actions" onclick="event.stopPropagation()">
                    <button class="btn btn-primary btn-sm" data-inbox-act="approve" data-tid="${esc(it.id)}" type="button">${ico("check")}<span>${isRepeat ? "Resume" : "Approve"}</span></button>
                    ${!isEdit && !isRepeat ? `<button class="btn btn-secondary btn-sm" data-inbox-act="approve_always" data-tid="${esc(it.id)}" type="button">Always (${esc(it.project)})</button>` : ""}
                    <button class="btn btn-danger btn-sm" data-inbox-act="deny" data-tid="${esc(it.id)}" type="button">${ico("x")}<span>Deny</span></button>
                  </div>
                </div>
              `;
            }).join("")}
          </div>
        `;
      }
    }

    // Messages: strictly exclude task:* chatter and [SILENT] / empty messages
    const projectGoalScopes = new Set(
      allGoals
        .filter((g) => !state.selectedProject || g.project === state.selectedProject)
        .map((g) => `goal:${g.id}`)
    );
    const exactScope = state.selectedGoalId
      ? `goal:${state.selectedGoalId}`
      : (state.selectedProject ? `project:${state.selectedProject}` : "overseer");

    const msgs = (snap.messages || []).filter((m) => {
      if (!isVisibleChatMessage(m)) return false;
      const sc = String(m.scope || "");
      if (state.selectedGoalId) return sc === exactScope;
      if (state.selectedProject) {
        return sc === exactScope || sc === "overseer" || projectGoalScopes.has(sc);
      }
      return true;
    });

    const chatEl = document.getElementById("chatLog");
    const wasNearBottom = chatEl.scrollHeight - chatEl.scrollTop - chatEl.clientHeight < 80;

    if (!msgs.length) {
      chatEl.innerHTML = `
        <div class="empty-state" style="margin:auto;">
          <span class="empty-ico">${ico("sparkles")}</span>
          <div class="empty-title">Overseer Studio Ready</div>
          <div class="empty-sub">Ask for a status digest, unblock failed tasks, review route spend, or click a starter prompt below.</div>
        </div>
      `;
    } else {
      chatEl.innerHTML = msgs.map((m, idx) => {
        const bodyStr = String(m.body || "");
        const isLong = isLongChatMessage(bodyStr);
        const msgKey = String(m.id ?? `${m.scope || "overseer"}:${m.ts || idx}:${idx}`);
        const expanded = state.expandedChatMsgs.has(msgKey);
        const showScopeBadge = m.scope && m.scope !== exactScope;
        return `
        <article class="msg-card ${esc(m.role)}">
          <div class="msg-head">
            <span class="msg-author">${esc(m.author)}</span>
            ${showScopeBadge ? `<span class="badge">${esc(m.scope)}</span>` : ""}
            <span class="mono" style="margin-left:auto" title="${esc(fmtClock(m.ts))}">${fmtRelTime(m.ts)}</span>
          </div>
          <div class="msg-body-wrap${isLong ? (expanded ? " expanded" : " collapsed") : ""}">
            ${renderMarkdown(bodyStr)}
          </div>
          ${isLong ? `<button type="button" class="msg-expand-btn" data-toggle-msg="${esc(msgKey)}">${expanded ? "Show less" : "Show more"}</button>` : ""}
        </article>
      `;
      }).join("");
    }

    if (wasNearBottom || msgs.length !== lastChatCount) {
      chatEl.scrollTop = chatEl.scrollHeight;
    }
    lastChatCount = msgs.length;
  }

  // ------------------------------------------------------------------ View 2: Board & DAG
  function renderBoard(snap) {
    const projSel = document.getElementById("boardProjectFilter");
    const curProj = projSel.value;
    projSel.innerHTML = ['<option value="">All Projects</option>']
      .concat((snap.projects || []).map((p) => `<option value="${esc(p.name)}">${esc(p.name)}</option>`))
      .join("");
    projSel.value = curProj || state.selectedProject || "";

    const goalSel = document.getElementById("boardGoalFilter");
    goalSel.innerHTML = ['<option value="">All Goals</option>']
      .concat((snap.goals || []).map((g) => `<option value="${esc(g.id)}">${esc(g.title)} (${esc(g.id)})</option>`))
      .join("");
    goalSel.value = state.boardGoalId;

    const kanbanBox = document.getElementById("boardKanbanContainer");
    const dagBox = document.getElementById("boardDagContainer");
    kanbanBox.classList.toggle("hidden", state.boardMode !== "kanban");
    dagBox.classList.toggle("hidden", state.boardMode !== "dag");

    document.querySelectorAll("#boardModeToggle .seg-btn").forEach((b) => {
      const active = b.dataset.mode === state.boardMode;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });

    if (state.boardMode === "kanban") {
      renderKanban(snap);
    } else {
      renderDag(state.waves);
    }
  }

  function renderKanban(snap) {
    const projFilter = document.getElementById("boardProjectFilter").value;
    const goalFilter = state.boardGoalId;
    const q = state.boardSearch.trim().toLowerCase();

    const filtered = (snap.tasks || []).filter((t) => {
      if (projFilter && t.project !== projFilter) return false;
      if (goalFilter && t.goal_id !== goalFilter) return false;
      if (q) {
        const hay = `${t.id} ${t.title} ${t.type} ${t.complexity} ${t.project} ${t.hold_reason || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const lanes = [
      { key: "ready", label: "Ready", dot: "ok" },
      { key: "running", label: "Running", dot: "info" },
      { key: "waiting", label: "Waiting", dot: "warn" },
      { key: "done", label: "Done", dot: "ok" },
      { key: "dead", label: "Dead", dot: "bad" },
    ];
    const buckets = { ready: [], running: [], waiting: [], done: [], dead: [] };
    for (const t of filtered) {
      const k = buckets[t.state] ? t.state : (t.status === "cancelled" ? "dead" : "waiting");
      buckets[k].push(t);
    }

    const goalTitles = Object.fromEntries((snap.goals || []).map((g) => [g.id, g.title]));

    document.getElementById("boardLanes").innerHTML = lanes.map((lane) => {
      const list = buckets[lane.key];
      const cards = list.map((t) => {
        const isApproval = t.status === "open" && ["awaiting_approval", "awaiting_edit_approval", "repeat_output_paused"].includes(t.hold_reason);
        const canRetry = !isApproval && (t.status === "dead" || !!t.hold_reason || t.status === "cancelled");
        const canCancel = !isApproval && (t.status === "open" || t.status === "claimed");
        return `
          <div class="task-card" data-open-task="${esc(t.id)}">
            <div class="task-card-top">
              <div style="display:flex;align-items:center;gap:6px;">
                <span class="badge">${esc(t.type)}</span>
                <span class="complexity-dot complexity-${esc(t.complexity)}" title="Complexity: ${esc(t.complexity)}"></span>
              </div>
              <span class="id-chip">${esc(t.id)}</span>
            </div>
            <div class="task-card-title">${esc(t.title)}</div>
            <div class="task-card-meta">
              ${t.goal_id ? `<span class="badge indigo" title="${esc(goalTitles[t.goal_id] || t.goal_id)}">${esc(t.goal_id)}</span>` : ""}
              ${(t.deps || []).length ? `<span>deps: ${t.deps.length}</span>` : ""}
              ${t.recur_every ? `<span class="badge cyan mono">↻ ${esc(t.recur_every)}</span>` : ""}
              ${t.route_pin ? `<span class="mono">${esc(t.route_pin)}</span>` : ""}
              ${t.hold_reason ? `<span class="badge amber">${esc(t.hold_reason)}</span>` : ""}
              ${t.state === "running" && t.status === "open" && t.park ? `<span class="badge emerald" title="${esc(t.park.note || "")}">background job${t.park.pid ? ` · pid ${esc(t.park.pid)}` : ""}</span>` : ""}
            </div>
            ${(isApproval || canRetry || canCancel) ? `
              <div class="task-card-actions" onclick="event.stopPropagation()">
                ${isApproval ? `<button class="btn-mini" data-task-action="approve" data-tid="${esc(t.id)}" type="button">Approve</button>` : ""}
                ${isApproval ? `<button class="btn-mini" data-task-action="deny" data-tid="${esc(t.id)}" type="button">Deny</button>` : ""}
                ${canRetry ? `<button class="btn-mini" data-task-action="retry" data-tid="${esc(t.id)}" type="button">Retry</button>` : ""}
                ${canCancel ? `<button class="btn-mini" data-task-action="cancel" data-tid="${esc(t.id)}" type="button">Cancel</button>` : ""}
              </div>
            ` : ""}
          </div>
        `;
      }).join("");

      return `
        <div class="kanban-col">
          <div class="kanban-col-head">
            <div class="kanban-col-title">
              <span class="status-dot ${lane.dot}"></span>
              <span>${lane.label}</span>
            </div>
            <span class="count-pill">${list.length}</span>
          </div>
          ${cards || '<div class="meta-tag" style="padding:12px 4px;text-align:center;">Empty</div>'}
        </div>
      `;
    }).join("");
  }

  function renderDag(waves) {
    const summaryEl = document.getElementById("dagSummary");
    const graphEl = document.getElementById("dagGraph");
    if (!waves) {
      summaryEl.innerHTML = '<span class="meta-tag">Loading dependency waves…</span>';
      graphEl.innerHTML = "";
      return;
    }

    const totalWork = fmtDur(waves.total_work_s);
    const critDur = fmtDur(waves.critical_path_s);
    const par = waves.parallelism !== null && waves.parallelism !== undefined ? `${waves.parallelism}x` : "-";
    const wall = fmtDur(waves.wall_lower_bound_s);
    const lim = waves.limited_by || "-";

    summaryEl.innerHTML = `
      <div class="dag-stat-pill"><span class="lbl">Total Work</span><span class="val mono">${totalWork}</span></div>
      <div class="dag-stat-pill"><span class="lbl">Critical Path</span><span class="val mono">${critDur}</span></div>
      <div class="dag-stat-pill"><span class="lbl">Parallelism</span><span class="val mono">${par}</span></div>
      <div class="dag-stat-pill"><span class="lbl">Wall Bound</span><span class="val mono">${wall} (${esc(lim)})</span></div>
    `;

    const waveList = waves.waves || [];
    if (!waveList.length) {
      graphEl.innerHTML = `
        <div class="empty-state" style="min-height:380px;">
          <span class="empty-ico">${ico("git-branch")}</span>
          <div class="empty-title">No unfinished tasks in dependency graph</div>
          <div class="empty-sub">Open and running tasks appear here arranged by execution wave and critical path.</div>
        </div>
      `;
      return;
    }

    const critSet = new Set((waves.critical_path || []).map((c) => c.id));
    const critEdges = new Set();
    const critArr = waves.critical_path || [];
    for (let i = 0; i < critArr.length - 1; i += 1) {
      critEdges.add(`${critArr[i].id}->${critArr[i + 1].id}`);
    }

    const NODE_W = 216;
    const NODE_H = 84;
    const COL_GAP = 84;
    const ROW_GAP = 22;
    const PAD_X = 28;
    const HEADER_H = 44;
    const PAD_Y = 24;

    const maxRows = Math.max(1, ...waveList.map((w) => (w.tasks || []).length));
    const width = Math.max(680, PAD_X * 2 + waveList.length * NODE_W + Math.max(0, waveList.length - 1) * COL_GAP);
    const height = Math.max(420, HEADER_H + maxRows * NODE_H + Math.max(0, maxRows - 1) * ROW_GAP + PAD_Y);

    const pos = {};
    const waveHeaders = [];
    const nodesHtml = [];

    waveList.forEach((w, wIdx) => {
      const x = PAD_X + wIdx * (NODE_W + COL_GAP);
      waveHeaders.push(`<div class="dag-wave-label" style="left:${x}px;">Wave ${w.wave} · ${w.width}</div>`);
      (w.tasks || []).forEach((t, rIdx) => {
        const y = HEADER_H + rIdx * (NODE_H + ROW_GAP);
        pos[t.id] = { x, y };
        const isCrit = state.highlightCritical && critSet.has(t.id);
        const dim = state.highlightCritical && critSet.size > 0 && !isCrit ? "dim" : "";
        const stTone = t.status === "claimed" ? "info" : t.hold_reason ? "warn" : "ok";
        nodesHtml.push(`
          <div class="dag-node ${isCrit ? "critical" : ""} ${dim}"
               data-dag-node="${esc(t.id)}"
               data-open-task="${esc(t.id)}"
               style="left:${x}px;top:${y}px;width:${NODE_W}px;height:${NODE_H}px;">
            <div class="dag-node-top">
              <span style="display:flex;align-items:center;gap:6px;">
                <span class="status-dot ${stTone}"></span>
                <span class="badge">${esc(t.type || "task")}</span>
              </span>
              <span class="mono meta-tag">${esc(t.id)}</span>
            </div>
            <div class="dag-node-title" title="${esc(t.title)}">${esc(t.title)}</div>
            <div class="dag-node-foot">
              <span>${esc(t.status)}${t.hold_reason ? ` · ${esc(t.hold_reason)}` : ""}</span>
              <span class="mono">${fmtDur(t.est_s)}</span>
            </div>
          </div>
        `);
      });
    });

    const edgesSvg = (waves.edges || []).map((e) => {
      const src = pos[e.from];
      const dst = pos[e.to];
      if (!src || !dst) return "";
      const x1 = src.x + NODE_W;
      const y1 = src.y + NODE_H / 2;
      const x2 = dst.x;
      const y2 = dst.y + NODE_H / 2;
      const dx = Math.max(36, Math.abs(x2 - x1) * 0.5);
      const d = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
      const isCrit = state.highlightCritical && critEdges.has(`${e.from}->${e.to}`);
      const dim = state.highlightCritical && critSet.size > 0 && !isCrit ? "dim" : "";
      const marker = isCrit ? "url(#dagArrowCrit)" : "url(#dagArrow)";
      return `<path class="dag-edge ${isCrit ? "critical" : ""} ${dim}" data-from="${esc(e.from)}" data-to="${esc(e.to)}" d="${d}" marker-end="${marker}" />`;
    }).join("");

    graphEl.innerHTML = `
      <div class="dag-canvas" style="width:${width}px;height:${height}px;">
        <svg class="dag-svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}">
          <defs>
            <marker id="dagArrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 1.5 L 8 5 L 0 8.5 z" fill="rgba(139,149,167,0.55)" />
            </marker>
            <marker id="dagArrowCrit" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 1.5 L 8 5 L 0 8.5 z" fill="#818cf8" />
            </marker>
          </defs>
          ${edgesSvg}
        </svg>
        ${waveHeaders.join("")}
        ${nodesHtml.join("")}
      </div>
    `;
  }

  // ------------------------------------------------------------------ View 3: Running
  function renderRunning(snap) {
    const r = snap.runner || {};
    const children = r.children || [];
    const jobs = r.jobs || [];

    const isBg = (j) => ["pid", "file"].includes((j.park || {}).kind);
    jobs.sort((a, b) => Number(isBg(b)) - Number(isBg(a)));
    const bgCount = jobs.filter(isBg).length;
    document.getElementById("runningChildrenCount").textContent = String(children.length);
    document.getElementById("parkedJobsCount").textContent = bgCount ? `${bgCount} running` : String(jobs.length);

    const nowSec = Date.now() / 1000;
    document.getElementById("runningChildrenList").innerHTML = children.length
      ? children.map((c) => {
          const elapsed = c.started_at ? Math.max(0, nowSec - c.started_at) : (c.elapsed_s || 0);
          const sel = state.selectedTailRun === c.run_id ? "selected" : "";
          return `
            <div class="run-card ${sel}" data-select-run="${c.run_id}">
              <div class="run-card-head">
                <div style="display:flex;align-items:center;gap:7px;min-width:0;">
                  <span class="status-dot ok"></span>
                  <strong class="mono">#${c.run_id}</strong>
                  <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(c.title || c.scope)}</span>
                </div>
                <span class="mono badge emerald" data-live-timer="${c.started_at || ""}">${fmtDur(elapsed)}</span>
              </div>
              <div class="run-card-meta">
                <span class="badge">${esc(c.harness)}</span>
                ${c.model ? `<span class="mono">${esc(c.model)}</span>` : ""}
                ${c.task_id ? `<button type="button" class="id-chip" data-open-task="${esc(c.task_id)}" onclick="event.stopPropagation()">${esc(c.task_id)}</button>` : ""}
                ${c.stall ? `<span class="badge rose">${esc(c.stall)}</span>` : ""}
                <button type="button" class="btn btn-danger btn-sm" style="margin-left:auto;height:22px;padding:0 7px;font-size:11px;" data-kill-run="${c.run_id}" onclick="event.stopPropagation()">Kill</button>
              </div>
            </div>
          `;
        }).join("")
      : `<div class="empty-state">
          <div class="empty-title">No active runs</div>
          <div class="empty-sub">Workers launched by the runner will stream live status here.</div>
        </div>`;

    document.getElementById("parkedJobsList").innerHTML = jobs.length
      ? jobs.map((j) => {
          const pk = j.park || {};
          const bg = isBg(j);
          const since = pk.at ? Math.max(0, nowSec - pk.at) : 0;
          const what = pk.kind === "pid" ? `pid ${pk.pid}` : pk.kind === "file" ? "waiting on file" : (pk.kind || "parked");
          return `
          <div class="run-card" data-open-task="${esc(j.task_id)}">
            <div class="run-card-head">
              <div style="display:flex;align-items:center;gap:7px;min-width:0;">
                <span class="status-dot ${bg ? "ok" : "warn"}"></span>
                <strong style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(j.title)}</strong>
              </div>
              <span class="badge ${bg ? "emerald" : "amber"}"${bg && pk.at ? ` data-live-timer="${pk.at}"` : ""}>${bg ? fmtDur(since) : esc(what)}</span>
            </div>
            <div class="run-card-meta">
              <span class="id-chip">${esc(j.task_id)}</span>
              <span>${esc(j.project)}</span>
              ${bg ? `<span class="mono">background job · ${esc(what)}</span>` : ""}
              ${pk.note ? `<span>${esc(pk.note)}</span>` : ""}
            </div>
          </div>
        `;
        }).join("")
      : `<div class="meta-tag" style="padding:8px 2px;">No parked jobs.</div>`;

    renderTailViewer(children);
  }

  function renderTailViewer(children = []) {
    const dot = document.getElementById("tailStatusDot");
    const titleEl = document.getElementById("tailTitle");
    const metaEl = document.getElementById("tailRefreshMeta");
    const viewer = document.getElementById("tailViewer");

    if (!state.selectedTailRun) {
      dot.className = "status-dot";
      titleEl.textContent = "Live Output Tail";
      metaEl.textContent = "Idle";
      viewer.innerHTML = `
        <div class="empty-state">
          <span class="empty-ico">${ico("terminal")}</span>
          <div class="empty-title">No active run selected</div>
          <div class="empty-sub">Select a live run on the left to stream its output log.</div>
        </div>
      `;
      return;
    }

    const activeChild = children.find((c) => c.run_id === state.selectedTailRun);
    dot.className = `status-dot ${activeChild ? "ok" : "info"}`;
    titleEl.textContent = activeChild
      ? `Run #${activeChild.run_id} · ${activeChild.harness}${activeChild.model ? `/${activeChild.model}` : ""}`
      : `Run #${state.selectedTailRun}`;
    metaEl.textContent = `Updated ${fmtClock(Date.now() / 1000)}`;

    const text = (state.tailData && state.tailData.text) || "";
    if (!text.trim()) {
      viewer.innerHTML = `<div class="empty-state"><div class="empty-title">Waiting for output…</div><div class="empty-sub">Run #${state.selectedTailRun} has not emitted log lines yet.</div></div>`;
      return;
    }

    const lines = text.split("\n");
    viewer.innerHTML = lines.map((ln, idx) => `
      <div class="term-line"><span class="term-ln">${idx + 1}</span><span class="term-txt">${esc(ln)}</span></div>
    `).join("");

    if (document.getElementById("tailAutoScroll").checked) {
      viewer.scrollTop = viewer.scrollHeight;
    }
  }

  // ------------------------------------------------------------------ View 4: Routes & Cost
  function renderRoutes(snap) {
    const routes = snap.routes || [];
    const usage = snap.usage || {};
    const win24 = (usage.windows || {})["24h"] || {};
    const healthyCount = routes.filter((rt) => rt.enabled && rt.health_state === "healthy").length;

    const rates = routes
      .map((rt) => (rt.stats || {}).accepted_rate)
      .filter((v) => v !== null && v !== undefined);
    const outcomesTot = (state.outcomes || {}).totals;
    const avgAcc = outcomesTot && outcomesTot.runs > 0
      ? `${Math.round((outcomesTot.accepted_rate || 0) * 100)}%`
      : (rates.length ? `${Math.round((rates.reduce((a, b) => a + b, 0) / rates.length) * 100)}%` : "-");

    const tok24 = (win24.input || 0) + (win24.output || 0) + (win24.cache_read || 0) + (win24.cache_write || 0);

    document.getElementById("routesKpis").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">Today's Spend</div>
        <div class="kpi-value mono">${fmtUsd(usage.today_usd || 0)}</div>
        <div class="kpi-sub">Across active runs &amp; usage</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Healthy Routes</div>
        <div class="kpi-value mono">${healthyCount}/${routes.length}</div>
        <div class="kpi-sub">${routes.length - healthyCount} degraded / disabled</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">Avg Acceptance Rate</div>
        <div class="kpi-value mono">${avgAcc}</div>
        <div class="kpi-sub">${outcomesTot ? `${outcomesTot.accepted}/${outcomesTot.runs} accepted (${state.outcomesSince})` : "Based on scored runs"}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">24h Tokens</div>
        <div class="kpi-value mono">${fmtNum(tok24)}</div>
        <div class="kpi-sub">Out: ${fmtNum(win24.output || 0)} · In: ${fmtNum(win24.input || 0)}</div>
      </div>
    `;

    const q = state.routeSearch.trim().toLowerCase();
    const filteredRoutes = routes.filter((rt) => {
      if (!q) return true;
      return `${rt.route_key} ${rt.harness} ${rt.model} ${rt.bucket} ${rt.tier_hint}`.toLowerCase().includes(q);
    });
    document.getElementById("routesCountPill").textContent = String(filteredRoutes.length);

    const nowSec = Date.now() / 1000;
    document.getElementById("routesTableBody").innerHTML = filteredRoutes.length
      ? filteredRoutes.map((rt) => {
          const st = rt.stats || {};
          const accPct = st.accepted_rate !== undefined && st.accepted_rate !== null ? Math.round(st.accepted_rate * 100) : null;
          const cpa = st.cost_per_accepted !== undefined && st.cost_per_accepted !== null ? fmtUsd(st.cost_per_accepted, 3) : "-";
          const cdRem = rt.cooldown_until && Number(rt.cooldown_until) > nowSec ? Math.round(Number(rt.cooldown_until) - nowSec) : 0;
          const tierTone = rt.tier_hint === "frontier" ? "indigo" : rt.tier_hint === "strong" ? "cyan" : rt.tier_hint === "eco" ? "emerald" : "";

          return `
            <tr>
              <td>
                <div style="font-weight:600;" class="mono">${esc(rt.route_key)}</div>
                <div class="meta-tag">${esc(rt.harness)}${rt.model ? ` · ${esc(rt.model)}` : ""}${rt.bucket ? ` · bucket:${esc(rt.bucket)}` : ""}</div>
              </td>
              <td><span class="badge ${tierTone}">${esc(rt.tier_hint || "standard")}</span></td>
              <td class="num mono">${rt.cost_rank ?? "-"}</td>
              <td>
                ${accPct !== null ? `
                  <div class="acc-meter">
                    <div class="acc-bar"><span style="width:${accPct}%"></span></div>
                    <span class="mono">${accPct}%</span>
                    <span class="meta-tag mono">(${st.runs || 0})</span>
                  </div>
                ` : '<span class="meta-tag">No runs</span>'}
              </td>
              <td class="num mono">${cpa}</td>
              <td>
                <span class="badge ${statusTone(rt.health_state)}">
                  <span class="status-dot ${rt.health_state === "healthy" ? "ok" : rt.health_state === "disabled" ? "" : "warn"}"></span>
                  ${esc(rt.health_state)}
                </span>
                ${cdRem > 0 ? `<div class="meta-tag mono">cd: ${fmtDur(cdRem)}</div>` : ""}
              </td>
              <td class="right">
                <label class="toggle-switch" title="${rt.enabled ? "Disable route" : "Enable route"}">
                  <input type="checkbox" ${rt.enabled ? "checked" : ""} data-toggle-route="${esc(rt.route_key)}" />
                  <span class="toggle-track"></span>
                </label>
              </td>
            </tr>
          `;
        }).join("")
      : `<tr><td colspan="7"><div class="empty-state"><div class="empty-title">No routes found</div><div class="empty-sub">Click Discover Routes to probe local harnesses and endpoints.</div></div></td></tr>`;

    // Quota Buckets
    const buckets = usage.buckets || [];
    const max7dOut = Math.max(1, ...buckets.map((b) => ((b["7d"] || {}).output || 0)));
    document.getElementById("bucketsGrid").innerHTML = buckets.length
      ? buckets.map((b) => {
          const w5 = b["5h"] || {};
          const w24 = b["24h"] || {};
          const w7 = b["7d"] || {};
          const subWins = Array.isArray(b.windows) ? b.windows : [];
          return `
            <div class="bucket-card">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
                <strong class="mono">${esc(b.bucket)}</strong>
                ${b.cap_hit ? `<span class="badge rose">${esc(b.cap_hit)}</span>` : b.limit ? `<span class="badge amber">${esc(b.limit.kind)}</span>` : '<span class="badge emerald">ok</span>'}
              </div>
              ${subWins.length ? `
                <div style="display:flex;gap:5px;flex-wrap:wrap;">
                  ${subWins.map((sw) => {
                    const pct = Math.round(Number(sw.used || 0));
                    const tone = pct >= 90 ? "rose" : pct >= 70 ? "amber" : "indigo";
                    return `<span class="badge ${tone} mono">${esc(sw.name)}: ${pct}%</span>`;
                  }).join("")}
                </div>
              ` : ""}
              <div class="bucket-bars mono">
                ${[["5h", w5], ["24h", w24], ["7d", w7]].map(([lbl, w]) => {
                  const outTok = w.output || 0;
                  const pct = Math.min(100, Math.round((outTok / max7dOut) * 100));
                  return `<div class="bucket-row">
                    <span class="meta-tag">${lbl}</span>
                    <div class="bucket-track"><div class="bucket-fill" style="width:${pct}%"></div></div>
                    <span class="num">${fmtNum(outTok)}</span>
                  </div>`;
                }).join("")}
              </div>
              <div class="meta-tag mono">24h spend: ${fmtUsd(w24.cost_usd || 0)} · 7d: ${fmtUsd(w7.cost_usd || 0)}</div>
            </div>
          `;
        }).join("")
      : '<div class="empty-state"><div class="empty-title">No bucket usage yet</div><div class="empty-sub">Token and spend metrics will appear as runs complete.</div></div>';

    renderOutcomesChart();
  }

  function renderOutcomesChart() {
    const rep = state.outcomes;
    const totalsEl = document.getElementById("outcomesTotals");
    const chartEl = document.getElementById("outcomesChart");
    if (!rep) {
      totalsEl.textContent = "Loading…";
      chartEl.innerHTML = "";
      return;
    }

    const tot = rep.totals || {};
    totalsEl.textContent = `${tot.accepted || 0}/${tot.runs || 0} accepted · ${fmtUsd(tot.usd || 0)}`;

    const groups = (rep.groups || []).slice(0, 8);
    if (!groups.length) {
      chartEl.innerHTML = '<div class="empty-state"><div class="empty-title">No run outcomes in window</div><div class="empty-sub">Try expanding the timeframe or dispatching tasks.</div></div>';
      return;
    }

    const maxRuns = Math.max(1, ...groups.map((g) => g.runs || 0));
    const rowH = 34;
    const labelW = 175;
    const barW = 210;
    const rightW = 90;
    const svgW = labelW + barW + rightW;
    const svgH = groups.length * rowH + 10;

    const rowsSvg = groups.map((g, idx) => {
      const y = idx * rowH + 6;
      const grp = g.group || {};
      const label = [grp.type, grp.route || grp.harness].filter((x) => x && x !== "-").join(" · ") || "default";
      const shortLabel = label.length > 24 ? label.slice(0, 22) + "…" : label;
      const totalW = Math.max(2, Math.round(((g.runs || 0) / maxRuns) * barW));
      const accW = Math.round(((g.accepted || 0) / Math.max(1, g.runs || 1)) * totalW);
      const failW = Math.max(0, totalW - accW);
      const usdText = g.usd !== null && g.usd !== undefined ? fmtUsd(g.usd) : "-";

      return `
        <g transform="translate(0, ${y})">
          <text x="0" y="16" fill="#cbd5e1" font-size="11.5" font-family="var(--font-mono)">${esc(shortLabel)}</text>
          <rect x="${labelW}" y="5" width="${barW}" height="14" rx="4" fill="rgba(255,255,255,0.05)" />
          <rect x="${labelW}" y="5" width="${accW}" height="14" rx="4" fill="#10b981" />
          ${failW > 0 ? `<rect x="${labelW + accW}" y="5" width="${failW}" height="14" rx="3" fill="#f43f5e" opacity="0.85" />` : ""}
          <text x="${labelW + barW + 10}" y="16" fill="#8b95a7" font-size="11" font-family="var(--font-mono)">${g.accepted}/${g.runs} · ${usdText}</text>
        </g>
      `;
    }).join("");

    chartEl.innerHTML = `
      <div style="overflow-x:auto;">
        <svg width="100%" viewBox="0 0 ${svgW} ${svgH}" style="min-width:420px;display:block;">
          ${rowsSvg}
        </svg>
      </div>
    `;
  }

  // ------------------------------------------------------------------ View 5: System & Feed
  function renderSystem(snap) {
    const r = snap.runner || {};
    const cfgVals = (state.config || {}).values || {};
    const minFree = Number(cfgVals.min_free_gib ?? 6.0);
    const freeGib = Number(r.free_gib ?? 0);
    const ramPct = Math.min(100, Math.round((freeGib / Math.max(16, minFree * 4, freeGib + 4)) * 100));

    document.getElementById("runnerControlPanel").innerHTML = `
      <div class="panel-head">
        <div class="panel-title-wrap">
          <h2>Runner Control</h2>
          <span class="badge ${r.paused ? "amber" : r.running ? "emerald" : "rose"}">
            ${r.paused ? "Paused" : r.draining ? "Draining" : r.running ? "Running" : "Stopped"}
          </span>
        </div>
        <span class="meta-tag mono">PID ${r.pid || "-"} · hb ${r.heartbeat_age_s !== null && r.heartbeat_age_s !== undefined ? `${r.heartbeat_age_s}s` : "-"}</span>
      </div>
      <div class="runner-ctrl-grid">
        <div class="ctrl-actions">
          <button class="btn btn-secondary btn-sm" data-runner-act="pause" type="button" ${r.paused ? "disabled" : ""}>${ico("pause")}<span>Pause</span></button>
          <button class="btn btn-secondary btn-sm" data-runner-act="resume" type="button" ${!r.paused && !r.draining ? "disabled" : ""}>${ico("play")}<span>Resume</span></button>
          <button class="btn btn-secondary btn-sm" data-runner-act="drain" type="button">Drain</button>
          <button class="btn btn-secondary btn-sm" data-runner-act="reload" type="button">${ico("refresh")}<span>Reload</span></button>
          <button class="btn btn-primary btn-sm" id="btnSysSelfheal" type="button">${ico("shield")}<span>Run Self-Heal</span></button>
        </div>
        <div class="stepper-wrap">
          <div>
            <div style="font-weight:600;">Worker Slots</div>
            <div class="meta-tag">Active: <span class="mono">${r.active || 0}</span> · Max concurrent runs</div>
          </div>
          <div class="stepper">
            <button class="btn btn-secondary btn-sm" data-slot-delta="-1" type="button">-</button>
            <span class="stepper-val mono">${r.slots || 0}</span>
            <button class="btn btn-secondary btn-sm" data-slot-delta="1" type="button">+</button>
          </div>
        </div>
        <div class="ram-gauge">
          <div class="ram-gauge-head">
            <span>System Available RAM</span>
            <span class="mono"><strong>${r.free_gib ?? "?"} GiB</strong> free (min ${minFree} GiB)</span>
          </div>
          <div class="ram-track"><div class="ram-fill" style="width:${ramPct}%"></div></div>
        </div>
      </div>
    `;

    // Resources
    const resources = snap.resources || [];
    document.getElementById("resourcesGrid").innerHTML = resources.length
      ? `<div class="res-grid">${resources.map((res) => `
          <div class="res-card">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
              <strong class="mono">${esc(res.name)}</strong>
              <span class="badge ${res.down ? "rose" : "emerald"}">${esc(res.status || "ok")}</span>
            </div>
            <div class="meta-tag mono">Used ${res.used}/${res.capacity} · Avail ${res.available}</div>
            ${res.lock_held ? `<div class="meta-tag mono" style="margin-top:4px;">Lock PID: ${esc(res.lock_pid || "?")}</div>` : ""}
          </div>
        `).join("")}</div>`
      : `<div class="empty-state" style="padding:20px;"><div class="empty-title">No resource pools configured</div><div class="empty-sub">Named resource caps and external locks appear here when configured.</div></div>`;

    renderConfigTable();
    renderFeed(snap);
  }

  function renderConfigTable() {
    const tbody = document.getElementById("configTableBody");
    const btnAdv = document.getElementById("btnToggleAdvancedCfg");
    btnAdv.textContent = state.showAdvancedCfg ? "Hide Advanced" : "Show Advanced";

    if (!state.config) {
      tbody.innerHTML = '<tr><td colspan="4" class="meta-tag">Loading config…</td></tr>';
      return;
    }

    // Avoid wiping an actively focused config input
    if (document.activeElement && tbody.contains(document.activeElement)) {
      return;
    }

    const rows = state.showAdvancedCfg
      ? [...(state.config.essential || []), ...(state.config.advanced || [])]
      : (state.config.essential || []);

    tbody.innerHTML = rows.map((item) => {
      let inputHtml = "";
      if (item.type === "bool") {
        inputHtml = `<label class="toggle-switch">
          <input type="checkbox" ${item.value ? "checked" : ""} data-cfg-input="${esc(item.key)}" data-cfg-type="bool" />
          <span class="toggle-track"></span>
          <span class="mono">${item.value ? "true" : "false"}</span>
        </label>`;
      } else if (item.choices && item.choices.length) {
        inputHtml = `<select class="cfg-input" data-cfg-input="${esc(item.key)}" data-cfg-type="${esc(item.type)}">
          ${item.choices.map((c) => `<option value="${esc(c)}" ${String(item.value) === String(c) ? "selected" : ""}>${esc(c || "(empty)")}</option>`).join("")}
        </select>`;
      } else if (item.type === "dict") {
        inputHtml = `<input class="cfg-input mono" type="text" value="${esc(JSON.stringify(item.value || {}))}" data-cfg-input="${esc(item.key)}" data-cfg-type="dict" />`;
      } else {
        const itype = item.type === "int" || item.type === "float" ? "number" : "text";
        const step = item.type === "float" ? "0.1" : "1";
        inputHtml = `<input class="cfg-input mono" type="${itype}" ${itype === "number" ? `step="${step}"` : ""} value="${esc(item.value ?? "")}" data-cfg-input="${esc(item.key)}" data-cfg-type="${esc(item.type)}" />`;
      }

      return `
        <tr>
          <td>
            <div class="mono" style="font-weight:600;">${esc(item.key)}</div>
            <div class="meta-tag">${esc(item.tier)} · ${esc(item.type)}</div>
          </td>
          <td>${inputHtml}</td>
          <td class="meta-tag">${esc(item.description)}</td>
          <td class="right"><button class="btn btn-secondary btn-sm" data-cfg-save="${esc(item.key)}" type="button">Save</button></td>
        </tr>
      `;
    }).join("");
  }

  function renderFeed(snap) {
    const q = state.feedSearch.trim().toLowerCase();
    const events = (snap.events || []).slice().reverse().filter((ev) => {
      const k = String(ev.kind || "").toLowerCase();
      if (state.feedKind === "tasks" && !(
        k.startsWith("task") ||
        ["created", "claimed", "done", "dead", "retried", "cancelled", "note", "parked", "park_woken", "deferred", "released", "merged", "hold_cleared"].includes(k)
      )) return false;
      if (state.feedKind === "overseer" && !k.includes("overseer") && !k.includes("message") && !k.includes("goal")) return false;
      if (state.feedKind === "errors" && !["dead", "failed", "error", "cooldown", "limit"].some((w) => k.includes(w))) return false;
      if (q) {
        const hay = `${ev.kind} ${ev.actor} ${ev.project || ""} ${ev.task_id || ""} ${ev.goal_id || ""} ${JSON.stringify(ev.payload || {})}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    document.getElementById("feedCountPill").textContent = String(events.length);
    document.getElementById("feedList").innerHTML = events.length
      ? events.map((ev) => {
          const payload = ev.payload || {};
          const summary = payload.preview || payload.result || payload.reason || payload.why || Object.entries(payload).slice(0, 3).map(([k, v]) => `${k}=${v}`).join(" ");
          return `
            <div class="feed-row">
              <span class="meta-tag mono" title="${esc(fmtClock(ev.ts))}">${fmtRelTime(ev.ts)}</span>
              <span><span class="badge ${statusTone(ev.kind)}">${esc(ev.kind)}</span></span>
              <span class="meta-tag">${esc(ev.actor || "-")}</span>
              <div class="feed-summary">
                ${ev.task_id ? `<button type="button" class="id-chip" data-open-task="${esc(ev.task_id)}">${esc(ev.task_id)}</button> ` : ""}
                ${ev.goal_id ? `<button type="button" class="id-chip goal" data-open-goal="${esc(ev.goal_id)}">${esc(ev.goal_id)}</button> ` : ""}
                ${ev.project ? `<span class="badge">${esc(ev.project)}</span> ` : ""}
                <span>${esc(summary || "-")}</span>
              </div>
            </div>
          `;
        }).join("")
      : '<div class="empty-state"><div class="empty-title">No matching events</div></div>';
  }

  // ------------------------------------------------------------------ Task Inspector Drawer
  async function openTaskDrawer(taskId) {
    state.drawerTaskId = taskId;
    document.getElementById("taskDrawerBackdrop").classList.remove("hidden");
    document.getElementById("taskDrawer").classList.remove("hidden");
    document.getElementById("drawerHeader").innerHTML = `
      <div>
        <div class="mono meta-tag">${esc(taskId)}</div>
        <h3 style="margin:4px 0 0;">Loading task…</h3>
      </div>
      <button class="icon-btn" id="btnCloseDrawer" type="button">${ico("x")}</button>
    `;
    document.getElementById("drawerBody").innerHTML = '<div class="meta-tag">Fetching details…</div>';
    document.getElementById("drawerFooter").innerHTML = "";

    try {
      const data = await apiGet(`/api/task/${encodeURIComponent(taskId)}`);
      state.drawerData = data;
      renderTaskDrawer(data);
    } catch (err) {
      document.getElementById("drawerBody").innerHTML = `<div class="badge rose">${esc(err.message)}</div>`;
    }
  }

  function closeTaskDrawer() {
    state.drawerTaskId = null;
    state.drawerData = null;
    document.getElementById("taskDrawerBackdrop").classList.add("hidden");
    document.getElementById("taskDrawer").classList.add("hidden");
  }

  function renderTaskDrawer(t) {
    const tone = statusTone(t.status);
    document.getElementById("drawerHeader").innerHTML = `
      <div style="min-width:0;">
        <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap;margin-bottom:5px;">
          <span class="id-chip">${esc(t.id)}</span>
          <span class="badge ${tone}">${esc(t.status)}</span>
          <span class="badge">${esc(t.type)}</span>
          <span class="badge">${esc(t.complexity)}</span>
          <span class="badge">${esc(t.project)}</span>
          ${t.goal_id ? `<button type="button" class="id-chip goal" data-open-goal="${esc(t.goal_id)}">${esc(t.goal_id)}</button>` : ""}
        </div>
        <h3 style="margin:0;font-size:15px;line-height:1.35;">${esc(t.title)}</h3>
      </div>
      <button class="icon-btn" id="btnCloseDrawer" type="button" title="Close (Esc)">${ico("x")}</button>
    `;

    const deps = t.deps || [];
    const dependents = t.dependents || [];
    const runs = t.runs || [];
    const notes = t.notes || [];
    const tailText = (t.latest_tail && t.latest_tail.text) || "";

    document.getElementById("drawerBody").innerHTML = `
      <div class="drawer-meta-grid">
        <div class="drawer-kv"><div class="k">Attempts</div><div class="v mono">${t.attempts || 0}/${t.max_attempts || 3}</div></div>
        <div class="drawer-kv"><div class="k">Priority / Route Pin</div><div class="v mono">${t.priority || 0} · ${esc(t.route_pin || "auto")}</div></div>
        <div class="drawer-kv"><div class="k">Worktree Branch</div><div class="v mono">${esc(t.worktree_branch || "-")}</div></div>
        <div class="drawer-kv"><div class="k">Verify Command</div><div class="v mono">${esc(t.verify || "-")}</div></div>
      </div>

      ${t.hold_reason ? `<div class="badge rose">Hold: ${esc(t.hold_reason)}</div>` : ""}

      ${t.hold_reason === "awaiting_edit_approval" && t.labels && t.labels.pending_edit && t.labels.pending_edit.changes ? `
        <div>
          <div class="drawer-section-title">Proposed Changes (Old → New)</div>
          <div class="drawer-box inbox-diff">
            ${Object.entries(t.labels.pending_edit.changes).map(([field, ch]) =>
              `<div class="inbox-diff-row"><span class="mono">${esc(field)}</span>: <span class="diff-old">${esc(JSON.stringify(ch.old))}</span> → <span class="diff-new">${esc(JSON.stringify(ch.new))}</span></div>`
            ).join("")}
          </div>
        </div>
      ` : ""}

      <div>
        <div class="drawer-section-title">Instructions</div>
        <div class="drawer-box">${renderMarkdown(t.body || "_No instructions provided._")}</div>
      </div>

      ${t.result ? `
        <div>
          <div class="drawer-section-title">Result / Outcome ${t.outcome_tag ? `(${esc(t.outcome_tag)})` : ""}</div>
          <div class="drawer-box">${renderMarkdown(t.result)}</div>
        </div>
      ` : ""}

      <div>
        <div class="drawer-section-title">Dependencies &amp; Dependents</div>
        <div class="drawer-box" style="display:flex;flex-direction:column;gap:8px;">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <span class="meta-tag">Depends on:</span>
            ${deps.length ? deps.map((d) => `<button type="button" class="id-chip" data-open-task="${esc(d)}">${esc(d)}</button>`).join("") : '<span class="meta-tag">None</span>'}
          </div>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <span class="meta-tag">Unlocks:</span>
            ${dependents.length ? dependents.map((d) => `<button type="button" class="id-chip" data-open-task="${esc(d)}">${esc(d)}</button>`).join("") : '<span class="meta-tag">None</span>'}
          </div>
        </div>
      </div>

      <div>
        <div class="drawer-section-title">Notes (${notes.length})</div>
        <div class="drawer-box" style="display:flex;flex-direction:column;gap:8px;">
          ${notes.length ? notes.map((n) => `
            <div style="border-bottom:1px solid rgba(255,255,255,0.06);padding-bottom:6px;">
              <div class="meta-tag"><strong>${esc(n.author)}</strong> · ${fmtRelTime(n.ts)}</div>
              <div style="margin-top:3px;">${renderMarkdown(n.body)}</div>
            </div>
          `).join("") : '<div class="meta-tag">No notes yet.</div>'}
          <form id="drawerNoteForm" style="display:flex;gap:6px;margin-top:4px;">
            <input id="drawerNoteInput" type="text" placeholder="Add a note to this task…" style="flex:1;" required />
            <button class="btn btn-secondary btn-sm" type="submit">Add Note</button>
          </form>
        </div>
      </div>

      <div>
        <div class="drawer-section-title">Run History (${runs.length})</div>
        <div class="drawer-box" style="padding:0;overflow:hidden;">
          ${runs.length ? `
            <table class="data-table">
              <thead><tr><th>Run</th><th>Route</th><th class="num">Dur</th><th class="num">Cost</th><th>Outcome</th></tr></thead>
              <tbody>
                ${runs.map((rn) => {
                  const dur = rn.ended_at && rn.started_at ? fmtDur(rn.ended_at - rn.started_at) : "live";
                  return `<tr data-drawer-run="${rn.id}" style="cursor:pointer;">
                    <td class="mono">#${rn.id}</td>
                    <td class="mono">${esc(rn.route_key || `${rn.harness}:${rn.model || "-"}`)}</td>
                    <td class="num mono">${dur}</td>
                    <td class="num mono">${fmtUsd(rn.cost_usd, 3)}</td>
                    <td><span class="badge ${statusTone(rn.outcome === "agent_done" ? "done" : rn.outcome)}">${esc(rn.outcome || "running")}</span></td>
                  </tr>`;
                }).join("")}
              </tbody>
            </table>
          ` : '<div class="meta-tag" style="padding:10px 12px;">No runs recorded yet.</div>'}
        </div>
      </div>

      ${runs.length ? `
        <div>
          <div class="drawer-section-title">Latest Output Tail (#${runs[0].id})</div>
          <div class="terminal-body" style="max-height:220px;border:1px solid var(--border-hairline);border-radius:var(--radius-md);padding:8px 10px;">
            <pre style="margin:0;white-space:pre-wrap;word-break:break-word;font-family:var(--font-mono);font-size:11.5px;color:#cbd5e1;">${esc(tailText || "(no output captured)")}</pre>
          </div>
        </div>
      ` : ""}
    `;

    const isApproval = t.status === "open" && ["awaiting_approval", "awaiting_edit_approval", "repeat_output_paused"].includes(t.hold_reason);
    const canRetry = !isApproval && t.status !== "done" && t.status !== "claimed";
    const canCancel = t.status === "open" || t.status === "claimed";
    const canDone = t.status !== "done";
    const canMerge = !!t.worktree_branch;

    document.getElementById("drawerFooter").innerHTML = `
      ${isApproval ? `<button class="btn btn-primary btn-sm" data-drawer-act="approve" type="button">${ico("check")}<span>Approve</span></button>` : ""}
      ${t.hold_reason === "awaiting_approval" ? `<button class="btn btn-secondary btn-sm" data-drawer-act="approve_always" type="button">Always Allow (${esc(t.project)})</button>` : ""}
      ${isApproval ? `<button class="btn btn-danger btn-sm" data-drawer-act="deny" type="button">${ico("x")}<span>Deny</span></button>` : ""}
      ${canRetry ? `<button class="btn btn-secondary btn-sm" data-drawer-act="retry" type="button">${ico("refresh")}<span>Retry</span></button>` : ""}
      ${canMerge ? `<button class="btn btn-secondary btn-sm" data-drawer-act="merge" type="button">${ico("merge")}<span>Merge Branch</span></button>` : ""}
      ${canDone && !isApproval ? `<button class="btn btn-primary btn-sm" data-drawer-act="done" type="button">${ico("check")}<span>Mark Done</span></button>` : ""}
      ${canCancel && !isApproval ? `<button class="btn btn-danger btn-sm" style="margin-left:auto;" data-drawer-act="cancel" type="button">${ico("x")}<span>Cancel</span></button>` : ""}
    `;
  }

  // ------------------------------------------------------------------ Modals & Command Palette
  function openModal(modalId) {
    document.getElementById("modalBackdrop").classList.remove("hidden");
    document.querySelectorAll(".modal").forEach((m) => m.classList.add("hidden"));
    const target = document.getElementById(modalId);
    target.classList.remove("hidden");

    if (modalId === "modalGoal") {
      document.getElementById("ngProject").value = state.selectedProject || "";
      setTimeout(() => document.getElementById("ngTitle").focus(), 30);
    } else if (modalId === "modalTask") {
      document.getElementById("ntProject").value = state.selectedProject || "default";
      const goals = (state.snapshot && state.snapshot.goals) || [];
      document.getElementById("ntGoal").innerHTML = ['<option value="">None</option>']
        .concat(goals.map((g) => `<option value="${esc(g.id)}">${esc(g.title)} (${esc(g.id)})</option>`))
        .join("");
      if (state.selectedGoalId) document.getElementById("ntGoal").value = state.selectedGoalId;
      setTimeout(() => document.getElementById("ntTitle").focus(), 30);
    } else if (modalId === "modalProject") {
      setTimeout(() => document.getElementById("npName").focus(), 30);
    }
  }

  function openProjectModal(projectName = null) {
    const form = document.getElementById("formNewProject");
    form.reset();
    if (projectName && state.snapshot) {
      const p = (state.snapshot.projects || []).find((item) => item.name === projectName);
      if (p) {
        document.getElementById("modalProjectTitle").textContent = `Edit Project · ${p.name}`;
        document.getElementById("npAction").value = "set";
        document.getElementById("npName").value = p.name;
        document.getElementById("npName").readOnly = true;
        document.getElementById("npWorkdir").value = p.workdir || "";
        document.getElementById("npDesc").value = p.description || "";
        document.getElementById("npAutonomy").value = p.autonomy || "autonomous";
        document.getElementById("npCostMode").value = p.cost_mode || "balanced";
        document.getElementById("npBudget").value = p.budget_usd ?? "";
        document.getElementById("npSlots").value = p.max_slots ?? "";
        document.getElementById("npPaused").checked = !!p.paused;
        openModal("modalProject");
        return;
      }
    }
    document.getElementById("modalProjectTitle").textContent = "New Project";
    document.getElementById("npAction").value = "add";
    document.getElementById("npName").readOnly = false;
    openModal("modalProject");
  }

  function closeModals() {
    document.getElementById("modalBackdrop").classList.add("hidden");
    document.querySelectorAll(".modal").forEach((m) => m.classList.add("hidden"));
  }

  function buildCommandItems(query) {
    const snap = state.snapshot || {};
    const q = query.trim().toLowerCase();
    const r = snap.runner || {};
    const items = [
      { kind: "view", title: "Go to Overseer", run: () => switchView("overseer") },
      { kind: "view", title: "Go to Board & DAG", run: () => switchView("board") },
      { kind: "view", title: "Go to Running", run: () => switchView("running") },
      { kind: "view", title: "Go to Routes & Cost", run: () => switchView("routes") },
      { kind: "view", title: "Go to System & Feed", run: () => switchView("system") },
      { kind: "action", title: "New Goal", run: () => openModal("modalGoal") },
      { kind: "action", title: "New Task", run: () => openModal("modalTask") },
      { kind: "action", title: "New Project", run: () => openProjectModal(null) },
      { kind: "action", title: r.paused ? "Resume Runner" : "Pause Runner", run: () => runCmd("sys.runner", { action: r.paused ? "resume" : "pause" }, r.paused ? "Runner resumed" : "Runner paused") },
      { kind: "action", title: "Run Self-Heal", run: () => runCmd("sys.selfheal", { force: true }, "Self-heal complete") },
      { kind: "action", title: "Discover Routes", run: () => runCmd("route.check", { probe_models: false }, "Routes refreshed") },
      { kind: "project", title: "Scope: All Projects", run: () => selectProject("") },
      ...(snap.projects || []).map((p) => ({
        kind: "project",
        title: `Scope to project: ${p.name}`,
        run: () => selectProject(p.name),
      })),
      ...(snap.goals || []).map((g) => ({
        kind: "goal",
        title: `Goal: ${g.title} (${g.id})`,
        run: () => {
          state.selectedGoalId = g.id;
          switchView("overseer");
        },
      })),
      ...(snap.tasks || []).slice(0, 60).map((t) => ({
        kind: "task",
        title: `${t.id} · ${t.title}`,
        run: () => openTaskDrawer(t.id),
      })),
    ];

    return q ? items.filter((it) => `${it.kind} ${it.title}`.toLowerCase().includes(q)).slice(0, 20) : items.slice(0, 14);
  }

  function renderCmdResults() {
    const q = document.getElementById("cmdInput").value;
    const list = buildCommandItems(q);
    state.cmdIndex = Math.min(state.cmdIndex, Math.max(0, list.length - 1));
    const el = document.getElementById("cmdResults");
    el.innerHTML = list.length
      ? list.map((it, idx) => `
          <button class="cmd-item ${idx === state.cmdIndex ? "active" : ""}" data-cmd-idx="${idx}" type="button">
            <span class="cmd-item-left">
              <span class="cmd-item-title">${esc(it.title)}</span>
            </span>
            <span class="cmd-item-kind">${esc(it.kind)}</span>
          </button>
        `).join("")
      : '<div class="meta-tag" style="padding:14px;text-align:center;">No matching commands or tasks</div>';
    el._items = list;
  }

  function openCmdPalette() {
    state.cmdOpen = true;
    state.cmdIndex = 0;
    document.getElementById("cmdBackdrop").classList.remove("hidden");
    const inp = document.getElementById("cmdInput");
    inp.value = "";
    renderCmdResults();
    setTimeout(() => inp.focus(), 20);
  }

  function closeCmdPalette() {
    state.cmdOpen = false;
    document.getElementById("cmdBackdrop").classList.add("hidden");
  }

  // ------------------------------------------------------------------ Navigation & Actions
  async function switchView(viewName) {
    state.activeView = viewName;
    document.querySelectorAll(".rail-link").forEach((b) => {
      b.classList.toggle("active", b.dataset.view === viewName);
    });
    document.querySelectorAll(".view").forEach((v) => {
      v.classList.toggle("active", v.id === `view-${viewName}`);
    });
    document.getElementById("appShell").classList.remove("rail-open");
    await refreshAll();
  }

  async function selectProject(name) {
    state.selectedProject = name || "";
    state.selectedGoalId = null;
    await refreshAll();
  }

  async function doTaskAction(action, tid, extra = {}) {
    try {
      await apiPost("/api/task", { action, task_id: tid, ...extra });
      toast(`Task ${tid}: ${action}`, "ok");
      await refreshAll();
      if (state.drawerTaskId === tid) {
        const fresh = await apiGet(`/api/task/${encodeURIComponent(tid)}`);
        state.drawerData = fresh;
        renderTaskDrawer(fresh);
      }
    } catch (err) {
      toast(err.message || String(err), "err");
    }
  }

  // ------------------------------------------------------------------ Event Bindings
  function bindEvents() {
    // Nav views
    document.querySelectorAll(".rail-link[data-view]").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    // Mobile rail toggle
    document.getElementById("btnMobileNav").addEventListener("click", () => {
      document.getElementById("appShell").classList.toggle("rail-open");
    });
    document.getElementById("railBackdrop").addEventListener("click", () => {
      document.getElementById("appShell").classList.remove("rail-open");
    });

    // Projects rail delegation
    document.getElementById("projectsNavList").addEventListener("click", (e) => {
      const editEl = e.target.closest("[data-edit-proj]");
      if (editEl) {
        e.stopPropagation();
        openProjectModal(editEl.dataset.editProj);
        return;
      }
      const btn = e.target.closest("[data-select-proj]");
      if (btn) selectProject(btn.dataset.selectProj);
    });

    document.getElementById("btnNewProject").addEventListener("click", () => openProjectModal(null));
    document.getElementById("btnNewGoal").addEventListener("click", () => openModal("modalGoal"));
    document.getElementById("btnOverseerNewGoal").addEventListener("click", () => openModal("modalGoal"));
    document.getElementById("btnNewTask").addEventListener("click", () => openModal("modalTask"));
    document.getElementById("btnCmdPalette").addEventListener("click", openCmdPalette);

    // Clear project crumb
    document.getElementById("scopeBreadcrumb").addEventListener("click", (e) => {
      if (e.target.closest("#btnClearProjScope")) selectProject("");
    });

    // Rail pause
    document.getElementById("btnRailPause").addEventListener("click", () => {
      const paused = !!((state.snapshot || {}).runner || {}).paused;
      runCmd("sys.runner", { action: paused ? "resume" : "pause" }, paused ? "Runner resumed" : "Runner paused");
    });

    // Overseer controls
    document.getElementById("goalStatusFilter").addEventListener("change", (e) => {
      state.goalFilter = e.target.value;
      render();
    });

    document.getElementById("goalsList").addEventListener("click", (e) => {
      const card = e.target.closest("[data-goal-id]");
      if (!card) return;
      const gid = card.dataset.goalId || null;
      state.selectedGoalId = state.selectedGoalId === gid ? null : gid;
      render();
    });

    document.getElementById("btnChatSelfheal").addEventListener("click", () => {
      runCmd("sys.selfheal", { force: true }, "Self-heal pass complete");
    });
    document.getElementById("btnChatPause").addEventListener("click", () => {
      const paused = !!((state.snapshot || {}).runner || {}).paused;
      runCmd("sys.runner", { action: paused ? "resume" : "pause" }, paused ? "Runner resumed" : "Runner paused");
    });

    document.getElementById("inboxStrip")?.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-inbox-act]");
      if (!btn) return;
      e.stopPropagation();
      const act = btn.dataset.inboxAct;
      const tid = btn.dataset.tid;
      if (act === "approve_always") {
        doTaskAction("approve", tid, { always: true });
      } else {
        doTaskAction(act, tid);
      }
    });

    document.getElementById("chatLog").addEventListener("click", (e) => {
      const toggleBtn = e.target.closest("[data-toggle-msg]");
      if (!toggleBtn) return;
      const key = toggleBtn.dataset.toggleMsg;
      if (state.expandedChatMsgs.has(key)) state.expandedChatMsgs.delete(key);
      else state.expandedChatMsgs.add(key);
      if (state.snapshot) renderOverseer(state.snapshot);
    });

    document.getElementById("starterChips").addEventListener("click", (e) => {
      const chip = e.target.closest("[data-prompt]");
      if (!chip) return;
      const inp = document.getElementById("chatInput");
      inp.value = chip.dataset.prompt;
      inp.style.height = "auto";
      inp.style.height = Math.min(160, inp.scrollHeight) + "px";
      inp.focus();
    });

    const chatInput = document.getElementById("chatInput");
    chatInput.addEventListener("input", () => {
      chatInput.style.height = "auto";
      chatInput.style.height = Math.min(160, chatInput.scrollHeight) + "px";
    });
    chatInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        document.getElementById("chatForm").requestSubmit();
      }
    });

    document.getElementById("chatForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const msg = chatInput.value.trim();
      if (!msg) return;
      const btn = document.getElementById("btnChatSend");
      btn.disabled = true;
      try {
        await apiPost("/api/chat", {
          message: msg,
          project: state.selectedProject || null,
          goal_id: state.selectedGoalId,
          run_sync: document.getElementById("chatSyncCheck").checked,
        });
        chatInput.value = "";
        chatInput.style.height = "auto";
        await refreshAll();
      } catch (err) {
        toast(err.message || String(err), "err");
      } finally {
        btn.disabled = false;
      }
    });

    // Board & DAG controls
    document.getElementById("boardProjectFilter").addEventListener("change", (e) => {
      state.selectedProject = e.target.value;
      refreshAll();
    });
    document.getElementById("boardGoalFilter").addEventListener("change", (e) => {
      state.boardGoalId = e.target.value;
      if (state.boardMode === "dag") refreshAll();
      else render();
    });
    document.getElementById("boardSearch").addEventListener("input", (e) => {
      state.boardSearch = e.target.value;
      render();
    });
    document.getElementById("boardModeToggle").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-mode]");
      if (!btn) return;
      state.boardMode = btn.dataset.mode;
      refreshAll();
    });
    document.getElementById("dagCriticalToggle").addEventListener("change", (e) => {
      state.highlightCritical = e.target.checked;
      renderDag(state.waves);
    });

    // DAG hover edge highlighting
    document.getElementById("dagGraph").addEventListener("mouseover", (e) => {
      const node = e.target.closest("[data-dag-node]");
      if (!node) return;
      const tid = node.dataset.dagNode;
      document.querySelectorAll(".dag-edge").forEach((edge) => {
        if (edge.dataset.from === tid || edge.dataset.to === tid) {
          edge.classList.add("highlight");
        }
      });
    });
    document.getElementById("dagGraph").addEventListener("mouseout", (e) => {
      const node = e.target.closest("[data-dag-node]");
      if (!node) return;
      document.querySelectorAll(".dag-edge.highlight").forEach((edge) => {
        edge.classList.remove("highlight");
      });
    });

    // Kanban inline quick actions
    document.getElementById("boardLanes").addEventListener("click", (e) => {
      const actBtn = e.target.closest("[data-task-action]");
      if (actBtn) {
        e.stopPropagation();
        doTaskAction(actBtn.dataset.taskAction, actBtn.dataset.tid);
      }
    });

    // Running view
    document.getElementById("runningChildrenList").addEventListener("click", (e) => {
      const killBtn = e.target.closest("[data-kill-run]");
      if (killBtn) {
        const rid = Number(killBtn.dataset.killRun);
        runCmd("sys.runner", { action: "kill", value: rid }, `Kill requested for run #${rid}`);
        return;
      }
      const card = e.target.closest("[data-select-run]");
      if (card) {
        state.selectedTailRun = Number(card.dataset.selectRun);
        refreshAll();
      }
    });
    document.getElementById("btnRefreshTail").addEventListener("click", () => refreshAll());
    document.getElementById("btnCopyTail").addEventListener("click", async () => {
      const txt = (state.tailData && state.tailData.text) || "";
      if (!txt) return;
      await navigator.clipboard.writeText(txt);
      toast("Tail output copied", "ok");
    });

    // Routes & Cost
    document.getElementById("routeSearch").addEventListener("input", (e) => {
      state.routeSearch = e.target.value;
      render();
    });
    document.getElementById("btnDiscoverRoutes").addEventListener("click", () => {
      runCmd("route.check", { probe_models: false }, "Route discovery complete");
    });
    document.getElementById("routesTableBody").addEventListener("change", (e) => {
      const cb = e.target.closest("[data-toggle-route]");
      if (!cb) return;
      const rk = cb.dataset.toggleRoute;
      runCmd(cb.checked ? "route.enable" : "route.disable", { route_key: rk }, `${rk} ${cb.checked ? "enabled" : "disabled"}`);
    });
    document.getElementById("outcomesSinceFilter").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-since]");
      if (!btn) return;
      state.outcomesSince = btn.dataset.since;
      document.querySelectorAll("#outcomesSinceFilter .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      refreshAll();
    });

    // System & Feed
    document.getElementById("runnerControlPanel").addEventListener("click", (e) => {
      const actBtn = e.target.closest("[data-runner-act]");
      if (actBtn) {
        const action = actBtn.dataset.runnerAct;
        runCmd("sys.runner", { action }, `Runner: ${action}`);
        return;
      }
      const slotBtn = e.target.closest("[data-slot-delta]");
      if (slotBtn) {
        const cur = Number(((state.snapshot || {}).runner || {}).slots || 1);
        const next = Math.max(1, cur + Number(slotBtn.dataset.slotDelta));
        runCmd("sys.runner", { action: "slots", value: next }, `Slots set to ${next}`);
        return;
      }
      if (e.target.closest("#btnSysSelfheal")) {
        runCmd("sys.selfheal", { force: true }, "Self-heal complete");
      }
    });

    document.getElementById("btnToggleAdvancedCfg").addEventListener("click", () => {
      state.showAdvancedCfg = !state.showAdvancedCfg;
      renderConfigTable();
    });

    document.getElementById("configTableBody").addEventListener("click", async (e) => {
      const saveBtn = e.target.closest("[data-cfg-save]");
      if (!saveBtn) return;
      const key = saveBtn.dataset.cfgSave;
      const inp = document.querySelector(`[data-cfg-input="${CSS.escape(key)}"]`);
      if (!inp) return;
      const ctype = inp.dataset.cfgType;
      let val;
      if (ctype === "bool") val = inp.checked;
      else if (ctype === "int") val = parseInt(inp.value, 10);
      else if (ctype === "float") val = parseFloat(inp.value);
      else if (ctype === "dict") {
        try {
          val = JSON.parse(inp.value);
        } catch {
          toast(`Invalid JSON for ${key}`, "err");
          return;
        }
      } else val = inp.value;

      await runCmd("sys.config", { action: "set", key, value: val }, `Saved ${key}`);
      await refreshConfig();
      renderConfigTable();
    });

    document.getElementById("feedKindFilters").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-kind]");
      if (!btn) return;
      state.feedKind = btn.dataset.kind;
      document.querySelectorAll("#feedKindFilters .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      if (state.snapshot) renderFeed(state.snapshot);
    });
    document.getElementById("feedSearch").addEventListener("input", (e) => {
      state.feedSearch = e.target.value;
      if (state.snapshot) renderFeed(state.snapshot);
    });

    // Drawer events
    document.getElementById("taskDrawerBackdrop").addEventListener("click", closeTaskDrawer);
    document.getElementById("taskDrawer").addEventListener("click", async (e) => {
      if (e.target.closest("#btnCloseDrawer")) {
        closeTaskDrawer();
        return;
      }
      const actBtn = e.target.closest("[data-drawer-act]");
      if (actBtn && state.drawerTaskId) {
        const act = actBtn.dataset.drawerAct;
        if (act === "approve_always") {
          await doTaskAction("approve", state.drawerTaskId, { always: true });
        } else {
          await doTaskAction(act, state.drawerTaskId);
        }
        return;
      }
      const runRow = e.target.closest("[data-drawer-run]");
      if (runRow) {
        const rid = Number(runRow.dataset.drawerRun);
        const snap = await apiGet(`/api/snapshot?tail=${rid}:12000`);
        if (state.drawerData) {
          state.drawerData.latest_tail = snap.tail;
          renderTaskDrawer(state.drawerData);
        }
      }
    });
    document.getElementById("taskDrawer").addEventListener("submit", async (e) => {
      if (e.target.id === "drawerNoteForm" && state.drawerTaskId) {
        e.preventDefault();
        const inp = document.getElementById("drawerNoteInput");
        const text = inp.value.trim();
        if (!text) return;
        await doTaskAction("note", state.drawerTaskId, { text });
      }
    });

    // Modal close & submit
    document.getElementById("modalBackdrop").addEventListener("click", (e) => {
      if (e.target.id === "modalBackdrop" || e.target.closest(".modal-close")) {
        closeModals();
      }
    });

    document.getElementById("formNewGoal").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await apiPost("/api/goal", {
          title: document.getElementById("ngTitle").value.trim(),
          brief: document.getElementById("ngBrief").value.trim(),
          project: document.getElementById("ngProject").value.trim() || null,
          workdir: document.getElementById("ngWorkdir").value.trim(),
          autonomy: document.getElementById("ngAutonomy").value || null,
          cost_mode: document.getElementById("ngCostMode").value || null,
        });
        e.target.reset();
        closeModals();
        if (res.goal && res.goal.id) state.selectedGoalId = res.goal.id;
        toast("Goal created", "ok");
        await refreshAll();
      } catch (err) {
        toast(err.message || String(err), "err");
      }
    });

    document.getElementById("formNewProject").addEventListener("submit", async (e) => {
      e.preventDefault();
      const budgetRaw = document.getElementById("npBudget").value.trim();
      const slotsRaw = document.getElementById("npSlots").value.trim();
      try {
        await apiPost("/api/project", {
          action: document.getElementById("npAction").value || "add",
          name: document.getElementById("npName").value.trim(),
          workdir: document.getElementById("npWorkdir").value.trim(),
          description: document.getElementById("npDesc").value.trim(),
          autonomy: document.getElementById("npAutonomy").value,
          cost_mode: document.getElementById("npCostMode").value,
          budget_usd: budgetRaw ? parseFloat(budgetRaw) : null,
          max_slots: slotsRaw ? parseInt(slotsRaw, 10) : null,
          paused: document.getElementById("npPaused").checked,
        });
        closeModals();
        toast("Project saved", "ok");
        await refreshAll();
      } catch (err) {
        toast(err.message || String(err), "err");
      }
    });

    document.getElementById("formNewTask").addEventListener("submit", async (e) => {
      e.preventDefault();
      const depRaw = document.getElementById("ntDep").value.trim();
      const deps = depRaw ? depRaw.split(",").map((s) => s.trim()).filter(Boolean) : [];
      try {
        const res = await apiPost("/api/task", {
          action: "add",
          title: document.getElementById("ntTitle").value.trim(),
          project: document.getElementById("ntProject").value.trim() || "default",
          goal: document.getElementById("ntGoal").value || null,
          type: document.getElementById("ntType").value,
          complexity: document.getElementById("ntComplexity").value,
          priority: parseInt(document.getElementById("ntPriority").value || "0", 10),
          body: document.getElementById("ntBody").value.trim(),
          dep: deps,
          verify: document.getElementById("ntVerify").value.trim() || null,
          cmd: document.getElementById("ntCmd").value.trim() || null,
          route_pin: document.getElementById("ntRoutePin").value.trim() || null,
        });
        e.target.reset();
        closeModals();
        toast(`Task ${res.task ? res.task.id : ""} created`, "ok");
        await refreshAll();
      } catch (err) {
        toast(err.message || String(err), "err");
      }
    });

    // Command Palette
    document.getElementById("cmdBackdrop").addEventListener("click", (e) => {
      if (e.target.id === "cmdBackdrop") closeCmdPalette();
    });
    document.getElementById("cmdInput").addEventListener("input", () => {
      state.cmdIndex = 0;
      renderCmdResults();
    });
    document.getElementById("cmdInput").addEventListener("keydown", (e) => {
      const list = document.getElementById("cmdResults")._items || [];
      if (e.key === "ArrowDown") {
        e.preventDefault();
        state.cmdIndex = Math.min(list.length - 1, state.cmdIndex + 1);
        renderCmdResults();
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        state.cmdIndex = Math.max(0, state.cmdIndex - 1);
        renderCmdResults();
      } else if (e.key === "Enter" && list[state.cmdIndex]) {
        e.preventDefault();
        const fn = list[state.cmdIndex].run;
        closeCmdPalette();
        fn();
      }
    });
    document.getElementById("cmdResults").addEventListener("click", (e) => {
      const item = e.target.closest("[data-cmd-idx]");
      if (!item) return;
      const list = document.getElementById("cmdResults")._items || [];
      const idx = Number(item.dataset.cmdIdx);
      if (list[idx]) {
        closeCmdPalette();
        list[idx].run();
      }
    });

    // Global keyboard shortcuts & entity link delegation
    document.addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        if (state.cmdOpen) closeCmdPalette();
        else openCmdPalette();
        return;
      }
      if (e.key === "Escape") {
        if (state.cmdOpen) closeCmdPalette();
        else if (!document.getElementById("modalBackdrop").classList.contains("hidden")) closeModals();
        else if (state.drawerTaskId) closeTaskDrawer();
      }
    });

    document.addEventListener("click", async (e) => {
      const copyBtn = e.target.closest("[data-copy-code]");
      if (copyBtn) {
        const pre = copyBtn.closest(".md-code-wrap")?.querySelector("pre");
        if (pre) {
          await navigator.clipboard.writeText(pre.textContent || "");
          toast("Code copied", "ok");
        }
        return;
      }

      const taskEl = e.target.closest("[data-open-task]");
      if (taskEl) {
        openTaskDrawer(taskEl.dataset.openTask);
        return;
      }

      const goalEl = e.target.closest("[data-open-goal]");
      if (goalEl) {
        state.selectedGoalId = goalEl.dataset.openGoal;
        closeTaskDrawer();
        switchView("overseer");
      }
    });
  }

  // ------------------------------------------------------------------ Live Timers & SSE
  function startTimersAndSse() {
    // 1s live elapsed timer tick for Running view
    setInterval(() => {
      if (state.activeView !== "running") return;
      const nowSec = Date.now() / 1000;
      document.querySelectorAll("[data-live-timer]").forEach((el) => {
        const started = Number(el.getAttribute("data-live-timer"));
        if (started > 0) el.textContent = fmtDur(Math.max(0, nowSec - started));
      });
    }, 1000);

    // 2s tail refresh when viewing a live run
    setInterval(() => {
      if (state.activeView === "running" && state.selectedTailRun) {
        refreshSnapshot().then(() => {
          if (state.activeView === "running") {
            renderTailViewer(((state.snapshot || {}).runner || {}).children || []);
          }
        }).catch(() => {});
      }
    }, 2000);

    const es = new EventSource("/api/events");
    es.addEventListener("open", () => {
      state.sseConnected = true;
      if (state.snapshot) renderRail(state.snapshot);
    });
    es.addEventListener("error", () => {
      state.sseConnected = false;
      if (state.snapshot) renderRail(state.snapshot);
    });
    es.addEventListener("snapshot", () => {
      state.sseConnected = true;
      scheduleRefresh(120);
    });
  }

  // ------------------------------------------------------------------ Boot
  hydrateStaticIcons();
  bindEvents();
  refreshAll().then(startTimersAndSse);
})();
