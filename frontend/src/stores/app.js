// ── 应用核心状态 ────────────────────────────────────────────────
// 服务端快照（videos/all = 扫描列表，含已处理条目）+ 本地待审查工作集：
// 审查流只操作 status === "pending" 的条目；归档/删除/原地整理把它们移出
// 工作集（服务端只改状态、条目仍在快照里，撤回是恢复它们的唯一入口）。
// 浏览顺序完全由本地工作集驱动（乐观导航/处理），服务器状态只做元数据
// 合并（busy 标记、新截图、字幕）与 revision 排序（SSE/轮询/操作响应可能
// 乱序，服务端 state_revision 是唯一顺序）。
import { computed, reactive, watch } from "vue";
import { request } from "../api/client.js";
import { logger } from "./logger.js";
import { showToast } from "./toast.js";
import {
  invalidateImageWarm,
  isVideoWarmed,
  logPreviewResourceTiming,
  preloadVideoImages,
  pruneStaleImageWarm,
  warmAdjacentImages,
} from "./imageWarm.js";
import {
  currentScreenshotCount,
  settingsDirty,
  syncSettingsFromServer,
} from "./settings.js";
import { viewport } from "./viewport.js";
import { feedState, feedPrefs } from "./feed.js";
import { syncFeatures } from "./features.js";
import { isBusyActionUrl, isApiActionUrl, isDestructiveActionUrl, actionKindOf } from "../utils/endpoints.js";
import { buildMediaDetailLines, buildMediaMetaParts, clampScreenshotCount } from "../utils/format.js";
import { stageLabels } from "../utils/statusModel.js";

export const state = reactive({
  data: null, // 当前展示的 DashboardState（本地合并后的）
  currentVideoId: null,
  localVideos: [], // 待审查工作集（快照里 status === "pending" 的子集）
  localPosition: -1,
  localSessionReady: false,
  snapshotTotal: 0, // 服务端快照总条数（含已处理），顶栏「共 N」
  bootLoading: true,
  bootError: "",
  undoInFlight: false,
});

// 非响应式容器（高频读写，不进依赖收集）
export const pendingOperations = reactive(new Map()); // operation_id -> { videoId, action, entry }

let lastStateEpoch = "";
let lastBoundStateVersion = 0;
let localListRefreshInFlight = false;
let localListRefreshPending = false;
let localListRefreshGeneration = 0;
const mediaProbeRequested = new Set();
const videoChangedCallbacks = [];

/** Live 预览等模块订阅「当前视频切换」事件（避免与 live 模块循环依赖）。 */
export function onCurrentVideoChanged(callback) {
  videoChangedCallbacks.push(callback);
  return () => {
    const index = videoChangedCallbacks.indexOf(callback);
    if (index >= 0) videoChangedCallbacks.splice(index, 1);
  };
}

function fireCurrentVideoChanged() {
  videoChangedCallbacks.forEach((cb) => {
    try {
      cb();
    } catch (error) {
      logger.warn("video-changed callback failed", error);
    }
  });
}

export function previewCountOf(video) {
  return Array.isArray(video?.preview_urls) ? video.preview_urls.length : 0;
}

/** 审查流只装待审查条目；已处理（archived/deleted/done）不进工作集。 */
function pendingOnly(videos) {
  return (Array.isArray(videos) ? videos : []).filter((video) => (video?.status || "pending") === "pending");
}

export function currentLocalVideo() {
  if (!state.localSessionReady || state.localPosition < 0) return null;
  return state.localVideos[state.localPosition] || null;
}

function reindexLocalVideos() {
  const total = state.localVideos.length;
  state.localVideos = state.localVideos.map((video, index) =>
    video.index === index + 1 && video.total === total ? video : { ...video, index: index + 1, total },
  );
  if (total === 0) {
    state.localPosition = -1;
  } else {
    state.localPosition = Math.max(
      0,
      Math.min(total - 1, state.localPosition < 0 ? 0 : state.localPosition),
    );
  }
}

function warmSnapshot() {
  return {
    currentVideo: state.data?.current_video,
    totalVideos: Number(state.data?.total_videos || 0),
    screenshotCount: Number(state.data?.settings?.screenshot_count || 4),
    settings: state.data?.settings,
    localSessionReady: state.localSessionReady,
    localVideos: state.localVideos,
  };
}

watch(() => feedState.open, (open) => {
  invalidateImageWarm();
  if (!open && currentLocalVideo()) {
    warmAdjacentImages(warmSnapshot());
  }
});

