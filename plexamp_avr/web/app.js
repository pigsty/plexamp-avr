"use strict";

const ZONE_NAMES = { z1: "Main zone", z2: "Zone 2", z3: "Zone 3" };
const state = { zone: "z1", status: null, socketOpen: false, inputs: [], inputAliases: {}, inputTags: {}, draggingVolume: false, idleDeadline: null };
const COMMAND_TIMEOUT_MS = 8000;
const COMMAND_FEEDBACK_MS = 2500;
const commandFeedback = new Map();
let commandSequence = 0;
let lastCommandOutcome = null;
const $ = (id) => document.getElementById(id);
const INPUT_HISTORY_KEY = "plexamp-avr-recent-inputs";
let recentInputs = [];
try {
  const saved = JSON.parse(sessionStorage.getItem(INPUT_HISTORY_KEY) || "[]");
  if (!Array.isArray(saved) || !saved.every((input) => typeof input === "string" && input)) {
    throw new Error("Invalid input history");
  }
  recentInputs = [...new Set(saved)].slice(0, 4);
} catch (error) {
  console.warn("Could not load session input shortcuts", error);
}

function rememberInput(input) {
  recentInputs = [input, ...recentInputs.filter((name) => name !== input)].slice(0, 4);
  try {
    sessionStorage.setItem(INPUT_HISTORY_KEY, JSON.stringify(recentInputs));
  } catch (error) {
    console.warn("Could not save session input shortcuts; history will reset on reload", error);
  }
  renderInputShortcuts(currentZone(), Boolean(state.socketOpen && state.status && state.status.connected));
}

function inputLabel(name) {
  const alias = state.inputAliases[name];
  return alias && alias !== name ? `${name} (${alias})` : name;
}

function currentZone() {
  return (state.status && state.status.zones && state.status.zones[state.zone]) || {};
}

function commandKey(zone, action) {
  return `${zone}:${action}`;
}

function commandPending(zone, action) {
  const entry = commandFeedback.get(commandKey(zone, action));
  return Boolean(entry && !entry.confirmed && !entry.failed);
}

function commandLabel(action, body) {
  if (action === "power") return `Power ${body.power}`;
  if (action === "input") return `Input ${body.input}`;
  if (action === "mute") return `Mute ${body.muted ? "on" : "off"}`;
  if (action === "volume") return "Volume";
  if (action === "sound-mode") return `Sound mode ${body.mode}`;
  return action;
}

function commandValue(action, zone) {
  if (action === "mute") return zone.muted;
  if (action === "sound-mode") return zone.sound_mode;
  return zone[action];
}

function commandReached(entry, zone) {
  const value = commandValue(entry.action, zone);
  if (entry.action === "volume" && (entry.body.volume === "up" || entry.body.volume === "down")) {
    if (!Number.isFinite(entry.initial) || !Number.isFinite(value)) return false;
    if (Number.isFinite(entry.target)) return value === entry.target;
    return entry.body.volume === "up" ? value > entry.initial : value < entry.initial;
  }
  return value !== entry.initial && value === entry.target;
}

function finishCommand(entry) {
  clearTimeout(entry.timeout);
  entry.confirmed = true;
  entry.failed = false;
  if (!lastCommandOutcome || entry.sequence >= lastCommandOutcome.sequence) {
    lastCommandOutcome = null;
  }
  entry.timeout = setTimeout(() => {
    if (commandFeedback.get(entry.key) === entry) {
      commandFeedback.delete(entry.key);
      render();
    }
  }, COMMAND_FEEDBACK_MS);
  render();
}

function failCommand(entry, message) {
  clearTimeout(entry.timeout);
  entry.failed = true;
  if (!lastCommandOutcome || entry.sequence >= lastCommandOutcome.sequence) {
    lastCommandOutcome = {
      sequence: entry.sequence,
      message: `${entry.label}: ${message}`,
    };
  }
  entry.timeout = setTimeout(() => {
    if (commandFeedback.get(entry.key) === entry) {
      commandFeedback.delete(entry.key);
      render();
    }
  }, COMMAND_FEEDBACK_MS * 2);
  render();
}

function confirmCommands(zones) {
  for (const entry of commandFeedback.values()) {
    if (entry.confirmed || entry.failed) continue;
    const zone = zones && zones[entry.zone];
    entry.observed = Boolean(zone && commandReached(entry, zone));
    if (entry.acknowledged && entry.observed) finishCommand(entry);
  }
}

function volumeFromCommand(command, zone) {
  const prefix = zone === "z1" ? "MV" : zone.toUpperCase();
  if (!command.startsWith(prefix)) return null;
  const value = command.slice(prefix.length);
  if (!/^\d{2,3}$/.test(value)) return null;
  return Number(value.slice(0, 2)) + (value.length === 3 ? Number(value[2]) / 10 : 0);
}

function formatVolume(volume) {
  if (volume === null || volume === undefined) return "–";
  const db = volume - 80;
  return `${volume} (${db > 0 ? "+" : ""}${db} dB)`;
}

function renderInputs(zone) {
  const select = $("input");
  const options = [...state.inputs];
  if (state.zone !== "z1" && !options.includes("SOURCE")) options.unshift("SOURCE");
  if (zone.input && !options.includes(zone.input)) options.push(zone.input);
  if (!zone.input) options.unshift("");
  const current = [...select.options].map((option) => `${option.value}=${option.textContent}`);
  const desired = options.map((name) => `${name}=${name ? inputLabel(name) : "—"}`);
  if (current.join("\n") !== desired.join("\n")) {
    select.replaceChildren(...options.map((name) => new Option(name ? inputLabel(name) : "—", name)));
  }
  select.value = zone.input || "";
}

