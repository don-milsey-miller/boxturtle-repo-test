"use strict";

const get = (id) => document.getElementById(id);
const url = get("url");
const inspect = get("inspect");
const start = get("start");
const status = get("status");
const progress = get("progress");
const thumbnail = get("thumbnail");
const file = get("file");
const link = file.querySelector("a");
const optionGroups = [get("video"), get("audio")];
let currentRequest;
let inspectedUrl;

class ApiError extends Error {}

function announce(message, error = false) {
  status.toggleAttribute("data-error", error);
  if (status.textContent !== message) status.textContent = message;
}

function setBusy(busy) {
  inspect.setAttribute("aria-disabled", String(busy));
  start.setAttribute("aria-disabled", String(busy));
  for (const group of optionGroups) group.disabled = busy;
}

function clearDownload() {
  progress.hidden = true;
  progress.removeAttribute("value");
  file.hidden = true;
  link.removeAttribute("href");
}

function clearDetails() {
  inspectedUrl = undefined;
  get("details").hidden = true;
  thumbnail.hidden = true;
  thumbnail.removeAttribute("src");
  clearDownload();
  announce("");
}

url.addEventListener("input", () => {
  currentRequest?.abort();
  currentRequest = undefined;
  setBusy(false);
  clearDetails();
});

async function api(path, signal, body, method = body ? "POST" : "GET") {
  const data = body ? {
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  } : {};
  const response = await fetch(path, { ...data, method, signal, cache: "no-store" });
  const result = response.status === 204 ? null : await response.json();
  signal?.throwIfAborted();
  if (!response.ok) throw new ApiError(result.error?.message || "The server could not complete the request.");
  return result;
}

async function loadVersion() {
  try {
    const result = await api("/api/version");
    const version = result?.version;
    if (typeof version !== "string" || !version.trim()) return;
    const footer = get("app-version");
    footer.textContent = `Version ${version}`;
    footer.hidden = false;
  } catch {
    // The footer stays hidden when the version is unavailable.
  }
}

async function run(action, fallback) {
  const request = new AbortController();
  currentRequest = request;
  setBusy(true);
  try {
    await action(request.signal);
  } catch (error) {
    if (!request.signal.aborted) {
      progress.hidden = true;
      announce(error instanceof ApiError ? error.message : fallback, true);
    }
  } finally {
    if (currentRequest === request) {
      currentRequest = undefined;
      setBusy(false);
    }
  }
}

function formatDuration(seconds) {
  if (seconds == null) return "Unknown";
  const parts = [Math.floor(seconds / 60) % 60, seconds % 60];
  const hours = Math.floor(seconds / 3600);
  if (hours) parts.unshift(hours);
  return parts.map((part, i) => i ? String(part).padStart(2, "0") : part).join(":");
}

function showChoices(kind, choices) {
  const container = get(`${kind}-options`);
  container.replaceChildren();
  get(kind).hidden = choices.length === 0;
  for (const choice of choices) {
    const label = document.createElement("label");
    const radio = document.createElement("input");
    radio.type = "radio";
    radio.name = "choice";
    radio.value = choice;
    radio.dataset.kind = kind;
    const text = kind === "audio" ? choice.toUpperCase() : choice === "best" ? "Best available" : choice;
    label.append(radio, ` ${text}`);
    container.append(label);
  }
}

get("lookup").addEventListener("submit", (event) => {
  event.preventDefault();
  if (currentRequest) return;
  clearDetails();
  const value = url.value.trim();
  announce("Checking available formats…");
  run(async (signal) => {
    const info = await api("/api/info", signal, { url: value });
    get("title").textContent = info.title;
    get("duration").textContent = formatDuration(info.duration_seconds);
    if (info.thumbnail_url) {
      thumbnail.src = info.thumbnail_url;
      thumbnail.hidden = false;
    }
    showChoices("video", info.video_qualities);
    showChoices("audio", info.audio_formats);
    const first = get("download").querySelector('input[name="choice"]');
    if (first) first.checked = true;
    start.hidden = !first;
    inspectedUrl = value;
    get("details").hidden = false;
    announce(first ? "Formats are ready. Choose a video quality or audio format." : "No downloadable formats are available.");
  }, "Could not check formats. Try again.");
});

