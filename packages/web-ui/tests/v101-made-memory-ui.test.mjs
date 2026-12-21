import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, i18n, moduleUrl, routeApiUrl } from './load.mjs';

const read = name => readFile(new URL('../src/' + name, import.meta.url), 'utf8');
const data = src => 'data:text/javascript;base64,' + Buffer.from(src).toString('base64');
const opsUrl = await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl });
const setupUrl = await moduleUrl('views/setupApi.ts', { '../api': apiUrl });
const ops = await import(opsUrl);
const setup = await import(setupUrl);
const scopes = ['commander', 'room', 'modals'];
for (const scope of scopes) await i18n.withScope(scope, Promise.resolve());
await i18n.setLocale('en');
const { t } = i18n;

// Flush effects after refs attach, and keep each component's slots and cleanup independent.
const hooks = data(`
  let slots, cursor, effects;
  export function fixture(render) {
    const state = [];
    function view() {
      slots = state; cursor = 0; effects = [];
      const tree = render();
      if (tree?.type === 'dialog') tree.ref.current ??= { showModal() {}, close() {} };
      for (const effect of effects) effect();
      return tree;
    }
    view.dispose = () => { for (const slot of state.splice(0)) slot?.cleanup?.(); };
    return view;
  }
  export function useState(initial) {
    const i = cursor++, state = slots;
    if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial;
    return [state[i], next => { state[i] = typeof next === 'function' ? next(state[i]) : next; }];
  }
  export const useRef = current => useState({ current })[0], useId = () => 'pair';
  export function useEffect(fn, deps) {
    const i = cursor++, old = slots[i];
    if (old && deps.every((d, j) => d === old.deps[j])) return;
    const slot = slots[i] = { deps };
    effects.push(() => { old?.cleanup?.(); slot.cleanup = fn(); });
  }
  export const useLayoutEffect = useEffect;
`);
const stateUrl = data(`
  export const state = {}, getState = () => state, useStore = fn => fn(state);
  export function beginWrite() { state.writes++; return () => state.ends++; }
  export const refreshMeshAfterWrite = async () => state.refreshes++, subscribePeerPaired = () => {};
`);
const { fixture } = await import(hooks);
const { state } = await import(stateUrl);
test.beforeEach(() => Object.assign(state, {
  epoch: 1, mesh: { local_setup: true, can_check_update: true }, demo: false, switching: false, nodes: [],
  writes: 0, ends: 0, refreshes: 0,
}));
const deps = {
  'preact/hooks': hooks, '../kit': hooks, 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
  '../state': stateUrl, '../api': apiUrl, '../commanderOpsApi': opsUrl, './setupApi': setupUrl,
  '../ui': data('export const Modal = "modal", Notice = "notice", NodeIcon = "icon";'),
  '../RefreshButton': data('export const RefreshButton = "button";'),
  '../openIcons': data('export const RefreshCw = "icon";'),
  '../routeApi': data('export const discoverMesh = async () => ({ peers: [] }), pairPeer = null, unpairPeer = null;'),
  '../roomApi': await moduleUrl('roomApi.ts', { './api': apiUrl }),
};
const { default: Drawer } = await import(await moduleUrl('views/MadeArtifactsDrawer.tsx', deps));
const { default: Automations, RuleEditor } = await import(await moduleUrl('views/AutomationsView.tsx', deps,
  src => src.replace("import './room.css';", '') + '\nexport { RuleEditor };'));
const { default: PairModal, LanSecurityPanel, HostNodePanel, networkLabel } = await import(await moduleUrl('views/PairModal.tsx', deps,
  src => src.replace("import './pair.css';", '') + '\nexport { LanSecurityPanel, HostNodePanel, networkLabel };'));

const nodes = v => Array.isArray(v) ? v.flatMap(nodes) : v?.props ? [v, ...nodes(v.props.children)] : [];
const props = (tree, type) => nodes(tree).filter(n => n.type === type).map(n => n.props);
const text = v => Array.isArray(v) ? v.map(text).join('') : v?.props ? text(v.props.children) : typeof v === 'string' ? v : '';
const button = (tree, key) => props(tree, 'button').find(p => text(p.children) === t(key));
const toggle = tree => props(tree, 'input').find(p => p.role === 'switch');
const input = (field, value) => (field.onInput ?? field.oninput)({ currentTarget: { value } });
const change = (field, value) => field.onChange({ currentTarget: { value, checked: value } });
const submit = tree => props(tree, 'form')[0].onSubmit({ preventDefault() {} });
const failure = (error, status = 403) => Response.json({ error }, { status });

function mount(ctx, fn) {
  const view = fixture(fn);
  // Register before mockApi: after hooks run FIFO, so disposal still sees the test environment.
  ctx.after(view.dispose);
  return view;
}