function bindLocalView(options = {}) {
  if (!state.data || !state.localSessionReady) return;
  const video = currentLocalVideo();
  // total_videos 保持服务端快照总条数（「共 N」）；待审查数由工作集长度给出
  state.data = {
    ...state.data,
    current_video: video,
    pending_videos: state.localVideos.length,
    remaining_videos: video ? state.localVideos.length - state.localPosition : 0,
  };
  const previousId = state.currentVideoId;
  state.currentVideoId = video?.video_id || null;
  if (previousId !== state.currentVideoId) {
    logger.debug(
      "[bind-local]",
      "switch",
      previousId || "-",
      "->",
      state.currentVideoId || "-",
      "previews",
      previewCountOf(video),
      "dur",
      video?.duration_seconds || 0,
      "w",
      video?.width || 0,
    );
    fireCurrentVideoChanged();
  }
  if (video) {
    if (feedState.open) {
      invalidateImageWarm();
      if (!feedPrefs.saveData) {
        const next = state.localVideos[state.localPosition + 1];
        if (next?.preview_urls?.[0]) preloadVideoImages({ ...next, preview_urls: next.preview_urls.slice(0, 1) });
      }
    } else {
      warmAdjacentImages(warmSnapshot());
    }
    ensureMediaMetaIfNeeded(video);
  } else {
    invalidateImageWarm();
  }
  pruneStaleImageWarm(state.currentVideoId, state.data?.settings?.image_warm_keep_seconds);
}

function removeLocalVideo(videoId) {
  const index = state.localVideos.findIndex((video) => video.video_id === videoId);
  if (index < 0) return null;
  const currentId = currentLocalVideo()?.video_id || null;
  const [removed] = state.localVideos.splice(index, 1);
  reindexLocalVideos();
  if (currentId && currentId !== videoId) {
    const preserved = state.localVideos.findIndex((video) => video.video_id === currentId);
    if (preserved >= 0) state.localPosition = preserved;
  }
  bindLocalView();
  return { video: removed, index };
}

function restoreLocalVideo(entry, preferredCurrentId) {
  if (!entry?.video || state.localVideos.some((video) => video.video_id === entry.video.video_id)) return;
  state.localVideos.splice(Math.max(0, Math.min(entry.index, state.localVideos.length)), 0, entry.video);
  reindexLocalVideos();
  const preserved = preferredCurrentId
    ? state.localVideos.findIndex((video) => video.video_id === preferredCurrentId)
    : -1;
  state.localPosition = preserved >= 0 ? preserved : Math.min(entry.index, state.localVideos.length - 1);
  bindLocalView();
}

/** 在途动作的 video_id：列表刷新响应可能仍把它们算作待审查，先挡掉。 */
function inflightActionVideoIds() {
  const excluded = new Set();
  for (const item of pendingOperations.values()) {
    if (item?.videoId) excluded.add(item.videoId);
  }
  return excluded;
}
function scheduleLocalListRefresh() {
  if (!state.localSessionReady) return;
  if (localListRefreshInFlight) {
    // 在途刷新期间的再次请求不能丢：置尾随标记，完成后补跑一次
    localListRefreshPending = true;
    return;
  }
  // 有在途删除/归档时不要全量拉列表：响应可能仍含该条
  if (pendingOperations.size > 0) {
    logger.debug("[list-refresh]", "skip: pending ops", pendingOperations.size);
    return;
  }
  localListRefreshInFlight = true;
  const generation = (localListRefreshGeneration = (localListRefreshGeneration || 0) + 1);
  const excludedAtStart = inflightActionVideoIds();
  logger.debug("[list-refresh]", "start gen", generation, "exclude", [...excludedAtStart]);
  request("api/videos/all")
    .then((videos) => {
      if (generation !== localListRefreshGeneration) {
        logger.debug("[list-refresh]", "drop stale gen", generation);
        return;
      }
      // 过滤用「请求开始快照 ∪ 应用时在途集合」：请求飞行期间新处理的条目不在
      // 开始快照里，服务器旧响应会把它当待审查复活到工作集
      const excludedNow = inflightActionVideoIds();
      // The user may navigate or undo while this request is in flight.
      // Preserve the cursor at response time, not the one at request start.
      applyLocalVideoList(videos, currentLocalVideo()?.video_id || null, new Set([...excludedAtStart, ...excludedNow]));
    })
    .catch((error) => logger.warn("local video list refresh failed", error))
    .finally(() => {
      localListRefreshInFlight = false;
      if (localListRefreshPending) {
        localListRefreshPending = false;
        scheduleLocalListRefresh();
      }
    });
}

