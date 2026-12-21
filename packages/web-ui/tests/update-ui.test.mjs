import assert from 'node:assert/strict';
import test from 'node:test';
import { readFile } from 'node:fs/promises';
import { moduleUrl } from './load.mjs';

test('automatic checks default on, disable when opted out, and fail closed when storage is blocked', async t => {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'localStorage', original);
    else delete globalThis.localStorage;
  });
  const data = new Map();
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: name => data.get(name) ?? null, setItem: (name, value) => data.set(name, value),
  } });
  const { autoCheckUpdates, saveAutoCheckUpdates } = await import(await moduleUrl('updatePreferences.ts'));
  assert.equal(autoCheckUpdates(), true);
  assert.equal(saveAutoCheckUpdates(false), true);
  assert.equal(autoCheckUpdates(), false);
  assert.equal(saveAutoCheckUpdates(true), true);
  assert.equal(autoCheckUpdates(), true);
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, get() { throw new Error(); } });
  assert.equal(autoCheckUpdates(), false);
  assert.equal(saveAutoCheckUpdates(true), false);
});

test('update UI keeps release text inert, supports background prepare, and sends only a version to the native bridge', async () => {
  const read = name => readFile(new URL('../src/views/' + name, import.meta.url), 'utf8');
  const modal = await read('UpdateModal.tsx');
  assert.match(modal, /\{info\.release_notes\}/);
  assert.doesNotMatch(modal, /dangerouslySetInnerHTML|artifact_path|expected_sha256/);
  assert.match(modal, /post\('apply_update:' \+ info\?\.latest_version\)/);
  assert.match(modal, /post\('install_prepared_update:' \+ info\?\.latest_version\)/);
  assert.match(modal, /native && update && !!info\.asset/);
  assert.match(modal, /source_dirty/);
  assert.match(modal, /setTimeout\(\(\) => stop\(t\('updateTimeout'\)\), 22_000\)/);
  assert.match(modal, /\}, \[applying, info\?\.latest_version\]\);/);
  const toolbar = await read('TopbarTools.tsx');
  assert.match(toolbar, /mesh\?\.can_check_update === true/);
  assert.match(toolbar, /if \(autoCheckUpdates\(\)\) void check\(\)/);
  assert.match(toolbar, /post\('prepare_update:' \+ nextBadge\)/);
  assert.match(toolbar, /post\('install_prepared_update:' \+ preparedVersion\)/);
  assert.match(toolbar, /hyperade:update-status/);
  assert.match(toolbar, /!hasActiveTurns\(\)/);
  assert.doesNotMatch(await read('update.css'), /border-(?:left|inline-start)/);
  assert.doesNotMatch(await read('updateModal.css'), /border-(?:left|inline-start)/);
});

