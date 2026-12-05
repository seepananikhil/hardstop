let currentState = "SETUP";
let editingTighten = false;
let rulesDirty = false;
let ws = null;

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  const btn = document.getElementById("theme-toggle");
  if (btn) btn.textContent = theme === "light" ? "🌙 Dark" : "☀️ Light";
}

function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme") || "dark";
  const next = current === "light" ? "dark" : "light";
  localStorage.setItem("hardstop-theme", next);
  applyTheme(next);
}

applyTheme(localStorage.getItem("hardstop-theme") || "dark");

function openDrawer(tab = "rules") {
  document.getElementById("drawer-backdrop").classList.add("open");
  switchDrawerTab(tab);
}

function closeDrawer() {
  document.getElementById("drawer-backdrop").classList.remove("open");
}

function switchDrawerTab(tab) {
  const isRules = tab === "rules";
  document.getElementById("dtab-rules").classList.toggle("active", isRules);
  document.getElementById("dtab-broker").classList.toggle("active", !isRules);
  document.getElementById("pane-rules").style.display = isRules ? "block" : "none";
  document.getElementById("pane-broker").style.display = isRules ? "none" : "block";
}

function formatINR(val, decimals = 2) {
  const sign = val < 0 ? "-" : "";
  return `${sign}₹${Math.abs(val).toLocaleString("en-IN", { minimumFractionDigits: decimals, maximumFractionDigits: decimals })}`;
}

function setPill(id, cls, text, title = "") {
  const el = document.getElementById(id);
  el.className = `pill ${cls}`;
  if (title) el.title = title;
  el.innerHTML = `<span class="dot"></span><span>${text}</span>`;
}

