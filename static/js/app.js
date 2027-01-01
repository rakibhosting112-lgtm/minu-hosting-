// Global State Management
let bots = [];
let selectedBotId = null;
let logSocket = null;
let logReconnectTimer = null;
let logOffsets = {};
let logReconnectAttempts = {};
let metricsInterval = null;
let botRefreshInterval = null;

let currentUser = { username: "", role: "user" };
let activeFilePath = null;
let aceEditor = null;

// Metrics Chart.js variables
let cpuChart = null;
let ramChart = null;
let metricsPollInterval = null;
let cpuDataHistory = [];
let ramDataHistory = [];
let chartLabels = [];

// Initialize Page
document.addEventListener("DOMContentLoaded", () => {
    if (document.getElementById("dashboard-page")) {
        if (history.state === null) {
            history.replaceState({ view: "dashboard" }, "", window.location.hash || "");
        }
        
        window.addEventListener("popstate", (event) => {
            const state = event.state;
            if (state && state.view === "workspace") {
                document.getElementById("dashboard-view").style.display = "none";
                document.getElementById("workspace-view").style.display = "block";
                selectBot(state.botId, true);
            } else {
                showDashboardViewInternal();
            }
        });

        initDashboard();
    }
});

async function initDashboard() {
    initTheme();

    // 1. Fetch current user role & authenticate
    await fetchCurrentUser();
    
    // 2. Fetch list of bots
    await fetchBots(true);
    fetchMetrics();
    
    // Restore workspace view if history state was workspace
    if (history.state && history.state.view === "workspace") {
        const botId = history.state.botId;
        if (bots.some(b => b.id === botId)) {
            viewBotWorkspace(botId);
        } else {
            history.replaceState({ view: "dashboard" }, "", "");
        }
    }
    
    // 3. Setup global polling
    metricsInterval = setInterval(fetchMetrics, 5000);
    botRefreshInterval = setInterval(() => fetchBots(false), 3000);
    adminBotsInterval = setInterval(() => {
        const panel = document.getElementById("tab-content-admin-panel-tab");
        if (panel && panel.style.display !== "none") loadAdminUserBots();
    }, 5000);

    const hashTab = (window.location.hash || "").replace("#", "");
    if (["bots-list", "packages", "backups", "admin-panel", "user-panel", "activity", "payments", "account"].includes(hashTab)) {
        switchMainTab(null, `${hashTab}-tab`);
    }

    // 4. Initialize Ace Editor
    initAceEditor();
    setupConsoleInput();
    setupFileManagerEvents();

    // 5. Setup Event Listeners
    document.getElementById("btn-add-bot")?.addEventListener("click", openAddBotModal);
    document.getElementById("add-bot-form")?.addEventListener("submit", handleAddBot);
    document.getElementById("env-add-row")?.addEventListener("click", addEnvRow);
    document.getElementById("btn-save-env")?.addEventListener("click", saveEnvVariables);
    document.getElementById("form-install-package")?.addEventListener("submit", handleInstallPackage);
    document.getElementById("btn-install-reqs")?.addEventListener("click", handleInstallRequirements);
    document.getElementById("btn-save-reqs")?.addEventListener("click", () => saveRequirements(true));
    
    // Admin listeners
    document.getElementById("btn-save-settings")?.addEventListener("click", saveAdminSettings);
    document.getElementById("btn-save-ops")?.addEventListener("click", saveAdminOps);
    document.getElementById("btn-full-backup-now")?.addEventListener("click", sendFullBackupNow);
    document.getElementById("btn-telegram-probe")?.addEventListener("click", probeTelegram);
    document.getElementById("btn-download-setup")?.addEventListener("click", downloadSetupPackage);
    document.getElementById("btn-save-usdt")?.addEventListener("click", saveUsdtSettings);
    document.getElementById("btn-refresh-activity")?.addEventListener("click", loadActivity);
    document.getElementById("btn-revoke-sessions")?.addEventListener("click", revokeOtherSessions);
    document.getElementById("form-account-password")?.addEventListener("submit", handleAccountPassword);
    document.getElementById("reset-auto-approve")?.addEventListener("change", toggleResetAutoApprove);
    document.getElementById("btn-save-startup-file")?.addEventListener("click", saveStartupFile);
    document.getElementById("btn-create-backup")?.addEventListener("click", createBackup);
    document.getElementById("btn-upload-backup")?.addEventListener("click", () => {
        document.getElementById("backup-upload-input")?.click();
    });
    document.getElementById("backup-upload-input")?.addEventListener("change", (event) => {
        const file = event.target.files && event.target.files[0];
        event.target.value = "";
        if (file) uploadBackup(file);
    });

    // Setup 3D Scroll Reveal IntersectionObserver
    applyScrollReveal();
}

// Fetch Current User
async function fetchCurrentUser() {
    try {
        const res = await fetch("/api/me");
        if (res.status === 401) {
            window.location.href = "/login";
            return;
        }
        const data = await res.json();
        currentUser = data;
        document.body.dataset.role = data.role;
        
        document.getElementById("header-user-badge").textContent = `Operator: ${data.username} [${data.role.toUpperCase()}]`;

        const navTabs = document.getElementById("main-nav-tabs");
        if (navTabs) navTabs.style.display = "flex";
        const adminTab = document.getElementById("nav-admin-tab");
        if (adminTab) adminTab.style.display = data.role === "admin" ? "block" : "none";
        const userPanelTab = document.getElementById("nav-user-panel-tab");
        if (userPanelTab) userPanelTab.style.display = data.role === "admin" ? "block" : "none";
        const paymentsTab = document.getElementById("nav-payments-tab");
        if (paymentsTab) paymentsTab.style.display = data.role === "admin" ? "block" : "none";

        updatePlanUI();
        updateBotLimitBadge();

        if (data.role === "admin") {
            const ownerGroup = document.getElementById("modal-owner-group");
            if (ownerGroup) ownerGroup.style.display = "block";
            fetchAdminData();
        }
    } catch (err) {
        console.error("Error fetching me details:", err);
    }
}

// Switch Main Dashboard Tabs (APPLICATIONS / ADMIN PANEL)
function switchMainTab(element, tabId) {
    document.querySelectorAll(".main-tab-content").forEach(el => {
        el.style.display = "none";
    });
    document.querySelectorAll("#main-nav-tabs .tab").forEach(tab => {
        tab.classList.remove("active");
    });

    document.getElementById(`tab-content-${tabId}`).style.display = "block";
    
    if (element) {
        element.classList.add("active");
    } else {
        const tabEl = document.querySelector(`#main-nav-tabs .tab[onclick*="${tabId}"]`);
        if (tabEl) tabEl.classList.add("active");
    }

    if (history.replaceState) {
        history.replaceState(history.state, "", `#${tabId.replace("-tab", "")}`);
    }

    if (tabId === "payments-tab") {
        loadAdminTransactions();
    }

    if (tabId === "account-tab") {
        renderAccountTab();
    }

    if (tabId === "admin-panel-tab" || tabId === "user-panel-tab") {
        fetchAdminData();
    } else if (tabId === "packages-tab") {
        loadPackages();
    } else if (tabId === "backups-tab") {
        loadBackups();
    } else if (tabId === "activity-tab") {
        loadActivity();
    } else {
        fetchBots(true);
    }
}

// Fetch Stats & System Metrics
async function fetchMetrics() {
    try {
        const res = await fetch("/api/metrics");
        if (res.ok) {
            const data = await res.json();
            animateMetric("metric-total-bots", data.total_bots);
            animateMetric("metric-running-bots", data.running_bots);
            animateMetric("metric-cpu", data.cpu_usage, 1, "%");
            animateMetric("metric-ram", data.ram_usage, 1, "%");

            renderMetricScope(data);

            // Core/RAM upgrades are picked up live; keep the sold-vs-available line in step.
            if (currentUser.role === "admin" && ++capacityTicks % 6 === 0) loadAdminCapacity();
        }
    } catch (err) {
        console.error("Error fetching metrics:", err);
    }
}

let capacityTicks = 0;

// "Intel(R) Core(TM) i5-10400 CPU @ 2.90GHz" reads better as "Intel Core i5-10400".
function shortenCpuModel(model) {
    if (!model) return "";
    return model
        .replace(/\((R|TM)\)/gi, "")
        .replace(/\bCPU\b/gi, "")
        .replace(/@.*$/, "")
        .replace(/\s+/g, " ")
        .trim();
}

// Admins watch the whole server; users watch their own bots against their package.
function renderMetricScope(data) {
    const packageScope = data.scope === "package";
    const cpuLabel = document.getElementById("metric-cpu-label");
    const ramLabel = document.getElementById("metric-ram-label");
    const cpuSub = document.getElementById("metric-cpu-sub");
    const ramSub = document.getElementById("metric-ram-sub");

    if (cpuLabel) cpuLabel.textContent = packageScope ? "Package CPU" : "Host CPU";
    if (ramLabel) ramLabel.textContent = packageScope ? "Package Memory" : "Host Memory";

    if (cpuSub) {
        if (!data.cpu_cores) {
            cpuSub.textContent = packageScope ? "No active package" : "—";
        } else if (packageScope) {
            const used = Number(data.cpu_cores_used || 0);
            cpuSub.textContent = `${used.toFixed(2)} / ${data.cpu_cores} vCPU`;
        } else {
            const model = shortenCpuModel(data.cpu_model);
            // "capped" means a container quota is in force, so the number is the quota, not the bare host.
            const capped = data.scope === "container" ? " · capped" : "";
            cpuSub.textContent = `${data.cpu_cores} vCPU${capped}${model ? " · " + model : ""}`;
        }
    }

    const diskLabel = document.getElementById("metric-disk-label");
    if (diskLabel) diskLabel.textContent = packageScope ? "Package Disk" : "Host Disk";

    animateMetric("metric-disk", data.disk_usage || 0, 1, "%");
    const diskSub = document.getElementById("metric-disk-sub");
    if (diskSub) {
        if (packageScope) {
            const used = fmtMegabytes(data.disk_used_mb || 0);
            diskSub.textContent = data.disk_limit_mb
                ? `${used} / ${fmtMegabytes(data.disk_limit_mb)}`
                : `${used} used · no limit`;
        } else {
            diskSub.textContent = data.disk_total_gb
                ? `${data.disk_used_gb} GB / ${data.disk_total_gb} GB`
                : "—";
        }
    }

    if (ramSub) {
        if (!data.ram_total_mb) {
            ramSub.textContent = packageScope ? "No active package" : "—";
        } else {
            ramSub.textContent = `${fmtMegabytes(data.ram_used_mb)} / ${fmtMegabytes(data.ram_total_mb)}`;
        }
    }
}

// Smoothly count a stat value from its previous reading to the new one
function animateMetric(id, value, decimals = 0, suffix = "") {
    const el = document.getElementById(id);
    if (!el) return;

    const target = Number(value) || 0;
    const from = el.dataset.metricValue === undefined ? target : Number(el.dataset.metricValue);
    el.dataset.metricValue = target;

    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduced || from === target) {
        el.textContent = `${target.toFixed(decimals)}${suffix}`;
        return;
    }

    const duration = 550;
    const start = performance.now();
    const step = now => {
        const progress = Math.min(1, (now - start) / duration);
        const eased = 1 - Math.pow(1 - progress, 3);
        el.textContent = `${(from + (target - from) * eased).toFixed(decimals)}${suffix}`;
        if (progress < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
}

// Fetch Bots List
async function fetchBots(initial = false) {
    try {
        const res = await fetch("/api/bots");
        if (res.status === 401) {
            window.location.href = "/login";
            return;
        }
        const data = await res.json();
        
        const botsChanged = JSON.stringify(bots) !== JSON.stringify(data);
        bots = data;
        updateBotLimitBadge();

        if (currentUser.role === "admin" && (initial || Date.now() - lastFleetFetch > 15000)) {
            lastFleetFetch = Date.now();
            loadAdminUserBots();
        }

        if (botsChanged || initial) {
            renderBotsGrid();
            renderSidebarList();
            
            if (selectedBotId) {
                const currentBot = bots.find(b => b.id === selectedBotId);
                if (currentBot) {
                    updateWorkspaceBotDetails(currentBot);
                }
            }
        }
    } catch (err) {
        console.error("Error fetching bots:", err);
    }
}

// Render Grid of Bots on Main Dashboard View
function renderBotsGrid() {
    const grid = document.getElementById("bots-grid");
    if (!grid) return;

    const subtitle = document.getElementById("applications-subtitle");
    if (currentUser.role === "admin") {
        if (subtitle) {
            subtitle.style.display = "block";
            subtitle.textContent = "Every operator on this host, grouped by account. Click an operator to inspect bot states and control them.";
        }
        grid.classList.add("fleet-mode");
        renderFleetGrid(grid);
        return;
    }
    grid.classList.remove("fleet-mode");
    if (subtitle) subtitle.style.display = "none";

    renderUserApplications(grid);
}

// Relative "x minutes ago" label for timestamps
function timeAgo(iso) {
    if (!iso) return "—";
    const then = new Date(iso).getTime();
    if (Number.isNaN(then)) return "—";
    const diff = Math.max(0, Date.now() - then);
    const mins = Math.floor(diff / 60000);
    if (mins < 1) return "just now";
    if (mins < 60) return `${mins}m ago`;
    const hours = Math.floor(mins / 60);
    if (hours < 24) return `${hours}h ago`;
    const days = Math.floor(hours / 24);
    if (days < 30) return `${days}d ago`;
    return new Date(iso).toLocaleDateString();
}

function formatDate(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "—";
    return d.toLocaleDateString(undefined, { day: "2-digit", month: "short", year: "numeric" });
}

// Operator dashboard: plan strip + professional application cards
function renderUserApplications(grid) {
    const plan = currentUser.plan || {};
    const running = bots.filter(b => b.status === "running").length;
    const limit = plan.bot_limit || 0;
    const usedPct = limit > 0 ? Math.min(100, Math.round((bots.length / limit) * 100)) : 0;

    let lifePct = 0;
    if (plan.started_at && plan.expires_at) {
        const from = new Date(plan.started_at).getTime();
        const to = new Date(plan.expires_at).getTime();
        const now = Date.now();
        if (to > from) lifePct = Math.max(0, Math.min(100, Math.round(((now - from) / (to - from)) * 100)));
    }

    const planStrip = plan.is_active ? `
        <div class="user-plan-strip">
            <div class="ups-main">
                <span class="ups-label">CURRENT PACKAGE</span>
                <strong class="ups-plan">${escapeHTML(plan.plan_name || "Package")}</strong>
                <span class="ups-expiry">Expires ${formatDate(plan.expires_at)} &bull; ${plan.days_left} day${plan.days_left === 1 ? "" : "s"} left</span>
            </div>
            <div class="ups-usage">
                <div class="ups-usage-head">
                    <span>Bot slots</span>
                    <strong>${bots.length} / ${limit}</strong>
                </div>
                <div class="ups-bar"><i style="width: ${usedPct}%"></i></div>
                <div class="ups-usage-head" style="margin-top: 0.6rem;">
                    <span>Validity used</span>
                    <strong>${lifePct}%</strong>
                </div>
                <div class="ups-bar validity"><i style="width: ${lifePct}%"></i></div>
            </div>
            <div class="ups-side">
                <div class="ups-live ${running ? "live" : ""}">${running} RUNNING</div>
                <button class="btn btn-secondary" onclick="switchMainTab(null, 'packages-tab')">Renew</button>
            </div>
        </div>
    ` : plan.expired ? `
        <div class="user-plan-strip expired">
            <div class="ups-main">
                <span class="ups-label">CURRENT PACKAGE</span>
                <strong class="ups-plan">${escapeHTML(plan.plan_name || "Package")} expired</strong>
                <span class="ups-expiry">Expired ${formatDate(plan.expires_at)}. Renew to start your bots again.</span>
            </div>
            <div class="ups-side">
                <button class="btn btn-primary" onclick="switchMainTab(null, 'packages-tab')">Renew Package</button>
            </div>
        </div>
    ` : "";

    if (bots.length === 0) {
        grid.innerHTML = planStrip + `
            <div class="empty-state" style="grid-column: 1 / -1;">
                <svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="m12 3-1.912 5.886A2 2 0 0 1 8.18 10.18L2.293 12.09a2 2 0 0 0 0 3.82l5.886 1.912a2 2 0 0 1 1.912 1.912l1.912 5.886a2 2 0 0 0 3.82 0l1.912-5.886a2 2 0 0 1 1.912-1.912l5.886-1.912a2 2 0 0 0 0-3.82l-5.886-1.912a2 2 0 0 1-1.912-1.912L13.91 3a2 2 0 0 0-3.82 0Z"/></svg>
                <h3>No applications yet</h3>
                <p>Three steps and your bot is live on this host.</p>
                <div class="onboard-steps">
                    <div class="onboard-step"><span>1</span><div><strong>Create a workspace</strong><p>Give it a name — you get a private folder.</p></div></div>
                    <div class="onboard-step"><span>2</span><div><strong>Upload your bot files</strong><p>ZIP, Git repo, or paste the script directly.</p></div></div>
                    <div class="onboard-step"><span>3</span><div><strong>Pick a startup file and run</strong><p>Logs, console and file manager are built in.</p></div></div>
                </div>
                <button class="btn btn-primary" onclick="openAddBotModal()">
                    <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
                    Host New Bot
                </button>
            </div>
        `;
        return;
    }

    const cards = bots.map(bot => {
        const isRunning = bot.status === "running";
        const sourceLabel = bot.source_type === "workspace" ? "Workspace"
            : bot.source_type === "git" ? "Git Repository"
            : bot.source_type === "zip" ? "ZIP Archive" : "Pasted Script";

        return `
        <div class="app-card" onclick="viewBotWorkspace('${bot.id}')">
            <div class="app-card-top">
                <div class="app-ident">
                    <span class="app-dot ${isRunning ? "live" : ""}"></span>
                    <div class="app-ident-text">
                        <h4 class="app-name">${escapeHTML(bot.name)}</h4>
                        <span class="app-source">${sourceLabel} &bull; created ${timeAgo(bot.created_at)}</span>
                    </div>
                </div>
                <span class="bot-status-badge status-${bot.status}">${bot.status}</span>
            </div>

            <div class="app-meta">
                <div class="app-meta-cell">
                    <span>STARTUP FILE</span>
                    <strong>${escapeHTML(bot.entrypoint || "not set")}</strong>
                </div>
                <div class="app-meta-cell">
                    <span>ENV VARS</span>
                    <strong>${Object.keys(bot.env_vars || {}).length}</strong>
                </div>
                <div class="app-meta-cell">
                    <span>AUTO RESTART</span>
                    <strong>${bot.auto_restart ? "ON" : "OFF"}</strong>
                </div>
                <div class="app-meta-cell">
                    <span>TELEGRAM</span>
                    <strong>${bot.bot_username
                        ? `<a href="https://t.me/${escapeHTML(bot.bot_username)}" target="_blank" onclick="event.stopPropagation()">@${escapeHTML(bot.bot_username)}</a>`
                        : "—"}</strong>
                </div>
            </div>

            <div class="app-actions" onclick="event.stopPropagation()">
                ${isRunning
                    ? `<button class="btn btn-secondary" onclick="controlBot('${bot.id}', 'stop')">
                            <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="4" y="4" width="16" height="16" rx="2"/></svg>
                            Stop
                       </button>`
                    : `<button class="btn btn-primary" onclick="controlBot('${bot.id}', 'start')" ${bot.status === "installing" || !bot.entrypoint ? "disabled" : ""}>
                            <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="5 3 19 12 5 21 5 3"/></svg>
                            Start
                       </button>`}
                <button class="btn btn-secondary" onclick="controlBot('${bot.id}', 'restart')" ${bot.status === "installing" || !bot.entrypoint ? "disabled" : ""}>
                    <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/></svg>
                    Restart
                </button>
                <button class="btn btn-secondary" onclick="openBotConsole('${bot.id}')">
                    <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>
                    Console
                </button>
                <button class="btn btn-secondary app-manage" onclick="viewBotWorkspace('${bot.id}')">
                    <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>
                    Manage
                </button>
            </div>
        </div>`;
    }).join("");

    grid.innerHTML = planStrip + cards;
    applyScrollReveal();
}

function openBotConsole(botId) {
    viewBotWorkspace(botId);
    switchTab("console");
}


// Admin fleet view: operators grouped, expandable bot lists
function renderFleetGrid(grid) {
    const groups = new Map();
    bots.forEach(bot => {
        const owner = bot.owner || "unknown";
        if (!groups.has(owner)) groups.set(owner, []);
        groups.get(owner).push(bot);
    });
    Object.keys(adminFleetCache).forEach(owner => {
        if (!groups.has(owner)) groups.set(owner, []);
    });

    const owners = [...groups.entries()].map(([owner, list]) => ({
        owner,
        bots: list,
        running: list.filter(b => b.status === "running").length,
        meta: adminFleetCache[owner] || null,
    })).sort((a, b) => b.running - a.running
        || b.bots.length - a.bots.length
        || a.owner.localeCompare(b.owner));

    if (!owners.length) {
        grid.innerHTML = `
            <div class="empty-state" style="grid-column: 1 / -1;">
                <h3>No operators yet</h3>
                <p>No user has registered or created a workspace on this host.</p>
            </div>`;
        return;
    }

    const totalRunning = bots.filter(b => b.status === "running").length;
    const summary = `
        <div class="fleet-summary">
            <div class="fleet-stat"><span>OPERATORS</span><strong>${owners.length}</strong></div>
            <div class="fleet-stat"><span>TOTAL BOTS</span><strong>${bots.length}</strong></div>
            <div class="fleet-stat"><span>RUNNING</span><strong style="color: var(--accent);">${totalRunning}</strong></div>
            <div class="fleet-stat"><span>STOPPED</span><strong>${bots.length - totalRunning}</strong></div>
        </div>`;

    const cards = owners.map(({ owner, bots: ownerBots, running, meta }) => {
        const expanded = expandedFleetUsers.has(owner);
        const planName = meta && meta.plan_name ? meta.plan_name : "No package";
        const planActive = meta ? meta.plan_active : false;
        const daysLeft = meta && meta.days_left !== null && meta.days_left !== undefined ? `${meta.days_left}d left` : null;
        const limit = meta && meta.bot_limit ? `${ownerBots.length}/${meta.bot_limit}` : `${ownerBots.length}`;

        const rows = ownerBots.length ? ownerBots.map(bot => `
            <div class="fleet-bot-row">
                <span class="fleet-dot ${bot.status === "running" ? "live" : ""}"></span>
                <div class="fleet-bot-main">
                    <strong>${escapeHTML(bot.name)}</strong>
                    <div class="fleet-bot-meta">
                        Startup: ${escapeHTML(bot.entrypoint || "not set")}
                        &bull; ${Object.keys(bot.env_vars || {}).length} env vars
                        ${bot.bot_username ? `&bull; <a href="https://t.me/${escapeHTML(bot.bot_username)}" target="_blank">@${escapeHTML(bot.bot_username)}</a>` : ""}
                    </div>
                </div>
                <span class="bot-status-badge status-${bot.status}">${bot.status}</span>
                <div class="fleet-bot-actions">
                    ${bot.status === "running"
                        ? `<button class="btn btn-secondary btn-icon" title="Stop bot" onclick="controlBot('${bot.id}', 'stop')"><svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="4" y="4" width="16" height="16" rx="2"/></svg></button>`
                        : `<button class="btn btn-primary btn-icon" title="${bot.entrypoint ? "Start bot" : "Choose a startup file first"}" onclick="controlBot('${bot.id}', 'start')" ${bot.status === "installing" || !bot.entrypoint ? "disabled" : ""}><svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="5 3 19 12 5 21 5 3"/></svg></button>`}
                    <button class="btn btn-secondary btn-icon" title="Restart bot" onclick="controlBot('${bot.id}', 'restart')" ${bot.status === "installing" || !bot.entrypoint ? "disabled" : ""}><svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/></svg></button>
                    <button class="btn btn-secondary" onclick="viewBotWorkspace('${bot.id}')">Manage</button>
                </div>
            </div>
        `).join("") : `<div class="fleet-empty">This operator has not hosted any bot yet.</div>`;

        return `
        <div class="fleet-card ${expanded ? "expanded" : ""}" data-owner="${escapeHTML(owner)}">
            <button type="button" class="fleet-head" onclick="toggleFleetUser('${escapeHTML(owner)}')">
                <span class="fleet-avatar">${escapeHTML((owner[0] || "?").toUpperCase())}</span>
                <span class="fleet-identity">
                    <span class="fleet-name">${escapeHTML(owner)}</span>
                    <span class="fleet-sub">
                        <span class="txn-status ${planActive ? "txn-completed" : "txn-rejected"}">${escapeHTML(planName)}${daysLeft ? ` &bull; ${daysLeft}` : ""}</span>
                    </span>
                </span>
                <span class="fleet-figures">
                    <span class="fleet-run-badge ${running ? "live" : ""}">${running} RUNNING</span>
                    <span class="fleet-count">${limit} ${ownerBots.length === 1 ? "BOT" : "BOTS"}</span>
                </span>
                <svg class="fleet-chevron" xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="6 9 12 15 18 9"/></svg>
            </button>
            <div class="fleet-body" style="display: ${expanded ? "block" : "none"};">
                ${rows}
            </div>
        </div>`;
    }).join("");

    grid.innerHTML = summary + cards;
}

function toggleFleetUser(owner) {
    if (expandedFleetUsers.has(owner)) {
        expandedFleetUsers.delete(owner);
    } else {
        expandedFleetUsers.add(owner);
    }
    renderBotsGrid();
}

// Render Sidebar List inside Workspace View
function renderSidebarList() {
    const list = document.getElementById("sidebar-bots-list");
    if (!list) return;

    list.innerHTML = bots.map(bot => `
        <div class="sidebar-item ${bot.id === selectedBotId ? 'active' : ''}" onclick="selectBot('${bot.id}')">
            <div style="max-width: 70%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">
                <strong style="font-size: 0.8125rem; font-family: 'Fira Code', monospace;">${escapeHTML(bot.name)}</strong>
            </div>
            <span class="bot-status-badge status-${bot.status}" style="font-size: 0.6rem; padding: 0.15rem 0.4rem;">${bot.status}</span>
        </div>
    `).join("");
}

function viewBotWorkspace(botId) {
    document.getElementById("dashboard-view").style.display = "none";
    document.getElementById("workspace-view").style.display = "block";
    selectBot(botId);
}

function showDashboardView() {
    if (history.state && history.state.view === "workspace") {
        history.back();
    } else {
        showDashboardViewInternal();
    }
}

function showDashboardViewInternal() {
    closeLogSocket();
    stopMetricsPolling();
    stopStatsPolling();
    selectedBotId = null;
    document.getElementById("workspace-view").style.display = "none";
    document.getElementById("dashboard-view").style.display = "block";
    fetchBots(true);
}

// Select Bot inside Workspace
function selectBot(botId, preventStateUpdate = false) {
    selectedBotId = botId;
    renderSidebarList();

    const bot = bots.find(b => b.id === botId);
    if (!bot) return;

    // Reset tabs
    switchTab('console');

    // Populate Details
    updateWorkspaceBotDetails(bot);

    // The authenticated WebSocket sends the recent log tail and then follows
    // new output continuously, so the console never needs a page reload.
    setupLogWebSocket(botId);

    // Live stat cards next to the console
    startStatsPolling();

    // Setup Env variables
    loadEnvVariables(bot.env_vars);
    loadStartupFileOptions(bot);

    // Load requirements.txt
    loadRequirements(botId);
    
    // Load Web IDE files
    loadFilesIDE(botId);

    // Setup performance metrics charts
    setupMetricsCharts(botId);

    // Handle history state updates
    if (!preventStateUpdate) {
        if (history.state && history.state.view === "workspace") {
            if (history.state.botId !== botId) {
                history.replaceState({ view: "workspace", botId: botId }, "", "");
            }
        } else {
            history.pushState({ view: "workspace", botId: botId }, "", "");
        }
    }
}

function updateWorkspaceBotDetails(bot) {
    document.getElementById("ws-bot-name").textContent = bot.name;
    document.getElementById("ws-bot-owner-badge").textContent = `Owner: ${bot.owner}`;
    
    const tgBadge = document.getElementById("ws-bot-telegram-badge");
    if (tgBadge) {
        if (bot.bot_telegram_name && bot.bot_username) {
            tgBadge.innerHTML = `🤖 ${escapeHTML(bot.bot_telegram_name)} (<a href="https://t.me/${escapeHTML(bot.bot_username)}" target="_blank" style="color: var(--accent); text-decoration: underline;">@${escapeHTML(bot.bot_username)}</a>)`;
            tgBadge.style.display = "inline-block";
        } else {
            tgBadge.style.display = "none";
        }
    }
    
    const badge = document.getElementById("ws-bot-status-badge");
    badge.className = `bot-status-badge status-${bot.status}`;
    badge.textContent = bot.status;

    const startBtn = document.getElementById("ws-btn-start");
    const stopBtn = document.getElementById("ws-btn-stop");
    const restartBtn = document.getElementById("ws-btn-restart");
    const startupInput = document.getElementById("startup-entrypoint-input");
    const startupSaveBtn = document.getElementById("btn-save-startup-file");

    const running = bot.status === "running";
    const installing = bot.status === "installing";
    startBtn.style.display = "inline-flex";
    stopBtn.style.display = "inline-flex";
    startBtn.disabled = running || installing || !bot.entrypoint;
    stopBtn.disabled = !running;
    restartBtn.disabled = installing || !bot.entrypoint;
    if (startupInput) startupInput.disabled = running;
    if (startupSaveBtn) startupSaveBtn.disabled = running;
}

async function loadStartupFileOptions(bot) {
    const input = document.getElementById("startup-entrypoint-input");
    const options = document.getElementById("startup-entrypoint-options");
    const status = document.getElementById("startup-entrypoint-status");
    if (!input || !options || !bot) return;

    input.value = bot.entrypoint || "";
    options.innerHTML = "";
    status.textContent = "Loading Python files from this bot...";

    try {
        const res = await fetch(`/api/bots/${encodeURIComponent(bot.id)}/files`);
        if (!res.ok) throw new Error((await res.json()).detail || "Could not load project files.");
        const files = await res.json();
        const scripts = files.filter(file => !file.is_dir && file.path.toLowerCase().endsWith(".py"));
        options.innerHTML = scripts.map(file => `<option value="${escapeHTML(file.path)}"></option>`).join("");
        status.textContent = scripts.length
            ? (bot.entrypoint
                ? `${scripts.length} Python file(s) available. Select one or type a relative path.`
                : `${scripts.length} Python file(s) available. Choose one and save it before starting.`)
            : "No Python files found yet. Upload/create one, then enter its relative path.";
    } catch (err) {
        status.textContent = err.message || "Could not load project files.";
    }
}

async function saveStartupFile() {
    if (!selectedBotId) return;
    const input = document.getElementById("startup-entrypoint-input");
    const status = document.getElementById("startup-entrypoint-status");
    const button = document.getElementById("btn-save-startup-file");
    const entrypoint = input.value.trim();
    if (!entrypoint) {
        status.textContent = "Enter or select a Python startup file first.";
        input.focus();
        return;
    }

    button.disabled = true;
    status.textContent = "Checking file and saving startup settings...";
    try {
        const res = await fetch(`/api/bots/${encodeURIComponent(selectedBotId)}/entrypoint`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ entrypoint })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Could not save startup file.");

        input.value = data.entrypoint;
        const bot = bots.find(item => item.id === selectedBotId);
        if (bot) {
            bot.entrypoint = data.entrypoint;
            updateWorkspaceBotDetails(bot);
        }
        status.textContent = `Saved: ${data.entrypoint}. This file will run the next time the bot starts.`;
        fetchBots(false);
    } catch (err) {
        status.textContent = err.message || "Could not save startup file.";
    } finally {
        const bot = bots.find(item => item.id === selectedBotId);
        button.disabled = !!bot && bot.status === "running";
    }
}

