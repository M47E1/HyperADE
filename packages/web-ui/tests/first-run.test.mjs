import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, fleetSeatsUrl, i18n, moduleUrl, openIconsUrl, typesUrl } from './load.mjs';

const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const source = name => readFile(new URL('../src/' + name, import.meta.url), 'utf8');
const missing = { id: 'local', online: true, transport: 'loopback', adapters: Array.from({ length: 13 },
  (_, i) => ({ id: 'cli' + i, probe_status: 'not_installed', online: false })) };

function locationFor(ctx) {
  globalThis.location = { hash: '', origin: 'https://unit.test' };
  ctx.after(() => { delete globalThis.location; });
}

async function stateUrl(ctx) {
  locationFor(ctx);
  const url = await moduleUrl('state.ts', {
    './api': apiUrl, './types': typesUrl, './kit': data('export const lazyRecovery = {}, useSyncExternalStore = (_, read) => read();'),
  });
  return url + '#' + encodeURIComponent(ctx.name);
}
const loadState = async ctx => import(await stateUrl(ctx));

test('a slow initial mesh survives the 20s poll and cancellation of one caller', async ctx => {
  const state = await loadState(ctx);
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  let finish, shared;
  const fetch = ctx.mock.method(globalThis, 'fetch', (_, { signal }) => new Promise(resolve => {
    shared = signal; finish = resolve;
  }));
  const caller = new AbortController();
  assert.equal(state.getState().meshLoading, false);
  const first = state.refreshMesh(caller.signal);
  ctx.mock.timers.tick(20_001);
  const poll = state.refreshMesh();
  assert.equal(state.refreshMesh(), poll);
  assert.equal(fetch.mock.callCount(), 1);
  caller.abort();
  assert.equal(await first, undefined);
  assert.equal(shared.aborted, false);
  assert.equal(state.getState().meshLoading, true);
  finish(Response.json({ nodes: [missing], event_cursor: 7 }));
  assert.equal((await poll).event_cursor, 7);
  assert.equal(state.getState().mesh.event_cursor, 7);
  assert.equal(state.getState().selection.adapter, '');
  assert.equal(state.getState().meshLoading, false);
  ctx.mock.timers.tick(30_000);
  assert.equal(state.getState().meshError, '');
});

test('a write supersedes an older poll; late data cannot restore readiness or change the selected engine', async ctx => {
  const state = await loadState(ctx);
  let finish, signal;
  const snapshot = (event_cursor, probe_status) => Response.json({ event_cursor, nodes: [{
    id: 'local', adapters: [{ id: 'codex', probe_status }, { id: 'agy-acp', online: true }],
  }] });
  const fetch = ctx.mock.method(globalThis, 'fetch', async () => snapshot(3, 'not_installed'));
  fetch.mock.mockImplementationOnce(async () => snapshot(1, 'ready'));
  await state.refreshMesh();
  assert.equal(state.getState().selection.adapter, 'codex');
  fetch.mock.mockImplementationOnce((_, init) => new Promise(resolve => { finish = resolve; signal = init.signal; }));
  const poll = state.refreshMesh();
  const fresh = state.refreshMeshAfterWrite();
  assert.equal(signal.aborted, true);
  assert.equal(state.refreshMesh(), fresh);
  assert.equal(await poll, undefined);
  assert.equal((await fresh).event_cursor, 3);
  finish(snapshot(2, 'ready'));
  await setImmediate();
  assert.equal(fetch.mock.callCount(), 3);
  assert.equal(state.getState().mesh.event_cursor, 3);
  assert.equal(state.getState().nodes[0].adapters.length, 2);
  assert.equal(state.getState().nodes[0].adapters[0].probe_status, 'not_installed');
  assert.equal(state.getState().selection.adapter, 'codex');
  assert.equal(state.getState().meshLoading, false);
});

test('a non-cooperative mesh read times out, permits reconnect and cannot overwrite its successor', async ctx => {
  const state = await loadState(ctx);
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  let late, signal;
  const fetch = ctx.mock.method(globalThis, 'fetch', async () => Response.json({ event_cursor: 2 }));
  fetch.mock.mockImplementationOnce((_, init) => new Promise(resolve => { late = resolve; signal = init.signal; }));
  const pending = state.refreshMesh();
  assert.equal(state.MESH_TIMEOUT_MS, 30_000);
  ctx.mock.timers.tick(30_000);
  assert.equal(await pending, undefined);
  assert.equal(signal.aborted, true);
  assert.equal(state.getState().meshLoading, false);
  assert.equal(state.getState().meshError, i18n.t('meshTimeout'));
  assert.equal((await state.refreshMesh()).event_cursor, 2);
  late(Response.json({ event_cursor: 1 }));
  await setImmediate();
  assert.equal(state.getState().mesh.event_cursor, 2);
  assert.equal(state.getState().meshError, '');
});