function mockApi(ctx, respond) {
  const requests = [];
  globalThis.location = { origin: 'https://unit.test' };
  ctx.after(() => { delete globalThis.location; });
  ctx.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(init.credentials, 'same-origin');
    assert.equal(init.redirect, 'error');
    requests.push({ url, ...init, method: init.method ?? 'GET', body: init.body && JSON.parse(init.body) });
    const result = await respond(url, init);
    return result instanceof Response ? result : Response.json(result);
  });
  return requests;
}

const target = { node: 'desk & A', adapter: 'cli/#' }, thread = 'session/a';
const listPath = '/api/tasks?node_id=desk+%26+A&adapter_id=cli%2F%23';
const task = { id: 't1', node_id: target.node, adapter_id: target.adapter, workspace_id: 'w',
  thread_id: thread, state: 'DONE', created_at: 11 };
const file = { artifact_id: 'art-' + 'abcdef01'.repeat(4), task_id: task.id, scope: 'made',
  node_id: target.node, adapter_id: target.adapter, rel_path: 'made/<b>sample</b>.html',
  size_bytes: 4096, sha256: '1234567890abcdef'.repeat(4), created_at: 12 };
const drawer = () => Drawer({ target, thread, close() {} });

test('made uses only node and adapter filters, validates IDs before I/O and keeps valid rows intact', async ctx => {
  const invalid = ['', '../x', file.artifact_id + '\n', file.artifact_id.toUpperCase(), file.artifact_id.slice(1),
    file.artifact_id + 'f', file.artifact_id.slice(0, -1) + 'z', [file.artifact_id]];
  const item = { ...file, task_id: 'task #1' };
  const calls = mockApi(ctx, url => url === listPath ? { tasks: [task] } : {
    items: [file, ...invalid.map(artifact_id => ({ ...item, artifact_id })), item],
  });
  const { signal } = new AbortController();
  assert.deepEqual(await ops.listThreadTasks(target, signal), { tasks: [task] });
  assert.deepEqual(await ops.readTaskMade(item.task_id, signal), { items: [item] });
  for (const id of ['', '   ', '.', '..', 'x/y', 'x\\y', 't\0', null]) {
    assert.throws(() => ops.readTaskMade(id));
    await assert.rejects(ops.downloadTaskMade(id, file.artifact_id, 'ok'));
  }
  for (const id of invalid) await assert.rejects(ops.downloadTaskMade(task.id, id, 'ok'));
  assert.deepEqual(calls.map(r => r.url), [listPath, '/api/tasks/task%20%231/made']);
  assert.ok(calls.every(r => r.method === 'GET' && r.signal === signal));
});

test('made normalizes safe integers only, skips malformed rows and preserves opaque string IDs', async ctx => {
  const invalid = [0, -1, 1.5, NaN, Infinity, -Infinity, Number.MAX_SAFE_INTEGER + 1];
  const ids = [1, ...invalid, '', ' ', '.', '..', 'a/b', 'x\\y', 't\0', null, true, '001', 'task #1', Number.MAX_SAFE_INTEGER];
  const item = { ...file, task_id: '1' };
  const calls = mockApi(ctx, url => url === listPath ? { tasks: ids.map(id => ({ ...task, id })) }
    : { items: [{ ...item, task_id: '001' }, { ...item, task_id: 1 }, item] });
  assert.deepEqual((await ops.listThreadTasks(target)).tasks,
    ['1', '001', 'task #1', String(Number.MAX_SAFE_INTEGER)].map(id => ({ ...task, id })));
  assert.deepEqual(await ops.readTaskMade(1), { items: [item] });
  for (const id of invalid) {
    assert.throws(() => ops.readTaskMade(id));
    await assert.rejects(ops.downloadTaskMade(id, file.artifact_id, 'ok'));
  }
  assert.deepEqual(calls.map(r => r.url), [listPath, '/api/tasks/1/made']);
});

function mockDownloads(ctx) {
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  const blobs = [], clicks = [], revoked = [];
  ctx.mock.method(URL, 'createObjectURL', blob => 'blob:test-' + blobs.push(blob));
  ctx.mock.method(URL, 'revokeObjectURL', url => revoked.push(url));
  globalThis.document = { createElement(tag) {
    assert.equal(tag, 'a');
    return { click() {
      clicks.push([this.href, this.download]);
      if (this.download === 'fail') throw Error('click failed');
    } };
  } };
  ctx.after(() => { delete globalThis.document; });
  return { blobs, clicks, revoked };
}

