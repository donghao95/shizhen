// Toast 队列：info / success / error，可带一个动作按钮。
import { reactive } from "vue";

let seq = 0;
export const toasts = reactive([]);

export function dismissToast(id) {
  const index = toasts.findIndex((item) => item.id === id);
  if (index >= 0) toasts.splice(index, 1);
}

export function showToast(message, kind = "info", action = null) {
  const id = ++seq;
  toasts.push({ id, message, kind, action });
  window.setTimeout(() => dismissToast(id), action ? 8000 : 3200);
}
