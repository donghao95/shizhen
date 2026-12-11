<script setup>
import { computed, onBeforeUnmount, ref } from "vue";
import { trigger, ui, handleError } from "../stores/app.js";
import { streamState } from "../stores/stream.js";
import { warmTelemetry } from "../stores/imageWarm.js";
import { openTrash } from "../stores/trash.js";
import { openSettingsPage } from "../stores/settings.js";
import { openFeed } from "../stores/feed.js";
import { feedAvailable } from "../stores/features.js";
import { formatAgo } from "../utils/format.js";
import SysCard from "./SysCard.vue";

// 顶栏只回答三件事：还剩多少（审阅卡）、健康吗（审阅卡第二行的小标签）、
// 现在能做什么（扫描键 + 队列键）。曾经是 5 张状态卡 + 3 个并列动作按钮：扫描/队列卡在忙时
// 与底部活动条重复、闲时是常量（「有列表」/「空闲」）；连接/预载一度改成两个无标签的点，
// 但桌面能悬停、手机不能——只有点的指示灯在手机上等于没信息，所以并进卡片第二行并带上文字。

// 相对时间（“3 分钟前”）需要自己走：SSE 静默时没有事件来触发重算
const clockTick = ref(0);
const clockTimer = window.setInterval(() => {
  clockTick.value += 1;
}, 30000);
onBeforeUnmount(() => window.clearInterval(clockTimer));

const value = computed(() => ui.value);

// 审阅进度：待审查 M / 共 N（N = 扫描快照总条数，含已处理；总数的唯一出口）
const reviewCard = computed(() => {
  const v = value.value;
  if (!v) return { tone: "idle", state: "待命", detail: "—" };
  if (!v.snapshotTotal) {
    return { tone: "idle", state: "未扫描", detail: "—" };
  }
  return {
    tone: v.allProcessed ? "ok" : "active",
    state: v.allProcessed ? "已处理完" : `待审查 ${v.pendingVideos}`,
    detail: `共 ${v.snapshotTotal} 条`,
  };
});

// 健康度：连接（实时状态流）与预载（相邻截图预取），作为审阅卡第二行的小标签。
// 每项都是「小圆点 + 文字」，常态也带文字——手机没有悬停，只靠 tooltip 的裸点等于没信息。
const healthItems = computed(() => {
  clockTick.value;
  const items = [];
  const status = streamState.status;
  if (status === "connected") {
    const ago = streamState.lastEventAt ? formatAgo(streamState.lastEventAt) : "等首包";
    items.push({ key: "link", tone: "ok", label: "在线", tip: `实时状态流正常 · ${ago}` });
  } else if (status === "reconnecting") {
    items.push({
      key: "link",
      tone: "warn",
      label: "重连中",
      tip: streamState.failures ? `实时状态流断开，失败 ${streamState.failures}` : "实时状态流断开",
    });
  } else if (status === "polling") {
    items.push({ key: "link", tone: "warn", label: "轮询", tip: "已降级为 2 秒轮询" });
  } else {
    items.push({ key: "link", tone: "active", label: "连接中", tip: "正在连接实时状态流" });
  }

  const images = warmTelemetry.preloaded;
  const warming = warmTelemetry.active > 0 || warmTelemetry.queue > 0;
  if (warming) {
    items.push({ key: "warm", tone: "active", label: "预热中", tip: images ? `已缓存图 ${images}` : "正在预取截图" });
  } else if (images > 0) {
    const ago = warmTelemetry.lastPreloadAt ? formatAgo(warmTelemetry.lastPreloadAt) : "";
    items.push({
      key: "warm",
      tone: "ok",
      label: "已预热",
      tip: ["相邻截图已预取", `图 ${images}`, ago].filter(Boolean).join(" · "),
    });
  } else {
    items.push({ key: "warm", tone: "idle", label: "待命", tip: "尚未预取相邻截图" });
  }
  return items;
});

// 两个动作键，各管各的生命周期（分开才好读语义——合成一个键时"扫描中"和"队列中"
// 要抢同一个位置，用户没法判断点了会发生什么）：
//   扫描键：没有列表 → 扫描；有列表 → 重新扫描；扫描中 → 停止扫描
//   队列键：有待审查 → 开始处理；处理中 → 停止队列
// 扫描键常驻意味着「有待审查时也能重扫」（中途往源目录加了新文件的情况）。
// 重扫不会重置进度：原地归档过的条目由源目录 .shizhen manifest 恢复为已处理。
const scanAction = computed(() => {
  const v = value.value;
  if (!v) return { label: "扫描", enabled: false, danger: false, run: () => {} };
  if (v.scanActive) {
    return {
      label: v.canStopScan ? "停止扫描" : "停止中",
      enabled: v.canStopScan,
      danger: true,
      run: () => trigger("api/scan/stop").catch(handleError),
    };
  }
  return {
    label: v.snapshotTotal ? "重新扫描" : "扫描",
    enabled: v.canScanStart,
    danger: false,
    run: () => trigger("api/scan", { requireSavedSettings: true }).catch(handleError),
  };
});

const queueAction = computed(() => {
  const v = value.value;
  if (!v) return { label: "开始处理", enabled: false, danger: false, run: () => {} };
  if (v.queueActive) {
    return {
      label: v.canStop ? "停止队列" : "停止中",
      enabled: v.canStop,
      danger: true,
      run: () => trigger("api/jobs/stop").catch(handleError),
    };
  }
  return {
    label: "开始处理",
    enabled: v.canStart,
    danger: false,
    run: () => trigger("api/jobs/start", { requireSavedSettings: true }).catch(handleError),
  };
});
</script>

<template>
  <header class="topbar panel">
    <div class="brand-block">
      <div class="brand-title">
        <div class="panel-label brand-kicker">拾帧</div>
        <h1>审阅台</h1>
      </div>
    </div>

    <div v-if="value" class="sys-status" aria-label="审阅进度与系统健康">
      <SysCard
        name="审阅"
        :state="reviewCard.state"
        :tone="reviewCard.tone"
        title="待审查条数 / 扫描快照总条数 / 实时状态流 / 预取缓存"
      >
        <template #detail>
          <span class="sys-card-count">{{ reviewCard.detail }}</span>
          <span
            v-for="item in healthItems"
            :key="item.key"
            class="health-item"
            :data-tone="item.tone"
            :title="item.tip"
          >
            <span class="health-dot" aria-hidden="true"></span>{{ item.label }}
          </span>
        </template>
      </SysCard>
    </div>

    <div class="toolbar-actions" :class="{ 'is-feed-enabled': feedAvailable }">
      <div class="toolbar-group toolbar-group--primary">
        <button
          v-if="value"
          id="scanBtn"
          class="ghost"
          :class="{ 'is-danger': scanAction.danger }"
          :disabled="!scanAction.enabled"
          @click="scanAction.run()"
        >
          {{ scanAction.label }}
        </button>
        <button
          v-if="value"
          id="queueBtn"
          :class="{ ghost: queueAction.danger, 'is-danger': queueAction.danger }"
          :disabled="!queueAction.enabled"
          @click="queueAction.run()"
        >
          {{ queueAction.label }}
        </button>
      </div>

      <div class="toolbar-group toolbar-group--tools">
        <button v-if="feedAvailable" class="ghost" :disabled="!value?.hasCurrent" @click="openFeed()">竖滑</button>
        <button id="openTrashBtn" class="ghost" @click="openTrash()">回收站</button>
        <button id="openSettingsBtn" class="ghost" @click="openSettingsPage()">设置</button>
      </div>
    </div>
  </header>
</template>