// Switch workspace tabs
function switchTab(tabId) {
    document.querySelectorAll(".tab").forEach(tab => {
        tab.classList.remove("active");
    });
    document.querySelectorAll(".tab-content").forEach(content => {
        content.classList.remove("active");
    });

    document.querySelector(`.tab[onclick="switchTab('${tabId}')"]`).classList.add("active");
    document.getElementById(`tab-${tabId}`).classList.add("active");

    if (tabId === 'files' && aceEditor) {
        aceEditor.resize();
    }
    if (tabId === "env" && selectedBotId) {
        const bot = bots.find(item => item.id === selectedBotId);
        if (bot) loadStartupFileOptions(bot);
    }
}

// Add Bot Modal
function openAddBotModal() {
    if (currentUser.role !== "admin") {
        const plan = currentUser.plan || {};
        if (!plan.is_active) {
            alert(plan.expired
                ? "Your hosting package has expired. Renew it from the Packages tab to host bots."
                : "Purchase a hosting package from the Packages tab before hosting a bot.");
            switchMainTab(null, "packages-tab");
            return;
        }
    }
    document.getElementById("add-bot-modal").classList.add("open");
}

function closeAddBotModal() {
    document.getElementById("add-bot-modal").classList.remove("open");
    document.getElementById("add-bot-form").reset();
}

// Add Bot Form
async function handleAddBot(e) {
    e.preventDefault();
    const submitBtn = e.target.querySelector('button[type="submit"]');
    submitBtn.disabled = true;
    submitBtn.textContent = "Creating...";

    const formData = new FormData(e.target);
    const overlay = document.getElementById("creation-loading-overlay");
    const terminalLogs = document.getElementById("creation-terminal-logs");
    if (overlay) overlay.style.display = "flex";
    if (terminalLogs) {
        terminalLogs.textContent = "Creating your empty bot workspace...";
    }

    try {
        const res = await fetch("/api/bots", {
            method: "POST",
            body: formData
        });

        if (res.ok) {
            const bot = await res.json();
            closeAddBotModal();
            if (overlay) overlay.style.display = "none";
            await fetchBots(true);
            if (bot && bot.id) {
                viewBotWorkspace(bot.id);
                switchTab("files");
            }
        } else {
            if (overlay) overlay.style.display = "none";
            const err = await res.json().catch(() => ({}));
            alert(`Error: ${err.detail || "Failed to add bot"}`);
        }
    } catch (err) {
        if (overlay) overlay.style.display = "none";
        console.error(err);
        alert(err.message || "Failed to connect to server.");
    } finally {
        submitBtn.disabled = false;
        submitBtn.textContent = "Create Workspace";
    }
}

// Control Bot processes
function showToast(message, tone = "info") {
    let host = document.getElementById("toast-host");
    if (!host) {
        host = document.createElement("div");
        host.id = "toast-host";
        document.body.appendChild(host);
    }
    const toast = document.createElement("div");
    toast.className = `toast toast-${tone}`;
    toast.textContent = message;
    host.appendChild(toast);
    setTimeout(() => {
        toast.classList.add("toast-out");
        setTimeout(() => toast.remove(), 250);
    }, 5000);
}

async function controlBot(botId, action) {
    try {
        const res = await fetch(`/api/bots/${botId}/${action}`, {
            method: "POST"
        });
        if (res.ok) {
            const data = await res.json().catch(() => ({}));
            if (data.status === "installing") {
                showToast("Installing requirements.txt — the bot starts automatically when it finishes.");
            }
            fetchBots(false);
        } else {
            const err = await res.json();
            alert(`Failed: ${err.detail}`);
        }
    } catch (err) {
        console.error(err);
        alert("Failed to connect to server.");
    }
}

function handleWSControlBot(action) {
    if (!selectedBotId) return;
    controlBot(selectedBotId, action);
}

// Delete Bot
async function deleteSelectedBot() {
    if (!selectedBotId) return;
    const bot = bots.find(b => b.id === selectedBotId);
    if (!bot) return;

    if (!confirm(`Are you absolutely sure you want to delete '${bot.name}'? This will delete all code, packages, and logs.`)) {
        return;
    }

    try {
        const res = await fetch(`/api/bots/${selectedBotId}`, {
            method: "DELETE"
        });

        if (res.ok) {
            showDashboardView();
        } else {
            const err = await res.json();
            alert(`Error: ${err.detail || "Failed to delete bot"}`);
        }
    } catch (err) {
        console.error(err);
    }
}

// Load logs initially
async function loadLogs(botId) {
    const terminal = document.getElementById("terminal-console");
    if (!terminal) return;

    terminal.textContent = "Loading console logs...";
    try {
        const res = await fetch(`/api/bots/${botId}/logs`);
        if (res.ok) {
            const logs = await res.text();
            terminal.textContent = logs || "No logs yet.";
            terminal.scrollTop = terminal.scrollHeight;
        }
    } catch (err) {
        terminal.textContent = "Error reading logs from server.";
    }
}

// Set up WebSocket for live logs
function setupLogWebSocket(botId) {
    closeLogSocket();
    const terminal = document.getElementById("terminal-console");
    if (!terminal) return;
    if (!Object.prototype.hasOwnProperty.call(logOffsets, botId)) {
        logOffsets[botId] = 0;
        terminal.textContent = "Connecting to live bot console...";
    }

    const connect = () => {
        if (selectedBotId !== botId) return;
        const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
        const wsUrl = `${protocol}//${window.location.host}/api/bots/${encodeURIComponent(botId)}/logs/ws?after=${encodeURIComponent(logOffsets[botId] || 0)}`;
        logSocket = new WebSocket(wsUrl);

        logSocket.onopen = () => {
            terminal.dataset.connection = "connected";
            logReconnectAttempts[botId] = 0;
            const notice = terminal.dataset.reconnectNotice;
            if (notice) {
                terminal.textContent = terminal.textContent.replace(notice, "");
                delete terminal.dataset.reconnectNotice;
            }
        };

        logSocket.onmessage = (event) => {
            try {
                const message = JSON.parse(event.data);
                if (message.type === "snapshot") {
                    terminal.textContent = message.text || "";
                } else if (message.type === "line") {
                    terminal.textContent += message.text || "";
                }
                if (Number.isFinite(message.offset)) logOffsets[botId] = message.offset;
                // Prevent long-running sessions from growing the browser buffer forever.
                if (terminal.textContent.length > 250000) {
                    terminal.textContent = terminal.textContent.slice(-200000);
                }
                terminal.scrollTop = terminal.scrollHeight;
            } catch (err) {
                console.error("Invalid live console message:", err);
            }
        };

        logSocket.onclose = (event) => {
            if (selectedBotId !== botId) return;
            if ([4401, 4403, 4404].includes(event.code)) {
                terminal.dataset.connection = "closed";
                terminal.textContent += "\n[Console access denied or bot no longer available.]\n";
                return;
            }
            terminal.dataset.connection = "reconnecting";
            const attempts = (logReconnectAttempts[botId] || 0) + 1;
            logReconnectAttempts[botId] = attempts;
            const delayMs = Math.min(1000 * (2 ** Math.min(attempts - 1, 4)), 15000);
            if (!terminal.dataset.reconnectNotice) {
                const notice = `\n[Console disconnected (code ${event.code}); reconnecting in ${Math.ceil(delayMs / 1000)}s...]\n`;
                terminal.textContent += notice;
                terminal.dataset.reconnectNotice = notice;
            }
            logReconnectTimer = setTimeout(connect, delayMs);
        };

        logSocket.onerror = () => {
            // Closing triggers onclose, which reconnects without reloading the page.
            if (logSocket && logSocket.readyState < WebSocket.CLOSING) logSocket.close();
        };
    };
    connect();
}

function closeLogSocket() {
    if (logReconnectTimer) {
        clearTimeout(logReconnectTimer);
        logReconnectTimer = null;
    }
    if (logSocket) {
        logSocket.onclose = null;
        logSocket.close();
        logSocket = null;
    }
}

function clearConsole() {
    const terminal = document.getElementById("terminal-console");
    if (terminal) terminal.textContent = "";
}

// Env Variables Manager
function loadEnvVariables(envVars) {
    const list = document.getElementById("env-variables-list");
    if (!list) return;

    list.innerHTML = "";
    Object.entries(envVars).forEach(([key, val]) => {
        addEnvRowWithValue(key, val);
    });

    if (Object.keys(envVars).length === 0) {
        addEnvRow();
    }
}

function addEnvRow() {
    addEnvRowWithValue("", "");
}

function addEnvRowWithValue(key, value) {
    const list = document.getElementById("env-variables-list");
    const row = document.createElement("div");
    row.className = "env-row";
    row.innerHTML = `
        <input type="text" class="form-control env-key text-green" placeholder="Variable Name" value="${escapeHTML(key)}" required style="font-family: 'Fira Code', monospace;">
        <input type="text" class="form-control env-value text-green" placeholder="Value" value="${escapeHTML(value)}" required style="font-family: 'Fira Code', monospace;">
        <button type="button" class="btn btn-danger btn-icon" onclick="this.parentElement.remove()" style="padding: 0.5rem;">
            <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
        </button>
    `;
    list.appendChild(row);
}

async function saveEnvVariables() {
    if (!selectedBotId) return;

    const rows = document.querySelectorAll("#env-variables-list .env-row");
    const env_vars = {};
    let valid = true;

    rows.forEach(row => {
        const key = row.querySelector(".env-key").value.trim();
        const val = row.querySelector(".env-value").value.trim();
        if (key) {
            env_vars[key] = val;
        } else {
            valid = false;
        }
    });

    if (!valid) {
        alert("Environment variable name cannot be empty.");
        return;
    }

    const saveBtn = document.getElementById("btn-save-env");
    saveBtn.disabled = true;
    saveBtn.textContent = "Saving...";

    try {
        const res = await fetch(`/api/bots/${selectedBotId}/env`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(env_vars)
        });

        if (res.ok) {
            const bot = bots.find(b => b.id === selectedBotId);
            if (bot) bot.env_vars = env_vars;
            alert("Environment variables updated successfully!");
        } else {
            const err = await res.json();
            alert(`Error: ${err.detail}`);
        }
    } catch (err) {
        console.error(err);
        alert("Failed to save variables.");
    } finally {
        saveBtn.disabled = false;
        saveBtn.textContent = "Save Variables";
    }
}

// Single Package Pip install
async function handleInstallPackage(e) {
    e.preventDefault();
    if (!selectedBotId) return;

    const input = document.getElementById("package_name");
    const name = input.value.trim();
    if (!name) return;

    const btn = e.target.querySelector("button");
    btn.disabled = true;
    btn.textContent = "Installing...";

    try {
        const res = await fetch(`/api/bots/${selectedBotId}/install`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ package_name: name })
        });

        if (res.ok) {
            input.value = "";
            switchTab('console');
            alert(`Installing '${name}' in the background. Check console logs for progress!`);
            fetchBots(false);
        } else {
            const err = await res.json();
            alert(`Error: ${err.detail}`);
        }
    } catch (err) {
        console.error(err);
        alert("Failed to install package.");
    } finally {
        btn.disabled = false;
        btn.textContent = "Install Package";
    }
}

// requirements.txt saving and installing
async function handleInstallRequirements() {
    if (!selectedBotId) return;

    const btn = document.getElementById("btn-install-reqs");
    btn.disabled = true;

    // First save
    const saved = await saveRequirements(false);
    if (!saved) {
        btn.disabled = false;
        return;
    }

    try {
        const res = await fetch(`/api/bots/${selectedBotId}/install-requirements`, {
            method: "POST"
        });

        if (res.ok) {
            switchTab('console');
            alert("Installing requirements.txt in the background. Check console logs for progress!");
            fetchBots(false);
        } else {
            const err = await res.json();
            alert(`Error: ${err.detail}`);
        }
    } catch (err) {
        console.error(err);
        alert("Failed to start requirements installation.");
    } finally {
        btn.disabled = false;
    }
}