function applyStatus(data) {
  currentState = data.state;
  const isConnected = Boolean(data.broker && data.broker.connected);

  // Top bar pills
  if (isConnected) {
    setPill("broker-pill", "live", "Kotak Neo: Live");
  } else {
    setPill("broker-pill", "warn", "Broker: Disconnected");
  }

  if (data.state === "LOCKED") {
    setPill("state-pill", "live", "ARMED & LOCKED", "Locked until 08:00 IST tomorrow");
  } else if (data.state === "BREACHED_LOCKED") {
    setPill("state-pill", "danger", "BREACHED_LOCKED", "Account locked until 08:00 IST tomorrow");
  } else {
    setPill("state-pill", "warn", "SETUP", "Rules editable until locked");
  }

  // Conditional Alert Strip (0px when healthy)
  const strip = document.getElementById("alert-strip");
  const stripText = document.getElementById("alert-strip-text");
  const stripBtn = document.getElementById("alert-strip-btn");
  const limit = Math.max(1, Number(data.rules.daily_loss_limit));
  const usedPct = data.current_mtm < 0 ? Math.min(100, (-data.current_mtm / limit) * 100) : 0;

  if (data.state === "BREACHED_LOCKED") {
    strip.className = "alert-strip show crimson";
    stripText.textContent = `🛑 HARD STOP TRIGGERED: All positions squared off. Account locked until 08:00 IST (${data.breach_reason || "Limit breached"}).`;
    stripBtn.style.display = "none";
  } else if (!isConnected) {
    strip.className = "alert-strip show amber";
    stripText.textContent = "⚠️ Broker disconnected. Connect Kotak Neo to monitor live positions.";
    stripBtn.style.display = "inline-flex";
  } else if (usedPct >= 50) {
    strip.className = `alert-strip show ${usedPct >= 80 ? "crimson" : "amber"}`;
    stripText.textContent = `⚠️ ${usedPct.toFixed(0)}% of Daily Loss Limit consumed (${formatINR(data.remaining_daily_risk)} buffer left).`;
    stripBtn.style.display = "none";
  } else {
    strip.className = "alert-strip";
  }

  // Pre-fill saved non-secret account details & show saved placeholders for secrets
  if (data.saved_config) {
    const sc = data.saved_config;
    const fillIfIdle = (id, val) => {
      const el = document.getElementById(id);
      if (el && !el.value && document.activeElement !== el && val) el.value = val;
    };
    fillIfIdle("consumer_key", sc.consumer_key);
    fillIfIdle("kotak_mobile", sc.mobile);
    fillIfIdle("kotak_ucc", sc.ucc);
    fillIfIdle("tg_chat", sc.telegram_chat_id);
    if (sc.has_mpin) document.getElementById("kotak_mpin").placeholder = "•••••• (saved)";
    if (sc.has_totp_secret) document.getElementById("kotak_totp").placeholder = "•••••••• (saved)";
    if (sc.has_telegram_token) document.getElementById("tg_token").placeholder = "•••••••• (saved)";
  }

  // Hero KPI 1: Live Day MTM
  const mtmEl = document.getElementById("kpi-mtm");
  mtmEl.textContent = formatINR(data.current_mtm);
  mtmEl.className = `kpi-val mono ${data.current_mtm >= 0 ? "green" : "red"}`;
  document.getElementById("kpi-realized").textContent = `Realized: ${formatINR(data.realized_pnl || 0, 0)}`;
  document.getElementById("kpi-unrealized").textContent = `Unrealized: ${formatINR(data.unrealized_pnl || 0, 0)}`;

  // Hero KPI 2: Daily Loss Buffer
  document.getElementById("kpi-buffer").textContent = formatINR(data.remaining_daily_risk);
  document.getElementById("kpi-buffer-sub").textContent = `${usedPct.toFixed(0)}% used of ₹${limit.toLocaleString("en-IN")}`;
  const remPct = Math.max(0, Math.min(100, (data.remaining_daily_risk / limit) * 100));
  const bar = document.getElementById("kpi-buffer-bar");
  bar.style.width = `${remPct}%`;
  bar.style.background = remPct <= 20 ? "var(--red)" : remPct <= 50 ? "var(--amber)" : "var(--green)";

  // Hero KPI 3: Trades Used + Slot Pills
  const maxTrades = Math.max(1, Number(data.rules.max_trades_per_day));
  document.getElementById("kpi-trades").textContent = `${data.trades_used} / ${maxTrades}`;
  document.getElementById("kpi-trades-sub").textContent = `${data.trades_remaining} remaining today`;
  const slotsEl = document.getElementById("kpi-slots");
  let slotsHtml = "";
  const showSlots = Math.min(maxTrades, 8);
  for (let i = 0; i < showSlots; i++) {
    const used = i < data.trades_used;
    const maxed = data.trades_used >= maxTrades && used;
    slotsHtml += `<div class="slot-box mono ${maxed ? "maxed" : used ? "used" : ""}">${i + 1}</div>`;
  }
  slotsEl.innerHTML = slotsHtml;

  // Hero KPI 4: Risk Guardrails
  const triggerEvents = (data.events || []).filter((e) =>
    ["PER_LOT_SL_TRIGGERED", "AVERAGING_DOWN_BLOCKED", "MAX_LOTS_EXCEEDED", "HARD_STOP_EXECUTED", "POST_BREACH_GUARD"].includes(e.event_type)
  );
  const trigEl = document.getElementById("kpi-triggers");
  trigEl.textContent = `${triggerEvents.length} Trigger${triggerEvents.length === 1 ? "" : "s"}`;
  trigEl.className = `kpi-val mono ${triggerEvents.length > 0 ? "red" : ""}`;
  document.getElementById("kpi-guard-sub").textContent =
    `SL: ₹${Number(data.rules.sl_per_lot).toLocaleString("en-IN")}/lot • Max ${data.rules.max_lots_per_trade || 1}L/trade`;

  // Drawer Rules Form vs Read-Only Receipt
  const balEl = document.getElementById("rules-balance");
  if (balEl) {
    balEl.textContent = data.account_balance != null ? formatINR(data.account_balance) : "Connect broker to fetch";
  }
  const isLocked = data.state !== "SETUP";
  const nowIst = new Date(new Date().toLocaleString("en-US", { timeZone: "Asia/Kolkata" }));
  const mins = nowIst.getHours() * 60 + nowIst.getMinutes();
  const inMarketHours = mins >= (9 * 60 + 15) && mins <= (15 * 60 + 30);
  const marketEditBlocked = data.state === "BREACHED_LOCKED" || (data.state === "LOCKED" && data.rules.auto_lock_at_open && inMarketHours);

  if (marketEditBlocked || data.state === "SETUP") {
    editingTighten = false;
  }

  document.getElementById("locked-receipt").style.display = isLocked && !editingTighten ? "block" : "none";
  document.getElementById("rules-form").style.display = !isLocked || editingTighten ? "block" : "none";

  const editBtn = document.getElementById("btn-edit-tighten");
  if (editBtn) {
    editBtn.style.display = data.state === "LOCKED" && !marketEditBlocked ? "inline-flex" : "none";
  }

  if (isLocked) {
    document.getElementById("rec-sl").textContent = `₹${Number(data.rules.sl_per_lot).toLocaleString("en-IN")}`;
    document.getElementById("rec-dll").textContent = `₹${Number(data.rules.daily_loss_limit).toLocaleString("en-IN")}`;
    document.getElementById("rec-max").textContent = String(data.rules.max_trades_per_day);
    document.getElementById("rec-lots").textContent = String(data.rules.max_lots_per_trade || 1);
    document.getElementById("rec-auto").textContent = data.rules.auto_lock_at_open ? "ON" : "OFF";
    document.getElementById("rec-avg").textContent = data.rules.block_averaging_down ? "ON" : "OFF";
    const noteEl = document.getElementById("rec-note");
    if (noteEl) {
      noteEl.textContent = marketEditBlocked
        ? "🔒 Market-hours edit lock is active. No edits permitted until 15:30 IST / 08:00 IST tomorrow."
        : "Tighten-only mode available (can lower limits, never increase or reset).";
    }
  }

  if ((!isLocked || editingTighten) && !rulesDirty) {
    ["sl_per_lot", "daily_loss_limit", "max_trades_per_day", "max_lots_per_trade", "auto_lock_at_open", "block_averaging_down"].forEach((id) => {
      const el = document.getElementById(id);
      if (!el || document.activeElement === el) return;
      if (el.type === "checkbox") el.checked = Boolean(data.rules[id]);
      else el.value = data.rules[id];
    });
    document.getElementById("btn-lock-rules").style.display = isLocked ? "none" : "inline-flex";
  }

  // Open Positions Panel
  const posList = data.positions || [];
  document.getElementById("pos-count").textContent = `${posList.length} open`;
  const posContainer = document.getElementById("positions-container");
  if (posList.length === 0) {
    posContainer.innerHTML = `
      <div class="empty-state">
        <span class="ico">📊</span>
        <strong>No Open Positions</strong>
        <span>Live option positions and per-lot SL buffers will appear here once connected.</span>
      </div>`;
  } else {
    const rows = posList.map((p) => {
      const slMax = Math.max(1, p.allowed_sl);
      const slUsed = p.unrealized_pnl < 0 ? Math.min(100, (-p.unrealized_pnl / slMax) * 100) : 0;
      const slLeftPct = Math.max(0, 100 - slUsed);
      const slColor = slLeftPct <= 25 ? "var(--red)" : slLeftPct <= 50 ? "var(--amber)" : "var(--green)";
      return `
        <tr>
          <td><strong>${p.symbol}</strong></td>
          <td class="mono">${p.num_lots}L (${p.quantity})</td>
          <td class="mono">₹${p.avg_price.toFixed(2)}</td>
          <td class="mono">₹${p.ltp.toFixed(2)}</td>
          <td class="mono ${p.unrealized_pnl >= 0 ? "green" : "red"}">${formatINR(p.unrealized_pnl)}</td>
          <td class="mono">
            -₹${p.allowed_sl.toLocaleString("en-IN")}
            <span class="sl-mini-track"><span class="sl-mini-fill" style="width:${slLeftPct}%; background:${slColor}; display:block;"></span></span>
          </td>
          <td>
            <button type="button" class="btn" style="padding:3px 9px; font-size:0.72rem; background:rgba(239,68,68,0.16); color:var(--red); border:1px solid rgba(239,68,68,0.35);" onclick="exitPosition('${p.symbol}')">Exit</button>
          </td>
        </tr>`;
    }).join("");
    posContainer.innerHTML = `
      <table>
        <thead><tr><th>Contract</th><th>Lots</th><th>Avg</th><th>LTP</th><th>Live P&amp;L</th><th>SL Buffer</th><th>Action</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>`;
  }

  // Audit Log Feed
  const feedEl = document.getElementById("audit-feed");
  if (!data.events || data.events.length === 0) {
    feedEl.innerHTML = `
      <div class="empty-state">
        <span class="ico">🛡️</span>
        <strong>Guardian Ready</strong>
        <span>Rule locks, SL triggers, and enforcement events will stream here.</span>
      </div>`;
  } else {
    feedEl.innerHTML = data.events.map((e) => {
      let cls = "";
      if (["PER_LOT_SL_TRIGGERED", "AVERAGING_DOWN_BLOCKED", "HARD_STOP_EXECUTED", "BREACHED_LOCKED", "POST_BREACH_GUARD"].includes(e.event_type)) {
        cls = "sl";
      } else if (e.event_type === "SESSION_LOCKED") {
        cls = "lock";
      }
      const sym = e.symbol ? `<strong>${e.symbol}</strong> • ` : "";
      return `
        <div class="audit-item">
          <span class="audit-time mono">${(e.created_at || "").slice(11, 19)}</span>
          <span class="evt-tag ${cls}">${e.event_type}</span>
          <span style="color:var(--text); line-height:1.4;">${sym}${e.details}</span>
        </div>`;
    }).join("");
  }
}

