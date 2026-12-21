import assert from 'node:assert/strict';
import { getEventListeners } from 'node:events';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import postcss from 'postcss';
import * as protocol from '../../protocol/ts/index.ts';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const fixture = async name => JSON.parse(await read('../../protocol/fixtures/' + name + '.json'));
const data = s => 'data:text/javascript;base64,' + Buffer.from(s).toString('base64');
const noCss = src => src.replace(/^import '.*\.css';/gm, '');
const target = { node: 'desk', adapter: 'codex' };
const path = '/api/nodes/desk/agents/codex';
const ui = data('export const Modal="dialog", Notice="notice";');
const deps = {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/hooks': import.meta.resolve('preact/hooks'),
  'preact/compat': data('export const memo=f=>f;'), '../api': apiUrl, '../ui': ui, '../uiCore': ui,
  '../commanderOpsApi': await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl }),
  '../diffParser': await moduleUrl('diffParser.ts'), '../gitActionsApi': await moduleUrl('gitActionsApi.ts', { './api': apiUrl }),
};
const view = (name, imports = {}) => moduleUrl('views/' + name + '.tsx', { ...deps, ...imports }, noCss);
const { PolicySelector, policyErrorKey } = await import(await view('PolicySelector'));
const { default: Drawer } = await import(await view('WorktreeHygieneDrawer'));
const { worktreeEnvSnippet, pruneWorktrees } = await import(deps['../commanderOpsApi']);
const { commentsMarkdown, loadDiffComments, saveDiffComments } = await import(deps['../diffParser']);
const pane = await view('DiffPane');
const { default: DiffPane } = await import(pane);
const { default: Review } = await import(await view('GitDiffModal', { './DiffPane': pane }));
const store = data('export const counts=[], setInboxPending=n=>counts.push(n);');
const inboxUrl = await view('DecisionInbox');
const { default: DecisionInbox, DecisionItemCard } = await import(inboxUrl);
const { MobileTriageCard } = await import(await view('MobileTriageCard', {
  '../state': store, './DecisionInbox': inboxUrl,
}));
await i18n.setLocale('en');
globalThis.document = new EventTarget();
globalThis.window = new EventTarget();
test.after(() => { delete globalThis.document; delete globalThis.window; });

const all = v => Array.isArray(v) ? v.flatMap(all) : v?.props ? [v, ...all(v.props.children)] : [];
const find = (v, type) => all(v).filter(n => n.type === type).map(n => n.props);
const text = v => Array.isArray(v) ? v.map(text).join('') : v?.props ? text(v.props.children) : String(v || '');
const button = (v, label) => find(v, 'button').find(p => text(p.children) === label);
const flush = () => act(async () => { await setImmediate(); });
function globals(ctx, values) {
  for (const [key, value] of Object.entries(values)) {
    const old = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, value });
    ctx.after(() => old ? Object.defineProperty(globalThis, key, old) : delete globalThis[key]);
  }
}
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
  globals(ctx, { location: { origin: 'http://localhost' } });
  ctx.mock.method(globalThis, 'fetch', async (url, init) => {
    calls.push([url, init.method ?? 'GET', init.body && JSON.parse(init.body)]);
    return Response.json(reply(url));
  });
  return calls;
}

test('frozen policy and worktree fixtures agree with the UI runtime, including every port vector', async () => {
  const policy = await fixture('execution_policy'), trees = await fixture('worktree_runtime');
  assert.deepEqual(protocol.EXECUTION_POLICIES, policy.policies);
  assert.deepEqual(protocol.POLICY_ENFORCEMENTS, policy.enforcement_levels);
  assert.deepEqual(protocol.POLICY_ERRORS, policy.error_codes);
  assert.deepEqual(protocol.WORKTREE_ENV_KEYS, trees.env_vars);
  assert.deepEqual({ base: protocol.WORKTREE_PORT_BASE, stride: protocol.WORKTREE_PORT_STRIDE }, trees.port_formula);
  for (const { slot_id, port_base } of trees.slot_vectors) {
    assert.equal(worktreeEnvSnippet({ task_id: 'demo', slot_id }),
      'HYPERADE_WORKTREE_ID=demo HYPERADE_WORKTREE_SLOT=' + slot_id + ' HYPERADE_PORT_BASE=' + port_base);
  }
  assert.equal(worktreeEnvSnippet({ task_id: null }), '');
});