async function loadRequirements(botId) {
    const area = document.getElementById("requirements_content");
    if (!area) return;
    area.value = "Loading requirements.txt...";
    try {
        const res = await fetch(`/api/bots/${botId}/requirements`);
        if (res.ok) {
            const data = await res.json();
            area.value = data.requirements;
        } else {
            area.value = "Error loading requirements.txt";
        }
    } catch (err) {
        console.error(err);
        area.value = "Error loading requirements.txt";
    }
}

async function saveRequirements(showNotification = true) {
    if (!selectedBotId) return false;
    const content = document.getElementById("requirements_content").value;
    try {
        const res = await fetch(`/api/bots/${selectedBotId}/requirements`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ requirements: content })
        });
        if (res.ok) {
            if (showNotification) alert("requirements.txt saved successfully!");
            return true;
        } else {
            alert("Failed to save requirements.txt");
            return false;
        }
    } catch (err) {
        console.error(err);
        alert("Error saving requirements.");
        return false;
    }
}

// --- Web IDE Code Editor (Ace Editor CDN Integration) ---

function initAceEditor() {
    const container = document.getElementById("ide-editor");
    if (!container) return;
    
    aceEditor = ace.edit("ide-editor");
    aceEditor.setTheme("ace/theme/tomorrow_night_eighties"); // Cyberpunk-like dark theme
    aceEditor.session.setMode("ace/mode/python");
    aceEditor.setReadOnly(true);
    
    // Bind Ctrl+S shortcut to save active file
    aceEditor.commands.addCommand({
        name: 'saveFile',
        bindKey: {win: 'Ctrl-S', mac: 'Command-S'},
        exec: function(editor) {
            saveActiveFileIDE();
        }
    });
}

// ================= Pterodactyl-style File Manager =================
let fmDir = "";            // current directory, relative to bot root
let fmItems = [];          // items in the current directory
let fmSelected = new Set();

function fmApi(path) { return `/api/bots/${selectedBotId}/fm/${path}`; }

async function fmPost(path, body) {
    const res = await fetch(fmApi(path), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
    });
    if (!res.ok) {
        let msg = "Request failed";
        try { msg = (await res.json()).detail || msg; } catch (e) {}
        throw new Error(msg);
    }
    return res.json();
}

function loadFilesIDE(botId) { fmDir = ""; fmSelected.clear(); return fmLoad(""); }

async function fmLoad(dir) {
    if (!selectedBotId) return;
    const table = document.getElementById("fm-table");
    try {
        const res = await fetch(`${fmApi("list")}?dir=${encodeURIComponent(dir)}`);
        if (!res.ok) throw new Error((await res.json()).detail || "Failed to list");
        const data = await res.json();
        fmDir = data.dir;
        fmItems = data.items;
        fmSelected.clear();
        fmRender();
    } catch (err) {
        table.innerHTML = `<div class="pt-fm-empty">${escapeHTML(err.message)}</div>`;
    }
}

function fmFormatSize(bytes) {
    if (bytes < 1024) return `${bytes} Bytes`;
    const units = ["KiB", "MiB", "GiB", "TiB"];
    let v = bytes / 1024, i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(2)} ${units[i]}`;
}

function fmFormatDate(iso) {
    const d = new Date(iso);
    const diff = (Date.now() - d.getTime()) / 1000;
    if (diff < 60) return "less than a minute ago";
    return d.toLocaleString(undefined, { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
}

function fmJoin(...parts) { return parts.filter(Boolean).join("/"); }

function fmRenderBreadcrumb() {
    const bc = document.getElementById("fm-breadcrumb");
    const segs = fmDir ? fmDir.split("/") : [];
    let html = `<span class="pt-bc-sep">/</span><a onclick="fmLoad('')">home</a><span class="pt-bc-sep">/</span><a onclick="fmLoad('')">container</a><span class="pt-bc-sep">/</span>`;
    let acc = "";
    segs.forEach((s, i) => {
        acc = fmJoin(acc, s);
        const target = acc;
        html += i === segs.length - 1
            ? `<span class="pt-bc-current">${escapeHTML(s)}</span>`
            : `<a onclick="fmLoad('${target.replace(/'/g, "\\'")}')">${escapeHTML(s)}</a><span class="pt-bc-sep">/</span>`;
    });
    bc.innerHTML = html;
}

function fmRender() {
    fmRenderBreadcrumb();
    const table = document.getElementById("fm-table");
    const folderIcon = `<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor"><path d="M10 4H4a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-8z"/></svg>`;
    const fileIcon = `<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/></svg>`;

    let rows = "";
    if (fmDir) {
        const parent = fmDir.split("/").slice(0, -1).join("/");
        rows += `<div class="pt-fm-row pt-fm-up" onclick="fmLoad('${parent.replace(/'/g, "\\'")}')"><span class="pt-fm-check"></span><span class="pt-fm-icon">${folderIcon}</span><span class="pt-fm-name">..</span><span></span><span></span><span></span></div>`;
    }
    if (!fmItems.length && !fmDir) {
        rows += `<div class="pt-fm-empty">This directory seems to be empty.</div>`;
    }
    fmItems.forEach((it, idx) => {
        rows += `
        <div class="pt-fm-row${fmSelected.has(it.name) ? " is-selected" : ""}" data-idx="${idx}" oncontextmenu="fmOpenMenu(event, ${idx})">
            <span class="pt-fm-check"><input type="checkbox" ${fmSelected.has(it.name) ? "checked" : ""} onclick="event.stopPropagation(); fmToggleSelect(${idx}, this.checked)"></span>
            <span class="pt-fm-icon">${it.is_dir ? folderIcon : fileIcon}</span>
            <span class="pt-fm-name" onclick="fmOpen(${idx})">${escapeHTML(it.name)}</span>
            <span class="pt-fm-size">${it.is_dir ? "" : fmFormatSize(it.size)}</span>
            <span class="pt-fm-date">${fmFormatDate(it.modified)}</span>
            <span class="pt-fm-dots" onclick="fmOpenMenu(event, ${idx})">&#8226;&#8226;&#8226;</span>
        </div>`;
    });
    table.innerHTML = rows;
    fmUpdateBulk();
}

function fmToggleSelect(idx, checked) {
    const name = fmItems[idx].name;
    checked ? fmSelected.add(name) : fmSelected.delete(name);
    fmUpdateBulk();
}

function fmToggleSelectAll(checked) {
    fmSelected.clear();
    if (checked) fmItems.forEach(it => fmSelected.add(it.name));
    fmRender();
}

function fmUpdateBulk() {
    const show = fmSelected.size > 0 ? "inline-flex" : "none";
    document.getElementById("fm-bulk-delete").style.display = show;
    document.getElementById("fm-bulk-archive").style.display = show;
    document.getElementById("fm-bulk-download").style.display = show;

    const all = document.getElementById("fm-select-all");
    if (all) {
        all.checked = fmItems.length > 0 && fmSelected.size === fmItems.length;
        all.indeterminate = fmSelected.size > 0 && fmSelected.size < fmItems.length;
    }
}

function fmOpen(idx) {
    const it = fmItems[idx];
    if (it.is_dir) fmLoad(fmJoin(fmDir, it.name));
    else openFileIDE(fmJoin(fmDir, it.name));
}

// ---- context menu (Rename / Move / Copy / Archive / Download / Delete) ----
function fmOpenMenu(event, idx) {
    event.preventDefault();
    event.stopPropagation();
    const it = fmItems[idx];
    const menu = document.getElementById("fm-context-menu");
    const isZip = it.name.toLowerCase().endsWith(".zip");
    const entries = [
        ["Rename", "fmRename"], ["Move", "fmMove"], ["Copy", "fmCopy"],
        ["Archive", "fmArchive"],
        ...(isZip ? [["Unarchive", "fmUnarchive"]] : []),
        ...(!it.is_dir ? [["Download", "fmDownload"]] : []),
        ["Delete", "fmDelete"]
    ];
    menu.innerHTML = entries.map(([label, fn]) =>
        `<div class="pt-menu-item ${label === "Delete" ? "danger" : ""}" onclick="${fn}(${idx})">${label}</div>`).join("");
    menu.style.display = "block";
    const rect = document.getElementById("tab-files").getBoundingClientRect();
    menu.style.left = Math.min(event.clientX - rect.left, rect.width - 170) + "px";
    menu.style.top = (event.clientY - rect.top) + "px";
}
document.addEventListener("click", () => {
    const m = document.getElementById("fm-context-menu");
    if (m) m.style.display = "none";
});

async function fmRename(idx) {
    const it = fmItems[idx];
    const name = prompt("New name:", it.name);
    if (!name || name === it.name) return;
    try { await fmPost("rename", { dir: fmDir, old_name: it.name, new_name: name }); fmLoad(fmDir); }
    catch (e) { alert(e.message); }
}
async function fmMove(idx) {
    const it = fmItems[idx];
    const dest = prompt("Move to directory (relative to root, empty = root):", fmDir);
    if (dest === null) return;
    try { await fmPost("move", { dir: fmDir, names: [it.name], destination: dest.replace(/^\/+|\/+$/g, "") }); fmLoad(fmDir); }
    catch (e) { alert(e.message); }
}
async function fmCopy(idx) {
    try { await fmPost("copy", { dir: fmDir, name: fmItems[idx].name }); fmLoad(fmDir); }
    catch (e) { alert(e.message); }
}
async function fmArchive(idx) {
    try { await fmPost("archive", { dir: fmDir, names: [fmItems[idx].name] }); fmLoad(fmDir); }
    catch (e) { alert(e.message); }
}
async function fmUnarchive(idx) {
    try { await fmPost("unarchive", { dir: fmDir, name: fmItems[idx].name }); fmLoad(fmDir); }
    catch (e) { alert(e.message); }
}
function fmDownload(idx) {
    const it = fmItems[idx];
    fmDownloadWithProgress(
        `${fmApi("download")}?path=${encodeURIComponent(fmJoin(fmDir, it.name))}`,
        it.name
    );
}
async function fmDelete(idx) {
    const it = fmItems[idx];
    if (!confirm(`Delete '${it.name}'? This cannot be undone.`)) return;
    try { await fmPost("delete", { dir: fmDir, names: [it.name] }); fmLoad(fmDir); }
    catch (e) { alert(e.message); }
}
async function fmBulkDelete() {
    if (!confirm(`Delete ${fmSelected.size} selected item(s)?`)) return;
    try { await fmPost("delete", { dir: fmDir, names: [...fmSelected] }); fmLoad(fmDir); }
    catch (e) { alert(e.message); }
}
function fmBulkDownloadZip() {
    if (!fmSelected.size) return;
    const qs = new URLSearchParams({ dir: fmDir });
    [...fmSelected].forEach(name => qs.append("paths", name));
    const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
    fmDownloadWithProgress(`${fmApi("download-zip")}?${qs.toString()}`, `files-${stamp}.zip`);
}

async function fmBulkArchive() {
    try { await fmPost("archive", { dir: fmDir, names: [...fmSelected] }); fmLoad(fmDir); }
    catch (e) { alert(e.message); }
}

async function fmCreateDirectory() {
    const name = prompt("Directory name:");
    if (!name) return;
    try {
        await fetch(`/api/bots/${selectedBotId}/files/create`, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ path: fmJoin(fmDir, name), is_dir: true })
        }).then(async r => { if (!r.ok) throw new Error((await r.json()).detail); });
        fmLoad(fmDir);
    } catch (e) { alert(e.message); }
}

async function fmNewFile() {
    const name = prompt("File name:");
    if (!name) return;
    const path = fmJoin(fmDir, name);
    try {
        await fetch(`/api/bots/${selectedBotId}/files/create`, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ path, is_dir: false })
        }).then(async r => { if (!r.ok) throw new Error((await r.json()).detail); });
        openFileIDE(path);
    } catch (e) { alert(e.message); }
}

let fmTransferVerb = "UPLOADING";

function fmTransferStart(verb, names, totalBytes) {
    const overlay = document.getElementById("upload-overlay");
    if (!overlay) return;
    fmTransferVerb = verb;
    overlay.classList.remove("is-done", "is-error", "is-unknown");
    overlay.classList.toggle("is-download", verb === "DOWNLOADING");
    overlay.style.display = "flex";
    document.getElementById("upload-title").textContent =
        `${verb} ${names.length} FILE${names.length > 1 ? "S" : ""}`;
    document.getElementById("upload-files").innerHTML =
        names.slice(0, 6).map(n => `<div>${escapeHTML(n)}</div>`).join("") +
        (names.length > 6 ? `<div>+${names.length - 6} more</div>` : "");
    document.getElementById("upload-fill").style.width = "0%";
    document.getElementById("upload-pct").textContent = "0%";
    document.getElementById("upload-size").textContent =
        totalBytes ? `0 B / ${fmFormatSize(totalBytes)}` : "0 B";
}

function fmTransferProgress(loaded, total) {
    const overlay = document.getElementById("upload-overlay");
    const pctLabel = document.getElementById("upload-pct");
    if (!total) {
        overlay?.classList.add("is-unknown");
        pctLabel.textContent = "...";
        document.getElementById("upload-size").textContent = fmFormatSize(loaded);
        return;
    }
    overlay?.classList.remove("is-unknown");
    const pct = Math.min(100, Math.round((loaded / total) * 100));
    document.getElementById("upload-fill").style.width = `${pct}%`;
    pctLabel.textContent = `${pct}%`;
    document.getElementById("upload-size").textContent =
        `${fmFormatSize(loaded)} / ${fmFormatSize(total)}`;
}

function fmTransferFinish(state, message) {
    const overlay = document.getElementById("upload-overlay");
    if (!overlay) return;
    overlay.classList.remove("is-unknown");
    if (state === "done") {
        overlay.classList.add("is-done");
        document.getElementById("upload-title").textContent =
            `${fmTransferVerb === "DOWNLOADING" ? "DOWNLOAD" : "UPLOAD"} COMPLETE`;
        document.getElementById("upload-fill").style.width = "100%";
        document.getElementById("upload-pct").textContent = "100%";
    } else {
        overlay.classList.add("is-error");
        document.getElementById("upload-title").textContent = message || "TRANSFER FAILED";
    }
    setTimeout(() => {
        overlay.style.display = "none";
        overlay.classList.remove("is-done", "is-error");
    }, state === "done" ? 900 : 2600);
}

function fmSaveBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
}

async function fmDownloadWithProgress(url, filename) {
    fmTransferStart("DOWNLOADING", [filename]);
    try {
        const res = await fetch(url);
        if (!res.ok) {
            let msg = "Download failed";
            try { msg = (await res.json()).detail || msg; } catch (e) {}
            throw new Error(msg);
        }
        const total = Number(res.headers.get("Content-Length")) || 0;
        let blob;
        if (!res.body || !res.body.getReader) {
            blob = await res.blob();
            fmTransferProgress(blob.size, blob.size);
        } else {
            const reader = res.body.getReader();
            const chunks = [];
            let received = 0;
            for (;;) {
                const { done, value } = await reader.read();
                if (done) break;
                chunks.push(value);
                received += value.length;
                fmTransferProgress(received, total);
            }
            blob = new Blob(chunks, {
                type: res.headers.get("Content-Type") || "application/octet-stream"
            });
        }
        fmSaveBlob(blob, filename);
        fmTransferFinish("done");
    } catch (err) {
        fmTransferFinish("error", err.message);
    }
}

function fmUploadFiles(fileList) {
    if (!fileList || !fileList.length || !selectedBotId) return;
    const files = [...fileList];
    const fd = new FormData();
    fd.append("dir", fmDir);
    files.forEach(f => fd.append("files", f));

    const totalBytes = files.reduce((sum, f) => sum + f.size, 0);
    fmTransferStart("UPLOADING", files.map(f => f.name), totalBytes);

    const xhr = new XMLHttpRequest();
    xhr.open("POST", fmApi("upload"));
    xhr.upload.onprogress = e => {
        if (e.lengthComputable) fmTransferProgress(e.loaded, e.total);
    };
    xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) {
            fmTransferFinish("done");
            fmLoad(fmDir);
            return;
        }
        let msg = "Upload failed";
        try { msg = JSON.parse(xhr.responseText).detail || msg; } catch (e) {}
        fmTransferFinish("error", msg);
    };
    xhr.onerror = () => fmTransferFinish("error", "Network error while uploading");
    xhr.send(fd);
}

function setupFileManagerEvents() {
    const input = document.getElementById("fm-upload-input");
    input?.addEventListener("change", () => { fmUploadFiles(input.files); input.value = ""; });

    const zone = document.getElementById("tab-files");
    const hint = document.getElementById("fm-dropzone");
    ["dragenter", "dragover"].forEach(ev => zone?.addEventListener(ev, e => {
        e.preventDefault(); hint.classList.add("active");
    }));
    ["dragleave", "drop"].forEach(ev => zone?.addEventListener(ev, e => {
        e.preventDefault(); hint.classList.remove("active");
    }));
    zone?.addEventListener("drop", e => fmUploadFiles(e.dataTransfer.files));
}

// ---- file editor (Ace) ----
async function openFileIDE(path) {
    if (!selectedBotId) return;
    try {
        const res = await fetch(`/api/bots/${selectedBotId}/files/read?path=${encodeURIComponent(path)}`);
        if (!res.ok) throw new Error((await res.json()).detail || "Cannot open file");
        const data = await res.json();
        activeFilePath = path;
        document.getElementById("fm-list-view").style.display = "none";
        document.getElementById("fm-editor-view").style.display = "block";
        document.getElementById("fm-editor-path").innerHTML =
            `<span class="pt-bc-sep">/</span>home<span class="pt-bc-sep">/</span>container<span class="pt-bc-sep">/</span><span class="pt-bc-current">${escapeHTML(path)}</span>`;
        aceEditor.setValue(data.content, -1);
        aceEditor.setReadOnly(false);
        const ext = path.split(".").pop().toLowerCase();
        const modes = { py: "python", json: "json", js: "javascript", html: "html", css: "css", md: "markdown", yml: "yaml", yaml: "yaml", sh: "sh" };
        aceEditor.session.setMode("ace/mode/" + (modes[ext] || "text"));
        aceEditor.resize();
    } catch (e) { alert(e.message); }
}

function fmCloseEditor() {
    activeFilePath = null;
    document.getElementById("fm-editor-view").style.display = "none";
    document.getElementById("fm-list-view").style.display = "block";
    fmLoad(fmDir);
}

async function saveActiveFileIDE() {
    if (!selectedBotId || !activeFilePath) return;
    const btn = document.getElementById("ide-save-btn");
    btn.disabled = true;
    btn.textContent = "Saving...";
    try {
        const res = await fetch(`/api/bots/${selectedBotId}/files/write`, {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ path: activeFilePath, content: aceEditor.getValue() })
        });
        if (!res.ok) throw new Error((await res.json()).detail || "Failed to save");
        btn.textContent = "Saved ✓";
        setTimeout(() => { btn.textContent = "Save Content"; btn.disabled = false; }, 1200);
        return;
    } catch (e) { alert(e.message); }
    btn.textContent = "Save Content";
    btn.disabled = false;
}

// ================= Console: command input + live stat cards =================
let statsInterval = null;

function setupConsoleInput() {
    const input = document.getElementById("console-command-input");
    if (!input || input.dataset.bound) return;
    input.dataset.bound = "1";
    const history = [];
    let hIdx = 0;
    input.addEventListener("keydown", async (e) => {
        if (e.key === "ArrowUp" && history.length) {
            hIdx = Math.max(0, hIdx - 1); input.value = history[hIdx]; e.preventDefault();
        } else if (e.key === "ArrowDown") {
            hIdx = Math.min(history.length, hIdx + 1); input.value = history[hIdx] || ""; e.preventDefault();
        } else if (e.key === "Enter") {
            const cmd = input.value.trim();
            if (!cmd || !selectedBotId) return;
            history.push(cmd); hIdx = history.length;
            input.value = "";
            try {
                const res = await fetch(`/api/bots/${selectedBotId}/command`, {
                    method: "POST", headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ command: cmd })
                });
                if (!res.ok) {
                    const t = document.getElementById("terminal-console");
                    t.textContent += `\n[CONSOLE] ${(await res.json()).detail}\n`;
                    t.scrollTop = t.scrollHeight;
                }
            } catch (err) { console.error(err); }
        }
    });
}

function fmtBytes(n) {
    const u = ["B", "KiB", "MiB", "GiB", "TiB"];
    let i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return `${n.toFixed(i ? 2 : 0)} ${u[i]}`;
}

