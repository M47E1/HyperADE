import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, fleetSeatsUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const jsx = import.meta.resolve('preact/jsx-runtime');
const hooksUrl = data(`
  let slots, index, uidCounter = 0;
  export function fixture(ctx, render) {
    const state = [];
    const unmount = () => {
      for (const item of state) {
        if (item && typeof item === 'object' && 'cleanup' in item) { item.cleanup?.(); item.cleanup = undefined; }
      }
    };
    ctx.after(unmount);
    const run = () => { slots = state; index = 0; return render(); };
    run.unmount = unmount;
    return run;
  }
  export function useState(initial) {
    const i = index++, state = slots;
    if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial;
    return [state[i], next => { state[i] = typeof next === 'function' ? next(state[i]) : next; }];
  }
  export const useRef = current => useState({ current })[0];
  export const useId = () => useState(() => 'u' + (++uidCounter))[0];
  export function useMemo(create, deps) {
    const i = index++, old = slots[i];
    if (!old || !deps || deps.some((d, j) => d !== old.deps[j])) slots[i] = { deps, value: create() };
    return slots[i].value;
  }
  export const useCallback = (fn, deps) => useMemo(() => fn, deps);
  export function useEffect(fn, deps) {
    const i = index, prev = slots[i];
    useMemo(() => { prev?.cleanup?.(); return fn(); }, deps);
    slots[i].cleanup = slots[i].value;
  }
  export const useLayoutEffect = useEffect;
`);
const { fixture } = await import(hooksUrl);

const stateUrl = data(`
  export const refreshMeshAfterWrite = async () => {};
  const blank = { approvals: [], artifacts: [], revision: 0 };
  const defaultNodes = () => [{ id: 'desk', name: 'Desk', online: true, adapters: [{ id: 'codex' }, { id: 'other' }] }];
  const state = {
    tab: 'commander', epoch: 1, demo: false, recovery: 0, pendingApprovals: 0,
    mesh: { local_setup: true }, extensions: [], extensionsError: '', extensionsLoading: false,
    selection: { node: 'desk', adapter: 'codex', workspace: '', thread: '' },
    nodes: defaultNodes(), threads: new Map(), busy: new Map(), running: new Map(),
  };
  export const log = { refreshes: 0, receipts: [], selections: [], controls: [] };
  const listeners = new Set();
  export const subscribeState = fn => { listeners.add(fn); return () => listeners.delete(fn); };
  export function patchState(patch) {
    Object.assign(state, patch);
    for (const fn of [...listeners]) fn();
  }
  export function resetState(overrides = {}) {
    state.tab = 'commander'; state.epoch = 1; state.demo = false; state.recovery = 0;
    state.pendingApprovals = 0; state.mesh = { local_setup: true };
    state.extensions = []; state.extensionsError = ''; state.extensionsLoading = false;
    state.selection = { node: 'desk', adapter: 'codex', workspace: '', thread: '' };
    state.nodes = defaultNodes(); state.threads = new Map(); state.busy = new Map(); state.running = new Map();
    Object.assign(state, overrides);
    log.refreshes = 0; log.receipts.length = 0; log.selections.length = 0; log.controls.length = 0;
  }
  export const getState = () => state;
  export const useStore = select => select(state);
  export const refreshExtensions = async () => { log.refreshes++; };
  export const nodeIsOnline = n => n.online !== false;
  export const selectCommander = next => { log.selections.push(next); state.selection = { ...state.selection, ...next }; };
  export const saveDetail = () => {};
  export const beginWrite = () => () => {};
  export const eventVersion = () => 1;
  export const threadKey = (target, id) => JSON.stringify([target.node, target.adapter, id]);
  export const getThreadState = (s, key) => s.threads.get(key) ?? blank;
  export const observedRunning = (s, key) => Boolean(s.running.get(key));
  export const getListRevision = () => 0;
  export const getCommanderBusy = (s, target) => s.busy.get(JSON.stringify([target.node, target.adapter]));
  export const setCommanderBusy = (epoch, target, kind) => {
    if (epoch !== state.epoch) return;
    const k = JSON.stringify([target.node, target.adapter]);
    if (kind) state.busy.set(k, kind); else state.busy.delete(k);
  };
  export const saveReceipt = (target, receipt, prompt, requestId, readAt) => {
    log.receipts.push({ target, receipt, prompt, requestId, readAt });
    return receipt.thread_id;
  };
  export const observeThreadList = () => {};
  export const dismissApproval = () => {};
  export const controlSelectedTurn = async (target, id, action, text) => { log.controls.push({ target, id, action, text }); };
  export const refreshThread = async () => {};
`);
const mockState = await import(stateUrl);
const uiUrl = data('export const Modal = "dialog", Notice = "notice";');
const extApiUrl = await moduleUrl('extensionsApi.ts', { './api': apiUrl });
const extApi = await import(extApiUrl);
const cfgUrl = await moduleUrl('views/ExtensionConfigForm.tsx', {
  'preact/jsx-runtime': jsx, 'preact/hooks': hooksUrl, '../api': apiUrl, '../extensionsApi': extApiUrl, '../state': stateUrl, '../ui': uiUrl,
});
const { ExtensionConfigForm, buildConfigPayload } = await import(cfgUrl);
const buildUrl = await moduleUrl('views/BuildWithAgentModal.tsx', {
  'preact/jsx-runtime': jsx, 'preact/hooks': hooksUrl, '../extensionsApi': extApiUrl, '../state': stateUrl, '../ui': uiUrl,
});
const { BuildWithAgentModal } = await import(buildUrl);
const hubUrl = await moduleUrl('views/ExtensionsHub.tsx', {
  'preact/jsx-runtime': jsx, 'preact/hooks': hooksUrl, '../extensionsApi': extApiUrl, '../state': stateUrl, '../ui': uiUrl,
  '../openIcons': data('export const RefreshCw = "i";'),
  '../RefreshButton': data('export const RefreshButton = "button";'),
  './BuildWithAgentModal': data('export const BuildWithAgentModal = "build-modal";'),
  './ExtensionConfigForm': data('export const ExtensionConfigForm = "config-modal";'),
}, src => src.replace("import '../extensionsHub.css';", ''));
const { ExtensionsHub } = await import(hubUrl);

const opsUrl = await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl });
const hUrl = await moduleUrl('splitHelpers.ts');
const { AgentPane } = await import(await moduleUrl('views/CommanderView.tsx', {
  '../draftStore': await moduleUrl('draftStore.ts'),
  'preact/jsx-runtime': jsx, 'preact/hooks': hooksUrl,
  'preact/compat': data('export const lazy = () => "lazy", memo = f => f, Suspense = ({ children }) => children;'),
  '../api': apiUrl, '../cooldown': await moduleUrl('cooldown.ts'), '../commanderOpsApi': opsUrl, '../routeApi': routeApiUrl, '../state': stateUrl, '../types': typesUrl,
  '../ui': uiUrl, '../uiCore': data('export const Notice = "notice", PairModal = "lazy", ColabModal = "lazy";'),
  '../handoff': data('export const subscribeHandoffs = () => () => {}, takeHandoffs = () => [];'),
  '../extensionsApi': extApiUrl,
  '../icons': data('export const Sparkles = "i", Square = "i", X = "i";'),
  '../IconsExtra': data('export const ArrowLeftRight="i",ChevronDown="i",Network="i",Plus="i",Route="i";'),
  '../openIcons': data('export const ArrowLeft="i",ArrowUp="i",ChevronRight="i",Clock="i",FolderKanban="i",Paperclip="i",RefreshCw="i",Save="i",Search="i";'),
  '../Art': data('export const Art = "i";'),
  '../extensions': data('export const ExtensionHost = "div";'),
  '../fleetSeats': fleetSeatsUrl,
  '../SegmentedSwitch': data('export const SegmentedSwitch = ({ children }) => children;'),
  '../RefreshButton': data('export const RefreshButton = "button";'),
  '../kit': data('export const useMedia = () => false;'),
  '../ReplyArtifacts': data('export const Artifacts = "div", useArtifactPreview = () => ({ open: () => {}, close: () => {}, modal: null });'),
  './MessageBlocks': data('export const checkpointSeq = () => undefined, finalProjection = () => false, MessageBlocks = "div", splitHistory = (m = []) => ({ earlier: [], tail: m }), turnMessages = t => t, TurnDiff = "div";'),
  '../splitHelpers': hUrl,
  './WorktreeBadge': data('export const isolationHint = () => "", useIsolation = () => [false, () => {}], useRepository = () => [{ git: false }, () => {}], WorktreeBadge = "div";'),
  './UsageBadge': data('export default "div";'),
}, src => src.replace('function AgentPane(', 'export function AgentPane(')
  .replace("import '../ops.css';", '')
  .replace("import '../replyReader.css';", '')
  .replace("import('../extensionsApi')", `import(${JSON.stringify(extApiUrl)})`)));

const SHA_A = 'a'.repeat(64);
const SHA_B = 'b'.repeat(64);
const SHA_C = 'c'.repeat(64);
const scanOk = (id, sha256, extra = {}) => ({
  id, name: id, version: '1.0.0', sha256, permissions_note: '', files: ['extension.json'], findings: [], ok: true, ...extra,
});
await i18n.setLocale('en');

function patchGlobal(ctx, key, value) {
  const saved = Object.getOwnPropertyDescriptor(globalThis, key);
  Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  ctx.after(() => (saved ? Object.defineProperty(globalThis, key, saved) : delete globalThis[key]));
}

function setupEnv(ctx, handler) {
  ctx.after(() => {
    extApi.resetPendingExtensionRefresh();
    extApi.consumeExtensionPrompt(-1);
  });
  const loc = { origin: 'http://127.0.0.1:18089', hash: '#settings/extensions' };
  patchGlobal(ctx, 'location', loc);
  const calls = [];
  ctx.mock.method(globalThis, 'fetch', async (url, init = {}) => {
    const method = init.method ?? 'GET';
    const body = typeof init.body === 'string' && init.body ? JSON.parse(init.body) : undefined;
    const entry = { url: String(url), method, body, rawBody: init.body, signal: init.signal };
    calls.push(entry);
    const out = handler ? await handler(entry, init) : {};
    if (out instanceof Response) return out;
    if (out && typeof out === 'object' && '__status' in out) {
      return Response.json(out.body, { status: out.__status });
    }
    return Response.json(out ?? {});
  });
  return { calls, loc };
}

