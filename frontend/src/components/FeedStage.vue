<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import { request } from "../api/client.js";
import { handleError, navigate, pendingOperations, state, trigger, ui, undoLatestDelete, undoOperation } from "../stores/app.js";
import { closeFeed, feedPrefs, setFeedPref, readFeedResume, saveFeedResume, requestFeedFullscreen } from "../stores/feed.js";
import { getEffectiveHotkeys } from "../stores/hotkeys.js";
import { displayPreviewSrc, invalidateImageWarm, previewImageSrc, warmTelemetry } from "../stores/imageWarm.js";
import { useFeedMotion } from "../composables/useFeedMotion.js";
import { formatBytes, secondsToHuman } from "../utils/format.js";
import { feedWarm, readyFeedPreview, forgetFeedPreview, setFeedWarmPlayback } from "../stores/feedWarm.js";
import FeedIcon from "./FeedIcon.vue";
import { canRemux, FeedRemuxPlayer } from "../utils/feedRemux.js";

const video = ref(null);
const stage = ref(null);
const deck = ref(null);
const moreButton = ref(null);
const prefsPanel = ref(null);
const prefsOpen = ref(false);
const landscape = ref(false);
const frameReady = ref(false);
const buffering = ref(false);
const seekDraft = ref(null);
const audioNotice = ref("");
const hasAudio = ref(true);
let remuxPlayer = null;
let seekGeneration = 0;
let currentManifest = null;
let proxyEnd = 0;
const sourceStarting = ref(false);
let sourcePlayIntent = true;
let failedProxyVersion = "";
const lightMime = 'video/mp4; codecs="avc1.4D401F, mp4a.40.2"';
let continuation = null;
let continuationController = null;
const status = ref("loading");
const reason = ref("");
const mediaUrl = ref("");
const muted = computed(() => feedPrefs.muted);
const paused = ref(true);
const currentTime = ref(0);
const duration = ref(0);
const startSeconds = ref(0);
const actionBusy = ref(false);
const undoBanner = ref(null);
let lastSwipe = null;
let tutorialSeen = false;
try { tutorialSeen = Boolean(localStorage.getItem("shizhen.feed.tutorial.v1")); } catch (_) { /* optional */ }
const tutorial = ref(!tutorialSeen);
const current = computed(() => state.data?.current_video || null);
const videoId = computed(() => current.value?.video_id || "");
const total = computed(() => state.localSessionReady ? state.localVideos.length : Number(state.data?.pending_videos || 0));
const index = computed(() => state.localSessionReady ? state.localPosition + 1 : Number(current.value?.index || 0));
const canOperate = computed(() => Boolean(current.value && ui.value?.canOperateCurrent && !actionBusy.value));
function neighbor(delta) {
  return state.localSessionReady ? state.localVideos[state.localPosition + delta] || null : null;
}
const previous = computed(() => neighbor(-1));
const next = computed(() => neighbor(1));
const motion = reactive(useFeedMotion({ deck, getId: () => videoId.value, getNeighbor: neighbor,
  enabled: () => Boolean(current.value && !landscape.value && !prefsOpen.value),
  canDecide: () => canOperate.value && !landscape.value && !prefsOpen.value,
  onNavigate: delta => navigate(delta > 0 ? "api/nav/next" : "api/nav/previous", delta).catch(handleError),
  onDecision: (action, id) => { void decide(action, "feed_swipe", id); },
}));
const canDecide = computed(() => canOperate.value && !motion.busy && !prefsOpen.value);
const progressPercent = computed(() => duration.value ? Math.min(100, (seekDraft.value ?? currentTime.value) / duration.value * 100) : 0);
const timeLabel = seconds => secondsToHuman(seconds).replace(/^00:/, "");
const mediaDetails = computed(() => [current.value?.duration_seconds ? timeLabel(current.value.duration_seconds) : "",
  current.value?.size_bytes ? formatBytes(current.value.size_bytes) : ""].filter(Boolean).join(" · "));
const emptyText = computed(() => pendingOperations.size ? "正在完成操作…" : state.localSessionReady ? "待审查视频已处理完" : "正在读取列表…");
const poster = computed(() => {
  void warmTelemetry.blobVersion;
  const url = current.value?.preview_urls?.[0];
  return url ? displayPreviewSrc(previewImageSrc(url, current.value)) : "";
});

