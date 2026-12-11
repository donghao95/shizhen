// 截图尺寸度量：img.onload 后记录 naturalWidth/Height → 宽高比，
// 驱动截图槽的横/竖形态与网格列数决策。非响应式 Map + 版本号。
import { reactive } from "vue";

const MAX_METRICS = 500;
const metricsBySrc = new Map();

export const previewMetrics = reactive({
  version: 0,
});

export function measurePreviewImage(src, naturalWidth, naturalHeight) {
  if (!src || !naturalWidth || !naturalHeight) return;
  const ratio = naturalWidth / naturalHeight;
  if (metricsBySrc.has(src)) {
    metricsBySrc.delete(src);
  } else if (metricsBySrc.size >= MAX_METRICS) {
    const oldestKey = metricsBySrc.keys().next().value;
    if (oldestKey !== undefined) {
      metricsBySrc.delete(oldestKey);
    }
  }
  metricsBySrc.set(src, { width: naturalWidth, height: naturalHeight, ratio });
  previewMetrics.version += 1;
}

export function getPreviewMetric(src) {
  return metricsBySrc.get(src) || null;
}

export function classifyPreviewShape(ratio) {
  if (!Number.isFinite(ratio) || ratio <= 0) {
    return "landscape";
  }
  return ratio >= 1 ? "landscape" : "portrait";
}