const messages = {
  preparing: "Preparing your download…",
  downloading: "Downloading media…",
  processing: "Processing the file…",
};

get("download").addEventListener("submit", (event) => {
  event.preventDefault();
  const choice = event.currentTarget.querySelector('input[name="choice"]:checked');
  if (currentRequest || !choice || inspectedUrl !== url.value.trim()) return;
  const kind = choice.dataset.kind;
  const body = { url: inspectedUrl, kind, [kind === "video" ? "quality" : "format"]: choice.value };
  clearDownload();
  progress.hidden = false;
  announce(messages.preparing);
  run(async (signal) => {
    // Editing the form only cancels its UI; the server may still finish this job.
    const job = await api("/api/downloads", undefined, body);
    const path = `/api/downloads/${encodeURIComponent(job.job_id)}`;
    while (true) {
      const state = await api(path);
      const terminal = state.state === "failed" || state.state === "ready";
      if (terminal) {
        loadHistory();
        if (signal.aborted) return;
      }
      if (!signal.aborted) {
        if (state.state === "failed") throw new ApiError(state.error?.message || "The download failed. Try again.");
        if (state.percent == null) progress.removeAttribute("value");
        else progress.value = state.percent;
        if (state.state === "ready") {
          link.href = `${path}/file`;
          file.hidden = false;
          announce("File ready. If the download doesn't start, use the link below.");
          link.click();
          return;
        }
        announce(messages[state.state]);
      }
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  }, "Could not prepare the download. Try again.");
});

const historySection = get("history");
const historySearch = get("history-search");
const historyKind = get("history-kind");
const historyOutcome = get("history-outcome");
const historyRefresh = get("history-refresh");
const historyStatus = get("history-status");
const historySummary = get("history-summary");
const historyList = get("history-list");
const historyDate = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const historySize = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
let historyRequest;
let deletingHistory = false;
let historyRefreshPending = false;

function announceHistory(message, error = false) {
  historyStatus.toggleAttribute("data-error", error);
  historyStatus.textContent = message;
}

function formatSize(bytes) {
  if (bytes == null) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit++;
  }
  return `${historySize.format(bytes)} ${units[unit]}`;
}

function historyRow(entry) {
  const row = document.createElement("li");
  row.dataset.id = entry.id;
  const title = document.createElement("strong");
  title.textContent = entry.title;
  const metadata = document.createElement("div");
  const format = entry.format === "video" ? "Video" : "Audio";
  const available = entry.status === "finished" && entry.file_available;
  const outcome = entry.status === "failed" ? "Failed" : available ? "Finished" : "Finished (File missing)";
  metadata.textContent = [format, formatSize(entry.size_bytes), historyDate.format(new Date(entry.finished_at)), outcome].join(" · ");

  const actions = document.createElement("div");
  actions.className = "history-actions";
  const path = `/api/history/${encodeURIComponent(entry.id)}`;
  if (available) {
    const again = document.createElement("a");
    again.href = `${path}/download`;
    again.target = "download-target";
    again.textContent = "Download again";
    again.setAttribute("aria-label", `Download again: ${entry.title}`);
    actions.append(again);
  }
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "Delete";
  button.setAttribute("aria-label", `Delete: ${entry.title}`);
  button.addEventListener("click", () => deleteHistory(path, row, button));
  actions.append(button);
  row.append(title, metadata, actions);
  return row;
}

function cancelHistoryLoad() {
  historyRequest?.abort();
  historyRequest = undefined;
}

function isCurrentHistoryLoad(request) {
  return historyRequest === request && historySection.open;
}

