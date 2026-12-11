// ── 服务器目录选择器（设置 · 目录） ──────────────────────
import { computed, reactive } from "vue";
import { request } from "../api/client.js";
import { features } from "./features.js";
import { settingsDraft } from "./settings.js";

export const folderPickerState = reactive({
  open: false,
  loading: false,
  target: null, // 'source' | 'archive' | 'trash'
  stats: null,
  path: "",
  parent: null,
  virtualRoot: false,
});
let listingId = 0;
export const canSelectFolder = computed(() => folderPickerState.open && !folderPickerState.loading &&
  Boolean(folderPickerState.stats && !folderPickerState.stats.error && folderPickerState.path) && !folderPickerState.virtualRoot);

export function openFolderPicker(target) {
  folderPickerState.target = target;
  folderPickerState.open = true;
  // The store starts at the live grants list, including when a saved path was revoked.
  return loadFolderListing(features.fnos_store ? "" : String(settingsDraft[`${target}_dir`] || "").trim());
}

export function closeFolderPicker() {
  listingId++;
  Object.assign(folderPickerState, { open: false, target: null, loading: false, stats: null, path: "", parent: null, virtualRoot: false });
}

export async function loadFolderListing(initial = "") {
  const id = ++listingId;
  const virtualRoot = features.fnos_store && !initial;
  Object.assign(folderPickerState, { loading: true, path: initial, parent: null, stats: null, virtualRoot });
  try {
    const data = await request("api/pick-folder", {
      method: "POST",
      body: JSON.stringify({ initial }),
    });
    if (id !== listingId) return;
    folderPickerState.path = data.path || "";
    folderPickerState.parent = virtualRoot ? null : (data.parent ?? (features.fnos_store ? "" : null));
    folderPickerState.stats = data;
  } catch (error) {
    if (id !== listingId) return;
    folderPickerState.stats = { error: error.message || "未知错误" };
  } finally {
    if (id === listingId) folderPickerState.loading = false;
  }
}

/** 确认选择：写入设置草稿（dirty 由 settings store 自动判定）。 */
export function confirmFolderPicker() {
  if (!canSelectFolder.value) return;
  const target = folderPickerState.target;
  const selected = folderPickerState.path;
  closeFolderPicker();
  if (target) settingsDraft[`${target}_dir`] = selected;
}