function fmtMegabytes(mb) {
    if (!mb && mb !== 0) return "—";
    return mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${Math.round(mb)} MB`;
}

function fmtUptime(sec) {
    const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
    return d ? `${d}d ${h}h ${m}m` : h ? `${h}h ${m}m` : m ? `${m}m ${s}s` : `${s}s`;
}

async function pollStats() {
    if (!selectedBotId) return;
    try {
        const res = await fetch(`/api/bots/${selectedBotId}/stats`);
        if (!res.ok) return;
        const s = await res.json();
        const set = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
        set("stat-address", s.address);
        set("stat-uptime", s.running ? fmtUptime(s.uptime) : "Offline");
        const cpuLimit = s.cpu_limit_cores;
        const cpuShare = cpuLimit ? (s.cpu / (cpuLimit * 100)) * 100 : s.cpu;
        const cpuLabel = document.getElementById("stat-cpu-label");
        if (cpuLabel) cpuLabel.textContent = cpuLimit ? `CPU Load (of ${cpuLimit} vCPU)` : "CPU Load";
        set("stat-cpu", s.running ? `${cpuShare.toFixed(1)}%` : "Offline");
        const memLimit = s.memory_limit_mb ? ` / ${s.memory_limit_mb} MiB` : "";
        set("stat-memory", s.running ? `${s.memory_mb.toFixed(2)} MiB${memLimit}` : "Offline");
        const diskLimit = s.disk_limit_mb ? ` / ${s.disk_limit_mb} MiB` : "";
        set("stat-disk", `${s.disk_mb.toFixed(2)} MiB${diskLimit}`);
        set("stat-net-in", fmtBytes(s.net_in));
        set("stat-net-out", fmtBytes(s.net_out));
    } catch (e) { /* ignore transient errors */ }
}

function startStatsPolling() {
    stopStatsPolling();
    pollStats();
    statsInterval = setInterval(pollStats, 2000);
}
function stopStatsPolling() {
    if (statsInterval) { clearInterval(statsInterval); statsInterval = null; }
}

// --- Live Performance Metrics (Chart.js Integration) ---

function setupMetricsCharts(botId) {
    stopMetricsPolling();
    
    // Clear data history
    cpuDataHistory = Array(15).fill(0);
    ramDataHistory = Array(15).fill(0);
    chartLabels = Array(15).fill("");
    
    // Initialize Chart instances
    initMetricsCharts();
    
    // Start Polling loop
    pollBotMetrics(botId);
    metricsPollInterval = setInterval(() => pollBotMetrics(botId), 2000);
}

function initMetricsCharts() {
    const ctxCpu = document.getElementById("chart-cpu")?.getContext("2d");
    const ctxRam = document.getElementById("chart-ram")?.getContext("2d");
    
    if (!ctxCpu || !ctxRam) return;
    
    // Destroy existing chart if initialized
    if (cpuChart) cpuChart.destroy();
    if (ramChart) ramChart.destroy();
    
    const chartOptions = {
        responsive: true,
        maintainAspectRatio: false,
        scales: {
            y: {
                beginAtZero: true,
                grid: { color: "rgba(16, 24, 40, 0.07)" },
                ticks: { color: "#667085" }
            },
            x: {
                grid: { display: false },
                ticks: { display: false }
            }
        },
        plugins: {
            legend: { display: false }
        },
        animation: { duration: 0 } // No animation for real-time responsiveness
    };
    
    cpuChart = new Chart(ctxCpu, {
        type: 'line',
        data: {
            labels: chartLabels,
            datasets: [{
                data: cpuDataHistory,
                borderColor: '#0f7a5a',
                borderWidth: 2,
                tension: 0.2,
                fill: false
            }]
        },
        options: chartOptions
    });
    
    ramChart = new Chart(ctxRam, {
        type: 'line',
        data: {
            labels: chartLabels,
            datasets: [{
                data: ramDataHistory,
                borderColor: '#4338ca',
                borderWidth: 2,
                tension: 0.2,
                fill: false
            }]
        },
        options: chartOptions
    });
}

async function pollBotMetrics(botId) {
    try {
        const res = await fetch(`/api/bots/${botId}/metrics`);
        if (res.ok) {
            const metrics = await res.json();
            
            // Push values
            cpuDataHistory.push(metrics.cpu);
            cpuDataHistory.shift();
            
            ramDataHistory.push(metrics.ram);
            ramDataHistory.shift();
            
            chartLabels.push(new Date().toLocaleTimeString().split(" ")[0]);
            chartLabels.shift();
            
            // Update charts
            if (cpuChart) {
                cpuChart.data.datasets[0].data = cpuDataHistory;
                cpuChart.update();
            }
            if (ramChart) {
                ramChart.data.datasets[0].data = ramDataHistory;
                ramChart.update();
            }
        }
    } catch (err) {
        console.error("Error polling bot metrics:", err);
    }
}

function stopMetricsPolling() {
    if (metricsPollInterval) {
        clearInterval(metricsPollInterval);
        metricsPollInterval = null;
    }
}

// --- Admin Controls Panel ---

async function fetchAdminData() {
    if (currentUser.role !== "admin") return;
    
    try {
        // 1. Fetch Users
        const resUsers = await fetch("/api/admin/users");
        if (resUsers.ok) {
            const users = await resUsers.json();
            renderAdminUsers(users);
            renderUserPanel(users);
            loadResetRequests();
            populateOwnerDropdown(users);
        }
        
        // 2. Fetch Settings
        const resSettings = await fetch("/api/admin/settings");
        if (resSettings.ok) {
            const settings = await resSettings.json();
            document.getElementById("admin-auto-approve-toggle").checked = settings.auto_approve;
            const ramMultiplier = document.getElementById("admin-ram-multiplier-input");
            if (ramMultiplier) ramMultiplier.value = settings.ram_display_multiplier ?? 1;
            const currencyInput = document.getElementById("admin-currency-input");
            if (currencyInput) currencyInput.value = settings.currency || "BDT";

            const autoBackup = document.getElementById("admin-auto-backup-toggle");
            if (autoBackup) autoBackup.checked = settings.auto_backup_enabled !== false;
            const hourInput = document.getElementById("admin-backup-hour");
            if (hourInput) hourInput.value = settings.auto_backup_hour ?? 3;
            const keepInput = document.getElementById("admin-backup-retention");
            if (keepInput) keepInput.value = settings.backup_retention ?? 7;
            const fullBackupToggle = document.getElementById("admin-full-backup-toggle");
            if (fullBackupToggle) fullBackupToggle.checked = !!settings.full_backup_enabled;
            const fullBackupHour = document.getElementById("admin-full-backup-hour");
            if (fullBackupHour) fullBackupHour.value = settings.full_backup_hour ?? 3;
            const fullBackupKeep = document.getElementById("admin-full-backup-keep");
            if (fullBackupKeep) fullBackupKeep.value = settings.full_backup_keep ?? 3;
            const fullBackupSecrets = document.getElementById("admin-full-backup-secrets");
            if (fullBackupSecrets) fullBackupSecrets.checked = !!settings.full_backup_include_secrets;
            renderFullBackupStatus(settings.full_backup_last || {}, settings.telegram_token_set && !!settings.telegram_chat_id);
            const chatInput = document.getElementById("admin-telegram-chat");
            if (chatInput) chatInput.value = settings.telegram_chat_id || "";
            const hint = document.getElementById("admin-token-hint");
            if (hint) hint.textContent = settings.telegram_token_set ? `(saved ${settings.telegram_token_hint})` : "(not set)";
            const maintenance = document.getElementById("admin-maintenance-toggle");
            if (maintenance) maintenance.checked = !!settings.maintenance_mode;
            const maintMsg = document.getElementById("admin-maintenance-message");
            if (maintMsg) maintMsg.value = settings.maintenance_message || "";

            const usdtEnabled = document.getElementById("admin-usdt-enabled");
            if (usdtEnabled) usdtEnabled.checked = !!settings.usdt_enabled;
            const payId = document.getElementById("admin-binance-pay-id");
            if (payId) payId.value = settings.binance_pay_id || "";
            const net = document.getElementById("admin-usdt-network");
            if (net) net.value = settings.usdt_network || "Binance Pay";
            const addr = document.getElementById("admin-usdt-address");
            if (addr) addr.value = settings.usdt_address || "";
            const bep = document.getElementById("admin-usdt-bep20-address");
            if (bep) bep.value = settings.usdt_bep20_address || "";
            const netType = document.getElementById("admin-usdt-network-type");
            if (netType) {
                netType.value = settings.usdt_network_type || "trc20";
                netType.onchange = () => {
                    const label = document.getElementById("admin-usdt-network");
                    if (label && (!label.value.trim() || label.value.startsWith("Binance Pay / USDT-"))) {
                        label.value = netType.value === "bep20" ? "Binance Pay / USDT-BEP20" : "Binance Pay / USDT-TRC20";
                    }
                };
            }
            const usdtAuto = document.getElementById("admin-usdt-auto");
            if (usdtAuto) {
                usdtAuto.checked = settings.usdt_auto_approve !== false;
                usdtAuto.onchange = updateUsdtAutoHint;
                updateUsdtAutoHint();
            }
            const keyHint = document.getElementById("admin-binance-key-hint");
            if (keyHint) keyHint.textContent = settings.binance_api_key_set ? "(saved)" : "(not set)";
            const secretHint = document.getElementById("admin-binance-secret-hint");
            if (secretHint) secretHint.textContent = settings.binance_api_secret_set ? "(saved)" : "(not set)";
        }

        loadAdminPackages();
        loadAdminUserBots();
        loadAdminPurchases();
        loadAdminTransactions();
    } catch (err) {
        console.error("Error fetching admin data:", err);
    }
}

function renderAdminUsers(users) {
    const tbody = document.getElementById("admin-users-table-body");
    if (!tbody) return;
    
    tbody.innerHTML = users.map(u => {
        let statusClass = "status-stopped"; // pending (grey)
        if (u.status === "approved") statusClass = "status-running"; // green
        if (u.status === "banned") statusClass = "status-error"; // red
        
        const isSelf = u.username === currentUser.username;
        const regDate = (u.registered_at && u.registered_at !== "unknown") ? new Date(u.registered_at).toLocaleString() : "Unknown";
        
        return `
            <tr>
                <td>
                    <a href="javascript:void(0)" onclick="openUserManageModal('${escapeHTML(u.username)}')" style="color: var(--primary-light); text-decoration: underline; font-weight: bold; display: inline-block; transition: color 0.2s;" onmouseover="this.style.color='var(--accent)'" onmouseout="this.style.color='var(--primary-light)'">
                        ${escapeHTML(u.username)}
                    </a> 
                    ${isSelf ? '<span style="font-size:0.65rem; color:var(--accent); font-family:\'Fira Code\', monospace;">[YOU]</span>' : ''}
                </td>
                <td><span class="badge-owner" style="font-size:0.65rem;">${u.role.toUpperCase()}</span></td>
                <td><span class="bot-status-badge ${statusClass}" style="font-size:0.65rem; padding: 0.15rem 0.4rem;">${u.status}</span></td>
                <td><span style="font-family: 'Fira Code', monospace; color: var(--accent);">${escapeHTML(u.ip_address)}</span></td>
                <td style="max-width: 200px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;" title="${escapeHTML(u.device_name)}">${escapeHTML(u.device_name)}</td>
                <td style="color: var(--text-muted);">${regDate}</td>
                <td class="quota-cell" onclick="openUserManageModal('${escapeHTML(u.username)}')" title="Manage quota">
                    <span class="quota-count">${u.bots_count} / ${u.role === 'admin' ? '&infin;' : u.bot_limit}</span>
                    <span class="quota-unit">bots</span>
                </td>
                <td>
                    ${u.role === 'admin' ? '<span style="color: var(--text-dark); font-size: 0.7rem;">Unlimited</span>' : (u.plan_id ? `
                        <span class="plan-pill ${u.plan_active ? 'plan-pill-active' : 'plan-pill-expired'}">
                            ${escapeHTML(u.plan_name || u.plan_id)}
                        </span>
                        <div style="font-size: 0.65rem; color: var(--text-muted); margin-top: 0.2rem;">
                            ${u.plan_active ? `${u.plan_days_left}d left` : 'expired'}
                        </div>
                    ` : '<span style="color: var(--text-dark); font-size: 0.7rem;">None</span>')}
                </td>
                <td>
                    ${!isSelf ? `
                        <div class="cell-actions">
                            ${u.status === 'pending' ? `
                                <button class="btn btn-accent tbl-act" onclick="adminApproveUser('${u.username}')">Approve</button>
                            ` : ''}
                            ${u.status === 'approved' ? `
                                <button class="btn btn-danger tbl-act tbl-act-soft" onclick="adminBanUser('${u.username}')">Ban</button>
                            ` : ''}
                            ${u.status === 'banned' ? `
                                <button class="btn btn-accent tbl-act" onclick="adminUnbanUser('${u.username}')">Unban</button>
                            ` : ''}
                            <button class="btn btn-danger tbl-act tbl-act-soft" onclick="adminDeleteUser('${u.username}')">Delete</button>
                        </div>
                    ` : '<span style="color: var(--text-dark);">No Actions</span>'}
                </td>
            </tr>
        `;
    }).join("");
}

async function loadResetRequests() {
    const tbody = document.getElementById("reset-requests-body");
    if (!tbody) return;

    try {
        const res = await fetch("/api/admin/password-resets");
        if (!res.ok) return;
        const payload = await res.json();
        const rows = payload.requests || [];
        const empty = document.getElementById("reset-requests-empty");

        const autoToggle = document.getElementById("reset-auto-approve");
        if (autoToggle) autoToggle.checked = !!payload.auto_approve;

        tbody.innerHTML = rows.map(row => `
            <tr>
                <td><strong>${escapeHTML(row.username)}</strong></td>
                <td><code style="font-family:'Fira Code', monospace; color: var(--accent);">${escapeHTML(row.code)}</code></td>
                <td style="color: var(--text-muted);">${row.requested_at ? new Date(row.requested_at).toLocaleString() : "—"}</td>
                <td style="font-family:'Fira Code', monospace; color: var(--accent);">${escapeHTML(row.ip_address || "—")}</td>
                <td>
                    <div class="cell-actions">
                        <button class="btn btn-accent tbl-act" onclick="approveResetRequest('${row.code}')">Approve</button>
                        <button class="btn btn-danger tbl-act tbl-act-soft" onclick="rejectResetRequest('${row.code}')">Reject</button>
                    </div>
                </td>
            </tr>
        `).join("");

        if (empty) empty.style.display = rows.length ? "none" : "block";
    } catch (err) {
        console.error("Could not load reset requests:", err);
    }
}

async function approveResetRequest(code) {
    if (!confirm(`Approve reset request ${code}? A new temporary password will be created.`)) return;
    try {
        const res = await fetch(`/api/admin/password-resets/${encodeURIComponent(code)}/approve`, { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            showToast(data.detail || "Could not approve the request.", "error");
            return;
        }
        document.getElementById("reset-pass-user").textContent = `New password for ${data.username}`;
        const value = document.getElementById("reset-pass-value");
        value.value = data.password;
        document.getElementById("reset-pass-modal").classList.add("open");
        value.focus();
        value.select();
        value.setSelectionRange(0, value.value.length);
        loadResetRequests();
        fetchAdminData();
    } catch (err) {
        console.error(err);
        showToast("Network error while approving the request.", "error");
    }
}

async function toggleResetAutoApprove(event) {
    const enabled = event.target.checked;
    try {
        const res = await fetch("/api/admin/password-resets/auto-approve", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled }),
        });
        if (!res.ok) {
            event.target.checked = !enabled;
            showToast("Could not change the auto approve setting.", "error");
            return;
        }
        showToast(
            enabled
                ? "Auto approve ON: resets are ready without you."
                : "Auto approve OFF: every reset waits for you.",
            "success"
        );
    } catch (err) {
        console.error(err);
        event.target.checked = !enabled;
        showToast("Network error while saving the setting.", "error");
    }
}

async function rejectResetRequest(code) {
    if (!confirm(`Reject reset request ${code}?`)) return;
    try {
        const res = await fetch(`/api/admin/password-resets/${encodeURIComponent(code)}/reject`, { method: "POST" });
        if (!res.ok) {
            showToast("Could not reject the request.", "error");
            return;
        }
        showToast("Request rejected.", "success");
        loadResetRequests();
    } catch (err) {
        console.error(err);
        showToast("Network error while rejecting the request.", "error");
    }
}

function renderUserPanel(users) {
    const tbody = document.getElementById("user-panel-table-body");
    if (!tbody) return;

    tbody.innerHTML = users.map(u => {
        let statusClass = "status-stopped";
        if (u.status === "approved") statusClass = "status-running";
        if (u.status === "banned") statusClass = "status-error";

        const isSelf = u.username === currentUser.username;
        const regDate = (u.registered_at && u.registered_at !== "unknown")
            ? new Date(u.registered_at).toLocaleString()
            : "Unknown";
        const plan = u.role === "admin"
            ? '<span style="color: var(--text-dark); font-size: 0.7rem;">Unlimited</span>'
            : (u.plan_id
                ? `<span class="plan-pill ${u.plan_active ? "plan-pill-active" : "plan-pill-expired"}">${escapeHTML(u.plan_name || u.plan_id)}</span>`
                : '<span style="color: var(--text-dark); font-size: 0.7rem;">None</span>');

        return `
            <tr>
                <td>
                    <strong>${escapeHTML(u.username)}</strong>
                    ${isSelf ? '<span style="font-size:0.65rem; color:var(--accent); font-family:\'Fira Code\', monospace; margin-left:0.3rem;">[YOU]</span>' : ''}
                </td>
                <td><span class="badge-owner" style="font-size:0.65rem;">${u.role.toUpperCase()}</span></td>
                <td><span class="bot-status-badge ${statusClass}" style="font-size:0.65rem; padding:0.15rem 0.4rem;">${u.status}</span></td>
                <td>${plan}</td>
                <td><span class="quota-count" style="white-space: nowrap;">${u.bots_count} / ${u.role === "admin" ? "&infin;" : u.bot_limit}</span></td>
                <td class="up-pass" data-user="${escapeHTML(u.username)}">
                    <div class="pass-reveal">
                        <code class="up-pass-value">&bull;&bull;&bull;&bull;&bull;&bull;&bull;&bull;</code>
                        <button type="button" class="btn btn-secondary btn-mini" onclick="toggleUserPassword(this)">Show</button>
                    </div>
                </td>
                <td><span style="font-family:'Fira Code', monospace; color: var(--accent);">${escapeHTML(u.ip_address)}</span></td>
                <td style="color: var(--text-muted);">${regDate}</td>
                <td>
                    <div class="cell-actions">
                        ${u.status === "pending" ? `<button class="btn btn-accent tbl-act" onclick="adminApproveUser('${u.username}')">Approve</button>` : ""}
                        ${u.status === "approved" && !isSelf ? `<button class="btn btn-danger tbl-act tbl-act-soft" onclick="adminBanUser('${u.username}')">Ban</button>` : ""}
                        ${u.status === "banned" ? `<button class="btn btn-accent tbl-act" onclick="adminUnbanUser('${u.username}')">Unban</button>` : ""}
                        <button class="btn btn-secondary tbl-act" onclick="adminResetPassword('${u.username}')">Reset</button>
                        ${!isSelf ? `<button class="btn btn-danger tbl-act tbl-act-soft" onclick="adminDeleteUser('${u.username}')">Delete</button>` : ""}
                    </div>
                </td>
            </tr>
        `;
    }).join("");
}

async function revealPassword(code, button, endpoint, emptyHint) {
    if (button.dataset.revealed === "1") {
        code.textContent = "\u2022\u2022\u2022\u2022\u2022\u2022\u2022\u2022";
        button.dataset.revealed = "0";
        button.textContent = "Show";
        return;
    }

    if (code.dataset.loaded !== "1") {
        try {
            const res = await fetch(endpoint);
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                showToast(data.detail || "Could not read the password.", "error");
                return;
            }
            if (!data.available) {
                code.textContent = "not stored";
                showToast(emptyHint, "error");
                return;
            }
            code.dataset.value = data.password;
            code.dataset.loaded = "1";
        } catch (err) {
            console.error(err);
            showToast("Network error while reading the password.", "error");
            return;
        }
    }

    code.textContent = code.dataset.value;
    button.dataset.revealed = "1";
    button.textContent = "Hide";
}

function toggleUserPassword(button) {
    const cell = button.closest(".up-pass");
    if (!cell) return;
    revealPassword(
        cell.querySelector(".up-pass-value"),
        button,
        `/api/admin/users/${encodeURIComponent(cell.dataset.user)}/password`,
        "No stored password yet. This account must sign in once, or you can reset it."
    );
}

function toggleOwnPassword(button) {
    const code = document.getElementById("account-password");
    if (!code) return;
    revealPassword(
        code,
        button,
        "/api/account/password",
        "No stored password yet. Sign in again or set a new one below."
    );
}

async function adminResetPassword(username) {
    if (!confirm(`Generate a new password for '${username}'? Their old password stops working immediately.`)) return;
    try {
        const res = await fetch(`/api/admin/users/${encodeURIComponent(username)}/reset-password`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({}),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Could not reset the password"}`);
            return;
        }
        document.getElementById("reset-pass-user").textContent = `New password for ${data.username}`;
        const value = document.getElementById("reset-pass-value");
        value.value = data.password;
        document.getElementById("reset-pass-modal").classList.add("open");
        value.focus();
        value.select();
        value.setSelectionRange(0, value.value.length);
        fetchAdminData();
    } catch (err) {
        console.error(err);
        alert("Network error while resetting the password.");
    }
}

function closeResetPassModal() {
    document.getElementById("reset-pass-modal").classList.remove("open");
    document.getElementById("reset-pass-value").value = "";
}

async function copyResetPass() {
    const field = document.getElementById("reset-pass-value");
    const text = (field?.value || "").trim();
    if (!text) return false;

    field.focus();
    field.select();
    field.setSelectionRange(0, text.length);

    // execCommand reports success even when the document is unfocused (an
    // embedded preview), so read the clipboard back before trusting it.
    let copied = false;
    try {
        copied = document.execCommand("copy");
    } catch (err) {
        copied = false;
    }

    if (copied) {
        const readBack = await readClipboard();
        if (readBack !== null && readBack !== text) copied = false;
    }

    if (!copied && navigator.clipboard) {
        try {
            await navigator.clipboard.writeText(text);
            copied = true;
        } catch (err) {
            copied = false;
        }
    }

    if (copied) {
        showToast("Password copied.", "success");
        return true;
    }

    field.select();
    field.setSelectionRange(0, text.length);
    window.prompt("Copy the password (Ctrl+C, or long press on a phone):", text);
    return false;
}