test('mode change aborts the old mesh and resets loading before the new snapshot', async ctx => {
  const state = await loadState(ctx);
  let demo = false, signal;
  const fetch = ctx.mock.method(globalThis, 'fetch', async path => {
    if (path === '/api/demo/toggle') return Response.json({ enabled: demo = true });
    return Response.json({ demo_mode: demo, nodes: demo ? [] : [missing, { id: 'peer', adapters: ['codex'] }] });
  });
  await state.refreshMesh();
  assert.equal(state.getState().selection.node, 'peer');
  fetch.mock.mockImplementationOnce((_, init) => new Promise(() => { signal = init.signal; }));
  const old = state.refreshMesh();
  const change = state.changeDemo();
  assert.equal(signal.aborted, true);
  assert.equal(state.getState().meshLoading, false);
  assert.equal(await old, undefined);
  await change;
  assert.equal(state.getState().demo, true);
  assert.equal(state.getState().epoch, 1);
  assert.equal((await state.refreshMesh()).demo_mode, true);
  assert.equal(state.getState().meshError, '');
});

test('both the demo read and its recovery read have a deadline', async ctx => {
  const state = await loadState(ctx);
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  const reads = [];
  const fetch = ctx.mock.method(globalThis, 'fetch', (path, { signal }) => {
    if (path === '/api/demo/toggle') return Promise.resolve(Response.json({ enabled: true }));
    reads.push(signal);
    return new Promise(() => {});
  });
  fetch.mock.mockImplementationOnce(async () => Response.json({ nodes: [] }));
  await state.refreshMesh();
  const change = state.changeDemo();
  for (let i = 0; i < 2; i++) {
    await setImmediate();
    assert.equal(reads.length, i + 1);
    ctx.mock.timers.tick(state.MESH_TIMEOUT_MS);
    assert.equal(reads[i].aborted, true);
  }
  await change;
  assert.equal(state.getState().modeError, i18n.t('meshTimeout'));
  assert.equal(state.getState().switching, false);
});

test('registered presets are not installed CLIs; id-only snapshots remain usable', async () => {
  const { isAvailableAgent, availableLocalAgents, countAvailableAgents, hasAvailableAgents } =
    await import(await moduleUrl('onboarding.ts'));
  for (const size of [3, 13]) {
    const node = { adapters: missing.adapters.slice(0, size) };
    assert.deepEqual(availableLocalAgents(node), []);
    assert.equal(countAvailableAgents(node), 0);
    assert.equal(hasAvailableAgents(node), false);
  }
  assert.equal(countAvailableAgents(undefined), 0);
  for (const probe_status of ['ready', 'needs_login', 'unverified', undefined]) {
    assert.equal(isAvailableAgent({ probe_status, online: true }), true);
    assert.equal(isAvailableAgent({ probe_status, online: false }), false);
  }
  for (const probe_status of ['not_installed', 'error']) assert.equal(isAvailableAgent({ probe_status, online: true }), false);
  assert.equal(countAvailableAgents({ adapters: [...missing.adapters, { id: 'legacy' }] }), 1);
  const view = await source('views/OnboardingModal.tsx');
  assert.match(view, /availableLocalAgents\(local\)[\s\S]*agents\.map[\s\S]*noLocalAgents[\s\S]*<button type="button" class="onboarding-inline-btn" onClick=\{\(\) => \{\s*onPause\(\);\s*location\.hash = '#settings\/agents';\s*\}\}>\{t\('setupAgentsNow'\)\}/);
});