function renderInputShortcuts(zone, avrConnected) {
  const shortcuts = recentInputs.filter((name) => state.zone !== "z1" || name !== "SOURCE");
  const container = $("input-shortcuts");
  container.hidden = shortcuts.length === 0;
  container.replaceChildren(...shortcuts.map((inputName) => {
    const alias = state.inputAliases[inputName] || inputName;
    const button = document.createElement("button");
    const label = document.createElement("span");
    button.type = "button";
    button.className = "input-shortcut";
    button.dataset.input = inputName;
    button.title = alias;
    button.disabled = !avrConnected;
    button.setAttribute("aria-label", alias);
    button.setAttribute("aria-pressed", String(zone.input === inputName));
    label.className = "input-shortcut-label";
    label.textContent = alias;
    button.append(label);
    return button;
  }));
}

function renderPlayback() {
  const playback = state.socketOpen && state.status ? state.status.playback : null;
  const name = playback && playback.state || "unknown";
  $("playback-state").textContent = !state.socketOpen ? "Offline" : name[0].toUpperCase() + name.slice(1);
  const timer = $("idle-timer");
  if (!playback || state.idleDeadline === null) {
    timer.textContent = !state.socketOpen ? "Idle timer unavailable" : "Idle timer inactive";
    return;
  }
  const remaining = Math.max(0, Math.ceil((state.idleDeadline - performance.now()) / 1000));
  let seconds = $("idle-seconds");
  if (!seconds) {
    seconds = document.createElement("span");
    seconds.id = "idle-seconds";
    seconds.className = "idle-seconds";
    timer.replaceChildren("Idle timer ", seconds, "s remaining…");
  }
  seconds.style.minWidth = `${Math.max(4, parseInt(seconds.style.minWidth, 10) || 0, String(remaining).length)}ch`;
  seconds.textContent = String(remaining);
}

function render() {
  renderPlayback();
  renderSavedVolumes();
  renderFavoriteWebhooks();
  const avrConnected = Boolean(state.socketOpen && state.status && state.status.connected);
  const connection = $("connection");
  $("connection-label").textContent = !state.socketOpen ? "Server offline" : avrConnected ? "AVR connected" : "AVR disconnected";
  const commandError = $("connection-error");
  const failureMessage = lastCommandOutcome && lastCommandOutcome.message;
  commandError.textContent = failureMessage || "";
  commandError.title = failureMessage || "";
  commandError.hidden = !failureMessage;
  connection.classList.toggle("command-failed", Boolean(avrConnected && failureMessage));
  connection.classList.toggle("ok", avrConnected);

  const zone = currentZone();
  $("zone-name").textContent = ZONE_NAMES[state.zone];
  const on = zone.power === "on";
  $("power-state").textContent = on ? "On" : zone.power === "off" ? "Off" : "Unknown";
  $("power").textContent = on ? "Turn off" : "Turn on";
  $("power").classList.toggle("command-pending", commandPending(state.zone, "power"));
  renderInputs(zone);
  renderInputShortcuts(zone, avrConnected);
  $("input").classList.toggle("command-pending", commandPending(state.zone, "input"));

  const slider = $("volume");
  const volumeKnown = Number.isFinite(zone.volume);
  $("volume-controls").classList.toggle("command-pending", commandPending(state.zone, "volume"));
  slider.step = state.zone === "z1" ? "0.5" : "1";
  if (!state.draggingVolume && volumeKnown) slider.value = zone.volume;
  if (!state.draggingVolume) $("volume-value").textContent = formatVolume(zone.volume);
  $("volume-unavailable").hidden = volumeKnown || !avrConnected;
  slider.disabled = !avrConnected || !volumeKnown || commandPending(state.zone, "volume");
  $("volume-down").disabled = !avrConnected || commandPending(state.zone, "volume");
  $("volume-up").disabled = !avrConnected || !volumeKnown || commandPending(state.zone, "volume");
  $("mute").setAttribute("aria-pressed", String(zone.muted === true));
  $("mute").textContent = zone.muted ? "Muted" : "Mute";
  $("mute").classList.toggle("command-pending", commandPending(state.zone, "mute"));
  $("sound-mode-value").textContent = zone.sound_mode || "–";
  for (const button of document.querySelectorAll(".sound-mode")) {
    const mode = button.dataset.mode.toUpperCase();
    const activeMode = (zone.sound_mode || "").toUpperCase();
    button.setAttribute("aria-pressed", String(activeMode === mode || (mode === "PURE" && activeMode.startsWith("PURE"))));
    button.classList.toggle("command-pending", commandPending(state.zone, "sound-mode"));
    button.disabled = !avrConnected || state.zone !== "z1" || !on
      || commandPending(state.zone, "sound-mode");
  }

  $("power").disabled = !avrConnected || commandPending(state.zone, "power");
  $("input").disabled = !avrConnected || commandPending(state.zone, "input");
  $("mute").disabled = !avrConnected || commandPending(state.zone, "mute");
  for (const button of document.querySelectorAll("#input-shortcuts button")) {
    button.disabled = !avrConnected || commandPending(state.zone, "input");
    button.classList.toggle("command-pending", commandPending(state.zone, "input"));
  }
  for (const button of document.querySelectorAll("#nav-controls button")) button.disabled = !avrConnected;
}

