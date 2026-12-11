import { reactive } from "vue";
import { feedAvailable } from "./features.js";

export const feedState = reactive({ open: false, closing: false });
const MARK = "shizhen.feed.v1";
const PREF_KEY = "shizhen.feed.prefs.v2";
const defaults = { start: "beginning", muted: true, saveData: false, preload: true, compressed: true };
let saved = {};
try {
  const latest = localStorage.getItem(PREF_KEY);
  saved = JSON.parse(latest || localStorage.getItem("shizhen.feed.prefs.v1") || "{}");
  if (!latest) { saved.preload = true; saved.compressed = true; }
} catch (_) { /* Storage may be disabled. */ }
export const feedPrefs = reactive({
  start: saved.start === "preview" ? "preview" : defaults.start,
  muted: typeof saved.muted === "boolean" ? saved.muted : defaults.muted,
  saveData: Boolean(saved.saveData),
  preload: typeof saved.preload === "boolean" ? saved.preload : defaults.preload,
  compressed: typeof saved.compressed === "boolean" ? saved.compressed : defaults.compressed,
});

const RESUME_KEY = "shizhen.feed.resume.v1";
export function saveFeedResume(id, version, time) {
  try { sessionStorage.setItem(RESUME_KEY, JSON.stringify({ id, version, time })); } catch (_) { /* optional */ }
}
export function readFeedResume(id, version) {
  try {
    const saved = JSON.parse(sessionStorage.getItem(RESUME_KEY) || "null");
    return saved?.id === id && saved.version === version && Number.isFinite(saved.time) ? saved.time : null;
  } catch (_) { return null; }
}
export function requestFeedFullscreen() {
  if (!document.fullscreenElement) return document.documentElement.requestFullscreen?.({ navigationUI: "hide" }).catch(() => {});
  return Promise.resolve();
}

export function setFeedPref(key, value) {
  if (!(key in defaults)) return;
  feedPrefs[key] = value;
  try { localStorage.setItem(PREF_KEY, JSON.stringify(feedPrefs)); } catch (_) { /* Keep this session's preference. */ }
}

export function openFeed() {
  if (!feedAvailable.value || feedState.open || feedState.closing) return;
  history.pushState({ ...history.state, shizhenView: MARK }, "");
  feedState.open = true;
  requestFeedFullscreen();
}

export function closeFeed() {
  if (!feedState.open || feedState.closing) return;
  if (history.state?.shizhenView === MARK) {
    feedState.closing = true;
    history.back();
  } else {
    feedState.open = false;
  }
}

export function installFeedHistory() {
  feedState.open = feedAvailable.value && history.state?.shizhenView === MARK;
  window.addEventListener("popstate", () => {
    feedState.open = feedAvailable.value && history.state?.shizhenView === MARK;
    feedState.closing = false;
    if (!feedState.open && document.fullscreenElement === document.documentElement) document.exitFullscreen().catch(() => {});
  });
}
