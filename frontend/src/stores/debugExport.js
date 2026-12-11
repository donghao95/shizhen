// 调试日志导出 / 清除（设置 · 关于）。导出仅上传客户端日志到 NAS；
// 服务端 shizhen.log 自行滚动，不拼进导出。
import { logger, DEBUG_SESSION_ID } from "./logger.js";
import { request } from "../api/client.js";
import { showToast } from "./toast.js";
import { formatLogClockFor } from "./logger.js";
import { warmStats } from "./imageWarm.js";
import { currentLocalVideo, state as appState } from "./app.js";

export async function exportDebugLogs() {
  const current = currentLocalVideo();
  logger.info(
    "[log]",
    "export client log to NAS",
    "session",
    DEBUG_SESSION_ID,
    "current",
    current?.video_id || "-",
    "pos",
    appState.localPosition + 1,
    "/",
    appState.localVideos.length,
  );
  const clientText = logger.exportText() || "(empty)";
  const clientCount = logger.stats().count;
  const warm = warmStats();
  const result = await request("api/debug/export-log", {
    method: "POST",
    body: JSON.stringify({
      client_text: clientText,
      client_count: clientCount,
      session_id: DEBUG_SESSION_ID,
      user_agent: navigator.userAgent || "",
      page_url: location.href || "",
      current_video_id: current?.video_id || "",
      current_name: current?.name || "",
      position: appState.localPosition + 1,
      total_videos: appState.localVideos.length,
      preloaded_images: warm.preloaded,
      warm_blobs: warm.blobs,
      viewport: `${window.innerWidth}x${window.innerHeight}`,
    }),
  });
  logger.info("[log]", "saved on NAS", result?.path || "", "bytes", result?.bytes);
  showToast(`客户端日志已保存到 NAS\n${result?.path || ""}`, "success");
  return result;
}

export function clearDebugLogs() {
  logger.clear();
  showToast("调试日志已清除", "info");
}

export function debugLogStatusText() {
  const s = logger.stats();
  const from = s.oldest ? formatLogClockFor(s.oldest) : "—";
  const to = s.newest ? formatLogClockFor(s.newest) : "—";
  return `今天 ${s.day} · ${s.count} 条 · ${from} ~ ${to}（上限 ${s.max}，只保留今天）`;
}