async function connectBroker() {
  const msg = document.getElementById("conn-msg");
  msg.style.color = "var(--muted)";
  msg.textContent = "Connecting to Kotak Neo...";
  try {
    const totpVal = document.getElementById("kotak_totp").value.trim();
    const isSixDigit = /^\d{6}$/.test(totpVal);
    const payload = {
      broker: "kotak_neo",
      consumer_key: document.getElementById("consumer_key").value,
      mobile: document.getElementById("kotak_mobile").value,
      ucc: document.getElementById("kotak_ucc").value,
      mpin: document.getElementById("kotak_mpin").value,
      totp: isSixDigit ? totpVal : "",
      totp_secret: isSixDigit ? "" : totpVal,
    };
    const res = await fetch("/api/broker/connect", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const body = await res.json();
    if (res.ok) {
      msg.style.color = "var(--green)";
      msg.textContent = "Connected to Kotak Neo!";
      await function getWeeklyExpiries(sym) {
  const targetDay = sym === "SENSEX" ? 4 : 2;
  const now = new Date();
  const ist = new Date(now.getTime() + now.getTimezoneOffset() * 60000 + 19800000);
  const pastClose = ist.getHours() > 15 || (ist.getHours() === 15 && ist.getMinutes() >= 30);
  const out = [];
  for (let i = 0; i < 4; i++) {
    const d = new Date(ist);
    const diff = ((targetDay - d.getDay() + 7) % 7) + i * 7;
    d.setDate(d.getDate() + (diff === 0 && pastClose ? 7 : diff));
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
}

function initQuickScalp() {
  const sym = document.getElementById("qs_index").value;
  document.getElementById("qs_strike").value = sym === "SENSEX" ? 82000 : 25250;
  const sel = document.getElementById("qs_expiry");
  sel.innerHTML = getWeeklyExpiries(sym).map((e) => `<option value="${e}">${e}</option>`).join("");
}

function stepQsStrike(dir) {
  const sym = document.getElementById("qs_index").value;
  const step = sym === "SENSEX" ? 100 : 50;
  const el = document.getElementById("qs_strike");
  el.value = Number(el.value || 0) + dir * step;
}

async function submitQuickScalp(opt) {
  const msg = document.getElementById("qs_msg");
  msg.style.color = "var(--muted)";
  msg.textContent = `Sending BUY ${opt}...`;
  try {
    const res = await fetch("/api/trade/quick-scalp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        index: document.getElementById("qs_index").value,
        expiry: document.getElementById("qs_expiry").value,
        strike: Number(document.getElementById("qs_strike").value),
        option_type: opt,
        lots: Number(document.getElementById("qs_lots").value),
        side: "BUY",
      }),
    });
    const body = await res.json();
    msg.style.color = res.ok ? "var(--green)" : "var(--red)";
    msg.textContent = res.ok ? `Placed ${body.symbol}` : body.detail;
    await fetchStatus();
  } catch (err) {
    msg.style.color = "var(--red)";
    msg.textContent = err.message;
  }
}

initQuickScalp();
fetchStatus();
      setTimeout(closeDrawer, 450);
    } else {
      msg.style.color = "var(--red)";
      msg.textContent = `Error: ${body.detail || "Connection failed"}`;
    }
  } catch (err) {
    msg.style.color = "var(--red)";
    msg.textContent = `Error: ${err.message}`;
  }
}

