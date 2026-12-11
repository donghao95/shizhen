<script setup>
import { computed, reactive } from "vue";
import { currentVideoUrl, navigate, trigger, undoLatestDelete, ui, handleError } from "../stores/app.js";
import { openPlayer } from "../stores/player.js";
import { compressEventMessage } from "../utils/events.js";
import { formatHotkeyCode } from "../utils/hotkeyDefs.js";
import { features } from "../stores/features.js";
import { settingsDraft } from "../stores/settings.js";

const value = computed(() => ui.value);

const eventsUi = reactive({ collapsed: false, expanded: new Set() });

const eventItems = computed(() => {
  const events = value.value?.recentEvents || [];
  const counts = new Map();
  return events.slice(0, 8).map((raw, index) => {
    const { short, full } = compressEventMessage(raw);
    const count = (counts.get(full) || 0) + 1;
    counts.set(full, count);
    // 用消息内容当 key：新事件到达后下标会移位，内容 key 保证展开行不串位；重复消息追加序号避免碰撞
    const key = count === 1 ? full : `${full}#${count}`;
    return { key, short, full, index };
  });
});

function toggleEvent(key) {
  if (eventsUi.expanded.has(key)) {
    eventsUi.expanded.delete(key);
  } else {
    eventsUi.expanded.add(key);
  }
}

const hotkeyHint = computed(() => {
  const hotkeys = settingsDraft.hotkeys || {};
  const label = (action, fallback) => formatHotkeyCode(hotkeys[action]) || fallback;
  return [
    `${label("prev", "←")}${label("next", "→")} 切换`,
    `${label("preview", "空格")} 播放`,
    `${label("archive", "A")} 归档`,
    `${label("delete", "X")} 删除`,
    `${label("undo", "Z")} 撤回`,
    `${label("help", "?")} 说明`,
  ].join(" · ");
});

const showWorkbench = computed(() => Boolean(value.value?.hasCurrent));

</script>

<template>
  <aside v-if="value" class="panel review-sidebar">
    <section class="sidebar-section sidebar-section--decision">
      <div class="sidebar-section-head">
        <div class="panel-label">决策</div>
        <div class="summary-badge">{{ value.videoSummary }}</div>
      </div>
      <template v-if="showWorkbench">
        <div class="desktop-actions">
          <button class="full-span action-primary" :disabled="!value.canOperateCurrent" @click="trigger('api/action/archive').catch(handleError)">
            归档当前视频
          </button>
        </div>
        <div class="decision-row desktop-actions">
          <button class="action-secondary" :disabled="value.undoBusy ?? value.busy" @click="undoLatestDelete().catch(handleError)">撤回</button>
          <button class="action-secondary" :disabled="!value.canOperateCurrent" @click="openPlayer().catch(handleError)">播放</button>
          <button class="danger" :disabled="!value.canOperateCurrent" @click="trigger('api/action/delete').catch(handleError)">删除</button>
        </div>
      </template>
      <div v-else class="desktop-actions">
        <button class="action-secondary" :disabled="value.undoBusy ?? value.busy" @click="undoLatestDelete().catch(handleError)">撤回</button>
      </div>
      <div class="helper-text">{{ value.videoHint }}</div>
    </section>

    <section v-if="showWorkbench" class="sidebar-section sidebar-section--nav">
      <div class="panel-label">导航与辅助</div>
      <div class="desktop-actions nav-grid">
        <button class="ghost" :disabled="!value.canNavigate" @click="navigate('api/nav/previous', -1).catch(handleError)">上一个</button>
        <button class="ghost" :disabled="!value.canNavigate" @click="navigate('api/nav/next', 1).catch(handleError)">下一个</button>
      </div>
      <div class="utility-actions desktop-actions">
        <button
          class="ghost"
          :disabled="!value.canOperateCurrent"
          @click="trigger(currentVideoUrl('generate-preview'), { requireSavedSettings: true }).catch(handleError)"
        >
          生成截图
        </button>
        <button v-if="!features.fnos_store" class="ghost" :disabled="!value.canOperateCurrent" @click="trigger(currentVideoUrl('generate-original-subtitle')).catch(handleError)">
          字幕
        </button>
      </div>
      <div class="hotkey-hint">{{ hotkeyHint }}</div>
    </section>

    <section class="sidebar-section">
      <div class="panel-label">信息</div>
      <div class="video-meta-line">
        <span v-for="(part, index) in value.videoMetaParts" :key="index" class="meta-chip">{{ part }}</span>
      </div>
      <div class="video-detail">
        <div v-for="(line, index) in value.videoDetail" :key="index" class="video-detail-line">{{ line }}</div>
      </div>
      <div v-if="showWorkbench" class="utility-actions mobile-actions sidebar-meta-mobile-tools">
        <button
          class="ghost"
          :disabled="!value.canOperateCurrent"
          @click="trigger(currentVideoUrl('generate-preview'), { requireSavedSettings: true }).catch(handleError)"
        >
          生成截图
        </button>
        <button
          v-if="!features.fnos_store"
          class="ghost"
          :disabled="!value.canOperateCurrent"
          @click="trigger(currentVideoUrl('generate-original-subtitle')).catch(handleError)"
        >
          字幕
        </button>
      </div>
    </section>

    <section class="sidebar-section">
      <button type="button" class="events-toggle" :aria-expanded="!eventsUi.collapsed" @click="eventsUi.collapsed = !eventsUi.collapsed">
        <span>最近事件</span>
        <span>{{ eventsUi.collapsed ? "展开" : "收起" }}</span>
      </button>
      <div v-show="!eventsUi.collapsed" class="events-body">
        <div class="latest-event">
          <div v-if="!eventItems.length" class="event-entry event-entry--empty">暂无最近事件</div>
          <div
            v-for="event in eventItems"
            :key="event.key"
            class="event-entry"
            :class="{ 'is-open': eventsUi.expanded.has(event.key) }"
            :title="event.full"
          >
            <button type="button" class="event-row" @click="toggleEvent(event.key)">
              <span class="event-row-text">{{ event.short }}</span>
            </button>
            <div v-show="eventsUi.expanded.has(event.key)" class="event-full">{{ event.full }}</div>
          </div>
        </div>
      </div>
    </section>
  </aside>
</template>