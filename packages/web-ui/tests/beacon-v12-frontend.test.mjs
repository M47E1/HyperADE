import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import postcss from 'postcss';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const data = s => 'data:text/javascript;base64,' + Buffer.from(s).toString('base64');
const target = { node: 'desk', adapter: 'codex' };
const deps = {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/hooks': import.meta.resolve('preact/hooks'),
  '../api': apiUrl, '../types': typesUrl, '../ui': data('export const Modal="dialog", Notice="notice";'),
  '../commanderOpsApi': await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl }),
};
const view = (name, imports = {}) => moduleUrl('views/' + name + '.tsx', { ...deps, ...imports },
  src => src.replace(/^import '.*\.css';/gm, ''));
const { parseVerifyArgv, formatUsageCapsule, readVerifyProfile } = await import(deps['../commanderOpsApi']);
const { default: VerifyModal } = await import(await view('VerifyModal'));
const { default: Drawer, isLoopbackHost, slotPorts, buildSlotPreviewUrl } = await import(await view('LivePreviewDrawer'));
await i18n.setLocale('en');
globalThis.document = new EventTarget();
globalThis.window = new EventTarget();
test.after(() => { delete globalThis.document; delete globalThis.window; });

const all = v => Array.isArray(v) ? v.flatMap(all) : v?.props ? [v, ...all(v.props.children)] : [];
const find = (v, type) => all(v).filter(n => n.type === type).map(n => n.props);
const text = v => Array.isArray(v) ? v.map(text).join('') : v?.props ? text(v.props.children) : String(v || '');
const button = (v, label) => find(v, 'button').find(p => text(p.children) === label);
const flush = () => act(async () => { await setImmediate(); });
const input = (v, i, value) => act(() => { find(v, 'input')[i].onInput({ currentTarget: { value } }); });
function mount(ctx, fn) {
  const root = {};
  let tree;
  function Probe() { tree = fn(); return null; }
  const paint = () => { act(() => render(h(Probe), root)); return tree; };
  paint.unmount = () => act(() => render(null, root));
  ctx.after(paint.unmount);
  paint();
  return paint;
}
function hub(ctx, reply) {
  const calls = [];
  const old = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { origin: 'http://localhost' } });
  ctx.after(() => old ? Object.defineProperty(globalThis, 'location', old) : delete globalThis.location);
  ctx.mock.method(globalThis, 'fetch', async (url, init) => {
    const body = init.body && JSON.parse(init.body);
    calls.push([url, init.method ?? 'GET', body]);
    const response = reply(url, body);
    return response instanceof Response ? response : Response.json(response);
  });
  return calls;
}

test('verify argv accepts plain words or explicit JSON strings, not empty commands', () => {
  assert.deepEqual(parseVerifyArgv('  '), []);
  assert.deepEqual(parseVerifyArgv(' npm \t test '), ['npm', 'test']);
  assert.deepEqual(parseVerifyArgv(' ["tool", "a b"] '), ['tool', 'a b']);
  for (const raw of ['[', '[]', '[3]', '["tool", " "]', '[null]']) assert.equal(parseVerifyArgv(raw), null);
});

const profile = { argv: ['npm', 'test'], timeout_s: 120 };
const green = { next_step: 'verified_green', round_idx: 0, max_rounds: 2, repair_prompt: null,
  duration_ms: 124, exit_code: 0, timed_out: false, output_tail: 'ok [redacted]' };
async function verify(ctx, run, threadId = '', persisted = {}) {
  const calls = hub(ctx, (url, body) => url.endsWith('/verify') ? run(body)
    : { workspace_id: 'w 1', ...persisted, profile: !body ? profile : body.argv && { argv: body.argv, timeout_s: body.timeout_s } });
  const repairs = [];
  const props = {
    target, workspaceId: 'w 1', threadId, roundIdx: 0, circuitBroken: false, canSendRepair: true,
    onSyncState(idx, broken) { props.roundIdx = idx; props.circuitBroken = broken; },
    onResult(result) { props.result = result; },
    onSendRepair(prompt, next) { repairs.push([prompt, next]); props.roundIdx = next; props.result = undefined; },
    onReset() { props.onSyncState(0, false); props.result = undefined; },
  };
  const paint = mount(ctx, () => VerifyModal(props));
  await flush();
  const click = async label => {
    const b = button(paint(), label);
    assert.ok(b && !b.disabled, label);
    await act(async () => { await b.onClick(); });
  };
  return { paint, calls, click, props, repairs };
}