function historyQuery() {
  // Count Unicode code points, not the UTF-16 units used by HTML maxlength.
  const q = Array.from(historySearch.value).slice(0, 200).join("");
  if (q !== historySearch.value) historySearch.value = q;
  const params = new URLSearchParams();
  if (q) params.set("q", q);
  if (historyKind.value) params.set("kind", historyKind.value);
  if (historyOutcome.value) params.set("status", historyOutcome.value);
  return params.toString();
}

async function loadHistorySummary(request) {
  const { signal } = request;
  try {
    const { count, total_bytes, unknown } = await api("/api/history/summary", signal, undefined, "GET");
    if (!isCurrentHistoryLoad(request)) return;
    const unknownSize = unknown > 0 ? `, size unknown for ${unknown}` : "";
    historySummary.textContent = `${count} downloads, ${(total_bytes / 1_000_000).toFixed(1)} MB${unknownSize}`;
    return count;
  } catch {
    if (isCurrentHistoryLoad(request)) historySummary.textContent = "History size unavailable.";
  }
}

async function loadHistory(prefix = "", error = false) {
  if (!historySection.open) return;
  if (deletingHistory) {
    historyRefreshPending = true;
    return;
  }
  cancelHistoryLoad();
  const query = historyQuery();
  const request = new AbortController();
  historyRequest = request;
  announceHistory(`${prefix}Loading history…`, error);
  const summary = loadHistorySummary(request);
  try {
    const { entries } = await api(query ? `/api/history?${query}` : "/api/history", request.signal);
    const total = await summary;
    if (!isCurrentHistoryLoad(request)) return;
    const rows = entries.map(historyRow);
    const focused = document.activeElement;
    const oldRow = historyList.contains(focused) ? focused.closest("li") : null;
    historyList.replaceChildren(...rows);
    if (oldRow) {
      const row = rows.find((item) => item.dataset.id === oldRow.dataset.id);
      (row?.querySelector(focused.localName) || row?.querySelector("button") || historyRefresh).focus();
    }
    const matched = rows.length;
    let message = total === undefined
      ? `${matched} matching ${matched === 1 ? "download" : "downloads"}.`
      : `${matched} of ${total} ${total === 1 ? "download" : "downloads"}.`;
    if (!matched) {
      message += total === 0 || !query
        ? " No download history yet." : " No downloads match your search and filters.";
    }
    announceHistory(prefix + message, error);
  } catch {
    if (isCurrentHistoryLoad(request)) announceHistory(`${prefix}Could not load history. Try Refresh history.`, true);
  } finally {
    await summary;
    if (historyRequest === request) historyRequest = undefined;
  }
}

async function deleteHistory(path, row, button) {
  if (deletingHistory) return;
  deletingHistory = true;
  historyRefreshPending = Boolean(historyRequest);
  cancelHistoryLoad();
  button.setAttribute("aria-disabled", "true");
  announceHistory("Deleting history entry…");
  let deleted = false;
  try {
    deleted = (await fetch(path, { method: "DELETE" })).ok;
  } catch {
    // A network failure is handled the same way as an unsuccessful response.
  } finally {
    deletingHistory = false;
    button.removeAttribute("aria-disabled");
  }
  const refreshPending = historyRefreshPending;
  historyRefreshPending = false;
  if (!deleted) {
    const message = "Could not delete this entry. Try again or refresh history.";
    if (historySection.open) {
      if (refreshPending) loadHistory(`${message} `, true);
      else announceHistory(message, true);
    }
    return;
  }
  const nextRow = row.nextElementSibling || row.previousElementSibling;
  if (document.activeElement === button) {
    (nextRow?.querySelector("a, button") || historyRefresh).focus();
  }
  row.remove();
  loadHistory("Entry deleted. ");
}

historySection.addEventListener("toggle", () => {
  if (historySection.open) loadHistory();
  else cancelHistoryLoad();
});
historyRefresh.addEventListener("click", () => loadHistory());

function historyFiltersChanged() {
  historyList.replaceChildren();
  loadHistory();
}