let manifestController = null;
let generation = 0;
let wheelLocked = false;
let wheelAccum = 0;
let wheelTimer = 0;
let undoTimer = 0;
let undoRemaining = 3000;
let undoStartedAt = 0;
let suspendedAt = "";
let resumeTime = 0;
let resumeShouldPlay = true;
let removeMetadataListener = null;

function neighborPoster(item) {
  void warmTelemetry.blobVersion;
  if (feedPrefs.saveData || !item?.preview_urls?.[0]) return "";
  return displayPreviewSrc(previewImageSrc(item.preview_urls[0], item));
}

async function openPrefs() {
  motion.cancel();
  prefsOpen.value = true;
  await nextTick();
  prefsPanel.value?.querySelector("button")?.focus();
}
function closePrefs() {
  prefsOpen.value = false;
  nextTick(() => moreButton.value?.focus());
}
async function toggleLandscape() {
  motion.cancel();
  if (landscape.value) {
    landscape.value = false;
    window.screen.orientation?.unlock?.();
  } else {
    landscape.value = true;
    await requestFeedFullscreen();
    try { if (landscape.value && document.fullscreenElement) await window.screen.orientation?.lock?.("landscape"); }
    catch (_) { /* Manual rotation remains available. */ }
  }
  nextTick(() => stage.value?.focus());
}
function onFullscreenChange() {
  if (!document.fullscreenElement && landscape.value) {
    landscape.value = false;
    window.screen.orientation?.unlock?.();
  }
}

function pauseUndoTimer() {
  if (!undoTimer) return;
  window.clearTimeout(undoTimer);
  undoTimer = 0;
  undoRemaining -= Date.now() - undoStartedAt;
}

function resumeUndoTimer() {
  if (!undoBanner.value || undoTimer || document.hidden) return;
  undoStartedAt = Date.now();
  undoTimer = window.setTimeout(() => { undoBanner.value = null; undoTimer = 0; }, Math.max(0, undoRemaining));
}

function showUndo(result) {
  pauseUndoTimer();
  undoBanner.value = { operationId: result.operationId, action: result.action, name: result.name };
  lastSwipe = { operationId: result.operationId, videoId: result.videoId, direction: result.action === "delete" ? -1 : 1 };
  undoRemaining = 3000;
  resumeUndoTimer();
}

async function undoSwipe() {
  const id = undoBanner.value?.operationId;
  if (!id || actionBusy.value || motion.busy) return;
  actionBusy.value = true;
  pauseUndoTimer();
  undoBanner.value = null;
  try {
    const result = await undoOperation(id);
    await animateRestore(result);
  } catch (error) { handleError(error); }
  finally { actionBusy.value = false; }
}

async function animateRestore(result) {
  if (!result?.restored || !lastSwipe || result.restored_video?.video_id !== lastSwipe.videoId) return;
  const direction = lastSwipe.direction;
  lastSwipe = null;
  await nextTick();
  await motion.enterFrom(direction);
}
async function undoRecent() {
  if (actionBusy.value || motion.busy) return;
  actionBusy.value = true;
  try { await animateRestore(await undoLatestDelete()); }
  catch (error) { handleError(error); }
  finally { actionBusy.value = false; }
}

function stopVideo() {
  seekGeneration += 1;
  remuxPlayer?.destroy();
  remuxPlayer = null;
  removeMetadataListener?.();
  removeMetadataListener = null;
  const el = video.value;
  if (!el) return;
  el.pause();
  el.removeAttribute("src");
  el.load();
}

