import assert from "node:assert/strict";
import test from "node:test";
import { setImmediate as turn } from "node:timers/promises";
import { build } from "vite";
import { fileURLToPath } from "node:url";

const store = (name) => fileURLToPath(new URL(`../src/stores/${name}.js`, import.meta.url));

async function loadModules(t) {
  const names = ["app", "hotkeys", "player", "toast", "stream", "imageWarm", "settings", "features", "folderPicker"];
  const plugin = {
    name: "core-stores-test",
    resolveId(id) {
      if (id.endsWith("test:core-stores")) return "\0core-stores-test";
    },
    load(id) {
      if (id === "\0core-stores-test") {
        return names.map((n) => `export * as ${n} from ${JSON.stringify(store(n))};`).join("\n");
      }
    },
  };
  const [bundle] = await build({
    configFile: false,
    logLevel: "silent",
    plugins: [plugin],
    build: {
      write: false,
      minify: false,
      lib: { entry: "test:core-stores", formats: ["es"] },
      rollupOptions: { output: { entryFileNames: "coreStores.js" } },
    },
  });
  for (const method of ["info", "debug", "warn", "error"]) {
    t.mock.method(console, method, () => {});
  }
  globalThis.window = {
    setTimeout: () => 0,
    clearTimeout() {},
    setInterval: () => 0,
    clearInterval() {},
    addEventListener() {},
    requestAnimationFrame: (fn) => fn(),
    innerWidth: 1000,
  };
  t.after(() => {
    delete globalThis.window;
  });
  return import(
    "data:text/javascript;base64," +
      Buffer.from(bundle.output[0].code + `\n// ${t.name}`).toString("base64")
  );
}

test("store picker starts at current grants and cannot select revoked, loading or virtual paths", async t => {
  const { features, folderPicker, settings } = await loadModules(t);
  const { openFolderPicker, loadFolderListing, confirmFolderPicker, folderPickerState } = folderPicker;
  settings.settingsDraft.source_dir = "/revoked";
  const listings = [];
  let finishLoad;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.equal(url, "api/pick-folder");
    const { initial } = JSON.parse(options.body);
    listings.push(initial);
    if (initial === "/revoked") return Response.json({ detail: "目录授权已撤销" }, { status: 403 });
    if (initial === "/available") await new Promise(resolve => finishLoad = resolve);
    return Response.json({path: initial, parent: initial ? "" : null, entries: []});
  });
  features.syncFeatures({fnos_store: true});
  await openFolderPicker("source");
  assert.equal(listings[0], "");
  assert.equal(folderPickerState.virtualRoot, true);
  confirmFolderPicker();
  assert.equal(folderPickerState.open, true);
  await loadFolderListing("/revoked");
  assert.match(folderPickerState.stats.error, /撤销/);
  assert.equal(folderPicker.canSelectFolder.value, false);
  const stale = loadFolderListing("/available");
  assert.equal(folderPicker.canSelectFolder.value, false);
  await openFolderPicker("archive");
  finishLoad(); await stale;
  assert.equal(folderPickerState.virtualRoot, true);
  const permitted = loadFolderListing("/available");
  finishLoad(); await permitted;
  assert.equal(folderPickerState.parent, "");
  confirmFolderPicker();
  assert.equal(settings.settingsDraft.archive_dir, "/available");
  assert.equal(settings.settingsDraft.source_dir, "/revoked");
  features.syncFeatures({});
  await openFolderPicker("source");
  assert.equal(listings.at(-1), "/revoked");
});

const sampleVideo = (id, index, busy = false) => ({
  video_id: id,
  name: `${id}.mp4`,
  index,
  total: 2,
  is_busy: busy,
  duration_seconds: 60,
  width: 1920,
  preview_version: 1,
  preview_urls: [`preview/${id}.webp`],
});

