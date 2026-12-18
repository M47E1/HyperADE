import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { apiUrl, i18n, i18nUrl, moduleUrl } from './load.mjs';

test('paired Agent operations use target-node URLs and a real POST probe', async t => {
  const setup = await import(await moduleUrl('views/setupApi.ts', { '../api': apiUrl }));
  const calls = [];
  const previous = globalThis.location;
  globalThis.location = { origin: 'https://fixture.test' };
  t.after(() => { globalThis.location = previous; });
  t.mock.method(globalThis, 'fetch', async (path, request) => {
    calls.push([path.split('/agents/')[1], request.method ?? 'GET', request.body && JSON.parse(request.body)]);
    assert.match(path, /^\/api\/nodes\/remote-host\/agents\//);
    return Response.json({ probe_status: 'ready', latency_ms: 19 });
  });
  await setup.readAgentSetup('remote-host');
  await setup.rescanNode('remote-host');
  const command = 'C:\\Program Files\\Fixture\\agent.exe';
  await setup.changeAgentPath('remote-host', 'codex', command);
  await setup.changeAgentPath('remote-host', 'codex', null);
  const add = { action: 'add', id: 'fake', display_name: 'Fake', command, args: ['--acp'], test_first: true };
  await setup.changeNodeAcp('remote-host', add);
  await setup.changeNodeAcp('remote-host', { action: 'remove', id: 'fake' });
  assert.equal((await setup.probeAgent({ node: 'remote-host', adapter: 'codex' })).latency_ms, 19);
  assert.deepEqual(calls, [
    ['setup', 'GET', undefined], ['rescan', 'POST', {}],
    ['path', 'POST', { adapter_id: 'codex', path: command }], ['path', 'POST', { adapter_id: 'codex', path: null }],
    ['custom-acp', 'POST', add], ['custom-acp', 'POST', { action: 'remove', id: 'fake' }], ['codex/probe', 'POST', {}],
  ]);
});

test('setup errors prefer the gateway code, not its message, and preserve unmapped text', async ctx => {
  const { readSetup, setupError } = await import(await moduleUrl('views/setupApi.ts', { '../api': apiUrl }));
  const { ApiError } = await import(apiUrl);
  globalThis.location = { origin: 'https://fixture.test' };
  ctx.after(() => { delete globalThis.location; });
  const message = 'server detail {id}';
  ctx.mock.method(globalThis, 'fetch', async () => Response.json({ error: 'unsafe_executable', message }, { status: 400 }));
  await assert.rejects(readSetup(), err => err.message === message && setupError(err).includes('可执行文件'));
  const missing = await import(await moduleUrl('views/setupApi.ts', { '../api': apiUrl, '../i18n': i18nUrl + '#missing' }));
  assert.equal(missing.setupError(new ApiError(409, message, 'conflict')), message);
  for (const locale of ['en', 'zh-CN']) {
    await i18n.setLocale(locale);
    for (const [code, key] of Object.entries({ local_setup_only: 'manageLocal', unsafe_executable: 'localExe',
      adapter_busy: 'busyAgent', agent_config_write_failed: 'saveAgentError', conflict: 'duplicateId' })) {
      assert.equal(setupError(new ApiError(409, message, code)), i18n.t(key));
    }
    assert.equal(setupError(new ApiError(409, message, 'unmapped')), message);
    assert.equal(setupError(new Error(message)), message);
  }
});

test('diagnostic reasons are localized and older nodes can still supply a hint', async () => {
  const { diagnosticReason } = await import(await moduleUrl('views/setupApi.ts', { '../api': apiUrl }));
  for (const locale of ['en', 'zh-CN']) {
    await i18n.setLocale(locale);
    const row = { reason_text: 'safe detail', hint: 'legacy' };
    assert.match(diagnosticReason({ ...row, reason_code: 'timeout' }), locale === 'en' ? /timed out/ : /超时/);
    assert.match(diagnosticReason({ ...row, reason_code: 'not_in_path' }), /PATH/);
    assert.equal(diagnosticReason({ ...row, reason_code: 'new_code' }), row.reason_text);
    assert.equal(diagnosticReason({ hint: row.hint }), row.hint);
  }
});

test('native executable picker only sends the fixed message and handles success and cancellation', async t => {
  const messages = [];
  const saved = globalThis.window;
  const window = globalThis.window = new EventTarget();
  window.chrome = { webview: { postMessage: value => messages.push(value) } };
  t.after(() => { globalThis.window = saved; });
  const jsx = import.meta.resolve('preact/jsx-runtime');
  const icons = await moduleUrl('icons.tsx', { 'preact/jsx-runtime': jsx });
  const nativeUrl = await moduleUrl('native.tsx', { 'preact/jsx-runtime': jsx, './icons': icons });
  const picker = await import(await moduleUrl('nativePicker.ts', { './native': nativeUrl }));
  const picked = picker.pickExecutable();
  assert.equal(picker.pickExecutable(), picked);
  assert.deepEqual(messages, ['pick_executable']);
  window.dispatchEvent(new CustomEvent('hyperade:picked-file', { detail: { ok: true, path: 'fixture.exe' } }));
  assert.equal(await picked, 'fixture.exe');
  const cancelled = picker.pickExecutable();
  window.dispatchEvent(new CustomEvent('hyperade:picked-file', { detail: { ok: false, cancelled: true } }));
  assert.equal(await cancelled, null);
});

test('Agent manager stays lazy and exposes both tabs, a node picker, and test-before-add', async () => {
  const source = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
  for (const view of ['TopologyView', 'CommanderView', 'SetupPanel']) {
    assert.match(await source('views/' + view + '.tsx'), /lazy\(\(\) => withScope\('modals', import\('\.\/AgentManagerModal'\)\)\)/);
  }
  const modal = await source('views/AgentManagerModal.tsx');
  const panel = await source('views/SetupPanel.tsx');
  assert.match(panel, /item\.group !== 'custom'[\s\S]+setManage\(\{ initialAdapter: item\.id \}\)/);
  assert.match(panel, /<AgentManagerModal[^>]+initialAdapter=\{manage\.initialAdapter\}/);
  assert.match(modal, /initialAdapter=\{node\.id === nodeId \? initialAdapter : undefined\}/);
  assert.match(modal, /\[edit, setEdit\] = useState\(initialAdapter\)/);
  assert.match(modal, /setPath\(result\.adapter_paths\?\.\[initialAdapter\]/);
  for (const [key, label] of Object.entries({ targetNode: '目标节点', builtin: '内置 Agent', customAcp: '自定义 ACP',
    rescan: '重新检测', setPath: '指定程序路径', testAdd: '测试并添加', remove: '移除' })) {
    assert.ok(modal.includes("t('" + key + "')"), key);
    assert.equal(i18n.t(key), label);
  }
  assert.match(modal, /test_first: true/);
  assert.match(modal, /n\.kind === 'host'/);
  assert.match(modal, /browse=\{node\.transport === 'loopback' && isNative\(\)\}/);
});

test('native picker leaves the WebView callback before opening and rechecks trust before replying', async () => {
  const source = await readFile(new URL('../../desktop-shell-win/ShellWindow.cs', import.meta.url), 'utf8');
  const dispatch = source.split('case "pick_executable":')[1].split('private bool pickingExecutable')[0];
  assert.match(dispatch, /if \(pickingExecutable\) break;\s*pickingExecutable = true;[\s\S]*Dispatcher\.BeginInvoke\([^\n]*PickExecutableAsync\(core\)/);
  assert.doesNotMatch(dispatch, /await PickExecutableAsync/);
  const picker = source.split('private async Task PickExecutableAsync')[1].split('private async Task CreateShortcutAsync')[0];
  const guard = 'if (stopping.IsCancellationRequested || !Trusted(core.Source)) return;';
  assert.ok(picker.slice(0, picker.indexOf('ShowDialog(this)')).includes(guard));
  assert.ok(picker.slice(picker.indexOf('ShowDialog(this)'), picker.indexOf('core.ExecuteScriptAsync')).includes(guard));
  assert.match(picker, /finally \{ pickingExecutable = false; \}/);
});

test('Agent polling waits for its request and discards old-node results even if fetch resolves after abort', async t => {
  const pending = { diagnostics: [{ status: 'unverified' }] };
  const writes = [], effects = [], requests = [], timers = new Map();
  let states = 0;
  const fixture = {
    useState(value) { return [states++ === 0 ? pending : value, result => writes.push(result)]; },
    useEffect(effect) { effects.push(effect); },
    readAgentSetup(id, signal) {
      return new Promise(resolve => requests.push({ id, signal, resolve }));
    },
    setTimeout(callback) {
      const id = Symbol();
      timers.set(id, callback);
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
  };
  globalThis.__agentPollFixture = fixture;
  t.after(() => { delete globalThis.__agentPollFixture; });
  const stub = body => 'data:text/javascript,' + encodeURIComponent(body);
  const { NodeAgents } = await import(await moduleUrl('views/AgentManagerModal.tsx', {
    'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
    'preact/hooks': stub('export const { useState, useEffect } = globalThis.__agentPollFixture;'),
    '../api': apiUrl,
    '../native': stub('export const isNative = () => false;'),
    '../nativePicker': stub('export const pickExecutable = () => null;'),
    '../state': stub('export const refreshMesh = () => {}, useStore = () => [];'),
    '../types': stub('export const probeLabel = {};'),
    '../ui': stub('export const Modal = () => null, Notice = () => null;'),
    './setupApi': stub('export const { readAgentSetup } = globalThis.__agentPollFixture; export const changeAgentPath = null, changeNodeAcp = null, probeAgent = null, rescanNode = null, setupError = String, diagnosticReason = String;'),
  }, source => 'const { setTimeout, clearTimeout } = globalThis.__agentPollFixture;\n'
    + source.replace('function NodeAgents(', 'export function NodeAgents(')));
  function mount(id) {
    states = 0;
    NodeAgents({ id, tab: 'builtin', browse: false });
    const cleanup = effects.splice(0).map(effect => effect());
    return () => cleanup.forEach(dispose => dispose());
  }
  function tick() {
    const [[id, callback]] = timers;
    timers.delete(id);
    return callback();
  }

  const unmountOld = mount('old');
  const poll = tick();
  assert.deepEqual(requests.map(r => r.id), ['old', 'old']);
  assert.equal(timers.size, 0);
  unmountOld();
  const unmountNew = mount('new');
  assert.ok(requests[0].signal.aborted && requests[1].signal.aborted);
  requests[0].resolve({ diagnostics: [], marker: 'old initial' });
  requests[1].resolve({ diagnostics: [], marker: 'old poll' });
  await poll;
  assert.deepEqual(writes, []);
  assert.equal(timers.size, 1);
  requests[2].resolve(pending);
  await Promise.resolve();
  const next = tick();
  assert.equal(requests[3].id, 'new');
  assert.equal(timers.size, 0);
  requests[3].resolve(pending);
  await next;
  assert.deepEqual(writes, [pending, pending]);
  assert.equal(timers.size, 1);
  unmountNew();
  assert.equal(timers.size, 0);
});
