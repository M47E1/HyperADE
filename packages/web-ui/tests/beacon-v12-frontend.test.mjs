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
const { parseVerifyArgv, formatUsageCapsule } = await import(deps['../commanderOpsApi']);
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
  ctx.after(() => act(() => render(null, root)));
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
async function verify(ctx, run) {
  const calls = hub(ctx, (url, body) => url.endsWith('/verify') ? run(body)
    : { workspace_id: 'w 1', profile: !body ? profile : body.argv && { argv: body.argv, timeout_s: body.timeout_s } });
  const repairs = [];
  const props = {
    target, workspaceId: 'w 1', roundIdx: 0, canSendRepair: true,
    onResult(result) { props.result = result; },
    onSendRepair(prompt, next) { repairs.push([prompt, next]); props.roundIdx = next; props.result = undefined; },
    onReset() { props.roundIdx = 0; props.result = undefined; },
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

test('verify reads and saves the profile, runs only saved argv, shows green and clears via PUT', async ctx => {
  const { calls, paint, click } = await verify(ctx, () => green);
  assert.deepEqual(calls[0], ['/api/verify-profiles?workspace_id=w+1', 'GET', undefined]);
  assert.equal(find(paint(), 'input')[0].value, JSON.stringify(profile.argv));
  input(paint(), 0, 'pytest -q');
  assert.ok(button(paint(), 'Run verify').disabled);
  for (const value of ['0', '601', '1.2']) {
    input(paint(), 1, value);
    assert.ok(button(paint(), 'Save profile').disabled);
  }
  input(paint(), 1, '600');
  await click('Save profile');
  assert.deepEqual(calls.at(-1), ['/api/verify-profiles', 'PUT', { workspace_id: 'w 1', argv: ['pytest', '-q'], timeout_s: 600 }]);
  await click('Run verify');
  assert.deepEqual(calls.at(-1), ['/api/nodes/desk/agents/codex/verify', 'POST', { workspace_id: 'w 1', round_idx: 0, max_rounds: 2 }]);
  assert.match(text(paint()), /VERIFIED.*124 ms.*Exit 0/);
  assert.equal(text(find(paint(), 'pre')[0].children), green.output_tail);
  await click('Clear profile');
  assert.deepEqual(calls.at(-1), ['/api/verify-profiles', 'PUT', { workspace_id: 'w 1', argv: null }]);
  assert.ok(button(paint(), 'Run verify').disabled);
  assert.equal(find(paint(), 'input')[0].value, '');
});

test('two confirmed repair turns only, then human reset even if a retry is suggested again', async ctx => {
  const { paint, click, repairs, props, calls } = await verify(ctx, ({ round_idx }) => ({
    ...green, exit_code: 1, round_idx, output_tail: 'failed [redacted]', repair_prompt: 'fix ' + round_idx,
    next_step: round_idx < 2 ? 'retry_turn' : 'circuit_broken_needs_human',
  }));
  for (const round of [0, 1]) {
    await click('Run verify');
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
  await click('Run verify');
  assert.equal(calls.at(-1)[2].round_idx, 2);
  for (const step of ['circuit_broken_needs_human', 'retry_turn']) {
    props.result.next_step = step;
    assert.match(text(paint()), /NEEDS HUMAN.*failed \[redacted\]/);
    assert.equal(button(paint(), 'Send repair to thread'), undefined);
  }
  await click('Reset round counter');
  await click('Run verify');
  assert.equal(calls.at(-1)[2].round_idx, 0);
});

test('Commander advances the scoped counter only on delivery to the current thread', async () => {
  const { bind } = await import(await moduleUrl('views/CommanderView.tsx', deps, src => [
    "export function bind(sendPrompt, isCurrent, setVerify, setVerifyOpen) {",
    "const VerifyModal='dialog', target={}, activeWorkspaceId='w', diffScope='scope', canSendToThread=true, roundIdx=0, result=null;",
    'return (' + src.slice(src.indexOf('<VerifyModal key='), src.indexOf('/>', src.indexOf('<VerifyModal key=')) + 2) + ').props; }',
  ].join('\n')));
  let pending, saved, open = 'scope', current = false;
  const modal = bind((prompt, delivered) => { pending = { prompt, delivered }; }, () => current,
    value => { saved = value; }, value => { open = value; });
  modal.onSendRepair('repair', 1);
  assert.equal(open, '');
  assert.equal(pending.prompt, 'repair');
  assert.equal(saved, undefined);
  pending.delivered();
  assert.equal(saved, undefined);
  current = true;
  modal.onSendRepair('repair', 1);
  pending.delivered();
  assert.deepEqual(saved, { scope: 'scope', roundIdx: 1 });
});

test('verify maps Hub error codes instead of showing raw details or a stale success', async ctx => {
  let response = green;
  const { paint, click } = await verify(ctx, () => response);
  await click('Run verify');
  assert.match(text(paint()), /VERIFIED/);
  for (const [status, error, key] of [
    [403, 'owner_loopback_required', 'verifyOwnerOnly'], [403, 'invalid_verify_cwd', 'verifyInvalidCwd'],
    [404, 'verify_profile_not_found', 'verifyMissing'], [400, 'verify_exec_failed', 'verifyExecFailed'],
    [400, 'invalid_request', 'verifyInvalid'],
  ]) {
    response = Response.json({ error, message: 'raw detail' }, { status });
    await click('Run verify');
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

test('Commander offers a quota handoff on live errors and idle reloads, with the first online suggestion', async () => {
  const { alert } = await import(await moduleUrl('views/CommanderView.tsx', deps, src => [
    "import { t } from '../i18n'; import { agentDisplay } from '../types';",
    src.slice(src.indexOf('function isOfflineError('), src.indexOf('function threadListStatus(')),
    "export function alert(onOpenHandoff, quota_hint, {error, running=false, demo=false, thread='t'}={}) {",
    "const live={error,detail:{quota_hint,title:'Title'}}, target={node:'desk',adapter:'codex'}, busy=false;",
    "const node={adapters:[{id:'other',online:false},{id:'opencode',online:true}]}, offlineHint='offline';",
    "const activeWorkspaceId='w', activeWorkspaceName='Workspace', listedThread=null;",
    src.slice(src.indexOf('  const openHandoff ='), src.indexOf('  const globalSearchButton =')),
    'return threadAlert; }',
  ].join('\n')));
  let sent;
  const show = (hint, options) => alert(value => { sent = value; }, hint, options);
  const quota = { is_quota_error: true, suggested_adapters: ['other', 'opencode'] };
  for (const options of [{ error: '429' }, {}]) {
    const bar = show(quota, options);
    assert.match(text(bar), options.error ? /429/ : /rate limit/);
    button(bar, 'Handoff → OpenCode').onClick();
    assert.deepEqual(sent, { paneId: 'primary', nodeId: 'desk', adapterId: 'codex', threadId: 't',
      workspaceId: 'w', workspaceName: 'Workspace', title: 'Title', preferredAdapterId: 'opencode' });
  }
  assert.ok(button(show({ ...quota, suggested_adapters: ['other'] }), 'Handoff → other'));
  for (const hint of [undefined, { ...quota, is_quota_error: false }, { ...quota, suggested_adapters: [] }]) {
    assert.equal(find(show(hint, { error: '429' }), 'button').length, 0);
  }
  for (const options of [{ running: true }, { demo: true }, { thread: '' }]) assert.equal(find(show(quota, options), 'button').length, 0);
});

test('HandoffModal preselects the preferred adapter without overriding a manual choice', async ctx => {
  const state = data("export const state={epoch:1,nodes:[{id:'desk',online:true,adapters:[{id:'codex'},{id:'other'},{id:'opencode'}]}]}, useStore=f=>f(state), getState=()=>state, beginWrite=()=>()=>{};");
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
  assert.equal(adapter().value, 'opencode');
  assert.ok(calls.some(([url]) => url.includes('/agents/opencode/workspaces')));
  act(() => { adapter().onChange({ currentTarget: { value: 'other' } }); });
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
