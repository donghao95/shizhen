// ── 回收站 ─────────────────────────────────────────────────────
import { reactive } from "vue";
import { request, friendlyError } from "../api/client.js";
import { features } from "./features.js";
import { showToast } from "./toast.js";
import { requestConfirm } from "./confirm.js";
import { formatBytes } from "../utils/format.js";

export const trashState = reactive({
  open: false,
  loading: false,
  busy: false,
  summary: null,
  expandedDate: null,
  detail: null,
});

export function openTrash() {
  trashState.open = true;
  loadTrashSummary();
}

export function closeTrash() {
  trashState.open = false;
}

export async function loadTrashSummary() {
  trashState.loading = true;
  try {
    trashState.summary = await request("api/trash");
  } catch (error) {
    showToast(error.message, "error");
    trashState.summary = null;
  } finally {
    trashState.loading = false;
  }
}

export async function loadTrashDetail(date) {
  if (trashState.expandedDate === date) {
    trashState.expandedDate = null;
    trashState.detail = null;
    return;
  }
  trashState.expandedDate = date;
  trashState.detail = null;
  try {
    trashState.detail = await request(`api/trash/${encodeURIComponent(date)}`);
  } catch (error) {
    showToast(error.message, "error");
  }
}

export async function purgeTrash(scope) {
  if (trashState.busy) {
    return;
  }
  const summary = trashState.summary;
  let confirmText;
  if (scope === "all") {
    const files = summary?.total_files || 0;
    confirmText = `将永久删除回收站内全部 ${files} 个文件（${formatBytes(summary?.total_bytes || 0)}），不可恢复。确定吗？`;
  } else if (scope === "expired") {
    confirmText = "将永久删除所有已超过保留期的文件，不可恢复。确定吗？";
  } else {
    const bucket = (summary?.dates || []).find((item) => item.date === scope);
    confirmText = `将永久删除 ${scope} 的 ${bucket?.file_count ?? "?"} 个文件${bucket ? `（${formatBytes(bucket.total_bytes)}）` : ""}，不可恢复。确定吗？`;
  }
  if (!(await requestConfirm(confirmText, { danger: true }))) {
    return;
  }
  trashState.busy = true;
  try {
    const result = await request("api/trash/purge", {
      method: "POST",
      body: JSON.stringify({ scope }),
    });
    showToast(`已清除 ${result.removed_files} 个文件，释放 ${formatBytes(result.freed_bytes)}`, "success");
    if (trashState.expandedDate === scope) {
      trashState.expandedDate = null;
      trashState.detail = null;
    }
    await loadTrashSummary();
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    trashState.busy = false;
  }
}

export async function restoreTrash(date, names) {
  if (trashState.busy) {
    return;
  }
  const message = names && names.length
    ? `将把 ${date} 的 ${names.length} 个文件恢复到原位置。确定吗？`
    : `将把 ${date} 的全部文件恢复到原位置。确定吗？`;
  if (!(await requestConfirm(message))) {
    return;
  }
  trashState.busy = true;
  try {
    const result = await request("api/trash/restore", {
      method: "POST",
      // names 只在非空时传：[] 会被后端理解为「什么都不恢复」，缺省才是全部
      body: JSON.stringify(names?.length ? { date, names } : { date }),
    });
    if (result.failed_files > 0) {
      const reason = features.fnos_store && result.items?.find(item => !item.ok && item.error)?.error;
      const detail = reason ? `。${friendlyError(reason)}` : "";
      showToast(`已恢复 ${result.restored_files} 个，失败 ${result.failed_files} 个${detail}`, "error");
    } else {
      showToast(`已恢复 ${result.restored_files} 个文件`, "success");
    }
    await loadTrashSummary();
    if (trashState.expandedDate === date) {
      trashState.expandedDate = null;
      trashState.detail = null;
    }
  } catch (error) {
    showToast(error.message, "error");
  } finally {
    trashState.busy = false;
  }
}