test('verify reads and saves the profile, runs via single save-and-run button, shows green and clears via PUT', async ctx => {
  const { calls, paint, click } = await verify(ctx, () => green);
  assert.deepEqual(calls[0], ['/api/verify-profiles?workspace_id=w+1', 'GET', undefined]);
  assert.equal(find(paint(), 'input')[0].value, JSON.stringify(profile.argv));
  input(paint(), 0, 'pytest -q');
  assert.equal(button(paint(), 'Save & run verify').disabled, false);
  for (const value of ['0', '601', '-1']) {
    input(paint(), 1, value);
    assert.ok(button(paint(), 'Save & run verify').disabled);
  }
  const timeout = find(paint(), 'input')[1];
  assert.equal(timeout.min, undefined);
  assert.equal(timeout.step, 'any');
  for (const value of ['2.5', '0.05']) {
    input(paint(), 1, value);
    await click('Save & run verify');
    assert.deepEqual(calls.at(-2), ['/api/verify-profiles', 'PUT', {
      workspace_id: 'w 1', argv: ['pytest', '-q'], timeout_s: Number(value),
    }]);
    assert.deepEqual(calls.at(-1), ['/api/nodes/desk/agents/codex/verify', 'POST', { workspace_id: 'w 1', round_idx: 0, max_rounds: 2 }]);
    assert.equal(find(paint(), 'input')[1].value, value);
  }
  const countBefore = calls.length;
  await click('Save & run verify');
  assert.equal(calls.length, countBefore + 1);
  assert.deepEqual(calls.at(-1), ['/api/nodes/desk/agents/codex/verify', 'POST', { workspace_id: 'w 1', round_idx: 0, max_rounds: 2 }]);
  assert.match(text(paint()), /VERIFIED.*124 ms.*Exit 0/);
  assert.equal(text(find(paint(), 'pre')[0].children), green.output_tail);
  await click('Clear profile');
  assert.deepEqual(calls.at(-1), ['/api/verify-profiles', 'PUT', { workspace_id: 'w 1', argv: null }]);
  assert.ok(button(paint(), 'Save & run verify').disabled);
  assert.equal(find(paint(), 'input')[0].value, '');
});

test('verify profile omits incomplete thread scopes', async ctx => {
  const calls = hub(ctx, () => ({ workspace_id: 'w', profile: null }));
  for (const scope of [{ adapter_id: 'codex' }, { thread_id: 't' }, { adapter_id: ' ', thread_id: 't' }]) {
    await readVerifyProfile('w', scope);
    assert.equal(calls.at(-1)[0], '/api/verify-profiles?workspace_id=w');
  }
});

test('a reloaded thread stays locked until the Hub accepts its reset-only request', async ctx => {
  let reset = Response.json({ error: 'owner_loopback_required' }, { status: 403 });
  const { paint, click, calls, props } = await verify(ctx, body => {
    if (!body.reset_only) return { ...green, round_idx: 2, exit_code: 1, next_step: 'circuit_broken_needs_human' };
    return reset;
  }, 't/1', { round_idx: 2, circuit_broken: true });
  assert.equal(calls[0][0], '/api/verify-profiles?workspace_id=w+1&adapter_id=codex&thread_id=t%2F1');
  assert.equal(props.circuitBroken, true);
  assert.match(text(paint()), /NEEDS HUMAN/);
  await click('Save & run verify');
  const path = '/api/nodes/desk/agents/codex/verify';
  assert.deepEqual(calls.at(-1), [path, 'POST', { workspace_id: 'w 1', thread_id: 't/1', round_idx: 2, max_rounds: 2 }]);
  await click('Reset round counter');
  assert.ok(text(paint()).includes(i18n.t('verifyOwnerOnly')));
  assert.match(text(paint()), /NEEDS HUMAN/);
  assert.equal(props.roundIdx, 2);
  assert.equal(button(paint(), 'Send repair to thread'), undefined);
  reset = { ok: false };
  await click('Reset round counter');
  assert.match(text(paint()), /NEEDS HUMAN/);
  reset = { ok: true, round_idx: 0, circuit_broken: false };
  await click('Reset round counter');
  assert.deepEqual(calls.at(-1), [path, 'POST', { workspace_id: 'w 1', thread_id: 't/1', reset_only: true }]);
  assert.equal(props.roundIdx, 0);
  assert.equal(props.circuitBroken, false);
  assert.equal(props.result, undefined);
  assert.doesNotMatch(text(paint()), /NEEDS HUMAN|Reset round counter/);
});