async function playAt(target, autoPlay, preferCompressed = true) {
  const manifest = currentManifest;
  const id = videoId.value;
  if (!manifest || !id || document.hidden) return;
  const ownGeneration = generation;
  stopVideo();
  const ownSeek = ++seekGeneration;
  sourceStarting.value = true;
  sourcePlayIntent = autoPlay;
  proxyEnd = 0;
  mediaUrl.value = "";
  await nextTick();
  if (ownGeneration !== generation || ownSeek !== seekGeneration) return;
  const el = video.value;
  if (!el) return;
  target = Math.min(Math.max(0, target), Math.max(0, manifest.duration_seconds - .1));
  const preview = preferCompressed && feedPrefs.compressed && manifest.source_version !== failedProxyVersion
    ? readyFeedPreview(id, manifest.source_version) : null;
  const usePreview = preview && target < preview.seconds - .1;
  const useLight = feedPrefs.compressed && manifest.video_tracks?.length && canRemux(manifest.audio_tracks?.length
    ? lightMime : 'video/mp4; codecs="avc1.4D401F"');
  const playbackManifest = useLight ? { ...manifest, mode: "remux", mime_type: manifest.audio_tracks?.length
    ? lightMime : 'video/mp4; codecs="avc1.4D401F"' } : manifest;
  frameReady.value = false;
  buffering.value = false;
  status.value = "loading";
  el.muted = muted.value;
  duration.value = manifest.duration_seconds;
  hasAudio.value = usePreview || useLight ? Boolean(manifest.audio_tracks?.length)
    : manifest.mode === "remux" ? manifest.remux_audio_index !== null : Boolean(manifest.audio_tracks?.length);
  audioNotice.value = usePreview || useLight ? "" : manifest.audio_notice || "";
  try {
    if (usePreview || (!useLight && manifest.mode === "direct")) {
      if (usePreview) proxyEnd = preview.seconds;
      mediaUrl.value = usePreview ? preview.url
        : `api/item/${encodeURIComponent(id)}/feed-media?version=${encodeURIComponent(manifest.source_version)}`;
      await nextTick();
      const loaded = await new Promise(resolve => {
        const done = () => { cleanup(); resolve(true); };
        const failed = () => { cleanup(); resolve(false); };
        const cancel = () => { cleanup(); resolve(false); };
        const cleanup = () => {
          el.removeEventListener("loadedmetadata", done); el.removeEventListener("error", failed);
          if (removeMetadataListener === cancel) removeMetadataListener = null;
        };
        removeMetadataListener = cancel;
        el.addEventListener("loadedmetadata", done, { once: true });
        el.addEventListener("error", failed, { once: true });
        if (el.readyState >= 1) done();
      });
      if (!loaded || generation !== ownGeneration || ownSeek !== seekGeneration) return;
      el.currentTime = Math.min(target, Math.max(0, el.duration - .1));
      if (autoPlay && !document.hidden) { try { await el.play(); } catch (_) { /* Explicit play remains available. */ } }
    } else if (playbackManifest.mode === "remux" && canRemux(playbackManifest.mime_type)) {
      remuxPlayer = new FeedRemuxPlayer({ video: el, manifest: playbackManifest,
        firstFragment: continuation?.version === manifest.source_version && Math.abs(continuation.start - target) < .1 ? continuation : null,
        fragmentUrl: `api/item/${encodeURIComponent(id)}/feed-fragment?version=${encodeURIComponent(manifest.source_version)}${useLight ? '&lightweight=true' : ''}`,
        setSource: url => { if (generation === ownGeneration && ownSeek === seekGeneration) mediaUrl.value = url; },
        onError: error => { if (generation === ownGeneration && ownSeek === seekGeneration) failRemux(error); },
      });
      await remuxPlayer.start(target, autoPlay);
      if (generation === ownGeneration && ownSeek === seekGeneration) continuation = null;
    } else {
      status.value = "poster";
      reason.value = manifest.reason || "当前浏览器不支持此视频编码，可查看截图";
    }
    if (generation === ownGeneration && ownSeek === seekGeneration && status.value !== "poster") {
      status.value = el.paused ? "paused" : "playing";
      currentTime.value = el.currentTime;
    }
  } catch (error) {
    if (generation === ownGeneration && ownSeek === seekGeneration && error.name !== "AbortError") failRemux(error);
  } finally {
    if (generation === ownGeneration && ownSeek === seekGeneration) sourceStarting.value = false;
  }
}