test('zero CLI projects no Agent cards or edges in mobile, classic and polar graphs or fleet counts', async () => {
  const { agentDensityMode, fleetNodeSummary } = await import(fleetSeatsUrl);
  const { meshGraph } = await import(await moduleUrl('meshGraph.ts', {
    './state': data('export const nodeIsOnline = n => n.online;'), './types': typesUrl,
    './topologyData': data('export const availability = () => "", cardId = (n,a) => n.id + "/" + a.id;'),
  }));
  for (const count of [3, 13]) {
    const local = { ...missing, name: 'local', adapters: missing.adapters.slice(0, count) };
    assert.equal(fleetNodeSummary(local), i18n.t('agentTotal', { count: 0 }));
    assert.equal(agentDensityMode({ ...local, compute: {} }), 'compute-only');
    for (const [mobile, polar] of [[true, false], [false, false], [false, true]]) {
      const remotes = polar ? ['a', 'b'].map(id => ({ ...local, id })) : [];
      const data = { local, remotes, running: () => false };
      const graph = meshGraph(data, mobile);
      assert.equal(graph.polar, polar);
      assert.ok(graph.nodes.every(n => !n.agent && !n.cardId));
      assert.ok(graph.edges.every(e => graph.by[e.a] && graph.by[e.b]));
      const mixed = { ...local, adapters: [...local.adapters, { id: 'codex' }] };
      const visible = meshGraph({ ...data, local: mixed }, mobile).nodes.filter(n => n.agent);
      assert.deepEqual(visible.map(n => n.cardId), ['local/codex']);
      assert.equal(fleetNodeSummary(mixed), i18n.t('agentTotal', { count: 1 }));
      assert.equal(local.adapters.length, count);
    }
  }
});

const walk = v => Array.isArray(v) ? v.flatMap(walk) : v?.props ? [v, ...walk(v.props.children)] : [];
const viewImports = {
  '../api': apiUrl, './setupApi': await moduleUrl('views/setupApi.ts', { '../api': apiUrl }),
  'preact/jsx-runtime': data('export const jsx = (type, props) => ({ type, props }), jsxs = jsx, Fragment = "fragment";'),
  '../ui': data('export const Modal = "modal", NodeIcon = "icon", Notice = "notice";'),
  '../RefreshButton': data('export const RefreshButton = "button";'),
  '../openIcons': await openIconsUrl(),
};