test('reopening after each repair restores the next attempt without locking before the third failure', async ctx => {
  const persisted = { round_idx: 0, circuit_broken: false };
  const { paint, click, props, calls, repairs } = await verify(ctx, () => {
    const idx = persisted.round_idx;
    if (idx < 2) persisted.round_idx++;
    else persisted.circuit_broken = true;
    return { ...green, exit_code: 1, round_idx: idx, next_step: idx < 2 ? 'retry_turn' : 'circuit_broken_needs_human',
      repair_prompt: idx < 2 ? 'fix ' + idx : null };
  }, 't', persisted);
  async function reopen() {
    paint.unmount();
    Object.assign(props, { roundIdx: 0, circuitBroken: false, result: undefined });
    paint();
    await flush();
    assert.deepEqual(calls.at(-1), ['/api/verify-profiles?workspace_id=w+1&adapter_id=codex&thread_id=t', 'GET', undefined]);
    assert.equal(props.roundIdx, persisted.round_idx);
    assert.equal(props.circuitBroken, persisted.circuit_broken);
  }
  for (const idx of [0, 1]) {
    await click('Save & run verify');
    assert.equal(calls.at(-1)[2].round_idx, idx);
    assert.equal(props.result.round_idx, idx);
    assert.deepEqual(persisted, { round_idx: idx + 1, circuit_broken: false });
    await click('Send repair to thread');
    await reopen();
    assert.doesNotMatch(text(paint()), /NEEDS HUMAN/);
    assert.ok(button(paint(), 'Reset round counter'));
  }
  assert.deepEqual(repairs, [['fix 0', 1], ['fix 1', 2]]);
  await click('Save & run verify');
  assert.equal(calls.at(-1)[2].round_idx, 2);
  assert.deepEqual(persisted, { round_idx: 2, circuit_broken: true });
  assert.match(text(paint()), /NEEDS HUMAN/);
  assert.equal(button(paint(), 'Send repair to thread'), undefined);
  await reopen();
  assert.match(text(paint()), /NEEDS HUMAN/);
  assert.equal(button(paint(), 'Send repair to thread'), undefined);
});

test('two confirmed repair turns only, then human reset even if a retry is suggested again', async ctx => {
  const { paint, click, repairs, props, calls } = await verify(ctx, ({ round_idx }) => ({
    ...green, exit_code: 1, round_idx, output_tail: 'failed [redacted]', repair_prompt: 'fix ' + round_idx,
    next_step: round_idx < 2 ? 'retry_turn' : 'circuit_broken_needs_human',
  }));
  for (const round of [0, 1]) {
    await click('Save & run verify');
    assert.equal(calls.at(-1)[2].round_idx, round);
    assert.ok(text(paint()).includes('Round ' + round + '/2'));
    props.canSendRepair = false;
    const blocked = button(paint(), 'Send repair to thread');
    assert.ok(blocked.disabled);
    blocked.onClick();
    assert.equal(repairs.length, round);
    props.canSendRepair = true;
    await click('Send repair to thread');
  }
  assert.deepEqual(repairs, [['fix 0', 1], ['fix 1', 2]]);
  await click('Save & run verify');
  assert.equal(calls.at(-1)[2].round_idx, 2);
  for (const step of ['circuit_broken_needs_human', 'retry_turn']) {
    props.result.next_step = step;
    assert.match(text(paint()), /NEEDS HUMAN.*failed \[redacted\]/);
    assert.equal(button(paint(), 'Send repair to thread'), undefined);
  }
  await click('Reset round counter');
  assert.equal(calls.some(([, , body]) => body?.reset_only), false);
  await click('Save & run verify');
  assert.equal(calls.at(-1)[2].round_idx, 0);
});