function walk(tree, out = []) {
  if (!tree || typeof tree !== 'object') return out;
  if (Array.isArray(tree)) { for (const c of tree) walk(c, out); return out; }
  if ('type' in tree && 'props' in tree) {
    out.push(tree);
    if (typeof tree.type === 'function' && tree.type.name === 'FindingsList') {
      walk(tree.type(tree.props), out);
    } else {
      walk(tree.props.children, out);
    }
  }
  return out;
}
const find = (tree, type) => walk(tree).filter(n => n.type === type).map(n => n.props);
function textOf(node) {
  if (node == null || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(textOf).join('');
  if (typeof node === 'object' && 'type' in node && 'props' in node) {
    if (typeof node.type === 'function' && node.type.name === 'FindingsList') return textOf(node.type(node.props));
    return textOf(node.props.children);
  }
  return '';
}
const buttonText = (tree, label) => find(tree, 'button').find(b => textOf(b.children).trim() === label);
const deferred = () => { let resolve, reject; const promise = new Promise((r, j) => { resolve = r; reject = j; }); return { promise, resolve, reject }; };

test('failed slots retry versioned imports manually and online, without remounting healthy slots', async ctx => {
  mockState.resetState();
  const urls = [];
  let mounts = 0, cleanups = 0;
  patchGlobal(ctx, 'window', Object.assign(new EventTarget(), {
    async load(url) {
      urls.push(url);
      if (urls.length < 3) throw new TypeError('offline');
      return { mount() { mounts++; return () => { cleanups++; }; } };
    },
  }));
  const { ExtensionHost } = await import(await moduleUrl('extensions.tsx', {
    './state': stateUrl, './api': apiUrl, preact: import.meta.resolve('preact'),
    'preact/hooks': hooksUrl, 'preact/jsx-runtime': jsx,
  }, src => src.replace('import(/* @vite-ignore */ url)', 'window.load(url)')
    .replace('useRef<HTMLDivElement>(null)', 'useRef({ replaceChildren() {} })')));
  const ext = { id: 'sample', name: 'Sample', version: '1',
    ui: { entry: '/api/ext-assets/sample/ui/app.js', slots: [{ kind: 'nav_tab' }] } };
  const entry = ext.ui.entry + '?rev=1';
  const host = () => ExtensionHost({ kind: 'nav_tab', extensions: [structuredClone(ext)] }).props.children[0];
  const key = host().key;
  const render = fixture(ctx, () => {
    const boundary = host();
    assert.equal(boundary.key, key);
    const slot = boundary.props.children;
    return slot.type(slot.props);
  });
  render();
  await setImmediate();
  const alert = render();
  assert.equal(alert.props.role, 'alert');
  buttonText(alert, i18n.t('retry')).onClick();
  render();
  await setImmediate();
  assert.equal(render().props.role, 'alert');
  window.dispatchEvent(new Event('online'));
  render();
  await setImmediate();
  assert.equal(render().props.class, 'extension-slot');
  window.dispatchEvent(new Event('online'));
  render();
  await setImmediate();
  assert.deepEqual(urls, [entry, entry + '&retry=1', entry + '&retry=2']);
  assert.equal(mounts, 1);
  assert.equal(cleanups, 0);
  render.unmount();
  assert.equal(cleanups, 1);
  window.load = async () => ({ mount() { throw new Error('mount error'); } });
  const failed = fixture(ctx, () => {
    const slot = host().props.children;
    return slot.type(slot.props);
  });
  failed();
  await setImmediate();
  assert.throws(failed, /mount error/);
  failed.unmount();
});

test('manual Hub retry bypasses cooldown and shares session recovery, timeout and extension refresh', async ctx => {
  mockState.resetState();
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  patchGlobal(ctx, 'window', Object.assign(new EventTarget(), { setTimeout, clearTimeout }));
  const native = data('export const sent = [], post = action => sent.push(action);');
  const { sent } = await import(native);
  const { recoverSession } = await import(apiUrl);
  const { default: HubConnection } = await import(await moduleUrl('views/HubConnection.tsx', {
    'preact/hooks': hooksUrl, 'preact/jsx-runtime': jsx, '../api': apiUrl, '../native': native,
    '../icons': await moduleUrl('icons.tsx', { 'preact/jsx-runtime': jsx }),
    '../hud': await moduleUrl('hud.tsx', { 'preact/jsx-runtime': jsx }),
    '../state': data(`export * from '${stateUrl}'; import { patchState } from '${stateUrl}';
      export const setHubStatus = hubStatus => patchState({ hubStatus }), refreshMesh = () => {}, refreshTheme = () => {};
      export const monitorHub = () => {};
      setHubStatus('connected');`),
  }, src => src.replace("import './hubConnection.css';", '')));
  const render = fixture(ctx, HubConnection);
  const report = status => window.dispatchEvent(new CustomEvent('hyperade:hub-status', { detail: { status, managed: true } }));
  const retry = () => buttonText(render(), i18n.t('retryLink')).onClick();
  assert.equal(render(), null);
  const first = recoverSession();
  assert.equal(first, recoverSession());
  report('error');
  assert.equal(await first, false);
  assert.equal(await recoverSession(), false);
  retry();
  assert.equal(textOf(render()), i18n.t('hubConnecting'));
  const pending = recoverSession();
  assert.deepEqual(sent, ['get_hub_status', 'reconnect_hub', 'reconnect_hub']);
  ctx.mock.timers.tick(7000);
  assert.equal(await pending, false);
  assert.ok(buttonText(render(), i18n.t('retryLink')));
  report('exited');
  assert.equal(await recoverSession(), false);
  retry();
  report('connected');
  assert.equal(mockState.log.refreshes, 1);
  for (const [demo, extensionsError, expected] of [[false, '', 1], [false, 'offline', 2], [true, 'offline', 2]]) {
    mockState.patchState({ demo, extensions: [{}], extensionsError });
    report('restarting');
    assert.equal(await recoverSession(), false);
    report('connected');
    assert.equal(mockState.log.refreshes, expected);
  }
  assert.equal(sent.length, 4);
  render.unmount();
  assert.equal(recoverSession(), undefined);
});

test('online polls tab badges, retries failed snapshots and stops at unmount', async ctx => {
  patchGlobal(ctx, 'window', new EventTarget());
  patchGlobal(ctx, 'document', new EventTarget());
  const hub = await read('views/HubConnection.tsx');
  const app = await import(await moduleUrl('App.tsx', {
    'preact/hooks': hooksUrl, 'preact/jsx-runtime': jsx,
  }, src => {
    const start = src.lastIndexOf('useEffect(', src.indexOf('const refresh = () =>'));
    return `
      import { useState, useEffect } from 'preact/hooks';
      export const state = { mesh: {} }, calls = [];
      const getState = () => state, requestExtension = async () => calls.push('badge');
      const refreshMesh = () => calls.push('mesh'), refreshTheme = () => calls.push('theme');
      const refreshExtensions = signal => calls.push(signal.aborted ? 'aborted' : 'extensions');
      ${hub.slice(hub.indexOf('export function ExtensionTabBadge'), hub.indexOf('type HubInfo'))}
      export function subscribe() {
        const opening = true, syncRoute = () => {};
        const addEventListener = () => {}, removeEventListener = () => {};
        ${src.slice(start, src.indexOf('useEffect(', start + 1))}
      }`;
  }));
  const render = fixture(ctx, () => {
    app.subscribe();
    app.ExtensionTabBadge({ extId: 'sample', endpoint: 'count' });
  });
  render();
  const wake = () => window.dispatchEvent(new Event('online'));
  assert.deepEqual(app.calls.splice(0), ['mesh', 'badge']);
  Object.assign(app.state, { meshError: 'offline', extensionsError: 'offline' });
  wake();
  assert.deepEqual(app.calls.splice(0), ['mesh', 'extensions', 'badge']);
  Object.assign(app.state, { meshError: '', themeError: 'offline', demo: true });
  wake();
  assert.deepEqual(app.calls.splice(0), ['mesh', 'theme']);
  render.unmount();
  app.state.demo = false;
  wake();
  assert.deepEqual(app.calls, []);
});

test('ExtensionsHub never fetches catalog on installed tab; fetches on demand and aborts/ignores stale responses', async ctx => {
  mockState.resetState({ extensions: [] });
  let pending;
  const { calls } = setupEnv(ctx, ({ url }) => {
    if (url === '/api/extensions/catalog') {
      pending = deferred();
      return pending.promise;
    }
    if (url === '/api/extensions/reload') return { hub: [], node: [] };
    return {};
  });
  let props = { ready: true, localSetup: true, demo: false, epoch: 1 };
  const render = fixture(ctx, () => ExtensionsHub(props));
  let tree = render();
  await setImmediate();
  assert.equal(calls.filter(c => c.url === '/api/extensions/catalog').length, 0);

  // Reload posts empty body.
  buttonText(tree, i18n.t('extHubReload')).onClick();
  await setImmediate();
  const reloadCall = calls.find(c => c.url === '/api/extensions/reload');
  assert.equal(reloadCall.method, 'POST');
  assert.equal(reloadCall.rawBody, undefined);

  // Switching to catalog tab triggers fetch.
  const catTab = find(render(), 'button').find(b => b.role === 'tab' && textOf(b.children) === i18n.t('extHubTabCatalog'));
  catTab.onClick();
  render();
  assert.equal(calls.filter(c => c.url === '/api/extensions/catalog').length, 1);
  const firstSignal = calls.at(-1).signal;
  const firstPending = pending;

  // Leaving catalog tab aborts in-flight request; resolving it late must be ignored.
  const instTab = find(render(), 'button').find(b => b.role === 'tab' && textOf(b.children) === i18n.t('extHubTabInstalled'));
  instTab.onClick();
  render();
  assert.equal(firstSignal.aborted, true);
  firstPending.resolve({ schema: 1, modules: [{ id: 'stale', name: 'Stale', version: '1.0.0', url: 'https://example.invalid/s.zip', sha256: SHA_A }] });
  await setImmediate();

  // Re-opening catalog fetches fresh, and demo switch aborts & ignores stale response.
  catTab.onClick();
  render();
  assert.equal(calls.filter(c => c.url === '/api/extensions/catalog').length, 2);
  const secondSignal = calls.at(-1).signal;
  const secondPending = pending;
  props = { ...props, demo: true };
  mockState.getState().demo = true;
  tree = render();
  assert.equal(secondSignal.aborted, true);
  assert.match(textOf(tree), new RegExp(i18n.t('demoExtensions')));
  secondPending.resolve({ schema: 1, modules: [{ id: 'stale2', name: 'Stale2', version: '1.0.0', url: 'https://example.invalid/s2.zip', sha256: SHA_A }] });
  await setImmediate();
  assert.doesNotMatch(textOf(render()), /Stale2/);
});

test('ExtensionsHub catalog installs with trust:false by default, fetches fresh /scan on enable, and surfaces scan_failed', async ctx => {
  mockState.resetState({ extensions: [] });
  let failScan = false;
  const { calls } = setupEnv(ctx, ({ url }) => {
    if (url === '/api/extensions/catalog') {
      return { schema: 1, modules: [{ id: 'rag-mod', name: 'RAG Mod', version: '0.2.0', url: 'https://example.invalid/r.zip', sha256: SHA_A, slots: ['nav_tab'] }] };
    }
    if (url === '/api/extensions/install') {
      if (failScan) {
        return { __status: 400, body: { error: 'scan_failed', findings: [{ severity: 'error', code: 'dynamic_exec', path: 'backend.py', line: 3, message: 'Forbidden eval' }] } };
      }
      return {
        ok: true, id: 'rag-mod', version: '0.2.0', path: '/data/extensions/rag-mod', sha256: SHA_A,
        enabled: false, trusted: false, reloaded: true,
        findings: [{ severity: 'warning', code: 'network_import', path: 'backend.py', line: 1, message: 'Uses urllib' }],
        extensions: { hub: [{ id: 'rag-mod', name: 'RAG Mod', version: '0.2.0', target: 'hub', status: 'disabled', enabled: false, trusted: false, managed: true, sha256: SHA_A, needs_trust_confirmation: true }], node: [] },
      };
    }
    if (url === '/api/extensions/rag-mod/scan') {
      return scanOk('rag-mod', SHA_A, {
        name: 'RAG Mod', version: '0.2.0', permissions_note: 'Calls configured RAG endpoint',
        files: ['backend.py', 'extension.json'],
        findings: [{ severity: 'warning', code: 'network_import', path: 'backend.py', line: 1, message: 'Uses urllib' }],
      });
    }
    return {};
  });
  const copied = [];
  patchGlobal(ctx, 'navigator', { clipboard: { writeText: async text => { copied.push(text); } } });

  const render = fixture(ctx, () => ExtensionsHub({ ready: true, localSetup: true, demo: false, epoch: 1 }));
  find(render(), 'button').find(b => b.role === 'tab' && textOf(b.children) === i18n.t('extHubTabCatalog')).onClick();
  render();
  await setImmediate();
  let tree = render();
  buttonText(tree, i18n.t('extCatCopyCli')).onClick();
  await setImmediate();
  assert.deepEqual(copied, ['hyperade ext install rag-mod']);

  // Failure path shows scan findings.
  failScan = true;
  buttonText(tree, i18n.t('extCatInstall')).onClick();
  await setImmediate();
  tree = render();
  assert.match(textOf(tree), /Forbidden eval/);
  assert.deepEqual(calls.at(-1).body, { id: 'rag-mod', expected_version: '0.2.0', sha256: SHA_A, trust: false });
  assert.equal('version' in calls.at(-1).body, false);
  assert.equal('release_tag' in calls.at(-1).body, false);

  // Success path sends trust:false, updates list, and opening trust modal fetches /scan on demand.
  failScan = false;
  buttonText(tree, i18n.t('extCatInstall')).onClick();
  await setImmediate();
  find(render(), 'button').find(b => b.role === 'tab' && textOf(b.children) === i18n.t('extHubTabInstalled')).onClick();
  tree = render();
  buttonText(tree, i18n.t('extActionEnable')).onClick();
  tree = render();
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  assert.equal(calls.filter(c => c.url === '/api/extensions/rag-mod/scan').length, 1);
  await setImmediate();
  tree = render();
  const dialog = find(tree, 'dialog')[0];
  assert.ok(dialog);
  assert.match(textOf(dialog.children), /Uses urllib/);
  assert.match(textOf(dialog.children), /Calls configured RAG endpoint/);
  assert.match(textOf(dialog.children), new RegExp(SHA_A));
  // Confirm disabled until warning checkbox is ticked.
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  find(tree, 'input').find(i => i.type === 'checkbox').onChange({ currentTarget: { checked: true } });
  tree = render();
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, false);
  buttonText(tree, i18n.t('extTrustConfirm')).onClick();
  await setImmediate();
  assert.equal(calls.at(-1).url, '/api/extensions/rag-mod/toggle');
  assert.deepEqual(calls.at(-1).body, { enabled: true, confirm_trust_sha256: SHA_A, accept_warnings: true });
});

