<script setup>
import { onBeforeUnmount, onMounted, ref, watch } from "vue";
import { closePlayer, playerState, registerPlayerElement } from "../../stores/player.js";
import { useModalFocus } from "../../composables/useModalFocus.js";

const cardRef = ref(null);
const videoEl = ref(null);
useModalFocus(() => playerState.open, cardRef);

// Chromium 原生播放控件一旦被点/拖过就会吞掉键盘事件：Escape 连 keyup 都不派发到
// 页面，弹窗于是关不掉；指针事件同样被吞，页面侧探测不到这次交互（F3）。
// 唯一可靠的解法是把焦点从 <video> 上拿走——这里在弹窗打开期间轮询，发现 video
// 又拿到焦点就 blur。`seeking` 期间跳过，免得打断正在进行的拖动。
// 键盘操作不受影响：空格 / ←→ / Esc 都由应用自己的快捷键处理（stores/hotkeys.js）。
const FOCUS_RELEASE_INTERVAL_MS = 200;
let focusReleaseTimer = 0;

function startFocusRelease() {
  if (focusReleaseTimer) {
    return;
  }
  focusReleaseTimer = window.setInterval(() => {
    const el = videoEl.value;
    if (el && document.activeElement === el && !el.seeking) {
      el.blur();
    }
  }, FOCUS_RELEASE_INTERVAL_MS);
}

function stopFocusRelease() {
  if (focusReleaseTimer) {
    window.clearInterval(focusReleaseTimer);
    focusReleaseTimer = 0;
  }
}

watch(
  () => playerState.open,
  (open) => (open ? startFocusRelease() : stopFocusRelease()),
);

onMounted(() => {
  registerPlayerElement(videoEl.value);
});

onBeforeUnmount(stopFocusRelease);
</script>

<template>
  <div class="modal-shell player-shell" :class="{ 'is-hidden': !playerState.open }" :aria-hidden="!playerState.open">
    <div class="modal-backdrop" @click="closePlayer()"></div>
    <section ref="cardRef" tabindex="-1" class="modal-card player-card" role="dialog" aria-modal="true" aria-labelledby="playerTitle">
      <div class="modal-head">
        <div>
          <div class="panel-label">预览播放</div>
          <h2 id="playerTitle">{{ playerState.title }}</h2>
        </div>
        <button type="button" class="ghost" @click="closePlayer()">关闭</button>
      </div>
      <div v-show="playerState.statusVisible" class="player-status">{{ playerState.status }}</div>
      <video ref="videoEl" class="player-video" controls playsinline preload="metadata" :src="playerState.src || undefined"></video>
      <div class="modal-footer player-footer">
        <div class="hint-text">空格播放/暂停 · ←/→ 快退/快进 · Esc 关闭</div>
      </div>
    </section>
  </div>
</template>