async function sendTestPing() {
  const msg = document.getElementById("tg-msg") || document.getElementById("conn-msg");
  msg.style.color = "var(--muted)";
  msg.textContent = "Sending Telegram ping...";
  const res = await fetch("/api/telegram/test", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      bot_token: document.getElementById("tg_token").value,
      chat_id: document.getElementById("tg_chat").value,
    }),
  });
  const body = await res.json();
  msg.style.color = res.ok ? "var(--green)" : "var(--red)";
  msg.textContent = res.ok ? "Telegram test ping sent!" : `Error: ${body.detail}`;
}

function openTightenEdit() {
  editingTighten = true;
  function getWeeklyExpiries(sym) {
  const targetDay = sym === "SENSEX" ? 4 : 2;
  const now = new Date();
  const ist = new Date(now.getTime() + now.getTimezoneOffset() * 60000 + 19800000);
  const pastClose = ist.getHours() > 15 || (ist.getHours() === 15 && ist.getMinutes() >= 30);
  const out = [];
  for (let i = 0; i < 4; i++) {
    const d = new Date(ist);
    const diff = ((targetDay - d.getDay() + 7) % 7) + i * 7;
    d.setDate(d.getDate() + (diff === 0 && pastClose ? 7 : diff));
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
}

function initQuickScalp() {
  const sym = document.getElementById("qs_index").value;
  document.getElementById("qs_strike").value = sym === "SENSEX" ? 82000 : 25250;
  const sel = document.getElementById("qs_expiry");
  sel.innerHTML = getWeeklyExpiries(sym).map((e) => `<option value="${e}">${e}</option>`).join("");
}

function stepQsStrike(dir) {
  const sym = document.getElementById("qs_index").value;
  const step = sym === "SENSEX" ? 100 : 50;
  const el = document.getElementById("qs_strike");
  el.value = Number(el.value || 0) + dir * step;
}

async function submitQuickScalp(opt) {
  const msg = document.getElementById("qs_msg");
  msg.style.color = "var(--muted)";
  msg.textContent = `Sending BUY ${opt}...`;
  try {
    const res = await fetch("/api/trade/quick-scalp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        index: document.getElementById("qs_index").value,
        expiry: document.getElementById("qs_expiry").value,
        strike: Number(document.getElementById("qs_strike").value),
        option_type: opt,
        lots: Number(document.getElementById("qs_lots").value),
        side: "BUY",
      }),
    });
    const body = await res.json();
    msg.style.color = res.ok ? "var(--green)" : "var(--red)";
    msg.textContent = res.ok ? `Placed ${body.symbol}` : body.detail;
    await fetchStatus();
  } catch (err) {
    msg.style.color = "var(--red)";
    msg.textContent = err.message;
  }
}

