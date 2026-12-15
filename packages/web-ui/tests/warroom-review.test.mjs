import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';
import postcss from 'postcss';
import { apiUrl, moduleUrl, typesUrl } from './load.mjs';

const { requestExtension, writeTheme } = await import(apiUrl);
const preact = import.meta.resolve('preact');
const hooks = import.meta.resolve('preact/hooks');
const jsx = import.meta.resolve('preact/jsx-runtime');
const loadState = name => moduleUrl('state.ts', {
  './api': apiUrl, './types': typesUrl, 'preact/compat': import.meta.resolve('preact/compat'),
}, source => source + '\n// ' + name).then(url => import(url));
const runEffect = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
};
const liveNodes = [
  { id: 'local', name: 'Workstation', online: true, drop_enabled: true, adapters: ['codex'] },
  { id: 'peer', name: 'Laptop', drop_enabled: true, adapters: [{ id: 'codex', online: true }] },
];
const mesh = (nodes = liveNodes, demo = false) => Response.json({ self: { id: 'local' }, nodes, demo_mode: demo });
const setLocation = (t, hash = '') => {
  globalThis.location = { hash, origin: 'https://unit.test' };
  t.after(() => { delete globalThis.location; });
};

test('node presence ignores cached adapter health; Drop defaults to a remote and preserves an explicit local choice', async t => {
  setLocation(t);
  const state = await loadState('review: presence');
  let simulated = false;
  let onlyLocal = false;
  t.mock.method(globalThis, 'fetch', async path => {
    assert.equal(path, '/api/mesh/state');
    return mesh(simulated ? liveNodes.map(row => ({ ...row, id: 'sim-' + row.id, online: true }))
      : onlyLocal ? liveNodes.slice(0, 1) : liveNodes, simulated);
  });
  await state.refreshMesh();
  const peer = state.getState().nodes[1];
  assert.equal(state.nodeIsOnline(peer), false);
  assert.equal(state.nodeAvailability(peer), '状态未知');
  assert.equal(state.nodeAvailability({ ...peer, online: false }), '离线');
  assert.equal(state.telemetry(state.getState()).online, 1);
  assert.equal(state.getState().dropNode, 'peer');
  state.selectDrop('local');
  await state.refreshMesh();
  assert.equal(state.getState().dropNode, 'local');
  onlyLocal = true;
  await state.refreshMesh();
  assert.equal(state.getState().dropNode, 'local');
  simulated = true;
  await state.refreshMesh();
  assert.equal(state.getState().dropNode, 'sim-peer');
});

test('extension listing can retry a failed read, ignores delayed live responses in demo, and demo cannot mount a cached slot', async t => {
  setLocation(t, '#ext/demo/0');
  const state = await loadState('review: extension mode');
  const host = await import(await moduleUrl('extensions.tsx', {
    './api': apiUrl, './state': await moduleUrl('state.ts', {
      './api': apiUrl, './types': typesUrl, 'preact/compat': import.meta.resolve('preact/compat'),
    }, source => source + '\n// review: extension mode'),
    'preact': preact, 'preact/hooks': hooks, 'preact/jsx-runtime': jsx,
  }));
  const cached = [{ id: 'demo', status: 'active', ui: { entry: '/api/ext-assets/demo/ui/a.js', slots: [{ kind: 'nav_tab' }] } }];
  const late = deferred();
  let demo = false;
  let reads = 0;
  t.mock.method(globalThis, 'fetch', async path => {
    if (path === '/api/mesh/state') return mesh(liveNodes, demo);
    assert.equal(path, '/api/extensions');
    if (++reads === 1) return Response.json({ error: 'fixture_failed' }, { status: 502 });
    if (reads === 2) return Response.json(cached);
    return late.promise;
  });
  await state.refreshMesh();
  assert.equal(state.getState().tab, 'ext/demo/0');
  await state.refreshExtensions();
  assert.equal(state.getState().extensionsError, 'fixture_failed');
  await state.refreshExtensions();
  assert.equal(state.getState().extensionsError, '');
  assert.equal(state.getState().extensions.length, 1);
  assert.notEqual(host.ExtensionHost({ kind: 'nav_tab', extensions: cached }), null);
  assert.equal(host.ExtensionHost({ kind: 'nav_tab', extensions: [{ ...cached[0], status: 'error' }] }), null);
  const pending = state.refreshExtensions();
  demo = true;
  await state.refreshMesh();
  assert.equal(state.getState().tab, 'topology');
  assert.equal(host.ExtensionHost({ kind: 'nav_tab', extensions: cached }), null);
  late.resolve(Response.json(cached));
  await pending;
  await state.refreshExtensions();
  assert.equal(reads, 3);
  assert.deepEqual(state.getState().extensions, []);
});