function applyLocalVideoList(videos, preferredCurrentId = null, excludedIds = null) {
  const excluded = excludedIds || inflightActionVideoIds();
  const raw = Array.isArray(videos) ? videos : [];
  state.snapshotTotal = raw.length;
  const filtered = pendingOnly(raw).filter((video) => !excluded.has(video.video_id));
  if (filtered.length !== raw.length) {
    logger.info(
      "[list-refresh]",
      "filtered",
      raw.length - filtered.length,
      "processed/inflight ids; n",
      raw.length,
      "-> pending",
      filtered.length,
    );
  }
  state.localVideos = filtered;
  reindexLocalVideos();
  const preserved = preferredCurrentId
    ? state.localVideos.findIndex((video) => video.video_id === preferredCurrentId)
    : -1;
  if (preserved >= 0) state.localPosition = preserved;
  bindLocalView();
}

function applyOptimisticNavigation(offset) {
  if (!state.localSessionReady || !state.localVideos.length) return false;
  const next = Math.max(0, Math.min(state.localVideos.length - 1, state.localPosition + offset));
  if (next === state.localPosition) {
    logger.debug("[nav]", "noop at edge", "pos", state.localPosition, "offset", offset, "n", state.localVideos.length);
    return true;
  }
  const prev = state.localVideos[state.localPosition];
  const target = state.localVideos[next];
  logger.info(
    "[nav]",
    offset > 0 ? "next" : "prev",
    `${state.localPosition + 1}->${next + 1}/${state.localVideos.length}`,
    "from",
    prev?.name || "",
    "to",
    target?.name || "",
    "previews",
    previewCountOf(target),
    "dur",
    target?.duration_seconds || 0,
    "warmed",
    isVideoWarmed(target, state.data?.settings?.screenshot_count || 4) ? "yes" : "no",
  );
  state.localPosition = next;
  const span = logger.time("bindLocalView-nav");
  bindLocalView();
  span.end("video", target?.video_id);
  logPreviewResourceTiming();
  return true;
}

/** Current item lacks ffprobe meta (old library) → ask server to backfill once. */
function ensureMediaMetaIfNeeded(video) {
  if (!video?.video_id) return;
  const dur = Number(video.duration_seconds) || 0;
  const w = Number(video.width) || 0;
  if (dur > 0 && w > 0) {
    logger.debug("[probe-meta]", "skip cached", video.video_id, "dur", dur, "w", w);
    return;
  }
  if (mediaProbeRequested.has(video.video_id)) {
    logger.debug("[probe-meta]", "skip already requested", video.video_id);
    return;
  }
  mediaProbeRequested.add(video.video_id);
  const span = logger.time("probe-meta");
  logger.info(
    "[probe-meta]",
    "request",
    video.video_id,
    "name",
    video.name || "",
    "dur",
    dur,
    "w",
    w,
    "previews",
    previewCountOf(video),
  );
  request(`api/item/${encodeURIComponent(video.video_id)}/probe-meta`, { method: "POST", body: "{}" })
    .then((meta) => {
      span.end("ok", "dur", meta?.duration_seconds, "w", meta?.width);
      if (!meta || !state.localSessionReady) return;
      const idx = state.localVideos.findIndex((item) => item.video_id === video.video_id);
      if (idx < 0) return;
      state.localVideos[idx] = { ...state.localVideos[idx], ...meta };
      if (state.currentVideoId === video.video_id) {
        bindLocalView({ render: false });
      }
    })
    .catch((error) => {
      mediaProbeRequested.delete(video.video_id);
      span.end("fail", error?.message || error);
      logger.warn("[probe-meta]", "failed", video.video_id, error?.message || error);
    });
}

export function isScanRunning(data) {
  const s = data?.scan?.state;
  return s === "running" || s === "stopping";
}

export function isQueueRunning(data) {
  const s = data?.queue?.state;
  return s === "running" || s === "stopping";
}

export function isActivityActive(data) {
  const scan = data?.scan?.state || "idle";
  const queue = data?.queue?.state || "idle";
  const bulk = Boolean(data?.bulk_cleanup_progress?.active);
  return ["running", "stopping"].includes(scan) || ["running", "stopping"].includes(queue) || bulk;
}

/**
 * 合流服务器状态。options:
 * - preserveDirty: 设置草稿 dirty 时跳过表单回填
 * - force: 无视 revision 排序强行覆盖（首包/导航）
 * - preserveLocal: 用本地清单覆盖 current_video（默认 = 本地会话就绪）
 */