test('first-run actions return to the same step, pause on settings navigation and only finish explicitly', async ctx => {
  locationFor(ctx);
  const window = new EventTarget();
  const storage = {};
  for (const name of ['localStorage', 'sessionStorage']) {
    const original = Object.getOwnPropertyDescriptor(globalThis, name);
    ctx.after(() => original ? Object.defineProperty(globalThis, name, original) : delete globalThis[name]);
    const items = storage[name] = new Map();
    Object.defineProperty(globalThis, name, { configurable: true, value: {
      getItem: key => items.get(key), setItem: (key, value) => items.set(key, value), removeItem: key => items.delete(key),
    } });
  }
  const { hasCompletedOnboarding, loadOnboardingProgress } = await import(await moduleUrl('onboarding.ts'));
  const { default: Onboarding } = await import(await moduleUrl('views/OnboardingModal.tsx', {
    ...viewImports, '../types': typesUrl,
    '../hud': data('export const Emblem = "emblem";'),
    '../icons': data('export const Check = "check";'),
    '../native': data('export const isNative = () => false, post = () => {};'),
    '../state': data('export const useStore = select => select({ nodes: [], theme: { preset: "dark", sprite_enabled: true } });'),
    '../updatePreferences': data('export const autoCheckUpdates = () => true, saveAutoCheckUpdates = () => true;'),
    'preact/hooks': data('export const useState = v => [typeof v === "function" ? v() : v, () => {}], useEffect = () => {};'),
  }, src => src.replace("import './onboarding.css';", '')));
  const { default: AddCompute } = await import(await moduleUrl('views/AddComputeModal.tsx', viewImports));
  // Run the shell's actual callbacks, banner and dialog gates without mounting unrelated network effects.
  const { render } = await import(await moduleUrl('App.tsx', { ...viewImports, './types': typesUrl }, src => `
    import { t } from './i18n';
    import { tabFromHash } from './types';
    ${src.slice(src.indexOf('import { clearOnboardingCompleted'), src.indexOf("import './style.css'"))}
    const OnboardingModal = 'tour', AddComputeModal = 'compute', PairModal = 'pair', ColabModal = 'colab';
    export function render(useState, useEffect, window, localSetup, inbox, document) {
      const tab = tabFromHash(location.hash), ready = true, demo = false, switching = false;
      const themeBusy = false, chooseTheme = () => {};
      ${src.slice(src.indexOf('const [dialog, setDialog]'), src.indexOf('const preset ='))}
      ${src.slice(src.indexOf('const onKeyDown ='), src.indexOf("window.addEventListener('keydown', onKeyDown)"))}
      return { setupActions, openSettings, onKeyDown, tree: <>
        ${src.slice(src.indexOf('{canAdd && !onboarded'), src.indexOf('{waiting &&'))}
        ${src.slice(src.indexOf('{canAdd && <>'), src.lastIndexOf('</div>;'))}
      </> };
    }`));
  const slots = [], cleanups = [];
  let cursor;
  function useState(initial) {
    const i = cursor++;
    if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial;
    return [slots[i], next => { slots[i] = typeof next === 'function' ? next(slots[i]) : next; }];
  }
  function draw(local = true, inbox = false, inTour = true) {
    cleanups.splice(0).forEach(cleanup => cleanup?.());
    cursor = 0;
    const modal = { querySelector: selector => selector === '.onboarding' && inTour };
    const shell = render(useState, fn => cleanups.push(fn()), window, local, inbox, { querySelector: () => modal });
    const nodes = walk(shell.tree);
    const props = type => nodes.find(n => n.type === type)?.props;
    const tour = props('tour') && Onboarding(props('tour'));
    const banner = nodes.find(n => n.props.class?.includes('onboarding-banner'));
    const all = walk([tour, banner, props('compute') && AddCompute(props('compute'))]);
    const steps = all.filter(n => n.type === 'button' && n.props.class === 'onboarding-step');
    const click = key => {
      const button = all.find(n => n.type === 'button' && walk(n).some(c => c.props.children === i18n.t(key)));
      assert.ok(button, key);
      button.props.onClick();
    };
    return { ...shell, props, tour, banner, steps, click };
  }
  const atStep = step => {
    const { steps, banner } = draw();
    assert.equal(banner, undefined);
    assert.equal(steps.length, 3);
    assert.deepEqual(steps.map(n => n.props['aria-current']), [0, 1, 2].map(i => step === i ? 'step' : undefined));
    assert.equal(hasCompletedOnboarding(), false);
  };
  const paused = step => {
    const { tour, banner } = draw();
    assert.equal(tour, null);
    assert.equal(walk(banner).find(n => n.type === 'strong').props.children, i18n.t('onboardingPaused', { step: step + 1 }));
    assert.equal(hasCompletedOnboarding(), false);
  };
  atStep(0);
  draw().click('next');
  atStep(1);
  draw().click('setupAgentsNow');
  assert.equal(location.hash, '#settings/agents');
  paused(1);
  draw().click('resumeOnboarding');
  atStep(1);
  for (const [action, type] of [['onAddCompute', 'compute'], ['onOpenPair', 'pair']]) {
    for (const colab of [false, true]) {
      draw().setupActions[action]();
      assert.equal(draw().tour, null);
      if (colab) draw().props(type).onOpenColab();
      draw().props(colab ? 'colab' : type).close();
      atStep(1);
    }
  }
  draw().setupActions.onAddCompute();
  draw().click('loadCompute');
  assert.equal(location.hash, '#settings/extensions');
  paused(1);
  assert.equal(draw(false).banner, undefined);
  assert.equal(draw(true, true).banner, undefined);
  draw().setupActions.onOpenPair();
  assert.equal(draw().banner, undefined);
  draw().props('pair').close();
  location.hash = '#topology';
  slots.length = 0; // Tab reload with a paused second step.
  paused(1);
  draw().click('resumeOnboarding');
  atStep(1);
  draw().steps[2].props.onClick();
  for (const hash of ['#settings', '#settings/compute', '#settings/agents', '#settings/extensions']) {
    location.hash = hash;
    window.dispatchEvent(new Event('hashchange'));
    paused(2);
    draw().click('resumeOnboarding');
    atStep(2);
  }
  draw().steps[0].props.onClick();
  draw().steps[1].props.onClick();
  draw().setupActions.onAddPeripheral(); // Already at the same hash, so no hashchange.
  paused(1);
  draw().click('dismissOnboarding');
  assert.equal(draw().props('tour'), undefined);
  assert.equal(hasCompletedOnboarding(), true);
  assert.equal(storage.sessionStorage.size, 0);
  for (const action of ['skipSetup', 'close', 'finish']) {
    draw().setupActions.onReopenOnboarding();
    atStep(0);
    assert.equal(storage.localStorage.size, 0);
    if (action === 'finish') draw().steps[2].props.onClick();
    if (action === 'close') draw().tour.props.close();
    else draw().click(action);
    assert.equal(hasCompletedOnboarding(), true);
  }
  draw().setupActions.onReopenOnboarding();
  draw().click('next');
  const shortcut = { ctrlKey: true, key: ',', preventDefault: ctx.mock.fn() };
  draw(true, false, false).onKeyDown(shortcut); // Other dialogs retain the keyboard guard.
  assert.equal(shortcut.preventDefault.mock.callCount(), 0);
  draw().onKeyDown(shortcut);
  assert.equal(shortcut.preventDefault.mock.callCount(), 1);
  assert.equal(location.hash, '#settings');
  paused(1);
  const key = storage.sessionStorage.keys().next().value;
  for (const raw of ['{', 'null', '{"step":99,"paused":"false"}']) {
    storage.sessionStorage.set(key, raw);
    assert.deepEqual(loadOnboardingProgress(false), { step: 0, paused: false });
  }
  for (const name of ['localStorage', 'sessionStorage'])
    Object.defineProperty(globalThis, name, { configurable: true, get() { throw new Error('blocked'); } });
  slots.length = 0;
  paused(0); // First load directly on Settings, with both stores unavailable.
  draw().click('resumeOnboarding');
  draw().click('next');
  draw().setupActions.onAddCompute();
  draw().click('loadCompute');
  paused(1);
  draw().click('resumeOnboarding');
  atStep(1);
});

