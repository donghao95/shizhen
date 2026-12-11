// ── 批量清理（规则预览 → 勾选 → 移入回收站） ─────────────────────
import { reactive } from "vue";
import { request } from "../api/client.js";
import { showToast } from "./toast.js";
import { requestConfirm } from "./confirm.js";
import { settingNumber } from "../utils/settingsNumbers.js";
import { bindState, state as appState } from "./app.js";

export const bulkState = reactive({
  open: false,
  loading: false,
  executing: false,
  page: 1,
  pageSize: 10,
  preview: null,
});

export const bulkRule = reactive({
  enableSize: true,
  maxSizeMb: 100,
  enableDuration: false,
  maxDurationSeconds: 60,
  matchMode: "any",
});

export function buildRulePayload() {
  const enableSize = bulkRule.enableSize;
  const enableDuration = bulkRule.enableDuration;
  return {
    enable_size: enableSize,
    max_size_bytes: enableSize ? Math.round(Number(bulkRule.maxSizeMb || 0) * 1024 * 1024) : null,
    enable_duration: enableDuration,
    max_duration_seconds: enableDuration ? Number(bulkRule.maxDurationSeconds || 0) : null,
    match_mode: bulkRule.matchMode,
  };
}

export function openBulkCleanup() {
  bulkState.preview = null;
  bulkState.page = 1;
  bulkState.pageSize = settingNumber("bulk_page_size", appState.data?.settings?.bulk_page_size);
  bulkState.open = true;
}

export function closeBulkCleanup() {
  bulkState.open = false;
}

function normalizePage(page, totalPages = bulkState.preview?.total_pages || 1) {
  const numericPage = Math.trunc(Number(page));
  if (!Number.isFinite(numericPage)) {
    return 1;
  }
  return Math.max(1, Math.min(Math.max(1, totalPages), numericPage));
}

export async function fetchBulkCleanupPreview(page = 1) {
  bulkState.loading = true;
  try {
    const preview = await request("api/bulk-cleanup/preview", {
      method: "POST",
      body: JSON.stringify({
        rule: buildRulePayload(),
        page,
        page_size: bulkState.pageSize,
      }),
    });
    bulkState.preview = preview;
    bulkState.page = preview.page;
    return preview;
  } finally {
    bulkState.loading = false;
  }
}

export async function fetchBulkCleanupPage(page = bulkState.page) {
  const targetPage = normalizePage(page);
  bulkState.loading = true;
  try {
    const preview = await request("api/bulk-cleanup/page", {
      method: "POST",
      body: JSON.stringify({
        rule: buildRulePayload(),
        page: targetPage,
        page_size: bulkState.pageSize,
      }),
    });
    bulkState.preview = preview;
    bulkState.page = preview.page;
    return preview;
  } finally {
    bulkState.loading = false;
  }
}

export async function updateBulkCleanupSelection(selectedVideoIds, page = bulkState.page) {
  bulkState.loading = true;
  try {
    const preview = await request("api/bulk-cleanup/selection", {
      method: "POST",
      body: JSON.stringify({
        rule: buildRulePayload(),
        selected_video_ids: selectedVideoIds,
        page,
        page_size: bulkState.pageSize,
      }),
    });
    bulkState.preview = preview;
    bulkState.page = preview.page;
    return preview;
  } finally {
    bulkState.loading = false;
  }
}

export async function selectAllBulkCleanup() {
  bulkState.loading = true;
  try {
    const preview = await request("api/bulk-cleanup/select-all", {
      method: "POST",
      body: JSON.stringify({
        rule: buildRulePayload(),
        page: bulkState.page,
        page_size: bulkState.pageSize,
      }),
    });
    bulkState.preview = preview;
    // 服务端可能归一化页码（越界回落最后一页），本地要跟上，否则页脚显示旧页
    bulkState.page = preview.page;
    return preview;
  } finally {
    bulkState.loading = false;
  }
}

export async function clearAllBulkCleanup() {
  bulkState.loading = true;
  try {
    const preview = await request("api/bulk-cleanup/clear-all", {
      method: "POST",
      body: JSON.stringify({
        rule: buildRulePayload(),
        page: bulkState.page,
        page_size: bulkState.pageSize,
      }),
    });
    bulkState.preview = preview;
    // 服务端可能归一化页码（越界回落最后一页），本地要跟上，否则页脚显示旧页
    bulkState.page = preview.page;
    return preview;
  } finally {
    bulkState.loading = false;
  }
}

export async function executeBulkCleanup() {
  const preview = bulkState.preview;
  if (!preview || !preview.selected_candidates) {
    throw new Error("当前没有已勾选的候选文件");
  }
  const planned = preview.selected_candidates;
  bulkState.executing = true;
  try {
    const result = await request("api/bulk-cleanup/delete", {
      method: "POST",
      body: JSON.stringify({
        rule: buildRulePayload(),
        selected_video_ids: [],
        wait: false,
      }),
    });
    bulkState.preview = null;
    bulkState.page = 1;
    bindState(result.state);
    showToast(`已开始批量删除 ${planned} 个视频（移入应用回收站，可恢复），进度见状态栏`, "success");
    return result;
  } finally {
    bulkState.executing = false;
  }
}
