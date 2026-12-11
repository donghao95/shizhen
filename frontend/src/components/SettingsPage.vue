<script setup>
import { computed, ref, watch } from "vue";
import {
  SETTINGS_TAB_LABELS,
  settingsDraft,
  settingsDirty,
  settingsStateText,
  settingsUi,
} from "../stores/settings.js";
import { saveSettings, tryCloseSettings } from "../stores/settingsActions.js";
import { handleError, ui } from "../stores/app.js";
import { openBulkCleanup } from "../stores/bulk.js";
import { openFolderPicker } from "../stores/folderPicker.js";
import { HOTKEY_ACTIONS, DEFAULT_HOTKEYS, formatHotkeyCode } from "../utils/hotkeyDefs.js";
import { clampScreenshotCount } from "../utils/format.js";
import { hotkeyEditor, resetHotkeysDraft, setHotkeyBinding } from "../stores/hotkeys.js";
import { clearDebugLogs, debugLogStatusText, exportDebugLogs } from "../stores/debugExport.js";
import { showToast } from "../stores/toast.js";
import SettingNumber from "./SettingNumber.vue";
import FolderAccessCheck from "./FolderAccessCheck.vue";
import { features } from "../stores/features.js";
import { logger } from "../stores/logger.js";

const tabs = computed(() => Object.entries(SETTINGS_TAB_LABELS)
  .filter(([key]) => key !== "subtitle" || !features.fnos_store)
  .map(([key, label]) => ({ key, label })));
watch(() => [features.fnos_store, settingsUi.tab], ([store, tab]) => {
  if (store && tab === "subtitle") settingsUi.tab = "dirs";
}, { immediate: true });
const debugStatus = ref("—");
const exportingLog = ref(false);
// 批量清理是低频维护动作，入口从顶栏移到这里（顶栏只留高频：审阅 + 主按钮 + 回收站/设置）
const value = computed(() => ui.value);

watch(
  () => settingsUi.tab === "about",
  (active) => {
    if (active) debugStatus.value = debugLogStatusText();
  },
  { immediate: true },
);

function onExportLog() {
  if (exportingLog.value) return;
  exportingLog.value = true;
  exportDebugLogs()
    .then((result) => {
      if (result?.path) debugStatus.value = `上次导出：${result.path}`;
    })
    .catch((error) => {
      logger.error("[log]", "export failed", error?.message || error);
      showToast(error.message || "导出失败", "error");
    })
    .finally(() => {
      exportingLog.value = false;
    });
}

function onClearLog() {
  clearDebugLogs();
  debugStatus.value = debugLogStatusText();
}

function onResetHotkeys() {
  settingsDraft.hotkeys = { ...DEFAULT_HOTKEYS };
  resetHotkeysDraft();
}

function onHotkeyCapture(action) {
  if (hotkeyEditor.listeningAction === action) {
    resetHotkeysDraft();
    return;
  }
  hotkeyEditor.listeningAction = action;
  hotkeyEditor.pendingCode = "";
}

function hotkeyLabel(action) {
  const isListening = hotkeyEditor.listeningAction === action;
  if (isListening) {
    return hotkeyEditor.pendingCode ? formatHotkeyCode(hotkeyEditor.pendingCode) : "按下按键...";
  }
  return formatHotkeyCode(settingsDraft.hotkeys?.[action]);
}

function useInPlaceArchive() {
  // 一键把归档目录填成当前草稿的源目录（原地归档 = 目录相同，无独立开关）
  settingsDraft.archive_dir = String(settingsDraft.source_dir || "").trim();
}

function onSave() {
  saveSettings().catch(handleError);
}

const pageTitle = computed(() => SETTINGS_TAB_LABELS[settingsUi.tab] || "设置");
</script>