test("help hotkey shows toast, archive/delete pass hotkey source, and player hotkeys work when busy or rebound", async (t) => {
  const { app, hotkeys, player, toast } = await loadModules(t);
  const requests = [];
  t.mock.method(globalThis, "fetch", async (url, options = {}) => {
    if (url.startsWith("api/")) {
      requests.push({ url, body: options.body ? JSON.parse(options.body) : null });
      return Response.json({
        current_video: sampleVideo("B", 1),
        total_videos: 2,
        pending_videos: 1,
        settings: { player_seek_seconds: 10, hotkeys: { next: "KeyD", prev: "KeyS", preview: "KeyP" } },
      });
    }
    return new Response("frame");
  });

  const videos = [sampleVideo("A", 1), sampleVideo("B", 2)];
  Object.assign(app.state, { localSessionReady: true, localVideos: videos, localPosition: 0, snapshotTotal: 2 });
  app.bindState({
    current_video: videos[0],
    total_videos: 2,
    pending_videos: 2,
    settings: { player_seek_seconds: 10, hotkeys: { next: "KeyD", prev: "KeyS", preview: "KeyP" } },
  });

  let keydown;
  globalThis.document = {
    addEventListener(name, fn) {
      if (name === "keydown") keydown = fn;
    },
  };
  globalThis.HTMLElement = class {};
  t.after(() => {
    delete globalThis.document;
    delete globalThis.HTMLElement;
  });

  hotkeys.installHotkeys();
  const press = (code, key = code) => {
    let prevented = false;
    keydown({
      code,
      key,
      target: null,
      repeat: false,
      isComposing: false,
      ctrlKey: false,
      metaKey: false,
      altKey: false,
      preventDefault() {
        prevented = true;
      },
    });
    return prevented;
  };

  // Pressing '?' (Slash) triggers help toast
  press("Slash", "?");
  await turn();
  assert.ok(toast.toasts.length > 0);
  assert.ok(toast.toasts.at(-1).message.includes("快捷键说明"));

  // Pressing 'KeyA' (archive) sends source: "hotkey"
  press("KeyA", "a");
  await turn();
  const archiveReq = requests.find((r) => r.url === "api/action/archive");
  assert.ok(archiveReq);
  assert.equal(archiveReq.body.source, "hotkey");

  // Inside player: even with busy=true and rebound preview/next/prev, Space/ArrowLeft/ArrowRight work and archive/delete/undo stay blocked
  app.state.localVideos[0].is_busy = true;
  app.bindState({ ...app.state.data, current_video: app.state.localVideos[0] });
  assert.equal(app.ui.value.busy, true);

  let playCalls = 0;
  let pauseCalls = 0;
  const videoEl = {
    src: "api/item/B/playback",
    duration: 100,
    currentTime: 20,
    paused: true,
    async play() {
      playCalls += 1;
      this.paused = false;
    },
    pause() {
      pauseCalls += 1;
      this.paused = true;
    },
  };
  player.registerPlayerElement(videoEl);
  player.playerState.open = true;

  assert.equal(press("Space", " "), true);
  assert.equal(playCalls, 1);
  assert.equal(press("ArrowRight", "ArrowRight"), true);
  assert.equal(videoEl.currentTime, 30);
  assert.equal(press("ArrowLeft", "ArrowLeft"), true);
  assert.equal(videoEl.currentTime, 20);
  assert.equal(press("KeyP", "p"), true);
  assert.equal(pauseCalls, 1);

  const reqCountBeforeBlocked = requests.length;
  press("KeyX", "x");
  press("KeyZ", "z");
  await turn();
  assert.equal(requests.length, reqCountBeforeBlocked);
});