async function adminApproveUser(username) {
    if (!confirm(`Approve user '${username}' access to host bots?`)) return;
    try {
        const res = await fetch(`/api/admin/users/${username}/approve`, { method: "POST" });
        if (res.ok) {
            fetchAdminData();
        } else {
            alert("Failed to approve user.");
        }
    } catch (err) {
        console.error(err);
    }
}

async function adminBanUser(username) {
    if (!confirm(`Are you sure you want to BAN user '${username}'? They will be locked out immediately.`)) return;
    try {
        const res = await fetch(`/api/admin/users/${username}/ban`, { method: "POST" });
        if (res.ok) {
            fetchAdminData();
        } else {
            alert("Failed to ban user.");
        }
    } catch (err) {
        console.error(err);
    }
}

async function adminUnbanUser(username) {
    if (!confirm(`Restore access for banned user '${username}'?`)) return;
    try {
        const res = await fetch(`/api/admin/users/${username}/unban`, { method: "POST" });
        if (res.ok) {
            fetchAdminData();
        } else {
            alert("Failed to unban user.");
        }
    } catch (err) {
        console.error(err);
    }
}

async function adminDeleteUser(username) {
    if (!confirm(`CRITICAL WARNING: Are you sure you want to DELETE user '${username}'? This will delete all of their hosted bot files permanently.`)) return;
    try {
        const res = await fetch(`/api/admin/users/${username}`, { method: "DELETE" });
        if (res.ok) {
            fetchAdminData();
        } else {
            alert("Failed to delete user.");
        }
    } catch (err) {
        console.error(err);
    }
}

async function saveAdminSettings() {
    const autoApprove = document.getElementById("admin-auto-approve-toggle").checked;
    const currencyInput = document.getElementById("admin-currency-input");
    const ramMultiplierInput = document.getElementById("admin-ram-multiplier-input");
    const btn = document.getElementById("btn-save-settings");
    btn.disabled = true;
    
    try {
        const res = await fetch("/api/admin/settings", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                auto_approve: autoApprove,
                currency: currencyInput ? currencyInput.value.trim() : undefined,
                ram_display_multiplier: ramMultiplierInput && ramMultiplierInput.value !== ""
                    ? parseFloat(ramMultiplierInput.value)
                    : undefined
            })
        });
        
        if (res.ok) {
            alert("Settings updated successfully!");
        } else {
            alert("Failed to save settings.");
        }
    } catch (err) {
        console.error(err);
    } finally {
        btn.disabled = false;
    }
}

function renderAccountTab() {
    const set = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.textContent = value;
    };
    set("account-username", currentUser.username || "—");
    set("account-role", (currentUser.role || "user").toUpperCase());
    const plan = currentUser.plan || {};
    const planLabel = plan.plan_name
        ? `${plan.plan_name}${plan.days_left ? ` · ${plan.days_left}d left` : ""}`
        : "None";
    set("account-plan", planLabel);
}

async function handleAccountPassword(e) {
    e.preventDefault();
    const current = document.getElementById("account-current-password").value;
    const next = document.getElementById("account-new-password").value;
    const confirmValue = document.getElementById("account-confirm-password").value;
    const status = document.getElementById("account-password-status");

    if (next !== confirmValue) {
        status.style.color = "var(--danger)";
        status.textContent = "The two new passwords do not match.";
        return;
    }

    status.style.color = "var(--text-muted)";
    status.textContent = "Updating…";
    try {
        const res = await fetch("/api/account/change-password", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ current_password: current, new_password: next }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            status.style.color = "var(--danger)";
            status.textContent = data.detail || "Could not update the password.";
            return;
        }
        status.style.color = "var(--success)";
        status.textContent = "Password updated.";
        e.target.reset();
    } catch (err) {
        console.error(err);
        status.style.color = "var(--danger)";
        status.textContent = "Network error while updating the password.";
    }
}

// Utility functions
function escapeHTML(str) {
    if (!str) return "";
    return str
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}

// --- 3D Scroll Reveal IntersectionObserver ---
function applyScrollReveal() {
    const observer = new IntersectionObserver((entries) => {
        entries.forEach(entry => {
            if (entry.isIntersecting) {
                entry.target.classList.add("revealed");
                observer.unobserve(entry.target);
            }
        });
    }, { threshold: 0.05 });

    document.querySelectorAll(".scroll-reveal").forEach(el => observer.observe(el));
}

// --- Quota / Bot Limit Badges ---
function updateBotLimitBadge() {
    const botCount = bots.length;
    const plan = currentUser.plan || {};
    const isInfinite = currentUser.role === "admin";
    const limit = isInfinite ? 999 : (plan.is_active ? (plan.bot_limit || 0) : 0);
    
    const limitText = isInfinite ? "Infinite" : limit;
    
    const badge = document.getElementById("bot-limit-badge");
    if (badge) {
        badge.textContent = `Bots: ${botCount} / ${limitText}`;
    }
    
    const modalBadge = document.getElementById("modal-bot-limit-badge");
    if (modalBadge) {
        modalBadge.textContent = isInfinite 
            ? `Quota: ${botCount} / Infinite bots used`
            : `Quota: ${botCount} / ${limit} bots used`;
    }
}

// --- Dynamic Owner Dropdown Populator ---
function populateOwnerDropdown(users) {
    const selectEl = document.getElementById("bot_owner");
    if (!selectEl) return;
    
    const approved = users.filter(u => u.status === "approved");
    selectEl.innerHTML = approved.map(u => `
        <option value="${escapeHTML(u.username)}" ${u.username === currentUser.username ? 'selected' : ''}>
            ${escapeHTML(u.username)} (${u.role.toUpperCase()})
        </option>
    `).join("");
}

// --- Manual Logs Refresh Handler ---
async function refreshConsoleLogs() {
    if (!selectedBotId) return;
    const terminal = document.getElementById("terminal-console");
    if (!terminal) return;
    
    const refreshBtn = document.querySelector(".btn-refresh-logs");
    if (refreshBtn) {
        refreshBtn.disabled = true;
        refreshBtn.innerHTML = `
            <svg class="spin" xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/></svg>
            Refreshing...
        `;
    }
    
    try {
        const res = await fetch(`/api/bots/${selectedBotId}/logs`);
        if (res.ok) {
            const logs = await res.text();
            terminal.textContent = logs || "Console output empty.";
            terminal.scrollTop = terminal.scrollHeight;
        } else {
            console.error("Failed to refresh logs");
        }
    } catch (err) {
        console.error("Error refreshing logs:", err);
    } finally {
        if (refreshBtn) {
            refreshBtn.disabled = false;
            refreshBtn.innerHTML = `
                <svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21.5 2v6h-6M21.34 15.57a10 10 0 1 1-.57-8.38l5.67-5.67"/></svg>
                Refresh
            `;
        }
    }
}

// --- User Management Modal Logic ---
let selectedManageUser = "";
let selectedManageUserPlan = "none";

async function openUserManageModal(username) {
    selectedManageUser = username;
    document.getElementById("manage-user-title").textContent = `Manage Operator: ${username}`;
    
    const limitInput = document.getElementById("manage-user-limit-input");
    
    try {
        const resUsers = await fetch("/api/admin/users");
        if (resUsers.ok) {
            const users = await resUsers.json();
            const u = users.find(x => x.username === username);
            if (u && limitInput) {
                limitInput.value = u.plan_bot_limit ?? u.bot_limit;
                document.getElementById("manage-user-plan-daysleft").placeholder = u.plan_days_left != null ? `${u.plan_days_left} left` : "keep current";
                document.getElementById("manage-user-ram-input").placeholder = u.plan_ram_mb != null ? `${u.plan_ram_mb} MB` : "keep current";
                document.getElementById("manage-user-disk-input").placeholder = u.plan_disk_mb != null ? `${u.plan_disk_mb} MB` : "keep current";
                document.getElementById("manage-user-cpu-input").placeholder = u.plan_cpu_cores != null ? `${u.plan_cpu_cores} cores` : "keep current";
            }
            renderUserPlanEditor(u);
        }
    } catch (err) {
        console.error("Error fetching user for modal:", err);
    }
    
    await fetchAndRenderUserBots(username);
    
    document.getElementById("user-manage-modal").classList.add("open");
}

function closeUserManageModal() {
    document.getElementById("user-manage-modal").classList.remove("open");
}

function quotaFieldValue(id) {
    const el = document.getElementById(id);
    if (!el || el.value.trim() === "") return null;
    const num = Number(el.value);
    return Number.isFinite(num) ? num : null;
}

async function saveUserPackageAndQuota() {
    if (!selectedManageUser) return;

    const select = document.getElementById("manage-user-plan-select");
    const packageId = select && !select.disabled ? select.value : "none";
    const planChanged = packageId !== "none" && packageId !== selectedManageUserPlan;

    const payload = {};
    if (planChanged) {
        payload.package_id = packageId;
        payload.mode = "reset";
    }

    const daysLeft = quotaFieldValue("manage-user-plan-daysleft");
    if (daysLeft !== null) payload.days_left = Math.trunc(daysLeft);
    const botLimit = quotaFieldValue("manage-user-limit-input");
    if (botLimit !== null) payload.bot_limit = Math.trunc(botLimit);
    const ram = quotaFieldValue("manage-user-ram-input");
    if (ram !== null) payload.ram_mb = Math.trunc(ram);
    const disk = quotaFieldValue("manage-user-disk-input");
    if (disk !== null) payload.disk_mb = Math.trunc(disk);
    const cpu = quotaFieldValue("manage-user-cpu-input");
    if (cpu !== null) payload.cpu_cores = cpu;

    if (!Object.keys(payload).length) {
        alert("Change at least one value first.");
        return;
    }

    try {
        const res = await fetch(`/api/admin/users/${selectedManageUser}/plan`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Failed to update the package."}`);
            return;
        }
        ["manage-user-plan-daysleft", "manage-user-ram-input", "manage-user-disk-input", "manage-user-cpu-input"]
            .forEach(id => {
                const el = document.getElementById(id);
                if (el) el.value = "";
            });
        await fetchAdminData();
        await openUserManageModal(selectedManageUser);
    } catch (err) {
        console.error("Error saving package/quota:", err);
        alert("Network error while saving.");
    }
}

async function resetUserPlanOverrides() {
    if (!selectedManageUser) return;
    if (!confirm("Put this user back on the package defaults for bots, RAM, disk and CPU?")) return;
    try {
        const res = await fetch(`/api/admin/users/${selectedManageUser}/plan`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ clear_overrides: true })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Failed to reset the limits."}`);
            return;
        }
        await fetchAdminData();
        await openUserManageModal(selectedManageUser);
    } catch (err) {
        console.error(err);
        alert("Network error while resetting the limits.");
    }
}

async function fetchAndRenderUserBots(username) {
    const listContainer = document.getElementById("manage-user-bots-list");
    if (!listContainer) return;
    
    listContainer.innerHTML = `<div style="color: var(--text-muted); font-size: 0.8125rem;">Loading bot instances...</div>`;
    
    try {
        const res = await fetch(`/api/admin/users/${username}/bots`);
        if (res.ok) {
            const userBots = await res.json();
            if (userBots.length === 0) {
                listContainer.innerHTML = `<div style="color: var(--text-muted); font-size: 0.8125rem;">No bots hosted by this user.</div>`;
                return;
            }
            
            listContainer.innerHTML = userBots.map(bot => {
                const statusClass = bot.status === "running" ? "status-running" : "status-stopped";
                return `
                    <div class="manage-bot-item">
                        <div>
                            <strong style="color: var(--text-main); font-size: 0.875rem;">${escapeHTML(bot.name)}</strong>
                            <span class="bot-status-badge ${statusClass}" style="font-size: 0.65rem; margin-left: 0.5rem; padding: 0.1rem 0.3rem;">${bot.status}</span>
                            <div style="font-size: 0.75rem; color: var(--text-muted); margin-top: 0.25rem;">
                                ID: ${escapeHTML(bot.id)} &bull; Startup file: ${escapeHTML(bot.entrypoint || "Not selected")}
                            </div>
                        </div>
                        <div style="display: flex; gap: 0.5rem; align-items: center;">
                            ${bot.status === 'running' ? `
                                <button class="btn btn-danger tbl-act tbl-act-soft" onclick="controlUserBot('${bot.id}', 'stop')">Stop</button>
                            ` : `
                                <button class="btn btn-accent tbl-act" onclick="controlUserBot('${bot.id}', 'start')" ${bot.status === "installing" || !bot.entrypoint ? "disabled" : ""}>Start</button>
                            `}
                            <button class="btn btn-secondary tbl-act tbl-act-neutral" onclick="controlUserBot('${bot.id}', 'restart')" ${bot.status === "installing" || !bot.entrypoint ? "disabled" : ""}>Restart</button>
                            <button class="btn btn-primary tbl-act" onclick="manageUserBotWorkspace('${bot.id}')">Manage</button>
                        </div>
                    </div>
                `;
            }).join("");
        } else {
            listContainer.innerHTML = `<div style="color: var(--danger); font-size: 0.8125rem;">Failed to retrieve user bots.</div>`;
        }
    } catch (err) {
        console.error("Error fetching user bots:", err);
        listContainer.innerHTML = `<div style="color: var(--danger); font-size: 0.8125rem;">Network error.</div>`;
    }
}

async function controlUserBot(botId, action) {
    try {
        const res = await fetch(`/api/bots/${botId}/${action}`, { method: "POST" });
        if (res.ok) {
            const data = await res.json().catch(() => ({}));
            if (data.status === "installing") {
                showToast("Installing requirements.txt — the bot starts automatically when it finishes.");
            }
            if (selectedManageUser) {
                await fetchAndRenderUserBots(selectedManageUser);
            }
            fetchBots(false);
        } else {
            const err = await res.json();
            alert(`Error: ${err.detail || "Failed to control bot."}`);
        }
    } catch (err) {
        console.error("Error controlling user bot:", err);
    }
}

function manageUserBotWorkspace(botId) {
    closeUserManageModal();
    viewBotWorkspace(botId);
}

// ===================== Hosting packages, payments & backups =====================

let packagesCache = [];
let rawPackagesCache = {};
let editingPackageId = null;
let planState = {};
let pendingRequests = [];
let openOrders = [];
let adminFleetCache = {};
let expandedFleetUsers = new Set();
let lastFleetFetch = 0;
let adminPurchasesCache = [];
let adminBotsInterval = null;

function planCurrency() {
    return currentUser.currency || "BDT";
}

function planMoney(amount, currency) {
    const num = Number(amount || 0);
    const cur = currency || planCurrency();
    return `${cur} ${Number.isInteger(num) ? num : num.toFixed(2)}`;
}

function planDate(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    return isNaN(d.getTime()) ? "—" : d.toLocaleString();
}

function updatePlanUI() {
    const plan = currentUser.plan || {};
    const isAdmin = currentUser.role === "admin";
    const badge = document.getElementById("header-plan-badge");
    const banner = document.getElementById("plan-banner");

    if (badge) {
        badge.style.display = "inline-flex";
        if (isAdmin) {
            badge.textContent = "ADMIN • UNLIMITED";
            badge.className = "plan-badge plan-badge-admin";
        } else if (plan.is_active) {
            badge.textContent = `${(plan.plan_name || "PACKAGE").toUpperCase()} • ${plan.days_left}D LEFT`;
            badge.className = "plan-badge plan-badge-active";
        } else if (plan.expired) {
            badge.textContent = "PACKAGE EXPIRED";
            badge.className = "plan-badge plan-badge-expired";
        } else {
            badge.textContent = "NO PACKAGE";
            badge.className = "plan-badge plan-badge-none";
        }
    }

    if (banner) {
        if (!isAdmin && !plan.is_active) {
            const title = document.getElementById("plan-banner-title");
            const message = document.getElementById("plan-banner-message");
            if (plan.expired) {
                if (title) title.textContent = "Your hosting package has expired.";
                if (message) message.textContent = "Running bots are stopped automatically. Renew now to bring them back online.";
            } else if (pendingRequests.length) {
                if (title) title.textContent = "Payment request pending admin approval.";
                if (message) message.textContent = "Your package activates as soon as an admin approves the payment.";
            } else {
                if (title) title.textContent = "No hosting package active.";
                if (message) message.textContent = "Purchase a package to create and run bot workspaces.";
            }
            banner.style.display = "flex";
        } else {
            banner.style.display = "none";
        }
    }
}

async function loadPackages() {
    try {
        const res = await fetch("/api/packages");
        if (!res.ok) return;
        const data = await res.json();
        packagesCache = data.packages || [];
        planState = data.plan || {};
        pendingRequests = data.pending || [];
        openOrders = data.open_orders || [];
        currentUser.plan = planState;
        currentUser.currency = data.currency || currentUser.currency;

        const label = document.getElementById("packages-currency-label");
        if (label) label.textContent = `Currency: ${data.currency}`;

        await loadUsdtConfig();
        renderPendingRequest();
        renderCurrentPlan();
        renderPackagesGrid(data.currency);
        updatePlanUI();
        updateBotLimitBadge();
        loadMyTransactions();
    } catch (err) {
        console.error("Error loading packages:", err);
    }
}

function openOrderFor(packageId) {
    return openOrders.find(t => t.package_id === packageId) || null;
}

function renderOpenOrder(pkg, order) {
    const awaiting = order.status === "awaiting_payment";
    const amount = order.currency === "USDT"
        ? `USDT ${order.amount}`
        : planMoney(order.amount, order.currency);
    const rows = [
        `<div class="package-order-row"><span>Package</span><strong>${escapeHTML(order.package_name || pkg.name)}</strong></div>`,
        `<div class="package-order-row"><span>Type</span><strong>${order.type === "renewal" ? "Renewal" : "New package"}</strong></div>`,
        `<div class="package-order-row"><span>Amount</span><strong>${amount}</strong></div>`,
        awaiting ? `<div class="package-order-row"><span>Reference</span><strong>${escapeHTML(order.reference || "—")}</strong></div>` : "",
        `<div class="package-order-row"><span>Created</span><strong>${planDate(order.created_at)}</strong></div>`,
        awaiting ? `<div class="package-order-row"><span>Expires</span><strong>${planDate(order.expires_at)}</strong></div>` : "",
    ].join("");

    if (!awaiting) {
        return `<div class="package-order">
            <div class="package-order-head">Waiting for admin approval</div>
            ${rows}
            <button class="btn btn-secondary" disabled style="opacity: 0.6; cursor: not-allowed;">Awaiting Admin Approval</button>
        </div>`;
    }
    return `<div class="package-order is-open">
        <div class="package-order-head">Payment in progress</div>
        ${rows}
        <div class="package-action-row">
            <button class="btn btn-accent" onclick="openUsdtPayment('${pkg.id}', '${order.type}')">Payment details</button>
            <button class="btn btn-secondary" onclick="cancelOpenOrder('${order.id}')">Cancel order</button>
        </div>
    </div>`;
}

async function cancelOpenOrder(orderId) {
    if (!confirm("Cancel this payment order? You can start a new one right away.")) return;
    try {
        const res = await fetch(`/api/payments/usdt/orders/${orderId}/cancel`, { method: "POST" });
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            alert(data.detail || "Could not cancel the order.");
            return;
        }
    } catch (err) {
        console.error(err);
        alert("Network error while cancelling the order.");
        return;
    }
    await loadPackages();
}

function renderPendingRequest() {
    const el = document.getElementById("pending-request-banner");
    const dot = document.getElementById("nav-packages-dot");
    const awaiting = openOrders.filter(t => t.status === "awaiting_payment");
    const total = pendingRequests.length + awaiting.length;

    if (dot) dot.style.display = total ? "inline-block" : "none";
    if (!el) return;

    if (!total) {
        el.style.display = "none";
        el.innerHTML = "";
        return;
    }

    const awaitingRows = awaiting.map(t => `
            <span>${escapeHTML(t.package_name || t.package_id)} &bull; USDT ${t.amount} &bull;
                ${t.type === "renewal" ? "Renewal" : "New package"} &bull; order ${escapeHTML(t.reference || "—")}
                &bull; expires ${planDate(t.expires_at)}</span>`).join("");
    const pendingRows = pendingRequests.map(t => `
            <span>${escapeHTML(t.package_name || t.package_id)} &bull; ${planMoney(t.amount, t.currency)} &bull;
                ${t.type === "renewal" ? "Renewal" : "New package"} &bull; requested ${planDate(t.created_at)}</span>`).join("");

    const title = awaiting.length && !pendingRequests.length
        ? (awaiting.length > 1 ? `${awaiting.length} orders waiting for payment` : "Order waiting for payment")
        : (total > 1 ? `${total} payments in progress` : "Payment request pending admin approval");
    const hint = awaiting.length && !pendingRequests.length
        ? "Open the package card for the wallet address, or cancel the order to start again."
        : "Your packages stay unchanged until an admin approves a payment.";
    const badge = awaiting.length && !pendingRequests.length ? "AWAITING PAYMENT" : "AWAITING APPROVAL";

    el.style.display = "flex";
    el.innerHTML = `
        <div class="pending-banner-text">
            <strong>${title}</strong>
            ${awaitingRows}
            ${pendingRows}
            <span>${hint}</span>
        </div>
        <span class="pending-badge">${badge}</span>`;
}

