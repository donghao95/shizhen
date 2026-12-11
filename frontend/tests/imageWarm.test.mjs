import assert from 'node:assert/strict';
import test from 'node:test';
import { setImmediate as nextTurn } from 'node:timers/promises';
globalThis.window = {setTimeout: () => 0, clearTimeout() {}, addEventListener() {}, innerWidth: 1000};
const { logger } = await import('../src/stores/logger.js');

function item(id, index, frames = 6) {
  return {video_id: id, index, preview_version: 1, duration_seconds: 10, width: 1920,
    preview_urls: Array.from({length: frames}, (_, i) => `preview/${id}/${i + 1}.webp`)};
}
const srcs = (video) => video.preview_urls.map(url => `${url}?v=${video.preview_version}`);
const snapshot = (videos, at, count = 6) => ({currentVideo: videos[at], localVideos: videos,
  localSessionReady: true, totalVideos: videos.length, screenshotCount: count});

// Drive real fetch completions in a chosen order. Unresolved calls consume slots.
function network(t) {
  const calls = [], waiting = [];
  t.mock.method(logger, 'debug', () => {});
  t.mock.method(globalThis, 'fetch', (url, options) => new Promise(resolve => {
    calls.push(url);
    waiting.push({url, options, resolve});
  }));
  async function finish(url = waiting[0]?.url, response = new Response('frame')) {
    const idx = waiting.findIndex(r => r.url === url);
    assert.notEqual(idx, -1, `waiting for ${url}`);
    waiting.splice(idx, 1)[0].resolve(response);
    await nextTurn();
  }
  async function drain() { while (waiting.length) await finish(); }
  return {calls, waiting, finish, drain};
}

const fresh = name => import(`../src/stores/imageWarm.js?case=${name}`);

test('latest pending window dispatches whole groups in display order and uses at most four slots', async t => {
  const warm = await fresh('order');
  const net = network(t);
  const videos = Array.from({length: 15}, (_, i) => item(String(i), i + 1));
  warm.warmAdjacentImages(snapshot(videos, 1));
  assert.deepEqual(net.calls, srcs(videos[1]).slice(0, 4));
  while (net.waiting.length) {
    assert.ok(net.waiting.length <= 4);
    await net.finish();
  }
  assert.deepEqual(net.calls, [...videos.slice(1, 12), videos[0]].flatMap(srcs));
  assert.equal(warm.warmTelemetry.readyAhead, 10);
  warm.warmAdjacentImages(snapshot(videos, 11));
  assert.deepEqual(net.waiting.map(r => r.url), srcs(videos[12]).slice(0, 4));
  warm.warmAdjacentImages(snapshot(videos, 0));
  await net.drain();
  assert.ok(!net.calls.includes(srcs(videos[12])[4]));
  assert.equal(new Set(net.calls).size, net.calls.length);
});

test('current-version complete blobs determine consecutive ready groups; failed frames can retry', async t => {
  const warm = await fresh('ready');
  const net = network(t);
  const videos = [item('A', 1), item('B', 2), item('C', 3)];
  const window = snapshot(videos, 0);
  warm.warmAdjacentImages(window);
  while (!net.waiting.some(r => r.url === srcs(videos[1])[0])) await net.finish();
  await net.finish(srcs(videos[1])[0], new Response('', {status:503}));
  await net.drain();
  assert.equal(warm.warmTelemetry.readyAhead, 0);
  warm.warmAdjacentImages(window);
  assert.deepEqual(net.waiting.map(r => r.url), [srcs(videos[1])[0]]);
  await net.drain();
  assert.equal(warm.warmTelemetry.readyAhead, 2);
  videos[1].is_busy = true;
  warm.warmAdjacentImages(window);
  assert.equal(warm.warmTelemetry.readyAhead, 0);
  videos[1].is_busy = false;
  const oldB = videos[1];
  videos[1] = {...oldB, preview_urls: oldB.preview_urls.slice(0, 5)};
  warm.warmAdjacentImages(window);
  assert.equal(warm.warmTelemetry.readyAhead, 0);
  videos[1] = {...oldB, preview_version: 2};
  warm.warmAdjacentImages(window);
  assert.equal(warm.warmTelemetry.readyAhead, 0);
  await net.drain();
  assert.equal(warm.warmTelemetry.readyAhead, 2);
});

test('late cold-start metadata cannot replace a newer cursor or a hydrated session', async t => {
  const warm = await fresh('fallback');
  const net = network(t);
  const videos = [item('A', 1, 1), item('B', 2, 1), item('C', 3, 1), item('D', 4, 1)];
  const cold = at => ({...snapshot(videos, at, 1), localSessionReady: false});
  warm.warmAdjacentImages(cold(0));
  const firstRequest = net.waiting.find(r => r.url.startsWith('api/'));
  warm.warmAdjacentImages(cold(3));
  const secondRequest = net.waiting.filter(r => r.url.startsWith('api/')).at(-1);
  await net.finish(firstRequest.url, Response.json({items: [item('obsolete', 2)]}));
  warm.warmAdjacentImages(snapshot(videos, 3, 1));
  await net.finish(secondRequest.url, Response.json({items: [item('obsolete', 3)]}));
  await net.drain();
  assert.deepEqual(net.calls.filter(u => !u.startsWith('api/')), [srcs(videos[0])[0], srcs(videos[3])[0], srcs(videos[2])[0]]);
});