test('ExtensionsHub trust modal handles /scan states, 409/403 re-scan, drift, and hides Remove for external extensions', async ctx => {
  mockState.resetState({
    extensions: [
      { id: 'ext-managed', name: 'Managed', version: '1.0.0', target: 'hub', status: 'untrusted', enabled: false, trusted: false, managed: true, sha256: SHA_A, needs_trust_confirmation: true },
      { id: 'ext-external', name: 'External', version: '1.0.0', target: 'hub', status: 'active', enabled: true, trusted: true, managed: false },
    ],
  });
  let toggle409Step = 0;
  let toggle403Step = 0;
  let scanDeferred;
  const scanMode = {
    'ext-drifted': () => scanOk('ext-drifted', SHA_B),
    'ext-403': () => scanOk('ext-403', SHA_B),
    'ext-loading': () => { scanDeferred = deferred(); return scanDeferred.promise; },
    'ext-scanerr': () => ({ __status: 403, body: { error: 'unsafe_extension_tree' } }),
    'ext-nofiles': () => ({ id: 'ext-nofiles', name: 'ext-nofiles', version: '1.0.0', permissions_note: '', sha256: SHA_A, findings: [], ok: true }),
    'ext-nofindings': () => ({ id: 'ext-nofindings', name: 'ext-nofindings', version: '1.0.0', permissions_note: '', sha256: SHA_A, files: ['extension.json'], ok: true }),
    'ext-mismatch': () => scanOk('ext-mismatch', SHA_B, { permissions_note: 'Fresh v2 note' }),
    'ext-errfind': () => scanOk('ext-errfind', SHA_A, { ok: false, findings: [{ severity: 'error', code: 'shell_exec', path: 'backend.py', line: 2, message: 'Bad shell' }] }),
  };
  const { calls } = setupEnv(ctx, ({ url, method }) => {
    const scanMatch = /^\/api\/extensions\/([^/]+)\/scan$/.exec(url);
    if (scanMatch && scanMode[scanMatch[1]]) return scanMode[scanMatch[1]]();
    if (url === '/api/extensions/ext-drifted/toggle' && toggle409Step === 0) {
      toggle409Step++;
      return { __status: 409, body: { error: 'trust_confirmation_required', needs_trust_confirmation: true, sha256: SHA_B } };
    }
    if (url === '/api/extensions/ext-403/toggle' && toggle403Step === 0) {
      toggle403Step++;
      return { __status: 403, body: { error: 'trust_confirmation_required', needs_trust_confirmation: true, sha256: SHA_B } };
    }
    if (url.endsWith('/toggle') || method === 'DELETE') return { hub: mockState.getState().extensions, node: [] };
    return {};
  });
  let confirmCalled = false;
  patchGlobal(ctx, 'confirm', () => { confirmCalled = true; return true; });

  const render = fixture(ctx, () => ExtensionsHub({ ready: true, localSetup: true, demo: false, epoch: 1 }));
  let tree = render();
  // Only managed extension has a Remove button; external still has Toggle.
  assert.equal(find(tree, 'button').filter(b => textOf(b.children).trim() === i18n.t('remove')).length, 1);
  assert.equal(find(tree, 'button').filter(b => b.role === 'switch').length, 2);

  // Removing opens modal (never window.confirm) and issues DELETE on confirm.
  buttonText(tree, i18n.t('remove')).onClick();
  tree = render();
  assert.equal(confirmCalled, false);
  buttonText(tree, i18n.t('extRemoveConfirm')).onClick();
  await setImmediate();
  assert.equal(calls.at(-1).method, 'DELETE');
  assert.equal(calls.at(-1).url, '/api/extensions/ext-managed');
  render();

  const mk = (id, extra = {}) => ({
    id, name: id, version: '1.0.0', target: 'hub', status: 'disabled', enabled: false,
    trusted: false, managed: true, sha256: SHA_A, needs_trust_confirmation: true, ...extra,
  });
  mockState.resetState({
    extensions: [
      mk('ext-drifted', { trusted: true, needs_trust_confirmation: false }),
      mk('ext-403', { trusted: true, needs_trust_confirmation: false }),
      mk('ext-loading'),
      mk('ext-scanerr', { sha256: '' }),
      mk('ext-nofiles'),
      mk('ext-nofindings'),
      mk('ext-mismatch', { permissions_note: 'Stale v1 note' }),
      mk('ext-errfind'),
    ],
  });
  const render2 = fixture(ctx, () => ExtensionsHub({ ready: true, localSetup: true, demo: false, epoch: 1 }));
  const enableAt = idx => find(render2(), 'button').filter(b => textOf(b.children).trim() === i18n.t('extActionEnable'))[idx];

  // 409 triggers modal + /scan for SHA_B and confirms SHA_B; a second 409 on confirm re-scans SHA_C.
  enableAt(0).onClick();
  await setImmediate();
  await setImmediate();
  tree = render2();
  assert.match(textOf(find(tree, 'dialog')[0].children), new RegExp(SHA_B));
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, false);
  buttonText(tree, i18n.t('extTrustConfirm')).onClick();
  await setImmediate();
  assert.deepEqual(calls.at(-1).body, { enabled: true, confirm_trust_sha256: SHA_B });
  render2();

  // Distinct 403 needs_trust_confirmation also opens modal + /scan and confirms SHA_B.
  enableAt(1).onClick();
  await setImmediate();
  await setImmediate();
  tree = render2();
  assert.match(textOf(find(tree, 'dialog')[0].children), new RegExp(SHA_B));
  buttonText(tree, i18n.t('extTrustConfirm')).onClick();
  await setImmediate();
  assert.equal(calls.at(-1).url, '/api/extensions/ext-403/toggle');
  assert.deepEqual(calls.at(-1).body, { enabled: true, confirm_trust_sha256: SHA_B });
  render2();

  // While /scan is loading, confirm is disabled; cancelling aborts the scan.
  enableAt(2).onClick();
  tree = render2();
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  assert.match(textOf(find(tree, 'dialog')[0].children), new RegExp(i18n.t('extTrustScanning').replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));
  const loadingSignal = calls.at(-1).signal;
  buttonText(tree, i18n.t('cancel')).onClick();
  assert.equal(loadingSignal.aborted, true);
  scanDeferred.resolve(scanOk('ext-loading', SHA_A));
  await setImmediate();
  assert.equal(find(render2(), 'dialog').length, 0);

  // On /scan error, missing files, or missing findings, confirm stays disabled (never falls back to []).
  for (const idx of [3, 4, 5]) {
    enableAt(idx).onClick();
    await setImmediate();
    tree = render2();
    assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
    assert.match(textOf(find(tree, 'dialog')[0].children), new RegExp(i18n.t('extErrUnsafeTree').replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));
    buttonText(tree, i18n.t('cancel')).onClick();
  }

  // SHA-256 mismatch disables confirm, hides stale listing note, shows fresh note, and unlocks after Review new version.
  enableAt(6).onClick();
  await setImmediate();
  tree = render2();
  const mismatchText = textOf(find(tree, 'dialog')[0].children);
  assert.match(mismatchText, /Fresh v2 note/);
  assert.doesNotMatch(mismatchText, /Stale v1 note/);
  assert.match(mismatchText, new RegExp(SHA_B));
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  // Clicking Re-scan preserves expectedSha256 (SHA_A), so confirm stays disabled until Review new version.
  buttonText(tree, i18n.t('extTrustRescan')).onClick();
  await setImmediate();
  tree = render2();
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  assert.ok(buttonText(tree, i18n.t('extTrustReviewNew')));
  buttonText(tree, i18n.t('extTrustReviewNew')).onClick();
  tree = render2();
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, false);
  buttonText(tree, i18n.t('extTrustConfirm')).onClick();
  await setImmediate();
  assert.deepEqual(calls.at(-1).body, { enabled: true, confirm_trust_sha256: SHA_B });
  render2();

  // Blocking error finding disables confirm button even with valid sha256.
  enableAt(7).onClick();
  await setImmediate();
  tree = render2();
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  assert.match(textOf(find(tree, 'dialog')[0].children), /Bad shell/);

  // Non-local hides mutation buttons.
  const renderRemote = fixture(ctx, () => ExtensionsHub({ ready: true, localSetup: false, demo: false, epoch: 1 }));
  assert.equal(find(renderRemote(), 'button').filter(b => b.role === 'switch').length, 0);

  // Confirm 409 right before submit resets warning ack and re-scans for SHA_C.
  let reScan = 0;
  mockState.resetState({ extensions: [mk('ext-race', { sha256: SHA_A })] });
  const raceEnv = setupEnv(ctx, ({ url }) => {
    if (url === '/api/extensions/ext-race/scan') {
      reScan++;
      return reScan === 1
        ? scanOk('ext-race', SHA_A, { findings: [{ severity: 'warning', code: 'w', path: 'b.py', line: 1, message: 'Warn1' }] })
        : scanOk('ext-race', SHA_C, { findings: [{ severity: 'warning', code: 'w2', path: 'b.py', line: 2, message: 'Warn2' }] });
    }
    if (url === '/api/extensions/ext-race/toggle') {
      return { __status: 409, body: { error: 'trust_confirmation_required', needs_trust_confirmation: true, sha256: SHA_C } };
    }
    return {};
  });
  const renderRace = fixture(ctx, () => ExtensionsHub({ ready: true, localSetup: true, demo: false, epoch: 1 }));
  buttonText(renderRace(), i18n.t('extActionEnable')).onClick();
  await setImmediate();
  tree = renderRace();
  find(tree, 'input').find(i => i.type === 'checkbox').onChange({ currentTarget: { checked: true } });
  buttonText(renderRace(), i18n.t('extTrustConfirm')).onClick();
  await setImmediate();
  await setImmediate();
  tree = renderRace();
  assert.equal(reScan, 2);
  assert.match(textOf(find(tree, 'dialog')[0].children), new RegExp(SHA_C));
  assert.equal(find(tree, 'input').find(i => i.type === 'checkbox').checked, false);
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  assert.ok(raceEnv.calls.some(c => c.url === '/api/extensions/ext-race/toggle'));
});

test('ExtensionsHub handles warnings_confirmation_required, extension_scan_failed, and installExtension payload rules', async ctx => {
  const mk = (id, extra = {}) => ({
    id, name: id, version: '0.1.0', target: 'hub', status: 'disabled', enabled: false,
    trusted: true, managed: true, sha256: SHA_A, needs_trust_confirmation: false, ...extra,
  });
  let warnAttempts = 0;
  mockState.resetState({ extensions: [mk('warn-legacy'), mk('err-direct')] });
  const { calls } = setupEnv(ctx, ({ url, body }) => {
    if (url === '/api/extensions/warn-legacy/toggle') {
      warnAttempts++;
      if (!body.accept_warnings) {
        return {
          __status: 409,
          body: {
            error: 'warnings_confirmation_required',
            needs_trust_confirmation: true,
            needs_warning_confirmation: true,
            sha256: SHA_A,
            findings: [{ severity: 'warning', code: 'network_import', path: 'backend.py', line: 1, message: 'Uses socket' }],
          },
        };
      }
      return { hub: [mk('warn-legacy', { enabled: true, status: 'active' }), mk('err-direct')], node: [] };
    }
    if (url === '/api/extensions/warn-legacy/scan') {
      return scanOk('warn-legacy', SHA_A, {
        findings: [{ severity: 'warning', code: 'network_import', path: 'backend.py', line: 1, message: 'Uses socket' }],
      });
    }
    if (url === '/api/extensions/err-direct/toggle') {
      return {
        __status: 403,
        body: {
          error: 'extension_scan_failed',
          findings: [{ severity: 'error', code: 'dynamic_exec', path: 'backend.py', line: 4, message: 'Forbidden exec' }],
        },
      };
    }
    if (url === '/api/extensions/install') return { ok: true };
    return {};
  });

  const render = fixture(ctx, () => ExtensionsHub({ ready: true, localSetup: true, demo: false, epoch: 1 }));
  const enableBtns = () => find(render(), 'button').filter(b => textOf(b.children).trim() === i18n.t('extActionEnable'));

  // 409 warnings_confirmation_required opens modal, ticks warning box, sends accept_warnings: true.
  enableBtns()[0].onClick();
  await setImmediate();
  await setImmediate();
  let tree = render();
  assert.match(textOf(find(tree, 'dialog')[0].children), /Uses socket/);
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  find(tree, 'input').find(i => i.type === 'checkbox').onChange({ currentTarget: { checked: true } });
  tree = render();
  buttonText(tree, i18n.t('extTrustConfirm')).onClick();
  await setImmediate();
  assert.equal(warnAttempts, 2);
  assert.deepEqual(calls.at(-1).body, { enabled: true, confirm_trust_sha256: SHA_A, accept_warnings: true });

  // 403 extension_scan_failed opens modal displaying findings and keeps confirm disabled.
  enableBtns()[0].onClick();
  await setImmediate();
  tree = render();
  const dlgText = textOf(find(tree, 'dialog')[0].children);
  assert.match(dlgText, /Forbidden exec/);
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  buttonText(tree, i18n.t('cancel')).onClick();

  // installExtension normalizes sha256, omits legacy version, rejects invalid sha256.
  assert.throws(() => extApi.installExtension('local-rag', { sha256: 'bad' }));
  await extApi.installExtension('local-rag', { release_tag: 'v0.6.0', expected_version: '0.1.0', sha256: SHA_B.toUpperCase() });
  assert.deepEqual(calls.at(-1).body, {
    id: 'local-rag', release_tag: 'v0.6.0', expected_version: '0.1.0', sha256: SHA_B, trust: false,
  });
});

