import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import test from 'node:test';
import { compileFunction } from 'node:vm';

const require = createRequire(import.meta.url);
const ts = require('typescript');
const { h, render } = require('preact');
const { act } = require('preact/test-utils');
const source = file => readFileSync(new URL('../src/' + file, import.meta.url), 'utf8');
const locale = (scope, lang) => JSON.parse(source('i18n/' + scope + '/' + lang + '.ts')
  .replace(/^export default /, '').replace(/;\s*$/, ''));
const labels = { ...locale('modals', 'en'), ...locale('settings', 'en') };
const t = (key, fields) => (labels[key] ?? key).replace(/\{(\w+)\}/g, (_, name) => fields[name]);

// Compile the lazy views and bridge; the network, store and dialog shell are test doubles.
const views = new Map();
function load(file, imports) {
  if (!views.has(file)) {
    const { outputText } = ts.transpileModule(source('views/' + file), {
      fileName: file,
      compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS,
        jsx: ts.JsxEmit.ReactJSX, jsxImportSource: 'preact' },
    });
    views.set(file, compileFunction(outputText, ['exports', 'require']));
  }
  const exports = {};
  views.get(file)(exports, id => imports[id] ?? require(id));
  return exports;
}

// Only the DOM operations used by Preact; no HTML parser, browser or real gateway.
class Element {
  childNodes = [];
  events = {};
  style = {};
  value = '';
  disabled = false;
  checked = false;
  onclick = null;
  oninput = null;
  onchange = null;
  onsubmit = null;
  ontoggle = null;
  constructor(name, data) {
    this.nodeType = name ? 1 : 3;
    this.localName = name;
    this.data = data;
  }
  get firstChild() { return this.childNodes[0] ?? null; }
  get nextSibling() {
    const siblings = this.parentNode?.childNodes;
    return siblings?.[siblings.indexOf(this) + 1] ?? null;
  }
  get textContent() { return this.data ?? this.childNodes.map(n => n.textContent).join(''); }
  appendChild(child) { this.insertBefore(child, null); }
  insertBefore(child, before) {
    if (child === before) return;
    child.parentNode?.removeChild(child);
    this.childNodes.splice(before ? this.childNodes.indexOf(before) : this.childNodes.length, 0, child);
    child.parentNode = this;
  }
  removeChild(child) {
    this.childNodes.splice(this.childNodes.indexOf(child), 1);
    child.parentNode = null;
  }
  setAttribute(key, value) { this[key] = value; }
  removeAttribute(key) { delete this[key]; }
  addEventListener(type, listener) { this.events[type] = listener; }
  removeEventListener(type) { delete this.events[type]; }
  fire(type) { this.events[type].call(this, { type, currentTarget: this, target: this, preventDefault() {} }); }
  all(name) { return [this, ...this.childNodes.flatMap(n => n.all(name))].filter(n => n.localName === name); }
}

async function flush(action) {
  await act(() => { action(); });
  await act(async () => { await new Promise(resolve => setImmediate(resolve)); });
}
function pending() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

const setupPath = '/api/setup/state';
const firewallPath = '/api/setup/firewall';
const cloudflarePath = '/api/onboarding/cloudflare';
const execPath = '/api/mesh/ephemeral/ephemeral-abc/exec';
const worker = () => ({ id: 'ephemeral-abc', name: 'Lab GPU', kind: 'ephemeral', online: true,
  ephemeral: { session_id: 'first', allow_commands: true, scopes: ['exec'] }, adapters: [] });
const execResult = overrides => ({
  ok: true, exit_code: 0, stdout: '', stderr: '',
  stdout_truncated: false, stderr_truncated: false, timed_out: false, duration_ms: 17,
  ...overrides,
});