export function bindState(data, options = {}) {
  const { preserveDirty = true, force = false, preserveLocal = state.localSessionReady } = options;
  // SSE、轮询和操作响应可能乱序；服务端 revision 是唯一的状态顺序。
  const epoch = String(data?.state_epoch || "");
  if (epoch && epoch !== lastStateEpoch) {
    // A process restart resets state_revision.  Reset the client watermark
    // only when the server explicitly reports a new epoch.
    lastStateEpoch = epoch;
    lastBoundStateVersion = 0;
  }
  const hasRevision = data?.state_revision !== undefined && data?.state_revision !== null;
  const version = hasRevision
    ? Number(data.state_revision)
    : Math.max(
        Number(data?.queue?.updated_at || 0),
        Number(data?.scan?.updated_at || 0),
        Number(data?.bulk_cleanup_progress?.updated_at || 0),
      );
  if (!force && version && version < lastBoundStateVersion) return;
  if (version) lastBoundStateVersion = Math.max(lastBoundStateVersion, version);
  const prevVideoId = state.currentVideoId;
  const previousData = state.data;
  let displayData = data;
  if (preserveLocal && state.localSessionReady) {
    // Merge server-side metadata (busy flag, newly generated previews,
    // subtitles) into the matching local item without moving the local
    // cursor.  This keeps the browser-driven order while still reflecting
    // background work immediately.
    const incoming = data?.current_video;
    if (incoming?.video_id) {
      const incomingIndex = state.localVideos.findIndex((video) => video.video_id === incoming.video_id);
      if (incomingIndex >= 0) {
        state.localVideos[incomingIndex] = {
          ...state.localVideos[incomingIndex],
          ...incoming,
          index: incomingIndex + 1,
          total: state.localVideos.length,
        };
      }
    }
    const localVideo = currentLocalVideo();
    displayData = {
      ...data,
      current_video: localVideo,
      total_videos: state.snapshotTotal || Number(data.total_videos || 0),
      pending_videos: state.localVideos.length,
      remaining_videos: localVideo ? state.localVideos.length - state.localPosition : 0,
    };
  } else if (data.current_video && state.localVideos.length) {
    const localIndex = state.localVideos.findIndex((video) => video.video_id === data.current_video.video_id);
    if (localIndex >= 0) state.localPosition = localIndex;
  }
  state.data = displayData;
  if (state.bootError) state.bootError = "";
  syncFeatures(displayData.features);
  state.currentVideoId = displayData.current_video ? displayData.current_video.video_id : null;
  if (prevVideoId !== state.currentVideoId) {
    logger.info(
      "[bind-state]",
      "current changed",
      prevVideoId || "-",
      "->",
      state.currentVideoId || "-",
      displayData.current_video?.name || "(empty)",
      "total",
      displayData.total_videos,
      "previews",
      previewCountOf(displayData.current_video),
      "dur",
      displayData.current_video?.duration_seconds || 0,
      "localN",
      state.localVideos.length,
      "pos",
      state.localPosition + 1,
    );
    fireCurrentVideoChanged();
  }

  if (!preserveDirty || !settingsDirty.value) {
    syncSettingsFromServer(data.settings);
  }

  if (!feedState.open) warmAdjacentImages(warmSnapshot());
  pruneStaleImageWarm(state.currentVideoId, displayData.settings?.image_warm_keep_seconds);
  ensureMediaMetaIfNeeded(displayData?.current_video);
  const wasActivityActive = isActivityActive(previousData);
  const isNowIdle = !isActivityActive(data);
  if (state.localSessionReady) {
    // 服务端快照总数（含已处理）随时更新；待审查数对不上工作集才需要重拉列表
    state.snapshotTotal = Number(data.total_videos || 0) || state.snapshotTotal;
    const serverPending = Number(data.pending_videos ?? data.total_videos ?? 0);
    if (serverPending !== state.localVideos.length || (wasActivityActive && isNowIdle)) {
      scheduleLocalListRefresh();
    }
  }
}

// ── 动作触发（归档/删除/扫描/队列，含乐观删除与操作日志对账） ──

const actionInFlightKeys = new Set();
let navigationInFlight = false;

export async function trigger(url, options = {}) {
  if (options.expectedVideoId && options.expectedVideoId !== state.currentVideoId) {
    throw new Error("当前视频已切换，请重新操作");
  }
  // 防御性守卫（F4，2026-09-18 走查确认）：今天它不可达——设置页是整页视图
  // （App.vue 里替换整个 app-shell），草稿只存在于设置页打开期间，而关闭设置页
  // 必然丢弃草稿或取消关闭，所以主界面上不可能带着未保存草稿点扫描/开始处理。
  // 保留它是因为「不静默保存」是硬约束：将来若设置页改成非阻塞弹窗，这里会自动
  // 变成实际生效的那一道提示。规范见 UX交互与文案规范.md §0.1。
  if (options.requireSavedSettings && settingsDirty.value) {
    showToast("设置尚未保存，本次操作使用已保存的配置。请点「保存设置」后再改参数。", "info");
  }
  const busyAction = isBusyActionUrl(url);
  const actionKey = busyAction && isApiActionUrl(url) ? state.currentVideoId || url : url;
  if (busyAction) {
    if (actionInFlightKeys.has(actionKey)) {
      logger.debug("skip duplicate trigger", url);
      return;
    }
    actionInFlightKeys.add(actionKey);
  }
  try {
    return await triggerInner(url, options);
  } finally {
    if (busyAction) actionInFlightKeys.delete(actionKey);
  }
}

