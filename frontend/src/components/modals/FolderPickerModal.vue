<script setup>
import { computed, ref } from "vue";
import { canSelectFolder, closeFolderPicker, confirmFolderPicker, folderPickerState, loadFolderListing } from "../../stores/folderPicker.js";
import { features } from "../../stores/features.js";
import { handleError } from "../../stores/app.js";
import { formatBytes } from "../../utils/format.js";
import { useModalFocus } from "../../composables/useModalFocus.js";

const cardRef = ref(null);
useModalFocus(() => folderPickerState.open, cardRef);

const stats = computed(() => folderPickerState.stats);

const statsChips = computed(() => {
  const data = stats.value;
  if (!data || data.error || folderPickerState.virtualRoot) return [];
  const chips = [
    { text: `视频 ${Number(data.video_count || 0)}${data.stats_truncated ? "（未完全统计）" : ""}` },
    { text: `体积 ${formatBytes(Number(data.video_size_bytes || 0))}` },
    { text: `子目录 ${Number(data.subdir_count || 0)}` },
  ];
  if (data.has_shizhen_cache) chips.push({ text: "已有拾帧缓存", accent: true });
  if (data.is_current_source) chips.push({ text: "当前源目录", accent: true });
  if (data.is_current_archive) chips.push({ text: "当前归档目录", accent: true });
  return chips;
});

const entries = computed(() => (Array.isArray(stats.value?.entries) ? stats.value.entries : []));
const videos = computed(() => (Array.isArray(stats.value?.videos) ? stats.value.videos : []));
const videoCount = computed(() => Number(stats.value?.video_count || 0));

const videosCountText = computed(() => {
  const shown = videos.value.length;
  const more = videoCount.value > shown || stats.value?.videos_truncated ? ` · 已显示 ${shown}` : "";
  return `共 ${videoCount.value} 个${more}`;
});

function openEntry(entry) {
  if (!folderPickerState.loading) {
    loadFolderListing(entry.path).catch(handleError);
  }
}

function goUp() {
  if (!folderPickerState.loading && folderPickerState.parent !== null) {
    loadFolderListing(folderPickerState.parent).catch(handleError);
  }
}
</script>

<template>
  <div class="modal-shell" :class="{ 'is-hidden': !folderPickerState.open }" :aria-hidden="!folderPickerState.open">
    <div class="modal-backdrop" @click="closeFolderPicker()"></div>
    <section ref="cardRef" tabindex="-1" class="modal-card folder-picker-card" role="dialog" aria-modal="true" aria-labelledby="folderPickerTitle">
      <div class="modal-head">
        <div>
          <div class="panel-label">选择文件夹</div>
          <h2 id="folderPickerTitle">{{ features.fnos_store ? "浏览已授权目录" : "浏览服务器目录" }}</h2>
        </div>
        <div class="modal-actions">
          <button type="button" class="ghost" @click="closeFolderPicker()">关闭</button>
        </div>
      </div>

      <div class="folder-picker-path">{{ folderPickerState.virtualRoot ? "已授权目录" : (folderPickerState.path || "(根目录)") }}</div>

      <div v-if="stats?.error" class="folder-picker-stats">
        <span class="helper-text" role="alert">读取目录失败：{{ stats.error }}</span>
        <button v-if="features.fnos_store" type="button" class="ghost" @click="loadFolderListing('')">重新读取授权目录</button>
      </div>
      <div v-else-if="folderPickerState.loading" class="folder-picker-stats" aria-live="polite">
        <span class="folder-picker-stat muted">统计中…</span>
      </div>
      <div v-else class="folder-picker-stats" aria-live="polite">
        <span v-for="(chip, index) in statsChips" :key="index" class="folder-picker-stat" :class="{ 'is-accent': chip.accent }">
          {{ chip.text }}
        </span>
      </div>

      <div class="folder-picker-list" aria-live="polite">
        <div v-if="folderPickerState.loading" class="helper-text">正在读取目录…</div>
        <template v-else-if="!stats?.error">
          <div v-if="entries.length" class="folder-picker-section-title">
            <span>{{ folderPickerState.virtualRoot ? "可选目录" : "子文件夹" }}</span>
            <span class="folder-picker-section-meta">{{ entries.length }} 个</span>
          </div>
          <button
            v-for="entry in entries"
            :key="entry.path"
            type="button"
            class="folder-picker-item"
            @click="openEntry(entry)"
          >
            {{ entry.name }}
          </button>
          <div v-if="!entries.length && !videoCount" class="helper-text">{{ folderPickerState.virtualRoot ? "当前账号没有可选目录。请管理员在飞牛应用中心的拾帧设置中授权，然后刷新列表。" : "此目录下没有子文件夹。" }}</div>
        </template>
      </div>

      <div v-if="videos.length || videoCount" class="folder-picker-videos-section">
        <div class="folder-picker-section-title">
          <span>目录内视频</span>
          <span class="folder-picker-section-meta">{{ videosCountText }}</span>
        </div>
        <div class="folder-picker-videos" aria-live="polite">
          <template v-if="videos.length">
            <div v-for="video in videos" :key="video.rel_path || video.name" class="folder-picker-video-row">
              <span class="folder-picker-video-name">{{ video.name }}</span>
              <span v-if="video.rel_path && video.rel_path !== video.name" class="folder-picker-video-path">{{ video.rel_path }}</span>
              <span class="folder-picker-video-size">{{ formatBytes(Number(video.size_bytes || 0)) }}</span>
            </div>
            <div v-if="videoCount > videos.length || stats?.videos_truncated" class="folder-picker-video-more">
              仅显示前 {{ videos.length }} 个，进入子目录可继续查看。
            </div>
          </template>
          <div v-else class="helper-text">统计到有视频，但清单未展开（可能被截断）。</div>
        </div>
      </div>

      <div class="modal-footer">
        <button type="button" class="ghost" :disabled="folderPickerState.loading || folderPickerState.parent === null" @click="goUp()">上一级</button>
        <button v-if="folderPickerState.virtualRoot && !stats?.error" type="button" class="ghost" :disabled="folderPickerState.loading" @click="loadFolderListing('')">刷新授权目录</button>
        <div v-else class="hint-text">先看视频数/体积是否符合预期，再确认选择。</div>
        <button type="button" :disabled="!canSelectFolder" @click="confirmFolderPicker()">选择当前文件夹</button>
      </div>
    </section>
  </div>
</template>