function fixture(ctx) {
  const root = new Element('div');
  const previous = { document: globalThis.document, location: globalThis.location };
  globalThis.document = {
    createElement: name => new Element(name), createElementNS: (_, name) => new Element(name),
    createTextNode: data => new Element(null, data),
  };
  globalThis.location = { hostname: 'localhost' };
  ctx.after(() => {
    try { render(null, root); }
    finally {
      for (const [key, value] of Object.entries(previous)) {
        if (value === undefined) delete globalThis[key];
        else globalThis[key] = value;
      }
    }
  });
  const state = { mesh: { local_setup: true }, demo: false, switching: false, epoch: 1,
    connection: 'live', nodes: [], theme: {}, writes: 0, modeError: '' };
  const store = {
    getState: () => state, useStore: select => select(state),
    beginWrite: epoch => { assert.equal(epoch, state.epoch); state.writes++; return () => state.writes--; },
  };
  const setup = { diagnostics: [], custom_acp: [], wsl_running: [] };
  const calls = [];
  const routes = {
    [setupPath]: () => setup,
    [cloudflarePath]: () => ({ config: { enabled: false, port: 18091 }, demo_mode: state.demo }),
    '/api/mesh/ephemeral/quick-tunnel': () => ({ running: false, available: false }),
  };
  const apiFetch = async (path, init = {}) => {
    calls.push({ path, ...init });
    return routes[path]();
  };
  const imports = {
    'preact/compat': { lazy: () => () => null },
    '../kit': require('preact/hooks'), '../state': store, '../i18n': { t, lookup: t },
    '../api': { apiFetch, ApiError: class extends Error {}, errorText: err => err.message },
    '../ui': { Modal: 'main', Notice: 'aside' }, '../openIcons': { RefreshCw: () => null },
    '../agentDescription': { describedAdapters: [], defaultAgentDescription: () => '' },
    '../RefreshButton': { RefreshButton: 'button' }, '../types': { probeLabel: {} },
    '../routeApi': { readOnboardingQr: async () => ({ demo_mode: state.demo, reachable_from_phone: false }) },
    '../agentReady': {
      buildCloudflareAgentPrompt: () => '', copyAgentText: async () => true, detectClientOs: () => 'windows',
      dispatchPromptToLocalAgent: () => false, getOnlineLocalAgent: () => null,
      parseCloudflareAgentConfig: () => ({ ok: false, errorKey: 'arParseInvalidJson' }), readClipboardText: async () => null,
    },
    './colab.css': {},
  };
  imports['./demoSwitch'] = load('demoSwitch.ts', imports);
  imports['./setupApi'] = load('setupApi.ts', imports);
  const { useEffect, useState } = imports['../kit'];
  const setupImports = { ...imports, 'preact/hooks': { useEffect, useState } };
  const components = {
    setup: load('SetupPanel.tsx', setupImports).SetupPanel,
    qr: load('QrModal.tsx', setupImports).default,
    colab: load('ColabModal.tsx', imports).default,
  };
  const mount = (view, props) => flush(() => render(h(components[view],
    { ready: true, section: 'agents', demo: state.demo, close() {}, ...props }), root));
  const button = key => root.all('button').find(n => n.textContent === labels[key]);
  const requests = path => calls.filter(call => call.path === path);
  const input = value => flush(() => {
    const field = root.all('textarea')[0];
    field.value = value;
    field.fire('input');
  });
  return { root, state, store, routes, setup, mount, button, requests, input };
}