test('SetupPanel ACP add/remove, rescan and extension changes supersede pre-write Mesh polls without SSE', async ctx => {
  const url = await stateUrl(ctx);
  const store = await import(url);
  const hooks = data('const slots = []; let pos = 0, cleanup;' +
    'export const reset = () => { pos = 0; }, useEffect = f => cleanup ??= f();' +
    'export function useState(v) { const i = pos++; if (!(i in slots)) slots[i] = v; return [slots[i], next => { slots[i] = next; }]; }');
  const { reset } = await import(hooks);
  const { SetupPanel } = await import(await moduleUrl('views/SetupPanel.tsx', {
    ...viewImports, '../state': url, '../types': typesUrl, 'preact/hooks': hooks,
    'preact/compat': data('export const lazy = () => null, Suspense = "suspense";'),
    '../agentDescription': data('export const describedAdapters = [], defaultAgentDescription = () => "";'),
  }));
  const render = (section = 'agents') => { reset(); return walk(SetupPanel({ ready: true, demo: false, section })); };
  let adapters = [], dirs = [];
  const snapshot = () => Response.json({ nodes: [{ id: 'local', transport: 'loopback', adapters }] });
  const ids = () => store.getState().nodes[0].adapters.map(a => a.id);
  const fetch = ctx.mock.method(globalThis, 'fetch', async (path, init) => {
    if (path === '/api/mesh/state') return snapshot();
    if (path === '/api/extensions') return Response.json([]);
    if (path === '/api/setup/custom-acp') {
      const { action, id, display_name } = JSON.parse(init.body);
      adapters = action === 'add' ? [{ id, display_name }] : adapters.filter(a => a.id !== id);
    } else if (path === '/api/setup/ext-dirs') {
      const entry = JSON.parse(init.body);
      dirs = entry.action === 'add' ? [entry.path] : [];
    } else assert.ok(['/api/setup/state', '/api/setup/rescan'].includes(path));
    return Response.json({ diagnostics: [], custom_acp: adapters, ext_dirs: dirs, extensions: { hub: [], node: [] } });
  });
  await store.refreshMesh();
  render();
  await setImmediate();
  async function mutate(action, expected) {
    const stale = snapshot();
    let finish;
    fetch.mock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    const poll = store.refreshMesh();
    action();
    await setImmediate();
    const afterWrite = ids();
    finish(stale);
    await setImmediate();
    assert.equal(await poll, undefined);
    assert.deepEqual(afterWrite, expected);
    assert.deepEqual(ids(), expected);
  }
  const add = section => render(section).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
  const remove = section => render(section).find(n => n.props.children === i18n.t('remove')).props.onClick();
  const values = ['custom', 'Custom', 'custom --acp'];
  render().filter(n => n.type === 'input').forEach((n, i) => n.props.onInput({ currentTarget: { value: values[i] } }));
  await mutate(() => add('agents'), ['custom']);
  await mutate(() => remove('agents'), []);
  await mutate(() => render().find(n => n.type === 'button' && n.props.children.at(-1) === i18n.t('rescan')).props.onClick(), []);
  render('extensions').find(n => n.type === 'input').props.onInput({ currentTarget: { value: 'example' } });
  await mutate(() => add('extensions'), []);
  await mutate(() => remove('extensions'), []);
});