test('selector gates unsupported tiers, reports actual enforcement and allows a single-click downgrade', async () => {
  const { adapters, error_codes } = await fixture('execution_policy');
  const changes = [], props = { value: 'full_access', canFullAccess: true, inWorktree: true, onChange: p => changes.push(p) };
  const full = PolicySelector({ ...props, policySupport: adapters.codex.policy_support });
  assert.deepEqual(find(full, 'button').slice(0, 4).map(b => text(b.children)), ['Default', 'Read onlyStrict read-only', 'Workspace auto', 'Full access']);
  assert.match(text(full), /Full access/);
  button(full, 'Return to default').onClick();
  assert.deepEqual(changes, ['default']);
  assert.ok(find(PolicySelector(props), 'button').slice(1, 4).every(b => b.disabled));
  assert.match(text(PolicySelector({ ...props, policySupport: adapters.experimental_acp.policy_support })), /Soft limit/);
  for (const key of Object.keys(error_codes)) assert.ok(i18n.lookup(policyErrorKey({ code: key })));
  assert.equal(policyErrorKey({ code: '__proto__' }), undefined);
  for (const gates of [{ canFullAccess: false, inWorktree: false }, { policySupport: { workspace_auto: 'unsupported', full_access: 'unsupported' } }]) {
    const locked = PolicySelector({ ...props, ...gates, value: 'default' });
    for (const label of ['Full access', 'Workspace auto']) {
      const b = button(locked, label);
      assert.ok(b.disabled && b.title);
      b.onClick();
    }
  }
  assert.deepEqual(changes, ['default']);
});

test('turn errors use the Hub error field, not the optional message', async ctx => {
  const { startTurn } = await import(routeApiUrl);
  const { error_codes } = await fixture('execution_policy');
  globals(ctx, { location: { origin: 'http://localhost' } });
  const fetch = ctx.mock.method(globalThis, 'fetch');
  for (const { status, code } of Object.values(error_codes)) {
    fetch.mock.mockImplementation(async () => Response.json({ error: code, message: 'detail' }, { status }));
    await assert.rejects(startTurn(target, { prompt: 'x' }), e =>
      e.status === status && e.code === code && policyErrorKey(e) === policyErrorKey(code));
  }
});

test('explicit read-only support overrides legacy claims in both selectors, including unsupported', async ctx => {
  const state = data(`
    export const adapter = {id:'codex', online:true, read_only_mode:'enforced', capabilities:{read_only_enforced:true}};
    const state = {nodes:[{id:'desk', online:true, adapters:[adapter]}], mesh:{self:{id:'desk'}}};
    export const getState=()=>state, useStore=fn=>fn(state), beginWrite=()=>()=>{};
  `);
  const { adapter } = await import(state);
  const { default: SecondLook, classifyAdapterReadOnly } = await import(await view('SecondLookModal', {
    '../state': state, '../types': typesUrl, '../splitHelpers': await moduleUrl('splitHelpers.ts'),
  }));
  const paint = mount(ctx, () => SecondLook({ source: { nodeId: 'desk', adapterId: 'codex', threadId: 't' } }));
  for (const mode of ['prompt_only', 'enforced', 'unsupported']) {
    adapter.policy_support = { read_only: mode };
    assert.equal(classifyAdapterReadOnly(adapter), mode);
    assert.equal(classifyAdapterReadOnly(adapter, false), mode === 'unsupported' ? mode : 'prompt_only');
    assert.equal(classifyAdapterReadOnly({ ...adapter, skip_permissions: true }), mode === 'unsupported' ? mode : 'prompt_only');
    const selector = PolicySelector({ value: 'default', policySupport: adapter.policy_support });
    const read = find(selector, 'button')[1];
    assert.equal(read.disabled, mode === 'unsupported');
    assert.equal(text(read.children), { enforced: 'Read onlyStrict read-only', prompt_only: 'Read onlySoft limit', unsupported: 'Read only' }[mode]);
    assert.equal(text(paint()).includes(i18n.t('secondLookModeEnforced')), mode === 'enforced');
    assert.equal(text(paint()).includes(i18n.t('secondLookModePromptOnly')), mode === 'prompt_only');
    assert.equal(find(paint(), 'button').find(b => b.type === 'submit').disabled, mode === 'unsupported');
  }
});