function renderSavedVolumes() {
  const container = $("saved-volumes");
  if ($("debug-panel").hidden) return;
  if (!state.socketOpen || !state.status) {
    container.textContent = "Saved volumes unavailable while server is offline.";
    return;
  }
  const saved = state.status.saved_volumes || {};
  container.replaceChildren(...Object.entries(ZONE_NAMES).map(([zone, name]) => {
    const section = document.createElement("section");
    const heading = document.createElement("h3");
    heading.textContent = name;
    section.append(heading);
    const entries = Object.entries(saved[zone] || {}).sort(([a], [b]) => a.localeCompare(b));
    if (!entries.length) {
      const empty = document.createElement("p");
      empty.textContent = "No saved volumes.";
      section.append(empty);
    } else {
      const list = document.createElement("dl");
      for (const [input, volume] of entries) {
        const label = document.createElement("dt");
        const value = document.createElement("dd");
        label.textContent = inputLabel(input);
        value.textContent = formatVolume(volume);
        list.append(label, value);
      }
      section.append(list);
    }
    return section;
  }));
}

// Debug activity history ----------------------------------------------------

const HISTORY_POLL_MS = 2000;
const HISTORY_KEYS = { updates: "avr_updates", commands: "avr_commands", webhooks: "webhooks" };
const activity = { tab: "updates", filter: "all", data: null, error: "", timer: null, loading: false };