const pair = await import(await moduleUrl('views/PairModal.tsx', {
  ...viewImports,
  'preact/hooks': data('export const useId = () => "pair";'),
  '../kit': data('export const useState = v => globalThis.pairTest.state(v), useRef = () => globalThis.pairTest.ref, useEffect = () => {}, useLayoutEffect = f => globalThis.pairTest.cleanup ??= f();'),
  '../state': data('export const getState = () => globalThis.pairTest, useStore = f => f(getState()), beginWrite = () => getState().end, refreshMeshAfterWrite = signal => getState().refresh(signal), subscribePeerPaired = () => {};'),
}, src => src.replace("import './pair.css';", '') + '\nexport { PairDialog, isLanPeer, pairError, handshakeStage };'));

test('LAN guidance excludes both tailnets and loopbacks; errors and status reflect the handshake', async () => {
  for (const ip of ['192.168.1.8', '10.0.0.2', '172.31.1.4', '169.254.1.4', 'fd00::2', 'fe80::1'])
    assert.equal(pair.isLanPeer(ip), true, ip);
  for (const ip of ['100.64.0.1', '100.127.255.255', '127.1.2.3', '::1', '0:0:0:0:0:0:0:1', 'FD7A:115C:A1E0::1'])
    assert.equal(pair.isLanPeer(ip), false, ip);
  const { ApiError } = await import(apiUrl);
  for (const [code, key] of Object.entries({ optional_crypto_required: 'pairCryptoRequired',
    encryption_required: 'pairEncryptionRequired', node_already_paired: 'pairAlreadySaved', tailscale_unavailable: 'noTailscale' })) {
    assert.equal(pair.pairError(new ApiError(409, 'raw', code)), i18n.t(key));
    assert.equal(pair.pairError(code), i18n.t(key));
  }
  for (const handshake_status of ['saved', 'handshaking', 'connected', 'failed']) {
    assert.equal(pair.handshakeStage({ handshake_status }, { online: true }), handshake_status);
    assert.equal(pair.handshakeStage({}, { handshake_status }), handshake_status);
  }
  assert.equal(pair.handshakeStage({ transport: 'lan' }, { online: false }), 'saved');
  assert.equal(pair.handshakeStage({ handshake_status: 'failed' }, { handshake_status: 'connected' }), 'failed');
  assert.equal(pair.handshakeStage({ handshake_status: 'failed' }, { online: true }, true), 'connected');
  assert.equal(pair.handshakeStage({ transport: 'tailscale' }, { online: true }), 'connected');
  assert.equal(pair.handshakeStage({ handshake_status: 'connected' }), 'saved');
  assert.equal(pair.handshakeStage({ handshake_status: 'connected' }, { online: false }), 'saved');
});

function pairFixture(ctx, read) {
  let position = 0;
  const hooks = [];
  const fixture = globalThis.pairTest = {
    epoch: 0, mesh: {}, ref: {}, refresh: ctx.mock.fn(read), end: ctx.mock.fn(), writes: 0,
    state(initial) {
      const i = position++;
      if (!(i in hooks)) hooks[i] = initial;
      return [hooks[i], v => { fixture.writes++; hooks[i] = v; }];
    },
  };
  ctx.after(() => { delete globalThis.pairTest; });
  const props = { peer: { name: 'peer', ip: '10.1.1.1', port: 18090 }, discovery: {}, success: ctx.mock.fn() };
  function render() { position = 0; return walk(pair.PairDialog(props)); }
  const submit = () => render().find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
  const refresh = () => render().find(n => n.props.children === i18n.t('refresh')).props.onClick();
  render().find(n => n.props.class === 'pair-code').props.onInput({ currentTarget: { value: '123456' } });
  return { fixture, props, render, submit, refresh };
}

const receipt = { paired: true, transport: 'lan', peer: { id: 'desk', tailscale_ip: '10.1.1.1', port: 18090 } };

