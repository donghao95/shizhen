// ── Live 预览（截图短片段，有声）────────────────────────────────
// 悬停 / 点击触发：POST live-preview 生成 → fetch blob →
// ObjectURL → <video> 循环播放，覆盖在截图上（CSS 层叠对齐，不再做
// rect 测量）。自动播声音被浏览器拦截时降级静音并显示「开启声音」。
// 状态机与令牌防乱序（pendingToken），缓存按 videoId 隔离。
import { watch } from "vue";
import { settingNumber } from "../utils/settingsNumbers.js";
import { state as appState, onCurrentVideoChanged } from "./app.js";
import { request } from "../api/client.js";
import { showToast } from "./toast.js";
import { logger } from "./logger.js";

function liveSetting(key) {
  return settingNumber(key, appState.data?.settings?.[key]);
}

function liveQuery() {
  return `seconds=${liveSetting("live_duration_seconds")}&width=${liveSetting("live_width")}&crf=${liveSetting("live_crf")}`;
}

export const livePreviewState = {
  timer: 0,
  activeSlot: null,
  pendingSlot: null,
  ready: new Map(),
  failed: new Map(),
  lastVideoId: "",
  pendingToken: 0,
  objectUrls: new Map(),
};

function livePreviewEnabled() {
  const settings = appState.data?.settings;
  return settings ? settings.live_preview !== false : true;
}

function extractPreviewShotName(src) {
  if (!src) return "";
  // blob: URL 只有 UUID，不能当截图文件名；必须用 data-preview-key（网络 URL）
  if (String(src).startsWith("blob:")) return "";
  const path = String(src).split("?")[0];
  const name = path.split("/").pop() || "";
  if (!name || name.includes("..")) return "";
  if (!/\.(jpe?g|png|webp)$/i.test(name)) return "";
  return name;
}

function getActiveVideoIdForLive() {
  return appState.data?.current_video?.video_id || "";
}

// 与 request() 一致用相对路径：网关挂 /app/shizhen 时，
// 用 location.href 拼绝对路径会丢掉前缀（/app/shizhen → /app/...）导致 404。
function liveMediaUrl(videoId, shotName, query) {
  return `api/item/${encodeURIComponent(videoId)}/live-media/${encodeURIComponent(shotName)}?${query}`;
}

function resetLiveCacheForVideo(videoId) {
  if (livePreviewState.lastVideoId !== videoId) {
    revokeAllLiveObjectUrls();
    livePreviewState.ready.clear();
    livePreviewState.failed.clear();
    livePreviewState.lastVideoId = videoId || "";
  }
}

function revokeAllLiveObjectUrls() {
  for (const url of livePreviewState.objectUrls.values()) {
    try {
      URL.revokeObjectURL(url);
    } catch (_) {
      /* ignore */
    }
  }
  livePreviewState.objectUrls.clear();
}

function getSlotVideo(slot) {
  return slot?.querySelector("video[data-live-video]") || null;
}

function getSlotSpinner(slot) {
  return slot?.querySelector(".live-spinner") || null;
}

function setLiveUnlockUi(slot, visible) {
  if (!slot) return;
  const btn = slot.querySelector(".live-unlock");
  btn?.classList.toggle("is-visible", Boolean(visible));
}

function describeVideoError(video) {
  const err = video && video.error;
  if (!err) return "no-media-error";
  const map = {
    1: "MEDIA_ERR_ABORTED",
    2: "MEDIA_ERR_NETWORK",
    3: "MEDIA_ERR_DECODE",
    4: "MEDIA_ERR_SRC_NOT_SUPPORTED",
  };
  return `${map[err.code] || err.code}`;
}

function showLiveVisual(slot, video) {
  if (!slot || !video) return;
  video.classList.add("is-visible");
  slot.classList.add("is-live-active");
}

function hideLiveVisual(slot) {
  if (!slot) return;
  const video = getSlotVideo(slot);
  if (video) {
    try {
      video.pause();
    } catch (_) {
      /* ignore */
    }
    video.classList.remove("is-visible");
  }
  slot.classList.remove("is-live-active");
  setLiveUnlockUi(slot, false);
}

