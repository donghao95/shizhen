<script setup>
import { computed } from "vue";
import { navigate, trigger, undoLatestDelete, ui, handleError } from "../stores/app.js";
import { openPlayer } from "../stores/player.js";

const value = computed(() => ui.value);
const hasCurrent = computed(() => Boolean(value.value?.hasCurrent));

const primaryLabel = computed(() => {
  if (hasCurrent.value) return "归档";
  if (!value.value?.hasVideos) return "扫描";
  return value.value.allProcessed ? "重新扫描" : "开始处理";
});

function onPrimary() {
  if (!value.value) return;
  if (hasCurrent.value) {
    trigger("api/action/archive").catch(handleError);
    return;
  }
  // 没有列表、或已全部处理完：主 CTA 都是重新扫描
  if (!value.value.hasVideos || value.value.allProcessed) {
    trigger("api/scan", { requireSavedSettings: true }).catch(handleError);
    return;
  }
  trigger("api/jobs/start", { requireSavedSettings: true }).catch(handleError);
}
</script>

<template>
  <nav v-if="value" class="mobile-dock mobile-actions" aria-label="移动端快捷操作">
    <div class="mobile-dock-row">
      <button class="ghost" :disabled="!value.canNavigate" @click="navigate('api/nav/previous', -1).catch(handleError)">上一个</button>
      <button class="mobile-dock-primary" :disabled="hasCurrent ? !value.canOperateCurrent : value.systemBusy" @click="onPrimary">
        <span>{{ primaryLabel }}</span>
      </button>
      <button class="ghost" :disabled="!value.canNavigate" @click="navigate('api/nav/next', 1).catch(handleError)">下一个</button>
    </div>
    <div class="mobile-dock-row">
      <button class="ghost" :disabled="value.undoBusy ?? value.busy" @click="undoLatestDelete().catch(handleError)">撤回</button>
      <button class="ghost" :disabled="!value.canOperateCurrent" @click="openPlayer().catch(handleError)">播放</button>
      <button class="danger mobile-dock-danger" :disabled="!value.canOperateCurrent" @click="trigger('api/action/delete').catch(handleError)">删除</button>
    </div>
  </nav>
</template>