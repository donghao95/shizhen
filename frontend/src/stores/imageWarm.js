// ── 滑动窗口预热（设计见 docs/specs/image-warmup/设计.md）────────────
// 展示：只信本地会话快照；服务器状态只合并元数据。
// 预热：fetch 拉字节 → ObjectURL 常驻；切页 <img> 用 blob URL，避免
// 「Image() 加载完即 GC，DOM 重建再打网络」导致的 200–500ms 加载感。
//
// 内部容器刻意保持非响应式（千级 src 的 Set/Map 进 reactive 会拖慢依赖收集），
// 只通过 warmTelemetry 暴露少量计数；blobVersion 每次新 blob 就绪时 +1，
// 让展示层 computed 重新求值、把网络 URL 换成 blob URL。
import { reactive } from "vue";
import { settingNumber } from "../utils/settingsNumbers.js";
import { logger } from "./logger.js";
import { request } from "../api/client.js";

let concurrency = settingNumber("image_warm_concurrency");

const preloadedImageUrls = new Set();
const warmBlobBySrc = new Map();
const imageWarmByVideo = new Map(); // video_id -> Set(src)
const imageWarmTouchedAt = new Map();
const inFlightControllers = new Map(); // src -> AbortController
let imageWarmQueue = [];
let imageWarmActive = 0;
const imageWarmInFlightSrcs = new Set();
let fallbackWindow = null;
let aheadGroups = [];
let expectedFrames = 0;

export const warmTelemetry = reactive({
  blobVersion: 0,
  preloaded: 0,
  blobs: 0,
  active: 0,
  queue: 0,
  lastPreloadAt: 0,
  readyAhead: 0,
});

function syncTelemetry() {
  warmTelemetry.preloaded = preloadedImageUrls.size;
  warmTelemetry.blobs = warmBlobBySrc.size;
  warmTelemetry.active = imageWarmActive;
  warmTelemetry.queue = imageWarmQueue.length;
  let readyAhead = 0;
  for (const video of aheadGroups) {
    if (!isVideoWarmed(video, expectedFrames)) break;
    readyAhead++;
  }
  warmTelemetry.readyAhead = readyAhead;
}

export function previewImageSrc(url, video) {
  if (!url) return "";
  const cacheKey = encodeURIComponent(String(video?.preview_version || 0));
  return `${url}?v=${cacheKey}`;
}

/** 展示用 src：有 blob 用 blob，否则回落网络 URL。依赖 warmTelemetry.blobVersion 刷新。 */
export function displayPreviewSrc(networkSrc) {
  if (!networkSrc) return "";
  return warmBlobBySrc.get(networkSrc) || networkSrc;
}

function releaseWarmBlob(networkSrc) {
  const objectUrl = warmBlobBySrc.get(networkSrc);
  if (objectUrl) {
    URL.revokeObjectURL(objectUrl);
    warmBlobBySrc.delete(networkSrc);
    // 正在展示这个 blob 的组件需要重算 displayPreviewSrc，回落到网络 URL，
    // 否则会一直渲染已 revoke 的 URL（图裂）
    warmTelemetry.blobVersion += 1;
  }
  preloadedImageUrls.delete(networkSrc);
}

function evictImageWarmForVideo(videoId) {
  if (!videoId) return;
  const srcs = imageWarmByVideo.get(videoId);
  if (srcs) {
    srcs.forEach((src) => {
      const controller = inFlightControllers.get(src);
      if (controller) {
        inFlightControllers.delete(src);
        controller.abort();
      }
      releaseWarmBlob(src);
    });
    logger.debug("[warm-evict]", videoId, "dropped", srcs.size, "srcs");
    imageWarmByVideo.delete(videoId);
  }
  imageWarmTouchedAt.delete(videoId);
  imageWarmQueue = imageWarmQueue.filter((job) => job.videoId !== videoId);
  syncTelemetry();
}