async function triggerInner(url, options = {}) {
  logger.info("trigger action", url);
  const isAction = isApiActionUrl(url);
  const isDestructive = isDestructiveActionUrl(url);
  const operatedVideoId = state.currentVideoId;
  const operationId = isAction
    ? globalThis.crypto?.randomUUID
      ? globalThis.crypto.randomUUID()
      : `${Date.now()}-${Math.random()}`
    : null;
  const currentIdBefore = currentLocalVideo()?.video_id || null;
  let removedEntry = null;
  if (isDestructive && operatedVideoId && state.localSessionReady) {
    // 乐观把条目移出待审查工作集（服务端随后把状态改成 archived/deleted）
    removedEntry = removeLocalVideo(operatedVideoId);
    pendingOperations.set(operationId, {
      videoId: operatedVideoId,
      action: actionKindOf(url),
      entry: removedEntry,
      url,
      source: options.source || "button",
    });
  }
  try {
    const body = isAction ? {
      video_id: operatedVideoId, operation_id: operationId,
      source: options.source || "button",
    } : {};
    // 动作请求放宽超时：跨卷搬移多 GB 文件可能远超 request() 默认的 60s；
    // 服务端同步完成后才返回，SSE/活动轮询期间的中间状态由 bindState 对账
    const data = await request(url, { method: "POST", body: JSON.stringify(body), timeout: 600000 });
    // The response participates in the same revision ordering as SSE/polling.
    // Do not force a stale action response over a newer stream event; the
    // optimistic local list already made the visual transition immediate.
    bindState(data, { preserveLocal: state.localSessionReady });
    if (operationId) pendingOperations.delete(operationId);
    logger.info("[action]", url, "ok", operatedVideoId);
    // 归档 / 删除成功**刻意不弹 toast**：条目位移和计数是反馈；
    // 撤回按钮 / Z 常驻。仅扫描和撤销有成功 toast（UX §1.3）。
    if (url === "api/scan" || url.endsWith("/api/scan")) {
      showToast("已开始扫描，进度见顶栏", "success");
    }
    return { status: "completed", operationId, videoId: operatedVideoId, action: actionKindOf(url) };
  } catch (error) {
    // If the response was lost after the server committed, keep the optimistic result.
    let operationStatus = "unknown";
    if (operationId) {
      try {
        const record = await request(`api/operations/${encodeURIComponent(operationId)}`);
        operationStatus = record?.status || "unknown";
      } catch (_) {
        /* Keep the item reserved until a later reconciliation proves the result. */
      }
    }
    if (operationStatus === "completed" && operationId) {
      // The original response was lost after the server committed.  The
      // optimistic removal is already correct; the server snapshot now reports
      // the item as processed, so a later refresh keeps it out of the flow.
      pendingOperations.delete(operationId);
      scheduleLocalListRefresh();
      return { status: "completed", operationId, videoId: operatedVideoId, action: actionKindOf(url) };
    }
    if (operationStatus === "failed" && removedEntry) {
      pendingOperations.delete(operationId);
      // Keep the user's current browsing position if they navigated while
      // the filesystem operation was in flight; fall back to the original
      // item only when there is no current local item left.
      restoreLocalVideo(removedEntry, currentLocalVideo()?.video_id || currentIdBefore);
      throw error;
    }
    if (operationStatus === "unknown" && error?.kind === "http" && error.status !== 409 && error.status < 500) {
      pendingOperations.delete(operationId);
      if (removedEntry) restoreLocalVideo(removedEntry, currentLocalVideo()?.video_id || currentIdBefore);
      throw error;
    }
    if (operationId) {
      reconcileUnknownOperation(operationId);
      showToast("操作结果待确认，联网后自动对账", "info");
      return { status: "pending", operationId, videoId: operatedVideoId, action: actionKindOf(url) };
    }
    throw error;
  }
}