test('made downloads opaque bytes using a safe basename, revoking each URL even if the click fails', async ctx => {
  const html = '<html>sample</html>';
  const calls = mockApi(ctx, () => new Response(html, { headers: { 'Content-Type': 'text/html' } }));
  const { blobs, clicks, revoked } = mockDownloads(ctx);
  const download = path => ops.downloadTaskMade('task #1', file.artifact_id, path);
  await download('../made\\Résumé (1) \u6587.html');
  await download('dir/a:\u202eb?\n.pdf');
  await download('..\\..');
  await download('dir/NUL.txt');
  await assert.rejects(download('fail'), /click failed/);
  assert.deepEqual(clicks, [['blob:test-1', 'Résumé (1) \u6587.html'], ['blob:test-2', 'a__b__.pdf'],
    ['blob:test-3', 'artifact'], ['blob:test-4', '_NUL.txt'], ['blob:test-5', 'fail']]);
  assert.ok(calls.every(r => r.method === 'GET' && r.url === '/api/tasks/task%20%231/made/' + file.artifact_id + '/download'));
  assert.ok(blobs.every(blob => blob instanceof Blob && blob.type === 'application/octet-stream'));
  assert.equal(await blobs[0].text(), html);
  ctx.mock.timers.tick(1000);
  assert.deepEqual(revoked, clicks.map(([url]) => url));
});

test('drawer matches integer task IDs to string artifact IDs through selection, refresh and download', async ctx => {
  const view = mount(ctx, drawer);
  const tasks = [1, 2].map(id => ({ ...task, id, created_at: id }));
  const first = { ...file, task_id: '1', rel_path: 'made/first.txt' };
  const second = { ...file, task_id: '2', rel_path: 'made/second.txt', artifact_id: 'art-' + '2'.repeat(32) };
  const calls = mockApi(ctx, url => {
    if (url === listPath) return { tasks };
    if (url.endsWith('/download')) return new Response('ok');
    return { items: [first, second] };
  });
  const { clicks, revoked } = mockDownloads(ctx);
  const select = () => props(view(), 'select')[0];
  const paths = () => props(view(), 'strong').map(p => p.children);
  view();
  await setImmediate();
  assert.deepEqual(props(view(), 'option').map(p => p.value), ['2', '1']);
  assert.equal(select().value, '2');
  assert.deepEqual(paths(), [second.rel_path]);
  change(select(), '1');
  await setImmediate();
  assert.deepEqual(paths(), [first.rel_path]);
  button(view(), 'madeRefresh').onClick();
  await setImmediate();
  assert.equal(select().value, '1');
  assert.deepEqual(paths(), [first.rel_path]);
  button(view(), 'download').onClick();
  await setImmediate();
  await ops.downloadTaskMade(2, second.artifact_id, second.rel_path);
  assert.deepEqual(calls.map(r => r.url), [listPath, '/api/tasks/2/made', '/api/tasks/1/made', listPath, '/api/tasks/1/made',
    '/api/tasks/1/made/' + first.artifact_id + '/download', '/api/tasks/2/made/' + second.artifact_id + '/download']);
  assert.deepEqual(clicks, [['blob:test-1', 'first.txt'], ['blob:test-2', 'second.txt']]);
  ctx.mock.timers.tick(1000);
  assert.deepEqual(revoked, ['blob:test-1', 'blob:test-2']);
});

test('drawer scopes tasks, sorts newest first, switches files and explains a changed artifact on download', async ctx => {
  const view = mount(ctx, drawer);
  const old = { ...task, id: 'old', created_at: 2 };
  const tasks = [old, ...[{ node_id: 'other' }, { adapter_id: 'other' }, { thread_id: thread + '1' }]
    .map(extra => ({ ...task, ...extra, id: 'foreign', created_at: 20 })), task];
  const calls = mockApi(ctx, url => {
    if (url === listPath) return { tasks };
    if (url.endsWith('/download')) return failure('artifact_changed', 409);
    if (url === '/api/tasks/old/made') return { items: [] };
    return { items: [file, { ...file, node_id: 'other' }, { ...file, adapter_id: 'other' }] };
  });
  view();
  await setImmediate();
  const tree = view();
  assert.deepEqual(props(tree, 'option').map(p => p.value), ['t1', 'old']);
  assert.equal(props(tree, 'select')[0].value, 't1');
  assert.deepEqual(props(tree, 'strong').map(p => p.children), [file.rel_path]);
  assert.equal(props(tree, 'a').length, 0);
  assert.match(text(tree), /4,096 bytes.*SHA-256 1234567890ab…/);
  button(tree, 'download').onClick();
  await setImmediate();
  assert.equal(props(view(), 'notice')[0].children, t('madeChanged'));
  change(props(view(), 'select')[0], 'old');
  await setImmediate();
  assert.ok(text(view()).includes(t('madeEmpty')));
  assert.equal(props(view(), 'notice').length, 0);
  button(view(), 'madeRefresh').onClick();
  await setImmediate();
  assert.deepEqual(calls.map(r => r.url), [listPath, '/api/tasks/t1/made', '/api/tasks/t1/made/' +
    file.artifact_id + '/download', '/api/tasks/old/made', listPath, '/api/tasks/old/made']);
  change(props(view(), 'select')[0], 't1');
  await setImmediate();
  tasks.push({ ...task, id: 'new', created_at: 15 });
  button(view(), 'madeRefresh').onClick();
  await setImmediate();
  assert.equal(props(view(), 'select')[0].value, 'new');
  assert.equal(calls.at(-1).url, '/api/tasks/new/made');
});