test('hub and node extension responses decode by status and MIME without weakening scoped requests', async t => {
  setLocation(t);
  const replies = [
    Response.json({ ok: true }), new Response('notice', { headers: { 'Content-Type': 'text/plain; charset=UTF-8' } }),
    new Response(Uint8Array.of(0, 128, 255), { status: 202, headers: { 'Content-Type': 'application/octet-stream' } }),
    new Response(null, { status: 204 }), new Response(null, { status: 205 }),
    new Response('{"ok":2}', { headers: { 'Content-Type': 'application/problem+json' } }),
  ];
  const paths = [];
  t.mock.method(globalThis, 'fetch', async (path, request) => {
    assert.equal(request.credentials, 'same-origin');
    paths.push(path);
    return replies.shift();
  });
  assert.deepEqual(await requestExtension('demo', 'json'), { ok: true });
  assert.equal(await requestExtension('demo', 'text', {}, 'peer'), 'notice');
  assert.deepEqual([...new Uint8Array(await requestExtension('demo', 'raw', {}, 'peer'))], [0, 128, 255]);
  assert.equal(await requestExtension('demo', 'empty'), undefined);
  assert.equal(await requestExtension('demo', 'reset', {}, 'peer'), undefined);
  assert.deepEqual(await requestExtension('demo', 'structured'), { ok: 2 });
  assert.equal(paths[2], '/api/nodes/peer/ext/demo/raw');
});

test('theme saves and uploads share a FIFO, reject stale reads and keep going after a write error', async t => {
  setLocation(t);
  const state = await loadState('review: theme');
  const lateRead = deferred();
  const upload = deferred();
  const writes = [];
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    if (path === '/api/mesh/state') return mesh();
    assert.equal(path, '/api/theme');
    if (init.method !== 'POST') return lateRead.promise;
    const patch = JSON.parse(init.body);
    writes.push(patch.preset);
    return Response.json(patch);
  });
  await state.refreshMesh();
  const epoch = state.getState().epoch;
  const stale = state.refreshTheme();
  const first = state.mutateTheme(epoch, async () => { writes.push('upload'); return upload.promise; });
  const bad = state.mutateTheme(epoch, async () => { writes.push('failed'); throw Error('failure'); });
  const rejected = assert.rejects(bad, /failure/);
  const last = state.mutateTheme(epoch, () => writeTheme({ preset: 'geek' }));
  await runEffect();
  assert.deepEqual(writes, ['upload']);
  assert.equal(state.getState().writes, 3);
  lateRead.resolve(Response.json({ preset: 'light' }));
  await stale;
  assert.equal(state.getState().theme.preset, 'dark');
  upload.resolve({ wallpapers: { dark: '/theme-custom/new.png' } });
  await Promise.all([first, rejected, last]);
  assert.deepEqual(writes, ['upload', 'failed', 'geek']);
  assert.equal(state.getState().theme.preset, 'geek');
  assert.equal(state.getState().theme.wallpapers.dark, '/theme-custom/new.png');
  assert.equal(state.getState().writes, 0);
});