async function loadCurrent(id) {
  generation += 1;
  const ownGeneration = generation;
  manifestController?.abort();
  manifestController = new AbortController();
  stopVideo();
  mediaUrl.value = "";
  currentManifest = null;
  continuationController?.abort(); continuationController = null; continuation = null;
  failedProxyVersion = "";
  proxyEnd = 0;
  status.value = id ? "loading" : "empty";
  frameReady.value = false;
  buffering.value = false;
  reason.value = "";
  paused.value = true;
  currentTime.value = 0;
  duration.value = 0;
  startSeconds.value = 0;
  seekDraft.value = null;
  audioNotice.value = "";
  if (!id || document.hidden) return;
  const autoPlay = resumeShouldPlay;
  resumeShouldPlay = true;
  try {
    const manifest = await request(`api/item/${encodeURIComponent(id)}/feed-manifest`, {
      signal: manifestController.signal,
    });
    if (generation !== ownGeneration || videoId.value !== id) return;
    currentManifest = manifest;
    duration.value = Number(manifest.duration_seconds || 0);
    startSeconds.value = feedPrefs.start === "preview" ? Number(manifest.preview_start_seconds || 0) : 0;
    const restored = readFeedResume(id, manifest.source_version);
    const seekTo = resumeTime > 0 && suspendedAt === id ? resumeTime : restored ?? startSeconds.value;
    resumeTime = 0;
    await playAt(seekTo, autoPlay);
  } catch (error) {
    if (generation !== ownGeneration || error?.kind === "abort" || error?.name === "AbortError") return;
    status.value = "poster";
    reason.value = error?.message || "媒体信息暂不可用";
    stopVideo();
    mediaUrl.value = "";
  }
}

function failRemux(error) {
  status.value = "poster";
  reason.value = error?.message || "TS 分段播放暂不可用";
  stopVideo();
  mediaUrl.value = "";
}

function navigateBy(delta) {
  if (!current.value || !state.localSessionReady || landscape.value) return;
  void motion.navigate(delta);
}

function togglePlayback() {
  if (motion.consumeClick() || status.value === "poster") return;
  const el = video.value;
  if (!el || !mediaUrl.value) return;
  const ownGeneration = generation;
  if (el.paused) {
    el.play().then(() => {
      if (generation === ownGeneration) status.value = "playing";
    }).catch(() => {
      if (generation === ownGeneration) status.value = "paused";
    });
  } else {
    el.pause();
    status.value = "paused";
  }
}

async function decide(action, source = "button", expectedId = videoId.value) {
  if (!canOperate.value || expectedId !== videoId.value || (source !== "feed_swipe" && motion.busy)) return;
  const name = current.value?.name || "文件";
  actionBusy.value = true;
  stopVideo();
  try {
    const result = await trigger(`api/action/${action}`, { expectedVideoId: expectedId, source });
    if (source === "feed_swipe" && result?.status === "completed") showUndo({ ...result, name });
  } catch (error) {
    handleError(error);
    if (videoId.value === expectedId) await loadCurrent(expectedId);
  }
  finally { actionBusy.value = false; }
}

function onSeek(event) {
  if (remuxPlayer || proxyEnd || sourceStarting.value) { seekDraft.value = Number(event.target.value); return; }
  const el = video.value;
  if (!el || !Number.isFinite(el.duration)) return;
  el.currentTime = Number(event.target.value);
  currentTime.value = el.currentTime;
}

async function onSeekCommit(event) {
  if (!remuxPlayer && !proxyEnd && !sourceStarting.value) return;
  const target = Math.min(Number(event.target.value), Math.max(0, duration.value - .1));
  seekDraft.value = null;
  const el = video.value;
  const shouldPlay = sourceStarting.value ? sourcePlayIntent : remuxPlayer?.starting ? remuxPlayer.playIntent : !el.paused;
  if (proxyEnd && target < proxyEnd - .1) {
    el.currentTime = target;
    currentTime.value = target;
    return;
  }
  if (remuxPlayer && [...Array(el.buffered.length)].some((_, i) => target >= el.buffered.start(i) && target < el.buffered.end(i) - .05)) {
    el.currentTime = target;
    currentTime.value = target;
    return;
  }
  await playAt(target, shouldPlay);
}