const reconcileTimers = new Map();
function reconcileUnknownOperation(operationId) {
  if (reconcileTimers.has(operationId)) return;
  const check = async () => {
    try {
      const record = await request(`api/operations/${encodeURIComponent(operationId)}`);
      if (record?.status === "completed" || record?.status === "undone" || record?.status === "failed") {
        window.clearTimeout(reconcileTimers.get(operationId));
        reconcileTimers.delete(operationId);
        const pending = pendingOperations.get(operationId);
        pendingOperations.delete(operationId);
        if (record.status === "failed" && pending?.entry) {
          restoreLocalVideo(pending.entry, currentLocalVideo()?.video_id);
          showToast("文件操作失败，已恢复待审查条目", "error");
        }
        scheduleLocalListRefresh();
        return;
      }
    } catch (error) {
      if (error?.status === 404) {
        const pending = pendingOperations.get(operationId);
        if (pending) {
          try {
            const data = await request(pending.url, {
              method: "POST", timeout: 600000,
              body: JSON.stringify({ video_id: pending.videoId, operation_id: operationId, source: pending.source }),
            });
            bindState(data, { preserveLocal: state.localSessionReady });
            pendingOperations.delete(operationId);
            reconcileTimers.delete(operationId);
            scheduleLocalListRefresh();
            return;
          } catch (retryError) {
            if (retryError?.kind === "http" && retryError.status !== 409 && retryError.status < 500) {
              pendingOperations.delete(operationId);
              reconcileTimers.delete(operationId);
              if (pending.entry) restoreLocalVideo(pending.entry, currentLocalVideo()?.video_id);
              showToast(retryError.message || "文件操作失败", "error");
              scheduleLocalListRefresh();
              return;
            }
          }
        }
      }
    }
    reconcileTimers.set(operationId, window.setTimeout(check, 2500));
  };
  reconcileTimers.set(operationId, window.setTimeout(check, 2500));
}

export async function navigate(url, offset) {
  // 浏览位置完全由本地清单决定；服务器导航接口只保留给旧客户端兼容。
  if (applyOptimisticNavigation(offset)) {
    return;
  }
  if (navigationInFlight) return;
  navigationInFlight = true;
  try {
    bindState(await request(url, { method: "POST", body: "{}" }), { force: true });
  } finally {
    navigationInFlight = false;
  }
}

export async function undoLatestDelete() {
  if (state.undoInFlight) {
    logger.debug("skip duplicate undoLatestDelete");
    return;
  }
  state.undoInFlight = true;
  try {
    // 撤销可能触发跨卷搬回，与动作请求同样放宽超时
    const result = await request("api/trash/undo-latest", { method: "POST", body: "{}", timeout: 600000 });
    if (!result.restored) {
      showToast(result.error || "没有可撤销的操作", "error");
      return;
    }
    applyUndoResult(result);
    return result;
  } finally {
    state.undoInFlight = false;
  }
}

export async function undoOperation(operationId) {
  const result = await request(`api/operations/${encodeURIComponent(operationId)}/undo`, {
    method: "POST", body: "{}", timeout: 600000,
  });
  applyUndoResult(result);
  return result;
}

function applyUndoResult(result) {
  if (!result.restored) {
    showToast(result.error || "撤销失败", "error");
    return;
  }
  const restored = result.restored_video || result.state?.current_video || null;
  const restoredId = restored?.video_id || null;

  // A list fetch started before the restore may omit this video. Invalidate
  // that response and request a fresh snapshot once it settles.
  localListRefreshGeneration += 1;
  if (localListRefreshInFlight) localListRefreshPending = true;

  // 立刻本地插回并展示，不 await 全量 videos/all（1100 条要 1.5s+）
  if (state.localSessionReady && restoredId) {
    const existing = state.localVideos.findIndex((v) => v.video_id === restoredId);
    if (existing >= 0) {
      state.localPosition = existing;
    } else {
      const insertAt = Math.max(0, Math.min(state.localPosition, state.localVideos.length));
      state.localVideos.splice(insertAt, 0, restored);
      reindexLocalVideos();
      state.localPosition = insertAt;
    }
    bindLocalView();
  }

  bindState(result.state, { preserveDirty: true, preserveLocal: state.localSessionReady });
  // 后台静默对齐完整列表，不挡 UI
  window.setTimeout(() => {
    scheduleLocalListRefresh();
  }, 80);

  const label = result.action === "archive" ? "已撤销归档" : "已撤销删除";
  showToast(`${label}：${result.name || "文件"}`, "success");
}

export function currentVideoUrl(action) {
  if (!state.currentVideoId) {
    throw new Error("当前没有视频");
  }
  return `api/item/${state.currentVideoId}/${action}`;
}

