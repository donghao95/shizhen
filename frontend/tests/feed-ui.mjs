// Run against an explicitly isolated sandbox; refuse production data and origins.
import assert from "node:assert/strict";
import { readFileSync, copyFileSync, unlinkSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

const base = resolve(process.argv[2] || "");
assert.match(base, /^\/tmp\/shizhen-feed-[\w.-]+$/);
const url = readFileSync(`${base}/address.txt`, "utf8").trim();
assert.equal(new URL(url).hostname, "127.0.0.1");
const state = await (await fetch(new URL("api/state", url))).json();
assert.equal(state.settings.source_dir, `${base}/source`);
assert.equal(state.settings.archive_dir, `${base}/archive`);
assert.equal(state.settings.trash_dir, `${base}/trash`);
assert.equal(state.pending_videos, 7, "Use a fresh sandbox with all seven generated fixtures.");
for (let i = 1; i < Number(state.current_video?.index || 1); i++) {
  await fetch(new URL("api/nav/previous", url), { method: "POST", headers: { "content-type": "application/json" }, body: "{}" });
}
const packagePath = process.env.SHIZHEN_UI_PLAYWRIGHT;
assert.ok(packagePath, "Set SHIZHEN_UI_PLAYWRIGHT to a Playwright index.mjs outside the repository.");
const { chromium } = await import(pathToFileURL(packagePath));
const browser = await chromium.launch({ headless: true });
const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
await context.addInitScript(() => localStorage.setItem("shizhen.feed.prefs.v2", JSON.stringify({ compressed: false, preload: false, muted: true })));
await context.route("**/*", route => new URL(route.request().url()).origin === new URL(url).origin ? route.continue() : route.abort());
const page = await context.newPage();
async function setViewport(size) {
  await page.evaluate(async () => { if (document.fullscreenElement) await document.exitFullscreen(); });
  await page.setViewportSize(size);
}
const errors = [];
const actions = [];
page.on("pageerror", error => errors.push(error.message));
page.on("request", request => { if (/api\/action\//.test(request.url())) actions.push(request); });
const touch = await context.newCDPSession(page);
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const label = () => page.locator(".feed-filename").textContent();
const settled = async () => { await delay(350); await page.waitForFunction(() => !document.querySelector(".feed-canvas.is-settling")); };
async function point(type, x, y) {
  await touch.send("Input.dispatchTouchEvent", { type, touchPoints: type === "touchEnd" || type === "touchCancel" ? [] : [{ x, y, id: 1 }] });
}
async function drag(x, y, dx, dy, release = true) {
  await point("touchStart", x, y);
  for (let i = 1; i <= 8; i++) { await point("touchMove", x + dx * i / 8, y + dy * i / 8); await delay(20); }
  if (release) { await point("touchEnd"); await settled(); }
}
async function waitName(name) { await page.waitForFunction(expected => document.querySelector(".feed-filename")?.textContent === expected, name); await settled(); }
function pass(name) { console.log(`PASS ${name}`); }

try {
  await page.goto(url);
  await page.getByRole("button", { name: "竖滑", exact: true }).click();
  await page.getByRole("button", { name: "知道了" }).click();
  await page.waitForFunction(() => document.querySelector(".feed-video")?.readyState >= 2);
  assert.equal(await label(), "01-synthetic.mp4");
  assert.equal(await page.locator(".feed-video").evaluate(el => getComputedStyle(el).objectFit), "contain");
  assert.equal(await page.locator(".feed-video").count(), 1);
  await page.screenshot({ path: `${base}/portrait.png` });
  pass("gateway prefix, original playback, full frame and single video");

  await drag(180, 420, 0, -190, false);
  assert.ok(await page.locator(".feed-canvas").evaluate(el => parseFloat(el.style.getPropertyValue("--feed-y"))) < -180);
  assert.equal(await label(), "01-synthetic.mp4");
  await page.screenshot({ path: `${base}/vertical-drag.png` });
  await point("touchEnd"); await waitName("02-synthetic.mp4");
  await page.waitForFunction(() => document.querySelector(".feed-video")?.readyState >= 2);
  assert.equal(await page.locator(".feed-video").evaluate(el => el.paused), false);
  await drag(180, 390, 0, 190); await waitName("01-synthetic.mp4");
  assert.equal(actions.length, 0); pass("vertical follow, adjacent poster, both directions, no ghost pause");

  await drag(190, 420, -60, 0); assert.equal(await label(), "01-synthetic.mp4");
  await drag(190, 420, -150, 0, false);
  assert.match(await page.locator(".feed-stamp").textContent(), /松手删除/);
  assert.equal(actions.length, 0);
  await point("touchMove", 185, 420); await point("touchEnd"); await settled();
  assert.equal(await label(), "01-synthetic.mp4");
  await drag(190, 420, -130, -130); assert.equal(actions.length, 0);
  await drag(10, 420, 180, 0); assert.equal(actions.length, 0);
  await drag(190, 420, -150, 0, false); await point("touchCancel"); await settled();
  assert.equal(actions.length, 0); pass("short/withdrawn/diagonal/edge/cancelled gestures never submit");

  await point("touchStart", 190, 420); await point("touchMove", 100, 420);
  await touch.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x: 100, y: 420, id: 1 }, { x: 220, y: 420, id: 2 }] });
  await touch.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x: 40, y: 420, id: 1 }, { x: 220, y: 420, id: 2 }] });
  await point("touchEnd"); await settled(); assert.equal(actions.length, 0); pass("multi-touch cancellation");

  await drag(190, 420, -150, 0, false);
  assert.ok(await page.locator(".feed-canvas").evaluate(el => parseFloat(el.style.getPropertyValue("--feed-x"))) < -140);
  assert.equal(await page.locator(".feed-stamp.is-armed").count(), 1);
  await page.screenshot({ path: `${base}/delete-drag.png` });
  await point("touchEnd"); await waitName("02-synthetic.mp4");
  await page.locator(".feed-undo button").click(); await waitName("01-synthetic.mp4");
  assert.equal(actions.length, 1); pass("delete only on release and exact-operation undo");

  await drag(140, 420, 150, 0); await waitName("02-synthetic.mp4");
  await page.locator(".feed-undo button").click(); await waitName("01-synthetic.mp4");
  assert.equal(actions.length, 2); pass("archive and return animation");

  await page.route("**/api/action/delete", async route => { await route.fetch(); await route.abort("failed"); });
  await drag(190, 420, -150, 0); await waitName("02-synthetic.mp4");
  await page.locator(".feed-undo button").click(); await waitName("01-synthetic.mp4");
  await page.unroute("**/api/action/delete");
  assert.equal(actions.length, 3); pass("lost action response reconciles and undoes the same operation");

  const slider = await page.locator(".feed-progress").boundingBox();
  await drag(slider.x + 20, slider.y + 20, 80, 0); assert.equal(actions.length, 3); pass("progress dragging does not become a decision");
  await page.getByRole("button", { name: "播放偏好", exact: true }).click();
  await page.getByLabel("省流量", { exact: true }).check();
  assert.equal(await page.locator(".feed-neighbor img, .feed-under img").count(), 0);
  await page.keyboard.press("Escape"); assert.equal(await page.locator(".feed-stage").count(), 1);
  pass("preferences, save-data and Escape closes sheet first");

  await page.locator(".feed-play-button").click();
  const before = await page.locator(".feed-video").evaluate(el => el.currentTime);
  await setViewport({ width: 844, height: 390 });
  await page.getByRole("button", { name: "横屏播放", exact: true }).click();
  assert.equal(await page.locator(".feed-stage.is-wide").count(), 1);
  await page.screenshot({ path: `${base}/landscape.png` });
  await page.getByRole("button", { name: "返回竖屏", exact: true }).click();
  assert.ok(await page.locator(".feed-video").evaluate(el => el.currentTime) >= before - .2);
  await setViewport({ width: 390, height: 844 });
  pass("landscape entry/exit retains video and progress");

  for (let i = 0; i < 6; i++) { await page.getByRole("button", { name: "下一条", exact: true }).click(); await settled(); }
  await waitName("07-synthetic.mkv");
  await page.waitForSelector(".feed-unplayable");
  assert.equal(await page.locator(".feed-progress").isDisabled(), true);
  await drag(180, 420, 0, -220); assert.equal(await label(), "07-synthetic.mkv");
  await page.getByRole("button", { name: "删除", exact: true }).click();
  await waitName("06-synthetic.mp4");
  await page.getByRole("button", { name: "撤销", exact: true }).click(); await waitName("07-synthetic.mkv");
  pass("unsupported container remains actionable; last boundary; button delete and undo");

  for (const width of [200, 320, 390, 1280]) {
    await setViewport({ width, height: 844 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  }
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.getByRole("button", { name: "上一条", exact: true }).click(); await waitName("06-synthetic.mp4");
  await page.goBack(); assert.equal(await page.locator(".feed-stage").count(), 0);
  await page.getByRole("button", { name: "竖滑", exact: true }).click(); await waitName("06-synthetic.mp4");
  assert.equal(await page.locator(".feed-video").count(), 1);
  assert.deepEqual(errors, []); pass("narrow/desktop layouts, reduced motion, history and no JS errors");

  await touch.send("HeapProfiler.collectGarbage");
  const heapBefore = await touch.send("Runtime.getHeapUsage");
  for (let i = 0; i < 100; i++) {
    await page.getByRole("button", { name: i % 2 === 0 ? "上一条" : "下一条", exact: true }).click();
    await settled();
    assert.equal(await page.locator(".feed-video").count(), 1);
  }
  await touch.send("HeapProfiler.collectGarbage");
  const heapAfter = await touch.send("Runtime.getHeapUsage");
  assert.ok(heapAfter.usedSize - heapBefore.usedSize < 10 * 1024 * 1024);
  pass(`100 switches, single video; JS heap delta ${Math.round((heapAfter.usedSize - heapBefore.usedSize) / 1024)} KiB`);

  await setViewport({ width: 390, height: 844 });
  for (let i = 0; i < 5; i++) { await page.getByRole("button", { name: "上一条", exact: true }).click(); await settled(); }
  await waitName("01-synthetic.mp4");
  copyFileSync(`${base}/source/01-synthetic.mp4`, `${base}/archive/01-synthetic.mp4`);
  await drag(140, 420, 150, 0);
  const after = await (await fetch(new URL("api/state", url))).json();
  assert.equal(after.pending_videos, 7);
  assert.equal(await page.locator(".feed-undo").count(), 0);
  assert.ok(readFileSync(`${base}/source/01-synthetic.mp4`).equals(readFileSync(`${base}/archive/01-synthetic.mp4`)));
  unlinkSync(`${base}/archive/01-synthetic.mp4`);
  pass("archive collision preserves both files and produces no success banner");
  assert.deepEqual(errors, []);
  console.log("ALL FEED UI CHECKS PASSED");
} finally { await browser.close(); }