initQuickScalp();
fetchStatus();
}

function markRulesDirty() {
  rulesDirty = true;
}

function recalcSlPerLot() {
  rulesDirty = true;
  if (currentState !== "SETUP") return;
  const dll = Number(document.getElementById("daily_loss_limit").value);
  const trades = Math.max(1, Number(document.getElementById("max_trades_per_day").value));
  if (dll > 0 && trades > 0) {
    const sl = Math.max(100, Math.round(dll / trades / 10) * 10);
    document.getElementById("sl_per_lot").value = sl;
  }
}

async function saveRules() {
  const msg = document.getElementById("rules-msg");
  const payload = {
    sl_per_lot: Number(document.getElementById("sl_per_lot").value),
    daily_loss_limit: Number(document.getElementById("daily_loss_limit").value),
    max_trades_per_day: Number(document.getElementById("max_trades_per_day").value),
    max_lots_per_trade: Number(document.getElementById("max_lots_per_trade").value),
    auto_lock_at_open: document.getElementById("auto_lock_at_open").checked,
    block_averaging_down: document.getElementById("block_averaging_down").checked,
  };
  const res = await fetch("/api/rules", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const body = await res.json();
  if (res.ok) {
    editingTighten = false;
    rulesDirty = false;
    msg.style.color = "var(--green)";
    msg.textContent = "Rules saved.";
  } else {
    msg.style.color = "var(--red)";
    msg.textContent = `Blocked: ${body.detail}`;
  }
  await function getWeeklyExpiries(sym) {
  const targetDay = sym === "SENSEX" ? 4 : 2;
  const now = new Date();
  const ist = new Date(now.getTime() + now.getTimezoneOffset() * 60000 + 19800000);
  const pastClose = ist.getHours() > 15 || (ist.getHours() === 15 && ist.getMinutes() >= 30);
  const out = [];
  for (let i = 0; i < 4; i++) {
    const d = new Date(ist);
    const diff = ((targetDay - d.getDay() + 7) % 7) + i * 7;
    d.setDate(d.getDate() + (diff === 0 && pastClose ? 7 : diff));
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
}

function initQuickScalp() {
  const sym = document.getElementById("qs_index").value;
  document.getElementById("qs_strike").value = sym === "SENSEX" ? 82000 : 25250;
  const sel = document.getElementById("qs_expiry");
  sel.innerHTML = getWeeklyExpiries(sym).map((e) => `<option value="${e}">${e}</option>`).join("");
}

function stepQsStrike(dir) {
  const sym = document.getElementById("qs_index").value;
  const step = sym === "SENSEX" ? 100 : 50;
  const el = document.getElementById("qs_strike");
  el.value = Number(el.value || 0) + dir * step;
}

async function submitQuickScalp(opt) {
  const msg = document.getElementById("qs_msg");
  msg.style.color = "var(--muted)";
  msg.textContent = `Sending BUY ${opt}...`;
  try {
    const res = await fetch("/api/trade/quick-scalp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        index: document.getElementById("qs_index").value,
        expiry: document.getElementById("qs_expiry").value,
        strike: Number(document.getElementById("qs_strike").value),
        option_type: opt,
        lots: Number(document.getElementById("qs_lots").value),
        side: "BUY",
      }),
    });
    const body = await res.json();
    msg.style.color = res.ok ? "var(--green)" : "var(--red)";
    msg.textContent = res.ok ? `Placed ${body.symbol}` : body.detail;
    await fetchStatus();
  } catch (err) {
    msg.style.color = "var(--red)";
    msg.textContent = err.message;
  }
}