<template>
  <div class="settings-page">
    <header class="settings-page-head panel">
      <div class="settings-page-brand">
        <div class="panel-label brand-kicker">拾帧</div>
        <div class="settings-page-titles">
          <div class="panel-label">设置</div>
          <h1>{{ pageTitle }}</h1>
        </div>
      </div>
      <div class="settings-page-actions">
        <div class="status-subtitle" :data-dirty="String(settingsDirty)">{{ settingsStateText }}</div>
        <button type="button" class="ghost" @click="tryCloseSettings().catch(handleError)">返回审阅</button>
        <button type="button" :disabled="!settingsDirty || settingsUi.pendingSave" @click="onSave">
          {{ settingsUi.pendingSave ? "保存中..." : "保存设置" }}
        </button>
      </div>
    </header>

    <div class="settings-page-body panel">
      <nav class="settings-nav" aria-label="设置分类">
        <button
          v-for="tab in tabs"
          :key="tab.key"
          type="button"
          class="settings-nav-item"
          :class="{ 'is-active': settingsUi.tab === tab.key }"
          @click="settingsUi.tab = tab.key"
        >
          {{ tab.label }}
        </button>
      </nav>

      <form id="settings-form" class="settings-form" @submit.prevent="onSave">
        <div v-show="settingsUi.tab === 'dirs'" class="settings-panel" data-settings-panel="dirs">
          <fieldset >
            <legend>目录</legend>

            <FolderAccessCheck v-if="features.fnos_store" />
            <label for="sourceDir">源目录</label>
            <div class="row">
              <input id="sourceDir" v-model="settingsDraft.source_dir" :readonly="features.fnos_store" type="text" placeholder="选择待整理目录" />
              <button type="button" class="ghost" @click="openFolderPicker('source')">选择</button>
            </div>

            <label for="archiveDir">归档目录</label>
            <div class="row">
              <input id="archiveDir" v-model="settingsDraft.archive_dir" :readonly="features.fnos_store" type="text" placeholder="选择归档目录" />
              <button type="button" class="ghost" @click="openFolderPicker('archive')">选择</button>
              <button
                type="button"
                class="ghost"
                :disabled="!settingsDraft.source_dir"
                title="把归档目录设为源目录：归档时不移动文件，只标记已整理"
                @click="useInPlaceArchive"
              >
                与源目录相同
              </button>
            </div>
            <p class="helper-text">
              归档目录与源目录相同 = <strong>原地归档</strong>：归档时视频保持原位，只标记已整理（重扫跳过）。
              完成标记保存在源目录 <code>.shizhen</code> 中，删除该目录会丢失标记。
            </p>

            <details class="settings-details">
              <summary>回收站设置</summary>
              <label for="trashDir">回收站目录</label>
              <div class="row">
                <input id="trashDir" v-model="settingsDraft.trash_dir" :readonly="features.fnos_store" placeholder="留空使用自动目录" />
                <button type="button" class="ghost" @click="openFolderPicker('trash')">选择</button>
                <button v-if="features.fnos_store && settingsDraft.trash_dir" type="button" class="ghost" @click="settingsDraft.trash_dir = ''">使用默认目录</button>
              </div>
              <p class="helper-text">自定义时请选择空的专用目录。修改后新删除的文件进入新目录，原回收站的文件保留在原处。</p>
              <SettingNumber name="trash_retention_days" />
              <p class="helper-text">缩短保留期会让已有文件提前到期，下次过期清理将永久删除到期文件。</p>
            </details>

            <label class="checkbox" for="includeSubdirs">
              <input id="includeSubdirs" v-model="settingsDraft.include_subdirs" type="checkbox" />
              包含子目录中的视频
            </label>
          </fieldset>
        </div>

        <div v-show="settingsUi.tab === 'archive'" class="settings-panel" data-settings-panel="archive">
          <fieldset >
            <legend>截图与归档</legend>

            <label for="screenshotCount">截图张数</label>
            <input
              id="screenshotCount"
              v-model.number="settingsDraft.screenshot_count"
              type="number"
              min="1"
              max="12"
              @blur="settingsDraft.screenshot_count = settingsDraft.screenshot_count === '' || settingsDraft.screenshot_count == null ? 4 : clampScreenshotCount(Number(settingsDraft.screenshot_count))"
            />
            <small class="helper-text">1–12，默认 4</small>

            <SettingNumber name="image_warm_ahead" />
            <p class="helper-text">图片模式保存后立即调整窗口。设为 0 时仍预载当前条和配置的前方条目。</p>

            <label class="checkbox" for="autoPreview">
              <input id="autoPreview" v-model="settingsDraft.auto_generate_previews" type="checkbox" />
              自动生成截图（在点击“开始处理”后生效）
            </label>

            <label class="checkbox" for="livePreview">
              <input id="livePreview" v-model="settingsDraft.live_preview" type="checkbox" />
              Live 预览（悬停/点击截图播放短片段）
            </label>

            <label class="checkbox" for="hardwareAccel">
              <input id="hardwareAccel" v-model="settingsDraft.hardware_accel" type="checkbox" />
              硬件加速（核显 VAAPI，失败自动回落 CPU）
            </label>

            <label class="checkbox" for="overwriteArchive">
              <input id="overwriteArchive" v-model="settingsDraft.overwrite_archive" type="checkbox" />
              归档时覆盖同名文件
            </label>
          </fieldset>

          <details class="settings-details">
            <summary>截图、预载与播放的高级设置</summary>
            <fieldset>
              <legend>图片预载</legend>
              <SettingNumber name="image_warm_behind" /><SettingNumber name="image_warm_concurrency" />
              <SettingNumber name="image_warm_keep_seconds" />
              <p class="helper-text">调低并发后，已开始的下载继续完成。离开窗口的截图超过保留时间后释放内存。</p>
            </fieldset>
            <fieldset>
              <legend>截图与队列</legend>
              <SettingNumber name="screenshot_max_edge" /><SettingNumber name="screenshot_webp_quality" />
              <p class="helper-text">尺寸和质量用于之后生成的截图。小图保持原尺寸，已有完整截图继续使用。</p>
              <SettingNumber name="queue_workers" />
              <p class="helper-text">启动队列或补入任务时按此数分配工作线程，正在处理的视频会完成。</p>
            </fieldset>
            <fieldset>
              <legend>Live 与播放器</legend>
              <label class="checkbox"><input v-model="settingsDraft.live_hover_enabled" type="checkbox" />悬停播放 Live（关闭后仍可点击播放）</label>
              <SettingNumber name="live_hover_delay_ms" /><SettingNumber name="live_duration_seconds" />
              <SettingNumber name="live_width" /><SettingNumber name="live_crf" />
              <label class="checkbox"><input v-model="settingsDraft.live_muted" type="checkbox" />Live 默认静音（播放时可开启声音）</label>
              <SettingNumber name="player_seek_seconds" />
              <p class="helper-text">保存后用于下一次预览或播放器方向键操作。</p>
            </fieldset>
          </details>

          <fieldset>
            <legend>批量清理</legend>
            <SettingNumber name="bulk_page_size" />
            <p class="helper-text">保存后再次打开批量清理时生效。</p>
            <p class="helper-text">
              按体积 / 时长规则筛出无用视频，批量移入<strong>应用回收站</strong>（可恢复）。
              先「生成预览」确认命中哪些，再勾选删除；扫描或队列运行中不可用。
            </p>
            <div class="row">
              <button
                type="button"
                id="openBulkCleanupBtn"
                class="ghost"
                :disabled="!value?.hasVideos || value?.scanActive || value?.queueActive"
                @click="openBulkCleanup()"
              >
                打开批量清理
              </button>
            </div>
          </fieldset>
        </div>

        <div v-if="!features.fnos_store" v-show="settingsUi.tab === 'subtitle'" class="settings-panel" data-settings-panel="subtitle">
          <fieldset >
            <legend>字幕接口</legend>

            <label class="checkbox" for="autoSubtitle">
              <input id="autoSubtitle" v-model="settingsDraft.auto_generate_subtitles" type="checkbox" />
              队列自动生成原始字幕（完成截图后进行，首次需下载模型）
            </label>

            <label class="checkbox" for="autoTranslate">
              <input id="autoTranslate" v-model="settingsDraft.auto_translate_subtitles" type="checkbox" />
              队列自动翻译中文字幕（依赖上方原始字幕）
            </label>

            <label for="subtitleMode">字幕生成模式</label>
            <select id="subtitleMode" v-model="settingsDraft.subtitle_generator.mode">
              <option value="local">Local</option>
              <option value="stub">Stub</option>
              <option value="command">Command</option>
            </select>

            <label for="localWhisperModel">本地 Whisper 模型</label>
            <select id="localWhisperModel" v-model="settingsDraft.local_whisper_model" :disabled="settingsDraft.subtitle_generator.mode !== 'local'">
              <option v-for="model in ['tiny', 'base', 'small', 'medium', 'large-v3']" :key="model" :value="model">{{ model }}</option>
            </select>
            <p class="helper-text">用于之后的本地字幕生成。默认 small，首次使用所选模型可能需要下载。</p>
            <label for="subtitleCommand">字幕生成命令</label>
            <textarea
              id="subtitleCommand"
              v-model="settingsDraft.subtitle_generator.command"
              rows="3"
              :disabled="settingsDraft.subtitle_generator.mode !== 'command'"
              placeholder="python your_script.py --input {input_video} --output {output_srt}"
            ></textarea>
            <label for="subtitleTranslationMode">字幕翻译模式</label>
            <select id="subtitleTranslationMode" v-model="settingsDraft.subtitle_translator.mode">
              <option value="local">Local</option><option value="stub">Stub</option><option value="command">Command</option>
            </select>
            <p class="helper-text">内置 Local 翻译暂未提供，自动翻译请选用 Command 模式并填写命令。</p>
            <label for="subtitleTranslationCommand">字幕翻译命令</label>
            <textarea
              id="subtitleTranslationCommand"
              v-model="settingsDraft.subtitle_translator.command"
              rows="3"
              :disabled="settingsDraft.subtitle_translator.mode !== 'command'"
              placeholder="python translator.py --input {input_srt} --output {output_srt}"
            ></textarea>
          </fieldset>
        </div>

        <div v-show="settingsUi.tab === 'hotkeys'" class="settings-panel" data-settings-panel="hotkeys">
          <fieldset >
            <legend>快捷键</legend>
            <p class="hint-text">点击键位后按下新按键即可修改。输入框聚焦或弹窗打开时不会触发全局快捷键。</p>
            <div class="hotkeys-editor">
              <div v-for="item in HOTKEY_ACTIONS" :key="item.id" class="hotkey-row">
                <div>
                  <div class="hotkey-label">{{ item.label }}</div>
                  <div class="hotkey-desc">{{ item.desc }}</div>
                </div>
                <button
                  type="button"
                  class="hotkey-capture"
                  :class="{ 'is-listening': hotkeyEditor.listeningAction === item.id }"
                  @click="onHotkeyCapture(item.id)"
                >
                  {{ hotkeyLabel(item.id) }}
                </button>
              </div>
            </div>
            <button type="button" class="ghost hotkeys-reset" @click="onResetHotkeys">恢复默认键位</button>
          </fieldset>
        </div>

        <div v-show="settingsUi.tab === 'about'" class="settings-panel" data-settings-panel="about">
          <fieldset >
            <legend>关于</legend>
            <p class="about-line"><strong>拾帧</strong>（shizhen）· Vue 3 前端</p>
            <p class="about-line about-muted">个人视频整理工具：扫描 → 截图预览 → 归档 / 删除。</p>
            <p class="about-line about-muted">删除进回收站，默认保留 30 天，可恢复。</p>
          </fieldset>
          <fieldset >
            <legend>调试日志</legend>
            <p class="about-line about-muted">
              客户端只保留今天的日志（上限约 800 条）。导出仅上传客户端日志到 NAS；服务端日志单独滚动保存，不拼进导出。
            </p>
            <p class="about-line debug-log-status">{{ debugStatus }}</p>
            <div class="row debug-log-actions">
              <button type="button" class="ghost" :disabled="exportingLog" @click="onExportLog">
                {{ exportingLog ? "导出中..." : "导出客户端日志" }}
              </button>
              <button type="button" class="ghost" @click="onClearLog">清除日志</button>
            </div>
          </fieldset>
        </div>
      </form>
    </div>

    <footer class="settings-page-foot panel">
      <div class="hint-text">修改后请点「保存设置」生效；返回未保存会提示确认。</div>
      <div class="settings-page-actions">
        <button type="button" class="ghost" @click="tryCloseSettings().catch(handleError)">返回审阅</button>
        <button type="submit" form="settings-form" :disabled="!settingsDirty || settingsUi.pendingSave">
          {{ settingsUi.pendingSave ? "保存中..." : "保存设置" }}
        </button>
      </div>
    </footer>
  </div>
</template>