// One bounded byte cache shared by image review and feed; no hidden videos.
import { reactive } from "vue";
import { request } from "../api/client.js";
import { FEED_BUILD_ENABLED } from "./features.js";

const MAX_BYTES = 60 * 1024 * 1024;
const MAX_CLIP_BYTES = 12 * 1024 * 1024;
const cache = new Map();
export const feedWarm = reactive({ revision: 0, active: false, ready: 0 });
let wanted = [];
let enabled = false;
let generation = 0;
let controller = null;
let timer = 0;
let lastKey = "";
let playingId = "";
let playbackAhead = 0;
export function setFeedWarmPlayback(id, ahead = 0) {
  playingId = id;
  playbackAhead = ahead;
}

function drop(id) {
  const entry = cache.get(id);
  if (entry) { if (entry.url.startsWith("blob:")) URL.revokeObjectURL(entry.url); cache.delete(id); feedWarm.revision++; }
  feedWarm.ready = cache.size;
}
function prune() {
  let bytes = [...cache.values()].reduce((n, entry) => n + entry.bytes, 0);
  for (const [id, entry] of cache) {
    if (!wanted.includes(id) || cache.size > 5 || bytes > MAX_BYTES) { bytes -= entry.bytes; drop(id); }
  }
}
export function readyFeedPreview(id, version) {
  void feedWarm.revision;
  const entry = cache.get(id);
  return entry?.version === version ? entry : null;
}
export function forgetFeedPreview(id) { drop(id); }

export function setFeedWarmWindow(ids, active) {
  const key = `${active}:${ids.join(",")}`;
  if (key === lastKey) return;
  lastKey = key;
  enabled = active;
  wanted = active ? [...new Set(ids)].slice(0, 4) : [];
  generation++;
  controller?.abort(); controller = null;
  clearTimeout(timer); timer = 0;
  prune();
  if (enabled && !document.hidden) void pump();
}
async function pump() {
  if (!enabled || !wanted.length || document.hidden) return;
  const ownGeneration = generation;
  const own = new AbortController();
  controller = own;
  feedWarm.active = true;
  let pending = false;
  try {
    const results = await request("api/feed-previews", { method: "POST", body: JSON.stringify({ video_ids: wanted }), signal: own.signal });
    for (const result of results) {
      if (own.signal.aborted || generation !== ownGeneration) return;
      const old = cache.get(result.video_id);
      if (old && (old.version !== result.source_version || old.encoding !== result.encoding_version)) drop(result.video_id);
      if (result.state === "queued" || result.state === "working") { pending = true; continue; }
      if (result.state !== "ready") continue;
      const url = new URL(`api/item/${encodeURIComponent(result.video_id)}/feed-preview?version=${encodeURIComponent(result.source_version)}&profile=${result.encoding_version}`, document.baseURI);
      if (!cache.has(result.video_id)) {
        cache.set(result.video_id, { url: url.href, version: result.source_version, encoding: result.encoding_version, seconds: result.preview_seconds, bytes: 0 });
        feedWarm.revision++; feedWarm.ready = cache.size;
      }
      if (cache.get(result.video_id)?.url.startsWith("blob:")) continue;
      // Let the visible video stream immediately; never wait for a complete
      // minute's download before showing it. Adjacent bytes yield to playback.
      if (playingId && (result.video_id === playingId || playbackAhead < 8)) { pending = true; continue; }
      const response = await fetch(url, { signal: own.signal, credentials: "same-origin", priority: "low" });
      if (!response.ok) { pending = true; continue; }
      // Refuse oversized data before allocating a whole response body.
      if (Number(response.headers.get("content-length")) > MAX_CLIP_BYTES) continue;
      const reader = response.body.getReader();
      const chunks = [];
      let received = 0;
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        received += value.byteLength;
        if (received > MAX_CLIP_BYTES) { await reader.cancel(); throw new Error("preview budget"); }
        chunks.push(value);
        if (playingId) await new Promise(resolve => setTimeout(resolve, Math.ceil(value.byteLength / 64))); // ~64 KB/s while playing
      }
      const blob = new Blob(chunks, { type: "video/mp4" });
      if (blob.size > MAX_CLIP_BYTES || own.signal.aborted || generation !== ownGeneration) continue;
      cache.set(result.video_id, { url: URL.createObjectURL(blob), version: result.source_version,
        encoding: result.encoding_version, seconds: result.preview_seconds, bytes: blob.size });
      feedWarm.revision++; feedWarm.ready = cache.size;
      prune();
    }
  } catch (_) { pending = true; /* Optional warming must never block review. */ }
  finally {
    if (generation === ownGeneration) {
      controller = null; feedWarm.active = false;
      if (pending && enabled && !document.hidden) timer = setTimeout(() => { timer = 0; void pump(); }, 1500);
    }
  }
}

if (FEED_BUILD_ENABLED) document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    generation++; controller?.abort(); controller = null;
    clearTimeout(timer); timer = 0; feedWarm.active = false;
  } else if (enabled) void pump();
});