async function commanderSend() {
  const { adapters } = await fixture('execution_policy');
  const { send } = await import(await moduleUrl('views/CommanderView.tsx', {}, src => [
    "import { startTurn } from '../routeApi';",
    "export function send(target, policy, policySupport, fullPrompt, local_setup=true, id='desk', demo=false, isolate=true, can_full_access=true) {",
    "const mesh={local_setup,can_full_access,self:{id:'desk'}}, node={id}, tree=null;",
    src.slice(src.indexOf('  const localSetup ='), src.indexOf('  useEffect(() => { if (executionPolicy')),
    "const thread='t', workspace='w', model='', effort='', media_ids=[], retryId={}, newId=()=> 'r', expectedSeq=()=>1, eventVersion=()=>0;",
    src.slice(src.indexOf('        const body = { prompt: fullPrompt'), src.indexOf('        const receipt = await startTurn')),
    "return startTurn(target, { ...body, request_id: request, expected_turn_seq: seq }); }",
  ].join('\n')));
  return (policy, prompt = 'x', ...args) => send(target, policy, adapters.codex.policy_support, prompt, ...args);
}

test('real Commander policy gates and turn wire omit defaults and downgrade remote, demo and unisolated requests', async ctx => {
  const calls = hub(ctx, () => ({ thread_id: 't' }));
  const send = await commanderSend();
  for (const policy of protocol.EXECUTION_POLICIES) {
    await send(policy);
    const [url, method, body] = calls.at(-1);
    assert.equal(url, path + '/turns');
    assert.equal(method, 'POST');
    if (policy === 'default') assert.ok(!Object.hasOwn(body, 'execution_policy'));
    else assert.equal(body.execution_policy, policy);
  }
  for (const [policy, ...args] of [['full_access', false], ['full_access', true, 'peer'], ['full_access', true, 'desk', true],
    ['full_access', true, 'desk', false, true, false], ['workspace_auto', true, 'desk', false, false]]) {
    await send(policy, 'x', ...args);
    assert.ok(!Object.hasOwn(calls.at(-1)[2], 'execution_policy'));
  }
});

