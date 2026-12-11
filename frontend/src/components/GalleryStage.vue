<script setup>
import { computed, ref } from "vue";
import { trigger, ui, handleError } from "../stores/app.js";
import { viewport } from "../stores/viewport.js";
import { displayPreviewSrc, previewImageSrc, warmTelemetry } from "../stores/imageWarm.js";
import { classifyPreviewShape, getPreviewMetric, previewMetrics } from "../stores/previewMetrics.js";
import { logger } from "../stores/logger.js";
import { liveClick, liveMouseEnter, liveMouseLeave, unlockLiveSound } from "../stores/live.js";
import { openSettingsPage } from "../stores/settings.js";
import PreviewSlot from "./PreviewSlot.vue";

const value = computed(() => ui.value);
const gridEl = ref(null);

const layout = computed(() => (viewport.isMobile ? "mobile" : "desktop"));

/** 无当前条时不做 6 格占位，只留一块空画布 + 主 CTA。 */
const showSlotGrid = computed(() => {
  const v = value.value;
  if (!v) return false;
  return Boolean(v.hasCurrent || v.previewCount > 0);
});

const items = computed(() => {
  const v = value.value;
  if (!v || !showSlotGrid.value) return [];
  void warmTelemetry.blobVersion;
  void previewMetrics.version;
  const fallbackRatio =
    v.currentVideo?.width && v.currentVideo?.height
      ? Number(v.currentVideo.width) / Number(v.currentVideo.height)
      : 1;
  return Array.from({ length: v.slotCount }, (_, index) => {
    const slotIndex = index + 1;
    const url = v.previewUrls[index];
    if (!url) {
      return {
        key: `placeholder-${slotIndex}`,
        index: slotIndex,
        kind: "placeholder",
        shape: "landscape",
        label: v.slotsGenerating
          ? `截图 ${slotIndex} 生成中…`
          : `截图 ${slotIndex} 等待生成`,
      };
    }
    const networkSrc = previewImageSrc(url, v.currentVideo);
    const src = displayPreviewSrc(networkSrc);
    const metric = getPreviewMetric(networkSrc);
    return {
      key: networkSrc,
      index: slotIndex,
      kind: "image",
      src,
      networkSrc,
      blobHit: src !== networkSrc,
      shape: classifyPreviewShape(metric?.ratio || fallbackRatio),
    };
  });
});

/** 当前这一屏以横图还是竖图为主：格子比例与网格列数都跟着它走。 */
const shapeMode = computed(() => {
  const imageItems = items.value.filter((item) => item.kind === "image");
  if (!imageItems.length) return "landscape";
  const portraitCount = imageItems.filter((item) => item.shape === "portrait").length;
  return portraitCount >= Math.ceil(imageItems.length / 2) ? "portrait" : "landscape";
});

const gridStyle = computed(() => {
  const itemCount = Math.max(1, items.value.length);
  // 列数**定死**，手机与桌面同一规则：竖屏 3 列（6 张 = 3×2）、横屏 2 列（6 张 = 2×3）。
  // 不按屏幕尺寸或高度预算推算——曾按「格子比例 + 可用宽度 + 高度预算」推列数，
  // 矮屏手机上竖图会变成 4×2、格子小到看不清。高度超出就整页滚动。
  const hasPortrait = items.value.some((item) => item.kind === "image" && item.shape === "portrait");
  const preferredColumns = shapeMode.value === "portrait" || hasPortrait ? 3 : 2;
  const columns = Math.max(1, Math.min(preferredColumns, itemCount));
  return { "--preview-grid-columns": String(columns) };
});

const showEmptyStage = computed(() => {
  const v = value.value;
  return Boolean(v && !showSlotGrid.value);
});

function onImgLoad(payload) {
  const { networkSrc, naturalWidth, naturalHeight, elapsed } = payload;
  logger.debug(
    "[img load]",
    networkSrc.split("/").slice(-2).join("/"),
    `${Math.round(elapsed)}ms`,
    naturalWidth,
    "x",
    naturalHeight,
  );
}

function onEmptyPrimary() {
  const v = value.value;
  if (!v) return;
  // 没有列表、或已全部处理完：主 CTA 都是重新扫描
  if (!v.hasVideos || v.allProcessed) {
    trigger("api/scan", { requireSavedSettings: true }).catch(handleError);
    return;
  }
  trigger("api/jobs/start", { requireSavedSettings: true }).catch(handleError);
}
</script>

<template>
  <section v-if="value" class="panel gallery-stage">
    <div class="gallery-head">
      <div class="gallery-heading">
        <div class="panel-label">当前审阅</div>
        <div class="gallery-current-name" :title="value.videoName">{{ value.videoName }}</div>
      </div>
      <div class="gallery-side">
        <div class="gallery-title">截图</div>
        <div class="gallery-meta">{{ value.hasCurrent ? value.previewSummary : "—" }}</div>
      </div>
    </div>

    <div
      v-if="showSlotGrid"
      ref="gridEl"
      class="preview-grid"
      :class="[`preview-grid--${layout}`, layout === 'mobile' && `preview-grid--mobile-${shapeMode}`]"
      :style="gridStyle"
      aria-live="polite"
    >
      <PreviewSlot
        v-for="item in items"
        :key="item.key"
        :item="item"
        @img-load="onImgLoad"
        @live-enter="liveMouseEnter"
        @live-leave="liveMouseLeave"
        @live-click="liveClick"
        @unlock="unlockLiveSound"
      />
      <!-- 占位槽存在但一张截图都没有：提示覆盖在网格上，不额外占一行高度 -->
      <div v-show="value.previewCount === 0" class="gallery-empty-hint" :class="{ 'is-loading': value.systemBusy }">
        <div class="gallery-empty-title">{{ value.galleryEmptyTitle }}</div>
        <div class="gallery-empty-text">{{ value.galleryEmptyText }}</div>
      </div>
    </div>

    <div v-else-if="showEmptyStage" class="gallery-empty-stage" :class="{ 'is-loading': value.systemBusy }">
      <div class="gallery-empty-title">{{ value.galleryEmptyTitle }}</div>
      <p class="gallery-empty-text">{{ value.galleryEmptyText }}</p>
      <div class="gallery-empty-actions">
        <button type="button" class="action-primary" @click="onEmptyPrimary">
          {{ !value.hasVideos ? "扫描目录" : value.allProcessed ? "重新扫描" : "开始处理" }}
        </button>
        <button type="button" class="ghost" @click="openSettingsPage()">打开设置</button>
      </div>
    </div>
  </section>
</template>