export function hardTeardownLiveSlot(slot) {
  if (!slot) return;
  slot.classList.remove("is-live-active");
  setLiveUnlockUi(slot, false);
  const spinner = getSlotSpinner(slot);
  if (spinner) {
    spinner.classList.remove("is-visible");
  }
  const video = getSlotVideo(slot);
  if (video) {
    try {
      video.pause();
    } catch (_) {
      /* ignore */
    }
    video.removeAttribute("src");
    try {
      video.load();
    } catch (_) {
      /* ignore */
    }
    video.classList.remove("is-visible");
  }
}

export function stopLivePreview({ clearCache = false } = {}) {
  livePreviewState.pendingToken += 1;
  if (livePreviewState.timer) {
    window.clearTimeout(livePreviewState.timer);
    livePreviewState.timer = 0;
  }
  livePreviewState.pendingSlot = null;
  const slot = livePreviewState.activeSlot;
  livePreviewState.activeSlot = null;
  hardTeardownLiveSlot(slot);
  if (clearCache) {
    revokeAllLiveObjectUrls();
    livePreviewState.ready.clear();
    livePreviewState.failed.clear();
  }
}

/** 当前视频切换时调用：换缓存 + 停止进行中的播放（保留 ready/objectUrl 复用则由 videoId 隔离）。 */
export function ensurePreviewLiveDom() {
  const videoId = getActiveVideoIdForLive();
  if (!videoId) {
    return;
  }
  const prevId = livePreviewState.lastVideoId;
  resetLiveCacheForVideo(videoId);
  if (prevId && prevId !== videoId) {
    stopLivePreview({ clearCache: false });
  }
}

function scheduleLivePreview(slot) {
  if (appState.data?.settings?.live_hover_enabled === false || !livePreviewEnabled() || !slot || slot.classList.contains("preview-placeholder")) {
    return;
  }
  if (!slot.querySelector("img[data-preview-image]")) {
    return;
  }

  if (livePreviewState.activeSlot === slot) {
    const existing = getSlotVideo(slot);
    if (existing && existing.getAttribute("src")) {
      existing.muted = Boolean(appState.data?.settings?.live_muted);
      setLiveUnlockUi(slot, existing.muted);
      existing
        .play()
        .then(() => {
          showLiveVisual(slot, existing);
        })
        .catch(() => {
          existing.muted = true;
          existing
            .play()
            .then(() => {
              showLiveVisual(slot, existing);
              setLiveUnlockUi(slot, true);
            })
            .catch(() => {});
        });
    }
    return;
  }

  if (livePreviewState.pendingSlot === slot && livePreviewState.timer) {
    return;
  }

  if (livePreviewState.timer) {
    window.clearTimeout(livePreviewState.timer);
  }
  livePreviewState.pendingSlot = slot;
  livePreviewState.timer = window.setTimeout(() => {
    livePreviewState.timer = 0;
    livePreviewState.pendingSlot = null;
    void startLivePreview(slot);
  }, liveSetting("live_hover_delay_ms"));
}

function cancelLivePreviewForSlot(slot) {
  if (livePreviewState.timer) {
    window.clearTimeout(livePreviewState.timer);
    livePreviewState.timer = 0;
  }
  if (livePreviewState.pendingSlot === slot) {
    livePreviewState.pendingSlot = null;
  }
  if (livePreviewState.activeSlot === slot) {
    livePreviewState.pendingToken += 1;
    hideLiveVisual(slot);
  }
}

async function requestLiveClip(videoId, shotName, query, token) {
  const key = `${videoId}|${shotName}|${query}`;
  if (livePreviewState.ready.has(key)) {
    return livePreviewState.ready.get(key);
  }
  if (livePreviewState.failed.has(key)) {
    return null;
  }
  const result = await request(
    `api/item/${encodeURIComponent(videoId)}/live-preview/${encodeURIComponent(shotName)}?${query}`,
    { method: "POST", body: "{}" },
  );
  if (token !== livePreviewState.pendingToken) return null;
  if (result && result.ready) {
    // 固定走 live-media/{shot.jpg}：previews 上的 live 文件名会被再套一层 .live.v2 而 404
    const mediaUrl = liveMediaUrl(videoId, shotName, query);
    livePreviewState.ready.set(key, mediaUrl);
    livePreviewState.failed.delete(key);
    return mediaUrl;
  }
  livePreviewState.failed.set(key, true);
  const message = (result && result.error) || "Live 预览生成失败";
  showToast(message, "error");
  return null;
}