test('only a local owner can request a read-only firewall check; success, unsupported and error replace old results', async ctx => {
  const { root, state, mount, button, requests, routes } = fixture(ctx);
  state.mesh.local_setup = false;
  await mount('setup');
  assert.equal(button('firewallCheck'), undefined);
  state.mesh.local_setup = true;
  await mount('setup', { ready: false });
  assert.equal(button('firewallCheck'), undefined);
  await mount('setup');
  assert.equal(requests(firewallPath).length, 0);
  const wait = pending();
  routes[firewallPath] = () => wait.promise;
  const check = button('firewallCheck');
  await flush(() => { check.fire('click'); check.fire('click'); });
  assert.equal(requests(firewallPath).length, 1);
  assert.equal(requests(firewallPath)[0].method, 'GET');
  assert.equal(requests(firewallPath)[0].cache, 'no-store');
  assert.equal(check.disabled, true);
  const detail = 'Inbound rule <b>Lab GPU</b>', hint = 'Review inbound profiles';
  await flush(() => wait.resolve({ supported: true, status: 'allowed', detail, hint }));
  for (const value of [labels.firewallSupported, t('firewallStatus', { status: labels.firewallAllowed }), detail, hint])
    assert.ok(root.textContent.includes(value), value);
  assert.equal(root.all('b').length, 0);
  routes[firewallPath] = () => ({ supported: false, status: 'not_applicable', detail: '', hint: '' });
  await flush(() => button('firewallCheck').fire('click'));
  assert.ok(root.textContent.includes(labels.firewallUnsupported));
  assert.ok(!root.textContent.includes(detail) && !root.textContent.includes(hint));
  routes[firewallPath] = () => { throw new Error('gateway unavailable'); };
  await flush(() => button('firewallCheck').fire('click'));
  assert.match(root.textContent, /gateway unavailable/);
  assert.ok(!root.textContent.includes(labels.firewallUnsupported));
  assert.equal(button('firewallCheck').disabled, false);
  routes[firewallPath] = () => ({ supported: 'false', status: 'not_applicable' });
  await flush(() => button('firewallCheck').fire('click'));
  assert.ok(root.textContent.includes(labels.firewallInvalid));
  state.mesh.local_setup = false;
  await flush(() => button('firewallCheck').fire('click'));
  assert.equal(requests(firewallPath).length, 4);
});

test('firewall localizes known statuses, preserves future codes and validates optional text', async ctx => {
  const { root, mount, button, routes } = fixture(ctx);
  await mount('setup');
  const show = report => {
    routes[firewallPath] = () => report;
    return flush(() => button('firewallCheck').fire('click'));
  };
  for (const [status, label] of [['blocked', labels.firewallBlocked], ['missing', labels.firewallMissing],
    ['unknown', labels.firewallUnknown], ['future_status', 'future_status']]) {
    await show({ supported: true, status });
    assert.ok(root.textContent.includes(t('firewallStatus', { status: label })), status);
  }
  for (const report of [{ supported: false, status: 'unknown' }, { supported: true, status: 'not_applicable' }]) {
    await show(report);
    assert.ok(root.textContent.includes(labels.firewallUnsupported));
    assert.ok(!root.textContent.includes(labels.firewallSupported));
  }
  for (const invalid of [{ status: null }, { detail: [] }, { hint: 1 }]) {
    await show({ supported: true, status: 'allowed', ...invalid });
    assert.ok(root.textContent.includes(labels.firewallInvalid));
  }
});

test('WSL reads only the setup snapshot, preserves names as text and explains the empty list', async ctx => {
  const { root, setup, mount, requests, state } = fixture(ctx);
  setup.wsl_running = ['Ubuntu 24.04', 'Debian <b>开发</b>'];
  await mount('setup');
  assert.deepEqual(root.all('li').map(n => n.textContent), setup.wsl_running);
  assert.equal(root.all('b').length, 0);
  assert.ok(root.textContent.includes(labels.wslRunningHint));
  assert.equal(requests(setupPath)[0].cache, 'no-store');
  assert.equal(requests(firewallPath).length, 0);
  state.epoch++;
  setup.wsl_running = [];
  await mount('setup');
  assert.ok(root.textContent.includes(labels.wslEmpty));
  assert.ok(root.textContent.includes(labels.wslRunningHint));
  assert.equal(root.all('li').length, 0);
});