test('drawer refresh handles no matching task, isolation, local-only and missing data', async ctx => {
  const view = mount(ctx, drawer);
  let error;
  const calls = mockApi(ctx, url => url === listPath ? { tasks: error ? [task] : [{ ...task, thread_id: 'else' }] }
    : failure(error, error === 'not_found' ? 404 : 403));
  view();
  await setImmediate();
  assert.ok(text(view()).includes(t('madeNoTasks')));
  assert.equal(calls.length, 1);
  for (const [code, key] of Object.entries({ local_task_only: 'madeLocalOnly', blind_phase_isolated: 'madeBlind',
    workspace_unavailable: 'madeWorkspaceUnavailable', forbidden: 'madeForbidden', not_found: 'madeNotFound' })) {
    error = code;
    button(view(), 'madeRefresh').onClick();
    await setImmediate();
    assert.equal(props(view(), 'notice')[0].children, t(key));
    assert.equal(button(view(), 'download'), undefined);
  }
});

test('switching tasks cancels a stale read and closing cancels a pending download', async ctx => {
  const view = mount(ctx, drawer);
  const stale = Promise.withResolvers(), pending = Promise.withResolvers();
  const calls = mockApi(ctx, url => url === listPath ? { tasks: [task, { ...task, id: 'old', created_at: 1 }] }
    : url.endsWith('/download') ? pending.promise : url === '/api/tasks/t1/made' ? stale.promise
    : { items: [{ ...file, task_id: 'old', rel_path: 'old.md' }] });
  view();
  await setImmediate();
  change(props(view(), 'select')[0], 'old');
  stale.resolve({ items: [file] });
  await setImmediate();
  assert.equal(calls[1].signal.aborted, true);
  assert.deepEqual(props(view(), 'strong').map(p => p.children), ['old.md']);
  button(view(), 'download').onClick();
  view.dispose();
  assert.equal(calls.at(-1).signal.aborted, true);
  pending.resolve(new Response('old'));
  await setImmediate();
});