async function fetchLiveObjectUrl(mediaUrl) {
  const response = await fetch(mediaUrl, {
    headers: { Accept: "video/mp4,*/*" },
  });
  if (!response.ok) {
    throw new Error(`live media HTTP ${response.status}`);
  }
  const blob = await response.blob();
  if (!blob || !blob.size) {
    throw new Error("live media empty body");
  }
  return URL.createObjectURL(blob);
}

function waitForVideoReady(video, timeoutMs = 8000) {
  if (video.readyState >= 2) {
    return Promise.resolve();
  }
  return new Promise((resolve, reject) => {
    const timer = window.setTimeout(() => {
      cleanup();
      reject(new Error(`live media timeout readyState=${video.readyState}`));
    }, timeoutMs);
    const onReady = () => {
      cleanup();
      resolve();
    };
    const onError = () => {
      cleanup();
      reject(new Error(`live media element error ${describeVideoError(video)}`));
    };
    const cleanup = () => {
      window.clearTimeout(timer);
      video.removeEventListener("loadeddata", onReady);
      video.removeEventListener("canplay", onReady);
      video.removeEventListener("error", onError);
    };
    video.addEventListener("loadeddata", onReady);
    video.addEventListener("canplay", onReady);
    video.addEventListener("error", onError);
  });
}

async function assignLiveSource(slot, videoId, shotName, query, token) {
  const key = `${videoId}|${shotName}|${query}`;
  const mediaUrl = livePreviewState.ready.get(key) || liveMediaUrl(videoId, shotName, query);
  let objectUrl = livePreviewState.objectUrls.get(key);
  if (!objectUrl) {
    objectUrl = await fetchLiveObjectUrl(mediaUrl);
    if (token !== livePreviewState.pendingToken || !slot.isConnected) {
      URL.revokeObjectURL(objectUrl);
      return null;
    }
    const cached = livePreviewState.objectUrls.get(key);
    if (cached) {
      URL.revokeObjectURL(objectUrl);
      objectUrl = cached;
    } else {
      livePreviewState.objectUrls.set(key, objectUrl);
    }
  }
  const video = getSlotVideo(slot);
  if (!video) return null;
  if (video.getAttribute("src") !== objectUrl) {
    video.setAttribute("src", objectUrl);
    try {
      video.load();
    } catch (_) {
      /* ignore */
    }
  }
  await waitForVideoReady(video);
  return video;
}

async function playLiveVideo(slot, { preferSound = true } = {}) {
  const video = getSlotVideo(slot);
  if (!video || !video.getAttribute("src")) return false;
  video.loop = true;
  video.playsInline = true;

  if (preferSound) {
    video.muted = false;
    try {
      await video.play();
      showLiveVisual(slot, video);
      setLiveUnlockUi(slot, false);
      return true;
    } catch (error) {
      logger.warn("live sound play failed", error, describeVideoError(video));
      try {
        video.muted = true;
        await video.play();
        showLiveVisual(slot, video);
        setLiveUnlockUi(slot, true);
        showToast("浏览器拦截了自动播放声音，已静音预览；可点击「开启声音」", "info");
        return true;
      } catch (mutedError) {
        logger.warn("live muted play failed", mutedError, describeVideoError(video));
        setLiveUnlockUi(slot, true);
        showToast(`无法播放 Live 预览（${describeVideoError(video)}）`, "error");
        return false;
      }
    }
  }

  video.muted = true;
  try {
    await video.play();
    showLiveVisual(slot, video);
    setLiveUnlockUi(slot, true);
    return true;
  } catch (error) {
    logger.warn("live muted-only play failed", error, describeVideoError(video));
    setLiveUnlockUi(slot, true);
    showToast(`无法播放 Live 预览（${describeVideoError(video)}）`, "error");
    return false;
  }
}