function formatTime(seconds) {
  return new Date(seconds * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function describeActivity(kind, entry) {
  if (kind === "updates") {
    const zone = entry.zone === "all" ? "All zones" : entry.zone.toUpperCase();
    const value = entry.event === "volume" ? formatVolume(entry.value)
      : entry.event === "input" ? inputLabel(entry.value) : entry.value;
    return { main: `${zone} ${entry.event}: ${value}`, detail: entry.line, ok: true };
  }
  if (kind === "commands") {
    const detail = [entry.note, entry.ok ? "" : "failed"].filter(Boolean).join(" · ");
    return { main: entry.command, detail, ok: entry.ok };
  }
  const ok = entry.status !== null && entry.status < 400;
  const result = entry.status !== null ? `→ ${entry.status}` : `→ failed${entry.error ? `: ${entry.error}` : ""}`;
  return {
    main: `${entry.name || "Unnamed webhook"} (${entry.event})`,
    detail: `${entry.method} ${entry.url} ${result}`,
    ok,
  };
}

function renderActivity() {
  for (const tab of document.querySelectorAll("#history-tabs [role=\"tab\"]")) {
    const selected = tab.dataset.history === activity.tab;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
  }
  $("history-list").setAttribute("aria-labelledby", `history-tab-${activity.tab}`);
  $("history-error").textContent = activity.error;
  $("history-error").hidden = !activity.error;
  const entries = ((activity.data && activity.data[HISTORY_KEYS[activity.tab]]) || [])
    .filter((entry) => {
      const { ok } = describeActivity(activity.tab, entry);
      return activity.filter === "all" || (activity.filter === "info" ? ok : !ok);
    });
  $("history-empty").textContent = activity.filter === "all" ? "Nothing recorded yet." : "No matching activity.";
  $("history-empty").hidden = !activity.data || entries.length > 0;
  $("history-list").replaceChildren(...entries.map((entry) => {
    const { main, detail, ok } = describeActivity(activity.tab, entry);
    const item = document.createElement("li");
    item.classList.toggle("failed", !ok);
    const time = document.createElement("time");
    time.dateTime = new Date(entry.time * 1000).toISOString();
    time.textContent = formatTime(entry.time);
    const text = document.createElement("span");
    text.className = "history-main";
    text.textContent = main;
    item.append(time, text);
    if (detail) {
      const extra = document.createElement("span");
      extra.className = "history-detail";
      extra.textContent = detail;
      item.append(extra);
    }
    return item;
  }));
}

async function loadActivity() {
  if (activity.loading || document.hidden) return;
  activity.loading = true;
  try {
    const response = await fetch("api/debug/history", { cache: "no-store" });
    if (!response.ok) throw new Error(`Request failed (${response.status})`);
    activity.data = await response.json();
    activity.error = "";
  } catch (error) {
    activity.error = error.message === "Failed to fetch" ? "Network error" : error.message;
  } finally {
    activity.loading = false;
  }
  if (!$("debug-panel").hidden) renderActivity();
}

function selectActivityTab(tab) {
  activity.tab = tab;
  renderActivity();
}

function selectPage() {
  const debug = window.location.hash === "#debug";
  $("debug-panel").hidden = !debug;
  $("view-tabs").hidden = debug;
  $("debug-link").hidden = debug;
  clearInterval(activity.timer);
  activity.timer = null;
  if (debug) {
    for (const id of ["zone-panel", "nav-panel", "webhooks-panel"]) $(id).hidden = true;
    render();
    renderActivity();
    loadActivity();
    activity.timer = setInterval(loadActivity, HISTORY_POLL_MS);
  } else {
    selectZone(state.zone);
  }
}

function selectZone(zone) {
  state.zone = zone;
  for (const tab of document.querySelectorAll('#view-tabs [role="tab"]')) {
    tab.setAttribute("aria-selected", String(tab.dataset.zone === zone));
  }
  $("zone-panel").hidden = false;
  $("nav-panel").hidden = true;
  $("webhooks-panel").hidden = true;
  $("zone-panel").setAttribute("aria-labelledby", `tab-${zone}`);
  render();
  loadWebhooks();
}

function selectWebhooks() {
  for (const tab of document.querySelectorAll('#view-tabs [role="tab"]')) {
    tab.setAttribute("aria-selected", String(tab.dataset.view === "webhooks"));
  }
  $("zone-panel").hidden = true;
  $("nav-panel").hidden = true;
  $("webhooks-panel").hidden = false;
  renderFavoriteWebhooks();
  loadWebhooks();
}

function selectNavigation() {
  for (const tab of document.querySelectorAll('#view-tabs [role="tab"]')) {
    tab.setAttribute("aria-selected", String(tab.dataset.view === "nav"));
  }
  $("zone-panel").hidden = true;
  $("nav-panel").hidden = false;
  $("webhooks-panel").hidden = true;
  $("nav-panel").setAttribute("aria-labelledby", "tab-nav");
  $("nav-error").hidden = true;
  render();
}

// Webhooks ------------------------------------------------------------------

const webhooks = { list: [], editing: null, pending: new Set(), favoritesDraft: null };
const HOOK_RESULTS_KEY = "plexamp-avr-hook-results";
const HOOK_RESULT_MS = 5000;
const HOOK_FADE_MS = 2000;
let hookResults = {};
try {
  const saved = JSON.parse(sessionStorage.getItem(HOOK_RESULTS_KEY) || "{}");
  if (saved && typeof saved === "object" && !Array.isArray(saved)) hookResults = saved;
} catch (error) {
  console.warn("Could not load hook results", error);
}

function saveHookResults() {
  try {
    sessionStorage.setItem(HOOK_RESULTS_KEY, JSON.stringify(hookResults));
  } catch (error) {
    console.warn("Could not save hook results; feedback will reset on reload", error);
  }
}

function expireHookResult(id, requestId) {
  const result = hookResults[id];
  if (!result || result.requestId !== requestId || result.state !== "completed") return;
  const remaining = result.expiresAt - Date.now();
  if (remaining > 0) {
    setTimeout(() => expireHookResult(id, requestId), remaining);
    return;
  }
  if (!Number.isFinite(result.fadingAt)) {
    result.fadingAt = Date.now();
    saveHookResults();
    renderFavoriteWebhooks();
  }
  const fadeRemaining = result.fadingAt + HOOK_FADE_MS - Date.now();
  if (fadeRemaining > 0) {
    setTimeout(() => expireHookResult(id, requestId), fadeRemaining);
    return;
  }
  delete hookResults[id];
  saveHookResults();
  renderFavoriteWebhooks();
}

async function pollHookResult(id, requestId) {
  const current = hookResults[id];
  if (!current || current.requestId !== requestId || current.state !== "pending") return;
  try {
    const response = await fetch(`api/webhook-results/${requestId}`, { cache: "no-store" });
    if (response.status === 404 && Date.now() - current.startedAt < 5000) {
      setTimeout(() => pollHookResult(id, requestId), 1000);
      return;
    }
    if (response.status === 404) {
      delete hookResults[id];
      webhooks.pending.delete(id);
      saveHookResults();
      showFavoriteWebhookError("Hook result unavailable or expired; delivery is unknown.");
      renderFavoriteWebhooks();
      return;
    }
    if (!response.ok) throw new Error(`Result request failed (${response.status})`);
    const result = await response.json();
    if (hookResults[id] !== current) return;
    if (result.state === "pending") {
      setTimeout(() => pollHookResult(id, requestId), 1000);
      return;
    }
    if (result.state !== "completed" || !Number.isFinite(result.completed_at) || !Number.isFinite(result.server_time)) {
      throw new Error("Invalid hook result");
    }
    const elapsed = Math.max(0, (result.server_time - result.completed_at) * 1000);
    const ok = result.status !== null && result.status < 400;
    hookResults[id] = { requestId, state: "completed", ok, expiresAt: Date.now() + HOOK_RESULT_MS - elapsed };
    webhooks.pending.delete(id);
    saveHookResults();
    const name = webhookDisplayName(webhooks.list.find((hook) => hook.id === id) || { zone: "z1", event: "hook", value: "" });
    if (ok) {
      showFavoriteWebhookError("");
      $("favorite-webhooks-status").hidden = true;
    } else {
      $("favorite-webhooks-status").hidden = true;
      showFavoriteWebhookError(`${name} failed${result.status === null ? "" : ` (${result.status})`}.`);
    }
    renderFavoriteWebhooks();
    expireHookResult(id, requestId);
  } catch (error) {
    showFavoriteWebhookError(`Could not check hook result: ${error.message === "Failed to fetch" ? "Network error" : error.message}. Retrying.`);
    setTimeout(() => pollHookResult(id, requestId), 2000);
  }
}

function favoriteWebhooks() {
  return webhooks.list.filter((hook) => hook.favorite)
    .sort((a, b) => a.favoriteOrder - b.favoriteOrder);
}

function showWebhookError(message) {
  $("webhook-error").textContent = message;
  $("webhook-error").hidden = !message;
}

async function webhookRequest(method, path, body) {
  const options = { method, headers: {} };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.error || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return data;
}

async function loadWebhooks() {
  try {
    const data = await webhookRequest("GET", "api/webhooks");
    webhooks.list = data.webhooks || [];
    showWebhookError("");
    showFavoriteWebhookError("");
  } catch (error) {
    const message = error.message === "Failed to fetch" ? "Network error" : error.message;
    showWebhookError(message);
  }
  renderWebhooks();
  renderFavoriteWebhooks();
}

function showFavoriteWebhookError(message) {
  $("favorite-webhooks-error").textContent = message;
  $("favorite-webhooks-error").hidden = !message;
}

function renderFavoriteWebhooks() {
  $("favorite-webhooks-card").hidden = $("zone-panel").hidden;
  const editing = webhooks.favoritesDraft !== null;
  $("favorites-edit").hidden = editing;
  $("favorites-edit").setAttribute("aria-expanded", String(editing));
  $("favorites-editor").hidden = !editing;
  $("favorite-webhooks").hidden = editing;
  const favorites = favoriteWebhooks();
  $("favorite-webhooks-empty").hidden = editing || favorites.length > 0;
  if (editing) return;
  $("favorite-webhooks").replaceChildren(...favorites.map((hook) => {
    const button = document.createElement("button");
    button.type = "button";
    button.classList.toggle("favorite-full-width", hook.favoriteWidth === 2);
    button.textContent = webhookDisplayName(hook);
    button.disabled = !state.socketOpen || webhooks.pending.has(hook.id);
    const result = hookResults[hook.id];
    if (result && result.state === "pending") {
      button.classList.add("hook-pending");
    } else if (result && result.state === "completed"
      && (result.expiresAt > Date.now() || Number.isFinite(result.fadingAt))) {
      button.classList.add(result.ok ? "hook-success" : "hook-failure");
      if (Number.isFinite(result.fadingAt)) {
        button.classList.add("hook-fading");
        const remaining = Math.max(0, result.fadingAt + HOOK_FADE_MS - Date.now());
        button.style.setProperty("--hook-fade-duration", `${remaining}ms`);
      }
      button.setAttribute("aria-label", `${webhookDisplayName(hook)}: last send ${result.ok ? "succeeded" : "failed"}`);
    }
    button.addEventListener("click", () => triggerWebhook(hook));
    return button;
  }));
}

function startFavoritesEditor() {
  webhooks.favoritesDraft = favoriteWebhooks().map((hook) => ({ ...hook }));
  showFavoriteWebhookError("");
  $("favorite-webhooks-status").hidden = true;
  renderFavoriteWebhooks();
  renderFavoritesEditor();
}

function closeFavoritesEditor() {
  webhooks.favoritesDraft = null;
  renderFavoriteWebhooks();
  $("favorites-edit").focus();
}

function moveFavorite(from, to) {
  const draft = webhooks.favoritesDraft;
  draft.splice(to, 0, draft.splice(from, 1)[0]);
  renderFavoritesEditor();
  $("favorites-items").children[to].querySelector(".favorite-drag").focus();
}

function renderFavoritesEditor() {
  const draft = webhooks.favoritesDraft;
  $("favorites-items").replaceChildren(...draft.map((hook, index) => {
    const item = document.createElement("div");
    item.className = "favorite-editor-item";
    item.classList.toggle("favorite-full-width", hook.favoriteWidth === 2);
    item.dataset.index = index;
    const handle = document.createElement("button");
    handle.type = "button";
    handle.className = "favorite-drag";
    handle.textContent = `Drag: ${webhookDisplayName(hook)}`;
    handle.setAttribute("aria-label", `Drag to reorder ${webhookDisplayName(hook)}`);
    let targetIndex = index;
    const clearTarget = () => {
      for (const child of $("favorites-items").children) child.classList.remove("drop-target");
    };
    handle.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      targetIndex = index;
      handle.setPointerCapture(event.pointerId);
    });
    handle.addEventListener("pointermove", (event) => {
      if (!handle.hasPointerCapture(event.pointerId)) return;
      const target = document.elementFromPoint(event.clientX, event.clientY)?.closest(".favorite-editor-item");
      clearTarget();
      targetIndex = target ? Number(target.dataset.index) : index;
      if (target && targetIndex !== index) target.classList.add("drop-target");
    });
    handle.addEventListener("pointerup", (event) => {
      if (!handle.hasPointerCapture(event.pointerId)) return;
      handle.releasePointerCapture(event.pointerId);
      clearTarget();
      if (targetIndex !== index) moveFavorite(index, targetIndex);
    });
    handle.addEventListener("pointercancel", clearTarget);
    const label = document.createElement("label");
    label.htmlFor = `favorite-name-${hook.id}`;
    label.textContent = "Display name";
    const name = document.createElement("input");
    name.type = "text";
    name.id = label.htmlFor;
    name.maxLength = 100;
    name.value = hook.displayName || "";
    name.placeholder = webhookDisplayName({ ...hook, displayName: "" });
    name.addEventListener("input", () => { hook.displayName = name.value; });
    const widthLabel = document.createElement("label");
    widthLabel.htmlFor = `favorite-width-${hook.id}`;
    widthLabel.textContent = "Button width";
    const width = document.createElement("select");
    width.id = widthLabel.htmlFor;
    width.replaceChildren(new Option("Half row (2 per row)", "1"), new Option("Full row (1 per row)", "2"));
    width.value = String(hook.favoriteWidth);
    width.addEventListener("change", () => {
      hook.favoriteWidth = Number(width.value);
      item.classList.toggle("favorite-full-width", hook.favoriteWidth === 2);
    });
    const actions = document.createElement("div");
    actions.className = "actions";
    for (const [text, disabled, action] of [
      ["Move up", index === 0, () => moveFavorite(index, index - 1)],
      ["Move down", index === draft.length - 1, () => moveFavorite(index, index + 1)],
      ["Remove", false, () => {
        draft.splice(index, 1);
        renderFavoritesEditor();
        $("favorites-add-hook").focus();
      }],
    ]) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = text;
      button.setAttribute("aria-label", `${text}: ${webhookDisplayName(hook)}`);
      button.disabled = disabled;
      button.addEventListener("click", action);
      actions.append(button);
    }
    item.append(handle, label, name, widthLabel, width, actions);
    return item;
  }));
  const available = webhooks.list.filter((hook) => !draft.some((item) => item.id === hook.id));
  $("favorites-add-hook").replaceChildren(...available.map((hook) => new Option(webhookDisplayName(hook), hook.id)));
  if (!available.length) $("favorites-add-hook").add(new Option("No more hooks available", ""));
  $("favorites-add-hook").disabled = available.length === 0;
  $("favorites-add").disabled = available.length === 0;
}