test('Commander restores the header, retains per-thread results and counts only delivered repairs', async ctx => {
  const { bind } = await import(await moduleUrl('views/CommanderView.tsx', deps, src => {
    const header = src.indexOf('<button', src.indexOf('{canVerify && <button'));
    const modal = src.indexOf('<VerifyModal key=');
    return [
      "import { useState, useEffect } from 'preact/hooks'; import { t } from '../i18n';",
      "import { readVerifyProfile, verifyLocked } from '../commanderOpsApi';",
      "export function bind(target, thread, sendPrompt, isCurrent) {",
      "const VerifyModal='dialog', activeWorkspaceId='w', canSendToThread=true, demo=false, canFullAccess=true;",
      src.match(/const primaryTargetKey = [^;]+;/)[0], src.match(/const diffScope = [^;]+;/)[0],
      src.slice(src.indexOf('  type VerifyState ='), src.indexOf('  const previewPortBase =')),
      'return {verifyOpen, header: (' + src.slice(header, src.indexOf('</button>', header) + 9) + '),',
      'modal: (' + src.slice(modal, src.indexOf('/>', modal) + 2) + ').props}; }',
    ].join('\n');
  }));
  const calls = hub(ctx, url => ({ profile, round_idx: url.endsWith('=a') ? 2 : 0, circuit_broken: url.endsWith('=a') }));
  let pending, thread = 'a', current = false;
  const paint = mount(ctx, () => bind(target, thread, (prompt, delivered) => { pending = { prompt, delivered }; }, () => current));
  await flush();
  const first = paint();
  assert.match(text(first.header), /NEEDS HUMAN/);
  const broken = { ...green, round_idx: 2, next_step: 'circuit_broken_needs_human', output_tail: 'thread A' };
  act(() => { first.modal.onResult(broken); first.header.props.onClick(); });
  assert.ok(paint().verifyOpen);
  thread = 'b';
  paint();
  await flush();
  assert.equal(paint().verifyOpen, '');
  assert.equal(paint().modal.result, undefined);
  assert.equal(paint().modal.circuitBroken, false);
  const modal = paint().modal;
  act(() => { modal.onSendRepair('repair', 1); });
  assert.equal(pending.prompt, 'repair');
  assert.equal(paint().modal.roundIdx, 0);
  act(() => { pending.delivered(); });
  assert.equal(paint().modal.roundIdx, 0);
  current = true;
  act(() => { modal.onSendRepair('repair', 1); pending.delivered(); });
  assert.equal(paint().modal.roundIdx, 1);
  thread = 'a';
  const restored = paint().modal;
  assert.equal(restored.threadId, 'a');
  assert.equal(restored.roundIdx, 2);
  assert.equal(restored.circuitBroken, true);
  assert.equal(restored.result, broken);
  act(() => { restored.onResult(green); });
  assert.match(text(paint().header), /VERIFIED/);
  assert.equal(paint().modal.roundIdx, 0);
  assert.equal(paint().modal.circuitBroken, false);
  thread = 'b';
  const second = paint().modal;
  assert.equal(second.roundIdx, 1);
  act(() => { second.onSendRepair('repair again', 2); pending.delivered(); });
  const waiting = paint();
  assert.equal(waiting.modal.roundIdx, 2);
  assert.equal(waiting.modal.result, undefined);
  assert.doesNotMatch(text(waiting.header), /NEEDS HUMAN/);
  act(() => { waiting.modal.onResult({ ...green, round_idx: 2 }); });
  const passed = paint();
  assert.match(text(passed.header), /VERIFIED/);
  assert.equal(passed.modal.roundIdx, 0);
  assert.equal(passed.modal.circuitBroken, false);
  act(() => { passed.modal.onSyncState(1, true); });
  const locked = paint();
  assert.match(text(locked.header), /NEEDS HUMAN/);
  act(() => { locked.modal.onReset(); });
  assert.equal(paint().modal.roundIdx, 0);
  assert.equal(paint().modal.circuitBroken, false);
  thread = 'a';
  assert.match(text(paint().header), /VERIFIED/);
  assert.equal(calls.length, 2);
});

