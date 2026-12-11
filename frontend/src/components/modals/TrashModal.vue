<script setup>
import { computed, ref } from "vue";
import { closeTrash, loadTrashDetail, purgeTrash, restoreTrash, trashState } from "../../stores/trash.js";
import { handleError } from "../../stores/app.js";
import { formatBytes } from "../../utils/format.js";
import { useModalFocus } from "../../composables/useModalFocus.js";

const cardRef = ref(null);
useModalFocus(() => trashState.open, cardRef);

const summary = computed(() => trashState.summary);
const stateText = computed(() =>
  trashState.busy ? "处理中…" : trashState.loading ? "加载中…" : "就绪",
);
const dates = computed(() => summary.value?.dates || []);
const canPurge = computed(() => !trashState.busy && summary.value && summary.value.total_files > 0);

function toggleDate(date) {
  loadTrashDetail(date).catch(handleError);
}
function onPurge(scope) {
  purgeTrash(scope).catch(handleError);
}
function onRestoreDate(date) {
  restoreTrash(date, null).catch(handleError);
}
function onRestoreName(date, name) {
  restoreTrash(date, [name]).catch(handleError);
}
</script>

<template>
  <div class="modal-shell" :class="{ 'is-hidden': !trashState.open }" :aria-hidden="!trashState.open">
    <div class="modal-backdrop" @click="closeTrash()"></div>
    <section ref="cardRef" tabindex="-1" class="modal-card trash-card" role="dialog" aria-modal="true" aria-labelledby="trashTitle">
      <div class="modal-head">
        <div>
          <div class="panel-label">回收站</div>
          <h2 id="trashTitle">已删除文件</h2>
        </div>
        <div class="modal-actions">
          <div class="status-subtitle">{{ stateText }}</div>
          <button type="button" class="ghost" @click="closeTrash()">关闭</button>
        </div>
      </div>

      <section class="trash-stats">
        <div class="trash-stat">
          <div class="trash-stat-label">文件数</div>
          <div class="trash-stat-value">{{ summary ? summary.total_files : "—" }}</div>
        </div>
        <div class="trash-stat">
          <div class="trash-stat-label">占用空间</div>
          <div class="trash-stat-value">{{ summary ? formatBytes(summary.total_bytes) : "—" }}</div>
        </div>
        <div class="trash-stat">
          <div class="trash-stat-label">自动保留</div>
          <div class="trash-stat-value">{{ summary ? `${summary.retention_days} 天` : "—" }}</div>
        </div>
      </section>

      <div class="trash-list" aria-live="polite">
        <div v-if="trashState.loading || !summary" class="helper-text">
          {{ trashState.loading ? "正在读取回收站…" : "回收站不可用。" }}
        </div>
        <div v-else-if="!dates.length" class="helper-text">回收站是空的。</div>
        <template v-else>
          <div
            v-for="bucket in dates"
            :key="bucket.date"
            class="trash-row"
            :class="{ 'is-expanded': trashState.expandedDate === bucket.date }"
          >
            <div class="trash-row-main">
              <button type="button" class="trash-row-toggle" @click="toggleDate(bucket.date)">
                <span class="trash-row-date">{{ bucket.date }}</span>
                <span class="trash-row-meta">{{ bucket.file_count }} 个文件 · {{ formatBytes(bucket.total_bytes) }}</span>
                <span class="trash-row-caret">{{ trashState.expandedDate === bucket.date ? "▾" : "▸" }}</span>
              </button>
              <div class="trash-row-actions">
                <button type="button" class="ghost" @click="onRestoreDate(bucket.date)">全部恢复</button>
                <button type="button" class="danger" @click="onPurge(bucket.date)">清除</button>
              </div>
            </div>

            <div v-if="trashState.expandedDate === bucket.date" class="trash-detail">
              <div v-if="!trashState.detail" class="helper-text">正在加载…</div>
              <template v-else-if="!trashState.detail.entries.length">
                <div class="helper-text">该日期已无文件。</div>
              </template>
              <template v-else>
                <div class="trash-detail-head">
                  <span>{{ trashState.detail.total_files }} 个文件 · {{ formatBytes(trashState.detail.total_bytes) }}</span>
                  <button type="button" class="ghost" @click="onRestoreDate(trashState.detail.date)">
                    恢复该日期全部
                  </button>
                </div>
                <div class="trash-items">
                  <div v-for="entry in trashState.detail.entries" :key="entry.name" class="trash-item">
                    <div class="trash-item-info">
                      <span class="trash-item-name">{{ entry.name }}</span>
                      <span class="trash-item-size">{{ formatBytes(entry.size_bytes) }}</span>
                      <span
                        v-if="entry.original_path"
                        class="trash-origin"
                        :title="entry.original_path"
                      >
                        {{ entry.original_path }}
                      </span>
                      <span v-else class="trash-origin trash-origin--unknown">无原始路径记录</span>
                    </div>
                    <div class="trash-item-actions">
                      <button
                        v-if="entry.restorable"
                        type="button"
                        class="ghost"
                        @click="onRestoreName(trashState.detail.date, entry.name)"
                      >
                        恢复
                      </button>
                    </div>
                  </div>
                </div>
              </template>
            </div>
          </div>
        </template>
      </div>

      <div class="modal-footer">
        <div class="hint-text">恢复会把文件搬回原位置；清除不可恢复。删除的文件按日期分目录存放，超过保留期会自动清理。</div>
        <div class="modal-actions">
          <button type="button" class="ghost" :disabled="!canPurge" @click="onPurge('expired')">清除过期</button>
          <button type="button" class="danger" :disabled="!canPurge" @click="onPurge('all')">清空回收站</button>
        </div>
      </div>
    </section>
  </div>
</template>