async function saveFavorites(event) {
  event.preventDefault();
  const favorites = webhooks.favoritesDraft.map(({ id, displayName, favoriteWidth }) => ({ id, displayName, favoriteWidth }));
  const controls = [...$("favorites-editor").querySelectorAll("button, input, select")];
  const disabled = controls.map((control) => control.disabled);
  controls.forEach((control) => { control.disabled = true; });
  showFavoriteWebhookError("");
  try {
    const data = await webhookRequest("PUT", "api/webhooks/favorites", { favorites });
    webhooks.list = data.webhooks;
    closeFavoritesEditor();
    renderWebhooks();
    $("favorite-webhooks-status").textContent = "Favorites saved.";
    $("favorite-webhooks-status").hidden = false;
  } catch (error) {
    showFavoriteWebhookError(error.message === "Failed to fetch" ? "Network error" : error.message);
  } finally {
    controls.forEach((control, index) => { control.disabled = disabled[index]; });
  }
}

async function triggerWebhook(hook) {
  if (webhooks.pending.has(hook.id)) return;
  const requestId = [...crypto.getRandomValues(new Uint8Array(16))]
    .map((byte) => byte.toString(16).padStart(2, "0")).join("");
  hookResults[hook.id] = { requestId, state: "pending", startedAt: Date.now() };
  saveHookResults();
  webhooks.pending.add(hook.id);
  showFavoriteWebhookError("");
  $("favorite-webhooks-status").hidden = true;
  renderFavoriteWebhooks();
  try {
    await webhookRequest("POST", `api/webhooks/${encodeURIComponent(hook.id)}/trigger`, { requestId });
    pollHookResult(hook.id, requestId);
  } catch (error) {
    if (!error.status) {
      showFavoriteWebhookError("Could not confirm submission; checking for the result.");
      pollHookResult(hook.id, requestId);
    } else {
      hookResults[hook.id] = { requestId, state: "completed", ok: false, expiresAt: Date.now() + HOOK_RESULT_MS };
      webhooks.pending.delete(hook.id);
      saveHookResults();
      showFavoriteWebhookError(error.message);
      renderFavoriteWebhooks();
      expireHookResult(hook.id, requestId);
    }
  }
}

