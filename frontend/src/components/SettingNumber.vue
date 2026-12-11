<script setup>
import { computed } from 'vue';
import { settingsDraft } from '../stores/settings.js';
import { numberSettings, settingNumber } from '../utils/settingsNumbers.js';
const props = defineProps({ name: { type: String, required: true } });
const field = computed(() => numberSettings[props.name]);
</script>

<template>
  <label :for="name">{{ field.label }}</label>
  <input :id="name" v-model.number="settingsDraft[name]" type="number" step="1" :min="field.min" :max="field.max"
    :aria-describedby="`${name}-range`" @blur="settingsDraft[name] = settingNumber(name, settingsDraft[name])" />
  <small :id="`${name}-range`" class="helper-text">{{ field.min }}–{{ field.max }}，默认 {{ field.initial }}</small>
</template>
