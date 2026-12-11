<script setup>
defineProps({
  name: { type: String, default: "" },
  state: { type: String, default: "—" },
  detail: { type: String, default: "—" },
  tone: { type: String, default: "idle" },
  title: { type: String, default: "" },
});
</script>

<template>
  <div class="sys-card" :data-tone="tone" :title="title">
    <div class="sys-card-row">
      <span class="sys-dot" aria-hidden="true"></span>
      <span class="sys-card-name">{{ name }}</span>
      <span class="sys-card-state">{{ state }}</span>
    </div>
    <!-- 第二行默认是纯文本（如「共 987 条」）；顶栏把健康度（连接/预载）作为
         小标签塞进来，见 TopBar 的 #detail 插槽 -->
    <div class="sys-card-detail">
      <slot name="detail">{{ detail }}</slot>
    </div>
  </div>
</template>
