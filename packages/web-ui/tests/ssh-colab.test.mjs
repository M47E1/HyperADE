import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, i18n, moduleUrl } from './load.mjs';

const { ApiError } = await import(apiUrl);
const sshApi = await import(await moduleUrl('sshApi.ts', { './api': apiUrl }));
const {
  SSH_ERROR_KEYS,
  SSH_ROOT,
  connectSshNode,
  formatSshError,
  listSshConfigHosts,
  listSshNodes,
  normalizeSshPayload,
  probeSshNode,
  reconnectSshNode,
  removeSshNode,
} = sshApi;

const readSrc = rel => readFile(new URL(`../src/${rel}`, import.meta.url), 'utf8');

function mockApi(t, reply = () => ({ ok: true })) {
  const requests = [];
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { origin: 'http://localhost' } });
  t.after(() => {
    if (saved) Object.defineProperty(globalThis, 'location', saved);
    else delete globalThis.location;
  });
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    requests.push({ url, ...init });
    const value = reply(url, init);
    return value instanceof Response ? value : Response.json(value);
  });
  return requests;
}

function placeholders(text) {
  return [...new Set(Array.from(text.matchAll(/\{(\w+)\}/g), m => m[1]))].sort();
}

test('normalizeSshPayload trims inputs, omits empty user, validates port bounds, and gates accept_new_host_key', () => {
  const minimal = normalizeSshPayload({ host: '  dev-box  ', user: '   ', port: '' });
  assert.deepEqual(minimal, { host: 'dev-box' });
  assert.equal('user' in minimal, false);
  assert.equal('name' in minimal, false);
  assert.equal('accept_new_host_key' in minimal, false);

  const omitted = normalizeSshPayload({ host: 'dev-box' });
  assert.deepEqual(omitted, { host: 'dev-box' });
  assert.deepEqual(normalizeSshPayload({ host: 'dev-box', port: '  ' }), omitted);
  for (const port of ['22', 22]) {
    assert.deepEqual(normalizeSshPayload({ host: 'dev-box', port }), { host: 'dev-box', port: 22 });
  }
  assert.equal('user' in omitted, false);

  assert.deepEqual(
    normalizeSshPayload(
      { host: ' gpu.local ', user: ' ops ', port: '1', name: ' Lab ' },
      { requireName: true, acceptNewHostKey: true },
    ),
    { host: 'gpu.local', port: 1, user: 'ops', name: 'Lab', accept_new_host_key: true },
  );
  assert.deepEqual(
    normalizeSshPayload({ host: 'gpu.local', port: 65535 }, { acceptNewHostKey: false }),
    { host: 'gpu.local', port: 65535 },
  );
  assert.equal(
    'accept_new_host_key' in normalizeSshPayload({ host: 'gpu.local' }, { acceptNewHostKey: false }),
    false,
  );
  assert.deepEqual(normalizeSshPayload({ host: 'ops@gpu.local', user: '' }), { host: 'ops@gpu.local' });

  const expectCode = (fn, code) => assert.throws(fn, err => err instanceof ApiError && err.code === code);
  for (const host of ['', '   ', '-oProxyCommand=x', 'bad host', 'a'.repeat(254)]) {
    expectCode(() => normalizeSshPayload({ host }), 'ssh_invalid_host');
  }
  for (const port of [0, 65536, -1, 22.5, '0', '65536', '22a', 'abc', '000022', null, true, [22]]) {
    expectCode(() => normalizeSshPayload({ host: 'box', port }), 'ssh_invalid_port');
  }
  expectCode(() => normalizeSshPayload({ host: 'ops@box', user: 'root' }), 'ssh_user_conflict');
  expectCode(() => normalizeSshPayload({ host: 'box', name: '   ' }, { requireName: true }), 'ssh_invalid_name');
});