test('drawer lists only managed trees, copies env and refreshes after local prune with localized outcomes', async ctx => {
  const { slot_vectors } = await fixture('worktree_runtime');
  const head = 'a'.repeat(40);
  const tree = { task_id: 'one', is_hyperade: true, path: '/one', branch: 'hyperade/one', ...slot_vectors[0],
    dirty: true, dirty_count: 3, ahead: 2, behind: 1, linked_dirs: ['.venv'] };
  const skipped = ['dirty_worktree', 'unmerged_branch', 'unreadable', 'locked_worktree', 'git_failed']
    .map(reason => ({ branch: 'skip/' + reason, task_id: reason, reason }));
  skipped.push({ ...tree, ok: true, branch_deleted: false, reason: 'branch_not_deleted' });
  const second = { ...tree, task_id: 'two', branch: 'hyperade/two', path: '/two', dirty: false };
  const pruned = [{ ...second, ok: true, branch_deleted: true }];
  const calls = hub(ctx, url => url.endsWith('prune') ? { target_ref: head, pruned, skipped }
    : [{ branch: null, head, task_id: null }, tree, second, { ...tree, path: '/three', dirty: null }]);
  let copied, write, refreshed = 0;
  globals(ctx, { navigator: { clipboard: { writeText: s => { copied = s; } } } });
  const props = { target, workspaceId: 'w 1', localSetup: false, onPruned: () => refreshed++,
    run(job, report) { assert.equal(typeof report, 'function'); write = job; } };
  const paint = mount(ctx, () => Drawer(props));
  await flush();
  assert.deepEqual(calls[0], [path + '/worktrees?workspace_id=w+1', 'GET', undefined]);
  const rows = all(paint()).filter(v => v.type.name === 'TreeRow');
  assert.equal(rows.length, 3);
  const row = mount(ctx, () => rows[0].type(rows[0].props));
  assert.match(text(row()), /hyperade\/one.*Slot #1 · 19010–19019.*↑ 2.*↓ 1.*Changes: 3.*\.venv/);
  assert.ok(find(row(), 'span').some(s => s.class === 'badge warning' && text(s.children) === '↓ 1'));
  assert.match(text(mount(ctx, () => rows[1].type(rows[1].props))()), /Clean/);
  assert.match(text(mount(ctx, () => rows[2].type(rows[2].props))()), /N\/A/);
  await button(row(), 'Copy environment').onClick();
  assert.equal(copied, 'HYPERADE_WORKTREE_ID=one HYPERADE_WORKTREE_SLOT=1 HYPERADE_PORT_BASE=19010');
  assert.match(text(row()), /copied/);
  const prune = () => button(paint(), 'Prune merged & clean');
  assert.ok(prune().disabled);
  await prune().onClick();
  props.localSetup = true;
  props.demo = true;
  assert.ok(prune().disabled);
  props.demo = false;
  for (const gate of ['disabled', 'busy']) {
    props[gate] = true;
    assert.equal(all(paint()).filter(v => v.type.name === 'TreeRow').length, 3);
    assert.ok(prune().disabled);
    prune().onClick();
    assert.equal(write, undefined);
    props[gate] = false;
  }
  const action = prune();
  assert.equal(action.disabled, false);
  action.onClick();
  assert.equal(calls.length, 1, 'only the Commander write callback may POST');
  assert.equal(typeof write, 'function');
  await act(write);
  await flush();
  assert.deepEqual(calls[1], [path + '/worktrees/prune', 'POST', { workspace_id: 'w 1', target_ref: head }]);
  assert.equal(refreshed, 1);
  assert.equal(calls.length, 3);
  assert.match(text(paint()), /Uncommitted changes.*Branch not merged.*Cannot read worktree.*Worktree locked.*Git operation failed.*Pruned.*Branch not deleted/);
  await pruneWorktrees(target, 'w', 'release');
  assert.deepEqual(calls.at(-1)[2], { workspace_id: 'w', target_ref: 'release' });
  const { clearDraft } = await import(await moduleUrl('views/CommanderView.tsx', {}, src => [
    "export function clearDraft(paths, path) { let cleared = false; const draftTree={}, treeTask={}, primaryRaceMeta=null, selection={workspace:'source'};",
    "const setCreated=()=>{}, refreshWorkspaces=()=>{}, setListRefresh=()=>{}, setTreeNotice=()=>{}, isCurrent=()=>true, choose=()=>{cleared=true}, matchWorkspace=()=>({path}), pathKey=p=>p;",
    src.slice(src.indexOf('  function treeRemoved('), src.indexOf('  function chooseProvider(')),
    "treeRemoved('', paths); return cleared; }",
  ].join('\n')));
  for (const id of [tree.task_id, second.task_id]) {
    let removed, paths;
    props.activeTask = id;
    props.onPruned = (value, deleted) => { removed = value; paths = deleted; };
    const before = calls.length;
    prune().onClick();
    await act(write);
    await flush();
    assert.equal(removed, true, 'pruned and branch_not_deleted both remove the active checkout');
    assert.equal(clearDraft(paths, id === tree.task_id ? second.path : tree.path), true);
    assert.equal(clearDraft(paths, '/kept'), false);
    assert.deepEqual(calls.slice(before).map(c => c[1]), ['POST'], 'do not reload a removed workspace');
  }
});

const note = { path: 'src/a.ts', side: 'new', line: 7, snippet: 'a', comment: 'fix' };
test('single-line Markdown stays byte identical; range quotes, limits and head are explicit', () => {
  const legacy = '### ' + '\x60src/a.ts:7\x60 (new)\n\n>     a\n\nfix';
  assert.equal(commentsMarkdown([note]), legacy);
  assert.equal(commentsMarkdown([{ ...note, endLine: 7 }]), legacy);
  const range = { ...note, endLine: 9, snippet: 'a\nb\nc' };
  assert.equal(commentsMarkdown([range], '123456789'), 'Review on \x601234567\x60\n\n### \x60src/a.ts:7-9\x60 (new)\n\n>     a\n>     b\n>     c\n\nfix');
  assert.ok(commentsMarkdown([{ ...range, snippet: 's'.repeat(1030), comment: 'c'.repeat(2010) }])
    .endsWith('>     ' + 's'.repeat(1024) + '\n\n' + 'c'.repeat(2010)));
});

test('reverse Shift-click on one side retains the draft and edits a saved range in place', ctx => {
  const file = { path: note.path, diff: '@@ -7,3 +7,3 @@\n a\n-bad\n+b\n c\n' };
  let comments = [];
  const drafts = new Map();
  const paint = mount(ctx, () => DiffPane({ file, comments, drafts, split: true, change: v => { comments = v; } }));
  const click = (n, shiftKey = false) => find(paint(), 'button').find(b => b['aria-label'] === 'Comment on New line ' + n).onClick({ shiftKey });
  click(9);
  find(paint(), 'textarea')[0].onInput({ currentTarget: { value: 'fix' } });
  click(7, true);
  assert.match(text(paint()), /New 7-9/);
  assert.equal(find(paint(), 'textarea')[0].value, 'fix');
  const save = value => {
    const currentTarget = new FormData();
    currentTarget.set('comment', value);
    find(paint(), 'form')[0].onSubmit({ preventDefault() {}, currentTarget });
  };
  globals(ctx, { FormData: class extends FormData { constructor(form) { super(); if (form) return form; } } });
  save('fix');
  assert.deepEqual(comments, [{ ...note, endLine: 9, snippet: 'a\nb\nc' }]);
  assert.match(text(paint()), /New 7-9/);
  button(paint(), 'Edit').onClick();
  save('better');
  assert.equal(comments.length, 1);
  assert.equal(comments[0].comment, 'better');
  button(paint(), 'Edit').onClick();
  const input = find(paint(), 'textarea')[0];
  assert.equal(input.maxLength, 2000);
  const long = 'x'.repeat(2000) + '!';
  input.onInput({ currentTarget: { value: long } });
  save(long);
  assert.equal(comments[0].comment, 'better');
  assert.equal(find(paint(), 'textarea')[0].value, long);
  assert.equal(drafts.get(file.path).text, long);
  save(long.slice(0, 2000));
  assert.equal(comments[0].comment.length, 2000);
});

test('malformed, hostile or blocked session storage cannot break review', ctx => {
  let raw;
  globals(ctx, { sessionStorage: { getItem: () => raw, setItem() { throw Error(); }, removeItem() { throw Error(); } } });
  for (raw of ['bad', '{}', 'null', JSON.stringify([null, {}, { ...note, endLine: 1 }, { ...note, side: 'evil' },
    { ...note, snippet: {} }, { ...note, line: 1.1 }, { ...note, comment: [] }])]) assert.deepEqual(loadDiffComments('k'), []);
  saveDiffComments('k', [note]);
  saveDiffComments('k', []);
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, get() { throw Error(); } });
  assert.deepEqual(loadDiffComments('k'), []);
  saveDiffComments('k', [note]);
});

