// ── 预览播放器弹窗 ─────────────────────────────────────────────
// 打开时先 Range 请求 1 字节触发后端 remux 完成，再把 URL 交给 <video>。
import { reactive } from "vue";
import { state as appState } from "./app.js";
import { showToast } from "./toast.js";

export const playerState = reactive({
  open: false,
  title: "播放",
  status: "",
  statusVisible: false,
  src: "",
});

let videoElement = null;

/** PlayerModal 挂载时注册 <video> 元素（弹窗常驻 DOM，引用稳定）。 */
export function registerPlayerElement(el) {
  videoElement = el;
}

export async function openPlayer() {
  if (!appState.currentVideoId) {
    showToast("当前没有视频", "error");
    return;
  }
  const name = appState.data?.current_video?.name || "播放";
  playerState.title = name;
  playerState.open = true;
  playerState.status = "正在准备播放文件（首次可能需要几秒）...";
  playerState.statusVisible = true;
  const src = `api/item/${appState.currentVideoId}/playback`;
  try {
    // 只请求 1 字节，触发后端 remux 完成后再交给 <video> 播放
    const response = await fetch(src, {
      cache: "no-store",
      headers: { Range: "bytes=0-1" },
    });
    if (!response.ok && response.status !== 206) {
      let detail = `HTTP ${response.status}`;
      try {
        detail = (await response.text()) || detail;
      } catch (_) {
        /* ignore */
      }
      throw new Error(detail);
    }
    await response.arrayBuffer().catch(() => {});
    playerState.src = src;
    playerState.statusVisible = false;
    await videoElement?.play?.().catch(() => {});
    videoElement?.focus?.();
  } catch (error) {
    playerState.status = `无法播放：${error.message || error}`;
    playerState.statusVisible = true;
  }
}

export function closePlayer() {
  playerState.open = false;
  playerState.src = "";
  const video = videoElement;
  if (video) {
    try {
      video.pause();
    } catch (_) {
      /* ignore */
    }
    video.removeAttribute("src");
    video.load();
  }
}

export function togglePlayerPlayback() {
  const video = videoElement;
  if (!video?.src) return;
  if (video.paused) {
    video.play().catch(() => {});
  } else {
    video.pause();
  }
}

export function seekPlayer(deltaSeconds) {
  const video = videoElement;
  if (!video?.src || !Number.isFinite(video.duration)) return;
  video.currentTime = Math.max(0, Math.min(video.duration, video.currentTime + deltaSeconds));
}
