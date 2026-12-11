// API 触发分类的唯一出处：trigger 请求按 busy/destructive 归类，
// 此前这三组判定以魔法串散落在 app.js 的多个分支里。

/** 会改变服务端状态的触发请求（需要防重复点击）。 */
export function isBusyActionUrl(url) {
  return ["/action/", "/scan", "/jobs/"].some((p) => url.includes(p));
}

/** 视频动作类请求（删除/归档/撤销，带 operationId 幂等编号）。 */
export function isApiActionUrl(url) {
  return url.includes("/api/action/") || url.includes("api/action/");
}

/** 破坏性动作：本地乐观删除 + 墓碑，等待撤销窗口。 */
export function isDestructiveActionUrl(url) {
  return url.includes("/action/archive") || url.includes("/action/delete");
}

export function actionKindOf(url) {
  return url.includes("/archive") ? "archive" : "delete";
}