test('exec requires a connected, explicitly authorized temporary session, not an invite checkbox or archive', async ctx => {
  const { root, state, mount, requests } = fixture(ctx);
  state.mesh.archived_ephemeral = [{ ...worker(), archived_at: 'then', reason: 'expired' }];
  await mount('colab');
  await flush(() => {
    const checkbox = root.all('input').find(n => n.type === 'checkbox');
    checkbox.checked = true;
    checkbox.fire('change');
  });
  assert.equal(root.all('textarea').length, 0);
  for (const patch of [{ online: false }, { online: undefined }, { kind: 'host' }, { id: '../unexpected' },
    { ephemeral: undefined }, { ephemeral: { ...worker().ephemeral, allow_commands: false } },
    { ephemeral: { ...worker().ephemeral, allow_commands: 'true' } },
    { ephemeral: { ...worker().ephemeral, scopes: ['compute'] } }]) {
    state.nodes = [{ ...worker(), ...patch }];
    await mount('colab');
    assert.equal(root.all('textarea').length, 0);
  }
  state.nodes = [worker()];
  state.mesh.local_setup = false;
  await mount('colab');
  assert.equal(root.all('textarea').length, 0);
  state.mesh.local_setup = true;
  state.connection = 'offline';
  await mount('colab');
  assert.equal(root.all('textarea').length, 0);
  state.connection = 'live';
  state.demo = true;
  await mount('colab');
  assert.equal(root.all('textarea').length, 0);
  assert.equal(requests(execPath).length, 0);
});

test('exec posts exact argv once, locks pending work and treats stdout and stderr as text even for nonzero exits', async ctx => {
  const { root, state, routes, requests, input, mount, button } = fixture(ctx);
  state.nodes = [worker()];
  await mount('colab');
  const form = root.all('textarea')[0].parentNode.parentNode;
  for (const invalid of ['not JSON', '[]', '[" "]', '["app", 1]', '["app","\\u0000"]']) {
    await input(invalid);
    await flush(() => form.fire('submit'));
    assert.ok(root.textContent.includes(labels.execInvalid));
  }
  assert.equal(requests(execPath).length, 0);
  const argv = ['printf', '%s', '  a b "世界" \\ € & <text>  '];
  const wait = pending();
  routes[execPath] = () => wait.promise;
  await input(JSON.stringify(argv));
  await flush(() => { form.fire('submit'); form.fire('submit'); });
  assert.equal(requests(execPath).length, 1);
  const [request] = requests(execPath);
  assert.equal(request.method, 'POST');
  assert.equal(request.cache, 'no-store');
  assert.deepEqual(JSON.parse(request.body), { argv });
  assert.equal(button('execRunning').disabled, true);
  assert.equal(state.writes, 1);
  const stdout = '  <img src=x>\n<&>\n', stderr = '<script>text</script>\n';
  await flush(() => wait.resolve(execResult({ ok: false, exit_code: 7, stdout, stderr, stderr_truncated: true })));
  assert.ok(root.textContent.includes(t('execExit', { code: 7 })));
  assert.ok(root.textContent.includes(labels.truncated));
  assert.deepEqual(root.all('pre').map(n => n.textContent), [stdout, stderr]);
  assert.equal(root.all('img').length + root.all('script').length, 0);
  assert.equal(state.writes, 0);
  assert.equal(button('execRun').disabled, false);
  routes[execPath] = () => execResult({ ok: false, exit_code: null, timed_out: true, stdout: 'partial', stdout_truncated: true });
  await flush(() => form.fire('submit'));
  assert.ok(root.textContent.includes(t('execExit', { code: '—' })));
  assert.ok(root.textContent.includes(labels.execTimeout));
  assert.ok(root.textContent.includes(labels.truncated));
  assert.equal(root.all('pre')[0].textContent, 'partial');
  routes[execPath] = () => { throw Object.assign(new Error(), { code: 'ephemeral_task_timeout' }); };
  await flush(() => form.fire('submit'));
  assert.ok(root.textContent.includes(labels.execTimeout));
  assert.equal(root.all('pre').length, 0);
  routes[execPath] = () => execResult({ stdout: { type: 'img' } });
  await flush(() => form.fire('submit'));
  assert.ok(root.textContent.includes(labels.execFailed));
  assert.equal(root.all('pre').length, 0);
  routes[execPath] = () => execResult({ stdout: 'OK' });
  await flush(() => form.fire('submit'));
  assert.ok(root.textContent.includes(t('execExit', { code: 0 })));
  assert.ok(!root.textContent.includes(labels.truncated));
  assert.deepEqual(root.all('pre').map(n => n.textContent), ['OK', '']);
});

