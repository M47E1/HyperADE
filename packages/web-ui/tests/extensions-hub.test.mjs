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
`);
const { fixture } = await import(hooksUrl);

const stateUrl = data(`
  const blank = { approvals: [], artifacts: [], revision: 0 };
  const defaultNodes = () => [{ id: 'desk', name: 'Desk', online: true, adapters: [{ id: 'codex' }, { id: 'other' }] }];
  const state = {
    tab: 'commander', epoch: 1, demo: false, recovery: 0, pendingApprovals: 0,
    mesh: { local_setup: true }, extensions: [], extensionsError: '', extensionsLoading: false,
    selection: { node: 'desk', adapter: 'codex', workspace: '', thread: '' },
    nodes: defaultNodes(), threads: new Map(), busy: new Map(), running: new Map(),
  };
  export const log = { refreshes: 0, receipts: [], selections: [], controls: [] };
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
  'preact/jsx-runtime': jsx, 'preact/hooks': hooksUrl, '../extensionsApi': extApiUrl, '../state': stateUrl, '../ui': uiUrl,
});
const { ExtensionConfigForm, buildConfigPayload } = await import(cfgUrl);
const buildUrl = await moduleUrl('views/BuildWithAgentModal.tsx', {
  'preact/jsx-runtime': jsx, 'preact/hooks': hooksUrl, '../extensionsApi': extApiUrl, '../state': stateUrl, '../ui': uiUrl,
});
const { BuildWithAgentModal } = await import(buildUrl);
const hubUrl = await moduleUrl('views/ExtensionsHub.tsx', {
  'preact/jsx-runtime': jsx, 'preact/hooks': hooksUrl, '../extensionsApi': extApiUrl, '../state': stateUrl, '../ui': uiUrl,
  '../IconsExtra': data('export const RefreshCw = "i";'),
  '../RefreshButton': data('export const RefreshButton = "button";'),
  './BuildWithAgentModal': data('export const BuildWithAgentModal = "build-modal";'),
  './ExtensionConfigForm': data('export const ExtensionConfigForm = "config-modal";'),
}, src => src.replace("import '../extensionsHub.css';", ''));
const { ExtensionsHub } = await import(hubUrl);