function renderCurrentPlan() {
    const el = document.getElementById("current-plan-card");
    if (!el) return;
    const plan = currentUser.plan || {};

    if (currentUser.role === "admin") {
        el.className = "current-plan-card plan-card-admin";
        el.innerHTML = `
            <div class="cp-head">
                <div>
                    <span class="cp-label">CURRENT PACKAGE</span>
                    <h3>Administrator Access</h3>
                </div>
                <span class="plan-pill plan-pill-active">UNLIMITED</span>
            </div>
            <p class="cp-meta">Admin accounts bypass package limits and expiry checks.</p>`;
        return;
    }

    const owned = plan.packages || [];
    if (!owned.length) {
        el.className = "current-plan-card";
        el.innerHTML = `
            <div class="cp-head">
                <div>
                    <span class="cp-label">CURRENT PACKAGES</span>
                    <h3>No active package</h3>
                </div>
                <span class="plan-pill plan-pill-none">INACTIVE</span>
            </div>
            <p class="cp-meta">Choose a package below to start hosting bots.</p>`;
        return;
    }

    const start = plan.started_at ? new Date(plan.started_at).getTime() : null;
    const end = plan.expires_at ? new Date(plan.expires_at).getTime() : null;
    let usedPct = 0;
    if (start && end && end > start) {
        usedPct = Math.min(100, Math.max(0, ((Date.now() - start) / (end - start)) * 100));
    }
    const remainingPct = plan.is_active ? Math.max(0, 100 - usedPct) : 0;
    const nameCounts = owned.reduce((acc, sub) => {
        acc[sub.name] = (acc[sub.name] || 0) + 1;
        return acc;
    }, {});
    const seen = {};
    const rows = owned.map(sub => {
        seen[sub.name] = (seen[sub.name] || 0) + 1;
        const slot = nameCounts[sub.name] > 1 ? ` <span class="cp-sub-slot">slot ${seen[sub.name]}</span>` : "";
        return `
        <li class="cp-sub">
            <div>
                <strong>${escapeHTML(sub.name)}${slot}</strong>
                <span class="cp-sub-meta">${sub.days_left} day${sub.days_left === 1 ? "" : "s"} left &bull; expires ${planDate(sub.expires_at)}</span>
            </div>
            <div class="cp-sub-limits">${sub.bot_limit} bot${sub.bot_limit === 1 ? "" : "s"} &middot; ${sub.cpu_cores} vCPU &middot; ${fmtMegabytes(sub.ram_mb)} RAM &middot; ${fmtMegabytes(sub.disk_mb)} disk</div>
            ${openOrderFor(sub.package_id)
                ? ""
                : `<button class="btn btn-secondary btn-mini" onclick="renewPackage('${sub.package_id}')">Renew</button>`}
        </li>`;
    }).join("");

    el.className = `current-plan-card ${plan.is_active ? "plan-card-active" : "plan-card-expired"}`;
    el.innerHTML = `
        <div class="cp-head">
            <div>
                <span class="cp-label">CURRENT PACKAGES${owned.length > 1 ? ` (${owned.length})` : ""}</span>
                <h3>${escapeHTML(plan.plan_name || "Package")}</h3>
            </div>
            <span class="plan-pill ${plan.is_active ? "plan-pill-active" : "plan-pill-expired"}">
                ${plan.is_active ? "ACTIVE" : "EXPIRED"}
            </span>
        </div>
        <div class="cp-grid">
            <div><span>Valid Until</span><strong>${planDate(plan.expires_at)}</strong></div>
            <div><span>Days Left</span><strong>${plan.is_active ? plan.days_left : 0}</strong></div>
            <div><span>Bot Slots</span><strong>${plan.bot_count} / ${plan.bot_limit || 0}</strong></div>
            <div><span>Total Resources</span><strong>${plan.cpu_cores || 0} vCPU &middot; ${fmtMegabytes(plan.ram_mb || 0)} &middot; ${fmtMegabytes(plan.disk_mb || 0)}</strong></div>
        </div>
        <div class="cp-progress"><div class="cp-progress-bar" style="width:${remainingPct}%"></div></div>
        <ul class="cp-subs">${rows}</ul>
        ${pendingRequests.length
            ? `<div class="cp-actions"><button class="btn btn-secondary" disabled style="opacity: 0.6; cursor: not-allowed;">${pendingRequests.length > 1 ? `${pendingRequests.length} Payments` : "Payment"} Awaiting Approval</button></div>`
            : ""}`;
}

async function ensureRawPackages() {
    try {
        const res = await fetch("/api/admin/packages");
        if (!res.ok) return;
        const items = await res.json();
        rawPackagesCache = Object.fromEntries(items.map(p => [p.id, p]));
    } catch (err) {
        console.error("Error loading raw packages:", err);
    }
}

function renderPackagesGrid(currency) {
    const grid = document.getElementById("packages-grid");
    if (!grid) return;
    const plan = currentUser.plan || {};
    const isAdmin = currentUser.role === "admin";

    if (!packagesCache.length && !isAdmin) {
        grid.innerHTML = `<p style="color: var(--text-muted);">No packages are available right now.</p>`;
        return;
    }

    const ownedIds = plan.plan_ids || (plan.plan_id ? [plan.plan_id] : []);
    const cards = packagesCache.map(pkg => {
        const owned = ownedIds.includes(pkg.id);
        const editing = isAdmin && editingPackageId === pkg.id;
        const features = (pkg.features && pkg.features.length) ? pkg.features : packageAutoFeatures(pkg);
        return `
        <div class="package-card ${owned ? "current" : ""} ${editing ? "package-card-editing" : ""}" data-package-card="${escapeHTML(pkg.id)}">
            ${owned ? '<span class="package-ribbon">OWNED</span>' : ""}
            ${editing ? renderPackageEditor(rawPackagesCache[pkg.id] || pkg) : `
            <div class="package-head">
                <h3>${escapeHTML(pkg.name)}</h3>
                <div class="package-price">${planMoney(pkg.price, currency)}<span>/ ${pkg.duration_days}d</span></div>
            </div>
            <ul class="package-features">
                ${features.map(f => `<li>${escapeHTML(f)}</li>`).join("")}
            </ul>
            <div class="package-actions">
                ${renderPackageAction(pkg, owned, plan)}
            </div>`}
        </div>`;
    }).join("");

    const noDeposit = !isAdmin && !usdtConfig.enabled
        ? `<p class="package-payment-hint">No online deposit is set up yet. Pick a package and the admin will contact you to arrange payment before it activates.</p>`
        : "";
    grid.innerHTML = noDeposit + cards + (isAdmin ? renderNewPackageCard() : "");
}

function formatSize(mb) {
    const n = Number(mb) || 0;
    return n >= 1024 && n % 1024 === 0 ? `${n / 1024} GB` : `${n} MB`;
}

function packageAutoFeatures(v) {
    const bots = Number(v.bot_limit ?? v.bots ?? 1) || 1;
    const cpu = Number(v.cpu_cores ?? v.cpu ?? 0);
    const ram = Number(v.ram_mb ?? v.ram ?? 0);
    const disk = Number(v.disk_mb ?? v.disk ?? 0);
    const days = Number(v.duration_days ?? v.days ?? 0);
    return [
        `${bots} bot workspace${bots === 1 ? "" : "s"}`,
        `${cpu} vCPU`,
        `${formatSize(ram)} RAM`,
        `${formatSize(disk)} disk`,
        `${days} days validity`
    ];
}

function readPackageNumbers(form) {
    return {
        bots: parseInt(form.elements.bots.value, 10) || 1,
        cpu: parseFloat(form.elements.cpu.value) || 0,
        ram: parseInt(form.elements.ram.value, 10) || 0,
        disk: parseInt(form.elements.disk.value, 10) || 0,
        days: parseInt(form.elements.days.value, 10) || 1
    };
}

const FEATURE_LINES = [
    { re: /^\d+\s+bot\s+workspaces?$/i, make: v => `${v.bots} bot workspace${v.bots === 1 ? "" : "s"}` },
    { re: /^\d+(?:\.\d+)?\s*vcpu$/i, make: v => `${v.cpu} vCPU` },
    { re: /^\d+\s*(?:mb|gb)\s*ram$/i, make: v => `${formatSize(v.ram)} RAM` },
    { re: /^\d+\s*(?:mb|gb)\s*disk$/i, make: v => `${formatSize(v.disk)} disk` },
    { re: /^\d+\s*days?\s+validity$/i, make: v => `${v.days} days validity` }
];

const isAutoFeatureLine = line => FEATURE_LINES.some(rule => rule.re.test(line));

// Rewrites the lines that describe the numbers above (bots, cpu, ram, disk,
// days) and leaves anything the admin wrote by hand alone.
function syncPackageFeatures(form) {
    const area = form.elements.features;
    const values = readPackageNumbers(form);
    const lines = area.value.split("\n").map(line => line.trim());
    const autoBuilt = !area.value.trim() || lines.some(isAutoFeatureLine);
    if (!autoBuilt) return;

    const rewritten = lines
        .filter(Boolean)
        .map(line => {
            const rule = FEATURE_LINES.find(r => r.re.test(line));
            return rule ? rule.make(values) : line;
        });
    FEATURE_LINES.forEach(rule => {
        if (!rewritten.some(line => rule.re.test(line))) {
            rewritten.push(rule.make(values));
        }
    });
    area.value = rewritten.join("\n");
}

function resetPackageFeatures(form) {
    const area = form.elements.features;
    const values = readPackageNumbers(form);
    const custom = area.value.split("\n").map(line => line.trim())
        .filter(line => line && !isAutoFeatureLine(line));
    area.value = [...FEATURE_LINES.map(rule => rule.make(values)), ...custom].join("\n");
}

function renderPackageEditor(pkg) {
    const name = pkg ? pkg.name : "";
    const price = pkg ? pkg.price : 0;
    const days = pkg ? pkg.duration_days : 30;
    const bots = pkg ? pkg.bot_limit : 1;
    const cpu = pkg ? (pkg.cpu_cores ?? 0.5) : 0.5;
    const ram = pkg ? pkg.ram_mb : 256;
    const disk = pkg ? pkg.disk_mb : 512;
    const stored = pkg && pkg.features && pkg.features.length
        ? pkg.features.join("\n")
        : packageAutoFeatures({ bots, cpu, ram, disk, days }).join("\n");
    const active = pkg ? pkg.active !== false : true;

    return `
    <form class="package-editor" onsubmit="savePackageInline(event)">
        <div class="package-editor-head">
            <span class="package-editor-title">${pkg ? "Edit package" : "New package"}</span>
            ${pkg ? `<code>${escapeHTML(pkg.id)}</code>` : ""}
        </div>
        <label class="package-editor-field">Name
            <input type="text" name="name" class="form-control" value="${escapeHTML(name)}" required>
        </label>
        <div class="package-editor-grid">
            <label class="package-editor-field">Price
                <input type="number" name="price" class="form-control" min="0" step="0.01" value="${price}">
            </label>
            <label class="package-editor-field">Days
                <input type="number" name="days" class="form-control" min="1" value="${days}" oninput="syncPackageFeatures(this.form)">
            </label>
            <label class="package-editor-field">Bots
                <input type="number" name="bots" class="form-control" min="1" value="${bots}" oninput="syncPackageFeatures(this.form)">
            </label>
            <label class="package-editor-field">CPU
                <input type="number" name="cpu" class="form-control" min="0" step="0.1" value="${cpu}" oninput="syncPackageFeatures(this.form)">
            </label>
            <label class="package-editor-field">RAM
                <select name="ram" class="form-control" onchange="syncPackageFeatures(this.form)">
                    ${ramOptions(ram)}
                </select>
            </label>
            <label class="package-editor-field">Disk (MB)
                <input type="number" name="disk" class="form-control" min="0" value="${disk}" oninput="syncPackageFeatures(this.form)">
            </label>
        </div>
        <div class="package-editor-field">
            <div class="package-editor-field-head">
                <span>Features (one per line)</span>
                <button type="button" class="package-editor-auto" onclick="resetPackageFeatures(this.form)" title="Rebuild the lines from the numbers above">Auto</button>
            </div>
            <textarea name="features" class="form-control" rows="6">${escapeHTML(stored)}</textarea>
        </div>
        <label class="package-editor-check">
            <input type="checkbox" name="active" ${active ? "checked" : ""}> Available for purchase
        </label>
        <div class="package-editor-actions">
            <button type="submit" class="btn btn-primary btn-mini">Save</button>
            <button type="button" class="btn btn-secondary btn-mini" onclick="cancelPackageEdit()">Cancel</button>
            ${pkg ? `<button type="button" class="btn btn-danger btn-mini" onclick="deleteAdminPackage('${escapeHTML(pkg.id)}')">Delete</button>` : ""}
        </div>
    </form>`;
}

const RAM_CHOICES = [
    { mb: 256, label: "256 MB" },
    { mb: 512, label: "512 MB" },
    { mb: 1024, label: "1 GB" },
    { mb: 2048, label: "2 GB" },
    { mb: 4096, label: "4 GB" },
];

function ramOptions(current) {
    const value = Number(current) || 0;
    const choices = RAM_CHOICES.some(c => c.mb === value)
        ? RAM_CHOICES
        : [...RAM_CHOICES, { mb: value, label: `${value} MB` }].sort((a, b) => a.mb - b.mb);
    return choices.map(c => `<option value="${c.mb}" ${c.mb === value ? "selected" : ""}>${c.label}</option>`).join("");
}

function ramAdvertiseFactor() {
    const value = Number(currentUser.plan && currentUser.plan.ram_multiplier);
    return Number.isFinite(value) && value > 0 ? value : 1;
}

function renderNewPackageCard() {
    if (editingPackageId === "__new__") {
        return `<div class="package-card package-card-editing" data-package-card="__new__">${renderPackageEditor(null)}</div>`;
    }
    return `
    <div class="package-card package-card-new">
        <button type="button" class="package-new-btn" onclick="startPackageEdit('__new__')">
            <span>+</span> New package
        </button>
        <p class="package-new-hint">Create a plan without leaving this page.</p>
        <p class="package-new-hint">Cards show the user-panel RAM (${ramAdvertiseFactor()}x). Editing keeps the numbers you typed.</p>
    </div>`;
}

async function startPackageEdit(packageId) {
    editingPackageId = packageId;
    if (currentUser.role === "admin" && packageId !== "__new__") await ensureRawPackages();
    const tab = document.getElementById("tab-content-packages-tab");
    if (tab && tab.style.display === "none") {
        switchMainTab(null, "packages-tab");
    }
    renderPackagesGrid(currentUser.currency);
    const card = document.querySelector(`[data-package-card="${packageId}"]`);
    if (!card) return;
    card.scrollIntoView({ behavior: "smooth", block: "center" });
    card.querySelector('input[name="name"]')?.focus();
}

function cancelPackageEdit() {
    editingPackageId = null;
    renderPackagesGrid(currentUser.currency);
}

async function savePackageInline(event) {
    event.preventDefault();
    const form = event.target;
    const id = editingPackageId === "__new__" ? "" : editingPackageId;
    const payload = {
        name: form.elements.name.value.trim(),
        price: parseFloat(form.elements.price.value) || 0,
        duration_days: parseInt(form.elements.days.value, 10) || 1,
        bot_limit: parseInt(form.elements.bots.value, 10) || 1,
        cpu_cores: parseFloat(form.elements.cpu.value) || 0,
        ram_mb: parseInt(form.elements.ram.value, 10) || 0,
        disk_mb: parseInt(form.elements.disk.value, 10) || 0,
        features: form.elements.features.value.split("\n").map(x => x.trim()).filter(Boolean),
        active: form.elements.active.checked
    };

    const btn = form.querySelector('button[type="submit"]');
    btn.disabled = true;
    try {
        const res = await fetch(id ? `/api/admin/packages/${id}` : "/api/admin/packages", {
            method: id ? "PUT" : "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Failed to save package"}`);
            return;
        }
        editingPackageId = null;
        await loadPackages();
        await loadAdminPackages();
        showToast("Package saved.", "success");
    } catch (err) {
        console.error(err);
        alert("Network error while saving the package.");
    } finally {
        btn.disabled = false;
    }
}

function renderPackageAction(pkg, owned, plan) {
    if (currentUser.role === "admin") {
        return `<div class="package-action-row">
            <button class="btn btn-secondary" onclick="startPackageEdit('${pkg.id}')">Edit</button>
            <button class="btn btn-danger" onclick="deleteAdminPackage('${pkg.id}')">Delete</button>
        </div>`;
    }
    const openOrder = openOrderFor(pkg.id);
    if (openOrder) return renderOpenOrder(pkg, openOrder);
    const usdtButton = usdtConfig.enabled
        ? `<button class="btn btn-accent" onclick="openUsdtPayment('${pkg.id}', '${owned ? "renewal" : "purchase"}')">Pay with USDT</button>`
        : "";

    if (owned) {
        return `<div class="package-action-row">
            <button class="btn btn-accent" onclick="renewPackage('${pkg.id}')" title="Renews at your original rate: ${planMoney(pkg.renewal_price ?? pkg.price)}">Renew +${pkg.duration_days}d</button>
            <button class="btn btn-secondary" onclick="purchasePackage('${pkg.id}')" title="Add a second ${escapeHTML(pkg.name)} slot">Buy again</button>
            ${usdtButton}
        </div>`;
    }
    return `<div class="package-action-row">
        <button class="btn btn-primary" onclick="purchasePackage('${pkg.id}')">${plan.is_active ? "Add Package" : "Buy Package"}</button>
        ${usdtButton}
    </div>`;
}

async function purchasePackage(packageId) {
    const pkg = packagesCache.find(p => p.id === packageId);
    const label = pkg ? pkg.name : packageId;
    const price = pkg ? planMoney(pkg.price) : "";
    const ownedIds = (currentUser.plan && currentUser.plan.plan_ids) || [];
    let extra = "";
    if (ownedIds.includes(packageId)) {
        extra = `\n\nYou already hold ${label}. This adds a second slot: its bots, CPU, RAM and disk count twice. To only extend the days, use Renew instead.`;
    } else if (currentUser.plan && currentUser.plan.is_active) {
        extra = "\n\nIt is added next to the packages you already hold, and their limits add up.";
    }
    if (!confirm(`Buy the '${label}' package for ${price}?\n\nThe package activates only after an admin approves your payment.${extra}`)) return;
    await submitPlanAction("/api/packages/purchase", packageId);
}

async function renewPackage(packageId) {
    const pkg = packagesCache.find(p => p.id === packageId);
    const label = pkg ? pkg.name : packageId;
    const price = pkg ? planMoney(pkg.renewal_price ?? pkg.price) : "";
    if (!confirm(`Renew the '${label}' package for ${price}?\n\nThat is the rate you first paid, even if the admin changed the price since.\n\nThis sends a payment request. No days are added until the admin confirms the payment, or until your USDT deposit is verified.`)) return;
    await submitPlanAction("/api/packages/renew", packageId);
}

async function submitPlanAction(url, packageId) {
    try {
        const res = await fetch(url, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ package_id: packageId })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Request failed"}`);
            return;
        }
        alert(data.pending
            ? "Payment request submitted. Your package activates as soon as an admin approves it."
            : "Package activated successfully.");
        await fetchCurrentUser();
        await loadPackages();
        await fetchBots(true);
    } catch (err) {
        console.error(err);
        alert("Network error while updating the package.");
    }
}

async function loadMyTransactions() {
    const tbody = document.getElementById("my-transactions-body");
    if (!tbody) return;
    try {
        const res = await fetch("/api/transactions");
        const items = res.ok ? await res.json() : [];
        if (!items.length) {
            tbody.innerHTML = `<tr><td colspan="7" style="color: var(--text-muted);">No payments yet.</td></tr>`;
            return;
        }
        tbody.innerHTML = items.map(t => `
            <tr>
                <td style="font-family: 'Fira Code', monospace; font-size: 0.72rem; color: var(--text-muted);">${escapeHTML(t.id)}</td>
                <td>${escapeHTML(t.package_name || t.package_id)}</td>
                <td>${escapeHTML(t.type || "purchase")}</td>
                <td>${planMoney(t.amount, t.currency)}</td>
                <td><span class="txn-status txn-${escapeHTML(t.status)}">${escapeHTML(t.status)}</span></td>
                <td style="color: var(--text-muted);">${planDate(t.created_at)}</td>
                <td style="color: var(--text-muted);">${planDate(t.expires_at)}</td>
            </tr>`).join("");
    } catch (err) {
        console.error("Error loading transactions:", err);
    }
}

async function loadBackups() {
    const tbody = document.getElementById("backups-table-body");
    if (!tbody) return;
    try {
        const res = await fetch("/api/backups");
        const items = res.ok ? await res.json() : [];
        if (!items.length) {
            tbody.innerHTML = `<tr><td colspan="5" style="color: var(--text-muted);">No backups yet. Click "Create Backup" to make your first snapshot.</td></tr>`;
            return;
        }
        tbody.innerHTML = items.map(b => `
            <tr>
                <td style="font-family: 'Fira Code', monospace; font-size: 0.75rem;">${escapeHTML(b.filename)}</td>
                <td>${b.bot_count}</td>
                <td>${fmtBytes(b.size || 0)}</td>
                <td style="color: var(--text-muted);">${planDate(b.created_at)}</td>
                <td>
                    <div style="display: flex; gap: 0.35rem; flex-wrap: wrap;">
                        <button class="btn btn-accent tbl-act" onclick="downloadBackup('${b.id}')">Download</button>
                        <button class="btn btn-secondary tbl-act tbl-act-neutral" onclick="restoreBackup('${b.id}')">Restore</button>
                        <button class="btn btn-danger tbl-act tbl-act-soft" onclick="deleteBackup('${b.id}')">Delete</button>
                    </div>
                </td>
            </tr>`).join("");
    } catch (err) {
        console.error("Error loading backups:", err);
    }
}

async function createBackup() {
    const btn = document.getElementById("btn-create-backup");
    const original = btn ? btn.innerHTML : "";
    if (btn) {
        btn.disabled = true;
        btn.textContent = "Creating backup...";
    }
    try {
        const res = await fetch("/api/backups", { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Failed to create backup"}`);
            return;
        }
        await loadBackups();
    } catch (err) {
        console.error(err);
        alert("Network error while creating the backup.");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = original;
        }
    }
}

