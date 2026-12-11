// 快捷键定义（纯常量/纯函数，供 settings 草稿与热键系统共享）。

export const DEFAULT_HOTKEYS = {
  next: "ArrowRight",
  prev: "ArrowLeft",
  archive: "KeyA",
  delete: "KeyX",
  undo: "KeyZ",
  preview: "Space",
  help: "Slash",
};

export const HOTKEY_ACTIONS = [
  { id: "next", label: "下一个视频", desc: "允许长按连发" },
  { id: "prev", label: "上一个视频", desc: "允许长按连发" },
  { id: "archive", label: "归档当前", desc: "与点按「归档」按钮一致" },
  { id: "delete", label: "删除当前", desc: "移入回收站，不弹确认；忽略长按" },
  { id: "undo", label: "撤销上一步", desc: "撤销最近删除/归档并跳回；忽略长按" },
  { id: "preview", label: "播放预览", desc: "打开/关闭播放器；播放器内空格=播放/暂停" },
  { id: "help", label: "快捷键说明", desc: "显示当前键位浮层" },
];

export const HOTKEY_CODE_LABELS = {
  ArrowLeft: "←",
  ArrowRight: "→",
  ArrowUp: "↑",
  ArrowDown: "↓",
  Space: "空格",
  Enter: "回车",
  Escape: "Esc",
  Delete: "Delete",
  Backspace: "Backspace",
  Tab: "Tab",
  Slash: "?",
  Comma: ",",
  Period: ".",
  Semicolon: ";",
  Quote: "'",
  BracketLeft: "[",
  BracketRight: "]",
  Backslash: "\\",
  Minus: "-",
  Equal: "=",
  Backquote: "`",
};

export function formatHotkeyCode(code) {
  if (!code) return "未设置";
  if (HOTKEY_CODE_LABELS[code]) return HOTKEY_CODE_LABELS[code];
  if (code.startsWith("Key")) return code.slice(3);
  if (code.startsWith("Digit")) return code.slice(5);
  return code;
}

/** 服务端已保存配置 + 默认值 → 生效键位；冲突时保留先出现的动作。 */
export function mergeEffectiveHotkeys(saved = {}, base = DEFAULT_HOTKEYS) {
  const merged = { ...base };
  for (const [action, code] of Object.entries(saved || {})) {
    if (base[action] && typeof code === "string" && code) {
      merged[action] = code;
    }
  }
  const seen = new Map();
  for (const action of Object.keys(merged)) {
    const code = merged[action];
    if (seen.has(code)) {
      merged[action] = "";
    } else {
      seen.set(code, action);
    }
  }
  return merged;
}