test("undoLatestDelete enforces serial concurrency guard and fetchInitialState tracks bootLoading/bootError", async (t) => {
  const { app } = await loadModules(t);
  let resolveUndo;
  let undoCalls = 0;
  let failState = true;

  t.mock.method(globalThis, "fetch", async (url) => {
    if (url === "api/state") {
      if (failState) {
        throw new Error("network down");
      }
      return Response.json({
        current_video: sampleVideo("A", 1),
        total_videos: 1,
        pending_videos: 1,
        settings: {},
      });
    }
    if (url === "api/videos/all") {
      return Response.json([sampleVideo("A", 1)]);
    }
    if (url === "api/trash/undo-latest") {
      undoCalls += 1;
      return await new Promise((resolve) => {
        resolveUndo = () =>
          resolve(
            Response.json({
              restored: true,
              action: "delete",
              name: "A.mp4",
              restored_video: sampleVideo("A", 1),
              state: { current_video: sampleVideo("A", 1), total_videos: 1, pending_videos: 1, settings: {} },
            }),
          );
      });
    }
    return new Response("frame");
  });

  // Boot failure populates bootError and resets bootLoading
  await assert.rejects(() => app.fetchInitialState());
  assert.equal(app.state.bootLoading, false);
  assert.ok(app.state.bootError.length > 0);

  // Retry succeeds and clears bootError
  failState = false;
  await app.fetchInitialState();
  assert.equal(app.state.bootLoading, false);
  assert.equal(app.state.bootError, "");
  assert.equal(app.ui.value.undoBusy, false);

  // Concurrent undoLatestDelete calls only dispatch one HTTP request
  const p1 = app.undoLatestDelete();
  assert.equal(app.state.undoInFlight, true);
  assert.equal(app.ui.value.undoBusy, true);
  const p2 = app.undoLatestDelete();
  assert.equal(undoCalls, 1);
  resolveUndo();
  await Promise.all([p1, p2]);
  assert.equal(app.state.undoInFlight, false);
  assert.equal(app.ui.value.undoBusy, false);
  assert.equal(undoCalls, 1);
});

test("imageWarm aborts in-flight fetch on eviction and stream skips hidden/healthy SSE polls", async (t) => {
  const { app, imageWarm, stream } = await loadModules(t);
  let abortedSignal = null;
  let statePollCount = 0;

  t.mock.method(globalThis, "fetch", (url, options = {}) => {
    if (url.startsWith("preview/")) {
      abortedSignal = options.signal || null;
      return new Promise((_, reject) => {
        options.signal?.addEventListener("abort", () => {
          reject(Object.assign(new Error("aborted"), { name: "AbortError" }));
        });
      });
    }
    if (url === "api/state") {
      statePollCount += 1;
      return Response.json({
        current_video: null,
        total_videos: 0,
        scan: { state: "running" },
        queue: { state: "idle" },
        settings: {},
      });
    }
    return new Response("frame");
  });

  let clock = 1000;
  t.mock.method(Date, "now", () => clock);

  const videos = [sampleVideo("V1", 1), sampleVideo("V2", 2)];
  imageWarm.warmAdjacentImages({
    currentVideo: videos[0],
    localVideos: videos,
    localSessionReady: true,
    totalVideos: 2,
    screenshotCount: 1,
    settings: { image_warm_ahead: 0, image_warm_behind: 0, image_warm_keep_seconds: 5 },
  });
  assert.ok(abortedSignal);
  assert.equal(abortedSignal.aborted, false);

  clock = 20000;
  imageWarm.pruneStaleImageWarm("V2", 15);
  assert.equal(abortedSignal.aborted, true);
  await turn();

  // Stream visibility + healthy SSE activity poll skipping
  const intervals = [];
  const listeners = {};
  globalThis.window.setInterval = (fn) => {
    intervals.push(fn);
    return intervals.length;
  };
  globalThis.document = {
    hidden: false,
    addEventListener(name, fn) {
      listeners[name] = fn;
    },
  };
  let latestEventSource = null;
  globalThis.EventSource = class {
    constructor() {
      latestEventSource = this;
    }
    addEventListener() {}
    close() {}
  };
  t.after(() => {
    delete globalThis.document;
    delete globalThis.EventSource;
  });

  app.bindState({
    current_video: null,
    total_videos: 0,
    scan: { state: "running" },
    queue: { state: "idle" },
    settings: {},
  });
  stream.initStream();
  latestEventSource.onopen();
  stream.streamState.lastEventAt = clock;
  assert.equal(intervals.length, 1);

  // Healthy SSE (< 5000ms since last event): skips redundant activity poll
  await intervals[0]();
  assert.equal(statePollCount, 0);

  // Document hidden: skips activity poll even if lastEventAt is stale
  clock = 30000;
  globalThis.document.hidden = true;
  await intervals[0]();
  assert.equal(statePollCount, 0);

  // Document visible again with stale SSE event: triggers immediate refresh
  globalThis.document.hidden = false;
  listeners.visibilitychange();
  await turn();
  assert.equal(statePollCount, 1);
});