function valueLabel(value) {
  return value.startsWith("tag:") ? `tag ${value.slice(4)}` : value;
}

function describeWebhook(hook) {
  return `${hook.zone.toUpperCase()} ${hook.event} = ${valueLabel(hook.value) || "any"} → ${hook.method} ${hook.url}`;
}

function webhookDisplayName(hook) {
  return hook.displayName || hook.name || `${hook.zone.toUpperCase()} ${hook.event} ${valueLabel(hook.value) || "any"}`;
}

function renderWebhooks() {
  const sorted = [...webhooks.list].sort((a, b) =>
    a.zone.localeCompare(b.zone) || a.event.localeCompare(b.event) || a.value.localeCompare(b.value));
  const items = sorted.map((hook) => {
    const item = document.createElement("li");
    item.classList.toggle("disabled", !hook.enabled);
    const title = document.createElement("h2");
    title.textContent = (hook.favorite ? "★ " : "") + (hook.name || "Unnamed webhook") + (hook.enabled ? "" : " (disabled)");
    const summary = document.createElement("p");
    summary.className = "summary";
    summary.textContent = describeWebhook(hook);
    const actions = document.createElement("div");
    actions.className = "actions";
    for (const [label, handler] of [
      ["Edit", () => editWebhook(hook, false)],
      ["Duplicate", () => editWebhook(hook, true)],
      ["Delete", () => deleteWebhook(hook)],
    ]) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = label;
      button.addEventListener("click", handler);
      actions.append(button);
    }
    item.append(title, summary, actions);
    return item;
  });
  $("webhook-list").replaceChildren(...items);
  $("webhook-empty").hidden = webhooks.list.length > 0 || !$("webhook-form").hidden;
}

function renderValueOptions(selected) {
  const event = $("webhook-event").value;
  let options;
  if (event === "input") {
    const inputs = [...state.inputs];
    if ($("webhook-zone").value !== "z1" && !inputs.includes("SOURCE")) inputs.unshift("SOURCE");
    const tags = allTags();
    if (selected && selected.startsWith("tag:") && !tags.includes(selected.slice(4))) tags.push(selected.slice(4));
    else if (selected && !selected.startsWith("tag:") && !inputs.includes(selected)) inputs.push(selected);
    options = [
      new Option("Any input", ""),
      ...tags.map((tag) => new Option(`Tag: ${tag}`, `tag:${tag}`)),
      ...inputs.map((name) => new Option(inputLabel(name), name)),
    ];
  } else {
    options = [new Option("On", "on"), new Option("Off", "off")];
  }
  $("webhook-value").replaceChildren(...options);
  if (selected !== undefined && [...$("webhook-value").options].some((o) => o.value === selected)) {
    $("webhook-value").value = selected;
  }
}

function allTags() {
  return [...new Set(Object.values(state.inputTags).flat())].sort();
}

function showTagsMessage(message, isError) {
  $("tags-error").textContent = isError ? message : "";
  $("tags-error").hidden = !isError || !message;
  $("tags-status").textContent = isError ? "" : message;
  $("tags-status").hidden = isError || !message;
}

function renderTags() {
  const names = [...new Set([...state.inputs, ...Object.keys(state.inputTags)])];
  const rows = names.map((name) => {
    const row = document.createElement("div");
    const label = document.createElement("label");
    const field = document.createElement("input");
    field.type = "text";
    field.id = `tags-${name}`;
    field.dataset.input = name;
    field.value = (state.inputTags[name] || []).join(", ");
    field.placeholder = "e.g. music, tv";
    label.htmlFor = field.id;
    label.textContent = inputLabel(name);
    row.append(label, field);
    return row;
  });
  $("tags-list").replaceChildren(...rows);
  $("tags-card").hidden = names.length === 0;
}

async function loadTags() {
  try {
    const data = await webhookRequest("GET", "api/tags");
    state.inputTags = data.tags || {};
  } catch {
    return;
  }
  renderTags();
  renderValueOptions($("webhook-value").value);
}

