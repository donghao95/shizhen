// Long generated TS + isolated settings/media/cache; refuse production origins.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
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
const { chromium } = await import(pathToFileURL(process.env.SHIZHEN_UI_PLAYWRIGHT));
const browser = await chromium.launch({ headless: true });
try {
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  await context.route("**/*", route => new URL(route.request().url()).origin === new URL(url).origin ? route.continue() : route.abort());
  await context.addInitScript(() => {
    window.proxyUrls = new Map();
    const create = URL.createObjectURL.bind(URL), revoke = URL.revokeObjectURL.bind(URL);
    URL.createObjectURL = object => {
      const url = create(object);
      if (object instanceof Blob && object.type === "video/mp4") window.proxyUrls.set(url, object.size);
      return url;
    };
    URL.revokeObjectURL = url => { window.proxyUrls.delete(url); return revoke(url); };
  });
  const page = await context.newPage();
  const errors = [], requests = [], fragmentStarts = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", request => { if (/feed-manifest|feed-fragment|\/feed-preview\?/.test(request.url())) requests.push(request.url()); });
  page.on("response", response => { if (response.url().includes("feed-fragment") && response.ok()) fragmentStarts.push(Number(new URL(response.url()).searchParams.get("start"))); });
  const cdp = await context.newCDPSession(page);
  await cdp.send("Network.enable");
  await cdp.send("Network.emulateNetworkConditions", { offline: false, latency: 80, downloadThroughput: 300 * 1024, uploadThroughput: 128 * 1024, connectionType: "cellular3g" });
  await page.goto(url);
  const warmAt = Date.now();
  await page.waitForFunction(() => window.proxyUrls.size >= 3, {}, { timeout: 60000 });
  console.log(`PASS image-mode proxy warming under 300KB/s; three clips in ${Date.now() - warmAt}ms`);
  const enterAt = Date.now();
  await page.getByRole("button", { name: "竖滑", exact: true }).click();
  await page.getByRole("button", { name: "知道了" }).click();
  const frame = () => page.waitForFunction(() => document.querySelector(".feed-video")?.readyState >= 3);
  await frame();
  console.log(`PASS warm first frame ${Date.now() - enterAt}ms under 300KB/s`);
  assert.equal(await page.locator(".feed-video").evaluate(el => el.src.startsWith("blob:")), true);
  assert.ok(Number(await page.locator(".feed-progress").getAttribute("max")) > 74);
  assert.equal(await page.locator(".feed-overwrite").count(), 0);
  assert.equal(await page.evaluate(() => Boolean(document.fullscreenElement)), true);
  assert.ok(await page.locator(".feed-header").evaluate(el => el.getBoundingClientRect().top) < 1);
  await page.evaluate(() => { window.savedVideo = document.querySelector(".feed-video"); window.savedSource = window.savedVideo.src; });
  const seek = async target => {
    await page.locator(".feed-progress").evaluate((el, target) => {
      el.value = target; el.dispatchEvent(new Event("input", { bubbles: true })); el.dispatchEvent(new Event("change", { bubbles: true }));
    }, target);
    await page.waitForFunction(target => {
      const el = document.querySelector(".feed-video"); return el?.readyState >= 3 && el.currentTime >= target - .05 && el.currentTime < target + 2;
    }, target);
  };
  const beforeSeek = requests.length;
  const seekAt = Date.now(); await seek(25);
  console.log(`PASS cached seek ${Date.now() - seekAt}ms; no media request or player rebuild`);
  assert.equal(requests.length, beforeSeek);
  assert.equal(await page.evaluate(() => window.savedVideo === document.querySelector(".feed-video") && window.savedVideo.src === window.savedSource), true);
  await page.locator(".feed-play-button").click();
  const beforeBackground = requests.length;
  await page.evaluate(() => { Object.defineProperty(document, "hidden", { configurable: true, get: () => true }); document.dispatchEvent(new Event("visibilitychange")); });
  await page.waitForTimeout(250);
  await page.evaluate(() => { delete document.hidden; document.dispatchEvent(new Event("visibilitychange")); });
  await page.waitForTimeout(250);
  assert.equal(await page.evaluate(() => window.savedVideo === document.querySelector(".feed-video") && window.savedVideo.src === window.savedSource), true);
  assert.equal(requests.length, beforeBackground);
  assert.ok(await page.locator(".feed-video").evaluate(el => el.paused && el.buffered.length && Math.abs(el.currentTime - 25) < .5));
  console.log("PASS home/app return keeps source, buffer and progress; zero new media requests");

  await seek(68);
  assert.ok(requests.at(-1).includes("lightweight=true"));
  assert.ok(await page.locator(".feed-video").evaluate(el => el.paused));
  const beforeBuffered = requests.length; await seek(69);
  assert.equal(requests.length, beforeBuffered, "MSE seeks within buffered window reuse SourceBuffer");
  await seek(20); assert.equal(await page.locator(".feed-video").evaluate(el => window.proxyUrls.has(el.src)), true);
  await page.locator(".feed-play-button").click();
  await seek(54);
  await page.waitForFunction(() => document.querySelector(".feed-video")?.currentTime > 60.3, {}, { timeout: 20000 });
  assert.ok(fragmentStarts.some(start => Math.abs(start - 60) < .1));
  console.log("PASS whole-file seek beyond minute, cached MSE seek, return to proxy and preheated continuation after 60s");
  await page.screenshot({ path: `${base}/fast-feed.png` });
  await page.getByRole("button", { name: "返回图片模式", exact: true }).click();
  await page.waitForFunction(() => !document.fullscreenElement);
  assert.equal(await page.locator(".feed-video").count(), 0);
  assert.deepEqual(errors, []);
  assert.ok(await page.evaluate(() => [...window.proxyUrls.values()].reduce((a, b) => a + b, 0)) <= 60 * 1024 * 1024);
  await page.close();
  const fallback = await context.newPage();
  await fallback.addInitScript(() => {
    Element.prototype.requestFullscreen = () => Promise.reject(new Error("container denied fullscreen"));
  });
  await fallback.goto(url);
  await fallback.getByRole("button", { name: "竖滑", exact: true }).click();
  assert.equal(await fallback.evaluate(() => Boolean(document.fullscreenElement)), false);
  assert.equal(await fallback.locator(".feed-stage").evaluate(el => {
    const rect = el.getBoundingClientRect(); return rect.top === 0 && rect.left === 0 && rect.width === innerWidth && rect.height === innerHeight;
  }), true);
  await fallback.getByRole("button", { name: "返回图片模式", exact: true }).click();
  console.log("PASS fullscreen rejection retains full viewport and a working exit");
  console.log("ALL FAST FEED CHECKS PASSED", await browser.version());
} finally { await browser.close(); }