test('sshApi calls exact endpoints, encodes cleanup_remote, and guards node IDs', async t => {
  const requests = mockApi(t, () => ({ ok: true }));
  const signal = new AbortController().signal;
  assert.equal(SSH_ROOT, '/api/mesh/ssh');

  await listSshNodes(signal);
  await listSshConfigHosts(signal);
  await probeSshNode({ host: 'box', port: 22, accept_new_host_key: true }, signal);
  await connectSshNode({ host: 'box', port: 2222, user: 'ops', name: 'Lab' }, signal);
  await reconnectSshNode('lab-1');
  await removeSshNode('lab-1');
  await removeSshNode('lab-1', false);
  await removeSshNode('lab 1/a', true);

  assert.deepEqual(
    requests.map(r => [r.method ?? 'GET', r.url, r.body ? JSON.parse(r.body) : undefined]),
    [
      ['GET', '/api/mesh/ssh', undefined],
      ['GET', '/api/mesh/ssh/config-hosts', undefined],
      ['POST', '/api/mesh/ssh/probe', { host: 'box', port: 22, accept_new_host_key: true }],
      ['POST', '/api/mesh/ssh', { host: 'box', port: 2222, user: 'ops', name: 'Lab' }],
      ['POST', '/api/mesh/ssh/lab-1/reconnect', {}],
      ['DELETE', '/api/mesh/ssh/lab-1?cleanup_remote=0', undefined],
      ['DELETE', '/api/mesh/ssh/lab-1?cleanup_remote=0', undefined],
      ['DELETE', '/api/mesh/ssh/lab%201%2Fa?cleanup_remote=1', undefined],
    ],
  );
  assert.equal(requests[0].signal, signal);
  assert.equal(requests[1].signal, signal);
  for (const bad of ['', '.', '..']) {
    assert.throws(() => reconnectSshNode(bad));
    assert.throws(() => removeSshNode(bad));
  }
});

test('formatSshError maps known codes in both locales and guards prototype keys', async t => {
  const previous = i18n.language;
  t.after(() => i18n.setLocale(previous));

  for (const locale of ['zh-CN', 'en']) {
    await i18n.setLocale(locale);
    for (const [code, key] of Object.entries(SSH_ERROR_KEYS)) {
      const expected = i18n.lookup(key);
      assert.equal(typeof expected, 'string', `missing ${locale} translation for ${key}`);
      assert.ok(expected.length > 0, `empty ${locale} translation for ${key}`);
      assert.equal(formatSshError(new ApiError(400, 'raw', code)), expected);
      assert.equal(formatSshError(code), expected);
    }
    for (const proto of ['__proto__', 'constructor', 'toString', 'valueOf', 'hasOwnProperty']) {
      assert.equal(formatSshError(proto), proto);
      assert.equal(formatSshError(new ApiError(400, 'fallback-detail', proto)), 'fallback-detail');
    }
  }
});