test('fallback retries failed metadata, then gives all forward groups precedence over the previous group', async t => {
  const warm = await fresh('retryMeta');
  const net = network(t);
  t.mock.method(logger, 'error', () => {});
  const videos = [item('A', 1), item('B', 2), item('C', 3), item('D', 4)];
  const window = {...snapshot(videos, 1), localSessionReady: false};
  warm.warmAdjacentImages(window);
  const meta = net.calls.find(url => url.startsWith('api/'));
  await net.finish(meta, new Response('', {status: 503}));
  warm.warmAdjacentImages(window);
  await net.finish(meta, Response.json({items: videos}));
  await net.drain();
  assert.deepEqual(net.calls.filter(url => url !== meta), [videos[1], videos[2], videos[3], videos[0]].flatMap(srcs));
  assert.equal(warm.warmTelemetry.readyAhead, 2);
});

test('archive and rapid navigation replace the backlog through the app store', async t => {
  // Use Vite to resolve the same build-time feature switches as the app.
  const {build} = await import('vite');
  const {fileURLToPath} = await import('node:url');
  const entry = fileURLToPath(new URL('../src/stores/app.js', import.meta.url));
  const bundle = await build({configFile: false, logLevel: 'silent', build: {
    write: false, minify: false, lib: {entry, formats: ['es']},
  }});
  for (const method of ['info', 'debug']) t.mock.method(console, method, () => {});
  const app = await import('data:text/javascript;base64,' + Buffer.from(bundle[0].output[0].code).toString('base64'));
  const net = network(t);
  const videos = Array.from({length: 6}, (_, i) => item(String.fromCharCode(65 + i), i + 1));
  const server = {current_video: videos[0], total_videos: 6, pending_videos: 6, settings: {screenshot_count: 6}};
  Object.assign(app.state, {localSessionReady: true, localVideos: videos, localPosition: 0, snapshotTotal: 6});
  app.bindState(server);
  assert.deepEqual(net.calls, srcs(videos[0]).slice(0, 4));
  await app.navigate('api/nav/next', 1);
  await app.navigate('api/nav/next', 1);
  const archive = app.trigger('api/action/archive');
  assert.equal(app.state.currentVideoId, 'D');
  const oldCalls = net.calls.length;
  await net.finish(srcs(videos[0])[0]);
  assert.deepEqual(net.calls.slice(oldCalls), [srcs(item('D', 3))[0]]);
  const archiveUrl = net.waiting.find(r => r.url.includes('archive')).url;
  await net.finish(archiveUrl, Response.json({...server, pending_videos: 5, current_video: item('D', 3)}));
  await archive;
  await net.drain();
  const after = net.calls.slice(oldCalls).filter(url => url.startsWith('preview/'));
  assert.deepEqual(after, ['D','E','F','B'].flatMap(id => srcs(item(id, 0))));
});


test('same cursor changes window, concurrency and retention while reusing started fetches', async t => {
  const warm = await fresh('tune');
  const net = network(t);
  const videos = Array.from({length: 45}, (_, i) => item(String(i), i + 1, 1));
  const base = snapshot(videos, 12, 1);
  let clock = 0;
  t.mock.method(Date, 'now', () => clock);
  warm.warmAdjacentImages({...base, settings: {image_warm_ahead: 30, image_warm_behind: 10, image_warm_concurrency: 8}});
  assert.equal(net.waiting.length, 8);
  warm.warmAdjacentImages({...base, settings: {image_warm_ahead: 0, image_warm_behind: 3, image_warm_concurrency: 2}});
  assert.equal(net.waiting.length, 8);
  for (let i = 0; i < 6; i++) await net.finish();
  assert.equal(net.calls.length, 8);
  await net.drain();
  assert.deepEqual(net.calls, [...videos.slice(12, 20), ...videos.slice(9, 12).reverse()].flatMap(srcs));
  assert.equal(warm.warmTelemetry.readyAhead, 0);
  clock = 16000;
  warm.warmAdjacentImages({...base, settings: {image_warm_ahead: 0, image_warm_behind: 0}});
  warm.pruneStaleImageWarm(videos[12].video_id, 15);
  assert.equal(warm.warmStats().blobs, 1);
  warm.warmAdjacentImages({...base, settings: {image_warm_ahead: 30, image_warm_behind: 10, image_warm_concurrency: 8}});
  await net.drain();
  assert.equal(warm.warmTelemetry.readyAhead, 30);
  assert.equal(warm.warmStats().blobs, 41);
});

test('fallback window key includes both ranges and largest request fetches 41 items', async t => {
  const warm = await fresh('rangeKey');
  const net = network(t);
  const videos = Array.from({length: 50}, (_, i) => item(String(i), i + 1, 1));
  const base = {...snapshot(videos, 11, 1), localSessionReady: false};
  const params = {image_warm_ahead: 30, image_warm_behind: 10};
  warm.warmAdjacentImages({...base, settings: params});
  const wide = 'api/videos?start=1&count=41';
  assert.ok(net.calls.includes(wide));
  warm.warmAdjacentImages({...base, settings: {image_warm_ahead: 0, image_warm_behind: 2}});
  const narrow = 'api/videos?start=9&count=3';
  await net.finish(narrow, Response.json({items: videos.slice(9, 12)}));
  await net.finish(wide, Response.json({items: videos.slice(1, 42)}));
  await net.drain();
  assert.deepEqual(net.calls.filter(url => !url.startsWith('api/')), [videos[11], videos[10], videos[9]].flatMap(srcs));
});