test('verify maps Hub error codes instead of showing raw details or a stale success', async ctx => {
  let response = green;
  const { paint, click } = await verify(ctx, () => response);
  await click('Save & run verify');
  assert.match(text(paint()), /VERIFIED/);
  for (const [status, error, key] of [
    [403, 'owner_loopback_required', 'verifyOwnerOnly'], [403, 'invalid_verify_cwd', 'verifyInvalidCwd'],
    [404, 'verify_profile_not_found', 'verifyMissing'], [400, 'verify_exec_failed', 'verifyExecFailed'],
    [409, 'verify_state_full', 'verifyStateFull'],
    [400, 'invalid_request', 'verifyInvalid'],
  ]) {
    response = Response.json({ error, message: 'raw detail' }, { status });
    await click('Save & run verify');
    assert.ok(text(paint()).includes(i18n.t(key)));
    assert.doesNotMatch(text(paint()), /raw detail|VERIFIED/);
  }
});

test('usage capsule never infers missing tokens from duration or counts', () => {
  const summary = { has_tokens: true, total_input_tokens: 1200, total_output_tokens: 12, total_duration_ms: 1500 };
  assert.equal(formatUsageCapsule(summary), '1.2k/12 tok · 1.5s');
  assert.equal(formatUsageCapsule({ ...summary, total_duration_ms: 0 }), '1.2k/12 tok');
  summary.has_tokens = false;
  assert.equal(formatUsageCapsule(summary), 'Tokens N/A · 1.5s');
  assert.equal(formatUsageCapsule({ ...summary, total_duration_ms: 0 }), 'Tokens N/A');
});

test('Commander offers a friendly rate-limit relay card on quota errors with the first healthy online fallback', async () => {
  const cooldownUrl = await moduleUrl('cooldown.ts');
  const { alert } = await import(await moduleUrl('views/CommanderView.tsx', { ...deps, '../cooldown': cooldownUrl }, src => [
    "import { t } from '../i18n'; import { agentDisplay } from '../types';",
    "import { buildRelayPrompt, formatCooldownTime, getAdapterCooldown, isAdapterCooling, isRateLimitError, markAdapterCooldown, pickHealthyFallbackAdapter } from '../cooldown';",
    src.slice(src.indexOf('function isOfflineError('), src.indexOf('function threadListStatus(')),
    "export function alert(onSelect, quota_hint, {error, running=false, demo=false, thread='t', online}={}) {",
    "const live={error,detail:{quota_hint,title:'Title',messages:[]}}, target={node:'desk',adapter:'codex'}, busy=false;",
    "const node={id:'desk',online,adapters:[{id:'codex',online:true},{id:'other',online:false},{id:'opencode',online:true}]}, offlineHint='offline';",
    "const label='Codex', activeWorkspaceId='w', activeWorkspaceName='Workspace', selection={workspace:'w'}, listedThread=null, primaryTargetKey='k';",
    "const earlier=[], rows=[], draft='', activeRateHit=undefined, autoSwitch429=false, relayedThreads={}, workspaceList=[], workspaceError='', activeWorkspace=undefined, matchWorkspace=()=>undefined;",
    "const pendingRelayRef={}, lastPromptRef={}, X='i', useMemo=fn=>fn(), useEffect=()=>{}, toggleAutoSwitch429=()=>{}, setRateLimitHit=()=>{}, setActionError=()=>{}, setShowChat=()=>{};",
    "const selectCommander=onSelect, onOpenHandoff=()=>{}, targetFresh=true, blocked=false, readiness='', unbound=false, hint='', uploading=false, setDraft=()=>{}, sendPrompt=()=>{};",
    "const threadKey=(t,id)=>t.node+':'+t.adapter+':'+id, getState=()=>({selection:{}});",
    src.slice(src.indexOf('  const openHandoff ='), src.indexOf('  const globalSearchButton =')),
    'return { rateLimitCard, threadAlert }; }',
  ].join('\n')));
  let relayed;
  const show = (hint, options) => alert(value => { relayed = value; }, hint, options);
  const quota = { is_quota_error: true, suggested_adapters: ['other', 'opencode'] };
  for (const options of [{ error: 'HTTP 429 rate limited' }, {}]) {
    const offline = show(quota, { ...options, online: false });
    assert.match(text(offline.rateLimitCard), /Codex reached its usage limit/);
    assert.doesNotMatch(text(offline.rateLimitCard), /HTTP 429/);
    assert.equal(find(offline.rateLimitCard, 'button').length, 0);
    const bar = show(quota, options);
    assert.match(text(bar.rateLimitCard), /Codex reached its usage limit/);
    assert.ok(!bar.threadAlert);
    const relayBtn = find(bar.rateLimitCard, 'button').find(b => text(b.children).includes('OpenCode'));
    assert.ok(relayBtn);
    relayBtn.onClick();
    assert.deepEqual(relayed, { node: 'desk', adapter: 'opencode', workspace: 'w', thread: '' });
  }
  for (const options of [{ running: true }, { demo: true }, { thread: '' }]) {
    assert.equal(show(quota, options).rateLimitCard, false);
  }
});

