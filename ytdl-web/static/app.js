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

async function api(path, signal, body) {
  const data = body ? {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  } : {};
  const response = await fetch(path, { ...data, signal, cache: "no-store" });
  const result = await response.json();
  signal.throwIfAborted();
  if (!response.ok) throw new ApiError(result.error?.message || "The server could not complete the request.");
  return result;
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
    const job = await api("/api/downloads", signal, body);
    const path = `/api/downloads/${encodeURIComponent(job.job_id)}`;
    while (!signal.aborted) {
      const state = await api(path, signal);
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
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  }, "Could not prepare the download. Try again.");
});