historySearch.addEventListener("input", historyFiltersChanged);
historyKind.addEventListener("change", historyFiltersChanged);
historyOutcome.addEventListener("change", historyFiltersChanged);
get("history-clear").addEventListener("click", () => {
  historySearch.value = historyKind.value = historyOutcome.value = "";
  historyFiltersChanged();
});

const queuePath = "/api/queue";
const queueUrls = get("queue-urls");
const queueAdd = get("queue-add");
const queueClear = get("queue-clear");
const queueStatus = get("queue-status");
const queueSummary = get("queue-summary");
const queueResults = get("queue-results");
const queueList = get("queue-list");
const queueStates = {
  waiting: "Waiting", preparing: "Preparing", ready: "Ready", failed: "Failed", cancelled: "Cancelled",
};
let queueRows = new Map();
let queueRequest;
let queueTimer;
let queueMutating = false;

function queueMessage(node, message, error = false) {
  node.toggleAttribute("data-error", error);
  if (node.textContent !== message) node.textContent = message;
}

function queueRow(item, canMoveUp, canMoveDown) {
  const row = document.createElement("li");
  row.dataset.id = item.id;
  const title = document.createElement("strong");
  const name = item.title || item.url;
  title.textContent = name;
  const metadata = document.createElement("div");
  metadata.textContent = [
    item.position == null ? null : `Position ${item.position}`,
    queueStates[item.state],
    item.error?.message,
  ].filter(Boolean).join(" · ");
  row.append(title, metadata);
  if (item.state === "preparing") {
    const meter = document.createElement("progress");
    meter.max = 100;
    meter.setAttribute("aria-label", `Preparation progress: ${name}`);
    row.append(meter);
  }

  const actions = document.createElement("div");
  actions.className = "queue-actions";
  const path = `${queuePath}/${encodeURIComponent(item.id)}`;
  function addButton(action, label, suffix, body, disabled = false) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.action = action;
    button.textContent = label;
    button.setAttribute("aria-label", `${action === "cancel" ? "Cancel" : `Move ${action}`}: ${name}`);
    button.disabled = disabled;
    button.addEventListener("click", () => updateQueue(async () => {
      await api(`${path}/${suffix}`, undefined, body, "POST");
      queueMessage(queueStatus, action === "cancel" ? "Item cancelled." : `Item moved ${action}.`);
    }));
    actions.append(button);
  }
  if (item.state === "waiting") {
    addButton("up", "Up", "move", { direction: "up" }, !canMoveUp);
    addButton("down", "Down", "move", { direction: "down" }, !canMoveDown);
  }
  if (item.state === "waiting" || item.state === "preparing") addButton("cancel", "Cancel", "cancel");
  const downloadPath = `/api/downloads/${encodeURIComponent(item.id)}/file`;
  if (item.state === "ready" && item.download_url === downloadPath) {
    const download = document.createElement("a");
    download.dataset.action = "download";
    download.href = downloadPath;
    download.target = "download-target";
    download.textContent = "Download";
    download.setAttribute("aria-label", `Download: ${name}`);
    actions.append(download);
  }
  if (actions.childElementCount) row.append(actions);
  return row;
}

