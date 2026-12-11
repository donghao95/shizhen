import test from 'node:test';
import assert from 'node:assert/strict';
import {setImmediate as turn} from 'node:timers/promises';
import {build} from 'vite';
import {fileURLToPath} from 'node:url';
import {numberSettings, numberValues, settingNumber} from '../src/utils/settingsNumbers.js';

const store = name => fileURLToPath(new URL(`../src/stores/${name}.js`, import.meta.url));
// Compile the real save, navigation, and Live paths together in memory, with the app's Vite environment.
async function appModules(t) {
  const names = ['app','settings','settingsActions','confirm','live','bulk','player','hotkeys'];
  const plugin = {name:'settings-test', resolveId(id){ if(id.endsWith('test:settings')) return '\0settings-test'; },
    load(id){ if(id === '\0settings-test') return names.map(n => `export * as ${n} from ${JSON.stringify(store(n))};`).join('\n'); }};
  const [bundle] = await build({configFile:false, logLevel:'silent', plugins:[plugin], build:{write:false, minify:false,
    lib:{entry:'test:settings', formats:['es']}, rollupOptions:{output:{entryFileNames:'settings.js'}}}});
  for(const name of ['info','debug']) t.mock.method(console, name, () => {});
  globalThis.window = {setTimeout:()=>0, clearTimeout(){}, addEventListener(){}, innerWidth:1000};
  return import('data:text/javascript;base64,'+Buffer.from(bundle.output[0].code+`\n// ${t.name}`).toString('base64'));
}
const item = (id,index) => ({video_id:id,index,duration_seconds:10,width:1920,preview_version:1,preview_urls:[`preview/${id}.webp`]});

function start(app, settings) {
  const localVideos = ['A','B','C','D'].map((id,i)=>item(id,i+1));
  Object.assign(app.state, {localSessionReady:true, localVideos, localPosition:1, snapshotTotal:4});
  const state = {current_video:localVideos[0], settings, total_videos:4, pending_videos:4};
  app.bindState(state);
  return state;
}

test('integer settings use their defaults and clamp to each defined range', () => {
  for (const [key,{initial,min,max}] of Object.entries(numberSettings)) {
    assert.equal(numberValues()[key], initial);
    assert.equal(settingNumber(key,''),initial);
    assert.equal(settingNumber(key,min-1),min);
    assert.equal(settingNumber(key,max+1),max);
    assert.equal(settingNumber(key,min+.1),min);
  }
});

test('discard leaves window unchanged; save expands it in place and preserves unrelated server settings', async t => {
  const {app,settings,settingsActions,confirm,bulk} = await appModules(t);
  const original = {image_warm_ahead:0, image_warm_behind:0, bulk_page_size:17, screenshot_count:1,
    trash_dir:'/custom/bin', subtitle_translator:{mode:'command',command:'custom {input_srt}'}, hotkeys:{archive:'KeyV'}};
  let response;
  const images=[], patches=[];
  t.mock.method(globalThis,'fetch',async (url, options) => {
    if (url === 'api/settings') {
      const patch = JSON.parse(options.body); patches.push(patch);
      return Response.json({...response, settings:{...original, trash_dir:'/from-other-device',...patch}});
    }
    assert.ok(url.startsWith('preview/')); images.push(url); return new Response('frame');
  });
  response = start(app, original);
  settings.openSettingsPage('archive');
  settings.settingsDraft.image_warm_ahead = 2;
  const cancel = settingsActions.tryCloseSettings(); confirm.resolveConfirm(true); await cancel;
  assert.equal(settings.settingsDraft.image_warm_ahead, 0);
  assert.deepEqual(images,['preview/B.webp?v=1']);
  settings.settingsDraft.image_warm_ahead=2;
  await settingsActions.saveSettings();
  await turn();
  assert.deepEqual(patches,[{image_warm_ahead:2}]);
  assert.equal(app.state.currentVideoId,'B');
  assert.equal(settings.settingsDraft.trash_dir,'/from-other-device');
  assert.deepEqual(images,['preview/B.webp?v=1','preview/C.webp?v=1','preview/D.webp?v=1']);
  settings.settingsDraft.subtitle_translator.mode='local';
  assert.deepEqual(settings.changedSettings(settings.buildSettingsPayload()),{subtitle_translator:{mode:'local'}});
  bulk.openBulkCleanup();
  assert.equal(bulk.bulkState.pageSize,17);
});

