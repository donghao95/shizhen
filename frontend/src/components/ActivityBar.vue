<script setup>
import { computed, ref, watch } from "vue";
import { state as appState, ui } from "../stores/app.js";
import { stageLabels } from "../utils/statusModel.js";

const value = computed(() => ui.value);

const visible = ref(false);
let idleTimer = 0;

const activity = computed(() => {
  const data = appState.data;
  const v = value.value;
  if (!data || !v) return null;
  const scanActive = v.scanActive;
  const queueActive = v.queueActive;
  const bulkActive = v.bulkActive;
  const active = scanActive || queueActive || bulkActive;
  if (!active) {
    // 扫描中止且带错误：常驻到下次扫描（原顶栏「扫描」卡的落点——那条卡删掉后，
    // 这是唯一没人接的过去时状态）。用户自己点停的（无 last_error）不提醒，
    // 主按钮已经变成「扫描」把入口摆在那里了。
    const lastError = data.scan?.last_error;
    if (data.scan?.state === "stopped" && lastError) {
      return { active: true, tone: "warn", label: "扫描已中止", percent: 0, meta: String(lastError).slice(0, 80) };
    }
    return { active: false, label: "处理中", percent: 0, meta: "" };
  }

  if (bulkActive && !scanActive && !queueActive) {
    const total = Number(data.bulk_cleanup_progress?.total_count || 0);
    const done = Number(data.bulk_cleanup_progress?.processed_count || 0);
    return {
      active: true,
      label: "批量清理中",
      percent: total ? Math.round((done / total) * 100) : 0,
      meta: total ? `${done} / ${total}` : "",
    };
  }
  if (scanActive && !queueActive) {
    const total = Number(data.scan?.total_videos || 0);
    const done = Number(data.scan?.scanned_videos || 0);
    return {
      active: true,
      label: "扫描中",
      percent: total ? Math.round((done / total) * 100) : 0,
      meta: total ? `${done} / ${total}` : data.scan?.current_path || "",
    };
  }
  const total = Number(data.queue?.total_videos || 0);
  const done = Number(data.queue?.processed_videos || 0);
  const stage = data.queue?.current_stage ? stageLabels[data.queue.current_stage] || data.queue.current_stage : "";
  return {
    active: true,
    label: v.queueState === "stopping" ? "停止中" : "处理中",
    percent: total ? Math.round((done / total) * 100) : 0,
    meta: `${done} / ${total}${stage ? ` · ${stage}` : ""}`,
  };
});

// 可见性：活动期常驻；结束后再挂 1.5s 让用户看到 100%
watch(
  activity,
  (next, prev) => {
    if (next?.active) {
      window.clearTimeout(idleTimer);
      visible.value = true;
      return;
    }
    if (prev?.active) {
      idleTimer = window.setTimeout(() => {
        visible.value = false;
      }, 1500);
    }
  },
  { immediate: true },
);
</script>

<template>
  <section
    v-if="activity"
    class="panel activity-bar"
    :class="{ 'is-visible': visible }"
    :data-tone="activity.tone || 'active'"
    aria-live="polite"
  >
    <div class="activity-bar-label">{{ activity.label }}</div>
    <div class="activity-bar-track">
      <div class="activity-bar-fill" :style="{ width: `${Math.max(0, Math.min(100, activity.percent))}%` }"></div>
    </div>
    <div class="activity-bar-meta">{{ activity.meta }}</div>
  </section>
</template>