test('live review restores by node, adapter, workspace, thread and head only; never persist checkpoints', async ctx => {
  let head = 'abcdef012', focus, sent;
  const files = [{ path: note.path }];
  const calls = hub(ctx, url => url.includes('/summary?') ? { head, files: [] } : { files });
  const map = new Map();
  globals(ctx, { sessionStorage: { getItem: k => map.get(k), setItem: (k, v) => map.set(k, v), removeItem: k => map.delete(k) } });
  const open = async extra => {
    const props = { target, thread: 't', workspaceId: 'w', readCheckpoint: async () => ({ files }), onSecondLook: v => { focus = v; },
      send: v => { sent = v; }, ...extra };
    const paint = mount(ctx, () => Review(props));
    await flush();
    return { paint, pane: () => find(paint(), DiffPane)[0] };
  };
  const sessions = new Map();
  (await open({ sessions })).pane().change([note]);
  assert.equal(map.size, 1);
  for (const extra of [{ workspaceId: 'w2' }, { thread: 't2' }, { target: { ...target, node: 'other' } },
    { target: { ...target, adapter: 'dsh' } }, { request: { seq: 2 } }]) {
    const other = await open(extra);
    assert.deepEqual(other.pane().comments, []);
    if (extra.request) {
      other.pane().change([note]);
      assert.ok(button(other.paint(), i18n.t('diffClear')));
      assert.equal(button(other.paint(), i18n.t('secondLookOpen')), undefined);
      assert.equal(focus, undefined);
    }
    assert.equal(map.size, 1);
  }
  head = 'bcdefabcd';
  assert.deepEqual((await open({ sessions })).pane().comments, []);
  head = 'abcdef012';
  const restored = await open({});
  assert.deepEqual(restored.pane().comments, [note]);
  button(restored.paint(), i18n.t('secondLookOpen')).onClick();
  find(restored.paint(), 'button').find(b => b.class === 'primary').onClick();
  assert.equal(focus, commentsMarkdown([note], head));
  assert.equal(sent, focus);
  const send = await commanderSend();
  await send('read_only', sent);
  assert.deepEqual(calls.at(-1), [path + '/turns', 'POST', { prompt: focus, thread_id: 't', workspace_id: 'w',
    request_id: 'r', expected_turn_seq: 1, execution_policy: 'read_only' }]);
  restored.pane().change([]);
  assert.equal(map.size, 0);
});