test('the requested direction is explicit, double submission is ignored, and a failed request can retry', async ctx => {
  locationFor(ctx);
  const { props, render, fixture } = pairFixture(ctx, async () => ({ nodes: [] }));
  const confirm = () => render().find(n => n.props.type === 'submit').props.children;
  assert.equal(confirm(), i18n.t('confirmPair'));
  Object.assign(props, { localSetup: true, peer: { name: 'peer', ip: '100.64.0.2', port: 18090 } });
  assert.equal(confirm(), i18n.t('confirmMutualPair'));
  const requests = [];
  ctx.mock.method(globalThis, 'fetch', async (_, init) => {
    requests.push(JSON.parse(init.body).mutual);
    return Response.json({ error: 'fixture' }, { status: 409 });
  });
  const send = () => {
    const form = render().find(n => n.type === 'form').props;
    form.onSubmit({ preventDefault() {} });
    form.onSubmit({ preventDefault() {} });
  };
  send(); await setImmediate();
  assert.deepEqual(requests, [true]);
  render().find(n => n.props.type === 'checkbox').props.onChange({ currentTarget: { checked: false } });
  assert.equal(confirm(), i18n.t('confirmPair'));
  send(); await setImmediate();
  assert.deepEqual(requests, [true, false]);
  assert.equal(fixture.end.mock.callCount(), 2);
  assert.equal(props.success.mock.callCount(), 0);
});

test('LAN submit is gated; saving does not announce success until a refresh confirms the same node', async ctx => {
  locationFor(ctx);
  let resolveMesh;
  const { fixture, props, render, submit, refresh } = pairFixture(ctx, () => new Promise(resolve => { resolveMesh = resolve; }));
  const fetch = ctx.mock.method(globalThis, 'fetch', async () => Response.json(receipt));
  assert.match(render().find(n => n.type === 'notice').props.children, /AEAD v2/);
  for (const source of [props.discovery, fixture.mesh]) {
    source.crypto_available = false;
    assert.match(render().find(n => n.type === 'notice').props.children, /hyperade\[crypto\].*cryptography/);
    assert.equal(render().find(n => n.props.type === 'submit').props.disabled, true);
    submit();
    assert.equal(fetch.mock.callCount(), 0);
    delete source.crypto_available;
  }
  submit();
  await setImmediate();
  assert.match(JSON.stringify(render()), /配对已保存.*握手中/);
  resolveMesh({ nodes: [{ id: 'other', online: true }, { ...receipt.peer, online: false }] });
  await setImmediate();
  assert.equal(props.success.mock.callCount(), 0);
  assert.match(JSON.stringify(render()), /AEAD v2/);
  refresh();
  resolveMesh({ nodes: [{ ...receipt.peer, handshake_status: 'failed', handshake_error: 'encryption_required' }] });
  await setImmediate();
  assert.equal(props.success.mock.callCount(), 0);
  assert.equal(render().find(n => n.type === 'notice').props.children, i18n.t('pairEncryptionRequired'));
  refresh();
  resolveMesh({ nodes: [{ ...receipt.peer, online: true }] });
  await setImmediate();
  assert.equal(props.success.mock.callCount(), 1);
  assert.deepEqual(props.success.mock.calls[0].arguments, [receipt]);
  assert.equal(fetch.mock.callCount(), 1);
});

test('an online endpoint cannot confirm pairing without a target ID', async ctx => {
  locationFor(ctx);
  const { props, render, submit } = pairFixture(ctx, async () => ({ nodes: [{ ...receipt.peer, online: true }] }));
  ctx.mock.method(globalThis, 'fetch', async () => Response.json({ paired: true, handshake_status: 'connected' }));
  submit();
  await setImmediate();
  assert.equal(props.success.mock.callCount(), 0);
  assert.doesNotMatch(JSON.stringify(render()), /已连接/);
});

test('a same-ID registration can confirm a normalized IPv6 endpoint, but another registration cannot', async ctx => {
  locationFor(ctx);
  const registered = { id: 'other', tailscale_ip: '[fd00::1]', port: 18090 };
  const { props, render, submit, refresh } = pairFixture(ctx, async () => ({
    nodes: [{ id: 'desk', online: true }], peers: [registered],
  }));
  Object.assign(props.peer, { id: 'desk', ip: 'FD00:0:0:0:0:0:0:1' });
  ctx.mock.method(globalThis, 'fetch', async () => Response.json({ paired: true }));
  submit();
  await setImmediate();
  assert.equal(props.success.mock.callCount(), 0);
  assert.doesNotMatch(JSON.stringify(render()), /已连接/);
  registered.id = 'desk';
  refresh();
  await setImmediate();
  assert.equal(props.success.mock.callCount(), 1);
});