test('TopbarTools hides update/inbox when idle, triggers background prepare, and guards restart on active turns', async ctx => {
  const { h, render } = await import('preact');
  const { act } = await import('preact/test-utils');
  const { setImmediate } = await import('node:timers/promises');
  const { apiUrl, i18n } = await import('./load.mjs');
  const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
  const hooks = import.meta.resolve('preact/hooks');
  const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
  const origWin = globalThis.window, origDoc = globalThis.document, origLoc = globalThis.location, origFetch = globalThis.fetch;
  const origLS = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  const win = Object.assign(new EventTarget(), { setTimeout, clearTimeout });
  globalThis.window = win;
  globalThis.document = {};
  globalThis.location = { origin: 'https://unit.test' };
  const ls = new Map();
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: k => ls.get(k) ?? null, setItem: (k, v) => ls.set(k, v),
  } });
  ctx.after(() => {
    globalThis.window = origWin;
    globalThis.document = origDoc;
    globalThis.location = origLoc;
    globalThis.fetch = origFetch;
    if (origLS) Object.defineProperty(globalThis, 'localStorage', origLS);
    else delete globalThis.localStorage;
  });
  let checkPayload = {
    status: 'ok', current_version: '1.2.0', latest_version: '1.2.0', update_available: false,
    deployment_mode: 'installer', sha256_status: 'manifest_available', asset: null,
  };
  globalThis.fetch = async url => {
    if (String(url).startsWith('/api/system/update/check')) return Response.json(checkPayload);
    return Response.json({ pending_count: 0 });
  };
  const stateMod = data(`
    export const state = {
      mesh: { can_check_update: true, demo_mode: false }, demo: false, switching: false,
      theme: { preset: 'dark', sprite_enabled: true }, inboxCount: 0, pendingApprovals: 0,
      nodes: [], commanderBusy: new Map(), threads: new Map(), runningLists: new Map(),
    };
    const listeners = new Set();
    export const getState = () => state;
    export const telemetry = s => ({ online: 1, running: s._running || 0, pending: s.pendingApprovals || 0 });
    export const setInboxPending = n => { state.inboxCount = n; listeners.forEach(f => f()); return true; };
    export const useStore = sel => sel(state);
  `);
  const nativeMod = data('export const native = true, sent = [], post = msg => sent.push(msg);');
  const { useTopbarTools } = await import(await moduleUrl('views/TopbarTools.tsx', {
    ...jsx, 'preact/hooks': hooks, '../api': apiUrl, '../icons': await moduleUrl('icons.tsx', jsx),
    '../native': nativeMod, '../state': stateMod, '../types': await moduleUrl('types.ts'),
    '../updatePreferences': await moduleUrl('updatePreferences.ts'),
  }, s => s.replace("import './update.css';", '')));
  const { sent } = await import(nativeMod);
  const { state } = await import(stateMod);
  await i18n.setLocale('zh-CN');
  let latest;
  function Host() {
    latest = useTopbarTools({
      preset: 'dark', mobile: false, disabled: false, inSettings: false,
      openSettings: () => {}, chooseTheme: () => {}, setInbox: () => {},
    });
    return null;
  }
  const root = { nodeType: 1, childNodes: [], appendChild() {}, removeChild() {}, insertBefore() {} };
  act(() => render(h(Host), root));
  await setImmediate();
  const flat = node => !node ? [] : Array.isArray(node) ? node.flatMap(flat)
    : node.props?.children ? [node, ...flat(node.props.children)] : [node];
  // No update & inbox=0: neither update pill nor inbox button renders
  assert.ok(!flat(latest.buttons).some(n => n.props?.class?.includes?.('shell-update-pill')));
  assert.ok(!flat(latest.buttons).some(n => n.props?.class?.includes?.('shell-inbox')));
  // Trigger update available with installer manifest -> auto prepare_update
  checkPayload = {
    status: 'ok', current_version: '1.2.0', latest_version: '1.3.0', update_available: true,
    deployment_mode: 'installer', sha256_status: 'manifest_available', asset: { name: 'a.exe', size: 1 },
  };
  act(() => win.dispatchEvent(new CustomEvent('hyperade:open-update')));
  await setImmediate();
  assert.deepEqual(sent, ['prepare_update:1.3.0']);
  act(() => latest.update.close());
  act(() => win.dispatchEvent(new CustomEvent('hyperade:update-status', { detail: { status: 'ready', version: '1.3.0' } })));
  const pill = flat(latest.buttons).find(n => n.props?.class?.includes?.('shell-update-pill'));
  assert.ok(pill);
  assert.match(pill.props.children, /重启升级 v1\.3\.0/);
  // Busy turn, pending approvals, or pending inbox prevent direct restart and open modal instead
  state._running = 1;
  act(() => pill.props.onClick());
  assert.equal(sent.length, 1);
  assert.ok(latest.update);
  act(() => latest.update.close());
  state._running = 0;

  state.pendingApprovals = 2;
  act(() => pill.props.onClick());
  assert.equal(sent.length, 1);
  assert.ok(latest.update);
  act(() => latest.update.close());
  state.pendingApprovals = 0;

  state.inboxCount = 1;
  act(() => pill.props.onClick());
  assert.equal(sent.length, 1);
  assert.ok(latest.update);
  act(() => latest.update.close());
  state.inboxCount = 0;

  // Idle allows immediate install_prepared_update; working -> error clears prepared state and opens modal with error
  act(() => pill.props.onClick());
  assert.deepEqual(sent, ['prepare_update:1.3.0', 'install_prepared_update:1.3.0']);
  act(() => win.dispatchEvent(new CustomEvent('hyperade:update-status', { detail: { status: 'working' } })));
  act(() => win.dispatchEvent(new CustomEvent('hyperade:update-status', { detail: { status: 'error', message: 'checksum failed' } })));
  assert.ok(latest.update);
  assert.equal(latest.update.preparedVersion, '');
  assert.equal(latest.update.error, 'checksum failed');
  const pillAfterError = flat(latest.buttons).find(n => n.props?.class?.includes?.('shell-update-pill'));
  assert.ok(pillAfterError);
  assert.doesNotMatch(pillAfterError.props.children, /重启升级/);
  act(() => latest.update.close());

  // prepare_skipped resets dedupe guard so a follow-up check can retry prepare_update
  act(() => win.dispatchEvent(new CustomEvent('hyperade:open-update')));
  await setImmediate();
  assert.deepEqual(sent, ['prepare_update:1.3.0', 'install_prepared_update:1.3.0', 'prepare_update:1.3.0']);
  act(() => win.dispatchEvent(new CustomEvent('hyperade:update-status', { detail: { status: 'prepare_skipped' } })));
  act(() => latest.update.recheck());
  await setImmediate();
  assert.deepEqual(sent, ['prepare_update:1.3.0', 'install_prepared_update:1.3.0', 'prepare_update:1.3.0', 'prepare_update:1.3.0']);
  act(() => render(null, root));
});

