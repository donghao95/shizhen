// ── 全局快捷键系统 ─────────────────────────────────────────────
// 键位可在设置 · 快捷键里改（草稿随设置一起保存）；冲突时后写的动作清空。
// 弹窗打开（含设置/回收站/批量清理/目录选择/确认）时不响应全局快捷键；
// 播器打开时空格=播放/暂停、←/→=按已保存步长快进/快退、Esc=关闭。
import { reactive } from "vue";
import { settingNumber } from "../utils/settingsNumbers.js";
import { HOTKEY_ACTIONS, formatHotkeyCode, mergeEffectiveHotkeys } from "../utils/hotkeyDefs.js";
import { state as appState, navigate, trigger, undoLatestDelete, ui, handleError } from "./app.js";
import { settingsDraft, settingsUi } from "./settings.js";
import { tryCloseSettings } from "./settingsActions.js";
import { closePlayer, openPlayer, playerState, seekPlayer, togglePlayerPlayback } from "./player.js";
import { trashState, closeTrash } from "./trash.js";
import { bulkState, closeBulkCleanup } from "./bulk.js";
import { folderPickerState, closeFolderPicker } from "./folderPicker.js";
import { confirmState, resolveConfirm } from "./confirm.js";
import { showToast } from "./toast.js";
import { closeFeed, feedState } from "./feed.js";

export const hotkeyEditor = reactive({
  listeningAction: null,
  pendingCode: "",
});

/** 生效键位（已保存配置 + 默认值；编辑期草稿在 settingsDraft.hotkeys）。 */
export function getEffectiveHotkeys() {
  return mergeEffectiveHotkeys(appState.data?.settings?.hotkeys);
}

/** 编辑草稿：设置弹窗里捕获的新键位（冲突动作清空）。 */
export function setHotkeyBinding(action, code) {
  const hotkeys = { ...(settingsDraft.hotkeys || getEffectiveHotkeys()) };
  for (const [other, otherCode] of Object.entries(hotkeys)) {
    if (other !== action && otherCode === code) {
      hotkeys[other] = "";
    }
  }
  hotkeys[action] = code;
  settingsDraft.hotkeys = hotkeys; // dirty 由 settings store 自动判定
}

export function resetHotkeysDraft() {
  hotkeyEditor.listeningAction = null;
  hotkeyEditor.pendingCode = "";
}

function anyBlockingModalOpen() {
  return (
    confirmState.open ||
    folderPickerState.open ||
    settingsUi.open ||
    bulkState.open ||
    trashState.open
  );
}

function canUseHotkeyAction(action) {
  const value = ui.value;
  if (!value) return false;
  if (playerState.open) {
    return action === "preview" || action === "next" || action === "prev";
  }
  switch (action) {
    case "next":
    case "prev":
    case "archive":
    case "delete":
    case "preview":
      return value.hasCurrent && !value.busy;
    case "undo":
      return !value.undoBusy;
    case "help":
      return true;
    default:
      return false;
  }
}

export function showHotkeyHelp() {
  const hotkeys = settingsUi.open ? (settingsDraft.hotkeys || getEffectiveHotkeys()) : getEffectiveHotkeys();
  const lines = HOTKEY_ACTIONS.map((item) => `${item.label}：${formatHotkeyCode(hotkeys[item.id])}`);
  showToast(lines.join(" · "), "success");
}

async function runHotkeyAction(action, event) {
  if (!canUseHotkeyAction(action)) {
    return;
  }
  const destructive = action === "delete" || action === "undo";
  if (destructive && event.repeat) {
    return;
  }

  // 播放器打开时：空格=播放/暂停，←/→=按已保存步长快进/快退，Esc=关闭
  if (playerState.open) {
    if (action === "preview") {
      event.preventDefault();
      togglePlayerPlayback();
      return;
    }
    if (action === "next") {
      event.preventDefault();
      seekPlayer(settingNumber("player_seek_seconds", appState.data?.settings?.player_seek_seconds));
      return;
    }
    if (action === "prev") {
      event.preventDefault();
      seekPlayer(-settingNumber("player_seek_seconds", appState.data?.settings?.player_seek_seconds));
      return;
    }
    // 播放器内不响应删除/归档等
    return;
  }

  switch (action) {
    case "next":
      event.preventDefault();
      await navigate("api/nav/next", 1);
      break;
    case "prev":
      event.preventDefault();
      await navigate("api/nav/previous", -1);
      break;
    case "archive":
      await trigger("api/action/archive", { source: "hotkey" });
      break;
    case "delete":
      await trigger("api/action/delete", { source: "hotkey" });
      break;
    case "undo":
      await undoLatestDelete();
      break;
    case "preview":
      event.preventDefault();
      await openPlayer();
      break;
    case "help":
      showHotkeyHelp();
      break;
    default:
      break;
  }
}