/** 延迟清理：给 Z 撤销留窗口；超过保留时间且不是当前条才丢。 */
export function pruneStaleImageWarm(currentVideoId, keepSeconds) {
  const cutoff = Date.now() - 1000 * settingNumber("image_warm_keep_seconds", keepSeconds);
  let evicted = 0;
  for (const videoId of [...imageWarmByVideo.keys()]) {
    if (videoId === currentVideoId) {
      continue;
    }
    const touched = imageWarmTouchedAt.get(videoId) || 0;
    if (touched < cutoff) {
      evictImageWarmForVideo(videoId);
      evicted += 1;
    }
  }
  if (evicted) {
    logger.debug("[warm-prune]", "evicted", evicted, "videos; remaining", imageWarmByVideo.size);
  }
}

// Publish the entire new window before filling any slots. Waiting jobs from a
// previous cursor are replaced; successful blobs and started requests are shared.
function publishWindow(current, ahead, behind, count) {
  aheadGroups = ahead;
  expectedFrames = count;
  const seen = new Set();
  const jobs = [];
  const now = Date.now();
  for (const video of [current, ...ahead, ...behind]) {
    if (!video?.video_id) continue;
    for (const url of video.preview_urls || []) {
      const src = previewImageSrc(url, video);
      if (!src || seen.has(src)) continue;
      seen.add(src);
      let owned = imageWarmByVideo.get(video.video_id);
      if (!owned) imageWarmByVideo.set(video.video_id, owned = new Set());
      owned.add(src);
      imageWarmTouchedAt.set(video.video_id, now);
      if (!preloadedImageUrls.has(src) && !imageWarmInFlightSrcs.has(src)) {
        jobs.push({videoId: video.video_id, src});
      }
    }
  }
  imageWarmQueue = jobs;
  if (jobs.length) warmTelemetry.lastPreloadAt = now;
  pumpImageWarm();
  syncTelemetry();
}

function pumpImageWarm() {
  while (imageWarmActive < concurrency && imageWarmQueue.length) {
    const job = imageWarmQueue.shift();
    if (preloadedImageUrls.has(job.src) || imageWarmInFlightSrcs.has(job.src)) {
      continue;
    }
    imageWarmActive += 1;
    imageWarmInFlightSrcs.add(job.src);
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    if (controller) {
      inFlightControllers.set(job.src, controller);
    }
    syncTelemetry();
    const startedAt = performance.now();
    const finish = (ok, reason, extra) => {
      inFlightControllers.delete(job.src);
      imageWarmInFlightSrcs.delete(job.src);
      imageWarmActive = Math.max(0, imageWarmActive - 1);
      const ms = Math.round(performance.now() - startedAt);
      logger.debug(
        "[warm-pump]",
        ok ? "ok" : "fail",
        job.src.split("/").slice(-2).join("/"),
        `${ms}ms`,
        reason || "",
        extra || "",
        "act",
        imageWarmActive,
        "q",
        imageWarmQueue.length,
      );
      pumpImageWarm();
      syncTelemetry();
    };
    // fetch → blob → ObjectURL：字节留在页面内存，不依赖 HTTP 缓存是否被回收
    const fetchOptions = controller
      ? { credentials: "same-origin", signal: controller.signal }
      : { credentials: "same-origin" };
    fetch(job.src, fetchOptions)
      .then(async (res) => {
        if (!res.ok) throw new Error(`http ${res.status}`);
        const blob = await res.blob();
        if (!imageWarmByVideo.get(job.videoId)?.has(job.src)) {
          // 视频在 fetch 途中被驱逐：不再注册 blob，否则无人负责 revoke（泄漏到刷新）
          finish(false, "evicted");
          return;
        }
        releaseWarmBlob(job.src);
        const objectUrl = URL.createObjectURL(blob);
        warmBlobBySrc.set(job.src, objectUrl);
        preloadedImageUrls.add(job.src);
        // 通知展示层：当前条若还在用网络 URL，立刻换成 blob
        warmTelemetry.blobVersion += 1;
        try {
          const probe = new Image();
          probe.src = objectUrl;
          if (typeof probe.decode === "function") await probe.decode();
        } catch (_) {
          /* decode optional */
        }
        finish(true, "blob", `bytes=${blob.size}`);
      })
      .catch((error) => {
        if (error?.name === "AbortError" || controller?.signal?.aborted) {
          finish(false, "aborted");
          return;
        }
        finish(false, error?.message || "error");
      });
  }
}