initQuickScalp();
fetchStatus();
}

async function lockRules() {
  await saveRules();
  const res = await fetch("/api/lock", { method: "POST" });
  const msg = document.getElementById("rules-msg");
  msg.textContent = res.ok ? "Rules locked for today!" : "Failed to lock rules.";
  await function getWeeklyExpiries(sym) {
  const targetDay = sym === "SENSEX" ? 4 : 2;
  const now = new Date();
  const ist = new Date(now.getTime() + now.getTimezoneOffset() * 60000 + 19800000);
  const pastClose = ist.getHours() > 15 || (ist.getHours() === 15 && ist.getMinutes() >= 30);
  const out = [];
  for (let i = 0; i < 4; i++) {
    const d = new Date(ist);
    const diff = ((targetDay - d.getDay() + 7) % 7) + i * 7;
    d.setDate(d.getDate() + (diff === 0 && pastClose ? 7 : diff));
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
}

function initQuickScalp() {
  const sym = document.getElementById("qs_index").value;
  document.getElementById("qs_strike").value = sym === "SENSEX" ? 82000 : 25250;
  const sel = document.getElementById("qs_expiry");
  sel.innerHTML = getWeeklyExpiries(sym).map((e) => `<option value="${e}">${e}</option>`).join("");
}

function stepQsStrike(dir) {
  const sym = document.getElementById("qs_index").value;
  const step = sym === "SENSEX" ? 100 : 50;
  const el = document.getElementById("qs_strike");
  el.value = Number(el.value || 0) + dir * step;
}

async function submitQuickScalp(opt) {
  const msg = document.getElementById("qs_msg");
  msg.style.color = "var(--muted)";
  msg.textContent = `Sending BUY ${opt}...`;
  try {
    const res = await fetch("/api/trade/quick-scalp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        index: document.getElementById("qs_index").value,
        expiry: document.getElementById("qs_expiry").value,
        strike: Number(document.getElementById("qs_strike").value),
        option_type: opt,
        lots: Number(document.getElementById("qs_lots").value),
        side: "BUY",
      }),
    });
    const body = await res.json();
    msg.style.color = res.ok ? "var(--green)" : "var(--red)";
    msg.textContent = res.ok ? `Placed ${body.symbol}` : body.detail;
    await fetchStatus();
  } catch (err) {
    msg.style.color = "var(--red)";
    msg.textContent = err.message;
  }
}

initQuickScalp();
fetchStatus();
}

async function autoSizeRules() {
  rulesDirty = false;
  const msg = document.getElementById("rules-msg");
  msg.style.color = "var(--muted)";
  msg.textContent = "Fetching broker balance...";
  const res = await fetch("/api/rules/auto-size", { method: "POST" });
  const body = await res.json();
  if (res.ok) {
    msg.style.color = "var(--green)";
    msg.textContent = `Auto-sized from balance (${formatINR(body.account_balance)}): 15% Daily Limit & 5% SL/Lot.`;
    await function getWeeklyExpiries(sym) {
  const targetDay = sym === "SENSEX" ? 4 : 2;
  const now = new Date();
  const ist = new Date(now.getTime() + now.getTimezoneOffset() * 60000 + 19800000);
  const pastClose = ist.getHours() > 15 || (ist.getHours() === 15 && ist.getMinutes() >= 30);
  const out = [];
  for (let i = 0; i < 4; i++) {
    const d = new Date(ist);
    const diff = ((targetDay - d.getDay() + 7) % 7) + i * 7;
    d.setDate(d.getDate() + (diff === 0 && pastClose ? 7 : diff));
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
}

function initQuickScalp() {
  const sym = document.getElementById("qs_index").value;
  document.getElementById("qs_strike").value = sym === "SENSEX" ? 82000 : 25250;
  const sel = document.getElementById("qs_expiry");
  sel.innerHTML = getWeeklyExpiries(sym).map((e) => `<option value="${e}">${e}</option>`).join("");
}

function stepQsStrike(dir) {
  const sym = document.getElementById("qs_index").value;
  const step = sym === "SENSEX" ? 100 : 50;
  const el = document.getElementById("qs_strike");
  el.value = Number(el.value || 0) + dir * step;
}

async function submitQuickScalp(opt) {
  const msg = document.getElementById("qs_msg");
  msg.style.color = "var(--muted)";
  msg.textContent = `Sending BUY ${opt}...`;
  try {
    const res = await fetch("/api/trade/quick-scalp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        index: document.getElementById("qs_index").value,
        expiry: document.getElementById("qs_expiry").value,
        strike: Number(document.getElementById("qs_strike").value),
        option_type: opt,
        lots: Number(document.getElementById("qs_lots").value),
        side: "BUY",
      }),
    });
    const body = await res.json();
    msg.style.color = res.ok ? "var(--green)" : "var(--red)";
    msg.textContent = res.ok ? `Placed ${body.symbol}` : body.detail;
    await fetchStatus();
  } catch (err) {
    msg.style.color = "var(--red)";
    msg.textContent = err.message;
  }
}