export async function fetchInitialState() {
  state.bootLoading = true;
  state.bootError = "";
  const span = logger.time("fetchInitialState");
  logger.info("[boot]", "fetching api/state (instant shell), videos/all hydrates in background");
  let data;
  try {
    // 首帧：无本地清单时直接展示服务端 current_video，截图立刻可渲染；
    // 不再等 videos/all 全量（633+ 条约 1.5s）才出画面。
    data = await request("api/state");
    bindState(data, { preserveLocal: false, force: true });
    span.end("state-ok");
  } catch (error) {
    state.bootError = error?.message || "连接服务失败";
    span.end("state-fail", state.bootError);
    throw error;
  } finally {
    state.bootLoading = false;
  }

  const hydSpan = logger.time("hydrate-list");
  try {
    const videos = await request("api/videos/all");
    const list = Array.isArray(videos) ? videos : [];
    state.snapshotTotal = list.length;
    state.localVideos = pendingOnly(list);
    state.localSessionReady = true;
    // 以「当前最新状态」的 current_video 定位游标（水合期间 SSE 可能已更新）
    const currentId = state.data?.current_video?.video_id || data?.current_video?.video_id;
    state.localPosition = state.localVideos.findIndex((v) => v.video_id === currentId);
    if (state.localPosition < 0 && state.localVideos.length) state.localPosition = 0;
    reindexLocalVideos();
    const pending = state.localVideos;
    const withMeta = pending.filter((v) => Number(v.duration_seconds) > 0 && Number(v.width) > 0).length;
    const withPreviews = pending.filter((v) => (v.preview_urls || []).length > 0).length;
    logger.info(
      "[boot]",
      "local list ready",
      "n",
      pending.length,
      "total",
      list.length,
      "withMeta",
      withMeta,
      "withPreviews",
      withPreviews,
      "pos",
      state.localPosition + 1,
      "current",
      state.data?.current_video?.name || "-",
    );
    hydSpan.end("n", pending.length);
    // 以最新服务器状态为基底合入本地 cursor，避免丢掉水合期间的新事件
    bindState(state.data, { preserveLocal: true, force: true });
  } catch (error) {
    hydSpan.end("fail", error?.message || error);
    logger.warn("[boot]", "local list hydrate failed; SSE keeps state live", error?.message || error);
  }
}

export function handleError(error) {
  logger.error(error);
  showToast(error?.message || "操作失败", "error");
}

// ── 派生 UI（等价旧版 deriveUiState；组件直接读 computed 字段） ──

function hasSourceConfigured(data) {
  return Boolean((data?.settings?.source_dir || "").trim());
}

function scanHasRun(data) {
  const scan = data?.scan || {};
  return Number(scan.updated_at || 0) > 0 || scan.state !== "idle" || Number(scan.scanned_videos || 0) > 0;
}

function deriveGalleryEmptyTitle(data, hasCurrent, busy, previewCount) {
  if (isScanRunning(data)) return "正在扫描目录…";
  if (busy) return "正在生成截图…";
  // 仅当队列确实在处理、且本条尚无截图时才说“队列处理中”，避免误报
  if (isQueueRunning(data) && previewCount === 0) return "队列处理中…";
  if (hasCurrent && previewCount === 0) return "还没有截图";
  if (!hasCurrent && (data?.total_videos || 0) > 0) {
    return Number(data?.pending_videos || 0) > 0 ? "等待审阅" : "已全部处理";
  }
  if (!hasCurrent) {
    if (!hasSourceConfigured(data)) return "尚未设置目录";
    if (scanHasRun(data)) return "目录已扫描";
    return "待扫描";
  }
  return "还没生成截图";
}

function deriveGalleryEmptyText(data, hasCurrent, busy, previewCount, isMobile) {
  const scan = data?.scan || {};
  const queue = data?.queue || {};
  if (isScanRunning(data)) {
    const total = Number(scan.total_videos || 0);
    const done = Number(scan.scanned_videos || 0);
    return total
      ? `已发现 ${done}/${total} 个视频，扫描结束后自动出现列表。`
      : scan.current_path
        ? `正在读取：${scan.current_path}`
        : "正在遍历目录，请稍候…";
  }
  if (busy) {
    return "当前视频正在抽帧，完成后截图会自动出现。也可点「开始处理」批量生成。";
  }
  if (isQueueRunning(data)) {
    const total = Number(queue.total_videos || 0);
    const done = Number(queue.processed_videos || 0);
    const stage = queue.current_stage ? stageLabels[queue.current_stage] || queue.current_stage : "";
    return `后台处理中 ${done}/${total}${stage ? ` · ${stage}` : ""}。当前若无图，可稍候或手动「生成截图」。`;
  }
  if (hasCurrent) {
    return isMobile
      ? "点「生成截图」，或点顶栏「开始处理」批量生成。"
      : "点侧栏「生成截图」，或点顶栏「开始处理」批量生成。";
  }
  if ((data?.total_videos || 0) > 0) {
    const total = Number(data.total_videos || 0);
    return Number(data?.pending_videos || 0) > 0
      ? "列表已就绪，用 ←→ 或底栏切换视频。"
      : `共 ${total} 条已全部处理。按撤回（Z）可找回最后一条，或重新扫描。`;
  }
  if (!hasSourceConfigured(data)) {
    return "先在设置中选择源目录并保存，再点「扫描」。";
  }
  if (scanHasRun(data)) {
    return "源目录下没有找到可审阅的视频。可检查目录、文件类型，或改设置后重新扫描。";
  }
  return "源目录已就绪，点顶栏「扫描」加载视频列表。";
}