/** 「开启声音」按钮：对当前激活槽位解除静音。 */
export async function unlockLiveSound() {
  const slot = livePreviewState.activeSlot;
  if (!slot || !slot.isConnected) {
    showToast("请将鼠标停在截图上再开启声音", "error");
    return;
  }
  const img = slot.querySelector("img[data-preview-image]");
  // preview-key 始终是网络 URL（含 shot_01.jpg）；img.src 可能是 blob:
  const src = slot.dataset.previewKey || img?.getAttribute("src") || "";
  const shotName = extractPreviewShotName(src);
  const videoId = getActiveVideoIdForLive();
  if (!videoId || !shotName) {
    showToast("Live 尚未就绪，请先悬停截图", "error");
    return;
  }

  const token = livePreviewState.pendingToken;
  try {
    const video = await assignLiveSource(slot, videoId, shotName, liveQuery(), token);
    if (!video || token !== livePreviewState.pendingToken) return;
    video.muted = false;
    await video.play();
    showLiveVisual(slot, video);
    setLiveUnlockUi(slot, false);
  } catch (error) {
    if (token !== livePreviewState.pendingToken) return;
    logger.warn("live unlock failed", error);
    const video = getSlotVideo(slot);
    try {
      if (video) {
        video.muted = true;
        await video.play();
        showLiveVisual(slot, video);
        showToast("声音仍被拦截，已保持静音预览", "info");
        return;
      }
    } catch (_) {
      /* ignore */
    }
    showToast(`无法播放 Live 预览（${String(error?.message || error)}）`, "error");
  }
}

async function startLivePreview(slot) {
  const preferSound = !appState.data?.settings?.live_muted;
  if (!livePreviewEnabled() || !slot || !slot.isConnected) {
    return;
  }
  const videoId = getActiveVideoIdForLive();
  const img = slot.querySelector("img[data-preview-image]");
  const src = slot.dataset.previewKey || img?.getAttribute("src") || "";
  const shotName = extractPreviewShotName(src);
  if (!videoId || !shotName) {
    return;
  }

  if (livePreviewState.activeSlot && livePreviewState.activeSlot !== slot) {
    hardTeardownLiveSlot(livePreviewState.activeSlot);
  }
  livePreviewState.activeSlot = slot;
  const token = ++livePreviewState.pendingToken;

  const spinner = getSlotSpinner(slot);
  if (spinner) {
    spinner.classList.add("is-visible");
  }

  try {
    const query = liveQuery();
    const url = await requestLiveClip(videoId, shotName, query, token);
    if (!url || token !== livePreviewState.pendingToken || livePreviewState.activeSlot !== slot || !slot.isConnected) {
      return;
    }
    await assignLiveSource(slot, videoId, shotName, query, token);
    if (token !== livePreviewState.pendingToken || livePreviewState.activeSlot !== slot || !slot.isConnected) {
      return;
    }
    await playLiveVideo(slot, { preferSound });
    if (token !== livePreviewState.pendingToken || livePreviewState.activeSlot !== slot) {
      hideLiveVisual(slot);
    }
  } catch (error) {
    logger.warn("live preview start failed", error);
    if (token === livePreviewState.pendingToken) {
      setLiveUnlockUi(slot, true);
      showToast(`无法播放 Live 预览（${String(error?.message || error)}）`, "error");
    }
  } finally {
    if (spinner && token === livePreviewState.pendingToken) {
      spinner.classList.remove("is-visible");
    }
  }
}

// ── PreviewSlot 组件事件入口 ──

export function liveMouseEnter(slot) {
  scheduleLivePreview(slot);
}

export function liveMouseLeave(slot) {
  cancelLivePreviewForSlot(slot);
}

export function liveClick(slot) {
  if (!livePreviewEnabled()) return;
  if (!slot || slot.classList.contains("preview-placeholder")) return;
  if (!slot.querySelector("img[data-preview-image]")) return;
  if (livePreviewState.timer) {
    window.clearTimeout(livePreviewState.timer);
    livePreviewState.timer = 0;
  }
  livePreviewState.pendingSlot = null;
  if (livePreviewState.activeSlot && !livePreviewState.activeSlot.isConnected) {
    livePreviewState.activeSlot = null;
  }
  if (livePreviewState.activeSlot === slot && slot.classList.contains("is-live-active")) {
    livePreviewState.pendingToken += 1;
    hideLiveVisual(slot);
    livePreviewState.activeSlot = null;
    return;
  }
  void startLivePreview(slot);
}

// 当前视频切换（含删除/归档/导航/扫描重置）时停掉进行中的 Live
onCurrentVideoChanged(() => {
  ensurePreviewLiveDom();
  stopLivePreview({ clearCache: false });
});

// A settings save can arrive while generation or a blob download is in flight.
watch([liveQuery, livePreviewEnabled, () => appState.data?.settings?.live_hover_enabled,
  () => appState.data?.settings?.live_muted], () => stopLivePreview({ clearCache: true }), { flush: "sync" });