test('saved Live options distinguish variants, apply hover delay, mute, and allow click with hover disabled', async t => {
  const {app,live} = await appModules(t);
  const posts=[], gets=[], delays=[];
  let completeOld;
  t.mock.method(globalThis,'fetch',async url => {
    if (url.includes('/live-preview/')) {posts.push(url); return Response.json({ready:true});}
    if (url.includes('/live-media/')) {gets.push(url); return gets.length===1 ? await new Promise(resolve=>completeOld=resolve) : new Response('new clip');}
    return new Response('frame');
  });
  let settings = {live_hover_enabled:false, live_muted:true, live_preview:true, live_duration_seconds:2, live_width:480, live_crf:28};
  const state = start(app,settings);
  const visible = new Set();
  const classes = {add:key=>visible.add(key),remove:key=>visible.delete(key),contains:key=>visible.has(key),toggle:(key,on)=>on?visible.add(key):visible.delete(key)};
  let src='';
  const video = {readyState:2,classList:classes, load(){}, pause(){}, play:async()=>{},
    getAttribute:()=>src, setAttribute:(k,v)=>{src=v;}, removeAttribute:()=>{src='';}};
  const slot = {isConnected:true,dataset:{previewKey:'preview/shot_01.webp?v=1'},classList:classes,
    querySelector: selector => selector.startsWith('img')?{}:selector.startsWith('video')?video:{classList:classes}};
  window.setTimeout=(cb,delay)=>{delays.push(delay);return 0;};
  live.liveMouseEnter(slot); assert.equal(delays.length,0);
  live.liveClick(slot); await turn();
  assert.equal(gets.length,1);
  settings={...settings, live_duration_seconds:5, live_width:720, live_crf:24, live_hover_enabled:true, live_hover_delay_ms:710};
  app.bindState({...state,settings});
  completeOld(new Response('stale')); await turn();
  assert.equal(live.livePreviewState.objectUrls.size,0);
  live.liveMouseEnter(slot); assert.equal(delays.at(-1),710);
  live.liveClick(slot); await turn();
  assert.ok(posts[0].endsWith('?seconds=2&width=480&crf=28'));
  assert.ok(posts[1].endsWith('?seconds=5&width=720&crf=24'));
  assert.ok(gets[1].endsWith('?seconds=5&width=720&crf=24'));
  assert.equal(video.muted,true);
  assert.ok(src.startsWith('blob:'));
  await live.unlockLiveSound(); assert.equal(video.muted,false);
});


test('player seek hotkeys use saved seconds while bounding motion to the current media', async t => {
  const {app,hotkeys,player} = await appModules(t);
  t.mock.method(globalThis, 'fetch', async () => new Response('frame'));
  const settings = {player_seek_seconds:13};
  start(app,settings);
  let keydown;
  globalThis.document = {addEventListener: (name, fn) => { if (name === 'keydown') keydown = fn; }};
  globalThis.HTMLElement = class {};
  t.after(() => {delete globalThis.document; delete globalThis.HTMLElement;});
  const video = {src:'sample',duration:100,currentTime:12};
  player.registerPlayerElement(video);
  player.playerState.open=true;
  hotkeys.installHotkeys();
  const press = code => keydown({code,key:code,target:null,preventDefault(){}});
  press('ArrowRight'); assert.equal(video.currentTime,25);
  press('ArrowLeft'); assert.equal(video.currentTime,12);
  press('ArrowLeft'); assert.equal(video.currentTime,0);
  await turn();
});
