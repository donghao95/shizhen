<script setup>
import { computed, defineAsyncComponent, onMounted, watchEffect } from "vue";
import { fetchInitialState, handleError, state } from "./stores/app.js";
import { initStream, reconnectStream } from "./stores/stream.js";
import { installHotkeys } from "./stores/hotkeys.js";
import { settingsUi } from "./stores/settings.js";
import { bulkState } from "./stores/bulk.js";
import { trashState } from "./stores/trash.js";
import { folderPickerState } from "./stores/folderPicker.js";
import { confirmState } from "./stores/confirm.js";
import { playerState } from "./stores/player.js";
import { feedState, feedPrefs, installFeedHistory } from "./stores/feed.js";
import { setFeedWarmWindow } from "./stores/feedWarm.js";
import { FEED_BUILD_ENABLED, feedAvailable } from "./stores/features.js";
import TopBar from "./components/TopBar.vue";
import GalleryStage from "./components/GalleryStage.vue";
import ReviewSidebar from "./components/ReviewSidebar.vue";
import ActivityBar from "./components/ActivityBar.vue";
import MobileDock from "./components/MobileDock.vue";
import ToastRegion from "./components/ToastRegion.vue";
import SettingsPage from "./components/SettingsPage.vue";
import FolderPickerModal from "./components/modals/FolderPickerModal.vue";
import BulkCleanupModal from "./components/modals/BulkCleanupModal.vue";
import TrashModal from "./components/modals/TrashModal.vue";
import PlayerModal from "./components/modals/PlayerModal.vue";
import ConfirmModal from "./components/modals/ConfirmModal.vue";
const FeedStage = FEED_BUILD_ENABLED ? defineAsyncComponent(() => import("./components/FeedStage.vue")) : null;

// 设置是整页路由，不进 modal 栈；其余弹窗仍锁滚动
const anyModalOpen = computed(
  () =>
    bulkState.open ||
    folderPickerState.open ||
    trashState.open ||
    confirmState.open ||
    playerState.open,
);

watchEffect(() => {
  document.body.classList.toggle("modal-open", anyModalOpen.value || feedState.open);
  document.body.classList.toggle("settings-page-open", settingsUi.open);
});

if (FEED_BUILD_ENABLED) watchEffect(() => {
  const at = state.localPosition;
  const ids = [state.localVideos[at], ...(feedPrefs.preload && !feedPrefs.saveData
    ? [state.localVideos[at + 1], state.localVideos[at + 2], state.localVideos[at - 1]] : [])]
    .filter(Boolean).map(item => item.video_id);
  setFeedWarmWindow(ids, feedAvailable.value && feedPrefs.compressed && !settingsUi.open);
});

let feedHistoryInstalled = false;

function bootApp() {
  fetchInitialState()
    .then(() => {
      if (FEED_BUILD_ENABLED && !feedHistoryInstalled) {
        installFeedHistory();
        feedHistoryInstalled = true;
      }
      initStream();
    })
    .catch((error) => {
      handleError(error);
      reconnectStream();
    });
}

onMounted(() => {
  installHotkeys();
  bootApp();
});
</script>

<template>
  <SettingsPage v-if="settingsUi.open" />
  <FeedStage v-else-if="feedAvailable && feedState.open" />

  <div v-else class="app-shell">
    <template v-if="!state.data">
      <div class="panel gallery-empty-stage boot-fallback" :class="{ 'is-loading': state.bootLoading }">
        <div class="gallery-empty-title">
          {{ state.bootLoading ? "正在连接拾帧…" : state.bootError || "无法连接到拾帧服务" }}
        </div>
        <div v-if="!state.bootLoading" class="gallery-empty-actions">
          <button type="button" class="action-primary" @click="bootApp">重新连接</button>
        </div>
      </div>
    </template>
    <template v-else>
      <TopBar />
      <div class="workspace">
        <div class="review-main">
          <GalleryStage />
          <ReviewSidebar />
        </div>
        <ActivityBar />
      </div>
    </template>
  </div>

  <MobileDock v-if="!settingsUi.open && !feedState.open" />
  <FolderPickerModal />
  <BulkCleanupModal />
  <TrashModal />
  <PlayerModal />
  <ConfirmModal />
  <ToastRegion />
</template>
