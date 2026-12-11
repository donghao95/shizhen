import assert from 'node:assert/strict';
import test from 'node:test';
import { reactive } from 'vue';

async function setup(t) {
  const draft = reactive({ source_dir: '/source', archive_dir: '/archive', trash_dir: '', queue_workers: 1 });
  globalThis.window = { setTimeout() {}, clearTimeout() {} };
  t.after(() => { delete globalThis.window; });
  for (const method of ['debug', 'error']) t.mock.method(console, method, () => {});
  const { useFolderPermissions } = await import('../src/composables/useFolderPermissions.js');
  return { draft, ...useFolderPermissions(draft) };
}

test('check uses the unsaved directory draft only and editing drops an obsolete reply', async t => {
  const { checkPermissions, checking, draft, result } = await setup(t);
  let resume;
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    requests.push([url, options.method, JSON.parse(options.body)]);
    return await new Promise(resolve => { resume = resolve; });
  });
  const oldRequest = checkPermissions();
  assert.equal(checking.value, true);
  draft.source_dir = ' /new ';
  assert.equal(checking.value, false);
  resume(Response.json({ ok: true, issues: [] }));
  await oldRequest;
  assert.equal(result.value, null);
  const fresh = checkPermissions();
  const issues = [{ field: 'source_dir', message: '源目录授权已撤销' }];
  resume(Response.json({ ok: false, issues }));
  await fresh;
  assert.deepEqual(result.value, { ok: false, issues });
  assert.deepEqual(requests, [
    ['api/check-folder-permissions','POST',{source_dir:'/source',archive_dir:'/archive',trash_dir:''}],
    ['api/check-folder-permissions','POST',{source_dir:'/new',archive_dir:'/archive',trash_dir:''}],
  ]);
  assert.equal(draft.source_dir, ' /new ');
});

test('unavailable service replaces old success with actionable error and can be retried', async t => {
  const { checkPermissions, result } = await setup(t);
  let unavailable = false;
  t.mock.method(globalThis, 'fetch', async () => unavailable
    ? Response.json({detail:'unavailable'}, {status:503})
    : Response.json({ok:true,issues:[]}));
  await checkPermissions();
  assert.equal(result.value.ok, true);
  unavailable = true;
  await checkPermissions();
  assert.equal(result.value.ok, false);
  assert.match(result.value.error, /重新检查/);
  unavailable = false;
  await checkPermissions();
  assert.equal(result.value.ok, true);
});
