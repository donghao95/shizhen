// 状态模型：阶段中文标签（纯数据，被活动条与 store 共用）。
// 扫描状态的中文标签已随状态卡一起删除：顶栏只剩「审阅」卡，扫描的进行/中止
// 改由底部活动条表达（见 ActivityBar.vue）。
export const stageLabels = {
  pending: "等待处理",
  preview: "生成截图",
  subtitle: "生成原始字幕",
  translate: "翻译中文字幕",
  done: "当前视频完成",
  stopped: "任务已停止",
  skipped: "无需处理",
};
