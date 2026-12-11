// Complete TS files (long and short); all media/state must be generated in a sandbox.
import assert from "node:assert/strict";
import { readFileSync, existsSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
const base = resolve(process.argv[2] || "");
assert.match(base, /^\/tmp\/shizhen-feed-[\w.-]+$/);
const url = readFileSync(`${base}/address.txt`, "utf8").trim();
assert.equal(new URL(url).hostname, "127.0.0.1");
const state = await (await fetch(new URL("api/state", url))).json();
for (const name of ["source", "archive", "trash"]) assert.equal(state.settings[`${name}_dir`], `${base}/${name}`);
assert.equal(state.pending_videos, 7);
for (let i = 1; i < Number(state.current_video?.index || 1); i++) {
  await fetch(new URL("api/nav/previous", url), { method: "POST", headers: { "content-type": "application/json" }, body: "{}" });
}
assert.ok(process.env.SHIZHEN_UI_PLAYWRIGHT);
const { chromium } = await import(pathToFileURL(process.env.SHIZHEN_UI_PLAYWRIGHT));
const browser = await chromium.launch({ headless: true });
try {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  await context.addInitScript(() => localStorage.setItem("shizhen.feed.prefs.v2", JSON.stringify({ compressed: false, preload: false, muted: true })));
  await context.route("**/*", route => new URL(route.request().url()).origin === new URL(url).origin ? route.continue() : route.abort());
  await context.addInitScript(() => {
    window.feedMediaUrls = new Set();
    const create = URL.createObjectURL.bind(URL), revoke = URL.revokeObjectURL.bind(URL);
    URL.createObjectURL = object => { const url = create(object); if (object instanceof MediaSource) window.feedMediaUrls.add(url); return url; };
    URL.revokeObjectURL = url => { window.feedMediaUrls.delete(url); return revoke(url); };
  });
  const page = await context.newPage();
  const errors = [], mediaErrors = [], starts = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("response", response => {
    if (response.url().includes("feed-fragment") && response.ok()) starts.push(Number(new URL(response.url()).searchParams.get("start")));
  });
  const cdp = await context.newCDPSession(page); await cdp.send("Media.enable");
  cdp.on("Media.playerErrorsRaised", error => mediaErrors.push(error));
  await page.goto(url);
  await page.getByRole("button", { name: "竖滑", exact: true }).click();
  await page.getByRole("button", { name: "知道了" }).click();
  const frame = () => page.waitForFunction(() => document.querySelector(".feed-video")?.readyState >= 3);
  const snapshot = () => page.locator(".feed-video").evaluate(el => ({
    time: el.currentTime, duration: el.duration, paused: el.paused, muted: el.muted,
    ranges: [...Array(el.buffered.length)].map((_, i) => [el.buffered.start(i), el.buffered.end(i)]),
  }));
  const seek = async target => {
    await page.locator(".feed-progress").evaluate((el, t) => {
      el.value = t; el.dispatchEvent(new Event("input", { bubbles: true })); el.dispatchEvent(new Event("change", { bubbles: true }));
    }, target);
    await page.waitForFunction(t => {
      const el = document.querySelector(".feed-video");
      return el?.readyState >= 3 && el.currentTime >= t - .05 && el.currentTime < t + 2;
    }, target);
  };
  const navigate = async (direction, name) => {
    await page.getByRole("button", { name: direction, exact: true }).click();
    await page.waitForFunction(n => document.querySelector(".feed-filename")?.textContent === n, name);
    await page.waitForFunction(() => !document.querySelector(".feed-canvas.is-settling"));
    await frame();
  };
  await frame(); assert.ok((await snapshot()).duration > 39);
  await page.getByRole("button", { name: "开启声音", exact: true }).click();
  assert.equal((await snapshot()).muted, false);
  const firstFrame = await page.locator(".feed-video").evaluate(el => el.getVideoPlaybackQuality().totalVideoFrames);
  await page.locator(".feed-video").evaluate(el => { el.playbackRate = 4; });
  await page.waitForFunction(() => document.querySelector(".feed-video")?.currentTime > 25, {}, { timeout: 20000 });
  const continuous = await snapshot();
  assert.ok(continuous.ranges.at(-1)[1] > 25); assert.ok(continuous.ranges[0][0] > 0);
  assert.ok(await page.locator(".feed-video").evaluate(el => el.getVideoPlaybackQuality().totalVideoFrames) > firstFrame + 50);
  assert.ok(starts.some(t => t > 15));
  await page.waitForFunction(() => {
    const el = document.querySelector(".feed-video"); return el?.currentTime > .1 && el.currentTime < 6;
  }, {}, { timeout: 15000 });
  assert.ok(starts.filter(t => t === 0).length >= 2, "end loops by reopening MediaSource");
  await page.locator(".feed-video").evaluate(el => { el.playbackRate = 1; });
  console.log("PASS complete TS: frames/audio, continuous fragments, buffer eviction, whole-file loop");
  let busyOnce = false;
  await page.route(/\/feed-fragment\?/, route => {
    if (!busyOnce && Number(new URL(route.request().url()).searchParams.get("start")) === 13) {
      busyOnce = true;
      return route.fulfill({ status: 503, body: "busy" });
    }
    return route.continue();
  });
  await seek(13); assert.equal(busyOnce, true);
  await page.unroute(/\/feed-fragment\?/);
  await seek(0); await seek(37);
  await page.locator(".feed-play-button").click(); await seek(23);
  assert.equal((await snapshot()).paused, true);
  await page.waitForTimeout(300); assert.ok(Math.abs((await snapshot()).time - 23) < .1);
  await page.locator(".feed-play-button").click();
  await page.locator(".feed-progress").evaluate(el => {
    for (const target of [5, 27, 13]) {
      el.value = target; el.dispatchEvent(new Event("input", { bubbles: true })); el.dispatchEvent(new Event("change", { bubbles: true }));
    }
  });
  await page.waitForFunction(() => {
    const el = document.querySelector(".feed-video"); return el?.readyState >= 3 && !el.paused && el.currentTime >= 13 && el.currentTime < 15;
  });
  assert.equal(await page.locator(".feed-unplayable").count(), 0);
  await page.screenshot({ path: `${base}/complete-ts.png` });
  console.log("PASS whole-file seek at beginning/middle/end; paused and rapid seeks preserve intent");
  const saved = (await snapshot()).time;
  await page.evaluate(() => {
    Object.defineProperty(document, "hidden", { configurable: true, get: () => true });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  assert.equal(await page.evaluate(() => window.feedMediaUrls.size), 1);
  await page.evaluate(() => {
    delete document.hidden;
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await frame();
  assert.equal((await snapshot()).paused, true);
  assert.ok(Math.abs((await snapshot()).time - saved) < .2);
  console.log("PASS 503 retry; background retains MediaSource and position paused");
  await navigate("下一条", "02-synthetic.mp4");
  assert.ok((await page.locator(".feed-video").getAttribute("src")).includes("feed-media"));
  await navigate("下一条", "03-synthetic.ts"); assert.ok((await snapshot()).duration < 5);
  await seek(2); await navigate("上一条", "02-synthetic.mp4"); await navigate("上一条", "01-synthetic.ts");
  for (let i = 0; i < 20; i++) {
    await navigate(i % 2 ? "上一条" : "下一条", i % 2 ? "01-synthetic.ts" : "02-synthetic.mp4");
    assert.equal(await page.locator(".feed-video").count(), 1);
    assert.equal(await page.evaluate(() => window.feedMediaUrls.size), i % 2 ? 1 : 0);
  }
  await page.locator(".feed-progress").evaluate(el => {
    el.value = 27; el.dispatchEvent(new Event("input", { bubbles: true })); el.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await page.getByRole("button", { name: "返回图片模式", exact: true }).click(); await page.waitForTimeout(500);
  assert.equal(await page.locator(".feed-video").count(), 0);
  assert.equal(await page.evaluate(() => window.feedMediaUrls.size), 0);
  assert.deepEqual(errors, []); assert.deepEqual(mediaErrors, []);
  assert.equal(existsSync(`${base}/source/.shizhen/playback`), false);
  console.log("PASS short TS, 20 MP4/TS switches, exit during seek; single video; URLs reclaimed; no decode errors/cache");
  console.log("ALL TS CHECKS PASSED", await browser.version());
} finally { await browser.close(); }
