<script setup>
import { onBeforeUnmount, ref, watch } from "vue";
import { measurePreviewImage } from "../stores/previewMetrics.js";
import { hardTeardownLiveSlot } from "../stores/live.js";

const props = defineProps({
  item: { type: Object, required: true },
});

const emit = defineEmits(["img-load", "live-enter", "live-leave", "live-click", "unlock"]);

const rootEl = ref(null);
const imgLoaded = ref(false);
let imgStartedAt = 0;

// src 置换（blob 命中 / 换图）时重置骨架态；blob 命中视为已加载
watch(
  () => props.item.src,
  () => {
    imgLoaded.value = props.item.blobHit;
  },
  { immediate: true },
);

function markLoadStart() {
  imgStartedAt = performance.now();
}
markLoadStart();
watch(() => props.item.src, markLoadStart);

function onImgLoad(event) {
  const img = event.target;
  imgLoaded.value = true;
  const elapsed = performance.now() - imgStartedAt;
  if (img.naturalWidth && img.naturalHeight) {
    measurePreviewImage(props.item.networkSrc, img.naturalWidth, img.naturalHeight);
  }
  emit("img-load", {
    networkSrc: props.item.networkSrc,
    naturalWidth: img.naturalWidth,
    naturalHeight: img.naturalHeight,
    elapsed,
  });
}

function onImgError() {
  imgLoaded.value = true;
}

onBeforeUnmount(() => {
  hardTeardownLiveSlot(rootEl.value);
});

function onEnter() {
  emit("live-enter", rootEl.value);
}
function onLeave() {
  emit("live-leave", rootEl.value);
}
function onSlotClick() {
  emit("live-click", rootEl.value);
}
</script>

<template>
  <div
    ref="rootEl"
    class="preview-slot preview-slot--grid"
    :class="{ 'preview-placeholder': item.kind === 'placeholder' }"
    :data-preview-key="item.kind === 'image' ? item.networkSrc : undefined"
    :data-preview-shape="item.shape"
    :role="item.kind === 'image' ? 'button' : undefined"
    :tabindex="item.kind === 'image' ? 0 : undefined"
    :aria-label="item.kind === 'image' ? `查看第 ${item.index} 张截图` : undefined"
    @mouseenter="onEnter"
    @mouseleave="onLeave"
    @click="onSlotClick"
    @keydown.enter.prevent.stop="onSlotClick"
    @keydown.space.prevent.stop="onSlotClick"
  >
    <span class="preview-index" aria-hidden="true">{{ item.index }}</span>
    <div class="preview-stage">
      <template v-if="item.kind === 'image'">
        <img
          data-preview-image="true"
          :class="['preview-img', { 'is-loading': !imgLoaded }]"
          :alt="`第 ${item.index} 张截图`"
          :src="item.src"
          @load="onImgLoad"
          @error="onImgError"
        />
        <video data-live-video="true" class="live-video" loop playsinline preload="auto"></video>
        <span class="live-spinner" aria-hidden="true"></span>
      </template>
      <span v-else class="preview-placeholder-label">{{ item.label }}</span>
    </div>
    <button v-if="item.kind === 'image'" type="button" class="live-unlock" @click.stop.prevent="emit('unlock')">
      开启声音
    </button>
  </div>
</template>