for (const mode of ['accept', 'filtered', 'question', 'choice']) {
  test('triage ' + mode + ' resolves the top decision, refreshes the count and emits inbox.updated', async ctx => {
    const item = { id: 'a'.repeat(32), title: 'Review', summary: 'Inspect change', source: 'adapter', risk_level: 'high',
      node_id: 'desk', adapter_id: 'codex', filtered: mode === 'filtered', kind: mode === 'question' ? 'question' : 'approval' };
    if (mode === 'choice') item.options = [{ optionId: 'unsafe', kind: 'allow_always' }, { optionId: 'once', kind: 'allow_once' }];
    let events = 0, done = false;
    const calls = hub(ctx, url => {
      if (url.endsWith('/resolve')) { done = true; return { ok: true }; }
      return done ? { items: [], pending_count: 0 } : { items: [item, { id: 'second' }], pending_count: 2 };
    });
    const { counts } = await import(store);
    window.addEventListener('inbox.updated', () => events++, { once: true });
    const paint = mount(ctx, () => MobileTriageCard({ localSetup: false }));
    await flush();
    assert.equal(calls[0][0], '/api/inbox?status=pending&limit=20');
    assert.match(text(paint()), /2 waiting/);
    assert.equal(find(paint(), DecisionItemCard).length, 1);
    const props = () => find(paint(), DecisionItemCard)[0];
    const controls = () => DecisionItemCard(props());
    assert.match(text(controls()), /High.*Review.*desk · codex.*Inspect change/);
    assert.ok(!button(controls(), 'Cancel'));
    props().onReason('  ok  ');
    const payload = { decision: 'accept', reason: 'ok' };
    if (mode === 'filtered') {
      assert.ok(button(controls(), 'Accept').disabled);
      await props().onSubmit('accept');
      await props().onSubmit('answer', 'no');
      await props().onSubmit('cancel');
      assert.equal(calls.length, 1);
      payload.decision = 'decline';
    } else if (mode === 'question' || mode === 'choice') {
      payload.decision = 'answer';
      if (mode === 'question') {
        props().onFreeAnswer('hello');
        payload.answer = 'hello';
      } else {
        assert.doesNotMatch(text(controls()), /unsafe/);
        props().onSubmit('accept');
        props().onSubmit('answer', { optionId: 'unsafe' });
        assert.equal(calls.length, 1);
        props().onChoice('once');
        payload.answer = { optionId: 'once' };
      }
    }
    button(controls(), { accept: 'Accept', decline: 'Decline', answer: 'Answer' }[payload.decision]).onClick();
    await flush();
    assert.deepEqual(calls[1], [`/api/inbox/${item.id}/resolve`, 'POST', payload]);
    assert.equal(events, 1);
    assert.deepEqual(counts.slice(-2), [2, 0]);
    assert.equal(paint(), null);
  });
}