initQuickScalp();
fetchStatus();
  } else {
    msg.style.color = "var(--red)";
    msg.textContent = body.detail || "Could not auto-size.";
  }
}

function openTradeModal() {
  document.getElementById("ord-msg").textContent = "";
  document.getElementById("trade-backdrop").classList.add("open");
}

function closeTradeModal() {
  document.getElementById("trade-backdrop").classList.remove("open");
}

async function submitTradeOrder(side) {
  const msg = document.getElementById("ord-msg");
  msg.style.color = "var(--muted)";
  msg.textContent = `Sending ${side} order...`;
  try {
    const payload = {
      symbol: document.getElementById("ord_symbol").value.trim().toUpperCase(),
      side,
      quantity: Number(document.getElementById("ord_qty").value),
      lot_size: Number(document.getElementById("ord_lot_size").value),
      order_type: document.getElementById("ord_type").value,
      price: Number(document.getElementById("ord_price").value || 0),
    };
    const res = await fetch("/api/trade/order", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const body = await res.json();
    if (res.ok) {
      msg.style.color = "var(--green)";
      msg.textContent = `Order placed (${body.order_id || "OK"})`;
      await function getWeeklyExpiries(sym) {
  const targetDay = sym === "SENSEX" ? 4 : 2;
  const now = new Date();
  const ist = new Date(now.getTime() + now.getTimezoneOffset() * 60000 + 19800000);
  const pastClose = ist.getHours() > 15 || (ist.getHours() === 15 && ist.getMinutes() >= 30);
  const out = [];
  for (let i = 0; i < 4; i++) {
    const d = new Date(ist);
    const diff = ((targetDay - d.getDay() + 7) % 7) + i * 7;
    d.setDate(d.getDate() + (diff === 0 && pastClose ? 7 : diff));
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
}

function initQuickScalp() {
  const sym = document.getElementById("qs_index").value;
  document.getElementById("qs_strike").value = sym === "SENSEX" ? 82000 : 25250;
  const sel = document.getElementById("qs_expiry");
  sel.innerHTML = getWeeklyExpiries(sym).map((e) => `<option value="${e}">${e}</option>`).join("");
}

function stepQsStrike(dir) {
  const sym = document.getElementById("qs_index").value;
  const step = sym === "SENSEX" ? 100 : 50;
  const el = document.getElementById("qs_strike");
  el.value = Number(el.value || 0) + dir * step;
}

async function submitQuickScalp(opt) {
  const msg = document.getElementById("qs_msg");
  msg.style.color = "var(--muted)";
  msg.textContent = `Sending BUY ${opt}...`;
  try {
    const res = await fetch("/api/trade/quick-scalp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        index: document.getElementById("qs_index").value,
        expiry: document.getElementById("qs_expiry").value,
        strike: Number(document.getElementById("qs_strike").value),
        option_type: opt,
        lots: Number(document.getElementById("qs_lots").value),
        side: "BUY",
      }),
    });
    const body = await res.json();
    msg.style.color = res.ok ? "var(--green)" : "var(--red)";
    msg.textContent = res.ok ? `Placed ${body.symbol}` : body.detail;
    await fetchStatus();
  } catch (err) {
    msg.style.color = "var(--red)";
    msg.textContent = err.message;
  }
}

initQuickScalp();
fetchStatus();
      setTimeout(closeTradeModal, 500);
    } else {
      msg.style.color = "var(--red)";
      msg.textContent = `Blocked: ${body.detail}`;
    }
  } catch (err) {
    msg.style.color = "var(--red)";
    msg.textContent = `Error: ${err.message}`;
  }
}