function findHotkeyActionByCode(code, hotkeys) {
  if (!code) return null;
  for (const action of Object.keys(hotkeys)) {
    if (hotkeys[action] === code) {
      return action;
    }
  }
  return null;
}

function isTypingTarget(target) {
  if (!(target instanceof HTMLElement)) {
    return false;
  }
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable === true;
}

let installed = false;

/** App 挂载后调用一次，安装全局 keydown。 */
export function installHotkeys() {
  if (installed) return;
  installed = true;

  document.addEventListener("keydown", (event) => {
    // 设置里的键位捕获优先
    if (settingsUi.open && hotkeyEditor.listeningAction) {
      if (event.key === "Escape") {
        hotkeyEditor.listeningAction = null;
        hotkeyEditor.pendingCode = "";
        event.preventDefault();
        return;
      }
      if (event.ctrlKey || event.metaKey || event.altKey) {
        return;
      }
      if (["Shift", "Control", "Alt", "Meta"].includes(event.key)) {
        return;
      }
      event.preventDefault();
      hotkeyEditor.pendingCode = event.code;
      setHotkeyBinding(hotkeyEditor.listeningAction, event.code);
      hotkeyEditor.listeningAction = null;
      hotkeyEditor.pendingCode = "";
      return;
    }

    if (event.key === "Escape" && confirmState.open) {
      resolveConfirm(false);
      return;
    }
    if (event.key === "Escape" && playerState.open) {
      closePlayer();
      return;
    }
    if (event.key === "Escape" && folderPickerState.open) {
      closeFolderPicker();
      return;
    }
    // 弹窗叠在设置页之上（批量清理的入口在设置页里），Esc 先关弹窗再关设置页
    if (event.key === "Escape" && bulkState.open) {
      closeBulkCleanup();
      return;
    }
    if (event.key === "Escape" && settingsUi.open) {
      tryCloseSettings().catch(handleError);
      return;
    }
    if (event.key === "Escape" && trashState.open) {
      closeTrash();
      return;
    }
    if (event.key === "Escape" && feedState.open) {
      event.preventDefault();
      closeFeed();
      return;
    }

    // 弹窗打开（含设置/回收站/确认等）时不响应全局快捷键；播放器除外
    if (anyBlockingModalOpen()) {
      return;
    }
    if (isTypingTarget(event.target)) {
      return;
    }
    if (event.isComposing) {
      return;
    }
    if (event.ctrlKey || event.metaKey || event.altKey) {
      return;
    }
    if (feedState.open) return; // FeedStage owns its read-only preview keys.

    if (playerState.open) {
      if (event.code === "Space" || event.key === " ") {
        event.preventDefault();
        togglePlayerPlayback();
        return;
      }
      if (event.code === "ArrowRight") {
        event.preventDefault();
        seekPlayer(settingNumber("player_seek_seconds", appState.data?.settings?.player_seek_seconds));
        return;
      }
      if (event.code === "ArrowLeft") {
        event.preventDefault();
        seekPlayer(-settingNumber("player_seek_seconds", appState.data?.settings?.player_seek_seconds));
        return;
      }
    }

    const hotkeys = getEffectiveHotkeys();
    const action = findHotkeyActionByCode(event.code, hotkeys);
    if (!action) {
      return;
    }
    // 方向键/空格 preventDefault，避免页面滚动；破坏性键忽略 repeat
    if (["next", "prev", "preview"].includes(action)) {
      event.preventDefault();
    }
    runHotkeyAction(action, event).catch(handleError);
  });
}