const opsUrl = await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl });
const hUrl = await moduleUrl('splitHelpers.ts');
const { AgentPane } = await import(await moduleUrl('views/CommanderView.tsx', {
  'preact/jsx-runtime': jsx, 'preact/hooks': hooksUrl,
  'preact/compat': data('export const lazy = () => "lazy", memo = f => f, Suspense = ({ children }) => children;'),
  '../api': apiUrl, '../commanderOpsApi': opsUrl, '../routeApi': routeApiUrl, '../state': stateUrl, '../types': typesUrl,
  '../ui': uiUrl, '../uiCore': data('export const Notice = "notice";'),
  '../handoff': data('export const subscribeHandoffs = () => () => {}, takeHandoffs = () => [];'),
  '../extensionsApi': extApiUrl,
  '../icons': data('export const Sparkles = "i", Square = "i", X = "i";'),
  '../IconsExtra': data('export const ArrowLeft="i",ArrowLeftRight="i",ArrowUp="i",ChevronDown="i",ChevronRight="i",Clock="i",FolderKanban="i",Network="i",Paperclip="i",Plus="i",RefreshCw="i",Route="i",Save="i",Search="i";'),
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
await i18n.setLocale('en');

function patchGlobal(ctx, key, value) {
  const saved = Object.getOwnPropertyDescriptor(globalThis, key);
  Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  ctx.after(() => (saved ? Object.defineProperty(globalThis, key, saved) : delete globalThis[key]));
}

function setupEnv(ctx, handler) {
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

test('ExtensionsHub catalog installs with trust:false by default, caches findings, and surfaces scan_failed', async ctx => {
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
  assert.deepEqual(calls.at(-1).body, { id: 'rag-mod', version: '0.2.0', trust: false });

  // Success path sends trust:false, updates list, and caches warning finding for trust modal.
  failScan = false;
  buttonText(tree, i18n.t('extCatInstall')).onClick();
  await setImmediate();
  find(render(), 'button').find(b => b.role === 'tab' && textOf(b.children) === i18n.t('extHubTabInstalled')).onClick();
  tree = render();
  buttonText(tree, i18n.t('extActionEnable')).onClick();
  tree = render();
  const dialog = find(tree, 'dialog')[0];
  assert.ok(dialog);
  assert.match(textOf(dialog.children), /Uses urllib/);
  assert.match(textOf(dialog.children), new RegExp(SHA_A));
  // Confirm disabled until warning checkbox is ticked.
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  find(tree, 'input').find(i => i.type === 'checkbox').onChange({ currentTarget: { checked: true } });
  tree = render();
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, false);
});

test('ExtensionsHub trust modal handles 409/403, empty sha256, error findings, and hides Remove for external extensions', async ctx => {
  mockState.resetState({
    extensions: [
      { id: 'ext-managed', name: 'Managed', version: '1.0.0', target: 'hub', status: 'untrusted', enabled: false, trusted: false, managed: true, sha256: SHA_A, needs_trust_confirmation: true },
      { id: 'ext-external', name: 'External', version: '1.0.0', target: 'hub', status: 'active', enabled: true, trusted: true },
      { id: 'ext-drifted', name: 'Drifted', version: '1.0.0', target: 'hub', status: 'disabled', enabled: false, trusted: true, sha256: SHA_A, needs_trust_confirmation: false },
      { id: 'ext-nosha', name: 'NoSha', version: '1.0.0', target: 'hub', status: 'disabled', enabled: false, trusted: false, sha256: '', needs_trust_confirmation: true },
      { id: 'ext-errfind', name: 'ErrFind', version: '1.0.0', target: 'hub', status: 'disabled', enabled: false, trusted: false, sha256: SHA_A, needs_trust_confirmation: true, findings: [{ severity: 'error', code: 'shell_exec', path: 'backend.py', line: 2, message: 'Bad shell' }] },
    ],
  });
  let toggleStep = 0;
  const { calls } = setupEnv(ctx, ({ url, method }) => {
    if (url === '/api/extensions/ext-drifted/toggle' && toggleStep === 0) {
      toggleStep++;
      return { __status: 409, body: { error: 'trust_confirmation_required', needs_trust_confirmation: true, sha256: SHA_B } };
    }
    if (url.endsWith('/toggle') || method === 'DELETE') return { hub: mockState.getState().extensions, node: [] };
    return {};
  });
  let confirmCalled = false;
  patchGlobal(ctx, 'confirm', () => { confirmCalled = true; return true; });

  const render = fixture(ctx, () => ExtensionsHub({ ready: true, localSetup: true, demo: false, epoch: 1 }));
  let tree = render();
  // Only managed extension has a Remove button.
  assert.equal(find(tree, 'button').filter(b => textOf(b.children).trim() === i18n.t('remove')).length, 1);

  // Removing opens modal (never window.confirm) and issues DELETE on confirm.
  buttonText(tree, i18n.t('remove')).onClick();
  tree = render();
  assert.equal(confirmCalled, false);
  buttonText(tree, i18n.t('extRemoveConfirm')).onClick();
  await setImmediate();
  assert.equal(calls.at(-1).method, 'DELETE');
  assert.equal(calls.at(-1).url, '/api/extensions/ext-managed');
  render();

  // Untrusted/drifted ext opens modal on 409 with SHA_B and sends confirm_trust_sha256.
  mockState.resetState({
    extensions: [
      { id: 'ext-drifted', name: 'Drifted', version: '1.0.0', target: 'hub', status: 'disabled', enabled: false, trusted: true, sha256: SHA_A, needs_trust_confirmation: false },
      { id: 'ext-nosha', name: 'NoSha', version: '1.0.0', target: 'hub', status: 'disabled', enabled: false, trusted: false, sha256: '', needs_trust_confirmation: true },
      { id: 'ext-errfind', name: 'ErrFind', version: '1.0.0', target: 'hub', status: 'disabled', enabled: false, trusted: false, sha256: SHA_A, needs_trust_confirmation: true, findings: [{ severity: 'error', code: 'shell_exec', path: 'backend.py', line: 2, message: 'Bad shell' }] },
    ],
  });
  const render2 = fixture(ctx, () => ExtensionsHub({ ready: true, localSetup: true, demo: false, epoch: 1 }));
  tree = render2();
  const enableBtns = find(tree, 'button').filter(b => textOf(b.children).trim() === i18n.t('extActionEnable'));
  enableBtns[0].onClick();
  await setImmediate();
  tree = render2();
  assert.match(textOf(find(tree, 'dialog')[0].children), new RegExp(SHA_B));
  buttonText(tree, i18n.t('extTrustConfirm')).onClick();
  await setImmediate();
  assert.deepEqual(calls.at(-1).body, { enabled: true, confirm_trust_sha256: SHA_B });
  render2();

  // Empty sha256 disables confirm button.
  find(render2(), 'button').filter(b => textOf(b.children).trim() === i18n.t('extActionEnable'))[1].onClick();
  tree = render2();
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  assert.match(textOf(find(tree, 'dialog')[0].children), new RegExp(i18n.t('extErrUnsafeTree').replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));
  buttonText(tree, i18n.t('cancel')).onClick();

  // Blocking error finding disables confirm button even with valid sha256.
  find(render2(), 'button').filter(b => textOf(b.children).trim() === i18n.t('extActionEnable'))[2].onClick();
  tree = render2();
  assert.equal(buttonText(tree, i18n.t('extTrustConfirm')).disabled, true);
  assert.match(textOf(find(tree, 'dialog')[0].children), /Bad shell/);

  // Non-local hides mutation buttons.
  const renderRemote = fixture(ctx, () => ExtensionsHub({ ready: true, localSetup: false, demo: false, epoch: 1 }));
  assert.equal(find(renderRemote(), 'button').filter(b => b.role === 'switch').length, 0);
});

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
  const { calls } = setupEnv(ctx, ({ url, method }) => {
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
    return { schema, values: {} };
  });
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
  let tree = render();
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
    endpoint: 'https://example.invalid/api',
    label: 'Docs',
    top_k: 8,
    strict: true,
    mode: 'deep',
  });
  assert.equal('api_key' in calls.at(-1).body, false);
  assert.equal('req_key' in calls.at(-1).body, false);

  // Clicking Clear on optional secret sends null; typing new value into required secret sends string.
  tree = render();
  const clearBtns = find(tree, 'button').filter(b => textOf(b.children).trim() === i18n.t('clear'));
  clearBtns[0].onClick();
  find(render(), 'input').filter(i => i.type === 'password')[1].onInput({ currentTarget: { value: 'synthetic-token' } });
  find(render(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.equal(calls.at(-1).body.api_key, null);
  assert.equal(calls.at(-1).body.req_key, 'synthetic-token');

  // Pure helper: clearing required secret fails validation; invalid number/url fail; optional blanks omit.
  const bad = buildConfigPayload(
    schema,
    { endpoint: 'ftp://bad.invalid', label: '', top_k: 'NaN', strict: false, mode: 'fast', api_key: '', req_key: '' },
    { req_key: true },
    { req_key: true },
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
  assert.match(prompt, /docs\/extension-agent-guide\.md/);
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
    reviews: new Map(), target, selection: mockState.getState().selection, epoch: 1, offline: false,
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