test('ExtensionsHub hides management controls for duplicate_id and rows missing enabled/managed booleans', async ctx => {
  mockState.resetState({
    extensions: [
      { id: 'dup', name: 'Dup Active', version: '1.0.0', target: 'hub', status: 'active', enabled: true, trusted: true, managed: true, config_schema: [{ key: 'k', label: 'K', type: 'string' }] },
      { id: 'dup', name: 'Dup Ignored', version: '2.0.0', target: 'hub', status: 'error', error: 'duplicate_id', config_schema: [{ key: 'k', label: 'K', type: 'string' }] },
      { id: 'no-enabled', name: 'No Enabled', version: '1.0.0', target: 'hub', managed: true, config_schema: [{ key: 'k', label: 'K', type: 'string' }] },
      { id: 'no-managed', name: 'No Managed', version: '1.0.0', target: 'hub', status: 'active', enabled: true, config_schema: [{ key: 'k', label: 'K', type: 'string' }] },
    ],
  });
  const { calls } = setupEnv(ctx);
  const render = fixture(ctx, () => ExtensionsHub({ ready: true, localSetup: true, demo: false, epoch: 1 }));
  const tree = render();
  const cards = walk(tree).filter(n => n.type === 'article' && n.props.class === 'ext-card');
  assert.equal(cards.length, 4);
  assert.equal(new Set(cards.map(c => c.key)).size, 4);
  // Only the first row has Toggle, Configure, and Remove.
  assert.equal(find(cards[0], 'button').length, 3);
  for (const idx of [1, 2, 3]) {
    assert.equal(find(cards[idx], 'button').length, 0);
  }
  assert.match(textOf(cards[1]), new RegExp(i18n.t('extErrDuplicateId').replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));
  // Missing enabled is never rendered as Enabled.
  assert.match(textOf(cards[2]), new RegExp(i18n.t('extStatusDisabled')));
  assert.equal(extApi.isExtensionEnabled({ enabled: undefined }), false);
  assert.equal(extApi.isManageableExtension({ id: 'dup', error: 'duplicate_id', enabled: true, managed: true }), false);
  assert.equal(calls.length, 0);
});

test('ExtensionsHub aborts in-flight install on tab switch with coalesced refresh and never auto-fetches catalog on localSetup recovery', async ctx => {
  mockState.resetState({ extensions: [] });
  let installPending;
  const { calls } = setupEnv(ctx, ({ url }) => {
    if (url === '/api/extensions/catalog') {
      return { schema: 1, modules: [{ id: 'mod-a', name: 'Mod A', version: '1.0.0', url: 'https://example.invalid/a.zip', sha256: SHA_A }] };
    }
    if (url === '/api/extensions/install') {
      installPending = deferred();
      return installPending.promise;
    }
    return {};
  });
  let props = { ready: true, localSetup: false, demo: false, epoch: 1 };
  mockState.getState().mesh = { local_setup: false };
  const render = fixture(ctx, () => ExtensionsHub(props));
  render();

  // Switching to catalog while !localSetup does not fetch.
  find(render(), 'button').find(b => b.role === 'tab' && textOf(b.children) === i18n.t('extHubTabCatalog')).onClick();
  render();
  assert.equal(calls.length, 0);

  // localSetup recovering false -> true while staying on catalog performs 0 automatic GETs and shows Load catalog button.
  props = { ...props, localSetup: true };
  mockState.patchState({ mesh: { local_setup: true } });
  let tree = render();
  await setImmediate();
  assert.equal(calls.filter(c => c.url === '/api/extensions/catalog').length, 0);
  const loadBtn = buttonText(tree, i18n.t('extCatLoad'));
  assert.ok(loadBtn);

  // Explicit click loads catalog.
  loadBtn.onClick();
  await setImmediate();
  assert.equal(calls.filter(c => c.url === '/api/extensions/catalog').length, 1);

  // Start install, then leave catalog tab: aborts install POST, clears busy state, and schedules coalesced refresh.
  mockState.getState().extensionsLoading = true;
  buttonText(render(), i18n.t('extCatInstall')).onClick();
  const installCall = calls.at(-1);
  assert.equal(installCall.url, '/api/extensions/install');
  assert.equal(buttonText(render(), i18n.t('extCatInstalling')).disabled, true);
  find(render(), 'button').find(b => b.role === 'tab' && textOf(b.children) === i18n.t('extHubTabInstalled')).onClick();
  assert.equal(installCall.signal.aborted, true);
  tree = render();
  assert.equal(buttonText(tree, i18n.t('extHubReload')).disabled, false);
  assert.equal(mockState.log.refreshes, 0);
  installPending.resolve({ ok: true, id: 'mod-a', version: '1.0.0', path: '/x', sha256: SHA_A, enabled: false, trusted: false, reloaded: true });
  await setImmediate();
  mockState.patchState({ extensionsLoading: false });
  assert.equal(mockState.log.refreshes, 1);
  // Aborted install registers pending install verification until ext appears or watcher expires.
  assert.deepEqual(extApi.getPendingExtensionInstalls(1), ['mod-a']);
  assert.equal(extApi.hasPendingExtensionRefresh(), true);
  mockState.patchState({ extensions: [{ id: 'mod-a', name: 'mod-a', version: '1.0.0', target: 'hub', status: 'disabled', enabled: false, managed: true }] });
  assert.deepEqual(extApi.getPendingExtensionInstalls(1), []);
  assert.equal(extApi.hasPendingExtensionRefresh(), false);
  extApi.resetPendingExtensionRefresh();
});

