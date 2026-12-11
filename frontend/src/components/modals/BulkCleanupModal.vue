<script setup>
import { computed, ref } from "vue";
import {
  bulkRule,
  bulkState,
  clearAllBulkCleanup,
  closeBulkCleanup,
  executeBulkCleanup,
  fetchBulkCleanupPage,
  fetchBulkCleanupPreview,
  selectAllBulkCleanup,
  updateBulkCleanupSelection,
} from "../../stores/bulk.js";
import { state as appState, handleError } from "../../stores/app.js";
import { formatBytes, secondsToHuman } from "../../utils/format.js";
import { useModalFocus } from "../../composables/useModalFocus.js";

const pageInput = ref("1");
const cardRef = ref(null);
useModalFocus(() => bulkState.open, cardRef);

const preview = computed(() => bulkState.preview);
const progress = computed(() => appState.data?.bulk_cleanup_progress);
const progressActive = computed(() => Boolean(progress.value?.active));
const progressPercent = computed(() =>
  progress.value?.total_count
    ? Math.max(0, Math.min(100, Math.round((progress.value.processed_count / progress.value.total_count) * 100)))
    : 0,
);
const showProgress = computed(
  () =>
    progressActive.value ||
    (Number(progress.value?.total_count || 0) > 0 && Number(progress.value?.processed_count || 0) > 0),
);

const stateText = computed(() => {
  if (!preview.value) {
    return bulkState.loading ? "生成预览中..." : "尚未生成预览";
  }
  return bulkState.loading ? "加载中..." : `命中 ${preview.value.total_candidates} 个候选`;
});

const confirmText = computed(() => {
  if (!preview.value) {
    return "预览后才能确认删除；文件会移入应用回收站，可在「回收站」中恢复。";
  }
  return `将把已勾选的 ${preview.value.selected_candidates} 个视频移入应用回收站（可恢复），预计释放 ${formatBytes(preview.value.selected_size_bytes)}。`;
});

const controlsLocked = computed(
  () => bulkState.loading || bulkState.executing || progressActive.value,
);

const reasonsOf = (item) =>
  [item.matched_size ? "命中大小" : "", item.matched_duration ? "命中时长" : ""].filter(Boolean).join(" / ");

function onPreview() {
  fetchBulkCleanupPreview(1).catch(handleError);
}
function onSelectAll() {
  selectAllBulkCleanup().catch(handleError);
}
function onClearAll() {
  clearAllBulkCleanup().catch(handleError);
}
function onPrevPage() {
  fetchBulkCleanupPage(bulkState.page - 1)
    .then(() => syncPageInput())
    .catch(handleError);
}
function onNextPage() {
  fetchBulkCleanupPage(bulkState.page + 1)
    .then(() => syncPageInput())
    .catch(handleError);
}
function onJump() {
  fetchBulkCleanupPage(pageInput.value)
    .then(() => syncPageInput())
    .catch(handleError);
}
function onPageInputKeydown(event) {
  if (event.key !== "Enter") return;
  event.preventDefault();
  onJump();
}
function onPageInputBlur() {
  pageInput.value = String(bulkState.preview?.page || 1);
}
function onSelectPage() {
  if (!preview.value) return;
  updateBulkCleanupSelection(
    preview.value.items.map((item) => item.video_id),
    bulkState.page,
  )
    .then(() => syncPageInput())
    .catch(handleError);
}
function onClearPage() {
  updateBulkCleanupSelection([], bulkState.page)
    .then(() => syncPageInput())
    .catch(handleError);
}
function onToggleItem(targetItem, checked) {
  if (!preview.value) return;
  const selectedIds = preview.value.items
    .filter((item) => (item.video_id === targetItem.video_id ? checked : item.selected))
    .map((item) => item.video_id);
  updateBulkCleanupSelection(selectedIds, bulkState.page)
    .then(() => syncPageInput())
    .catch(handleError);
}
function onDelete() {
  executeBulkCleanup().catch(handleError);
}

function syncPageInput() {
  pageInput.value = String(bulkState.preview?.total_pages ? bulkState.preview.page : 1);
}
syncPageInput();
</script>

