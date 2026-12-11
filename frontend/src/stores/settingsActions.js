// 设置弹窗的动作编排（保存 / 关闭确认 / 回填草稿）。
// 单独成模块：它同时依赖 settings、confirm、app、client，避免核心
// store 之间互相 import。
import { request } from "../api/client.js";
import { bindState, handleError } from "./app.js";
import { showToast } from "./toast.js";
import { requestConfirm } from "./confirm.js";
import {
  buildSettingsPayload,
  changedSettings,
  markSettingsSynced,
  settingsDirty,
  settingsDraft,
  settingsUi,
  syncSettingsFromServer,
} from "./settings.js";
import { state as appState } from "./app.js";

export async function saveSettings() {
  settingsUi.pendingSave = true;
  try {
    const payload = buildSettingsPayload(settingsDraft);
    const data = await request("api/settings", {
      method: "POST",
      body: JSON.stringify(changedSettings(payload)),
    });
    settingsUi.pendingSave = false;
    markSettingsSynced(payload);
    bindState(data, { preserveDirty: false });
    settingsUi.open = false;
    showToast("设置已保存", "success");
    return data;
  } catch (error) {
    settingsUi.pendingSave = false;
    throw error;
  }
}

export async function tryCloseSettings() {
  if (settingsUi.open && settingsDirty.value) {
    const ok = await requestConfirm("设置尚未保存，关闭将丢弃更改。", {
      detail: "若已改好参数，请点「保存设置」。",
      danger: true,
    });
    if (!ok) {
      return;
    }
    // 丢弃草稿：下次打开从已保存配置恢复
    if (appState.data?.settings) {
      syncSettingsFromServer(appState.data.settings);
    }
  }
  settingsUi.open = false;
}

export { handleError };