test('scheduleExtensionsRefresh survives unmount and cancels on epoch change or demo', async ctx => {
  mockState.resetState({ epoch: 2, extensionsLoading: true });
  ctx.after(() => extApi.resetPendingExtensionRefresh());
  let refreshes = 0;
  const { loc } = setupEnv(ctx, ({ url }) => {
    if (url === '/api/extensions/scaffold') {
      return { ok: true, id: 'demo-mod', template: 'rag', path: '/data/extensions/demo-mod' };
    }
    return {};
  });
  const render = fixture(ctx, () => BuildWithAgentModal({ inline: true, ready: true, localSetup: true, demo: false, epoch: 2 }));
  find(render(), 'input')[0].onInput({ currentTarget: { value: 'demo-mod' } });
  find(render(), 'textarea')[0].onInput({ currentTarget: { value: 'Build it.' } });
  find(render(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.equal(loc.hash, '#commander');
  render.unmount();
  assert.equal(mockState.log.refreshes, 0);
  mockState.patchState({ extensionsLoading: false });
  assert.equal(mockState.log.refreshes, 1);
  // Subsequent transitions do not re-fire.
  mockState.patchState({ extensionsLoading: true });
  mockState.patchState({ extensionsLoading: false });
  assert.equal(mockState.log.refreshes, 1);

  // Coalesces duplicate calls and cancels on epoch change or demo switch.
  mockState.resetState({ epoch: 3, extensionsLoading: true });
  extApi.scheduleExtensionsRefresh(3, mockState.getState, () => { refreshes++; }, mockState.subscribeState);
  extApi.scheduleExtensionsRefresh(3, mockState.getState, () => { refreshes++; }, mockState.subscribeState);
  mockState.patchState({ epoch: 4, extensionsLoading: false });
  assert.equal(refreshes, 0);

  mockState.resetState({ epoch: 5, extensionsLoading: true });
  extApi.scheduleExtensionsRefresh(5, mockState.getState, () => { refreshes++; }, mockState.subscribeState);
  mockState.patchState({ demo: true, extensionsLoading: false });
  assert.equal(refreshes, 0);

  // Same-epoch duplicate calls coalesce and wait for both extensionsLoading and switching.
  mockState.resetState({ epoch: 6, extensionsLoading: true, switching: true });
  extApi.scheduleExtensionsRefresh(6, mockState.getState, () => { refreshes++; }, mockState.subscribeState);
  extApi.scheduleExtensionsRefresh(6, mockState.getState, () => { refreshes++; }, mockState.subscribeState);
  mockState.patchState({ extensionsLoading: false });
  assert.equal(refreshes, 0);
  mockState.patchState({ switching: false });
  assert.equal(refreshes, 1);

  // Unmounting BuildWithAgentModal while scaffold is in flight still schedules same-epoch refresh.
  mockState.resetState({ epoch: 7, extensionsLoading: true });
  let scaffoldSignal;
  setupEnv(ctx, ({ url, signal }) => {
    if (url === '/api/extensions/scaffold') {
      scaffoldSignal = signal;
      return new Promise(() => {});
    }
    return {};
  });
  const renderAbort = fixture(ctx, () => BuildWithAgentModal({ inline: true, ready: true, localSetup: true, demo: false, epoch: 7 }));
  find(renderAbort(), 'input')[0].onInput({ currentTarget: { value: 'abort-mod' } });
  find(renderAbort(), 'textarea')[0].onInput({ currentTarget: { value: 'Build it.' } });
  find(renderAbort(), 'form')[0].onSubmit({ preventDefault() {} });
  assert.equal(scaffoldSignal.aborted, false);
  renderAbort.unmount();
  assert.equal(scaffoldSignal.aborted, true);
  assert.equal(mockState.log.refreshes, 0);
  mockState.patchState({ extensionsLoading: false });
  assert.equal(mockState.log.refreshes, 1);

  // watchPendingExtensionInstall performs bounded retries, notifies on final removal, and terminates even when busy/switching.
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  mockState.resetState({ epoch: 8, extensionsLoading: false, extensions: [] });
  let watchHits = 0;
  const snapshots = [];
  const unsub = extApi.subscribePendingExtensionInstalls(() => snapshots.push(extApi.getPendingExtensionInstalls(8)));
  extApi.watchPendingExtensionInstall(8, 'slow-mod', mockState.getState, () => { watchHits++; }, mockState.subscribeState, { intervalMs: 100, maxAttempts: 2 });
  assert.equal(watchHits, 1);
  assert.deepEqual(snapshots, [['slow-mod']]);
  ctx.mock.timers.tick(100);
  assert.equal(watchHits, 2);
  ctx.mock.timers.tick(100);
  assert.deepEqual(extApi.getPendingExtensionInstalls(8), []);
  assert.deepEqual(snapshots, [['slow-mod'], []]);
  assert.equal(watchHits, 3);
  ctx.mock.timers.tick(500);
  assert.equal(watchHits, 3);

  // Target appearing via store patch also notifies listener exactly once with empty list.
  extApi.watchPendingExtensionInstall(8, 'arrived-mod', mockState.getState, () => {}, mockState.subscribeState, { intervalMs: 100, maxAttempts: 3 });
  mockState.patchState({ extensions: [{ id: 'arrived-mod', name: 'arrived-mod', version: '1.0.0', target: 'hub', status: 'disabled', enabled: false, managed: true }] });
  assert.deepEqual(snapshots.at(-1), []);
  unsub();

  // Persistent loading or switching still decrements attempts, skips extra refresh queues, and stops cleanly.
  mockState.resetState({ epoch: 9, extensionsLoading: true, switching: true, extensions: [] });
  let busyHits = 0;
  let busySubs = 0;
  const trackSub = fn => { busySubs++; const off = mockState.subscribeState(fn); return () => { busySubs--; off(); }; };
  extApi.watchPendingExtensionInstall(9, 'busy-mod', mockState.getState, () => { busyHits++; }, trackSub, { intervalMs: 100, maxAttempts: 2 });
  assert.equal(busyHits, 0);
  ctx.mock.timers.tick(100);
  ctx.mock.timers.tick(100);
  assert.deepEqual(extApi.getPendingExtensionInstalls(9), []);
  assert.equal(busyHits, 0);
  // Only the single initial coalesced refresh listener remains (not the watcher listener); releasing busy fires it once.
  assert.equal(busySubs, 1);
  mockState.patchState({ extensionsLoading: false, switching: false });
  assert.equal(busyHits, 1);
  assert.equal(busySubs, 0);
  ctx.mock.timers.tick(500);
  assert.equal(busyHits, 1);
});

// Keep preflight traffic separate from real writes; resolve the debounce without wall-clock sleeps.
function configEnv(ctx, handler, preview = () => ({ origin_changed: false, origin_status: {} })) {
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  const calls = [], previews = [];
  setupEnv(ctx, async entry => {
    let result;
    if (entry.body && Object.hasOwn(entry.body, '_preflight')) {
      previews.push(entry);
      result = await preview(entry.body._preflight, entry.body._revision);
    } else {
      calls.push(entry);
      result = await handler(entry);
    }
    return result instanceof Response ? result : { revision: SHA_A, ...result };
  });
  return { calls, previews };
}

async function checkedForm(ctx, render) {
  render();
  ctx.mock.timers.tick(200);
  await setImmediate();
  return render();
}

test('ExtensionConfigForm handles secret keep/clear/replace, required validation, and all 6 field types', async ctx => {
  mockState.resetState();
  const schema = [
    { key: 'endpoint', label: 'Endpoint', type: 'url', required: true },
    { key: 'label', label: 'Label', type: 'string' },
    { key: 'top_k', label: 'Top K', type: 'number', default: 5 },
    { key: 'strict', label: 'Strict', type: 'boolean', default: false },
    { key: 'mode', label: 'Mode', type: 'select', options: ['fast', { value: 'deep', label: 'Deep' }], default: 'fast' },
    { key: 'api_key', label: 'API Key', type: 'secret' },
    { key: 'req_key', label: 'Required Key', type: 'secret', required: true },
  ];
  const { calls, previews } = configEnv(ctx, ({ url, method, body }) => {
    if (url === '/api/extensions/rag/config' && method === 'GET') {
      return {
        schema,
        values: {
          endpoint: 'https://example.invalid/api',
          label: 'Docs',
          top_k: 8,
          strict: true,
          mode: 'deep',
          api_key: { configured: true },
          req_key: { configured: true },
        },
      };
    }
    return { schema, values: { api_key: { configured: body.api_key !== null }, req_key: { configured: true } } };
  }, () => ({ origin_changed: false, origin_status: { endpoint: 'https' } }));
  let savedCount = 0;
  let closed = 0;
  let props = {
    ext: { id: 'rag', name: 'RAG', version: '1.0.0', target: 'hub', config_schema: schema },
    epoch: 1, localSetup: true, demo: false,
    close: () => { closed++; }, onSaved: () => { savedCount++; },
  };
  const render = fixture(ctx, () => ExtensionConfigForm(props));
  render();
  await setImmediate();
  let tree = await checkedForm(ctx, render);
  const pwInputs = find(tree, 'input').filter(i => i.type === 'password');
  assert.equal(pwInputs.length, 2);
  assert.equal(pwInputs[0].value, '');
  assert.equal(pwInputs[0].autoComplete, 'off');
  assert.equal(pwInputs[0].placeholder, i18n.t('extCfgConfigured'));
  assert.doesNotMatch(textOf(tree), /\[object Object\]/);

  // Submitting untouched omits both secrets and preserves valid required configured secret.
  find(tree, 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.equal(savedCount, 1);
  assert.deepEqual(calls.at(-1).body, {
    _revision: SHA_A,
    endpoint: 'https://example.invalid/api',
    label: 'Docs',
    top_k: 8,
    strict: true,
    mode: 'deep',
  });
  assert.equal('api_key' in calls.at(-1).body, false);
  assert.equal('req_key' in calls.at(-1).body, false);
  const { _revision, ...patch } = calls.at(-1).body;
  assert.deepEqual(previews[0].body, { _revision, _preflight: patch });

  // Clicking Clear on optional secret sends null; typing new value into required secret sends string.
  tree = await checkedForm(ctx, render);
  const clearBtns = find(tree, 'button').filter(b => textOf(b.children).trim() === i18n.t('clear'));
  clearBtns[0].onClick();
  find(render(), 'input').filter(i => i.type === 'password')[1].onInput({ currentTarget: { value: 'synthetic-token' } });
  find(render(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.equal(calls.at(-1).body.api_key, null);
  assert.equal(calls.at(-1).body.req_key, 'synthetic-token');

  // On the same secret field before submitting: Clear -> type new value -> submits the new string (not null or omitted).
  await checkedForm(ctx, render);
  find(render(), 'button').filter(b => textOf(b.children).trim() === i18n.t('clear'))[0].onClick();
  find(render(), 'input').filter(i => i.type === 'password')[1].onInput({ currentTarget: { value: 'replaced-before-submit' } });
  find(render(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.equal(calls.at(-1).body.req_key, 'replaced-before-submit');
  for (const { body } of previews) {
    assert.equal('api_key' in body._preflight || 'req_key' in body._preflight, false);
  }

  // Pure helper: clearing required secret fails validation; invalid number/url fail; optional blanks omit.
  const bad = buildConfigPayload(
    schema,
    { endpoint: 'ftp://bad.invalid', label: '', top_k: 'NaN', strict: false, mode: 'fast', api_key: '', req_key: '' },
    { req_key: true },
    { req_key: true },
    { endpoint: 'invalid' },
  );
  assert.ok(bad.errors.endpoint);
  assert.ok(bad.errors.top_k);
  assert.ok(bad.errors.req_key);
  const opt = buildConfigPayload(
    [{ key: 'n', label: 'N', type: 'number' }, { key: 'u', label: 'U', type: 'url' }, { key: 's', label: 'S', type: 'secret' }],
    { n: '', u: '', s: '' },
    { s: false },
    {},
  );
  assert.deepEqual(opt.errors, {});
  assert.deepEqual(opt.payload, {});

  // Demo switch closes modal.
  props = { ...props, demo: true };
  render();
  assert.equal(closed, 1);
});

test('T4: optional booleans stay mixed and absent until explicitly toggled; defaults and false survive saves', async ctx => {
  mockState.resetState();
  const schema = [
    { key: 'enabled', type: 'boolean', label: 'Enabled' },
    { key: 'defaultOn', type: 'boolean', label: 'On', default: true },
    { key: 'explicitOff', type: 'boolean', label: 'Off', default: true },
    { key: 'fallback', type: 'boolean', label: 'Fallback', default: false },
  ];
  const { calls } = configEnv(ctx, ({ method }) => ({ schema, values: method === 'GET'
    ? { explicitOff: false, fallback: 'invalid' } : {} }));
  const render = fixture(ctx, () => ExtensionConfigForm({
    ext: { id: 'model-gateway', name: 'Gateway', config_schema: schema },
    epoch: 1, localSetup: true, demo: false, onSaved() {}, close() {},
  }));
  const submit = async () => {
    find(await checkedForm(ctx, render), 'form')[0].onSubmit({ preventDefault() {} });
    await setImmediate();
    return calls.at(-1).body;
  };
  render();
  await setImmediate();
  const inputs = find(render(), 'input');
  assert.deepEqual(inputs.map(i => i.checked), [false, true, false, false]);
  assert.deepEqual(inputs.map(i => i['aria-checked']), ['mixed', true, false, false]);
  const checkbox = {};
  const first = () => walk(render()).find(n => n.type === 'input');
  first().ref(checkbox);
  assert.equal(checkbox.indeterminate, true);
  assert.deepEqual(await submit(), { _revision: SHA_A, defaultOn: true, explicitOff: false, fallback: false });
  for (const checked of [true, false]) {
    first().props.onChange({ currentTarget: { checked } });
    first().ref(checkbox);
    assert.equal(checkbox.indeterminate, false);
    assert.equal(first().props['aria-checked'], checked);
    assert.equal((await submit()).enabled, checked);
  }
  const required = [{ ...schema[0], required: true }];
  assert.deepEqual(buildConfigPayload(required, {}, {}, {}), { payload: {}, errors: { enabled: i18n.t('extCfgRequired') } });
  assert.deepEqual(buildConfigPayload(required, { enabled: false }, {}, {}), { payload: { enabled: false }, errors: {} });
});

// The Hub suite runs the same vectors through preflight and real saves. Use the
// submitted patch to look up a response, never a second implementation of URL parsing.
const originCases = JSON.parse(await readFile(new URL('./extension-origin-cases.json', import.meta.url), 'utf8'));
async function originEditor(ctx, { field, initial, probes }) {
  mockState.resetState();
  const schema = [{ label: 'Service', ...field }, { key: 'token', label: 'Token', type: 'secret' }];
  const values = { token: { configured: true } };
  if (initial !== undefined) values[field.key] = initial;
  const submitted = raw => field.type === 'url' ? raw.trim() || undefined : raw;
  const replies = new Map(probes.map(([raw, origin_changed, status]) => [
    submitted(raw), { origin_changed, origin_status: status ? { [field.key]: status } : {} },
  ]));
  const { calls, previews } = configEnv(ctx, () => ({ schema, values }),
    patch => replies.get(patch[field.key]) ?? { origin_changed: false, origin_status: {} });
  const render = fixture(ctx, () => ExtensionConfigForm({
    ext: { id: 'rag', name: 'RAG', config_schema: schema },
    epoch: 1, localSetup: true, demo: false, onSaved() {}, close() {},
  }));
  render();
  await setImmediate();
  const check = (warn, value) => {
    const view = render();
    assert.equal(find(view, 'small').some(h => h.children === i18n.t('extCfgOriginChanged')), warn, value);
    assert.equal(find(view, 'input').find(i => i.type === 'password').placeholder,
      i18n.t(warn ? 'extCfgWillClear' : 'extCfgConfigured'), value);
  };
  await checkedForm(ctx, render);
  check(false, 'unchanged');
  for (const [value, warn, status] of probes) {
    const event = { currentTarget: { value } };
    if (field.type === 'select') find(render(), 'select')[0].onChange(event);
    else find(render(), 'input')[0].onInput(event);
    await checkedForm(ctx, render);
    const expected = submitted(value);
    const last = previews.at(-1);
    assert.equal(last.url, '/api/extensions/rag/config');
    assert.equal(last.method, 'POST');
    assert.deepEqual(last.body, { _revision: SHA_A, _preflight: expected === undefined ? {} : { [field.key]: expected } });
    check(warn, value);
    assert.equal(buttonText(render(), i18n.t('extCfgSave')).disabled, false);
    if (status === 'invalid') {
      find(render(), 'form')[0].onSubmit({ preventDefault() {} });
      assert.ok(textOf(render()).includes(i18n.t('extCfgUrlInvalid')));
      assert.equal(calls.length, 1);
    }
  }
}

for (const scenario of originCases) {
  test('T4: ' + scenario.title, ctx => originEditor(ctx, scenario));
}

test('T4: typed URL submission trims values and honors Hub validation errors', () => {
  const field = { key: 'endpoint', type: 'url' };
  assert.deepEqual(buildConfigPayload([field], { endpoint: ' http://node.1/v1 ' }, {}, {}),
    { payload: { endpoint: 'http://node.1/v1' }, errors: {} });
  for (const port of [1, 65535]) {
    const endpoint = 'https://[vA.fe80]:' + port;
    assert.deepEqual(buildConfigPayload([field], { endpoint }, {}, {}), { payload: { endpoint }, errors: {} });
  }
  for (const port of ['0', '65536', 'bad']) {
    assert.ok(buildConfigPayload([field], { endpoint: 'https://[v1.fe80]:' + port }, {}, {}, { endpoint: 'invalid' }).errors.endpoint);
  }
});

test('T4: clearing optional URL and URL select keeps saved overrides and omits both keys from the actual POST', async ctx => {
  mockState.resetState();
  const schema = [
    { key: 'endpoint', label: 'URL', type: 'url', default: 'https://default.test' },
    { key: 'region', label: 'Region', type: 'select', options: ['https://first.test', 'https://other.test'] },
    { key: 'token', label: 'Token', type: 'secret' },
  ];
  const values = { endpoint: 'http://saved.test/path', region: 'https://first.test', token: { configured: true } };
  const { calls, previews } = configEnv(ctx, () => ({ schema, values }),
    patch => ({ origin_changed: patch.region === 'https://other.test', origin_status: { endpoint: 'http', region: 'https' } }));
  const render = fixture(ctx, () => ExtensionConfigForm({
    ext: { id: 'rag', name: 'RAG', config_schema: schema },
    epoch: 1, localSetup: true, demo: false, onSaved() {}, close() {},
  }));
  render();
  await setImmediate();
  const input = type => find(render(), 'input').find(i => i.type === type);
  const setRegion = value => find(render(), 'select')[0].onChange({ currentTarget: { value } });
  const warns = () => find(render(), 'small').some(h => h.children === i18n.t('extCfgOriginChanged'));
  input('url').onInput({ currentTarget: { value: '  ' } });
  await checkedForm(ctx, render);
  assert.equal(warns(), false);
  setRegion('https://other.test');
  await checkedForm(ctx, render);
  assert.deepEqual(previews.at(-1).body, { _revision: SHA_A, _preflight: { region: 'https://other.test' } });
  assert.equal(warns(), true, 'other submitted changes still count');
  setRegion('');
  await checkedForm(ctx, render);
  assert.deepEqual(previews.at(-1).body, { _revision: SHA_A, _preflight: {} });
  assert.equal(warns(), false);
  assert.equal(input('password').placeholder, i18n.t('extCfgConfigured'));
  find(render(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.equal(calls.at(-1).method, 'POST');
  assert.deepEqual(calls.at(-1).body, { _revision: SHA_A });
  assert.equal(input('url').value, values.endpoint);
  assert.equal(find(render(), 'select')[0].value, values.region);
  assert.equal(warns(), false);
});

for (const type of ['string', 'select']) {
  test('T4: changing the IPvFuture prefix from v to V warns about secret removal for ' + type, async ctx => {
    const lower = 'https://[v1.fe80]/v1';
    const upper = 'https://[V1.fe80]/v1';
    const same = 'https://[v1.FE80]:443/v2';
    const field = type === 'string' ? { key: 'service_endpoint', type }
      : { key: 'region', type, options: [lower, upper, same] };
    await originEditor(ctx, { field, initial: lower, probes: [
      [same, false, 'https'], [upper, true, 'opaque'], [lower, false, 'https'],
    ] });
  });
}

test('T4: unsupported bracketed options compare as opaque values, including their paths', async ctx => {
  const upper = 'https://[V1.fe80]/v1';
  const other = 'https://[V1.fe80]/v2';
  const field = { key: 'region', type: 'select', options: [upper, other, 'https://[v1.fe80]/v1'] };
  await originEditor(ctx, { field, initial: upper, probes: [[other, true, 'opaque'], [upper, false, 'opaque']] });
  assert.ok(buildConfigPayload([{ key: 'endpoint', type: 'url' }], { endpoint: upper }, {}, {}, { endpoint: 'invalid' }).errors.endpoint);
});

test('T4: service origin change warns, then reconciles returned values and distinguishes explicit clears', async ctx => {
  mockState.resetState();
  const schema = [
    { key: 'endpoint', type: 'url', label: 'URL' }, { key: 'count', type: 'number', label: 'Count' },
    ...['stale', 'manual', 'newKey'].map(key => ({ key, label: key, type: 'secret' })),
  ];
  const initial = { endpoint: 'https://one.invalid/api', count: 1, stale: { configured: true },
    manual: { configured: true }, newKey: { configured: false } };
  const saved = { revision: SHA_A, schema, values: { endpoint: 'https://two.invalid/normalized', count: 9,
    stale: { configured: false }, manual: { configured: false }, newKey: { configured: true } } };
  const invalid = ['not a url', 'ftp://two.invalid', '//one.invalid', 'http://@one.invalid'];
  const changed = ['http://one.invalid', 'https://one.invalid:444', 'https://two.invalid'];
  const { calls, previews } = configEnv(ctx, ({ method }) => method === 'GET' ? { schema, values: initial } : saved,
    ({ endpoint }) => ({
      origin_changed: changed.includes(endpoint) || endpoint === 'https://one.invalid',
      origin_status: { endpoint: invalid.includes(endpoint) ? 'invalid' : 'https' },
    }));
  const results = [];
  const render = fixture(ctx, () => ExtensionConfigForm({
    ext: { id: 'rag', name: 'RAG', config_schema: schema },
    epoch: 1, localSetup: true, demo: false, onSaved: value => results.push(value), close() {},
  }));
  render();
  await setImmediate();
  const input = (type, idx = 0) => find(render(), 'input').filter(i => i.type === type)[idx];
  const editUrl = async value => {
    input('url').onInput({ currentTarget: { value } });
    await checkedForm(ctx, render);
    assert.equal(previews.at(-1).body._preflight.endpoint, value);
  };
  const warnings = () => find(render(), 'small').filter(s => s.children === i18n.t('extCfgOriginChanged')).length;
  for (const value of ['https://ONE.invalid:443/new?x=1', 'https://one.invalid/other']) {
    await editUrl(value);
    assert.equal(warnings(), 0);
    assert.equal(input('password').placeholder, i18n.t('extCfgConfigured'));
  }
  for (const value of invalid) {
    await editUrl(value);
    assert.equal(warnings(), 0, 'invalid URLs do not replace the stored endpoint');
    const { errors, payload } = buildConfigPayload(schema, { endpoint: value }, {}, {}, { endpoint: 'invalid' });
    assert.ok(errors.endpoint);
    assert.equal(Object.hasOwn(payload, 'endpoint'), false);
    find(render(), 'form')[0].onSubmit({ preventDefault() {} });
    assert.equal(calls.length, 1, 'failed validation prevents saving');
    assert.ok(textOf(render()).includes(i18n.t('extCfgUrlInvalid')));
  }
  for (const value of changed) {
    await editUrl(value);
    assert.equal(warnings(), 2);
    assert.notEqual(input('password').placeholder, i18n.t('extCfgConfigured'));
  }
  const clear = () => find(render(), 'button').filter(b => b.children === i18n.t('clear'));
  clear()[1].onClick();
  input('password', 2).onInput({ currentTarget: { value: 'synthetic-replacement' } });
  find(render(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.deepEqual(calls.at(-1).body, { _revision: SHA_A, endpoint: 'https://two.invalid', count: 1, manual: null, newKey: 'synthetic-replacement' });
  assert.deepEqual(results, [{ saved, secretConfigured: { stale: false, manual: false, newKey: true }, clearedSecrets: ['stale'] }]);
  assert.equal(input('url').value, saved.values.endpoint);
  assert.equal(input('number').value, '9');
  assert.deepEqual(find(render(), 'input').filter(i => i.type === 'password').map(i => [i.value, i.placeholder]),
    [['', ''], ['', ''], ['', i18n.t('extCfgConfigured')]]);
  assert.equal(clear().length, 1);
  assert.equal(buttonText(render(), i18n.t('extCfgUndoClear')), undefined);
  assert.equal(warnings(), 0);
  await editUrl('https://one.invalid');
  assert.equal(warnings(), 1);
});

test('Only the latest backend verdict can warn or enable saving; failure, retry and secrets stay isolated', async ctx => {
  mockState.resetState();
  const schema = [{ key: 'service_endpoint', label: 'Service', type: 'string' },
    { key: 'token', label: 'Token', type: 'secret' }];
  const pending = deferred();
  const upper = 'https://[V1.fe80]/v1';
  const values = { service_endpoint: 'https://[v1.fe80]/v1', token: { configured: true } };
  const replies = [pending.promise, { origin_changed: true, origin_status: { service_endpoint: 'opaque' } },
    {}, { origin_changed: false, origin_status: { service_endpoint: 'https' } }];
  const { calls, previews } = configEnv(ctx, () => ({ schema, values }), () => replies.shift());
  const render = fixture(ctx, () => ExtensionConfigForm({
    ext: { id: 'rag', name: 'RAG', config_schema: schema },
    epoch: 1, localSetup: true, demo: false, onSaved() {}, close() {},
  }));
  const input = (i, value) => find(render(), 'input')[i].onInput({ currentTarget: { value } });
  const warns = () => textOf(render()).includes(i18n.t('extCfgOriginChanged'));
  const blocked = () => {
    assert.equal(buttonText(render(), i18n.t('extCfgSave')).disabled, true);
    find(render(), 'form')[0].onSubmit({ preventDefault() {} });
    assert.equal(calls.length, 1);
  };
  render();
  await setImmediate();
  await checkedForm(ctx, render);
  blocked();
  input(0, upper);
  blocked();
  await checkedForm(ctx, render);
  assert.equal(previews[0].signal.aborted, true);
  assert.equal(warns(), true);
  pending.resolve({ origin_changed: false, origin_status: { service_endpoint: 'https' } });
  await setImmediate();
  assert.equal(warns(), true);
  input(1, 'synthetic-replacement');
  assert.equal(warns(), false);
  input(0, 'ftp://other.test');
  await checkedForm(ctx, render);
  blocked();
  assert.deepEqual(previews.at(-1).body, { _revision: SHA_A, _preflight: { service_endpoint: 'ftp://other.test' } });
  buttonText(render(), i18n.t('retry')).onClick();
  input(1, '');
  input(0, upper);
  await checkedForm(ctx, render);
  assert.equal(warns(), false, 'even the same IPvFuture spelling must follow the new Hub response');
  assert.equal(buttonText(render(), i18n.t('extCfgSave')).disabled, false);
  assert.deepEqual(previews[1].body, previews[3].body);
  assert.doesNotMatch(await read('views/ExtensionConfigForm.tsx'), /serviceUrl|serviceOrigins|addressKeys|new URL\(|IPvFuture/);
});

const ordinary = {
  endpoint: 'http://api.test/v1', region: 'https://store.test/v2', label: 'See https://docs.test for help',
};
const validPreview = { origin_changed: false, origin_status: { endpoint: 'http', region: 'https' } };

async function revisionEditor(ctx, preview, handler) {
  mockState.resetState();
  const schema = [
    { key: 'endpoint', label: 'Service', type: 'url' },
    { key: 'region', label: 'Region', type: 'select', options: [ordinary.region, 'https://other.test'] },
    { key: 'label', label: 'Label', type: 'string' },
    { key: 'token', label: 'Token', type: 'secret' },
  ];
  const initial = { schema, values: { ...ordinary, token: { configured: true } } };
  const requests = configEnv(ctx, entry => handler?.(entry, initial) ?? initial, preview);
  const saved = [];
  const render = fixture(ctx, () => ExtensionConfigForm({
    ext: { id: 'rag', name: 'RAG', config_schema: schema },
    epoch: 1, localSetup: true, demo: false, onSaved: result => saved.push(result), close() {},
  }));
  render();
  await setImmediate();
  await checkedForm(ctx, render);
  return { ...requests, render, saved, check: () => checkedForm(ctx, render),
    input: (type, value) => find(render(), 'input').find(i => i.type === type).onInput({ currentTarget: { value } }),
    submit: () => find(render(), 'form')[0].onSubmit({ preventDefault() {} }) };
}

const regionOptions = [{ value: ordinary.region, label: 'Store' }, ...Array.from({ length: 63 }, (_, i) => String(i))];
const regionField = changes => ({ schema }) => ({
  schema: schema.map(field => field.key === 'region' ? { ...field, ...changes } : field),
});

const malformedConfigs = [
  ({ schema }) => ({ schema: [schema[0], { ...schema[1], options: {} }, ...schema.slice(2)] }),
  regionField({ options: [] }),
  regionField({ options: [...regionOptions, 'extra'] }),
  regionField({ options: [ordinary.region, regionOptions[0]] }),
  regionField({ options: regionOptions, default: 'Store' }),
  ({ values }) => ({ values: { ...values, region: 'not-an-option' } }),
  () => ({ schema: [null] }),
  () => ({ schema: [{ key: 'region', label: 'Region', type: 'select', options: [null] }] }),
  () => ({ schema: [{ key: 'unknown', label: 'Unknown', type: 'other' }] }),
  () => ({ values: [] }),
  () => ({ values: { ...ordinary, token: { configured: 'false' } } }),
  () => ({ values: { ...ordinary, token: 'unexpected' } }),
  () => ({ values: ordinary }),
  ({ values }) => ({ values: { ...values, label: {} } }),
];

test('Select accepts 64 distinct values and compares object values, not labels', async ctx => {
  const region = regionField({ options: regionOptions, default: ordinary.region });
  const { submit, saved, calls } = await revisionEditor(ctx, () => validPreview,
    (_, initial) => ({ ...initial, ...region(initial) }));
  submit();
  await setImmediate();
  assert.equal(calls.at(-1).body.region, ordinary.region);
  assert.equal(saved.length, 1);
});

test('Malformed config GET never renders fields or schedules preflight; a valid retry recovers', async ctx => {
  const replies = [...malformedConfigs];
  const { render, check, calls, previews } = await revisionEditor(ctx, () => validPreview,
    (_, initial) => ({ ...initial, ...replies.shift()?.(initial) }));
  for (const _ of malformedConfigs) {
    assert.equal(find(render(), 'form').length, 0);
    assert.ok(find(render(), 'notice')[0].error);
    assert.equal(previews.length, 0);
    buttonText(render(), i18n.t('retry')).onClick();
    render();
    await setImmediate();
    await check();
  }
  assert.equal(find(render(), 'form').length, 1);
  assert.equal(previews.length, 1);
  assert.ok(calls.every(entry => entry.method === 'GET'));
});

test('Malformed config POST never reports success or discards an unsaved draft', async ctx => {
  const invalid = [...malformedConfigs, ({ schema }) => ({ schema: schema.slice(0, -1), values: ordinary })];
  const replies = [...invalid];
  const { render, input, submit, calls, saved } = await revisionEditor(ctx, () => validPreview,
    ({ method }, initial) => method === 'GET' ? initial : { ...initial, ...replies.shift()?.(initial) });
  input('password', 'synthetic-draft');
  for (const _ of invalid) {
    submit();
    await setImmediate();
    assert.ok(find(render(), 'notice')[0].error);
    assert.equal(find(render(), 'input').find(i => i.type === 'password').value, 'synthetic-draft');
    assert.equal(saved.length, 0);
  }
  submit();
  await setImmediate();
  assert.equal(calls.length, invalid.length + 2);
  assert.equal(saved.length, 1);
});

test('A 503 cannot save; submitting rechecks the same draft and commits a valid patch once', async ctx => {
  const busy = { __status: 503, body: { error: 'state_lock_timeout' } };
  const replies = [busy, busy, validPreview];
  const { render, submit, check, input, calls, previews, saved } = await revisionEditor(ctx, () => replies.shift());
  input('password', 'synthetic-replacement');
  submit();
  await check();
  assert.equal(previews.length, 2);
  assert.equal(calls.length, 1);
  assert.ok(buttonText(render(), i18n.t('retry')));
  submit();
  submit();
  await check();
  await setImmediate();
  assert.equal(previews.length, 3);
  for (const { body } of previews) assert.deepEqual(body, { _revision: SHA_A, _preflight: ordinary });
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[1].body, { ...ordinary, token: 'synthetic-replacement', _revision: SHA_A });
  assert.equal(saved.length, 1);
  assert.deepEqual(saved[0].clearedSecrets, []);
  assert.equal(textOf(render()).includes(i18n.t('extCfgOriginChanged')), false);
});

test('Pending submit follows only its own input; a late reply cannot replace the new verdict or save twice', async ctx => {
  const slow = deferred(), latest = deferred();
  const replies = [validPreview, slow.promise, latest.promise];
  const { render, input, check, submit, calls, saved } = await revisionEditor(ctx, () => replies.shift());
  input('url', 'http://old.test/');
  await check();
  submit();
  input('url', 'http://api.test/v3');
  await check();
  submit();
  latest.resolve(validPreview);
  await setImmediate();
  render();
  await setImmediate();
  assert.equal(saved.length, 1);
  assert.deepEqual(calls.at(-1).body, { ...ordinary, endpoint: 'http://api.test/v3', _revision: SHA_A });
  slow.resolve({ ...validPreview, origin_changed: true });
  await setImmediate();
  assert.equal(textOf(render()).includes(i18n.t('extCfgOriginChanged')), false);
  assert.equal(calls.length, 2);
});

test('Submit during debounce waits for a new secret-loss warning; the next edit uses the saved revision', async ctx => {
  const changed = { ...validPreview, origin_changed: true };
  const { render, input, check, submit, calls, previews, saved } = await revisionEditor(ctx,
    ({ endpoint }, revision) => endpoint === ordinary.endpoint || revision === SHA_B ? validPreview : changed,
    ({ method }, initial) => method === 'GET' ? initial : { ...initial, revision: SHA_B,
      values: { ...ordinary, endpoint: 'http://other.test/', token: { configured: false } } });
  input('url', 'http://other.test/');
  assert.equal(buttonText(render(), i18n.t('extCfgSave')).disabled, false);
  submit();
  await check();
  assert.equal(calls.length, 1);
  assert.ok(textOf(render()).includes(i18n.t('extCfgOriginChanged')));
  submit();
  await setImmediate();
  assert.deepEqual(saved[0].clearedSecrets, ['token']);
  await check();
  assert.equal(previews.at(-1).body._revision, SHA_B);
  assert.equal(calls.length, 2);
});

test('Malformed preflight responses never permit writes, including a missing or unknown URL verdict', async ctx => {
  const replies = [
    Response.json(validPreview), { ...validPreview, revision: null },
    { ...validPreview, origin_changed: 'false' }, { ...validPreview, origin_status: [] },
    ...[{}, { endpoint: 'ok' }, { endpoint: 'opaque' }, { endpoint: 'http', token: 'https' },
      { endpoint: 'http', region: 'invalid' }].map(origin_status => ({ ...validPreview, origin_status })),
  ];
  const { render, check, submit, calls } = await revisionEditor(ctx, () => replies.shift());
  for (;;) {
    assert.equal(buttonText(render(), i18n.t('extCfgSave')).disabled, true);
    submit();
    assert.equal(calls.length, 1);
    if (!replies.length) break;
    buttonText(render(), i18n.t('retry')).onClick();
    await check();
  }
});

test('Conflicting revisions at preview or commit require reload and never replay a stale patch', async ctx => {
  let revision = SHA_A;
  const { render, submit, check, input, calls, previews, saved } = await revisionEditor(ctx,
    () => ({ ...validPreview, revision }), ({ method }, initial) => {
      if (method === 'GET') return { ...initial, revision };
      return { __status: 409, body: { error: 'config_changed' } };
    });
  input('password', 'unsaved');
  revision = SHA_B;
  submit();
  await setImmediate();
  assert.equal(saved.length, 0);
  assert.equal(calls[1].body._revision, SHA_A);
  assert.equal(find(render(), 'input').find(i => i.type === 'password').value, 'unsaved');
  submit();
  assert.equal(calls.length, 2);
  buttonText(render(), i18n.t('reload')).onClick();
  render();
  await setImmediate();
  revision = SHA_C;
  await check();
  assert.deepEqual(previews.at(-1).body, { _revision: SHA_B, _preflight: ordinary });
  assert.ok(buttonText(render(), i18n.t('reload')));
  submit();
  assert.equal(calls.filter(c => c.method === 'POST').length, 1);
  assert.equal(saved.length, 0);
});

test('Typed http://[V1.a]/ follows the running Hub verdict, never a client-side IPvFuture rule', async ctx => {
  const upper = 'http://[V1.a]/';
  const replies = [validPreview, { ...validPreview, origin_status: { endpoint: 'invalid' } }, validPreview, validPreview];
  const { input, check, submit, calls, render } = await revisionEditor(ctx, () => replies.shift());
  input('url', upper);
  await check();
  submit();
  assert.ok(textOf(render()).includes(i18n.t('extCfgUrlInvalid')));
  assert.equal(calls.length, 1);
  input('url', 'http://[v1.a]/');
  await check();
  input('url', upper);
  await check();
  submit();
  await setImmediate();
  assert.equal(calls.at(-1).body.endpoint, upper);
});

test('T4: ExtensionsHub announces only automatic secret loss after a config save', async ctx => {
  mockState.resetState({ extensions: [{ id: 'rag', name: 'RAG', version: '1', target: 'hub', managed: true,
    enabled: true, trusted: true, config_schema: [{ key: 'key', label: 'Key', type: 'secret' }] }] });
  setupEnv(ctx);
  const render = fixture(ctx, () => ExtensionsHub({ ready: true, localSetup: true, demo: false, epoch: 1 }));
  for (const clearedSecrets of [['key'], []]) {
    buttonText(render(), i18n.t('extActionConfigure')).onClick();
    find(render(), 'config-modal')[0].onSaved({ clearedSecrets });
    assert.ok(textOf(render()).includes(i18n.t(clearedSecrets.length ? 'extCfgSavedSecretsCleared' : 'extCfgSaved', { name: 'RAG' })));
    await setImmediate();
  }
});

test('BuildWithAgentModal validates ID, scaffolds, stages epoch-scoped prompt, and navigates to #commander', async ctx => {
  mockState.resetState({ epoch: 4 });
  extApi.consumeExtensionPrompt(-1);
  const { calls, loc } = setupEnv(ctx, ({ url }) => {
    if (url === '/api/extensions/scaffold') {
      return { ok: true, id: 'docs-rag', template: 'rag', path: '/data/extensions/docs-rag', files: ['extension.json', 'backend.py'] };
    }
    return {};
  });
  let scaffolded = null;
  const render = fixture(ctx, () => BuildWithAgentModal({
    inline: true, ready: true, localSetup: true, demo: false, epoch: 4,
    onScaffolded: res => { scaffolded = res; },
  }));
  let tree = render();
  const submitBtn = () => buttonText(render(), i18n.t('extBuildSubmit'));
  assert.equal(submitBtn().disabled, true);

  // Reserved and invalid IDs rejected.
  find(tree, 'input')[0].onInput({ currentTarget: { value: 'install' } });
  find(tree, 'textarea')[0].onInput({ currentTarget: { value: 'Search project docs.' } });
  assert.equal(submitBtn().disabled, true);
  assert.match(textOf(render()), new RegExp(i18n.t('extBuildIdReserved')));

  find(render(), 'input')[0].onInput({ currentTarget: { value: 'Bad_ID' } });
  assert.equal(submitBtn().disabled, true);

  // Valid ID submits scaffold and stages prompt for epoch 4.
  find(render(), 'input')[0].onInput({ currentTarget: { value: 'docs-rag' } });
  assert.equal(submitBtn().disabled, false);
  find(render(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.deepEqual(calls.at(-1).body, { id: 'docs-rag', template: 'rag' });
  assert.equal(scaffolded.id, 'docs-rag');
  assert.equal(loc.hash, '#commander');

  // Matching epoch consumes once; second read is empty.
  const prompt = extApi.consumeExtensionPrompt(4);
  assert.match(prompt, /docs\/extension-agent-guide\.md.*if present in the repository/);
  assert.match(prompt, /schema: 1/);
  assert.match(prompt, /ctx\.route\(/);
  assert.match(prompt, /ctx\.on_close\(fn\)/);
  assert.match(prompt, /python -S/);
  assert.match(prompt, /hyperade ext check/);
  assert.equal(extApi.consumeExtensionPrompt(4), '');

  // Mismatched epoch returns empty and clears slot.
  extApi.stageExtensionPrompt(4, 'secret prompt');
  assert.equal(extApi.consumeExtensionPrompt(5), '');
  assert.equal(extApi.consumeExtensionPrompt(4), '');

  // Copy prompt still enabled when !localSetup.
  const copied = [];
  patchGlobal(ctx, 'navigator', { clipboard: { writeText: async text => { copied.push(text); } } });
  const renderRemote = fixture(ctx, () => BuildWithAgentModal({ inline: true, ready: true, localSetup: false, demo: false, epoch: 4 }));
  find(renderRemote(), 'input')[0].onInput({ currentTarget: { value: 'docs-rag' } });
  find(renderRemote(), 'textarea')[0].onInput({ currentTarget: { value: 'Search docs.' } });
  assert.equal(buttonText(renderRemote(), i18n.t('extBuildSubmit')).disabled, true);
  assert.equal(buttonText(renderRemote(), i18n.t('extBuildCopy')).disabled, false);
  buttonText(renderRemote(), i18n.t('extBuildCopy')).onClick();
  await setImmediate();
  assert.equal(copied.length, 1);

  // apiDoc is bounded.
  const huge = extApi.buildAgentExtensionPrompt({ id: 'docs-rag', template: 'rag', goal: 'G', apiDoc: 'x'.repeat(20000) });
  assert.match(huge, /\.\.\.\[truncated\]/);
});

test('queryExtensionContext validates IDs, endpoints, request fields, and strict response schema', async ctx => {
  const { calls } = setupEnv(ctx, ({ url }) => {
    if (url.endsWith('/bad-keys')) return { items: [{ title: 't', source: 's', snippet: 'x', extra: 1 }] };
    if (url.endsWith('/bad-type')) return { items: [{ title: 't', source: 's', snippet: 123 }] };
    if (url.endsWith('/bad-root')) return { items: [], extra: true };
    if (url.endsWith('/huge')) return { items: [{ title: 't', source: 's', snippet: 'a'.repeat(33 * 1024) }] };
    return { items: [{ title: 'Auth', source: 'docs/auth.md', snippet: 'Use tokens.' }] };
  });
  await assert.rejects(() => extApi.queryExtensionContext('../x', 'context', { query: 'hi' }));
  await assert.rejects(() => extApi.queryExtensionContext('rag', '../context', { query: 'hi' }));
  await assert.rejects(() => extApi.queryExtensionContext('rag', '/context', { query: 'hi' }));
  await assert.rejects(() => extApi.queryExtensionContext('rag', 'a%2Fb', { query: 'hi' }));
  await assert.rejects(() => extApi.queryExtensionContext('rag', 'a\\b', { query: 'hi' }));
  await assert.rejects(() => extApi.queryExtensionContext('rag', 'context?x=1', { query: 'hi' }));
  await assert.rejects(() => extApi.queryExtensionContext('rag', 'context', { query: '   ' }));
  assert.equal(calls.length, 0);

  const ok = await extApi.queryExtensionContext('rag', 'v1/context', { query: ' auth ', workspace_id: '  ', max_items: 5 });
  assert.deepEqual(ok, { items: [{ title: 'Auth', source: 'docs/auth.md', snippet: 'Use tokens.' }] });
  assert.equal(calls[0].url, '/api/ext/rag/v1/context');
  assert.deepEqual(calls[0].body, { query: 'auth', max_items: 5 });

  await extApi.queryExtensionContext('rag', 'context', { query: 'auth', workspace_id: 'ws-1' });
  assert.deepEqual(calls[1].body, { query: 'auth', workspace_id: 'ws-1' });

  for (const ep of ['bad-keys', 'bad-type', 'bad-root', 'huge']) {
    await assert.rejects(() => extApi.queryExtensionContext('rag', ep, { query: 'auth' }), err => err.code === 'invalid_context_response');
  }

  // Trigger matching ignores emails.
  const providers = [{ id: 'rag', name: 'RAG', version: '1', target: 'hub', status: 'active', context_provider: { id: 'c', label: 'Docs', trigger: '@rag', description: '', endpoint: 'context' } }];
  assert.equal(extApi.matchContextTrigger('mail user@rag', providers), null);
  assert.equal(extApi.matchContextTrigger('check @ra', providers)?.providers.length, 1);
  const withQuery = extApi.matchContextTrigger('check @rag login flow', providers);
  assert.equal(withQuery?.query, 'login flow');
  assert.equal(extApi.stripTriggerMatch('check @rag login flow', withQuery), 'check');

  // Strict active + Hub-callable context provider filter.
  const cp = { id: 'c', label: 'Docs', trigger: '@rag', description: '', endpoint: 'context' };
  assert.equal(extApi.isExtensionContextActive({ id: 'rag', name: 'R', version: '1', target: 'hub', enabled: true, context_provider: cp }), false);
  assert.equal(extApi.isExtensionContextActive({ id: 'rag', name: 'R', version: '1', target: 'node', status: 'active', enabled: true, context_provider: cp }), false);
  assert.equal(extApi.isExtensionContextActive({ id: 'rag', name: 'R', version: '1', target: 'hub', status: 'active', enabled: false, context_provider: cp }), false);
  assert.equal(extApi.isExtensionContextActive({ id: 'rag', name: 'R', version: '1', target: 'both', status: 'active', enabled: true, context_provider: cp }), true);

  // Final serialized 32 KiB UTF-8 budget excludes items whose wrapper tags push the block past 32768 bytes.
  const meta = { id: 'rag', trigger: '@rag', label: 'Docs' };
  const exactRaw = { title: 't', source: 's', snippet: 'a'.repeat(32766) };
  assert.equal(extApi.contextItemBytes(exactRaw), 32768);
  const over = extApi.mergeAttachedContexts([], meta, [exactRaw]);
  assert.deepEqual(over.rows, []);
  assert.equal(over.added, 0);
  assert.equal(over.truncated, true);
  assert.equal(extApi.formatContextBlock([{ ...exactRaw, key: 'k', extId: 'rag', trigger: '@rag', label: 'Docs' }]), '');

  // Deleting a middle chip and adding an equal-length chip produces distinct monotonic keys.
  const three = extApi.mergeAttachedContexts([], meta, [
    { title: 'a', source: 's', snippet: '11' },
    { title: 'b', source: 's', snippet: '22' },
    { title: 'c', source: 's', snippet: '33' },
  ]);
  const droppedMiddle = [three.rows[0], three.rows[2]];
  const reAdded = extApi.mergeAttachedContexts(droppedMiddle, meta, [{ title: 'd', source: 's', snippet: '44' }]);
  assert.equal(new Set(reAdded.rows.map(r => r.key)).size, 3);
  assert.notEqual(reAdded.rows[2].key, three.rows[2].key);
});

test('CommanderView consumes staged Build-with-Agent prompt across thread reset and attaches/previews/clears @module context', async ctx => {
  const storage = new Map();
  patchGlobal(ctx, 'localStorage', { getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k) });
  patchGlobal(ctx, 'crypto', { getRandomValues: arr => arr.fill(7) });
  const providerExt = {
    id: 'rag', name: 'Docs RAG', version: '1.0.0', target: 'hub', status: 'active', enabled: true, trusted: true,
    context_provider: { id: 'ctx', label: 'Docs', trigger: '@rag', description: 'Search docs', endpoint: 'context' },
  };
  const disabledExt = {
    id: 'off', name: 'Off', version: '1.0.0', target: 'hub', status: 'untrusted', enabled: false,
    context_provider: { id: 'ctx', label: 'Off', trigger: '@off', description: '', endpoint: 'context' },
  };
  mockState.resetState({
    extensions: [providerExt, disabledExt],
    selection: { node: 'desk', adapter: 'codex', workspace: 'ws1', thread: 'old-thread' },
  });
  extApi.stageExtensionPrompt(1, 'Implement the extension now.');

  let ctxDeferred;
  const { calls } = setupEnv(ctx, ({ url }) => {
    if (url.endsWith('/threads')) return { threads: [] };
    if (url.endsWith('/workspaces')) return [{ id: 'ws1', name: 'Main' }];
    if (url.endsWith('/health')) return { online: true, capabilities: {} };
    if (url === '/api/ext/rag/context') {
      if (ctxDeferred) return ctxDeferred.promise;
      return { items: [{ title: 'Auth Guide', source: 'auth.md', snippet: 'Bearer tokens only.' }] };
    }
    if (url.endsWith('/turns')) return { thread_id: 'new-thread', turn_id: 'turn-1', status: 'running' };
    return {};
  });

  const target = { node: 'desk', adapter: 'codex' };
  const node = mockState.getState().nodes[0];
  let paneProps = {
    reviews: { sessions: new Map() }, target, selection: mockState.getState().selection, epoch: 1, offline: false,
    agent: node.adapters[0], node, roster: [node], computeOnly: [], maxCols: 1, primaryPaneId: 'primary',
    extraPanes: [], focusedPaneId: 'primary', indexCollapsed: false, workspaceTick: 0, sendingPanes: [], paneStatus: {},
    isPaneSending: () => false, isSplitPaneOffline: () => false, isSplitDiffCurrent: () => false, getPaneLocal: () => undefined,
    onAddNode: () => {}, onManage: () => {}, onToggleIndex: () => {}, onToggleSplit: () => {}, onAddPane: () => {},
    onClosePrimary: () => {}, onFocusPane: () => {}, onUpdatePane: () => {}, onClosePane: () => {},
    onPaneSending: () => {}, onPaneLocal: () => {}, onPaneStatus: () => {}, onOpenHandoff: () => {},
    onOpenFanout: () => {}, onOpenSplitDiff: () => {}, onCloseSplitDiff: () => {}, onClearPrimaryRace: () => {}, onNotice: () => {},
  };
  const syncProps = () => { paneProps = { ...paneProps, selection: mockState.getState().selection }; };
  const render = fixture(ctx, () => AgentPane(paneProps));

  // Initial mount on old-thread consumes prompt (via lazy extensionsApi) and clears thread/workspace.
  render();
  await setImmediate();
  assert.equal(extApi.consumeExtensionPrompt(1), '');
  assert.deepEqual(mockState.getState().selection, { node: 'desk', adapter: 'codex', workspace: '', thread: '' });
  syncProps();
  render();
  let tree = render();
  assert.equal(find(tree, 'textarea')[0].value, 'Implement the extension now.');

  // Open context popover: only active provider listed (untrusted excluded).
  find(tree, 'button').find(b => b['aria-label'] === i18n.t('cmdCtxAttach')).onClick();
  tree = render();
  const options = find(tree, 'option').filter(o => o.value === 'rag' || o.value === 'off');
  assert.deepEqual(options.map(o => o.value), ['rag']);

  // Fetch & attach context.
  find(tree, 'input').find(i => i['aria-label'] === i18n.t('cmdCtxQuery')).onInput({ currentTarget: { value: 'auth' } });
  find(render(), 'form').find(f => f.class === 'cmd-ctx-form').onSubmit({ preventDefault() {} });
  await setImmediate();
  tree = render();
  const chipBtn = find(tree, 'button').find(b => b['aria-label'] === i18n.t('cmdCtxPreview', { title: 'Auth Guide' }));
  assert.ok(chipBtn);

  // Preview toggles inert snippet display, and remove button strips chip (then re-attach to verify send).
  chipBtn.onClick();
  tree = render();
  assert.match(textOf(tree), /Bearer tokens only\./);
  find(tree, 'button').find(b => b['aria-label'] === i18n.t('cmdCtxRemove', { title: 'Auth Guide' })).onClick();
  tree = render();
  assert.equal(find(tree, 'button').find(b => b['aria-label'] === i18n.t('cmdCtxPreview', { title: 'Auth Guide' })), undefined);
  assert.doesNotMatch(textOf(tree), /Bearer tokens only\./);

  // Re-attach via popover and send.
  find(tree, 'button').find(b => b['aria-label'] === i18n.t('cmdCtxAttach')).onClick();
  find(render(), 'input').find(i => i['aria-label'] === i18n.t('cmdCtxQuery')).onInput({ currentTarget: { value: 'auth' } });
  find(render(), 'form').find(f => f.class === 'cmd-ctx-form').onSubmit({ preventDefault() {} });
  await setImmediate();
  tree = render();

  // Send includes formatted context block and clears chips after success.
  find(tree, 'form').find(f => !f.class).onSubmit({ preventDefault() {} });
  await setImmediate();
  const turnCall = calls.find(c => c.url.endsWith('/turns'));
  assert.match(turnCall.body.prompt, /<attached_context>/);
  assert.match(turnCall.body.prompt, /\[@rag \| Auth Guide \| auth\.md\]/);
  assert.match(turnCall.body.prompt, /Bearer tokens only\./);
  assert.match(turnCall.body.prompt, /Implement the extension now\.$/);
  syncProps();
  tree = render();
  assert.equal(find(tree, 'button').find(b => b['aria-label'] === i18n.t('cmdCtxPreview', { title: 'Auth Guide' })), undefined);

  // In-flight context request aborts when pane switches to demo.
  ctxDeferred = deferred();
  find(tree, 'button').find(b => b['aria-label'] === i18n.t('cmdCtxAttach')).onClick();
  find(render(), 'input').find(i => i['aria-label'] === i18n.t('cmdCtxQuery')).onInput({ currentTarget: { value: 'slow' } });
  find(render(), 'form').find(f => f.class === 'cmd-ctx-form').onSubmit({ preventDefault() {} });
  const ctxSignal = calls.at(-1).signal;
  mockState.getState().demo = true;
  render();
  assert.equal(ctxSignal.aborted, true);
  ctxDeferred.resolve({ items: [{ title: 'Late', source: 'late.md', snippet: 'Should not attach' }] });
  await setImmediate();
  assert.doesNotMatch(textOf(render()), /Should not attach/);
});

test('CommanderView preserves staged Build-with-Agent prompt across multi-workspace pick and clears on target/thread change', async ctx => {
  const storage = new Map();
  patchGlobal(ctx, 'localStorage', { getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k) });
  patchGlobal(ctx, 'crypto', { getRandomValues: arr => arr.fill(3) });
  mockState.resetState({
    selection: { node: 'desk', adapter: 'codex', workspace: '', thread: '' },
  });
  extApi.stageExtensionPrompt(1, 'Build multi-ws extension.');
  setupEnv(ctx, ({ url }) => {
    if (url.endsWith('/threads')) return { threads: [] };
    if (url.endsWith('/workspaces')) return [{ id: 'ws1', name: 'One' }, { id: 'ws2', name: 'Two' }];
    if (url.endsWith('/health')) return { online: true, capabilities: {} };
    return {};
  });
  const node = mockState.getState().nodes[0];
  let paneProps = {
    reviews: { sessions: new Map() }, target: { node: 'desk', adapter: 'codex' }, selection: mockState.getState().selection, epoch: 1, offline: false,
    agent: node.adapters[0], node, roster: [node], computeOnly: [], maxCols: 1, primaryPaneId: 'primary',
    extraPanes: [], focusedPaneId: 'primary', indexCollapsed: false, workspaceTick: 0, sendingPanes: [], paneStatus: {},
    isPaneSending: () => false, isSplitPaneOffline: () => false, isSplitDiffCurrent: () => false, getPaneLocal: () => undefined,
    onAddNode: () => {}, onManage: () => {}, onToggleIndex: () => {}, onToggleSplit: () => {}, onAddPane: () => {},
    onClosePrimary: () => {}, onFocusPane: () => {}, onUpdatePane: () => {}, onClosePane: () => {},
    onPaneSending: () => {}, onPaneLocal: () => {}, onPaneStatus: () => {}, onOpenHandoff: () => {},
    onOpenFanout: () => {}, onOpenSplitDiff: () => {}, onCloseSplitDiff: () => {}, onClearPrimaryRace: () => {}, onNotice: () => {},
  };
  const syncProps = () => {
    const sel = mockState.getState().selection;
    paneProps = { ...paneProps, target: { node: sel.node, adapter: sel.adapter }, selection: sel };
  };
  const render = fixture(ctx, () => AgentPane(paneProps));
  render();
  await setImmediate();
  let tree = render();
  assert.equal(find(tree, 'textarea')[0].value, 'Build multi-ws extension.');

  // Picking a workspace from empty workspace preserves the staged prompt once.
  const select = find(tree, 'select').find(s => s['aria-label'] === i18n.t('pickProject'));
  select.onChange({ currentTarget: { value: 'ws2' } });
  syncProps();
  render();
  assert.equal(find(render(), 'textarea')[0].value, 'Build multi-ws extension.');

  // Already on a new thread with a workspace keeps that workspace when consuming a new staged prompt.
  mockState.patchState({ tab: 'settings' });
  render();
  extApi.stageExtensionPrompt(1, 'Keep existing ws.');
  mockState.patchState({ tab: 'commander' });
  render();
  await setImmediate();
  assert.equal(mockState.getState().selection.workspace, 'ws2');
  assert.equal(find(render(), 'textarea')[0].value, 'Keep existing ws.');

  // Switching thread clears the staged prompt.
  mockState.selectCommander({ node: 'desk', adapter: 'codex', workspace: '', thread: '' });
  syncProps();
  render();
  mockState.patchState({ tab: 'settings' });
  render();
  extApi.stageExtensionPrompt(1, 'Clear on thread.');
  mockState.patchState({ tab: 'commander' });
  render();
  await setImmediate();
  assert.equal(find(render(), 'textarea')[0].value, 'Clear on thread.');
  mockState.selectCommander({ node: 'desk', adapter: 'codex', workspace: '', thread: 't-1' });
  syncProps();
  render();
  assert.equal(find(render(), 'textarea')[0].value, '');

  // Switching target clears the staged prompt.
  mockState.selectCommander({ node: 'desk', adapter: 'codex', workspace: '', thread: '' });
  syncProps();
  render();
  mockState.patchState({ tab: 'settings' });
  render();
  extApi.stageExtensionPrompt(1, 'Clear on target.');
  mockState.patchState({ tab: 'commander' });
  render();
  await setImmediate();
  assert.equal(find(render(), 'textarea')[0].value, 'Clear on target.');
  mockState.selectCommander({ node: 'desk', adapter: 'other', workspace: 'ws1', thread: '' });
  syncProps();
  render();
  assert.equal(find(render(), 'textarea')[0].value, '');
});

test('ExtensionsHub styles, ops.css, and new source files contain no leading-edge border or inset accent strip', async () => {
  for (const file of ['extensionsHub.css', 'ops.css', 'extensionsApi.ts', 'views/ExtensionsHub.tsx', 'views/ExtensionConfigForm.tsx', 'views/BuildWithAgentModal.tsx']) {
    const content = await read(file);
    assert.doesNotMatch(content, /\bborder-(?:left|inline-start)\b/i, file);
    assert.doesNotMatch(content, /\bbox-shadow\s*:[^;{}]*\binset\s+(?!0(?:px)?\s)\S+\s+0(?:px)?\b/i, file);
  }
});

test('settings and commander i18n dictionaries have matching keys and placeholders across locales', async () => {
  const placeholders = text => new Set(text.match(/\{\w+\}/g));
  for (const scope of ['settings', 'commander']) {
    const en = (await import(await moduleUrl(`i18n/${scope}/en.ts`))).default;
    const zh = (await import(await moduleUrl(`i18n/${scope}/zh-CN.ts`))).default;
    assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort(), scope);
    for (const key of Object.keys(en)) {
      assert.deepEqual(placeholders(en[key]), placeholders(zh[key]), `${scope}.${key}`);
    }
  }
});