test('Commander has one lazy, scope-bound drawer only on live, local, selected threads', async () => {
  const source = await read('views/CommanderView.tsx');
  assert.match(source, /const MadeArtifactsDrawer = lazy\(\(\) => import\('\.\/MadeArtifactsDrawer'\)\)/);
  assert.doesNotMatch(source, /from ['"].*MadeArtifactsDrawer/);
  assert.equal(source.match(/<MadeArtifactsDrawer /g)?.length, 1);
  assert.match(source, /canOpenMade && <button[^]*?onClick=\{\(\) => setMadeScope\(scope\)\}/);
  assert.match(source, /canOpenMade && madeScope === scope && <Suspense fallback=\{null\}>\s*<MadeArtifactsDrawer/);
  const { allowed } = await import(await moduleUrl('views/CommanderView.tsx', {}, src =>
    'export function allowed({mesh, node, demo, switching, mobile, tab, unavailable, thread}) {' +
    src.match(/const localDesktop = [^;]+;/)[0] + src.match(/const canOpenMade = [^;]+;/)[0] + 'return canOpenMade;}'));
  const mesh = { local_setup: true, can_check_update: true, can_open_workspace: true, self: { id: 'local' } };
  const node = { id: 'local', transport: 'loopback' };
  const live = { node, mesh, thread, tab: 'commander' };
  assert.equal(allowed(live), true);
  for (const patch of [{ thread: '' }, { demo: true }, { switching: true }, { mobile: true }, { unavailable: true },
    { tab: 'rooms' }, { mesh: { ...mesh, local_setup: false } }, { mesh: { ...mesh, can_check_update: false } },
    { node: { ...node, id: 'peer' } }, { node: { ...node, transport: 'ssh' } }]) {
    assert.equal(allowed({ ...live, ...patch }), false);
  }
});

const targetJson = { node_id: target.node, adapter_id: target.adapter, workspace_id: 'Project A', thread_id: thread };
const rule = { id: 'r1', name: 'Report', target_kind: 'thread', target: targetJson, trigger_kind: 'interval',
  interval_s: 300, prompt_template: '  Check\nresults.  ', secret: { configured: true } };

test('memory switch follows JSON in both directions, preserves other fields and leaves clear-secret last', async ctx => {
  const saved = [];
  const view = mount(ctx, () => RuleEditor({ rule, save: value => saved.push(value) }));
  const field = () => props(view(), 'textarea')[0];
  assert.equal(toggle(view()).checked, false);
  assert.match(text(view()), /SOUL\.md.*MEMORY\.md.*plaintext keys or tokens.*SOUL\.md.*MEMORY\.md/);
  change(toggle(view()), true);
  const enabled = { ...targetJson, inject_memory: true };
  assert.deepEqual(JSON.parse(field().value), enabled);
  await submit(view());
  assert.deepEqual(saved[0].target, enabled);
  assert.equal(saved[0].prompt_template, rule.prompt_template);
  change(toggle(view()), false);
  assert.deepEqual(JSON.parse(field().value), { ...targetJson, inject_memory: false });
  for (const invalid of ['not json', '[]', 'null']) {
    input(field(), invalid);
    assert.equal(toggle(view()).disabled, true);
    change(toggle(view()), true);
    assert.equal(field().value, invalid);
    await submit(view());
  }
  input(field(), '{"inject_memory":"false"}');
  assert.ok(text(view()).includes(t('autoMemoryInvalid')));
  await submit(view());
  assert.equal(saved.length, 1);
  const raw = '  ' + JSON.stringify(enabled) + '\n';
  input(field(), raw);
  assert.equal(toggle(view()).checked, true);
  assert.equal(field().value, raw);
  const last = props(view(), 'input').filter(p => p.type === 'checkbox').at(-1);
  change(last, true);
  await submit(view());
  assert.equal(saved[1].secret, null);
  assert.deepEqual(saved[1].target, enabled);
});

test('thread and room keep independent JSON drafts; even a pasted false flag is invalid for rooms', async ctx => {
  const saved = [];
  const threadRule = { ...rule, target: { ...targetJson, inject_memory: true } };
  const view = mount(ctx, () => RuleEditor({ rule: threadRule, save: value => saved.push(value) }));
  const kind = value => change(props(view(), 'select').at(-1), value);
  const field = () => props(view(), 'textarea')[0];
  assert.equal(toggle(view()).checked, true);
  kind('room');
  assert.equal(toggle(view()), undefined);
  assert.doesNotMatch(text(view()), /SOUL\.md|MEMORY\.md/);
  assert.equal(field().value, '');
  input(field(), '{"room_id":"r","inject_memory":false}');
  await submit(view());
  assert.equal(saved.length, 0);
  input(field(), '{"room_id":"r"}');
  kind('thread');
  assert.deepEqual(JSON.parse(field().value), threadRule.target);
  kind('room');
  await submit(view());
  assert.equal(saved[0].target_kind, 'room');
  assert.deepEqual(saved[0].target, { room_id: 'r' });
});

test('only explicitly opted-in thread cards receive the memory badge', async ctx => {
  const view = mount(ctx, Automations);
  const enabled = { ...rule, target: { ...targetJson, inject_memory: true } };
  mockApi(ctx, () => ({ automations: [enabled, { ...rule, id: 'r2' }, { ...enabled, id: 'r3', target_kind: 'room' }] }));
  view();
  await setImmediate();
  assert.deepEqual(props(view(), 'article').map(p => text(p.children).includes(t('autoMemoryBadge'))), [true, false, false]);
});

const lanPath = '/api/setup/lan-security';
const policy = { require_encryption: false, lan_pair_cidrs: ['192.168.1.0/24', 'fd00::/64'], crypto_available: false };

test('LAN API reads uncached and sends partial PUTs without the read-only capability', async ctx => {
  const calls = mockApi(ctx, () => policy);
  const controller = new AbortController();
  assert.deepEqual(await setup.readLanSecurity(controller.signal), policy);
  assert.equal(calls[0].cache, 'no-store');
  controller.abort();
  assert.ok(calls[0].signal.aborted);
  await setup.writeLanSecurity({ require_encryption: false, crypto_available: true });
  await setup.writeLanSecurity({ lan_pair_cidrs: [] });
  assert.deepEqual(calls.map(r => [r.url, r.method, r.body]), [
    [lanPath, 'GET', undefined], [lanPath, 'PUT', { require_encryption: false }], [lanPath, 'PUT', { lan_pair_cidrs: [] }],
  ]);
});

const hostPath = '/api/mesh/host-node';
const inactive = { enabled: false, running: false, tailscale_available: true, port: 19123 };
const live = { ...inactive, enabled: true, running: true,
  active_code: { code: 'fixture', challenge_id: 'current', expires_in: 5 } };

function hostFixture(ctx, respond) {
  const old = globalThis.window, timers = new Set(), prompts = [];
  globalThis.window = {
    setTimeout(fn) { timers.add(fn); return fn; }, clearTimeout: fn => timers.delete(fn),
    setInterval() {}, clearInterval() {},
    confirm(msg) { prompts.push(msg); return false; },
  };
  const view = mount(ctx, () => HostNodePanel({ close() {}, setWorking() {} }));
  ctx.after(() => { globalThis.window = old; });
  const calls = mockApi(ctx, respond);
  function poll() {
    assert.equal(timers.size, 1);
    const [fn] = timers;
    timers.delete(fn); fn();
  }
  return { view, calls, poll, prompts };
}

test('host read is passive, deduplicates offline errors, and preserves the last bind diagnosis after polling', async ctx => {
  let status = { ...inactive, tailscale_available: false, error_code: 'tailscale_unavailable', error: 'old detail' };
  const { view, calls, poll } = hostFixture(ctx, (url, init) =>
    init.method === 'POST' ? failure('host_port_in_use', 503) : status);
  assert.ok(button(view(), 'hostRefresh').disabled);
  await setImmediate();
  assert.equal(props(view(), 'notice').length, 1);
  assert.ok(text(view()).includes(t('noTailscale')));
  assert.ok(button(view(), 'allowPair').disabled);
  button(view(), 'allowPair').onClick();
  assert.equal(calls.length, 1);
  status = { ...status, tailscale_available: true };
  button(view(), 'hostRefresh').onClick();
  view(); await setImmediate();
  assert.equal(props(view(), 'notice').length, 0);
  assert.equal(button(view(), 'allowPair').disabled, false);
  button(view(), 'allowPair').onClick();
  await setImmediate();
  const detail = t('hostPortInUse', { port: 19123 });
  assert.ok(text(view()).includes(detail));
  status = { ...inactive, error: 'old detail', error_code: 'host_port_in_use', error_port: 19123 };
  poll(); await setImmediate();
  assert.equal(props(view(), 'notice').length, 1);
  assert.ok(text(view()).includes(t('hostLastFailure', { reason: detail })));
  assert.ok(!text(view()).includes('old detail'));
  assert.deepEqual(calls.map(r => [r.url, r.method]), [
    [hostPath, 'GET'], [hostPath, 'GET'], [hostPath + '/enable', 'POST'], [hostPath, 'GET'],
  ]);
  assert.ok(calls.filter(r => r.method === 'GET').every(r => r.cache === 'no-store'));
});

test('manual read supersedes a late poll, retains the challenge deadline and cannot rotate or stop it', async ctx => {
  let now = 10000, count = 0, late;
  ctx.mock.method(Date, 'now', () => now);
  const { view, poll, calls, prompts } = hostFixture(ctx, () => {
    count++;
    if (count === 2) return new Promise(resolve => { late = resolve; });
    return count === 1 ? live : { ...live, active_code: { ...live.active_code, expires_in: 59 } };
  });
  view(); await setImmediate();
  assert.ok(text(view()).includes(t('remaining', { seconds: 5 })));
  poll();
  now += 3000;
  button(view(), 'hostRefresh').onClick();
  view(); await setImmediate();
  assert.ok(calls[1].signal.aborted);
  late(inactive);
  await setImmediate();
  assert.ok(text(view()).includes(t('remaining', { seconds: 2 })));
  assert.ok(text(view()).includes(t('hostRunning', { port: 19123 })));
  button(view(), 'refreshCode').onClick();
  button(view(), 'disablePair').onClick();
  assert.deepEqual(prompts, [t('hostNewCodeConfirm'), t('hostStopConfirm')]);
  assert.deepEqual(calls.map(r => r.method), ['GET', 'GET', 'GET']);
});

test('a failed read hides the old code, blocks writes, and recovers without extending the deadline', async ctx => {
  let status = live, now = 10000;
  ctx.mock.method(Date, 'now', () => now);
  const { view, poll, calls } = hostFixture(ctx, () => status);
  view(); await setImmediate();
  assert.ok(text(view()).includes('fixture'));
  for (const unreadable of [failure('unavailable', 503), {}]) {
    status = unreadable;
    poll(); await setImmediate();
    const tree = view();
    assert.ok(text(tree).includes(t('hostReadFailed')));
    assert.ok(!text(tree).includes('fixture'));
    assert.ok(!text(tree).includes(t('hostRunning', { port: 19123 })));
    assert.ok(button(tree, 'allowPair').disabled);
    button(tree, 'allowPair').onClick();
    assert.equal(button(tree, 'refreshCode'), undefined);
    assert.equal(button(tree, 'disablePair'), undefined);
  }
  now += 3000;
  status = live;
  button(view(), 'hostRefresh').onClick();
  view(); await setImmediate();
  assert.equal(props(view(), 'notice').length, 0);
  assert.ok(text(view()).includes(t('remaining', { seconds: 2 })));
  assert.deepEqual(calls.map(r => r.method), ['GET', 'GET', 'GET', 'GET']);
});

test('a stalled host read is aborted and a later receipt still matches the attempt', async ctx => {
  let step = 0;
  const { view, poll, calls } = hostFixture(ctx, (_, { signal }) => {
    if (++step === 1) return live;
    if (step === 2) return new Promise((_, reject) => signal.addEventListener('abort', () => reject(signal.reason)));
    return { ...inactive, pair_receipt: { name: 'Test peer', challenge_id: 'current' } };
  });
  view(); await setImmediate();
  poll(); poll(); await setImmediate();
  assert.ok(calls[1].signal.aborted);
  assert.ok(text(view()).includes(t('hostReadFailed')));
  assert.equal(button(view(), 'hostRefresh').disabled, false);
  poll(); await setImmediate();
  assert.ok(text(view()).includes(t('pairedWith', { name: 'Test peer' })));
  assert.ok(calls.every(r => r.method === 'GET'));
});

test('a confirmed replacement runs once, ignores a stale poll and hides the old code on failure', async ctx => {
  let late;
  const { view, calls, poll } = hostFixture(ctx, (_, init) => {
    if (init.method === 'POST') return failure('host_node_not_running', 409);
    return calls.length === 1 ? live : new Promise(resolve => { late = resolve; });
  });
  const confirms = [];
  window.confirm = msg => { confirms.push(msg); return true; };
  view(); await setImmediate();
  poll();
  const replace = button(view(), 'refreshCode').onClick;
  replace(); replace();
  await setImmediate();
  late(live); await setImmediate();
  assert.deepEqual(confirms, [t('hostNewCodeConfirm')]);
  assert.deepEqual(calls.map(r => r.url), [hostPath, hostPath, hostPath + '/code']);
  assert.ok(text(view()).includes(t('hostNotRunning')));
  assert.ok(!text(view()).includes('fixture'));
});

test('discovery names only annotate one exact paired endpoint and never replace the node name', () => {
  const node = { id: 'peer', name: 'Local node', tailscale_ip: '100.64.0.3', port: 18090 };
  const row = { node_id: node.id, hostname: 'Test device', tailscale_ip: node.tailscale_ip, paired: true };
  assert.equal(networkLabel(node, { peers: [row] }), row.hostname);
  for (const peers of [[row, row], [{ ...row, paired: false }], [{ ...row, node_id: 'other' }],
    [{ ...row, port: 19999 }], [{ ...row, tailscale_ip: '100.64.0.4' }], [{ ...row, hostname: node.name }]]) {
    assert.equal(networkLabel(node, { peers }), '');
  }
  assert.equal(node.name, 'Local node');
});

test('only the live local PairModal mounts the LAN panel and a stale handler cannot write', async ctx => {
  const pair = mount(ctx, () => PairModal({}));
  const view = mount(ctx, LanSecurityPanel);
  const calls = mockApi(ctx, () => policy);
  assert.equal(props(pair(), LanSecurityPanel).length, 1);
  view();
  await setImmediate();
  change(toggle(view()), true);
  const save = button(view(), 'save').onClick;
  state.mesh.local_setup = false;
  assert.equal(props(pair(), LanSecurityPanel).length, 0);
  save();
  state.mesh.local_setup = true;
  state.demo = true;
  assert.equal(props(pair(), LanSecurityPanel).length, 0);
  save();
  state.demo = false;
  state.epoch++;
  save();
  assert.equal(calls.length, 1);
});

test('LAN can retry when switching prevented the initial read', async ctx => {
  const view = mount(ctx, LanSecurityPanel);
  const calls = mockApi(ctx, () => policy);
  state.switching = true;
  view();
  assert.equal(calls.length, 0);
  state.switching = false;
  const retry = button(view(), 'refresh');
  assert.equal(retry.disabled, false);
  retry.onClick();
  assert.equal(button(view(), 'processing').disabled, true);
  await setImmediate();
  assert.deepEqual(calls.map(r => r.method), ['GET']);
  assert.equal(toggle(view()).disabled, false);
});

test('LAN saves once, preserves CIDR order, drops blanks, warns immediately and uses the returned policy', async ctx => {
  const view = mount(ctx, LanSecurityPanel);
  const pending = Promise.withResolvers();
  const calls = mockApi(ctx, (_, init) => init.method === 'PUT' ? pending.promise : policy);
  const field = () => props(view(), 'textarea')[0];
  view();
  await setImmediate();
  assert.equal(field().value, policy.lan_pair_cidrs.join('\n'));
  assert.equal(toggle(view()).checked, false);
  assert.ok(text(view()).includes(t('lanCryptoMissing')));
  assert.ok(!text(view()).includes(t('lanWarning')));
  change(toggle(view()), true);
  assert.match(text(view()), /LAN pairing, plaintext pairing and unencrypted connections.*hyperade crypto enable/);
  input(field(), '  FD00:0::/64\uFF0C 10.0.4.0/24,\r\n \n, 192.168.1.0/24 \n');
  const save = button(view(), 'save').onClick;
  save(); save();
  assert.equal(toggle(view()).disabled, true);
  assert.equal(calls.length, 2);
  assert.equal(calls[1].headers.get('Content-Type'), 'application/json');
  assert.deepEqual(calls[1].body, { require_encryption: true, lan_pair_cidrs: ['FD00:0::/64', '10.0.4.0/24', '192.168.1.0/24'] });
  pending.resolve({ require_encryption: true, lan_pair_cidrs: ['fd00::/64', '10.0.4.0/24', '192.168.1.0/24'], crypto_available: true });
  await setImmediate();
  assert.equal(field().value, 'fd00::/64\n10.0.4.0/24\n192.168.1.0/24');
  assert.ok(text(view()).includes(t('lanSaved')) && text(view()).includes(t('lanCryptoReady')));
  assert.ok(!text(view()).includes(t('lanWarning')));
  assert.deepEqual([state.writes, state.ends, state.refreshes], [1, 1, 1]);
  input(field(), '  , \n ');
  assert.ok(!text(view()).includes(t('lanSaved')));
  button(view(), 'save').onClick();
  await setImmediate();
  assert.deepEqual(calls.at(-1).body, { lan_pair_cidrs: [] });
});

test('an encryption-only change leaves networks untouched and a late PUT releases the write without publishing', async ctx => {
  const view = mount(ctx, LanSecurityPanel);
  const pending = Promise.withResolvers();
  const calls = mockApi(ctx, (_, init) => init.method === 'PUT' ? pending.promise : { ...policy, require_encryption: true });
  view();
  await setImmediate();
  assert.equal(button(view(), 'save').disabled, true);
  change(toggle(view()), false);
  button(view(), 'save').onClick();
  assert.deepEqual(calls.at(-1).body, { require_encryption: false });
  view.dispose();
  pending.resolve(policy);
  await setImmediate();
  assert.deepEqual([state.writes, state.ends, state.refreshes], [1, 1, 0]);
});

test('LAN denies editing after a failed read and retains an invalid draft on server errors', async ctx => {
  const view = mount(ctx, LanSecurityPanel);
  let reply = () => failure('local_setup_only');
  const calls = mockApi(ctx, () => reply());
  view();
  await setImmediate();
  assert.equal(props(view(), 'notice')[0].children, t('lanLocalOnly'));
  assert.equal(toggle(view()), undefined);
  reply = () => ({ ...policy, require_encryption: true });
  button(view(), 'refresh').onClick();
  await setImmediate();
  assert.ok(text(view()).includes(t('lanWarning')));
  const field = () => props(view(), 'textarea')[0];
  input(field(), ' bad/99 ');
  for (const [status, code, key] of [[400, 'invalid_setup', 'lanInvalid'], [413, 'registry_too_large', 'lanRegistryFull']]) {
    reply = () => failure(code, status);
    button(view(), 'save').onClick();
    await setImmediate();
    assert.deepEqual(calls.at(-1).body.lan_pair_cidrs, ['bad/99']);
    assert.equal(props(view(), 'notice')[0].children, t(key));
    assert.equal(field().value, ' bad/99 ');
    assert.equal(button(view(), 'save').disabled, false);
    assert.equal(state.refreshes, 0);
  }
  assert.equal(state.writes, state.ends);
});

test('all three dictionaries match keys and placeholders; UI remains inert, tonal and localized', async () => {
  for (const scope of scopes) {
    const placeholders = async locale => {
      const dict = (await import(await moduleUrl('i18n/' + scope + '/' + locale + '.ts'))).default;
      return Object.fromEntries(Object.entries(dict).map(([key, value]) => [key, (value.match(/\{\w+\}/g) ?? []).sort()]));
    };
    assert.deepEqual(await placeholders('zh-CN'), await placeholders('en'), scope);
  }
  for (const file of ['commanderOpsApi.ts', 'views/MadeArtifactsDrawer.tsx', 'views/CommanderView.tsx',
    'views/AutomationsView.tsx', 'views/PairModal.tsx', 'views/setupApi.ts']) {
    const src = await read(file);
    assert.doesNotMatch(src, /\p{Script=Han}|innerHTML|outerHTML|insertAdjacentHTML/iu, file);
    assert.doesNotMatch(src, /border-?(?:left|inline-?start)|box-?shadow[^;{}]*inset\s+[1-9]/i, file);
  }
  assert.doesNotMatch(await read('views/setupApi.ts'), /^import (?!type ).*from '\.\.\/state'/m);
  assert.doesNotMatch(await read('views/MadeArtifactsDrawer.tsx'), /<a\b|window\.open|location\.|<iframe\b/i);
});