async function uploadBackup(file) {
    const btn = document.getElementById("btn-upload-backup");
    const original = btn ? btn.innerHTML : "";
    if (btn) {
        btn.disabled = true;
        btn.textContent = "Uploading...";
    }
    try {
        const form = new FormData();
        form.append("file", file);
        const res = await fetch("/api/backups/upload", { method: "POST", body: form });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Upload failed: ${data.detail || "unknown error"}`);
            return;
        }
        const workspaces = Object.keys(data.restored || {}).length;
        const files = Object.values(data.restored || {}).reduce((total, n) => total + n, 0);
        const skipped = data.skipped ? ` ${data.skipped} file(s) skipped (unknown or not yours).` : "";
        alert(`Backup restored: ${files} file(s) across ${workspaces} workspace(s).${skipped}`);
        await loadBackups();
    } catch (err) {
        console.error(err);
        alert("Network error while uploading the backup.");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = original;
        }
    }
}

function downloadBackup(backupId) {
    window.location.href = `/api/backups/${backupId}/download`;
}

async function restoreBackup(backupId) {
    if (!confirm("Restore this backup? Files with the same names will be overwritten.")) return;
    try {
        const res = await fetch(`/api/backups/${backupId}/restore`, { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Restore failed"}`);
            return;
        }
        const total = Object.values(data.restored || {}).reduce((a, b) => a + b, 0);
        alert(`Restore complete. ${total} file(s) restored across ${Object.keys(data.restored || {}).length} workspace(s).`);
        fetchBots(false);
    } catch (err) {
        console.error(err);
        alert("Network error while restoring the backup.");
    }
}

async function deleteBackup(backupId) {
    if (!confirm("Delete this backup permanently?")) return;
    try {
        const res = await fetch(`/api/backups/${backupId}`, { method: "DELETE" });
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            alert(`Error: ${data.detail || "Failed to delete backup"}`);
            return;
        }
        await loadBackups();
    } catch (err) {
        console.error(err);
    }
}

function downloadBotBackup() {
    if (!selectedBotId) return;
    window.location.href = `/api/bots/${selectedBotId}/backup`;
}

async function loadAdminCapacity() {
    const el = document.getElementById("admin-capacity");
    if (!el) return;
    try {
        const res = await fetch("/api/admin/capacity");
        if (!res.ok) return;
        const c = await res.json();
        const cpuOver = c.cpu_sold > c.cpu_available;
        const ramOver = c.ram_sold_mb > c.ram_available_mb;
        const tone = v => (v ? "var(--danger)" : "var(--text-main)");
        el.innerHTML =
            `Server: ${c.cpu_available} vCPU · ${fmtMegabytes(c.ram_available_mb)} RAM — sold to ${c.active_users} user(s): `
            + `<span style="color: ${tone(cpuOver)}">${c.cpu_sold} vCPU</span> · `
            + `<span style="color: ${tone(ramOver)}">${fmtMegabytes(c.ram_sold_mb)} RAM</span>`
            + (cpuOver || ramOver ? ` <span style="color: var(--danger)">(oversold)</span>` : "");
    } catch (err) {
        console.error("Error loading capacity:", err);
    }
}

async function loadAdminPackages() {
    const tbody = document.getElementById("admin-packages-body");
    if (!tbody) return;
    loadAdminCapacity();
    try {
        const res = await fetch("/api/admin/packages");
        const items = res.ok ? await res.json() : [];
        rawPackagesCache = Object.fromEntries(items.map(p => [p.id, p]));
        if (!items.length) {
            tbody.innerHTML = `<tr><td colspan="8" style="color: var(--text-muted);">No packages defined.</td></tr>`;
            return;
        }
        tbody.innerHTML = items.map(p => `
            <tr>
                <td style="font-family: 'Fira Code', monospace; font-size: 0.72rem; color: var(--text-muted);">${escapeHTML(p.id)}</td>
                <td>${escapeHTML(p.name)}</td>
                <td>${planMoney(p.price, currentUser.currency)}</td>
                <td>${p.duration_days} days</td>
                <td>${p.bot_limit}</td>
                <td style="font-family: 'Fira Code', monospace; font-size: 0.72rem; color: var(--text-muted); white-space: nowrap;">${p.cpu_cores || 0.5} vCPU &middot; ${p.ram_mb} MB &middot; ${p.disk_mb} MB</td>
                <td><span class="txn-status ${p.active ? "txn-completed" : "txn-rejected"}">${p.active ? "active" : "hidden"}</span></td>
                <td>
                    <div style="display: flex; gap: 0.35rem;">
                        <button class="btn btn-secondary tbl-act tbl-act-neutral" onclick="startPackageEdit('${p.id}')">Edit</button>
                        <button class="btn btn-danger tbl-act tbl-act-soft" onclick="deleteAdminPackage('${p.id}')">Delete</button>
                    </div>
                </td>
            </tr>`).join("");
    } catch (err) {
        console.error("Error loading admin packages:", err);
    }
}

async function deleteAdminPackage(packageId) {
    if (!confirm(`Delete package '${packageId}'? Users on this package keep their expiry date but cannot renew it.`)) return;
    try {
        const res = await fetch(`/api/admin/packages/${packageId}`, { method: "DELETE" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Failed to delete package"}`);
            return;
        }
        editingPackageId = null;
        await loadAdminPackages();
        await loadPackages();
    } catch (err) {
        console.error(err);
    }
}

async function loadAdminUserBots() {
    const tbody = document.getElementById("admin-user-bots-body");
    if (!tbody) return;
    try {
        const res = await fetch("/api/admin/user-bots");
        const data = res.ok ? await res.json() : {};
        const users = data.users || [];

        adminFleetCache = {};
        users.forEach(u => { adminFleetCache[u.username] = u; });
        const botsTab = document.getElementById("tab-content-bots-list-tab");
        if (botsTab && botsTab.style.display !== "none" && currentUser.role === "admin") {
            renderBotsGrid();
        }

        const summary = document.getElementById("admin-running-summary");
        if (summary) {
            summary.style.display = users.length ? "inline-block" : "none";
            summary.textContent = `${data.total_running || 0} RUNNING / ${data.total_bots || 0} BOTS`;
        }

        if (!users.length) {
            tbody.innerHTML = `<tr><td colspan="4" style="color: var(--text-muted);">No users with bots or packages yet.</td></tr>`;
            return;
        }

        tbody.innerHTML = users.map(u => {
            const planLabel = u.plan_name
                ? `${escapeHTML(u.plan_name)}${u.days_left !== null && u.days_left !== undefined ? ` • ${u.days_left}d left` : ""}`
                : "—";
            const planClass = u.plan_active ? "txn-completed" : "txn-rejected";
            const botChips = (u.bots || []).map(b => `
                <span class="bot-chip ${b.running ? "bot-chip-running" : "bot-chip-stopped"}">
                    <span class="bot-chip-dot"></span>${escapeHTML(b.name)}${b.bot_username ? ` <em>@${escapeHTML(b.bot_username)}</em>` : ""}
                </span>`).join(" ");
            return `
            <tr>
                <td><strong>${escapeHTML(u.username)}</strong></td>
                <td><span class="txn-status ${planClass}">${planLabel}</span></td>
                <td><strong style="color: ${u.bots_running ? "var(--accent)" : "var(--text-muted)"};">${u.bots_running}</strong> / ${u.bots_total}</td>
                <td>${botChips || '<span style="color: var(--text-dark);">No bots</span>'}</td>
            </tr>`;
        }).join("");
    } catch (err) {
        console.error("Error loading user bots:", err);
    }
}

async function loadAdminPurchases() {
    const tbody = document.getElementById("admin-purchases-body");
    if (!tbody) return;
    try {
        if (!packagesCache.length) {
            const pkgRes = await fetch("/api/admin/packages");
            if (pkgRes.ok) packagesCache = await pkgRes.json();
        }
        const res = await fetch("/api/admin/purchases");
        const data = res.ok ? await res.json() : {};
        const items = data.purchases || [];
        adminPurchasesCache = items;
        const currency = data.currency || currentUser.currency;

        const badge = document.getElementById("admin-purchases-count");
        if (badge) {
            const holders = items.filter(p => p.plan_id).length;
            badge.style.display = holders ? "inline-block" : "none";
            badge.textContent = `${holders} ACTIVE PLAN${holders === 1 ? "" : "S"}`;
        }

        if (!items.length) {
            tbody.innerHTML = `<tr><td colspan="9" style="color: var(--text-muted);">No users yet.</td></tr>`;
            return;
        }

        const packageOptions = packagesCache
            .map(p => `<option value="${p.id}">${escapeHTML(p.name)}</option>`)
            .join("");

        tbody.innerHTML = items.map(p => {
            const statusLabel = !p.plan_id ? "NO PLAN" : (p.is_active ? "ACTIVE" : "EXPIRED");
            const statusClass = !p.plan_id ? "txn-rejected" : (p.is_active ? "txn-completed" : "txn-rejected");
            return `
            <tr>
                <td>
                    <strong>${escapeHTML(p.username)}</strong>
                    <span class="pack-count-badge">${p.purchase_count} pack${p.purchase_count === 1 ? "" : "s"}</span>
                    ${p.pending_count ? `<span class="pending-badge">${p.pending_count} PENDING</span>` : ""}
                    ${(p.packages_bought || []).length
                        ? `<div class="pack-breakdown">${p.packages_bought.map(b => `${escapeHTML(b.package_name)} &times;${b.count}`).join(" &middot; ")}</div>`
                        : ""}
                </td>
                <td>${p.plan_id ? escapeHTML(p.plan_name || p.plan_id) : '<span style="color: var(--text-dark);">—</span>'}</td>
                <td>${planMoney(p.total_paid, currency)}</td>
                <td>${p.purchase_count}</td>
                <td style="color: var(--text-muted);">${planDate(p.started_at)}</td>
                <td style="color: var(--text-muted);">${planDate(p.expires_at)}</td>
                <td>${p.is_active ? p.days_left : 0}</td>
                <td><span class="txn-status ${statusClass}">${statusLabel}</span></td>
                <td>
                    <div style="display: flex; gap: 0.35rem; flex-wrap: wrap; align-items: center;">
                        <select class="admin-select" style="padding: 0.25rem 0.4rem; font-size: 0.68rem; min-width: 100px;">
                            <option value="none">— No package —</option>
                            ${packageOptions}
                        </select>
                        <button class="btn btn-accent tbl-act" onclick="adminApplyPackage('${escapeHTML(p.username)}', this)">Set</button>
                        <button class="btn btn-secondary tbl-act tbl-act-neutral" onclick="adminExtendPlan('${escapeHTML(p.username)}')">Extend</button>
                    </div>
                </td>
            </tr>`;
        }).join("");

        tbody.querySelectorAll("select.admin-select").forEach((sel, idx) => {
            const current = items[idx].plan_id;
            if (current) sel.value = current;
        });
    } catch (err) {
        console.error("Error loading purchased packages:", err);
    }
}

async function adminApplyPackage(username, btn) {
    const select = btn.parentElement.querySelector("select.admin-select");
    const packageId = select ? select.value : "none";
    const label = packageId === "none"
        ? "Remove the package from this user? Their running bots will be stopped."
        : `Set this user's package to '${packageId}' starting now?`;
    if (!confirm(label)) return;
    try {
        const res = await fetch(`/api/admin/users/${encodeURIComponent(username)}/plan`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ package_id: packageId, mode: "reset" })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Failed to update the package"}`);
            return;
        }
        await loadAdminPurchases();
        fetchAdminData();
    } catch (err) {
        console.error(err);
        alert("Network error while updating the package.");
    }
}

async function adminExtendPlan(username) {
    const input = prompt(`Extend the package of '${username}' by how many days?`, "30");
    if (input === null) return;
    const days = parseInt(input, 10);
    if (!days || days < 1) {
        alert("Enter a valid number of days (1 or more).");
        return;
    }
    const row = adminPurchasesCache.find(p => p.username === username);
    const packageId = row ? row.plan_id : null;
    if (!packageId) {
        alert("This user has no package. Set one first.");
        return;
    }
    try {
        const res = await fetch(`/api/admin/users/${encodeURIComponent(username)}/plan`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ package_id: packageId, days: days, mode: "extend" })
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Failed to extend the package"}`);
            return;
        }
        await loadAdminPurchases();
    } catch (err) {
        console.error(err);
        alert("Network error while extending the package.");
    }
}

let allTransactions = [];
const ACTIVE_TRANSACTION_STATUSES = ["pending", "awaiting_payment"];

async function loadAdminTransactions() {
    const tbody = document.getElementById("admin-transactions-body");
    if (!tbody) return;
    try {
        const res = await fetch("/api/admin/transactions");
        allTransactions = res.ok ? await res.json() : [];
        renderTransactionStats();
        applyTransactionFilters();
    } catch (err) {
        console.error("Error loading admin transactions:", err);
    }
}

function pendingCount() {
    return allTransactions.filter(t => t.status === "pending").length;
}

function renderTransactionStats() {
    const completed = allTransactions.filter(t => t.status === "completed");
    const totals = {};
    completed.forEach(t => {
        const cur = t.currency || "BDT";
        totals[cur] = (totals[cur] || 0) + Number(t.amount || 0);
    });
    const collected = Object.entries(totals)
        .map(([cur, value]) => `${cur} ${value.toFixed(2)}`)
        .join(" · ") || "—";

    const today = new Date().toDateString();
    const completedToday = completed.filter(t => {
        const d = new Date(t.created_at);
        return !isNaN(d) && d.toDateString() === today;
    }).length;

    const set = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.textContent = value;
    };
    set("pay-total", collected);
    set("pay-pending", pendingCount());
    set("pay-awaiting", allTransactions.filter(t => t.status === "awaiting_payment").length);
    set("pay-today", completedToday);

    const dot = document.getElementById("nav-payments-dot");
    if (dot) dot.style.display = pendingCount() ? "inline-block" : "none";
}

function applyTransactionFilters() {
    const tbody = document.getElementById("admin-transactions-body");
    if (!tbody) return;

    const query = (document.getElementById("pay-search")?.value || "").trim().toLowerCase();
    const status = document.getElementById("pay-status")?.value || "active";

    const rows = allTransactions.filter(t => {
        if (status === "active") {
            if (!ACTIVE_TRANSACTION_STATUSES.includes(t.status)) return false;
        } else if (status !== "all" && t.status !== status) {
            return false;
        }
        if (!query) return true;
        return [t.id, t.username, t.package_name, t.package_id, t.reference, t.txid, t.method]
            .filter(Boolean)
            .some(value => String(value).toLowerCase().includes(query));
    });

    const countLabel = document.getElementById("pay-count");
    if (countLabel) {
        countLabel.textContent = `${rows.length} of ${allTransactions.length} transaction(s)`;
    }

    if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="10" style="color: var(--text-muted);">${status === "active"
            ? "No orders are waiting for you right now."
            : "No transactions match this filter."}</td></tr>`;
        return;
    }

    tbody.innerHTML = rows.map(t => `
        <tr>
            <td><input type="checkbox" class="pay-row-check" value="${escapeHTML(t.id)}"></td>
            <td style="font-family: 'Fira Code', monospace; font-size: 0.72rem; color: var(--text-muted);">${escapeHTML(t.id)}</td>
            <td>${escapeHTML(t.username)}</td>
            <td>${escapeHTML(t.package_name || t.package_id)}</td>
            <td>${planMoney(t.amount, t.currency)}</td>
            <td>${escapeHTML((t.method || "manual").toUpperCase())}${t.manual_review ? ' <span style="color: var(--warning, #f59e0b);">· manual</span>' : ""}</td>
            <td><span class="txn-status txn-${escapeHTML(t.status)}">${escapeHTML(t.status)}</span></td>
            <td style="color: var(--text-muted);">${planDate(t.created_at)}</td>
            <td style="font-family: 'Fira Code', monospace; font-size: 0.68rem; max-width: 130px; overflow: hidden; text-overflow: ellipsis;">
                ${t.txid ? `<a href="${transactionExplorerUrl(t.txid)}" target="_blank" rel="noopener" title="${escapeHTML(t.txid)}" style="color: var(--accent);">${escapeHTML(t.txid.slice(0, 10))}…</a>` : "<span style=\"color: var(--text-muted);\">—</span>"}
            </td>
            <td>
                ${t.status === "pending" ? `
                    <div style="display: flex; gap: 0.35rem;">
                        <button class="btn btn-accent tbl-act" onclick="approveTransaction('${t.id}')">Approve</button>
                        <button class="btn btn-danger tbl-act tbl-act-soft" onclick="rejectTransaction('${t.id}')">Reject</button>
                    </div>
                ` : '<span style="color: var(--text-dark); font-size: 0.7rem;">No action</span>'}
            </td>
        </tr>`).join("");
}

function toggleAllTransactions(checked) {
    document.querySelectorAll(".pay-row-check").forEach(box => { box.checked = checked; });
}

function selectedTransactionIds() {
    return Array.from(document.querySelectorAll(".pay-row-check:checked")).map(box => box.value);
}

async function deleteSelectedTransactions() {
    const ids = selectedTransactionIds();
    if (!ids.length) {
        alert("Select at least one transaction first.");
        return;
    }
    if (!confirm(`Delete ${ids.length} transaction(s)? This cannot be undone.`)) return;

    const failed = [];
    for (const id of ids) {
        const res = await fetch(`/api/admin/transactions/${encodeURIComponent(id)}`, { method: "DELETE" });
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            failed.push(`${id}: ${data.detail || res.status}`);
        }
    }
    await loadAdminTransactions();
    if (failed.length) alert(`Could not delete:\n${failed.join("\n")}`);
}

async function clearTransactions() {
    const scope = document.getElementById("pay-clear-scope").value;
    const statuses = scope === "all"
        ? ["expired", "rejected", "completed"]
        : scope.split(",");

    const label = document.getElementById("pay-clear-scope").selectedOptions[0].textContent;
    if (!confirm(`Clear ${label.toLowerCase()}? This cannot be undone.`)) return;

    const res = await fetch("/api/admin/transactions/clear", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ statuses }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
        alert(`Error: ${data.detail || "Could not clear transactions"}`);
        return;
    }
    await loadAdminTransactions();
    document.getElementById("pay-select-all").checked = false;
    alert(`${data.deleted} transaction(s) cleared.`);
}

function transactionExplorerUrl(txid) {
    return txid.startsWith("0x")
        ? `https://bscscan.com/tx/${encodeURIComponent(txid)}`
        : `https://tronscan.org/#/transaction/${encodeURIComponent(txid)}`;
}