export const ui = computed(() => {
  const data = state.data;
  if (!data) return null;
  const isMobile = viewport.isMobile;
  const settings = data.settings || {};
  const queue = data.queue || {};
  const scan = data.scan || {};
  // 只使用合流后的 current_video，不用客户端缓存兜底展示
  const currentVideo = data.current_video || null;
  const slotCount = settingsDirty.value
    ? currentScreenshotCount()
    : clampScreenshotCount(Number(settings.screenshot_count || 4));
  const previewUrls = currentVideo?.preview_urls || [];
  const busy = Boolean(currentVideo?.is_busy);
  const queueState = queue.state || "idle";
  const scanState = scan.state || "idle";
  const recentEvents = Array.isArray(data.recent_events) ? data.recent_events : [];
  const hasCurrent = Boolean(currentVideo);
  const scanActive = ["running", "stopping"].includes(scanState);
  const queueActive = ["running", "stopping"].includes(queueState);
  const bulkActive = Boolean(data.bulk_cleanup_progress?.active);
  // 快照总条数（含已处理）与待审查数：顶栏「待审查 M / 共 N」
  const snapshotTotal = Number(data.total_videos || 0);
  const pendingVideos = state.localSessionReady
    ? state.localVideos.length
    : Number(data.pending_videos ?? snapshotTotal);

  return {
    busy,
    undoBusy: Boolean(state.undoInFlight || busy),
    currentVideo,
    hasCurrent,
    hasVideos: snapshotTotal > 0,
    snapshotTotal,
    pendingVideos,
    allProcessed: snapshotTotal > 0 && pendingVideos === 0,
    recentEvents,
    previewCount: previewUrls.length,
    previewUrls,
    slotCount,
    scanState,
    scanActive,
    queueState,
    queueActive,
    bulkActive,
    systemBusy: Boolean(scanActive || queueActive || bulkActive || busy),
    // 占位槽「生成中」只在本条忙碌或队列正处理本条时展示
    slotsGenerating: Boolean(busy),
    previewSummary: previewUrls.length > 0 ? "已就绪" : hasCurrent ? "待生成" : "—",
    galleryEmptyTitle: deriveGalleryEmptyTitle(data, hasCurrent, busy, previewUrls.length),
    galleryEmptyText: deriveGalleryEmptyText(data, hasCurrent, busy, previewUrls.length, isMobile),
    videoHint: hasCurrent
      ? busy
        ? isMobile
          ? "处理中，稍后可继续操作"
          : data.features?.fnos_store ? "当前视频正在生成预览，稍候即可" : "当前视频正在生成截图或字幕，稍候即可"
        : ""
      : deriveGalleryEmptyText(data, false, false, 0, isMobile),
    videoMetaParts: hasCurrent
      ? [...buildMediaMetaParts(currentVideo), busy ? "处理中" : "就绪"].filter(Boolean)
      : snapshotTotal
        ? [`待审查 ${pendingVideos}`, `共 ${snapshotTotal}`]
        : ["待扫描"],
    videoDetail: hasCurrent ? buildMediaDetailLines(currentVideo) : [],
    videoName: hasCurrent ? currentVideo.name : "暂无视频",
    videoSummary: hasCurrent
      ? state.localSessionReady && state.localPosition >= 0
        ? `${state.localPosition + 1} / ${state.localVideos.length}`
        : `${currentVideo.index} / ${currentVideo.total}`
      : snapshotTotal
        ? `待审查 ${pendingVideos} / 共 ${snapshotTotal}`
        : "待扫描",
    canScanStart: Boolean(settings.source_dir) && !scanActive && !queueActive,
    canStopScan: scanState === "running",
    canStart: pendingVideos > 0 && !scanActive && !queueActive,
    canStop: queueState === "running",
    canNavigate: hasCurrent && !busy,
    canOperateCurrent: hasCurrent && !busy,
  };
});