test('observed running deduplicates by agent and reconciles snapshots without ignoring newer lifecycle status', async t => {
  setLocation(t);
  const state = await loadState('review: observed running');
  t.mock.method(globalThis, 'fetch', async () => mesh());
  await state.refreshMesh();
  const epoch = state.getState().epoch;
  const local = { node: 'local', adapter: 'codex' };
  const peer = { node: 'peer', adapter: 'codex' };
  const row = (id, running) => ({ id, title: id, running });
  const count = () => state.telemetry(state.getState()).running;
  const observe = (target, rows, mark = state.eventVersion()) => state.observeThreadList(target, rows, mark, epoch);
  assert.equal(count(), 0);
  observe(local, [row('one', true), row('two', true)]);
  observe(peer, [row('three', true)]);
  assert.equal(count(), 2);
  const oldRead = state.eventVersion();
  const key = state.threadKey(local, 'one');
  state.saveDetail(key, { ...row('one', false), messages: [] }, state.eventVersion(), epoch);
  observe(local, [row('one', true), row('two', false)], oldRead);
  assert.equal(count(), 1);
  const beforeStart = state.eventVersion();
  state.saveReceipt(local, { thread_id: 'one', status: 'running' }, 'hello', 'request', beforeStart);
  observe(local, [row('one', false)], beforeStart);
  assert.equal(count(), 2);
  observe(local, [row('one', false)]);
  assert.equal(count(), 1);
});

function viewFunctions(file, names) {
  return moduleUrl(file, {}, source => {
    const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    return tree.statements.filter(node => names.includes(node.name?.text)).map(node => node.getText(tree)).join('\n');
  }).then(url => import(url));
}

test('Drop separates receipts from the target directory even for the same file, with whole or abbreviated Airlock labels', async () => {
  const { airlockLabel, dropRecordRows } = await viewFunctions('views/DropView.tsx', ['airlockLabel', 'dropRecordRows']);
  const sent = [{ id: 'receipt/1', name: 'Report.pdf', size: 2, time: 4 }];
  const directory = [{ id: 'file/Report.pdf', name: 'Report.pdf', size: 2, time: 4 }];
  assert.deepEqual(dropRecordRows('sent', sent, directory, ' REPORT '), sent);
  assert.deepEqual(dropRecordRows('directory', sent, directory, ''), directory);
  assert.deepEqual(dropRecordRows('directory', sent, directory, 'absent'), []);
  assert.equal(airlockLabel('Workstation'), 'Workstation');
  assert.equal(airlockLabel('Laptop'), 'Laptop');
  assert.equal(airlockLabel('Long Workstation Space'), 'Long…');
  assert.match(airlockLabel('SeveralUnspacedCharacters'), /…$/);
});

test('topology beams stop at column and orb edges; overlapping mobile geometry draws no lines', async () => {
  const { corridorBeams } = await viewFunctions('views/TopologyView.tsx', ['corridorBeams']);
  const rect = (left, right, top) => ({ left, right, top, height: 140 });
  const result = corridorBeams(rect(100, 1200, 50), rect(100, 430, 50), rect(540, 740, 80), rect(850, 1200, 50));
  for (const [side, endpoints] of [[result.left, [330, 440]], [result.right, [750, 640]]]) {
    const xs = [...side.matchAll(/[MLH]([\d.]+)/g)].map(m => +m[1]);
    assert.equal(xs[0], endpoints[0]);
    assert.equal(xs.at(-1), endpoints[1]);
    assert.ok(xs.every(x => x >= Math.min(...endpoints) && x <= Math.max(...endpoints)));
  }
  const mobile = rect(0, 390, 50);
  assert.deepEqual(corridorBeams(mobile, mobile, rect(14, 132, 500), mobile), { left: '', right: '' });
});

test('visual guardrails clip unit art at the bottom, bound the desktop editor and retain the narrow desktop shell header', async () => {
  const css = postcss.parse(await readFile(new URL('../src/styles.css', import.meta.url), 'utf8'));
  const styles = selector => {
    const found = {};
    css.walkRules(rule => {
      if (rule.selectors.includes(selector)) rule.walkDecls(({ prop, value }) => { found[prop] = value; });
    });
    return found;
  };
  const art = styles('.unit .character');
  assert.deepEqual([art.bottom, art.top, art.width, art['max-width'], art.height, art.overflow],
    ['0', 'auto', '112px', '28%', 'calc(100% + 12px)', 'hidden']);
  assert.equal(styles('.unit .character img')['object-position'], 'center bottom');
  assert.equal(styles('.beams')['z-index'], '0');
  assert.equal(styles('.commander .composer textarea')['max-height'], 'clamp(72px,22vh,180px)');
  assert.equal(styles('.compose-actions').flex, 'none');
  assert.equal(styles('.statusline').display, 'none');
  assert.equal(styles('.desktop-shell:has(.war-deck[data-chat=true]) .top')['min-height'], '34px');
});
