// 设置草稿：表单双向绑定 + dirty 判定（与最近一次同步快照逐字段比对）。
// 保存 / 关闭确认的编排放在 SettingsPage 组件里（组合 app/client/toast）。
import { computed, reactive, ref } from "vue";
import { clampScreenshotCount } from "../utils/format.js";
import { numberValues } from "../utils/settingsNumbers.js";
import { DEFAULT_HOTKEYS, mergeEffectiveHotkeys } from "../utils/hotkeyDefs.js";

export const settingsUi = reactive({
  open: false,
  tab: "dirs",
  pendingSave: false,
});

export const SETTINGS_TAB_LABELS = {
  dirs: "目录",
  archive: "截图与归档",
  subtitle: "字幕",
  hotkeys: "快捷键",
  about: "关于",
};

export const settingsDraft = reactive({
  source_dir: "",
  archive_dir: "",
  screenshot_count: 4,
  trash_dir: "",
  ...numberValues(),
  auto_generate_previews: true,
  live_preview: true,
  live_hover_enabled: true,
  live_muted: false,
  local_whisper_model: "small",
  include_subdirs: true,
  hardware_accel: true,
  auto_generate_subtitles: false,
  auto_translate_subtitles: false,
  overwrite_archive: true,
  subtitle_generator: {
    mode: "local",
    command: "",
  },
  subtitle_translator: { mode: "local", command: "" },
  hotkeys: { ...DEFAULT_HOTKEYS },
});

/** 最近一次同步到表单的 payload 序列化；dirty = 草稿与之不一致。 */
const syncedSnapshot = ref("");

export function buildSettingsPayload(draft = settingsDraft) {
  return {
    source_dir: String(draft.source_dir || "").trim(),
    archive_dir: String(draft.archive_dir || "").trim(),
    screenshot_count: clampScreenshotCount(Number(draft.screenshot_count || 4)),
    trash_dir: String(draft.trash_dir || "").trim(),
    ...numberValues(draft),
    auto_generate_previews: Boolean(draft.auto_generate_previews),
    live_preview: draft.live_preview !== false,
    live_hover_enabled: draft.live_hover_enabled !== false,
    live_muted: Boolean(draft.live_muted),
    local_whisper_model: draft.local_whisper_model,
    include_subdirs: draft.include_subdirs !== false,
    hardware_accel: draft.hardware_accel !== false,
    auto_generate_subtitles: Boolean(draft.auto_generate_subtitles),
    auto_translate_subtitles: Boolean(draft.auto_translate_subtitles),
    overwrite_archive: Boolean(draft.overwrite_archive),
    subtitle_generator: {
      mode: draft.subtitle_generator.mode,
      command: draft.subtitle_generator.command,
    },
    subtitle_translator: { ...draft.subtitle_translator },
    hotkeys: { ...draft.hotkeys },
  };
}

/** 服务器设置 → 表单（bindState 在非 dirty 时调用）。 */
export function syncSettingsFromServer(settings) {
  if (!settings) return;
  settingsDraft.source_dir = settings.source_dir || "";
  settingsDraft.archive_dir = settings.archive_dir || "";
  settingsDraft.screenshot_count = clampScreenshotCount(Number(settings.screenshot_count || 4));
  settingsDraft.trash_dir = settings.trash_dir || "";
  Object.assign(settingsDraft, numberValues(settings));
  settingsDraft.auto_generate_previews = Boolean(settings.auto_generate_previews);
  settingsDraft.live_preview = settings.live_preview !== false;
  settingsDraft.live_hover_enabled = settings.live_hover_enabled !== false;
  settingsDraft.live_muted = Boolean(settings.live_muted);
  settingsDraft.local_whisper_model = settings.local_whisper_model || "small";
  settingsDraft.include_subdirs = settings.include_subdirs !== false;
  settingsDraft.hardware_accel = settings.hardware_accel !== false;
  settingsDraft.auto_generate_subtitles = Boolean(settings.auto_generate_subtitles);
  settingsDraft.auto_translate_subtitles = Boolean(settings.auto_translate_subtitles);
  settingsDraft.overwrite_archive = Boolean(settings.overwrite_archive);
  settingsDraft.subtitle_generator.mode = settings.subtitle_generator?.mode || "local";
  settingsDraft.subtitle_generator.command = settings.subtitle_generator?.command || "";
  settingsDraft.subtitle_translator = { mode: "local", command: "", ...settings.subtitle_translator };
  settingsDraft.hotkeys = mergeEffectiveHotkeys(settings.hotkeys);
  syncedSnapshot.value = JSON.stringify(buildSettingsPayload(settingsDraft));
}

/** 只提交本次编辑的字段，让其他设备的设置保留在服务端。 */
export function changedSettings(payload) {
  const previous = JSON.parse(syncedSnapshot.value || "{}");
  const patch = {};
  for (const [key, value] of Object.entries(payload)) {
    if (JSON.stringify(value) === JSON.stringify(previous[key])) continue;
    // The API merges provider/hotkey fields. Leave unrelated custom values alone.
    patch[key] = value && typeof value === "object"
      ? Object.fromEntries(Object.entries(value).filter(([name, val]) => val !== previous[key]?.[name]))
      : value;
  }
  return patch;
}

/** 保存成功后调用：以已保存 payload 作为新的干净基线。 */
export function markSettingsSynced(payload) {
  syncedSnapshot.value = JSON.stringify(payload || buildSettingsPayload(settingsDraft));
}

export const settingsDirty = computed(
  () => syncedSnapshot.value !== "" && JSON.stringify(buildSettingsPayload(settingsDraft)) !== syncedSnapshot.value,
);

export const settingsStateText = computed(() =>
  settingsDirty.value ? "有未保存更改" : settingsUi.pendingSave ? "保存中" : "已保存",
);

/** 当前生效的截图张数（表单值，已 clamp）。 */
export function currentScreenshotCount() {
  return clampScreenshotCount(Number(settingsDraft.screenshot_count || 4));
}


/** 设置改为整页后的打开入口。 */
export function openSettingsPage(tab) {
  if (tab) settingsUi.tab = tab;
  settingsUi.open = true;
}