test('HandoffModal preselects the preferred adapter without overriding a manual choice', async ctx => {
  const state = data("export const state={epoch:1,nodes:[{id:'desk',online:true,adapters:[{id:'codex'},{id:'other'},{id:'opencode',online:false}]}]}, useStore=f=>f(state), getState=()=>state, beginWrite=()=>()=>{};");
  const { default: HandoffModal } = await import(await view('HandoffModal', {
    '../state': state, '../handoffApi': await moduleUrl('handoffApi.ts', { './api': apiUrl, './splitHelpers': await moduleUrl('splitHelpers.ts') }),
  }));
  const calls = hub(ctx, (url, body) => url.endsWith('/prepare') ? {
    handoff: { ...body, handoff_id: 'h', repo_ref: { branch: 'test', base_commit: 'abcdef0' } }, warnings: [], patch: null,
  } : [{ id: 'w' }]);
  const source = { paneId: 'primary', nodeId: 'desk', adapterId: 'codex', threadId: 't', preferredAdapterId: 'opencode' };
  const paint = mount(ctx, () => HandoffModal({ source, epoch: 1 }));
  await flush();
  const adapter = () => find(paint(), 'select')[1];
  assert.equal(adapter().value, 'other');
  assert.ok(!calls.some(([url]) => url.includes('/agents/opencode/workspaces')));
  const mesh = (await import(state)).state;
  const [host] = mesh.nodes;
  mesh.nodes = [{ ...host, adapters: host.adapters.map(a => ({ ...a, online: true })) }];
  paint();
  await flush();
  assert.equal(adapter().value, 'opencode');
  assert.ok(calls.some(([url]) => url.includes('/agents/opencode/workspaces')));
  const online = adapter();
  act(() => { online.onChange({ currentTarget: { value: 'other' } }); });
  await flush();
  assert.equal(adapter().value, 'other');
  assert.ok(!calls.some(([url]) => url.endsWith('/apply')));
});

test('slot URL is a loopback HTTP URL with an exact port and a relative path', () => {
  for (const host of ['localhost', '127.0.0.1', '::1', '[::1]']) assert.equal(isLoopbackHost(host), true);
  for (const host of ['localhost.example', '127.0.0.2', '0.0.0.0', 'localhost:9999']) assert.equal(isLoopbackHost(host), false);
  for (const base of [1023, 1024.5, NaN, Infinity, 65527]) assert.deepEqual(slotPorts(base), []);
  assert.equal(slotPorts(1024)[0], 1024);
  assert.equal(slotPorts(65526).at(-1), 65535);
  const url = (path, port = 19010) => buildSlotPreviewUrl(19010, port, path);
  assert.equal(url(), 'http://127.0.0.1:19010/');
  assert.equal(url('  a b/x?q=1#top ', 19019), 'http://127.0.0.1:19019/a%20b/x?q=1#top');
  for (const path of ['http://evil.com', '//evil.com', '\\path', '/a\\b', '/../secret', '%2e%2e', '/.%2E/secret',
    '/a/%2e%2e%2fb', 'user@host', '/user%40host', '/%2fevil.com', '%5Cpath', '\n/a', '/x%00', '/x\u007f', '%zz']) {
    assert.equal(url(path), null, path);
  }
  for (const port of [19009, 19020, 19012.5]) assert.equal(url('/', port), null);
});

