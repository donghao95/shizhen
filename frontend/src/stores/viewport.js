// 视口状态（120ms 去抖），只用于 mobile/desktop 布局切换。
// 断点与 CSS 的 760px 对齐；桌面/平板共用 desktop 网格。
// 不存 width/height：列数由形态定死、格子尺寸全交给 CSS，宽高没人读（曾给
// 「按屏幕算列数」的实现用，那段已删）。
import { reactive } from "vue";

export const viewport = reactive({
  isMobile: window.innerWidth <= 760,
});

let timer = 0;
window.addEventListener("resize", () => {
  window.clearTimeout(timer);
  timer = window.setTimeout(() => {
    viewport.isMobile = window.innerWidth <= 760;
  }, 120);
});