function renderQueue(items) {
  const focused = document.activeElement;
  const focusedRow = queueList.contains(focused) ? focused.closest("li") : null;
  const waiting = items.filter((item) => item.state === "waiting");
  const rows = new Map();
  const counts = {};
  let historyChanged = false;
  for (const item of items) {
    const { percent, ...details } = item;
    const canMoveUp = item.state === "waiting" && waiting[0] !== item;
    const canMoveDown = item.state === "waiting" && waiting.at(-1) !== item;
    const key = JSON.stringify([details, canMoveUp, canMoveDown]);
    const previous = queueRows.get(item.id);
    const row = previous?.key === key ? previous.row : queueRow(item, canMoveUp, canMoveDown);
    const meter = row.querySelector("progress");
    if (meter && percent == null) meter.removeAttribute("value");
    else if (meter && (!meter.hasAttribute("value") || meter.value !== percent)) meter.value = percent;
    rows.set(item.id, { row, key, state: item.state });
    counts[item.state] = (counts[item.state] || 0) + 1;
    if ((item.state === "ready" || item.state === "failed") && previous?.state !== item.state) historyChanged = true;
  }
  for (const [id, entry] of queueRows) {
    if (rows.get(id)?.row !== entry.row) entry.row.remove();
  }
  let index = 0;
  for (const { row } of rows.values()) {
    const current = queueList.children[index++] || null;
    if (current !== row) queueList.insertBefore(row, current);
  }
  queueRows = rows;
  if (focusedRow && document.activeElement !== focused) {
    const row = rows.get(focusedRow.dataset.id)?.row;
    const controls = [...(row?.querySelectorAll("a, button:not(:disabled)") || [])];
    (controls.find((control) => control.dataset.action === focused.dataset.action)
      || controls[0] || get("queue-heading")).focus();
  }
  const summary = Object.keys(queueStates).filter((state) => counts[state])
    .map((state) => `${counts[state]} ${state}`).join(", ");
  queueMessage(queueSummary, summary ? `${summary}.` : "The queue is empty.");
  queueClear.disabled = queueMutating || !(counts.ready || counts.failed || counts.cancelled);
  if (historyChanged) loadHistory();
}

async function loadQueue() {
  if (queueMutating || queueRequest) return;
  const request = new AbortController();
  queueRequest = request;
  try {
    const { items } = await api(queuePath, request.signal);
    if (!request.signal.aborted) renderQueue(items);
  } catch {
    if (!request.signal.aborted) queueMessage(queueSummary, "Could not load the queue. Retrying…", true);
  } finally {
    queueRequest = undefined;
    if (!queueMutating) queueTimer = setTimeout(loadQueue, request.signal.aborted ? 0 : 1000);
  }
}

async function updateQueue(action) {
  if (queueMutating) return;
  queueMutating = true;
  clearTimeout(queueTimer);
  queueRequest?.abort();
  queueAdd.setAttribute("aria-disabled", "true");
  queueClear.disabled = true;
  queueMessage(queueStatus, "Updating queue…");
  try {
    await action();
  } catch (error) {
    queueMessage(queueStatus, error instanceof ApiError ? error.message : "Could not update the queue. Try again.", true);
  } finally {
    queueAdd.removeAttribute("aria-disabled");
    queueMutating = false;
    loadQueue();
  }
}

get("queue-form").addEventListener("submit", (event) => {
  event.preventDefault();
  updateQueue(async () => {
    const text = queueUrls.value;
    const [kind, choice] = get("queue-format").value.split(":");
    const body = { urls: text.split(/\r\n?|\n/), kind, [kind === "video" ? "quality" : "format"]: choice };
    queueResults.replaceChildren();
    queueResults.hidden = true;
    const { results } = await api(queuePath, undefined, body);
    const rejected = results.filter((result) => result.error).length;
    const added = results.length - rejected;
    for (const result of results) {
      const line = document.createElement("li");
      line.textContent = `Line ${result.line}: ${result.error?.message || "Queued."}`;
      queueResults.append(line);
    }
    queueResults.hidden = !results.length;
    const errors = rejected ? ` ${rejected} rejected.` : "";
    const hint = rejected && added ? " Remove queued lines before retrying." : "";
    queueMessage(queueStatus, `Added ${added} ${added === 1 ? "item" : "items"}.${errors}${hint}`, rejected > 0);
    if (!rejected && queueUrls.value === text) queueUrls.value = "";
  });
});

queueClear.addEventListener("click", () => {
  if (queueClear.disabled) return;
  updateQueue(async () => {
    const { cleared } = await api("/api/queue/clear", undefined, undefined, "POST");
    queueMessage(queueStatus, `Cleared ${cleared} ${cleared === 1 ? "item" : "items"}.`);
  });
});

loadVersion();
loadQueue();