test('mobile and dialog share one snapshot and write lock, reject stale decisions and reconcile 409', async ctx => {
  globals(ctx, { location: { origin: 'http://localhost' } });
  const refresh = Promise.withResolvers(), pending = Promise.withResolvers();
  const posts = [], reads = [];
  const item = { id: 'shared', source: 'adapter', kind: 'approval', status: 'pending' };
  const snapshot = () => Response.json({ items: [item], pending_count: 1 });
  ctx.mock.method(globalThis, 'fetch', async (url, init) => {
    if (init.method === 'POST') {
      posts.push([url, JSON.parse(init.body)]);
      return posts.length === 1 ? pending.promise : Response.json({ ok: false, already_settled: true, status: 'accepted' });
    }
    reads.push(url);
    return reads.length === 2 ? refresh.promise : snapshot();
  });
  const mobile = mount(ctx, () => MobileTriageCard({ localSetup: true }));
  const dialog = mount(ctx, () => DecisionInbox({ revision: 0, onCount() {}, close() {} }));
  const card = paint => find(paint(), DecisionItemCard)[0];
  await flush();
  assert.equal(getEventListeners(window, 'inbox.updated').length, 1);
  assert.deepEqual(reads, ['/api/inbox?status=pending&limit=50']);
  const stale = card(mobile);
  assert.equal(stale.item, card(dialog).item);
  act(() => window.dispatchEvent(new Event('inbox.updated')));
  await flush();
  assert.ok(card(mobile).busy && card(dialog).busy);
  stale.onSubmit('accept');
  card(dialog).onSubmit('decline');
  assert.equal(posts.length, 0);
  refresh.resolve(snapshot());
  await flush();
  assert.notEqual(card(mobile).item, stale.item);
  stale.onSubmit('accept');
  assert.equal(posts.length, 0);
  const accept = card(mobile).onSubmit, decline = card(dialog).onSubmit;
  act(() => { accept('accept'); accept('accept'); decline('decline'); });
  assert.deepEqual(posts, [['/api/inbox/shared/resolve', { decision: 'accept' }]]);
  assert.ok(card(mobile).busy && card(dialog).busy);
  pending.resolve(Response.json({ error: 'needs_reconcile' }, { status: 409 }));
  await flush();
  assert.equal(reads.length, 3);
  assert.equal(card(mobile).note, i18n.t('inboxNeedsReconcile'));
  assert.equal(card(mobile).item, card(dialog).item);
  assert.ok(!card(mobile).busy && !card(dialog).busy);
  const next = card(dialog).onSubmit, other = card(mobile).onSubmit;
  act(() => { next('decline'); other('accept'); });
  await flush();
  assert.equal(posts.length, 2);
  assert.equal(posts[1][1].decision, 'decline');
  assert.equal(reads.length, 4);
  assert.equal(card(dialog).note, i18n.t('inboxAlreadySettled', { status: 'accepted' }));
});

for (const trigger of ['inbox.updated', '409 needs_reconcile']) {
  test(trigger + ' then GET 503 keeps both inboxes read-only until a successful refresh', async ctx => {
    globals(ctx, { location: { origin: 'http://localhost' } });
    const item = { id: 'old', source: 'adapter', kind: 'approval', status: 'pending' };
    let reads = 0, posts = 0;
    const reconcile = trigger.startsWith('409');
    ctx.mock.method(globalThis, 'fetch', async (_, init) => {
      if (init.method === 'POST') {
        posts++;
        if (reconcile && posts === 1) return Response.json({ error: 'needs_reconcile' }, { status: 409 });
        return Response.json({ error: 'forbidden' }, { status: 403 });
      }
      if (++reads === 2) return Response.json({ error: 'offline' }, { status: 503 });
      return Response.json({ items: [item], pending_count: 1 });
    });
    const mobile = mount(ctx, () => MobileTriageCard({ localSetup: true }));
    const dialog = mount(ctx, () => DecisionInbox({ revision: 0, onCount() {}, close() {} }));
    const card = paint => find(paint(), DecisionItemCard)[0];
    const refresh = paint => button(paint(), i18n.t('refresh'));
    await flush();
    const original = card(mobile);
    if (reconcile) original.onSubmit('accept');
    else window.dispatchEvent(new Event('inbox.updated'));
    await flush();
    assert.equal(reads, 2);
    for (const paint of [mobile, dialog]) {
      const row = card(paint);
      assert.equal(row.item, original.item);
      assert.ok(find(DecisionItemCard(row), 'button').every(b => b.disabled));
      assert.equal(refresh(paint).disabled, false);
      row.onSubmit('decline');
    }
    original.onSubmit('accept');
    assert.equal(posts, Number(reconcile));
    act(() => refresh(reconcile ? dialog : mobile).onClick());
    assert.ok(refresh(mobile).disabled && refresh(dialog).disabled);
    await flush();
    assert.equal(reads, 3);
    assert.ok(!card(mobile).busy && !card(dialog).busy);
    original.onSubmit('accept');
    assert.equal(posts, Number(reconcile));
    card(mobile).onSubmit('decline');
    await flush();
    assert.equal(posts, Number(reconcile) + 1);
    assert.equal(reads, 3, 'ordinary 403 does not invalidate the snapshot');
    assert.ok(!card(mobile).busy && !card(dialog).busy);
  });
}

