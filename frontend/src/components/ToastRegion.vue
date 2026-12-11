<script setup>
import { toasts, dismissToast } from "../stores/toast.js";

function runAction(toast) {
  try {
    toast.action?.onClick?.();
  } catch (_) {
    /* ignore */
  }
  dismissToast(toast.id);
}
</script>

<template>
  <div class="toast-region" aria-live="assertive" aria-atomic="true">
    <div v-for="toast in toasts" :key="toast.id" class="toast" :data-kind="toast.kind">
      <div class="toast-body">{{ toast.message }}</div>
      <button
        v-if="toast.action && toast.action.label && typeof toast.action.onClick === 'function'"
        type="button"
        class="toast-action"
        @click="runAction(toast)"
      >
        {{ toast.action.label }}
      </button>
    </div>
  </div>
</template>