test('SshModal loads config hosts only when mounted and resets acceptHostKey on target edits', async () => {
  const app = await readSrc('App.tsx');
  assert.match(app, /\{dialog === 'ssh' && <SshModal\b/);

  const ssh = await readSrc('views/SshModal.tsx');
  assert.match(ssh, /const \[acceptHostKey, setAcceptHostKey\] = useState\(false\);/);
  const effectMatch = ssh.match(/useEffect\(\(\) => \{[\s\S]*?\n  \}, \[\]\);/);
  assert.ok(effectMatch, 'expected mount-only useEffect');
  assert.match(effectMatch[0], /listSshConfigHosts\(abort\.signal\)/);
  assert.match(effectMatch[0], /return \(\) => abort\.abort\(\);/);
  assert.equal((ssh.match(/\blistSshConfigHosts\(/g) ?? []).length, 1);

  assert.match(ssh, /function resetTrust\(\) \{[\s\S]*?setAcceptHostKey\(false\);/);
  for (const fn of ['onHostChange', 'onUserChange', 'onPortChange', 'onPickConfigHost']) {
    assert.match(ssh, new RegExp(`function ${fn}\\([^)]*\\) \\{[\\s\\S]*?resetTrust\\(\\);`));
  }
  assert.match(ssh, /onInput=\{e => onHostChange\(e\.currentTarget\.value\)\}/);
  assert.match(ssh, /onInput=\{e => onUserChange\(e\.currentTarget\.value\)\}/);
  assert.match(ssh, /onInput=\{e => onPortChange\(e\.currentTarget\.value\)\}/);
  assert.match(ssh, /onChange=\{e => onPickConfigHost\(e\.currentTarget\.value\)\}/);
});

test('ColabModal gates Quick Tunnel on availability, exposes RunPod tab, and keeps allow_commands ephemeral', async () => {
  const colab = await readSrc('views/ColabModal.tsx');
  assert.match(colab, /const \[allowCommands, setAllowCommands\] = useState\(false\);/);
  assert.match(colab, /if \(grantCommands\) payload\.allow_commands = true;/);
  assert.doesNotMatch(colab, /\b(?:localStorage|sessionStorage)\b/);
  assert.match(colab, /!demo && localSetup && qt && \(qt\.available \|\| qt\.running\)/);
  assert.match(colab, /toggleQuickTunnel\(true\)/);
  assert.match(colab, /toggleQuickTunnel\(false\)/);
  assert.match(colab, /const \[targetTab, setTargetTab\] = useState<'colab' \| 'runpod'>\('colab'\);/);
  assert.match(colab, /\['runpod', t\('tabRunpod'\)\]/);
  assert.match(colab, /role="tab"/);
  assert.match(colab, /role="tabpanel"/);
  assert.match(colab, /invite\.runpod_cmd/);
});

const dataMod = code => `data:text/javascript;base64,${Buffer.from(code).toString('base64')}`;
const hookMod = dataMod(`
  let slots, index, idSeq = 0;
  export function fixture(render) {
    const state = [];
    const view = () => { slots = state; index = 0; return render(); };
    view.dispose = () => state.forEach(item => item?.cleanup?.());
    return view;
  }
  export function useState(initial) {
    const i = index++, state = slots;
    if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial;
    return [state[i], next => { state[i] = typeof next === 'function' ? next(state[i]) : next; }];
  }
  export function useRef(initial) {
    const i = index++, state = slots;
    if (!(i in state)) state[i] = { current: initial };
    return state[i];
  }
  export function useId() {
    const i = index++, state = slots;
    if (!(i in state)) state[i] = 'id-' + (++idSeq);
    return state[i];
  }
  export function useEffect(fn, deps) {
    const i = index++, state = slots, prev = state[i];
    if (!prev || !deps || deps.some((d, j) => !Object.is(d, prev.deps[j]))) {
      prev?.cleanup?.();
      state[i] = { deps, cleanup: fn() };
    }
  }
`);
const { fixture } = await import(hookMod);
const jsxStub = dataMod('export const jsx = (type, props) => ({ type, props }), jsxs = jsx, Fragment = "fragment";');
const uiStub = dataMod('export const Modal = ({ children, ...p }) => ({ type: "dialog", props: { ...p, children } }), Notice = ({ children, ...p }) => ({ type: "notice", props: { ...p, children } });');
const stripCss = source => source.replace("import './colab.css';", '');
const walk = v => {
  if (Array.isArray(v)) return v.flatMap(walk);
  if (!v || typeof v !== 'object') return [];
  if (typeof v.type === 'function') return walk(v.type(v.props ?? {}));
  return [v, ...(v.props?.children !== undefined ? walk(v.props.children) : [])];
};
const textOf = v => {
  if (typeof v === 'string' || typeof v === 'number') return String(v);
  if (Array.isArray(v)) return v.map(textOf).join('');
  return v?.props?.children !== undefined ? textOf(v.props.children) : '';
};
const byType = (tree, type) => walk(tree).filter(n => n.type === type);
const flush = async () => { await Promise.resolve(); await setImmediate(); await Promise.resolve(); };
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};

test('SshModal resets acceptHostKey after failed probe/connect and guards prototype cleanup keys', async t => {
  const previousLocale = i18n.language;
  await i18n.setLocale('en');
  t.after(() => i18n.setLocale(previousLocale));

  const api = {
    hosts: [],
    nodes: [
      { id: 'constructor', name: 'Proto Node', host: '10.0.0.1', port: 22, online: true },
      { id: 'toString', name: 'Str Node', host: '10.0.0.2', online: false },
    ],
    probeCalls: [],
    connectCalls: [],
    removeCalls: [],
    probeImpl: async () => ({ ok: true, python_version: [3, 12] }),
    connectImpl: async p => ({ id: 'new', name: p.name }),
  };
  globalThis.__sshModalFixture = api;
  t.after(() => { delete globalThis.__sshModalFixture; });

  const { default: SshModal } = await import(await moduleUrl('views/SshModal.tsx', {
    'preact/jsx-runtime': jsxStub,
    '../kit': hookMod,
    '../ui': uiStub,
    '../state': dataMod('export const refreshMesh = async () => {};'),
    '../sshApi': dataMod(`
      import { ApiError } from ${JSON.stringify(apiUrl)};
      import { formatSshError, normalizeSshPayload } from ${JSON.stringify(await moduleUrl('sshApi.ts', { './api': apiUrl }))};
      export { formatSshError, normalizeSshPayload };
      const f = () => globalThis.__sshModalFixture;
      export const listSshConfigHosts = async () => ({ hosts: f().hosts });
      export const listSshNodes = async () => ({ nodes: f().nodes });
      export const probeSshNode = async p => { f().probeCalls.push(p); return f().probeImpl(p); };
      export const connectSshNode = async p => { f().connectCalls.push(p); return f().connectImpl(p); };
      export const reconnectSshNode = async () => ({ ok: true });
      export const removeSshNode = async (id, cleanup) => { f().removeCalls.push([id, cleanup]); return { ok: true }; };
    `),
  }, stripCss));

  const view = fixture(() => SshModal({ close: () => {} }));
  t.after(() => view.dispose());

  view();
  await flush();
  let tree = view();

  // #15: prototype-named node IDs default to unchecked and pass cleanup_remote=false.
  assert.deepEqual(byType(tree, 'div').filter(n => n.props.class === 'ssh-node-meta').map(textOf),
    ['10.0.0.1:22', '10.0.0.2']);
  assert.equal(byType(tree, 'input').find(n => n.props.type === 'number').props.value, '');
  const checkboxes = () => byType(tree, 'input').filter(n => n.props.type === 'checkbox');
  assert.equal(checkboxes().length, 3); // acceptHostKey + 2 nodes
  assert.equal(checkboxes()[0].props.checked, false);
  assert.equal(checkboxes()[1].props.checked, false);
  assert.equal(checkboxes()[2].props.checked, false);

  const removeButtons = () => byType(tree, 'button').filter(b => textOf(b) === i18n.lookup('sshRemove'));
  const prompts = [];
  const previousWindow = globalThis.window;
  globalThis.window = { confirm(message) { prompts.push(message); return true; } };
  t.after(() => { if (previousWindow === undefined) delete globalThis.window; else globalThis.window = previousWindow; });
  removeButtons()[0].props.onClick();
  await flush();
  tree = view();
  assert.deepEqual(api.removeCalls, [['constructor', false]]);
  assert.equal(prompts[0], i18n.t('sshRemoveConfirm', api.nodes[0]));

  // Explicitly checking cleanup for 'constructor' sends true without polluting Object.prototype.
  checkboxes()[1].props.onChange({ currentTarget: { checked: true } });
  tree = view();
  assert.equal(checkboxes()[1].props.checked, true);
  removeButtons()[0].props.onClick();
  await flush();
  tree = view();
  assert.deepEqual(api.removeCalls[1], ['constructor', true]);
  assert.equal(prompts[1], i18n.t('sshCleanupConfirm', api.nodes[0]));
  assert.equal(typeof Object.prototype.constructor, 'function');
  assert.equal(checkboxes()[1].props.checked, false);

  // Fill name + host, check acceptHostKey, fail probe -> acceptHostKey resets to false.
  const textInputs = byType(tree, 'input').filter(n => n.props.type === 'text');
  textInputs[0].props.onInput({ currentTarget: { value: 'Lab' } });
  textInputs[1].props.onInput({ currentTarget: { value: 'lab.local' } });
  tree = view();
  checkboxes()[0].props.onChange({ currentTarget: { checked: true } });
  tree = view();
  assert.equal(checkboxes()[0].props.checked, true);

  api.probeImpl = async () => { throw new Error('network_down'); };
  const testBtn = byType(tree, 'button').find(b => textOf(b) === i18n.lookup('sshTest'));
  testBtn.props.onClick();
  await flush();
  tree = view();
  assert.equal(api.probeCalls[0].accept_new_host_key, true);
  assert.equal('port' in api.probeCalls[0], false);
  assert.equal(checkboxes()[0].props.checked, false);

  // Re-check acceptHostKey, fail connect -> acceptHostKey resets to false.
  checkboxes()[0].props.onChange({ currentTarget: { checked: true } });
  tree = view();
  assert.equal(checkboxes()[0].props.checked, true);
  api.connectImpl = async () => { throw new Error('auth_failed'); };
  const form = byType(tree, 'form')[0];
  form.props.onSubmit({ preventDefault() {} });
  await flush();
  tree = view();
  assert.equal(api.connectCalls[0].accept_new_host_key, true);
  assert.equal(checkboxes()[0].props.checked, false);

  // Subsequent connect without re-checking must not send accept_new_host_key.
  api.connectImpl = async p => ({ id: 'ok', name: p.name });
  byType(tree, 'input').find(n => n.props.type === 'number').props.onInput({ currentTarget: { value: '22' } });
  tree = view();
  byType(tree, 'form')[0].props.onSubmit({ preventDefault() {} });
  await flush();
  tree = view();
  assert.equal('accept_new_host_key' in api.connectCalls[1], false);
  assert.equal(api.connectCalls[1].port, 22);
  assert.equal(byType(tree, 'input').find(n => n.props.type === 'number').props.value, '');

  // Validation errors in probe and connect must also reset acceptHostKey.
  const inputsAfter = () => byType(tree, 'input').filter(n => n.props.type === 'text');
  const portInput = () => byType(tree, 'input').find(n => n.props.type === 'number');
  inputsAfter()[1].props.onInput({ currentTarget: { value: 'lab.local' } });
  portInput().props.onInput({ currentTarget: { value: '99999' } });
  tree = view();
  checkboxes()[0].props.onChange({ currentTarget: { checked: true } });
  tree = view();
  assert.equal(checkboxes()[0].props.checked, true);
  byType(tree, 'button').find(b => textOf(b) === i18n.lookup('sshTest')).props.onClick();
  await flush();
  tree = view();
  assert.equal(api.probeCalls.length, 1);
  assert.equal(checkboxes()[0].props.checked, false);

  inputsAfter()[0].props.onInput({ currentTarget: { value: 'Bad' } });
  inputsAfter()[1].props.onInput({ currentTarget: { value: '-oBad=1' } });
  portInput().props.onInput({ currentTarget: { value: '22' } });
  tree = view();
  checkboxes()[0].props.onChange({ currentTarget: { checked: true } });
  tree = view();
  assert.equal(checkboxes()[0].props.checked, true);
  byType(tree, 'form')[0].props.onSubmit({ preventDefault() {} });
  await flush();
  tree = view();
  assert.equal(api.connectCalls.length, 2);
  assert.equal(checkboxes()[0].props.checked, false);
});

test('ColabModal resets allowCommands, invalidates invite on tunnel transitions, and locks actions during qtBusy', async t => {
  const previousLocale = i18n.language;
  await i18n.setLocale('en');
  t.after(() => i18n.setLocale(previousLocale));

  const savedClipboard = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  let copiedText = '';
  Object.defineProperty(globalThis, 'navigator', {
    configurable: true,
    value: { clipboard: { writeText: async text => { copiedText = text; } } },
  });
  t.after(() => {
    if (savedClipboard) Object.defineProperty(globalThis, 'navigator', savedClipboard);
    else delete globalThis.navigator;
  });

  const fixtureState = {
    store: {
      demo: false,
      mesh: {
        local_setup: true,
        archived_ephemeral: [{ id: 'ephemeral-old', name: 'Old Pod', reason: 'expired', archived_at: '2026-01-01T00:00:00Z' }],
      },
    },
    qtStatus: { available: true, version: '2026.1.0', install_cmd: '', running: true, url: 'https://a.trycloudflare.com', last_error: null },
    postImpl: null,
    inviteImpl: null,
    inviteCalls: [],
  };
  globalThis.__colabModalFixture = fixtureState;
  t.after(() => { delete globalThis.__colabModalFixture; });

  const { default: ColabModal } = await import(await moduleUrl('views/ColabModal.tsx', {
    'preact/jsx-runtime': jsxStub,
    'preact/hooks': hookMod,
    '../kit': hookMod,
    '../ui': uiStub,
    '../types': dataMod(''),
    '../state': dataMod('export const useStore = sel => sel(globalThis.__colabModalFixture.store);'),
    '../api': dataMod(`
      const f = () => globalThis.__colabModalFixture;
      export const errorText = err => err?.message || 'err';
      export const post = async (url, body) => f().postImpl(url, body);
      export const apiFetch = async (url, init) => {
        if (url === '/api/mesh/ephemeral/quick-tunnel') return f().qtStatus;
        if (url === '/api/mesh/ephemeral-invite') {
          const payload = JSON.parse(init.body);
          f().inviteCalls.push(payload);
          if (f().inviteImpl) return f().inviteImpl(payload);
          return {
            invite_token: '0'.repeat(64),
            expires_in: 300,
            endpoint_url: payload.endpoint_url || '',
            endpoint_mode: 'quick-tunnel',
            worker_sha256: '1'.repeat(64),
            quick_tunnel_cmd: 'cloudflared',
            colab_snippet: 'COLAB:' + payload.endpoint_url,
            runpod_cmd: 'RUNPOD:' + payload.endpoint_url,
            allow_commands: payload.allow_commands === true,
          };
        }
        throw new Error('unexpected ' + url);
      };
    `),
  }, stripCss));

  const view = fixture(() => ColabModal({ close: () => {} }));
  t.after(() => view.dispose());

  view();
  await flush();
  let tree = view();

  const allowBox = () => byType(tree, 'input').find(n => n.props.type === 'checkbox');
  const submitBtn = () => byType(tree, 'button').find(b => b.props.type === 'submit');
  const rejoinBtn = () => byType(tree, 'button').find(b => textOf(b) === i18n.lookup('rejoin'));
  const hasInvite = () => byType(tree, 'pre').length > 0;

  // Enable allowCommands and generate invite for tunnel A -> allowCommands resets to false.
  allowBox().props.onChange({ currentTarget: { checked: true } });
  tree = view();
  assert.equal(allowBox().props.checked, true);
  byType(tree, 'form')[0].props.onSubmit({ preventDefault() {} });
  await flush();
  tree = view();
  assert.equal(fixtureState.inviteCalls[0].allow_commands, true);
  assert.equal(fixtureState.inviteCalls[0].endpoint_url, 'https://a.trycloudflare.com');
  assert.equal(allowBox().props.checked, false);
  assert.equal(hasInvite(), true);

  // Copy cell to set copied notice.
  const copyBtn = byType(tree, 'button').find(b => textOf(b) === i18n.lookup('copyCell'));
  copyBtn.props.onClick();
  await flush();
  tree = view();
  assert.equal(copiedText, 'COLAB:https://a.trycloudflare.com');

  // Re-check allowCommands, then click Rejoin on archived node -> must omit allow_commands and reset checkbox.
  allowBox().props.onChange({ currentTarget: { checked: true } });
  tree = view();
  rejoinBtn().props.onClick();
  await flush();
  tree = view();
  assert.equal(fixtureState.inviteCalls[1].label, 'Old Pod');
  assert.equal('allow_commands' in fixtureState.inviteCalls[1], false);
  assert.equal(allowBox().props.checked, false);

  // Stop tunnel A: while in-flight, invite is cleared and Generate/Rejoin are disabled.
  const stopGate = deferred();
  fixtureState.postImpl = () => stopGate.promise;
  const stopBtn = byType(tree, 'button').find(b => textOf(b) === i18n.lookup('qtStop'));
  stopBtn.props.onClick();
  tree = view();
  assert.equal(hasInvite(), false);
  assert.equal(submitBtn().props.disabled, true);
  assert.equal(rejoinBtn().props.disabled, true);
  byType(tree, 'form')[0].props.onSubmit({ preventDefault() {} });
  await flush();
  assert.equal(fixtureState.inviteCalls.length, 2);
  stopGate.resolve({ available: true, version: '2026.1.0', install_cmd: '', running: false, url: null, last_error: null });
  await flush();
  tree = view();
  assert.equal(hasInvite(), false);
  assert.equal(submitBtn().props.disabled, false);

  // Start tunnel B: invite stays cleared and endpointUrl switches to B.
  fixtureState.postImpl = async () => ({
    available: true, version: '2026.1.0', install_cmd: '', running: true, url: 'https://b.trycloudflare.com', last_error: null,
  });
  const startBtn = byType(tree, 'button').find(b => textOf(b) === i18n.lookup('qtStart'));
  startBtn.props.onClick();
  await flush();
  tree = view();
  assert.equal(hasInvite(), false);
  byType(tree, 'form')[0].props.onSubmit({ preventDefault() {} });
  await flush();
  tree = view();
  assert.equal(fixtureState.inviteCalls[2].endpoint_url, 'https://b.trycloudflare.com');
  assert.equal('allow_commands' in fixtureState.inviteCalls[2], false);
  assert.equal(hasInvite(), true);

  // Failed tunnel toggle also clears stale invite.
  fixtureState.postImpl = async () => { throw new Error('stop_failed'); };
  byType(tree, 'button').find(b => textOf(b) === i18n.lookup('qtStop')).props.onClick();
  await flush();
  tree = view();
  assert.equal(hasInvite(), false);

  // Manual endpointUrl edit clears invite.
  byType(tree, 'form')[0].props.onSubmit({ preventDefault() {} });
  await flush();
  tree = view();
  assert.equal(hasInvite(), true);
  const urlInput = byType(tree, 'input').find(n => n.props.type === 'url');
  urlInput.props.onInput({ currentTarget: { value: 'https://c.trycloudflare.com' } });
  tree = view();
  assert.equal(hasInvite(), false);

  // Stale in-flight invite resolving after entering demo is ignored and clears managed endpointUrl.
  const notices = [];
  const staleView = fixture(() => ColabModal({ close: () => {}, onNotice: msg => notices.push(msg) }));
  t.after(() => staleView.dispose());
  staleView();
  await flush();
  let stTree = staleView();
  const stUrl = () => byType(stTree, 'input').find(n => n.props.type === 'url').props.value;
  const stHasInvite = () => byType(stTree, 'pre').length > 0;
  const stSubmit = () => byType(stTree, 'button').find(b => b.props.type === 'submit');
  const stLabel = () => byType(stTree, 'input').find(n => n.props.type === 'text');
  const stErrors = () => byType(stTree, 'notice').filter(n => n.props.error);
  const makeInvite = url => ({
    invite_token: '2'.repeat(64), expires_in: 300, endpoint_url: url, endpoint_mode: 'quick-tunnel',
    worker_sha256: '3'.repeat(64), quick_tunnel_cmd: 'cloudflared',
    colab_snippet: 'COLAB:' + url, runpod_cmd: 'RUNPOD:' + url, allow_commands: false,
  });

  assert.equal(stUrl(), 'https://a.trycloudflare.com');
  const demoGate = deferred();
  fixtureState.inviteImpl = () => demoGate.promise;
  byType(stTree, 'form')[0].props.onSubmit({ preventDefault() {} });
  stTree = staleView();
  assert.equal(stSubmit().props.disabled, true);
  assert.equal(stLabel().props.disabled, true);
  fixtureState.store.demo = true;
  staleView();
  stTree = staleView();
  assert.equal(stUrl(), '');
  demoGate.resolve(makeInvite('https://a.trycloudflare.com'));
  await flush();
  stTree = staleView();
  assert.equal(stHasInvite(), false);
  assert.equal(stLabel().props.disabled, false);
  assert.equal(stSubmit().props.disabled, true);
  assert.deepEqual(notices, []);
  // Submitting while in demo must not invoke invite API.
  let blockedCalls = 0;
  fixtureState.inviteImpl = () => { blockedCalls += 1; return Promise.resolve(makeInvite('https://x.trycloudflare.com')); };
  byType(stTree, 'form')[0].props.onSubmit({ preventDefault() {} });
  await flush();
  assert.equal(blockedCalls, 0);
  fixtureState.qtStatus = { available: true, version: '2026.1.0', install_cmd: '', running: false, url: null, last_error: null };
  fixtureState.store.demo = false;
  stTree = staleView();
  await flush();
  stTree = staleView();
  assert.equal(stHasInvite(), false);
  assert.equal(stSubmit().props.disabled, false);

  // Stale in-flight invite resolving after !localSetup is ignored and preserves manual endpointUrl.
  byType(stTree, 'input').find(n => n.props.type === 'url').props.onInput({ currentTarget: { value: 'https://manual.example.test' } });
  stTree = staleView();
  const remoteGate = deferred();
  fixtureState.inviteImpl = () => remoteGate.promise;
  byType(stTree, 'form')[0].props.onSubmit({ preventDefault() {} });
  stTree = staleView();
  fixtureState.store.mesh.local_setup = false;
  staleView();
  stTree = staleView();
  assert.equal(stUrl(), 'https://manual.example.test');
  remoteGate.resolve(makeInvite('https://manual.example.test'));
  await flush();
  stTree = staleView();
  assert.equal(stHasInvite(), false);
  assert.equal(stUrl(), 'https://manual.example.test');
  assert.equal(stLabel().props.disabled, false);
  assert.equal(stSubmit().props.disabled, true);
  assert.deepEqual(notices, []);

  // Stale in-flight invite rejection after entering demo does not set error notice.
  fixtureState.store.mesh.local_setup = true;
  stTree = staleView();
  await flush();
  stTree = staleView();
  const errGate = deferred();
  fixtureState.inviteImpl = () => errGate.promise;
  byType(stTree, 'form')[0].props.onSubmit({ preventDefault() {} });
  stTree = staleView();
  fixtureState.store.demo = true;
  stTree = staleView();
  errGate.reject(new Error('stale_boom'));
  await flush();
  stTree = staleView();
  assert.equal(stErrors().length, 0);
  assert.equal(stLabel().props.disabled, false);
  assert.equal(stSubmit().props.disabled, true);
});

test('ComputeModal renders OpenAI copy controls only when ready with fallback on clipboard failure', async () => {
  const compute = await readSrc('views/ComputeModal.tsx');
  assert.match(compute, /info\.openai_proxy_ready && info\.base_url && info\.compute_token && /);
  const blockStart = compute.indexOf('info.openai_proxy_ready && info.base_url && info.compute_token');
  const blockEnd = compute.indexOf('{info.env_snippet', blockStart);
  const block = compute.slice(blockStart, blockEnd);
  assert.match(block, /OPENAI_BASE_URL/);
  assert.match(block, /OPENAI_API_KEY/);
  assert.match(block, /copyText\(info\.base_url,[\s\S]*?t\('copyManual'\)\)/);
  assert.match(block, /copyText\(info\.compute_token,[\s\S]*?t\('copyManual'\)\)/);
  assert.doesNotMatch(block, /<button[^>]*class="primary"/);
  assert.match(compute, /try \{\s*await navigator\.clipboard\.writeText\(text\);\s*onDone\(true\);\s*\} catch \{\s*onDone\(false\);\s*\}/);
});

test('colab.css and B2-11 modal TSX contain no left-side accent border or bar', async () => {
  const pattern = new RegExp(
    [
      '\\b(?:border-(?:left|inline-start)(?:-(?:width|color|style))?|border(?:Left|InlineStart)(?:Width|Color|Style)?)[\'"]?\\s*:',
      '\\bborder-l(?:-[\\w\\[\\]-]+)?(?=[\\s\'";])',
      '\\bbox-shadow\\s*:[^;{}]*\\binset\\s+[1-9]\\d*px\\s+0(?:px)?\\s+0(?:px)?\\b',
      '\\b(?:left[-_ ]accent(?:[-_ ]bar)?|accent[-_ ](?:bar|left|rail)|accentBar)\\b',
    ].join('|'),
    'i',
  );
  for (const rel of ['views/colab.css', 'views/SshModal.tsx', 'views/ColabModal.tsx', 'views/ComputeModal.tsx']) {
    const raw = await readSrc(rel);
    const code = raw.replace(/\/\*[\s\S]*?\*\//g, '');
    assert.equal(pattern.test(code), false, `unexpected left-edge accent styling in ${rel}`);
  }
});

test('modals and shell i18n pairs share identical keys and placeholder sets', async () => {
  for (const scope of ['modals', 'shell']) {
    const en = (await import(await moduleUrl(`i18n/${scope}/en.ts`))).default;
    const zh = (await import(await moduleUrl(`i18n/${scope}/zh-CN.ts`))).default;
    const enKeys = Object.keys(en).sort();
    const zhKeys = Object.keys(zh).sort();
    assert.deepEqual(enKeys, zhKeys, `${scope} key mismatch`);
    for (const key of enKeys) {
      assert.equal(typeof en[key], 'string', `${scope}/en.${key} must be string`);
      assert.equal(typeof zh[key], 'string', `${scope}/zh-CN.${key} must be string`);
      assert.deepEqual(placeholders(en[key]), placeholders(zh[key]), `${scope}.${key} placeholder mismatch`);
    }
  }
});
