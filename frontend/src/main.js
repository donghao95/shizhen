import { createApp } from "vue";
import App from "./App.vue";
import { logger } from "./stores/logger.js";
import { showToast } from "./stores/toast.js";

import "./styles/tokens.css";
import "./styles/base.css";
import "./styles/layout.css";
import "./styles/gallery.css";
import "./styles/modals.css";
import "./styles/toast.css";
if (import.meta.env.VITE_SHIZHEN_FEED === "1") import("./styles/feed.css");

const app = createApp(App);

function reportGlobalError(prefix, error) {
  // unhandledrejection 的 reason 可能是任意值，统一转成可读文本
  const detail = error?.message || String(error);
  logger.error("[global]", prefix, detail, error?.stack || "");
  showToast(detail || "发生未知错误", "error");
}

// 渲染/生命周期钩子内抛错：不再静默吞掉，用户能看到提示而不是界面卡死
app.config.errorHandler = (error, _instance, info) => {
  reportGlobalError(`render hook ${info}`, error);
};

window.addEventListener("unhandledrejection", (event) => {
  reportGlobalError("unhandled rejection", event.reason);
  event.preventDefault();
});

app.mount("#app");