async function exitPosition(symbol) {
  await fetch("/api/trade/exit", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ symbol }),
  });
  await function getWeeklyExpiries(sym) {
  const targetDay = sym === "SENSEX" ? 4 : 2;
  const now = new Date();
  const ist = new Date(now.getTime() + now.getTimezoneOffset() * 60000 + 19800000);
  const pastClose = ist.getHours() > 15 || (ist.getHours() === 15 && ist.getMinutes() >= 30);
  const out = [];
  for (let i = 0; i < 4; i++) {
    const d = new Date(ist);
    const diff = ((targetDay - d.getDay() + 7) % 7) + i * 7;
    d.setDate(d.getDate() + (diff === 0 && pastClose ? 7 : diff));
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
}

function initQuickScalp() {
  const sym = document.getElementById("qs_index").value;
  document.getElementById("qs_strike").value = sym === "SENSEX" ? 82000 : 25250;
  const sel = document.getElementById("qs_expiry");
  sel.innerHTML = getWeeklyExpiries(sym).map((e) => `<option value="${e}">${e}</option>`).join("");
}

function stepQsStrike(dir) {
  const sym = document.getElementById("qs_index").value;
  const step = sym === "SENSEX" ? 100 : 50;
  const el = document.getElementById("qs_strike");
  el.value = Number(el.value || 0) + dir * step;
}

async function submitQuickScalp(opt) {
  const msg = document.getElementById("qs_msg");
  msg.style.color = "var(--muted)";
  msg.textContent = `Sending BUY ${opt}...`;
  try {
    const res = await fetch("/api/trade/quick-scalp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        index: document.getElementById("qs_index").value,
        expiry: document.getElementById("qs_expiry").value,
        strike: Number(document.getElementById("qs_strike").value),
        option_type: opt,
        lots: Number(document.getElementById("qs_lots").value),
        side: "BUY",
      }),
    });
    const body = await res.json();
    msg.style.color = res.ok ? "var(--green)" : "var(--red)";
    msg.textContent = res.ok ? `Placed ${body.symbol}` : body.detail;
    await fetchStatus();
  } catch (err) {
    msg.style.color = "var(--red)";
    msg.textContent = err.message;
  }
}

initQuickScalp();
fetchStatus();
}

async function fetchStatus() {
  try {
    const res = await fetch("/api/status");
    if (res.ok) applyStatus(await res.json());
  } catch (e) {
    console.error(e);
  }
}

function connectWebSocket() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.onmessage = (evt) => {
    try {
      applyStatus(JSON.parse(evt.data));
    } catch (e) {}
  };
  ws.onclose = () => {
    setTimeout(connectWebSocket, 2000);
  };
}

function getWeeklyExpiries(sym) {
  const targetDay = sym === "SENSEX" ? 4 : 2;
  const now = new Date();
  const ist = new Date(now.getTime() + now.getTimezoneOffset() * 60000 + 19800000);
  const pastClose = ist.getHours() > 15 || (ist.getHours() === 15 && ist.getMinutes() >= 30);
  const out = [];
  for (let i = 0; i < 4; i++) {
    const d = new Date(ist);
    const diff = ((targetDay - d.getDay() + 7) % 7) + i * 7;
    d.setDate(d.getDate() + (diff === 0 && pastClose ? 7 : diff));
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
}

function initQuickScalp() {
  const sym = document.getElementById("qs_index").value;
  document.getElementById("qs_strike").value = sym === "SENSEX" ? 82000 : 25250;
  const sel = document.getElementById("qs_expiry");
  sel.innerHTML = getWeeklyExpiries(sym).map((e) => `<option value="${e}">${e}</option>`).join("");
}

function stepQsStrike(dir) {
  const sym = document.getElementById("qs_index").value;
  const step = sym === "SENSEX" ? 100 : 50;
  const el = document.getElementById("qs_strike");
  el.value = Number(el.value || 0) + dir * step;
}

async function submitQuickScalp(opt) {
  const msg = document.getElementById("qs_msg");
  msg.style.color = "var(--muted)";
  msg.textContent = `Sending BUY ${opt}...`;
  try {
    const res = await fetch("/api/trade/quick-scalp", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        index: document.getElementById("qs_index").value,
        expiry: document.getElementById("qs_expiry").value,
        strike: Number(document.getElementById("qs_strike").value),
        option_type: opt,
        lots: Number(document.getElementById("qs_lots").value),
        side: "BUY",
      }),
    });
    const body = await res.json();
    msg.style.color = res.ok ? "var(--green)" : "var(--red)";
    msg.textContent = res.ok ? `Placed ${body.symbol}` : body.detail;
    await fetchStatus();
  } catch (err) {
    msg.style.color = "var(--red)";
    msg.textContent = err.message;
  }
}

initQuickScalp();
fetchStatus();
connectWebSocket();
setInterval(fetchStatus, 2000);