// Feed calls this with just the next poster after invalidating the image window.
export function preloadVideoImages(video) {
  publishWindow(video, [], [], 0);
}

export function warmAdjacentImages(snapshot) {
  const {currentVideo, localSessionReady, localVideos, totalVideos, screenshotCount} = snapshot;
  const saved = snapshot.settings || {};
  const ahead = settingNumber("image_warm_ahead", saved.image_warm_ahead);
  const behind = settingNumber("image_warm_behind", saved.image_warm_behind);
  concurrency = settingNumber("image_warm_concurrency", saved.image_warm_concurrency);
  if (!currentVideo?.video_id) {
    invalidateImageWarm();
    return;
  }
  const i = Math.max(0, Number(currentVideo.index) - 1);
  if (localSessionReady) {
    fallbackWindow = null;
    publishWindow(currentVideo, localVideos.slice(i + 1, i + 1 + ahead),
      localVideos.slice(Math.max(0, i - behind), i).reverse(), screenshotCount);
    return;
  }

  // Cold start: don't delay the visible group while fetching neighbour metadata.
  // One contiguous range gives ahead/behind a common list snapshot. Only the
  // latest request may publish, including when the session hydrates meanwhile.
  const key = JSON.stringify([currentVideo.video_id, i, totalVideos, currentVideo.preview_version,
    currentVideo.preview_urls, currentVideo.is_busy, screenshotCount, ahead, behind]);
  if (fallbackWindow?.key === key) {
    publishWindow(currentVideo, fallbackWindow.ahead, fallbackWindow.behind, screenshotCount);
    return;
  }
  const window = {key, ahead: [], behind: []};
  fallbackWindow = window;
  publishWindow(currentVideo, [], [], screenshotCount);
  const start = Math.max(0, i - behind);
  const end = Math.min(totalVideos, i + 1 + ahead);
  const count = end - start;
  if (count <= 1) return;
  request(`api/videos?start=${start}&count=${count}`)
    .then(({items}) => {
      if (fallbackWindow !== window) return;
      const byIndex = new Map((items || []).filter(v => (v.status || "pending") === "pending")
        .map(v => [Number(v.index) - 1, v]));
      if (byIndex.get(i)?.video_id !== currentVideo.video_id) {
        fallbackWindow = null;
        return;
      }
      window.ahead = Array.from({length: end - i - 1}, (_, j) => byIndex.get(i + j + 1));
      window.behind = Array.from({length: i - start}, (_, j) => byIndex.get(i - j - 1));
      publishWindow(currentVideo, window.ahead, window.behind, screenshotCount);
    })
    .catch(error => {
      if (fallbackWindow === window) fallbackWindow = null;
      logger.debug("image warm metadata failed", error);
    });
}

export function invalidateImageWarm() {
  fallbackWindow = null;
  aheadGroups = [];
  imageWarmQueue.length = 0;
  syncTelemetry();
}

export function isVideoWarmed(video, count) {
  const urls = video?.preview_urls || [];
  return !video?.is_busy && count > 0 && urls.length >= count && new Set(urls).size === urls.length &&
    urls.every(url => url && warmBlobBySrc.has(previewImageSrc(url, video)));
}

export function warmStats() {
  return {
    preloaded: preloadedImageUrls.size,
    blobs: warmBlobBySrc.size,
    cachedVideos: imageWarmByVideo.size,
  };
}

/** 记录最近预览图的 resource timing（命中磁盘缓存 vs 网络）。 */
export function logPreviewResourceTiming(limit = 16) {
  try {
    const entries = performance
      .getEntriesByType("resource")
      .filter((e) => e.name.includes("/api/previews/"))
      .slice(-limit);
    entries.forEach((e) => {
      const short = e.name.split("/api/previews/")[1] || e.name;
      const cached = e.transferSize === 0 && e.decodedBodySize > 0;
      logger.debug(
        "[perf preview]",
        short,
        "dur",
        Math.round(e.duration),
        "ms",
        "xfer",
        e.transferSize,
        "decoded",
        e.decodedBodySize,
        cached ? "HIT" : "NET",
      );
    });
  } catch (_) {
    /* ignore */
  }
}
