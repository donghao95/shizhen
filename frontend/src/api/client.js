// HTTP 客户端：统一错误文案、耗时日志、业务请求带 x-req-id
// （服务端 request/probe 日志可按 rid 对齐客户端现场）。
import { logger } from "../stores/logger.js";

export function newReqId() {
  try {
    return (
      globalThis.crypto?.randomUUID?.().slice(0, 8) ||
      `${Date.now().toString(36)}${Math.floor(Math.random() * 1e6).toString(36)}`
    );
  } catch (_) {
    return `${Date.now().toString(36)}`;
  }
}

const FRIENDLY_ERRORS = {
  "invalid video id": "视频编号无效，请重新扫描",
  "refused cache path outside cache root": "缓存路径不安全，请检查源目录中的 .shizhen",
  "refused symbolic link cache root": ".shizhen 缓存目录不能使用符号链接",
  "command placeholders must not be embedded in quoted text": "命令占位符请单独放置，例如 {input_video}，不要嵌入其他引号文本",
  "operation is no longer the latest undoable action": "已有更新的操作，请使用「撤销最近」按顺序撤销",
  "undo already in progress; inspect the file before retrying": "撤销正在处理或等待恢复，请稍后再试；重启后仍如此请检查文件",
  "undo in progress; trash purge is temporarily unavailable": "撤销尚未完成，暂时不能清理回收站",
  "source directory is not configured": "尚未设置源目录，请先在「设置 · 目录」中选择",
  "archive directory is not configured": "尚未设置归档目录，请先在「设置 · 目录」中选择",
  "current video is busy": "当前视频正在处理中，请稍候再试",
  "video not found": "视频不存在，可能已被删除或列表已刷新",
  "cannot scan while processing queue is running": "队列正在处理中，请先「停止队列」再扫描",
  "scan is still running, please wait for it to finish": "扫描尚未结束，请稍候",
  "trash directory is not configured and cannot be derived": "回收站目录不可用，请检查归档/源目录设置",
  "video changed, please refresh": "视频列表已变化，请刷新后继续",
  "operation already in progress": "操作正在处理中，请稍候",
  "operation id already belongs to another action": "操作编号冲突，请刷新后重试",
  "operation id already belongs to another video": "操作编号对应其他视频，请刷新后重试",
  "video operation already in progress": "该视频的文件操作尚未完成，请稍后重试",
  "operation not found": "操作记录不存在",
  "insufficient disk space": "磁盘空间不足，请先清空回收站或腾出空间后重试",
  "source and archive directories must differ": "源目录与归档目录不能相同，请在「设置 · 目录」中调整",
  "trash directory must differ from source directory": "回收站目录不能与源目录相同，请在「设置 · 目录」中调整",
  "trash directory must differ from archive directory": "回收站目录不能与归档目录相同，请在「设置 · 目录」中调整",
  "source directory does not exist": "源目录不存在，请检查「设置 · 目录」中的路径",
  "archive target is the same file as the source": "归档目标与源文件相同，请检查归档目录设置",
  "target already exists": "目标已存在同名文件；可开启「归档时覆盖同名文件」或先重命名",
  "at least one cleanup condition must be enabled": "请至少启用一项清理条件（体积或时长）",
  "size threshold must be greater than zero": "体积阈值必须大于 0",
  "duration threshold must be greater than zero": "时长阈值必须大于 0",
  "media probe busy": "媒体信息探测正忙，请稍后重试",
  "media not directly playable": "该视频格式无法直接播放",
  "preview not found": "预览图不存在",
  "live preview not ready": "动态预览尚未就绪",
  "video file missing": "原视频文件不存在或已被移动",
  "command template is empty": "命令模板不能为空，请在设置中填写命令",
  "command execution failed": "外部命令执行失败，请检查命令配置与日志",
  "command finished without subtitle output": "命令已执行但未生成字幕文件，请检查命令模板",
  "command finished without translated subtitle output": "命令已执行但未生成翻译字幕文件，请检查命令模板",
  "failed to generate WebP preview": "生成 WebP 预览图失败",
  "ffmpeg produced no WebP preview": "ffmpeg 未生成有效的 WebP 预览图",
  "queue stopped by user": "队列已被用户停止",
  "playback remux failed": "视频转封装失败，无法播放",
  "playback remux stopped by user": "播放转封装已被取消",
  "trash directory is not configured": "尚未配置回收站目录",
  "invalid date": "无效的日期格式",
  "undo reservation was changed": "撤销状态已变化，请刷新后重试",
};

/** 服务端错误串 → 用户可读文案；未收录的前缀匹配兜底。 */
export function friendlyError(message) {
  const text = typeof message === "string" ? message : "";
  if (!text) return "操作失败";
  if (FRIENDLY_ERRORS[text]) return FRIENDLY_ERRORS[text];
  if (text.startsWith("archive directory")) return "尚未设置归档目录，请先在「设置 · 目录」中选择";
  if (text.startsWith("source directory does not exist")) return "源目录不存在，请检查「设置 · 目录」中的路径";
  if (text.startsWith("insufficient disk space")) return "磁盘空间不足，请先清空回收站或腾出空间后重试";
  if (text.startsWith("target already exists")) return "目标已存在同名文件；可开启「归档时覆盖同名文件」或先重命名";
  if (text.startsWith("playback remux failed to start")) return "无法启动视频转封装，请检查 ffmpeg 是否可用";
  if (text.startsWith("local model environment is missing")) return "本地模型运行环境缺失，请检查依赖或改用命令模式";
  if (text.startsWith("trash date not found")) return "未找到指定日期的回收站记录";
  if (text.startsWith("invalid scope")) return "无效的清理范围参数";
  if (text.includes("timed out")) return "操作超时，请检查源文件是否可读或稍后重试";
  return text;
}

