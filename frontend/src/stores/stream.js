// ── 实时状态流（SSE）+ 轮询兜底 ─────────────────────────────────
// SSE event:state 高频推送经 rAF 合并到一帧渲染；断线退避重连；
// 连续失败 3 次降级为 2s 轮询（独立于活动期，空闲时也持续刷新），
// 之后每 30s 静默重试一次 SSE，成功即恢复实时流。活动期（扫描/队列/
// 批量）额外 2s 轮询兜底，与旧版行为一致。
import { computed, reactive, watch } from "vue";
import { bindState, isActivityActive, state as appState } from "./app.js";
import { request } from "../api/client.js";
import { logger } from "./logger.js";
import { showToast } from "./toast.js";

// connecting | connected | reconnecting | polling | unsupported
export const streamState = reactive({
  status: "connecting",
  failures: 0,
  supported: true,
  warningShown: false,
  lastEventAt: 0,
});

const FALLBACK_POLL_INTERVAL_MS = 2000;
const SSE_RETRY_INTERVAL_MS = 30000;

let eventSource = null;
let reconnectTimer = null;
let sseRetryTimer = 0;
let fallbackPollTimer = 0;
let initialized = false;

function disconnectStream() {
  if (eventSource) {
    eventSource.close();
    eventSource = null;
  }
  if (reconnectTimer) {
    window.clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
}

// SSE 高频推送合并到一帧，避免整页 bindState 把主线程打满
let streamBindScheduled = false;
let streamPendingPayload = null;
function scheduleStreamBind(payload) {
  streamPendingPayload = payload;
  if (streamBindScheduled) {
    return;
  }
  streamBindScheduled = true;
  window.requestAnimationFrame(() => {
    streamBindScheduled = false;
    const data = streamPendingPayload;
    streamPendingPayload = null;
    if (data) {
      bindState(data);
    }
  });
}

function scheduleReconnect() {
  if (!streamState.supported || eventSource || reconnectTimer) {
    return;
  }
  streamState.status = "reconnecting";
  const delay = Math.min(5000, Math.max(1000, streamState.failures * 1000));
  reconnectTimer = window.setTimeout(() => {
    reconnectTimer = null;
    connectStream();
  }, delay);
}

function connectStream() {
  disconnectStream();
  logger.info("connect sse");
  streamState.status = "connecting";
  const source = new EventSource("api/state/stream");
  eventSource = source;

  source.addEventListener("state", (event) => {
    try {
      const payload = JSON.parse(event.data);
      streamState.lastEventAt = Date.now();
      if (streamState.status !== "connected") {
        streamState.status = "connected";
        logger.info("sse connected");
      }
      scheduleStreamBind(payload);
    } catch (error) {
      logger.error("failed to parse sse state payload", error);
    }
  });

  source.onopen = () => {
    streamState.failures = 0;
    streamState.supported = true;
    streamState.status = "connected";
    streamState.lastEventAt = Date.now();
    if (sseRetryTimer) {
      window.clearTimeout(sseRetryTimer);
      sseRetryTimer = 0;
    }
    stopFallbackPolling();
    logger.info("sse connected");
  };

  source.onerror = () => {
    logger.warn("sse disconnected");
    disconnectStream();
    streamState.failures += 1;

    // 已经在降级轮询里的失败只计数，等周期重试；未降级的先退避重连
    if (streamState.supported && streamState.failures < 3) {
      streamState.status = "reconnecting";
      scheduleReconnect();
      return;
    }
    if (streamState.supported) {
      enterPollingMode();
      return;
    }
    // 降级期间的重试也失败了：重新排下一次重试，否则会永久停轮不再尝试 SSE
    scheduleSseRetry();
  };
}

// ── 降级轮询：SSE 不可用时的唯一状态来源，空闲时也持续驱动 ──

function isDocumentHidden() {
  return typeof document !== "undefined" && document.hidden === true;
}

async function pollState() {
  if (isDocumentHidden()) {
    return;
  }
  try {
    const data = await request("api/state");
    bindState(data);
  } catch (error) {
    logger.warn("fallback poll failed", error);
  }
}

function startFallbackPolling() {
  if (fallbackPollTimer || isDocumentHidden()) return;
  pollState();
  fallbackPollTimer = window.setInterval(pollState, FALLBACK_POLL_INTERVAL_MS);
}

function stopFallbackPolling() {
  if (fallbackPollTimer) {
    window.clearInterval(fallbackPollTimer);
    fallbackPollTimer = 0;
  }
}

function enterPollingMode() {
  streamState.supported = false;
  streamState.status = "polling";
  startFallbackPolling();
  scheduleSseRetry();
  if (!streamState.warningShown) {
    streamState.warningShown = true;
    showToast("实时状态流不可用，已降级为 2 秒轮询。功能仍可使用。", "info");
  }
}

// 降级期间周期性静默重试 SSE；成功（onopen）即停轮询恢复实时流
function scheduleSseRetry() {
  if (sseRetryTimer || streamState.supported) return;
  sseRetryTimer = window.setTimeout(() => {
    sseRetryTimer = 0;
    if (!streamState.supported) {
      logger.info("retry sse after degradation");
      connectStream();
    }
  }, SSE_RETRY_INTERVAL_MS);
}

// ── 活动期 2s 轮询兜底（扫描/队列/批量进行中时） ──

let activityPollTimer = 0;
const activityActive = computed(() => isActivityActive(appState.data));

function stopActivityPolling() {
  if (activityPollTimer) {
    window.clearInterval(activityPollTimer);
    activityPollTimer = 0;
  }
}

function ensureActivityPolling() {
  if (activityPollTimer || isDocumentHidden()) {
    return;
  }
  activityPollTimer = window.setInterval(async () => {
    if (isDocumentHidden()) {
      return;
    }
    if (streamState.status === "connected" && Date.now() - streamState.lastEventAt < 5000) {
      return;
    }
    try {
      const data = await request("api/state");
      bindState(data);
    } catch (error) {
      logger.warn("activity poll failed", error);
    }
  }, 2000);
}

function handleVisibilityChange() {
  if (typeof document === "undefined") return;
  if (document.hidden) {
    stopFallbackPolling();
    stopActivityPolling();
    return;
  }
  if (!streamState.supported) {
    startFallbackPolling();
  }
  if (activityActive.value) {
    ensureActivityPolling();
    if (streamState.supported && (streamState.status !== "connected" || Date.now() - streamState.lastEventAt >= 5000)) {
      pollState();
    }
  }
}

/** App 挂载后调用一次：建立 SSE + 降级轮询 + 活动期轮询联动。 */
export function initStream() {
  if (initialized) return;
  initialized = true;
  connectStream();
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    document.addEventListener("visibilitychange", handleVisibilityChange);
  }
  watch(
    activityActive,
    (active) => {
      if (active) {
        ensureActivityPolling();
      } else {
        stopActivityPolling();
      }
    },
    { immediate: true },
  );
}

/** SSE 不可用时的轮询兜底（fetchInitialState 失败后的重连入口）。 */
export function reconnectStream() {
  if (!streamState.supported) {
    enterPollingMode();
    return;
  }
  scheduleReconnect();
}
