import assert from "node:assert/strict";
import test from "node:test";

test("API operations send the legacy browser proof without losing payload or caller headers", async (t) => {
  globalThis.window = { innerWidth: 390, innerHeight: 844, setTimeout: () => 0 };
  t.after(() => { delete globalThis.window; });
  t.mock.method(console, "info", () => {});
  const { logger } = await import("../src/stores/logger.js");
  const { request } = await import("../src/api/client.js");
  t.mock.method(logger, "debug", () => {});
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    calls.push({ url, options });
    return new Response('{"ok":true}', { headers: { "Content-Type": "application/json" } });
  });
  for (const method of ["POST", "put", "PATCH", "DELETE"]) {
    const body = JSON.stringify({ video_id: "synthetic", operation_id: "retry-id" });
    assert.deepEqual(await request("api/action/delete", {
      method, body, headers: { "x-caller": "kept" }, timeout: 0,
    }), { ok: true });
    const sent = calls.at(-1);
    assert.equal(sent.url, "api/action/delete");
    assert.equal(sent.options.body, body);
    assert.equal(sent.options.headers["x-shizhen-request"], "1");
    assert.equal(sent.options.headers["x-caller"], "kept");
    assert.ok(sent.options.headers["x-req-id"]);
  }
  await request("api/state", { timeout: 0 });
  assert.equal(calls.at(-1).options.headers["x-shizhen-request"], undefined);
});

test("friendlyError translates backend bulk, command, media, and queue messages to Chinese", async (t) => {
  globalThis.window = { innerWidth: 390, innerHeight: 844, setTimeout: () => 0 };
  t.after(() => { delete globalThis.window; });
  t.mock.method(console, "info", () => {});
  const { friendlyError } = await import("../src/api/client.js");
  const cases = [
    ["at least one cleanup condition must be enabled", "请至少启用一项清理条件（体积或时长）"],
    ["size threshold must be greater than zero", "体积阈值必须大于 0"],
    ["duration threshold must be greater than zero", "时长阈值必须大于 0"],
    ["media probe busy", "媒体信息探测正忙，请稍后重试"],
    ["media not directly playable", "该视频格式无法直接播放"],
    ["command template is empty", "命令模板不能为空，请在设置中填写命令"],
    ["command finished without subtitle output", "命令已执行但未生成字幕文件，请检查命令模板"],
    ["command finished without translated subtitle output", "命令已执行但未生成翻译字幕文件，请检查命令模板"],
    ["failed to generate WebP preview", "生成 WebP 预览图失败"],
    ["ffmpeg produced no WebP preview", "ffmpeg 未生成有效的 WebP 预览图"],
    ["playback remux failed", "视频转封装失败，无法播放"],
    ["playback remux failed to start: No such file", "无法启动视频转封装，请检查 ffmpeg 是否可用"],
  ];
  for (const [input, expected] of cases) {
    assert.equal(friendlyError(input), expected);
  }
});