function exportTransactionsCsv() {
    if (!allTransactions.length) return;
    const header = ["id", "username", "package", "type", "amount", "currency", "method", "status", "reference", "txid", "created_at"];
    const lines = allTransactions.map(t => [
        t.id, t.username, t.package_name || t.package_id, t.type,
        t.amount, t.currency || "", t.method || "manual", t.status,
        t.reference || "", t.txid || "", t.created_at || "",
    ].map(value => `"${String(value ?? "").replace(/"/g, '""')}"`).join(","));

    const blob = new Blob([[header.join(","), ...lines].join("\n")], { type: "text/csv" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = `transactions-${new Date().toISOString().slice(0, 10)}.csv`;
    link.click();
    URL.revokeObjectURL(link.href);
}

async function approveTransaction(transactionId) {
    try {
        const res = await fetch(`/api/admin/transactions/${transactionId}/approve`, { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Failed to approve transaction"}`);
            return;
        }
        await loadAdminTransactions();
        fetchAdminData();
    } catch (err) {
        console.error(err);
    }
}

async function rejectTransaction(transactionId) {
    if (!confirm("Reject this payment?")) return;
    try {
        const res = await fetch(`/api/admin/transactions/${transactionId}/reject`, { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Failed to reject transaction"}`);
            return;
        }
        await loadAdminTransactions();
    } catch (err) {
        console.error(err);
    }
}

function renderUserPlanEditor(u) {
    const select = document.getElementById("manage-user-plan-select");
    const summary = document.getElementById("manage-user-plan-summary");
    if (!select) return;

    select.innerHTML = ['<option value="none">— No package —</option>']
        .concat(packagesCache.map(p => `<option value="${p.id}">${escapeHTML(p.name)} • ${p.duration_days}d • ${p.bot_limit} bots</option>`))
        .join("");

    if (!u || u.role === "admin") {
        select.value = "none";
        select.disabled = true;
        if (summary) summary.textContent = "Admin accounts do not need a hosting package.";
        return;
    }

    select.disabled = false;
    select.value = (u.plan_id && packagesCache.some(p => p.id === u.plan_id)) ? u.plan_id : "none";
    selectedManageUserPlan = select.value;
    if (summary) {
        const count = (u.plan_ids || []).length;
        const limits = u.plan_bot_limit != null
            ? ` • ${u.plan_bot_limit} bot(s) · ${u.plan_cpu_cores ?? 0} vCPU · ${u.plan_ram_mb ?? 0} MB RAM · ${u.plan_disk_mb ?? 0} MB disk`
            : "";
        summary.textContent = u.plan_id
            ? `${u.plan_name || u.plan_id}${count > 1 ? ` (${count} packages)` : ""} • ${u.plan_active ? u.plan_days_left + " days left" : "expired"} • expires ${planDate(u.plan_expires_at)}${limits}`
            : "No package assigned.";
    }
}

async function assignUserPlan(mode) {
    if (!selectedManageUser) return;
    const select = document.getElementById("manage-user-plan-select");
    const daysInput = document.getElementById("manage-user-plan-daysleft");
    const packageId = mode === "remove" ? "none" : select.value;

    if (mode !== "remove" && (!packageId || packageId === "none")) {
        alert("Choose a package first.");
        return;
    }

    const payload = { package_id: packageId, mode: "extend" };
    if (mode !== "remove" && daysInput && daysInput.value) {
        payload.days = parseInt(daysInput.value, 10);
    }

    try {
        const res = await fetch(`/api/admin/users/${selectedManageUser}/plan`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Failed to update the package"}`);
            return;
        }
        if (daysInput) daysInput.value = "";
        await fetchAdminData();
        await openUserManageModal(selectedManageUser);
    } catch (err) {
        console.error(err);
        alert("Network error while updating the package.");
    }
}

const THEME_KEY = "mh-theme";
const THEMES = ["light", "dark", "ocean", "indigo", "emerald", "graphite", "sunset"];

function applyTheme(name) {
    const theme = THEMES.includes(name) ? name : "ocean";
    document.body.dataset.theme = theme;
    try {
        document.cookie = `${THEME_KEY}=${theme}; path=/; max-age=31536000; SameSite=Lax`;
    } catch (e) {
        /* cookies blocked: the theme still applies for this session */
    }
    document.querySelectorAll("[data-theme-set]").forEach((el) => {
        el.classList.toggle("active", el.dataset.themeSet === theme);
    });
    return theme;
}

function setTheme(name) {
    const theme = applyTheme(name);
    try {
        localStorage.setItem(THEME_KEY, theme);
    } catch (e) {
        /* storage unavailable: theme still applies for this session */
    }
}

function initTheme() {
    let saved = null;
    try {
        saved = localStorage.getItem(THEME_KEY);
    } catch (e) {
        saved = null;
    }
    applyTheme(saved || document.body.dataset.theme || "ocean");

    const switcher = document.getElementById("theme-switch");
    if (switcher) {
        switcher.addEventListener("click", (event) => {
            const btn = event.target.closest("[data-theme-set]");
            if (btn) setTheme(btn.dataset.themeSet);
        });
    }
}


async function downloadSetupPackage() {
    const btn = document.getElementById("btn-download-setup");
    const status = document.getElementById("setup-package-status");
    if (!btn) return;

    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Downloading…";
    if (status) status.textContent = "";

    try {
        const res = await fetch("/api/admin/setup-package/download");
        if (!res.ok) {
            const data = await res.json().catch(() => ({}));
            if (status) status.textContent = data.detail || "Download failed.";
            return;
        }
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = "minu-hosting-setup.zip";
        document.body.appendChild(link);
        link.click();
        link.remove();
        URL.revokeObjectURL(url);
        if (status) status.textContent = `Downloaded ${formatBytes(blob.size)}.`;
    } catch (err) {
        if (status) status.textContent = "Connection error. Download failed.";
    } finally {
        btn.disabled = false;
        btn.textContent = label;
    }
}

async function probeTelegram() {
    const btn = document.getElementById("btn-telegram-probe");
    const result = document.getElementById("telegram-probe-result");
    const list = document.getElementById("telegram-probe-chats");
    const tokenInput = document.getElementById("admin-telegram-token");
    if (!btn || !result) return;

    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Checking…";
    result.textContent = "";
    if (list) {
        list.innerHTML = "";
        list.style.display = "none";
    }

    try {
        const res = await fetch("/api/admin/telegram/probe", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ token: tokenInput ? tokenInput.value.trim() : "" }),
        });
        const data = await res.json().catch(() => ({}));

        if (!res.ok) {
            result.textContent = "❌ " + (data.detail || "Request failed.");
            return;
        }
        if (!data.ok) {
            result.textContent = "❌ " + (data.error || "Telegram rejected the token.");
            return;
        }

        if (!data.chats || !data.chats.length) {
            result.textContent = `✅ @${data.bot_username} connected. Send the bot a message, then test again.`;
            return;
        }

        result.textContent = `✅ @${data.bot_username} connected. Pick the chat:`;
        list.style.display = "flex";
        data.chats.forEach((chat) => {
            const chip = document.createElement("button");
            chip.type = "button";
            chip.className = "btn btn-secondary";
            chip.style.fontSize = "0.8125rem";
            chip.textContent = `${chat.label} (${chat.id})`;
            chip.addEventListener("click", () => {
                const input = document.getElementById("admin-telegram-chat");
                if (input) input.value = String(chat.id);
                result.textContent = `Chat ID filled: ${chat.id}. Now press Save Automation.`;
            });
            list.appendChild(chip);
        });
    } catch (err) {
        result.textContent = "❌ Connection error.";
    } finally {
        btn.disabled = false;
        btn.textContent = label;
    }
}

function formatBytes(bytes) {
    const value = Number(bytes) || 0;
    if (value < 1024) return `${value} B`;
    if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
    if (value < 1024 * 1024 * 1024) return `${(value / (1024 * 1024)).toFixed(1)} MB`;
    return `${(value / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

function renderFullBackupStatus(last, telegramReady) {
    const el = document.getElementById("full-backup-status");
    if (!el) return;
    if (!telegramReady) {
        el.textContent = "Add a Telegram bot token and chat ID first.";
        return;
    }
    if (!last || !last.sent_at) {
        el.textContent = "No full backup sent yet.";
        return;
    }
    const when = new Date(last.sent_at).toLocaleString();
    el.textContent = `Last sent ${when} · ${formatBytes(last.size)} · ${last.files} files`;
}

async function sendFullBackupNow() {
    const btn = document.getElementById("btn-full-backup-now");
    const status = document.getElementById("full-backup-status");
    if (!btn) return;

    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Packing and sending…";
    if (status) status.textContent = "Building the archive, this can take a moment.";

    try {
        const res = await fetch("/api/admin/full-backup/run", { method: "POST" });
        const data = await res.json().catch(() => ({}));
        if (res.ok) {
            renderFullBackupStatus(data, true);
        } else {
            if (status) status.textContent = data.detail || "Backup failed.";
        }
    } catch (err) {
        if (status) status.textContent = "Connection error. Backup not sent.";
    } finally {
        btn.disabled = false;
        btn.textContent = label;
    }
}

async function saveAdminOps() {
    const btn = document.getElementById("btn-save-ops");
    const tokenInput = document.getElementById("admin-telegram-token");
    const payload = {
        auto_backup_enabled: document.getElementById("admin-auto-backup-toggle").checked,
        auto_backup_hour: Number(document.getElementById("admin-backup-hour").value || 3),
        backup_retention: Number(document.getElementById("admin-backup-retention").value || 7),
        full_backup_enabled: document.getElementById("admin-full-backup-toggle").checked,
        full_backup_hour: Number(document.getElementById("admin-full-backup-hour").value || 3),
        full_backup_keep: Number(document.getElementById("admin-full-backup-keep").value || 3),
        full_backup_include_secrets: document.getElementById("admin-full-backup-secrets").checked,
        telegram_chat_id: document.getElementById("admin-telegram-chat").value.trim(),
        maintenance_mode: document.getElementById("admin-maintenance-toggle").checked,
        maintenance_message: document.getElementById("admin-maintenance-message").value.trim(),
    };
    const token = tokenInput ? tokenInput.value.trim() : "";
    if (token) payload.telegram_bot_token = token;

    btn.disabled = true;
    try {
        const res = await fetch("/api/admin/settings", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        if (res.ok) {
            if (tokenInput) tokenInput.value = "";
            alert("Automation settings saved.");
            fetchAdminData();
        } else {
            alert("Failed to save automation settings.");
        }
    } catch (err) {
        console.error(err);
    } finally {
        btn.disabled = false;
    }
}

const ACTIVITY_LABELS = {
    login: "Signed in",
    login_failed: "Failed sign-in",
    logout: "Signed out",
    register: "Account created",
    backup_created: "Backup created",
    auto_backup: "Automatic backup",
    sessions_revoked: "Other sessions signed out",
    maintenance: "Maintenance mode",
    bot_start: "Bot started",
    bot_stop: "Bot stopped",
    bot_restart: "Bot restarted",
    bot_delete: "Bot deleted",
};

function formatWhen(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString();
}

async function loadActivity() {
    const body = document.getElementById("activity-body");
    const summary = document.getElementById("session-summary");
    const list = document.getElementById("session-list");
    const isAdmin = currentUser && currentUser.role === "admin";

    try {
        const [sessRes, actRes] = await Promise.all([
            fetch("/api/sessions"),
            fetch(isAdmin ? "/api/admin/activity?limit=100" : "/api/activity?limit=100"),
        ]);

        if (sessRes.ok) {
            const data = await sessRes.json();
            const persistent = data.persistent || [];
            if (summary) {
                summary.textContent = `${persistent.length} saved device(s) · ${data.browser_sessions} open browser session(s)`;
            }
            if (list) {
                list.innerHTML = persistent.length
                    ? persistent.map(s => `
                        <div class="session-row">
                            <div>
                                <strong>${s.current ? "This device" : "Remembered device"}</strong>
                                <span class="session-meta">ends ${formatWhen(s.expires_at)}</span>
                            </div>
                            <code>${escapeHTML(s.id)}…</code>
                        </div>`).join("")
                    : `<p class="session-empty">No saved devices. Tick "Remember me" when signing in to keep a session.</p>`;
            }
        }

        if (actRes.ok) {
            const entries = await actRes.json();
            if (body) {
                body.innerHTML = entries.length
                    ? entries.map(e => `
                        <tr>
                            <td style="white-space: nowrap;">${formatWhen(e.at)}</td>
                            <td>${escapeHTML(e.username)}</td>
                            <td>${escapeHTML(ACTIVITY_LABELS[e.action] || e.action)}</td>
                            <td>${escapeHTML(e.detail || "")}</td>
                            <td><code>${escapeHTML(e.ip || "-")}</code></td>
                        </tr>`).join("")
                    : `<tr><td colspan="5" style="color: var(--text-muted);">No activity recorded yet.</td></tr>`;
            }
            const title = document.getElementById("activity-title");
            if (title) title.textContent = isAdmin ? "Recent Activity (all users)" : "Recent Activity";
        }
    } catch (err) {
        console.error("Failed to load activity:", err);
    }
}

async function revokeOtherSessions() {
    if (!confirm("Sign out every other device that is still logged in?")) return;
    try {
        const res = await fetch("/api/sessions/revoke-others", { method: "POST" });
        if (res.ok) {
            const data = await res.json();
            alert(`${data.removed} session(s) signed out.`);
            loadActivity();
        } else {
            alert("Failed to sign out other sessions.");
        }
    } catch (err) {
        console.error(err);
    }
}


// --- USDT / Binance Pay checkout ---
let usdtConfig = { enabled: false };
let usdtOrderId = null;
let usdtPollTimer = null;

async function loadUsdtConfig() {
    try {
        const res = await fetch("/api/payments/usdt/config");
        if (res.ok) usdtConfig = await res.json();
    } catch (err) {
        console.error("USDT config unavailable:", err);
    }
}

function updateUsdtAutoHint() {
    const box = document.getElementById("admin-usdt-auto");
    const hint = document.getElementById("usdt-auto-hint");
    if (!box || !hint) return;
    hint.textContent = box.checked
        ? "AUTO: a verified USDT transfer activates the package immediately."
        : "MANUAL: a verified USDT transfer is marked pending and waits for your approval in the Transactions panel.";
}

async function openUsdtPayment(packageId, type) {
    try {
        const res = await fetch("/api/payments/usdt/orders", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ package_id: packageId, type: type || "purchase" }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(data.detail || "Could not start the USDT payment.");
            return;
        }

        const pay = data.payment;
        usdtOrderId = data.order.id;
        document.getElementById("usdt-amount").textContent = `${pay.amount} USDT`;
        document.getElementById("usdt-payid").textContent = pay.binance_pay_id || "—";
        document.getElementById("usdt-payid-row").style.display = pay.binance_pay_id ? "" : "none";
        const trc20 = pay.trc20_address || (pay.verification === "trc20" ? pay.address : "");
        const bep20 = pay.bep20_address || (pay.verification === "bep20" ? pay.address : "");
        document.getElementById("usdt-address").textContent = trc20 || "—";
        document.getElementById("usdt-address-row").style.display = trc20 ? "" : "none";
        document.getElementById("usdt-bep20-address").textContent = bep20 || "—";
        document.getElementById("usdt-bep20-row").style.display = bep20 ? "" : "none";
        document.getElementById("usdt-network").textContent = pay.network || "USDT";
        document.getElementById("usdt-reference").textContent = pay.reference;
        document.getElementById("usdt-expires").textContent = new Date(pay.expires_at).toLocaleTimeString();
        document.getElementById("usdt-status").textContent = data.resumed
            ? "Resuming your open order. Nothing has changed — send the amount below."
            : (pay.verification === "manual"
                ? "Automatic checking is off. The admin will confirm your transfer."
                : "Waiting for the transfer…");
        const networkNotes = {
            trc20: "Send USDT on the TRC20 (Tron) network to the wallet above — it is detected automatically. Transfers on other networks will not be found.",
            bep20: "Send USDT on the BEP20 (BNB Smart Chain) network to the wallet above — it is detected automatically. Transfers on other networks will not be found.",
            both: "Pay to the Binance Pay ID above, or send USDT to the matching wallet address. Every network shown is detected automatically.",
        };
        let note = networkNotes[pay.verification];
        if (trc20 && bep20) {
            note = "Send USDT to the matching address above — TRC20 or BEP20. Both are detected automatically.";
        } else if (trc20) {
            note = networkNotes.trc20;
        } else if (bep20) {
            note = networkNotes.bep20;
        } else if (pay.binance_pay_id) {
            note = "Send USDT to the Binance Pay ID above. Keep the exact amount and reference.";
        }
        document.getElementById("usdt-note").textContent = note
            || "Automatic checking is off. The admin will confirm your transfer.";
        const txidField = document.getElementById("usdt-txid");
        if (txidField) txidField.value = "";
        document.getElementById("usdt-modal").classList.add("open");
        startUsdtPolling();
    } catch (err) {
        console.error(err);
        alert("Network error while creating the payment order.");
    }
}

function closeUsdtModal() {
    document.getElementById("usdt-modal").classList.remove("open");
    if (usdtPollTimer) {
        clearInterval(usdtPollTimer);
        usdtPollTimer = null;
    }
    usdtOrderId = null;
}

// navigator.clipboard needs a secure context and permission; fall back to a
// hidden selection so copying still works on plain http or locked-down browsers.
function copyWithSelection(text) {
    const field = document.createElement("textarea");
    field.value = text;
    field.setAttribute("readonly", "");
    field.style.position = "fixed";
    field.style.top = "-1000px";
    field.style.opacity = "0";
    document.body.appendChild(field);
    field.select();
    field.setSelectionRange(0, field.value.length);

    let copied = false;
    try {
        copied = document.execCommand("copy");
    } catch (err) {
        copied = false;
    }
    field.remove();
    return copied;
}

async function readClipboard() {
    if (!navigator.clipboard || !navigator.clipboard.readText) return null;
    try {
        return await navigator.clipboard.readText();
    } catch (err) {
        return null;
    }
}

async function copyToClipboard(text) {
    // execCommand keeps working from the click gesture; the async Clipboard API
    // needs one too, so trying it first makes the fallback fire without it.
    if (copyWithSelection(text)) return true;

    if (navigator.clipboard && window.isSecureContext) {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch (err) {
            console.warn("Clipboard API refused.", err);
        }
    }
    return false;
}

async function copyText(elementId, successMessage = "Copied to clipboard.") {
    const element = document.getElementById(elementId);
    const text = (element?.textContent || "").trim();
    if (!text || text === "—") return;

    const copied = await copyToClipboard(text);
    showToast(
        copied ? successMessage : "Copy failed. Select the text and copy it by hand.",
        copied ? "success" : "error"
    );
}

function copyUsdt(elementId) {
    copyText(elementId);
}

function startUsdtPolling() {
    if (usdtPollTimer) clearInterval(usdtPollTimer);
    usdtPollTimer = setInterval(() => pollUsdtOrder(true), 8000);
}

async function pollUsdtOrder(silent) {
    if (!usdtOrderId) return;
    try {
        const res = await fetch(`/api/payments/usdt/orders/${usdtOrderId}`);
        if (!res.ok) return;
        const order = await res.json();
        if (order.status === "completed") {
            closeUsdtModal();
            alert("Payment confirmed. Your package is now active.");
            await fetchCurrentUser();
            await loadPackages();
            await fetchBots(true);
        } else if (order.status === "pending") {
            document.getElementById("usdt-status").textContent = "Waiting for an admin to approve this payment.";
            if (usdtPollTimer) clearInterval(usdtPollTimer);
        } else if (order.status === "expired") {
            document.getElementById("usdt-status").textContent = "This order expired. Start a new payment, or ask an admin to review it.";
            if (usdtPollTimer) clearInterval(usdtPollTimer);
        } else if (!silent) {
            document.getElementById("usdt-status").textContent = "No matching transfer found yet. Try again in a moment.";
        }
    } catch (err) {
        console.error(err);
    }
}

async function requestManualReview() {
    if (!usdtOrderId) return;
    const txid = document.getElementById("usdt-txid").value.trim();
    if (!confirm("Send this order to an admin for manual verification?")) return;

    const btn = document.getElementById("btn-usdt-manual");
    const status = document.getElementById("usdt-status");
    btn.disabled = true;
    status.textContent = "Sending to the admin…";
    try {
        const res = await fetch(`/api/payments/usdt/orders/${usdtOrderId}/manual-review`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ txid }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            alert(`Error: ${data.detail || "Could not request a manual review"}`);
            status.textContent = "";
            return;
        }
        if (usdtPollTimer) {
            clearInterval(usdtPollTimer);
            usdtPollTimer = null;
        }
        status.textContent = "Sent for manual approval. An admin will confirm it shortly.";
    } catch (err) {
        console.error(err);
        status.textContent = "Network error while contacting the server.";
    } finally {
        btn.disabled = false;
    }
}

async function checkUsdtNow() {
    if (!usdtOrderId) return;
    const btn = document.getElementById("btn-usdt-check");
    btn.disabled = true;
    document.getElementById("usdt-status").textContent = "Checking the blockchain…";
    try {
        const res = await fetch(`/api/payments/usdt/orders/${usdtOrderId}/check`, { method: "POST" });
        const order = await res.json().catch(() => ({}));
        if (order.status === "completed") {
            closeUsdtModal();
            alert("Payment confirmed. Your package is now active.");
            await fetchCurrentUser();
            await loadPackages();
            await fetchBots(true);
        } else if (order.status === "pending") {
            document.getElementById("usdt-status").textContent = "Transfer found. Waiting for admin approval.";
        } else {
            document.getElementById("usdt-status").textContent = "No matching transfer yet. Send the exact amount, then try again.";
        }
    } catch (err) {
        console.error(err);
    } finally {
        btn.disabled = false;
    }
}

async function saveUsdtSettings() {
    const btn = document.getElementById("btn-save-usdt");
    const payload = {
        usdt_enabled: document.getElementById("admin-usdt-enabled").checked,
        binance_pay_id: document.getElementById("admin-binance-pay-id").value.trim(),
        usdt_network: document.getElementById("admin-usdt-network").value.trim() || "Binance Pay",
        usdt_address: document.getElementById("admin-usdt-address").value.trim(),
        usdt_bep20_address: document.getElementById("admin-usdt-bep20-address").value.trim(),
        usdt_network_type: document.getElementById("admin-usdt-network-type").value,
        usdt_auto_approve: document.getElementById("admin-usdt-auto").checked,
    };
    const key = document.getElementById("admin-binance-key").value.trim();
    const secret = document.getElementById("admin-binance-secret").value.trim();
    if (key) payload.binance_api_key = key;
    if (secret) payload.binance_api_secret = secret;

    btn.disabled = true;
    try {
        const res = await fetch("/api/admin/settings", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        if (res.ok) {
            document.getElementById("admin-binance-key").value = "";
            document.getElementById("admin-binance-secret").value = "";
            alert("USDT settings saved.");
            fetchAdminData();
        } else {
            alert("Failed to save USDT settings.");
        }
    } catch (err) {
        console.error(err);
    } finally {
        btn.disabled = false;
    }
}

async function submitUsdtTxid() {
    if (!usdtOrderId) return;
    const field = document.getElementById("usdt-txid");
    const btn = document.getElementById("btn-usdt-txid");
    const status = document.getElementById("usdt-status");
    const txid = field.value.trim();

    if (!/^[0-9a-fA-F]{64}$/.test(txid)) {
        status.textContent = "A TRON transaction hash is 64 characters. Copy it from your wallet.";
        return;
    }

    btn.disabled = true;
    status.textContent = "Verifying the transfer on-chain…";
    try {
        const res = await fetch(`/api/payments/usdt/orders/${usdtOrderId}/txid`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ txid }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            status.textContent = data.detail || "This transaction could not be verified.";
            return;
        }
        closeUsdtModal();
        alert("Payment confirmed. Your package is now active.");
        await fetchCurrentUser();
        await loadPackages();
        await fetchBots(true);
    } catch (err) {
        console.error(err);
        status.textContent = "Network error while verifying the transaction.";
    } finally {
        btn.disabled = false;
    }
}

async function cancelUsdtOrder() {
    if (!usdtOrderId) return;
    if (!confirm("Cancel this payment order? You can start a new one right away.")) return;
    try {
        await fetch(`/api/payments/usdt/orders/${usdtOrderId}/cancel`, { method: "POST" });
    } catch (err) {
        console.error(err);
    }
    closeUsdtModal();
    await loadPackages();
}

async function testBinanceKeys() {
    const btn = document.getElementById("btn-test-binance");
    const out = document.getElementById("binance-test-result");
    btn.disabled = true;
    out.style.color = "var(--text-muted)";
    out.textContent = "Contacting Binance…";
    try {
        const res = await fetch("/api/admin/usdt/test-binance", { method: "POST" });
        const data = await res.json();
        out.style.color = data.ok ? "var(--success)" : "var(--danger)";
        out.textContent = data.message || (data.ok ? "Keys work." : "Test failed.");
    } catch (err) {
        console.error(err);
        out.style.color = "var(--danger)";
        out.textContent = "Network error while testing the keys.";
    } finally {
        btn.disabled = false;
    }
}