/** FastAPI 的 detail 有三种形态：字符串 / 422 校验数组 / 其他对象。统一转文案。 */
function detailToText(detail) {
  if (typeof detail === "string" && detail) return friendlyError(detail);
  if (Array.isArray(detail)) {
    // 422：[{loc, msg, type}, ...]，取第一条给个方向
    const first = detail.find((item) => item && typeof item.msg === "string");
    return first ? `请求参数不合法：${first.msg}` : "请求参数不合法";
  }
  if (detail && typeof detail === "object" && typeof detail.message === "string") {
    return friendlyError(detail.message);
  }
  return "操作失败";
}

const DEFAULT_TIMEOUT_MS = 60000;

/**
 * 统一请求入口。成功返回解析后的 JSON（空体返回 null）。
 * 失败抛 Error，附带 kind: network | timeout | http | parse，调用方可按类分流。
 * options.timeout 覆盖默认 60s；传 0 表示不设超时。
 */
export async function request(url, options = {}) {
  const method = options.method || "GET";
  const startedAt = performance.now();
  // 静态/预览不加 rid；业务 API 带上，服务端 request/probe 日志可对齐
  const attachRid =
    !url.startsWith("static/") &&
    !url.includes("/api/previews/") &&
    !url.includes("/live-media/") &&
    !url.endsWith("/playback");
  const rid = attachRid ? newReqId() : "";
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (rid) headers["x-req-id"] = rid;
  // 旧浏览器/HTTP 内网没有 Fetch Metadata 时，仍可证明请求来自应用 JS。
  // 跨源脚本设置此头必须通过 CORS 预检；后端不开放 CORS。
  if (!["GET", "HEAD", "OPTIONS"].includes(method.toUpperCase())) headers["x-shizhen-request"] = "1";

  const timeoutMs = options.timeout === undefined ? DEFAULT_TIMEOUT_MS : options.timeout;
  const controller = timeoutMs > 0 ? new AbortController() : null;
  let timedOut = false;
  const timer = controller
    ? window.setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, timeoutMs)
    : 0;
  if (controller && options.signal) {
    // 外部 signal 已中止时不能只靠 addEventListener（不会再触发），立即同步中止
    if (options.signal.aborted) {
      controller.abort(options.signal.reason);
    } else {
      options.signal.addEventListener("abort", () => controller.abort(options.signal.reason), { once: true });
    }
  }

  logger.debug("[req]", "start", method, url, rid ? `rid=${rid}` : "");
  try {
    let response;
    try {
      response = await fetch(url, { ...options, headers, signal: controller?.signal ?? options.signal });
    } catch (networkError) {
      if (timedOut) {
        logger.error("[req]", "timeout", method, url, rid ? `rid=${rid}` : "", `${Math.round(performance.now() - startedAt)}ms`);
        throw Object.assign(new Error("请求超时，请稍后重试"), { kind: "timeout" });
      }
      if (options.signal?.aborted) {
        logger.debug("[req]", "aborted", method, url);
        throw Object.assign(new Error("请求已取消"), { kind: "abort" });
      }
      logger.error(
        "[req]",
        "network fail",
        method,
        url,
        rid ? `rid=${rid}` : "",
        `${Math.round(performance.now() - startedAt)}ms`,
        networkError?.message || networkError,
      );
      throw Object.assign(new Error("网络异常，请检查 NAS 是否在线或刷新页面"), { kind: "network" });
    }

    const ms = Math.round(performance.now() - startedAt);

    if (!response.ok) {
      // detail 先按文本拿再尝试解析，空体/非 JSON 都有兜底
      const raw = await response.text().catch(() => "");
      let detail = "";
      try {
        detail = raw ? JSON.parse(raw)?.detail : "";
      } catch (_) {
        detail = raw.slice(0, 200);
      }
      logger.error("[req]", "http fail", method, url, rid ? `rid=${rid}` : "", response.status, `${ms}ms`, detail || "(no detail)");
      throw Object.assign(new Error(detailToText(detail)), { kind: "http", status: response.status });
    }

    // 定时器保持到 body 读完：服务器在传输 body 中途卡住同样要能超时
    const raw = await response.text();
    if (timedOut) {
      logger.error("[req]", "timeout", method, url, rid ? `rid=${rid}` : "");
      throw Object.assign(new Error("请求超时，请稍后重试"), { kind: "timeout" });
    }
    let payload = null;
    if (raw) {
      try {
        payload = JSON.parse(raw);
      } catch (_) {
        logger.error("[req]", "bad json", method, url, rid ? `rid=${rid}` : "", `${ms}ms`);
        throw Object.assign(new Error("响应数据异常，请刷新重试"), { kind: "parse" });
      }
    }
    logger.debug("[req]", "ok", method, url, rid ? `rid=${rid}` : "", `${ms}ms`);
    return payload;
  } catch (error) {
    // body 读取阶段被超时中止会抛原始 AbortError，这里统一转成 timeout 语义
    if (timedOut && error?.name === "AbortError") {
      throw Object.assign(new Error("请求超时，请稍后重试"), { kind: "timeout" });
    }
    throw error;
  } finally {
    if (timer) window.clearTimeout(timer);
  }
}
