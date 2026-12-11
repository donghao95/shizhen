// 事件消息压缩：服务端英文事件 → 侧栏中文短句（完整原文放 title/展开区）。
import { middleEllipsis, shortFileName } from "./format.js";

export function compressEventMessage(raw) {
  const text = String(raw || "").trim();
  if (!text) {
    return { short: "（空事件）", full: text };
  }

  if (text.startsWith("scan completed:")) {
    const videos = /videos=(\d+)/.exec(text);
    return {
      short: videos ? `扫描完成 · ${videos[1]} 个视频` : "扫描完成",
      full: text,
    };
  }
  if (text.startsWith("scan started:")) {
    return { short: "开始扫描", full: text };
  }
  if (text.startsWith("scan stopped")) {
    return { short: "扫描已停止", full: text };
  }
  if (text.startsWith("deleted video to trash:")) {
    const name = text.split(":")[1]?.split("->")[0]?.trim() || "";
    return { short: `已删除 · ${middleEllipsis(shortFileName(name), 28)}`, full: text };
  }
  if (text.startsWith("archived video:")) {
    const name = text.split(":")[1]?.split("->")[0]?.trim() || "";
    return { short: `已归档 · ${middleEllipsis(shortFileName(name), 28)}`, full: text };
  }
  if (text.startsWith("undo action:")) {
    return { short: "已撤销上一步", full: text };
  }
  if (text.startsWith("trash restored")) {
    return { short: "回收站已恢复文件", full: text };
  }
  if (text.startsWith("trash purged")) {
    return { short: "回收站已清除", full: text };
  }
  if (text.startsWith("queue start skipped")) {
    return { short: "队列无待处理任务", full: text };
  }
  if (text.startsWith("queue finished:")) {
    return { short: "队列已结束", full: text };
  }
  if (text.startsWith("settings updated:")) {
    return { short: "设置已更新", full: text };
  }
  if (text.startsWith("failed to") || text.includes("error") || text.includes("Error")) {
    return { short: `异常 · ${middleEllipsis(text.replace(/^failed to\s+/i, ""), 36)}`, full: text };
  }

  return { short: middleEllipsis(text, 40), full: text };
}