async function saveTags(event) {
  event.preventDefault();
  const tags = {};
  for (const field of $("tags-list").querySelectorAll("input[data-input]")) {
    const values = field.value.split(",").map((tag) => tag.trim()).filter(Boolean);
    if (values.length) tags[field.dataset.input] = values;
  }
  try {
    const data = await webhookRequest("PUT", "api/tags", { tags });
    state.inputTags = data.tags || {};
    showTagsMessage("Tags saved.", false);
    renderTags();
    renderValueOptions($("webhook-value").value);
  } catch (error) {
    showTagsMessage(error.message === "Failed to fetch" ? "Network error" : error.message, true);
  }
}

function renderBodyField() {
  $("webhook-body-field").hidden = $("webhook-method").value === "GET";
}

function editWebhook(hook, duplicate) {
  const source = hook || { name: "", enabled: true, zone: "z1", event: "power", value: "on", method: "POST", url: "", body: "", headers: {} };
  webhooks.editing = hook && !duplicate ? hook.id : null;
  $("webhook-form-title").textContent = !hook ? "New webhook" : duplicate ? "Duplicate webhook" : "Edit webhook";
  $("webhook-name").value = duplicate && source.name ? `${source.name} (copy)` : source.name;
  $("webhook-display-name").value = source.displayName || "";
  $("webhook-enabled").checked = source.enabled;
  $("webhook-favorite").checked = Boolean(source.favorite);
  $("webhook-zone").value = source.zone;
  $("webhook-event").value = source.event;
  renderValueOptions(source.value);
  $("webhook-method").value = source.method;
  $("webhook-url").value = source.url;
  $("webhook-body").value = source.body || "";
  $("webhook-headers").value = JSON.stringify(source.headers || {}, null, 2);
  renderBodyField();
  showWebhookError("");
  $("webhook-form").hidden = false;
  renderWebhooks();
  $("webhook-form").scrollIntoView({ block: "start" });
  $("webhook-url").focus({ preventScroll: true });
}

function closeWebhookForm() {
  webhooks.editing = null;
  $("webhook-form").hidden = true;
  renderWebhooks();
}

async function saveWebhook(event) {
  event.preventDefault();
  let headers;
  try {
    headers = JSON.parse($("webhook-headers").value || "{}");
  } catch {
    showWebhookError("Headers must be valid JSON.");
    return;
  }
  if (!headers || typeof headers !== "object" || Array.isArray(headers)) {
    showWebhookError("Headers must be a JSON object.");
    return;
  }
  const body = {
    ...webhooks.list.find((hook) => hook.id === webhooks.editing),
    name: $("webhook-name").value,
    displayName: $("webhook-display-name").value,
    enabled: $("webhook-enabled").checked,
    favorite: $("webhook-favorite").checked,
    zone: $("webhook-zone").value,
    event: $("webhook-event").value,
    value: $("webhook-value").value,
    method: $("webhook-method").value,
    url: $("webhook-url").value,
    body: $("webhook-body").value,
    headers,
  };
  try {
    if (webhooks.editing) {
      await webhookRequest("PUT", `api/webhooks/${encodeURIComponent(webhooks.editing)}`, body);
    } else {
      await webhookRequest("POST", "api/webhooks", body);
    }
    closeWebhookForm();
    await loadWebhooks();
  } catch (error) {
    showWebhookError(error.message === "Failed to fetch" ? "Network error" : error.message);
  }
}

async function deleteWebhook(hook) {
  if (!window.confirm(`Delete webhook "${hook.name || hook.url}"?`)) return;
  try {
    await webhookRequest("DELETE", `api/webhooks/${encodeURIComponent(hook.id)}`);
    if (webhooks.editing === hook.id) closeWebhookForm();
    await loadWebhooks();
  } catch (error) {
    showWebhookError(error.message === "Failed to fetch" ? "Network error" : error.message);
  }
}