test('revocation blocks even a stale submit; a new session never inherits input or delayed output', async ctx => {
  const { root, state, mount, requests, routes, input } = fixture(ctx);
  state.nodes = [worker()];
  await mount('colab');
  await input('["nvidia-smi","-L"]');
  const form = root.all('textarea')[0].parentNode.parentNode;
  state.nodes[0].ephemeral.allow_commands = false;
  await flush(() => form.fire('submit'));
  assert.equal(requests(execPath).length, 0);
  state.nodes[0].ephemeral.allow_commands = true;
  const wait = pending();
  routes[execPath] = () => wait.promise;
  await flush(() => form.fire('submit'));
  state.nodes[0].ephemeral.session_id = 'second';
  await mount('colab');
  assert.equal(requests(execPath)[0].signal.aborted, true);
  await flush(() => wait.resolve(execResult({ stdout: 'old output' })));
  assert.equal(root.all('textarea')[0].value, '');
  assert.doesNotMatch(root.textContent, /old output/);
});

for (const view of ['setup', 'qr', 'tailscale']) {
  test(view + ': leave demo once, surface a resolved mode error, retry and refresh live data', async ctx => {
    const { root, state, store, mount, button, requests } = fixture(ctx);
    state.demo = true;
    state.mesh.local_setup = false;
    const wait = pending();
    let calls = 0;
    store.changeDemo = async (...args) => {
      assert.deepEqual(args, []);
      if (++calls === 1) { await wait.promise; state.modeError = 'mode switch declined'; }
      else { state.demo = false; state.modeError = ''; state.mesh.local_setup = true; }
    };
    await mount(view === 'setup' ? 'setup' : 'qr');
    if (view !== 'setup') {
      assert.ok(root.textContent.includes(labels.directTitle));
      assert.equal(requests(cloudflarePath).length, 0);
      const advanced = root.all('details').find(el => el.class === 'qr-advanced');
      assert.ok(!advanced.open);
      if (view === 'qr') await flush(() => { advanced.open = true; advanced.fire('toggle'); });
    }
    assert.equal(requests(setupPath).length + requests(firewallPath).length, 0);
    assert.equal(button('firewallCheck'), undefined);
    const key = view === 'setup' ? 'setupExitDemo' : 'qrExitDemo';
    const exit = button(key);
    await flush(() => { exit.fire('click'); exit.fire('click'); });
    assert.equal(calls, 1);
    assert.equal(exit.disabled, true);
    await flush(wait.resolve);
    assert.match(root.textContent, /mode switch declined/);
    await flush(() => button(key).fire('click'));
    if (view === 'setup') await mount('setup');
    assert.equal(calls, 2);
    assert.equal(button(key), undefined);
    if (view === 'qr') assert.equal(requests(cloudflarePath).length, 2);
  });
}

test('a stale demo button cannot switch a live gateway back to demo', async ctx => {
  const { store, mount, button } = fixture(ctx);
  let calls = 0;
  store.changeDemo = async () => { calls++; };
  await mount('setup', { demo: true });
  await flush(() => button('setupExitDemo').fire('click'));
  assert.equal(calls, 0);
});

test('locale keys and parameters match; no left accents or HTML output injection', () => {
  for (const scope of ['settings', 'modals']) {
    const en = locale(scope, 'en'), zh = locale(scope, 'zh-CN');
    assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort());
    const fields = text => (text.match(/\{\w+\}/g) ?? []).sort();
    for (const key of Object.keys(en)) assert.deepEqual(fields(en[key]), fields(zh[key]), key);
  }
  for (const file of ['SetupPanel.tsx', 'ColabModal.tsx', 'QrModal.tsx', 'colab.css']) {
    assert.doesNotMatch(source('views/' + file),
      /border-?(?:left|inline-?start)|box-?shadow\s*:[^;}\n]*inset|innerHTML/i, file);
  }
});
