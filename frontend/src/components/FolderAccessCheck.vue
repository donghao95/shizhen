<script setup>
import { useFolderPermissions, directoryLabels } from "../composables/useFolderPermissions.js";
import { settingsDraft } from "../stores/settings.js";

const { checking, result, checkPermissions } = useFolderPermissions(settingsDraft);
</script>

<template>
  <div class="folder-access">
    <p class="helper-text">请管理员在飞牛「应用中心 → 拾帧 → 设置」中授权待分拣和归档文件夹，再返回这里选择。同一文件夹只需授权一次。</p>
    <p class="helper-text">默认应用回收站位于已选目录内。自定义回收站位于其他目录时，请一并授权。</p>
    <button type="button" class="ghost" :disabled="checking" @click="checkPermissions">
      {{ checking ? "检查中…" : "检查权限" }}
    </button>
    <div aria-live="polite" aria-atomic="true">
      <template v-if="result">
        <p v-if="result.ok" class="helper-text">当前目录权限检查通过。</p>
        <template v-else>
          <p class="helper-text">{{ result.error || "请检查以下目录的授权和账号权限，再重新检查。" }}</p>
          <ul v-if="result.issues.length" class="folder-access-issues">
            <li v-for="(issue, index) in result.issues" :key="index">{{ directoryLabels[issue.field] }}：{{ issue.message }}</li>
          </ul>
        </template>
      </template>
    </div>
  </div>
</template>

<style scoped>
.folder-access { display: grid; gap: 0.4rem; }
.folder-access button { justify-self: start; }
.folder-access-issues { margin: 0; padding-inline-start: 1.4em; color: var(--danger); overflow-wrap: anywhere; }
</style>