async function send(action, body) {
  const zone = state.zone;
  const key = commandKey(zone, action);
  if (commandPending(zone, action)) return;
  clearTimeout(commandFeedback.get(key)?.timeout);
  const initialZone = (state.status && state.status.zones && state.status.zones[zone]) || {};
  const entry = {
    key,
    sequence: ++commandSequence,
    zone,
    action,
    body: { ...body },
    initial: commandValue(action, initialZone),
    target: null,
    label: commandLabel(action, body),
    message: "Sending command…",
    startedAt: Date.now(),
    acknowledged: false,
    observed: false,
    confirmed: false,
  };
  if (action === "power") entry.target = body.power;
  else if (action === "input") entry.target = String(body.input).trim().toUpperCase();
  else if (action === "mute") entry.target = Boolean(body.muted);
  else if (action === "volume" && typeof body.volume === "number") entry.target = body.volume;
  else if (action === "sound-mode") {
    entry.target = ({ movie: "MOVIE", music: "MUSIC", game: "GAME", pure: "PURE DIRECT" })[body.mode];
  }
  entry.timeout = setTimeout(() => {
    if (commandFeedback.get(key) !== entry) return;
    failCommand(entry, entry.acknowledged
      ? "AVR did not confirm the change."
      : "No response from the server.");
  }, COMMAND_TIMEOUT_MS);
  commandFeedback.set(key, entry);
  render();
  try {
    const response = await fetch(`api/zones/${zone}/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.error || `Request failed (${response.status})`);
    } else {
      const data = await response.json();
      if (commandFeedback.get(key) !== entry || entry.failed) return;
      if (action === "volume" && data.command) {
        entry.target = volumeFromCommand(data.command, zone);
      }
      entry.acknowledged = true;
      if (action === "input") rememberInput(body.input);
      const currentZoneState = (state.status && state.status.zones && state.status.zones[zone]) || {};
      entry.observed = commandReached(entry, currentZoneState);
      if (entry.observed) {
        finishCommand(entry);
      } else if (entry.target !== null && entry.initial === entry.target) {
        finishCommand(entry);
      } else {
        render();
      }
    }
  } catch (error) {
    if (commandFeedback.get(key) !== entry || entry.failed) return;
    failCommand(entry, error.message === "Failed to fetch" ? "Network error." : error.message);
  }
}

async function sendRemote(key) {
  try {
    const response = await fetch("api/remote", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key }),
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      $("nav-error").textContent = data.error || `Request failed (${response.status})`;
      $("nav-error").hidden = false;
    } else {
      $("nav-error").hidden = true;
    }
  } catch {
    $("nav-error").textContent = "Network error";
    $("nav-error").hidden = false;
  }
}

let reconnectDelay = 1000;

function connect() {
  const url = new URL("api/ws", window.location.href);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(url);
  socket.addEventListener("open", () => {
    reconnectDelay = 1000;
    state.socketOpen = true;
    render();
    loadWebhooks();
  });
  socket.addEventListener("message", (event) => {
    const message = JSON.parse(event.data);
    if (message.type === "status") {
      state.status = message;
      confirmCommands(message.zones);
      const remaining = message.playback && message.playback.idle_remaining_seconds;
      state.idleDeadline = Number.isFinite(remaining) ? performance.now() + Math.max(0, remaining) * 1000 : null;
      render();
    }
  });
  socket.addEventListener("close", () => {
    state.socketOpen = false;
    state.status = null;
    state.idleDeadline = null;
    render();
    setTimeout(connect, reconnectDelay);
    reconnectDelay = Math.min(reconnectDelay * 2, 15000);
  });
}

for (const tab of document.querySelectorAll('#view-tabs [role="tab"]')) {
  tab.addEventListener("click", () => {
    if (tab.dataset.view === "webhooks") selectWebhooks();
    else if (tab.dataset.view === "nav") selectNavigation();
    else selectZone(tab.dataset.zone);
  });
}
$("history-tabs").addEventListener("click", (event) => {
  const tab = event.target.closest("[data-history]");
  if (tab) selectActivityTab(tab.dataset.history);
});
$("history-filter").addEventListener("change", (event) => {
  activity.filter = event.target.value;
  renderActivity();
});
$("history-tabs").addEventListener("keydown", (event) => {
  if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
  const tabs = [...document.querySelectorAll("#history-tabs [role=\"tab\"]")];
  const index = tabs.findIndex((tab) => tab.dataset.history === activity.tab);
  const next = tabs[(index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length];
  selectActivityTab(next.dataset.history);
  next.focus();
  event.preventDefault();
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && !$("debug-panel").hidden) loadActivity();
});
$("sound-modes").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-mode]");
  if (button && !button.disabled) send("sound-mode", { mode: button.dataset.mode });
});
$("nav-controls").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-key]");
  if (button && !button.disabled) sendRemote(button.dataset.key);
});
$("webhook-add").addEventListener("click", () => editWebhook(null, false));
$("favorites-edit").addEventListener("click", startFavoritesEditor);
$("favorites-cancel").addEventListener("click", closeFavoritesEditor);
$("favorites-editor").addEventListener("submit", saveFavorites);
$("favorites-add").addEventListener("click", () => {
  const hook = webhooks.list.find((item) => item.id === $("favorites-add-hook").value);
  if (!hook) return;
  webhooks.favoritesDraft.push({ ...hook });
  renderFavoritesEditor();
  $("favorites-items").lastElementChild.querySelector("input").focus();
});
$("webhook-cancel").addEventListener("click", closeWebhookForm);
$("webhook-form").addEventListener("submit", saveWebhook);
$("tags-form").addEventListener("submit", saveTags);
$("webhook-event").addEventListener("change", () => renderValueOptions());
$("webhook-zone").addEventListener("change", () => renderValueOptions($("webhook-value").value));
$("webhook-method").addEventListener("change", renderBodyField);
$("input-shortcuts").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-input]");
  if (button && !button.disabled) send("input", { input: button.dataset.input });
});
$("power").addEventListener("click", () => send("power", { power: currentZone().power === "on" ? "off" : "on" }));
$("input").addEventListener("change", (event) => {
  if (event.target.value) send("input", { input: event.target.value });
});
$("volume").addEventListener("input", (event) => {
  state.draggingVolume = true;
  $("volume-value").textContent = formatVolume(Number(event.target.value));
});
$("volume").addEventListener("change", (event) => {
  state.draggingVolume = false;
  const volume = Math.min(Number(event.target.value), state.status.max_volume);
  event.target.value = volume;
  $("volume-value").textContent = formatVolume(volume);
  send("volume", { volume });
});
$("volume-down").addEventListener("click", () => send("volume", { volume: "down" }));
$("volume-up").addEventListener("click", () => send("volume", { volume: "up" }));
$("mute").addEventListener("click", () => send("mute", { muted: !currentZone().muted }));

fetch("api/inputs")
  .then((response) => response.json())
  .then((data) => {
    state.inputs = data.inputs || [];
    state.inputAliases = data.aliases || {};
    renderTags();
    renderValueOptions($("webhook-value").value);
    render();
    loadTags();
  })
  .catch(() => {});

window.addEventListener("hashchange", selectPage);
selectPage();
for (const [id, result] of Object.entries(hookResults)) {
  if (result.state === "pending" && /^[0-9a-f]{32}$/.test(result.requestId)) {
    webhooks.pending.add(id);
    pollHookResult(id, result.requestId);
  } else if (result.state === "completed" && Number.isFinite(result.expiresAt)) {
    expireHookResult(id, result.requestId);
  } else {
    delete hookResults[id];
  }
}
saveHookResults();
setInterval(renderPlayback, 250);
connect();

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}