test('preview gate requires the local desktop, self node, loopback host and a usable slot', async () => {
  const { allowed } = await import(await moduleUrl('views/CommanderView.tsx', deps, src => [
    "import { slotPorts, worktreePort, isLoopbackHost } from '../commanderOpsApi';",
    "export function allowed({demo, mobile, switching, tab='commander', hostname='localhost', id='desk', transport='loopback', tree={slot_id:1}}) {",
    "const mesh={local_setup:true,can_check_update:true,can_open_workspace:true,self:{id:'desk'}}, node={id,transport}, location={hostname};",
    src.match(/const localDesktop = [^;]+;/)[0],
    src.slice(src.indexOf('  const previewPortBase ='), src.indexOf('  const canSendToThread =')),
    'return canPreview; }',
  ].join('\n')));
  assert.equal(allowed({}), true);
  for (const options of [{ demo: true }, { mobile: true }, { hostname: 'remote' }, { id: 'peer' },
    { transport: 'ssh' }, { tree: null }, { tree: {} }, { tree: { port_base: 65527 } }]) assert.equal(allowed(options), false);
});

test('preview drawer locks ten ports, removes invalid frames and shares only the URL and note', ctx => {
  const sent = [];
  let closed = false;
  const paint = mount(ctx, () => Drawer({ portBase: 19010, onSendToThread: value => sent.push(value), close: () => { closed = true; } }));
  assert.deepEqual(find(paint(), 'option').map(p => p.value), slotPorts(19010));
  act(() => { find(paint(), 'select')[0].onChange({ currentTarget: { value: '19019' } }); });
  input(paint(), 0, '//evil.com');
  assert.equal(find(paint(), 'iframe').length, 0);
  const send = () => button(paint(), 'Send preview to thread');
  assert.ok(send().disabled);
  send().onClick();
  assert.equal(closed, false);
  input(paint(), 0, 'app');
  input(paint(), 1, '  check mobile  ');
  const [frame] = find(paint(), 'iframe');
  assert.equal(frame.src, 'http://127.0.0.1:19019/app');
  assert.equal(frame.sandbox, 'allow-scripts allow-forms allow-same-origin');
  assert.equal(frame.referrerPolicy, 'no-referrer');
  assert.equal(text(find(paint(), 'code')[0].children), frame.src);
  send().onClick();
  assert.deepEqual(sent, [frame.src + '\ncheck mobile']);
  assert.equal(closed, true);
});

test('Beacon dialogs stay lazy, styles are layered without rails, scoped dictionaries match', async () => {
  const commander = await read('views/CommanderView.tsx');
  for (const name of ['LivePreviewDrawer', 'VerifyModal']) {
    assert.ok(commander.includes("lazy(() => withScope('modals', import('./" + name + "')))"));
    assert.ok(!commander.includes("from './" + name + "'"));
  }
  for (const file of ['views/livePreview.css', 'ops.css', 'views/CommanderView.tsx', 'views/HandoffModal.tsx',
    'views/LivePreviewDrawer.tsx', 'views/VerifyModal.tsx', 'commanderOpsApi.ts', 'types.ts', 'handoffApi.ts']) {
    const src = await read(file);
    assert.doesNotMatch(src, /border-?(?:left|inline-?start)|box-?shadow[^;{}]*inset\s+-?[1-9]\d*px\s+0\s+0/i, file);
    if (file.endsWith('.css')) {
      const rules = postcss.parse(src).nodes.filter(n => n.type !== 'comment');
      assert.ok(rules.length && rules.every(n => n.type === 'atrule' && n.name === 'layer' && n.params === 'views'), file);
    } else assert.doesNotMatch(src, /\p{Script=Han}/u, file);
  }
  for (const scope of ['commander', 'modals']) {
    const placeholders = async locale => {
      const dict = (await import(await moduleUrl('i18n/' + scope + '/' + locale + '.ts'))).default;
      return Object.fromEntries(Object.entries(dict).map(([key, value]) => [key, (value.match(/\{\w+\}/g) ?? []).sort()]));
    };
    assert.deepEqual(await placeholders('en'), await placeholders('zh-CN'));
  }
});