function onWheel(event) {
  if (Math.abs(event.deltaY) <= Math.abs(event.deltaX) || event.ctrlKey) return;
  event.preventDefault();
  window.clearTimeout(wheelTimer);
  wheelTimer = window.setTimeout(() => { wheelLocked = false; wheelAccum = 0; }, 180);
  if (wheelLocked) return;
  const scale = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? window.innerHeight : 1;
  wheelAccum += event.deltaY * scale;
  if (Math.abs(wheelAccum) < 40) return;
  wheelLocked = true;
  navigateBy(wheelAccum > 0 ? 1 : -1);
}

function onKeyDown(event) {
  if (event.key === "Escape") {
    event.preventDefault(); event.stopPropagation();
    if (prefsOpen.value) closePrefs();
    else if (landscape.value) void toggleLandscape();
    else closeFeed();
    return;
  }
  if (prefsOpen.value) {
    if (event.key === "Tab") {
      const controls = [...prefsPanel.value.querySelectorAll("button, input:not(:disabled), select")];
      const first = controls[0]; const last = controls[controls.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
    return;
  }
  if (event.isComposing || event.ctrlKey || event.metaKey || event.altKey || event.target?.isContentEditable) return;
  if (event.target?.closest?.("button, input, select, textarea")) return;
  const hotkeys = getEffectiveHotkeys();
  const assigned = Object.entries(hotkeys).find(([, code]) => code === event.code)?.[0];
  if (assigned === "archive" || assigned === "delete") {
    event.preventDefault();
    if (!event.repeat) decide(assigned);
  } else if (assigned === "undo") {
    event.preventDefault();
    if (!event.repeat) void undoRecent();
  } else if (assigned === "next" || assigned === "prev") {
    event.preventDefault();
    if (!event.repeat) navigateBy(assigned === "next" ? 1 : -1);
  } else if ((event.code === "ArrowUp" || event.code === "ArrowDown") && !assigned) {
    event.preventDefault();
    if (!event.repeat) navigateBy(event.code === "ArrowDown" ? 1 : -1);
  } else if (assigned === "preview" || (event.code === "Space" && !assigned)) {
    event.preventDefault();
    togglePlayback();
  }
}

async function warmContinuation() {
  if (continuation || continuationController || !feedPrefs.compressed || !currentManifest || document.hidden) return;
  const controller = new AbortController();
  continuationController = controller;
  const ownGeneration = generation;
  const start = proxyEnd;
  const version = currentManifest.source_version;
  const timeout = setTimeout(() => controller.abort(), 30000);
  try {
    const url = `api/item/${encodeURIComponent(videoId.value)}/feed-fragment?version=${encodeURIComponent(version)}&start=${start}&lightweight=true`;
    const response = await fetch(url, { signal: controller.signal, credentials: "same-origin" });
    if (!response.ok) return;
    const data = await response.arrayBuffer();
    if (generation === ownGeneration && !controller.signal.aborted && data.byteLength <= 16 * 1024 * 1024) continuation = { start, version, data };
  } catch (_) { /* Normal playback can retry the finite window. */ }
  finally { clearTimeout(timeout); if (continuationController === controller) continuationController = null; }
}
function onTimeUpdate() {
  const el = video.value;
  currentTime.value = el?.currentTime || 0;
  if (currentManifest && el?.readyState >= 1 && !sourceStarting.value) saveFeedResume(videoId.value, currentManifest.source_version, currentTime.value);
  const ahead = el?.buffered.length ? el.buffered.end(el.buffered.length - 1) - el.currentTime : 0;
  setFeedWarmPlayback(el && !el.paused ? videoId.value : "", Math.max(0, ahead));
  if (el && !el.paused && proxyEnd && proxyEnd < duration.value - .25 && el.currentTime > proxyEnd - 8) void warmContinuation();
}
function onVisibility() {
  if (document.hidden) {
    motion.cancel();
    pauseUndoTimer();
    suspendedAt = videoId.value;
    resumeTime = video.value?.currentTime || 0;
    video.value?.pause();
    continuationController?.abort(); continuationController = null;
    onTimeUpdate();
    status.value = "paused";
  } else {
    resumeUndoTimer();
    if (videoId.value && (!mediaUrl.value || !video.value?.currentSrc)) {
      resumeShouldPlay = false;
      loadCurrent(videoId.value);
    }
  }
}

function onVideoError(event) {
  if (!mediaUrl.value) return;
  const expected = new URL(mediaUrl.value, document.baseURI).href;
  if (event.currentTarget?.currentSrc !== expected) return;
  if (proxyEnd) {
    const target = video.value?.currentTime || 0;
    forgetFeedPreview(videoId.value);
    failedProxyVersion = currentManifest?.source_version || "";
    void playAt(target, sourcePlayIntent, false);
    return;
  }
  status.value = "poster";
  reason.value = "浏览器无法解码此原片";
  mediaUrl.value = "";
  stopVideo();
}

function onEnded() {
  const el = video.value;
  if (!el) return;
  if (proxyEnd && proxyEnd < duration.value - .25) {
    void playAt(proxyEnd, true, false);
    return;
  }
  if (!proxyEnd && readyFeedPreview(videoId.value, currentManifest?.source_version) && feedPrefs.compressed) {
    void playAt(startSeconds.value, true);
    return;
  }
  if (remuxPlayer) {
    const player = remuxPlayer;
    player.start(startSeconds.value, true).catch(error => { if (remuxPlayer === player && error.name !== "AbortError") failRemux(error); });
    return;
  }
  el.currentTime = startSeconds.value;
  el.play().catch(() => { status.value = "paused"; });
}

function dismissTutorial() {
  tutorial.value = false;
  try { localStorage.setItem("shizhen.feed.tutorial.v1", "1"); } catch (_) { /* optional */ }
}

watch(videoId, loadCurrent, { immediate: true });
watch(() => feedPrefs.saveData, (enabled) => {
  if (enabled) invalidateImageWarm();

});
watch(() => [feedWarm.revision, sourceStarting.value], () => {
  if (!proxyEnd && currentManifest && feedPrefs.compressed && !sourceStarting.value && !document.hidden
      && currentManifest.source_version !== failedProxyVersion
      && ["playing", "paused", "poster"].includes(status.value)) {
    const preview = readyFeedPreview(videoId.value, currentManifest.source_version);
    const time = video.value?.currentTime || 0;
    if (preview && time < preview.seconds - .2) void playAt(time, status.value === "poster" ? sourcePlayIntent : !video.value?.paused);
  }
});
watch(() => feedPrefs.compressed, () => {
  if (currentManifest) void playAt(video.value?.currentTime || 0, !video.value?.paused);
});
onMounted(() => {
  stage.value?.focus();
  document.addEventListener("visibilitychange", onVisibility);
  document.addEventListener("fullscreenchange", onFullscreenChange);
});
onBeforeUnmount(() => {
  generation += 1;
  manifestController?.abort();
  pauseUndoTimer();
  window.clearTimeout(wheelTimer);
  document.removeEventListener("visibilitychange", onVisibility);
  document.removeEventListener("fullscreenchange", onFullscreenChange);
  if (document.fullscreenElement === stage.value || document.fullscreenElement === document.documentElement) {
    document.exitFullscreen().catch(() => {});
    window.screen.orientation?.unlock?.();
  }
  setFeedWarmPlayback("");
  continuationController?.abort(); continuationController = null; continuation = null;
  stopVideo();
});
</script>

<template>
  <main ref="stage" class="feed-stage" :class="{ 'is-wide': landscape }" tabindex="-1" @keydown="onKeyDown">
    <div class="feed-shell" :inert="prefsOpen">
      <header class="feed-header">
        <button class="feed-icon-button" aria-label="返回图片模式" title="返回图片模式" @click="closeFeed()"><FeedIcon name="back" /></button>
        <button class="feed-heading" aria-label="全屏查看" @click="requestFeedFullscreen">待整理<span></span></button>
        <button ref="moreButton" class="feed-icon-button" aria-label="播放偏好" :aria-expanded="prefsOpen" @click="openPrefs"><FeedIcon name="more" /></button>
      </header>
      <section ref="deck" class="feed-canvas" :style="motion.style"
        :class="{ 'is-dragging': motion.dragging, 'is-settling': motion.settling, 'is-horizontal': motion.axis === 'horizontal', 'is-delete': motion.action === 'delete', 'is-archive': motion.action === 'archive' }"
        @click="togglePlayback" @wheel="onWheel" @pointerdown="motion.onPointerDown"
        @pointermove="motion.onPointerMove" @pointerup="motion.onPointerUp" @pointercancel="motion.onCancel" @lostpointercapture="motion.onCancel">
        <div v-if="next || previous" class="feed-under" aria-hidden="true">
          <img v-if="neighborPoster(next || previous)" :src="neighborPoster(next || previous)" alt="" />
          <div class="feed-neighbor-info">{{ next ? '下一条' : '上一条' }}<strong>{{ (next || previous).name }}</strong></div>
        </div>
        <article v-for="slot in [{ delta: -1, item: previous }, { delta: 1, item: next }]" :key="slot.delta" class="feed-neighbor" :style="{ top: `${slot.delta * 100}%` }" aria-hidden="true">
          <template v-if="slot.item">
            <img v-if="neighborPoster(slot.item)" :src="neighborPoster(slot.item)" alt="" />
            <div class="feed-neighbor-info">{{ slot.delta > 0 ? '下一条' : '上一条' }}<strong>{{ slot.item.name }}</strong></div>
          </template>
        </article>
        <article class="feed-card">
          <video ref="video" class="feed-video" :src="mediaUrl || undefined" playsinline :muted="muted" preload="metadata"
            @loadedmetadata="duration = currentManifest?.duration_seconds || video?.duration || duration" @loadeddata="frameReady = true"
            @timeupdate="onTimeUpdate" @play="paused = false; onTimeUpdate()" @pause="paused = true; onTimeUpdate()"
            @waiting="buffering = true" @playing="buffering = false; frameReady = true" @error="onVideoError" @ended="onEnded" />
          <img v-if="poster && (!frameReady || status === 'poster')" class="feed-poster" :src="poster" alt="当前视频截图" />
          <div class="feed-shade"></div>
          <div v-if="status === 'loading' || (buffering && mediaUrl)" class="feed-message"><span class="feed-spinner"></span>正在加载…</div>
          <div v-else-if="status === 'empty'" class="feed-message feed-empty"><FeedIcon name="image" /><strong>{{ emptyText }}</strong><span>返回图片模式可扫描或恢复视频</span></div>
          <div v-else-if="status === 'poster'" class="feed-message feed-unplayable">{{ reason }}<span>仍可删除或归档</span></div>
          <button v-if="mediaUrl && frameReady && paused" class="feed-play-overlay" aria-label="播放" @click.stop="togglePlayback"><FeedIcon name="play" /></button>
          <button v-if="mediaUrl" class="feed-landscape-button" @click.stop="toggleLandscape"><FeedIcon :name="landscape ? 'collapse' : 'expand'" />{{ landscape ? '返回竖屏' : '横屏播放' }}</button>
          <aside class="feed-actions" aria-label="视频操作" @click.stop>
            <button class="feed-action" :disabled="!canDecide" @click="decide('archive')"><FeedIcon name="archive" /><span>归档</span></button>
            <button class="feed-action" :disabled="!canDecide" @click="decide('delete')"><FeedIcon name="delete" /><span>删除</span></button>
            <button class="feed-action" :disabled="actionBusy || motion.busy" @click="undoRecent"><FeedIcon name="undo" /><span>撤销</span></button>
            <button class="feed-action" :disabled="!mediaUrl || !hasAudio" :aria-label="muted ? '开启声音' : '静音'" @click="setFeedPref('muted', !muted)"><FeedIcon :name="muted ? 'mute' : 'sound'" /><span>{{ muted ? '声音' : '静音' }}</span></button>
          </aside>
          <footer class="feed-controls" @click.stop>
            <div class="feed-position" aria-live="polite">{{ current ? `${index} / ${total} · 待整理` : '竖滑' }}</div>
            <div class="feed-filename" :title="current?.name || ''">{{ current?.name || '暂无视频' }}</div>
            <div class="feed-meta">{{ mediaDetails }}<span v-if="audioNotice"> · {{ audioNotice }}</span></div>
            <div class="feed-progress-row">
              <button class="feed-icon-button feed-play-button" :disabled="!mediaUrl" :aria-label="paused ? '播放' : '暂停'" @click="togglePlayback"><FeedIcon :name="paused ? 'play' : 'pause'" /></button>
              <span>{{ timeLabel(seekDraft ?? currentTime) }}</span>
              <input class="feed-progress" type="range" min="0" :max="duration || 1" step="0.1" :value="seekDraft ?? currentTime"
                :style="{ '--feed-progress': `${progressPercent}%` }" :disabled="!mediaUrl || !duration" aria-label="播放进度" @input="onSeek" @change="onSeekCommit" />
              <span>{{ timeLabel(duration) }}</span>
            </div>
            <div class="feed-navigation">
              <button class="feed-icon-button" :disabled="!previous || motion.busy || landscape" aria-label="上一条" @click="navigateBy(-1)"><FeedIcon name="up" /></button>
              <span>{{ landscape ? '轻触画面播放 / 暂停' : '左滑删除 · 右滑归档' }}</span>
              <button class="feed-icon-button" :disabled="!next || motion.busy || landscape" aria-label="下一条" @click="navigateBy(1)"><FeedIcon name="down" /></button>
            </div>
          </footer>
          <div v-if="motion.action" class="feed-stamp" :class="{ 'is-delete': motion.action === 'delete', 'is-archive': motion.action === 'archive', 'is-armed': motion.armed }" :style="{ opacity: motion.progress }" aria-hidden="true">
            <FeedIcon :name="motion.action === 'delete' ? 'delete' : 'archive'" /><strong>{{ motion.action === 'delete' ? '删除' : '归档' }}</strong>
            <span>{{ !canOperate ? '此条暂不可操作' : motion.armed ? `松手${motion.action === 'delete' ? '删除' : '归档'}` : `继续${motion.action === 'delete' ? '左' : '右'}滑` }}</span>
          </div>
        </article>
        <div v-if="motion.boundary" class="feed-boundary">{{ motion.boundary }}</div>
      </section>
      <div v-if="tutorial" class="feed-tutorial" @click.stop><span>上下滑动浏览 · 左滑删除 · 右滑归档</span><button @click="dismissTutorial">知道了</button></div>
    </div>
    <div v-if="prefsOpen" class="feed-prefs-backdrop" @click.self="closePrefs">
      <section ref="prefsPanel" class="feed-prefs-panel" role="dialog" aria-modal="true" aria-labelledby="feed-prefs-title">
        <div class="feed-sheet-handle"></div>
        <header><h2 id="feed-prefs-title">播放偏好</h2><button class="feed-icon-button" aria-label="关闭播放偏好" @click="closePrefs"><FeedIcon name="close" /></button></header>
        <label class="feed-pref-option">起播位置<select :value="feedPrefs.start" @change="setFeedPref('start', $event.target.value)"><option value="preview">截图位置</option><option value="beginning">从头播放</option></select></label>
        <label class="feed-pref-option">省流量<input type="checkbox" :checked="feedPrefs.saveData" @change="setFeedPref('saveData', $event.target.checked)" /></label>
        <label class="feed-pref-option">轻量播放<input type="checkbox" :checked="feedPrefs.compressed" @change="setFeedPref('compressed', !feedPrefs.compressed)" /></label>
        <label class="feed-pref-option">预热附近视频<input type="checkbox" :checked="feedPrefs.preload" :disabled="feedPrefs.saveData || !feedPrefs.compressed" @change="setFeedPref('preload', $event.target.checked)" /></label>
        <p>轻量播放保留整片进度，关闭后使用原片。省流量只预热当前条。</p>
      </section>
    </div>
    <div v-if="undoBanner" class="feed-undo" role="status" @mouseenter="pauseUndoTimer" @mouseleave="resumeUndoTimer" @focusin="pauseUndoTimer" @focusout="resumeUndoTimer">
      <span>{{ undoBanner.action === 'delete' ? '已删除' : '已归档' }}：{{ undoBanner.name }}</span>
      <button :disabled="actionBusy || motion.busy" @click="undoSwipe">撤销本次</button>
    </div>
  </main>
</template>
