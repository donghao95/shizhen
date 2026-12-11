// 确认弹窗：requestConfirm(message, { detail, danger }) → Promise<boolean>
import { reactive } from "vue";

export const confirmState = reactive({
  open: false,
  message: "",
  detail: "",
  danger: false,
  _resolve: null,
});

export function requestConfirm(message, options = {}) {
  const { detail = "", danger = false } = options;
  confirmState.message = message;
  confirmState.detail = detail;
  confirmState.danger = danger;
  confirmState.open = true;
  return new Promise((resolve) => {
    confirmState._resolve = resolve;
  });
}

export function resolveConfirm(result) {
  const resolve = confirmState._resolve;
  confirmState._resolve = null;
  confirmState.open = false;
  if (resolve) resolve(result);
}
