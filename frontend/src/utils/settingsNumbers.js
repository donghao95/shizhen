// Keep the number fields and their browser-side limits in sync with AppSettings.
export const numberSettings = {
  image_warm_ahead: { label: '向后预载条数', min: 0, max: 30, initial: 10 },
  image_warm_behind: { label: '向前预载条数', min: 0, max: 10, initial: 1 },
  image_warm_concurrency: { label: '同时预载的截图数', min: 1, max: 8, initial: 4 },
  image_warm_keep_seconds: { label: '截图内存缓存保留时间（秒）', min: 15, max: 600, initial: 120 },
  screenshot_max_edge: { label: '截图长边上限（像素）', min: 320, max: 3840, initial: 1280 },
  screenshot_webp_quality: { label: 'WebP 质量', min: 1, max: 100, initial: 80 },
  live_hover_delay_ms: { label: 'Live 悬停等待时间（毫秒）', min: 0, max: 2000, initial: 150 },
  live_width: { label: 'Live 视频宽度上限（像素）', min: 160, max: 1280, initial: 480 },
  live_crf: { label: 'Live 压缩质量（CRF，越小越清晰）', min: 18, max: 40, initial: 28 },
  live_duration_seconds: { label: 'Live 片段时长（秒）', min: 1, max: 10, initial: 2 },
  queue_workers: { label: '队列并发任务数', min: 1, max: 8, initial: 3 },
  bulk_page_size: { label: '批量清理每页条数', min: 1, max: 100, initial: 10 },
  player_seek_seconds: { label: '播放器快进／快退步长（秒）', min: 1, max: 60, initial: 5 },
  trash_retention_days: { label: '回收站保留天数', min: 1, max: 3650, initial: 30 },
};

export function settingNumber(key, value) {
  const { min, max, initial } = numberSettings[key];
  if (value == null || value === '') return initial;
  const n = Number(value);
  return Number.isFinite(n) ? Math.max(min, Math.min(max, Math.round(n))) : initial;
}

export function numberValues(settings = {}) {
  return Object.fromEntries(Object.keys(numberSettings).map(key => [key, settingNumber(key, settings[key])]));
}