test('UpdateModal locks the bridge action on click so late preparedVersion changes never double-dispatch', async ctx => {
  const { h, render } = await import('preact');
  const { act } = await import('preact/test-utils');
  const { apiUrl, i18n } = await import('./load.mjs');
  const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
  const hooks = import.meta.resolve('preact/hooks');
  const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
  const origWin = globalThis.window, origDoc = globalThis.document;
  const win = Object.assign(new EventTarget(), { setTimeout, clearTimeout });
  globalThis.window = win;
  globalThis.document = {};
  const root = { nodeType: 1, childNodes: [], appendChild() {}, removeChild() {}, insertBefore() {} };
  ctx.after(() => {
    act(() => render(null, root));
    globalThis.window = origWin;
    globalThis.document = origDoc;
  });
  const nativeMod = data('export const native = true, sent = [], post = msg => sent.push(msg); // update-modal');
  const uiMod = data('export const Modal = ({ children }) => children; export const Notice = ({ children }) => children;');
  const { default: UpdateModal } = await import(await moduleUrl('views/UpdateModal.tsx', {
    ...jsx, 'preact/hooks': hooks, '../api': apiUrl, '../native': nativeMod, '../ui': uiMod,
  }, s => s.replace("import './updateModal.css';", '')));
  const { sent } = await import(nativeMod);
  sent.length = 0;
  await i18n.setLocale('zh-CN');

  const info = {
    status: 'ok', current_version: '1.2.0', latest_version: '1.3.0', update_available: true,
    deployment_mode: 'installer', sha256_status: 'manifest_available', asset: { name: 'a.exe', size: 1 },
  };
  let tree;
  function Probe({ preparedVersion }) {
    tree = UpdateModal({ info, checking: false, error: '', preparedVersion, recheck: () => {}, close: () => {} });
    return null;
  }
  const flat = node => !node ? [] : Array.isArray(node) ? node.flatMap(flat)
    : node.props?.children ? [node, ...flat(node.props.children)] : [node];

  act(() => render(h(Probe, { preparedVersion: '' }), root));
  const installBtn = flat(tree).find(n => n.type === 'button' && n.props?.class === 'primary');
  assert.ok(installBtn);
  act(() => installBtn.props.onClick());
  assert.deepEqual(sent, ['apply_update:1.3.0']);

  // Background prepare finishes while modal is applying -> must NOT dispatch a second message
  act(() => render(h(Probe, { preparedVersion: '1.3.0' }), root));
  assert.deepEqual(sent, ['apply_update:1.3.0']);

  act(() => render(null, root));
});
