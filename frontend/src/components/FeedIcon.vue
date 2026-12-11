<script setup>
defineProps({ name: { type: String, required: true } });
const paths = {
  back: "m15 18-6-6 6-6", up: "m6 15 6-6 6 6", down: "m6 9 6 6 6-6",
  archive: "M3 3h18v5H3z M5 8v13h14V8 M10 12h4",
  delete: "M3 6h18 M9 6V3h6v3 M5 6l1 15h12l1-15 M10 10v7 M14 10v7",
  undo: "M3 10V4 M3 10h6 M3 10a9 9 0 1 1 2 9",
  mute: "m11 5-6 4H2v6h3l6 4z M17 9l5 6 M22 9l-5 6",
  sound: "m11 5-6 4H2v6h3l6 4z M15 8a6 6 0 0 1 0 8 M18 5a10 10 0 0 1 0 14",
  more: "M5 11v2 M12 11v2 M19 11v2",
  play: "m7 4 14 8-14 8z", pause: "M8 5v14 M16 5v14",
  expand: "M8 3H3v5 M16 3h5v5 M21 16v5h-5 M8 21H3v-5",
  collapse: "M3 8h5V3 M16 3v5h5 M21 16h-5v5 M8 21v-5H3",
  close: "m6 6 12 12 M6 18 18 6", image: "M3 3h18v18H3z m0 14 6-6 4 4 3-3 5 5 M15 7h.01",
};
</script>
<template><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path :d="paths[name] || paths.more" /></svg></template>