<template>
  <div class="modal-shell" :class="{ 'is-hidden': !bulkState.open }" :aria-hidden="!bulkState.open">
    <div class="modal-backdrop" @click="closeBulkCleanup()"></div>
    <section ref="cardRef" tabindex="-1" class="modal-card bulk-cleanup-card" role="dialog" aria-modal="true" aria-labelledby="bulkCleanupTitle">
      <div class="modal-head">
        <div>
          <div class="panel-label">批量清理</div>
          <h2 id="bulkCleanupTitle">规则预览后清理</h2>
        </div>
        <div class="modal-actions">
          <div class="status-subtitle">{{ stateText }}</div>
          <button type="button" class="ghost" :disabled="controlsLocked" @click="closeBulkCleanup()">关闭</button>
        </div>
      </div>

      <form class="settings-form" @submit.prevent>
        <fieldset :disabled="controlsLocked">
          <legend>清理规则</legend>

          <label class="checkbox" for="bulkCleanupEnableSize">
            <input id="bulkCleanupEnableSize" v-model="bulkRule.enableSize" type="checkbox" />
            启用大小条件
          </label>
          <label for="bulkCleanupMaxSize">小于多少 MB</label>
          <input id="bulkCleanupMaxSize" v-model.number="bulkRule.maxSizeMb" type="number" min="1" step="1" :disabled="controlsLocked || !bulkRule.enableSize" />

          <label class="checkbox" for="bulkCleanupEnableDuration">
            <input id="bulkCleanupEnableDuration" v-model="bulkRule.enableDuration" type="checkbox" />
            启用时长条件
          </label>
          <label for="bulkCleanupMaxDuration">小于多少秒</label>
          <input id="bulkCleanupMaxDuration" v-model.number="bulkRule.maxDurationSeconds" type="number" min="1" step="1" :disabled="controlsLocked || !bulkRule.enableDuration" />

          <label for="bulkCleanupMatchMode">匹配方式</label>
          <select id="bulkCleanupMatchMode" v-model="bulkRule.matchMode" :disabled="controlsLocked || !(bulkRule.enableSize && bulkRule.enableDuration)">
            <option value="any">满足任一条件</option>
            <option value="all">同时满足两个条件</option>
          </select>
        </fieldset>
      </form>

      <section class="bulk-summary">
        <div v-if="preview" class="video-meta-line">
          <span class="meta-chip">命中 {{ preview.total_candidates }}</span>
          <span class="meta-chip">已勾选 {{ preview.selected_candidates }}</span>
          <span class="meta-chip">命中大小 {{ formatBytes(preview.total_size_bytes) }}</span>
          <span class="meta-chip">已勾选大小 {{ formatBytes(preview.selected_size_bytes) }}</span>
          <span class="meta-chip">命中时长 {{ secondsToHuman(preview.total_duration_seconds) }}</span>
        </div>
        <div v-else class="video-meta-line">
          <span class="helper-text">设置规则后生成预览。</span>
        </div>
      </section>

      <section v-if="showProgress" class="bulk-progress" aria-live="polite">
        <div class="bulk-progress-head">
          <div class="status-text">
            {{
              progressActive
                ? `正在删除 ${progress.processed_count} / ${progress.total_count}${progress.current_video_name ? ` · ${progress.current_video_name}` : ""}`
                : `删除完成 ${progress?.processed_count || 0} / ${progress?.total_count || 0}`
            }}
          </div>
          <div class="status-subtitle">成功 {{ progress?.deleted_count || 0 }} | 失败 {{ progress?.failed_count || 0 }}</div>
        </div>
        <div class="bulk-progress-bar">
          <div class="bulk-progress-fill" :style="{ width: `${progressPercent}%` }"></div>
        </div>
      </section>

      <section class="bulk-candidates">
        <div class="bulk-candidate-actions">
          <button type="button" :disabled="controlsLocked" @click="onPreview">生成预览</button>
          <button type="button" class="ghost" :disabled="controlsLocked || !preview || preview.total_candidates <= 0" @click="onSelectAll">
            全部全选
          </button>
          <button type="button" class="ghost" :disabled="controlsLocked || !preview || preview.total_candidates <= 0" @click="onClearAll">
            全部全不选
          </button>
          <button type="button" class="ghost" :disabled="controlsLocked || !preview || !preview.items.length" @click="onSelectPage">
            本页全选
          </button>
          <button type="button" class="ghost" :disabled="controlsLocked || !preview || !preview.items.length" @click="onClearPage">
            本页全不选
          </button>
        </div>

        <div class="bulk-cleanup-list">
          <template v-if="preview">
            <label v-for="item in preview.items" :key="item.video_id" class="bulk-candidate-row">
              <input
                type="checkbox"
                :data-bulk-video-id="item.video_id"
                :checked="item.selected"
                :disabled="controlsLocked"
                @change="onToggleItem(item, $event.target.checked)"
              />
              <div class="bulk-candidate-main">
                <div class="bulk-candidate-name">{{ item.name }}</div>
                <div class="bulk-candidate-meta">
                  <span>{{ formatBytes(item.size_bytes) }}</span>
                  <span>{{ secondsToHuman(item.duration_seconds) }}</span>
                  <span>{{ reasonsOf(item) || "命中规则" }}</span>
                </div>
              </div>
            </label>
            <div v-if="!preview.items.length" class="helper-text">没有命中当前规则的候选文件。</div>
          </template>
          <div v-else class="helper-text">先设置规则并生成预览。</div>
        </div>

        <div class="bulk-pagination">
          <button
            type="button"
            class="ghost"
            :disabled="controlsLocked || !preview || preview.page <= 1"
            @click="onPrevPage"
          >
            上一页
          </button>
          <div class="status-subtitle">{{ preview ? `${preview.page} / ${preview.total_pages || 1}` : "0 / 0" }}</div>
          <div class="bulk-page-jump">
            <input
              id="bulkCleanupPageInput"
              v-model="pageInput"
              type="number"
              min="1"
              step="1"
              inputmode="numeric"
              :disabled="controlsLocked || !preview || (preview.total_pages || 0) <= 1"
              @keydown="onPageInputKeydown"
              @blur="onPageInputBlur"
            />
            <button
              id="bulkCleanupPageJumpBtn"
              type="button"
              class="ghost"
              :disabled="controlsLocked || !preview || (preview.total_pages || 0) <= 1"
              @click="onJump"
            >
              跳转
            </button>
          </div>
          <button
            type="button"
            class="ghost"
            :disabled="controlsLocked || !preview || preview.page >= (preview.total_pages || 1)"
            @click="onNextPage"
          >
            下一页
          </button>
        </div>
      </section>

      <div class="modal-footer">
        <div class="hint-text">{{ confirmText }}</div>
        <button
          type="button"
          class="danger"
          :disabled="!preview || preview.selected_candidates <= 0 || bulkState.executing || progressActive"
          @click="onDelete"
        >
          {{ bulkState.executing ? "删除中..." : "确认移到回收站" }}
        </button>
      </div>
    </section>
  </div>
</template>