test('mobile triage is lazy and first; onboarding offers 2-card agent and edit habit choices on step 2', async ctx => {
  const home = await read('MobileHome.tsx');
  assert.ok(home.indexOf('<MobileTriageCard ') > 0 && home.indexOf('<MobileTriageCard ') < home.indexOf('<MobileMesh '));
  assert.match(home, /!data.demo && pending > 0/);
  assert.match(home, /lazyView\(.*import\('\.\/views\/MobileTriageCard'\)/);
  const { default: Onboarding } = await import(await view('OnboardingModal', {
    '../state': data('export const useStore=f=>f({theme:{preset:"dark",sprite_enabled:true},nodes:[{transport:"loopback",adapters:[{id:"codex",probe_status:"ready",online:true}]}]});'),
    '../native': data('export const post=()=>{},isNative=()=>false;'),
    '../hud': data('export const Emblem="emblem";'),
    '../icons': data('export const Check="check";'),
    '../updatePreferences': data('export const autoCheckUpdates=()=>true,saveAutoCheckUpdates=()=>true;'),
    '../types': data('export const agentDisplay=id=>id,commercial=false,presets={dark:{label:"dark"},light:{label:"light"},geek:{label:"geek"}},probeLabel={ready:"connected"},spriteUrl=()=>"/s.webp";'),
  }));
  const tree = mount(ctx, () => Onboarding({ open: true, step: 1, onStepChange: () => {}, onPause: () => {}, onComplete: () => {}, disabled: false, chooseTheme: () => {} }))();
  const cards = find(tree, 'section').filter(n => String(n.class ?? '').includes('onboarding-card'));
  assert.equal(cards.length, 2);
  assert.match(text(tree), /codex/i);
  const qr = await read('views/QrModal.tsx');
  assert.match(qr, /<TailscalePanel[\s\S]*<details class="qr-advanced" onToggle=[\s\S]*advanced && <CloudflarePanel/);
});

test('Aegis UI styles stay layered, without side stripes or inner shadows', async () => {
  const css = ['views/mobileTriage.css', 'views/worktreeHygiene.css', 'views/onboarding.css', 'views/diff.css', 'ops.css'];
  const forbidden = /border(?:-left|-inline-start|Left|InlineStart)|box-shadow\s*:[^;]*\binset\b/;
  for (const file of css) {
    const root = postcss.parse(await read(file));
    for (const layer of root.nodes) assert.ok(layer.name === 'layer' && ['views', 'components'].includes(layer.params));
    root.walkRules(rule => {
      if (file !== 'ops.css' || rule.selector.includes('.cmd-policy')) assert.doesNotMatch(rule.toString(), forbidden);
    });
  }
  assert.match(await read(css[0]), /min-height: 44px/);
  for (const name of ['PolicySelector', 'MobileTriageCard', 'WorktreeHygieneDrawer', 'DiffPane', 'GitDiffModal', 'OnboardingModal', 'QrModal', 'CommanderView'])
    assert.doesNotMatch(await read('views/' + name + '.tsx'), forbidden);
});