test('re-pair cannot reuse online status before the POST or confirm a different endpoint', async ctx => {
  const state = await loadState(ctx);
  const { fixture, props, submit, refresh, render } = pairFixture(ctx, state.refreshMeshAfterWrite);
  let finishOld, finishPair, finishNew;
  const node = { id: 'desk', tailscale_ip: props.peer.ip, port: props.peer.port, online: true };
  const fetch = ctx.mock.method(globalThis, 'fetch', path => new Promise(resolve => {
    if (path === '/api/mesh/pair') finishPair = resolve;
    else if (!finishOld) finishOld = resolve;
    else finishNew = resolve;
  }));
  const old = state.refreshMesh();
  submit();
  assert.equal(fixture.refresh.mock.callCount(), 0);
  finishPair(Response.json({ ...receipt, handshake_status: 'connected' }));
  await setImmediate();
  assert.equal(fetch.mock.callCount(), 3);
  assert.doesNotMatch(JSON.stringify(render()), /已连接/);
  finishOld(Response.json({ nodes: [node] }));
  assert.equal(await old, undefined);
  for (const mismatch of [{ online: false }, { port: 18091 }, { tailscale_ip: '10.1.1.2' }, { id: 'other' },
    { tailscale_ip: undefined }, { port: undefined }, { id: undefined }]) {
    finishNew(Response.json({ nodes: [{ ...node, ...mismatch }] }));
    await setImmediate();
    assert.equal(props.success.mock.callCount(), 0);
    assert.doesNotMatch(JSON.stringify(render()), /已连接/);
    refresh();
  }
  for (const conflict of [{ port: 18091 }, { tailscale_ip: '10.1.1.2' }]) {
    finishNew(Response.json({ nodes: [node], peers: [{ ...node, ...conflict }] }));
    await setImmediate();
    assert.equal(props.success.mock.callCount(), 0);
    refresh();
  }
  finishNew(Response.json({ nodes: [node] }));
  await setImmediate();
  assert.equal(props.success.mock.callCount(), 1);
});

test('unmount during pair POST releases the write without state changes, reads or success', async ctx => {
  locationFor(ctx);
  const { fixture, props, submit } = pairFixture(ctx, async () => ({ nodes: [{ id: 'desk', online: true }] }));
  let finish;
  ctx.mock.method(globalThis, 'fetch', () => new Promise(resolve => { finish = resolve; }));
  submit();
  fixture.cleanup();
  const writes = fixture.writes;
  finish(Response.json(receipt));
  await setImmediate();
  assert.equal(fixture.end.mock.callCount(), 1);
  assert.equal(fixture.writes, writes);
  assert.equal(fixture.refresh.mock.callCount(), 0);
  assert.equal(props.success.mock.callCount(), 0);
});

test('native recovery covers pending navigation and replaces content without activating hidden windows', async () => {
  const shell = await readFile(new URL('../../desktop-shell-win/ShellWindow.cs', import.meta.url), 'utf8');
  assert.match(shell, /WatchRender\(ct\);\s*core\.Navigate\(/);
  assert.match(shell, /Task\.Delay\(TimeSpan\.FromSeconds\(12\), ct\)[\s\S]+ShowRecovery\(ct,/);
  assert.match(shell, /if \(rendered == "true"\) \{ EndRender\(\); return; \}/);
  const recovery = shell.slice(shell.indexOf('private void ShowRecovery'), shell.indexOf('private async Task InitializeBrowser'));
  assert.match(recovery, /Dispatcher\.BeginInvoke[\s\S]+if \(ct\.IsCancellationRequested\) return;[\s\S]+content\.Children\.Add\(new Border/);
  assert.doesNotMatch(recovery, /ActivateShell\(|SetForegroundWindow\(|\bShow\(/);
});

test('first-run dictionaries stay bilingual and views have no left accent', async () => {
  for (const [scope, keys] of Object.entries({
    modals: ['computeCardHint', 'pairCardHint'], shell: ['onboardingPaused', 'resumeOnboarding', 'dismissOnboarding'],
    settings: ['reopenOnboarding'],
  })) {
    const messages = async lang => (await import(new URL('../src/i18n/' + scope + '/' + lang + '.ts', import.meta.url))).default;
    const zh = await messages('zh-CN'), en = await messages('en');
    assert.deepEqual(Object.keys(zh).sort(), Object.keys(en).sort());
    for (const key of keys) {
      assert.ok(zh[key]?.trim() && en[key]?.trim(), key);
      assert.notEqual(zh[key], en[key]);
      assert.deepEqual(zh[key].match(/\{\w+\}/g), en[key].match(/\{\w+\}/g));
    }
  }
  for (const view of ['views/OnboardingModal', 'views/PairModal', 'views/CommanderView', 'DesktopBoard', 'MobileHome'])
    assert.doesNotMatch(await source(view + '.tsx'), /border(?:-left|-inline-start|Left)\s*:/i);
});
