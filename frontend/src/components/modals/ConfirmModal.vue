<script setup>
import { ref } from "vue";
import { confirmState, resolveConfirm } from "../../stores/confirm.js";
import { useModalFocus } from "../../composables/useModalFocus.js";

const cardRef = ref(null);
useModalFocus(() => confirmState.open, cardRef);
</script>

<template>
  <div class="modal-shell confirm-shell" :class="{ 'is-hidden': !confirmState.open }" :aria-hidden="!confirmState.open">
    <div class="modal-backdrop" @click="resolveConfirm(false)"></div>
    <section ref="cardRef" tabindex="-1" class="modal-card confirm-card" role="alertdialog" aria-modal="true" aria-labelledby="confirmMessage">
      <div class="panel-label">确认操作</div>
      <div id="confirmMessage" class="confirm-message">{{ confirmState.message }}</div>
      <div v-if="confirmState.detail" class="helper-text confirm-detail">{{ confirmState.detail }}</div>
      <div class="confirm-actions">
        <button type="button" class="ghost" @click="resolveConfirm(false)">取消</button>
        <button type="button" :class="{ danger: confirmState.danger }" @click="resolveConfirm(true)">确定</button>
      </div>
    </section>
  </div>
</template>
