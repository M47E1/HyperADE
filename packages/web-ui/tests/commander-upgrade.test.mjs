import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

const target = { node: 'desk', adapter: 'codex' };
const agent = '/api/nodes/desk/agents/codex';
const thread = 'session/a';
const checkpoints = agent + '/threads/session%2Fa/checkpoints';
const tree = { workspace_id: 'isolated', task_id: 'test', branch: 'hyperade/test' };
const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
const opsUrl = await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl });
const loadState = label => moduleUrl('state.ts', {
  './api': apiUrl, './types': typesUrl,
}, source => source + '\nexport { applyEvent }; // ' + label).then(url => import(url));
const hooks = data(`
  let slots, cursor;
  export function fixture(render) {
    const values = [];
    return () => { slots = values; cursor = 0; return render(); };
  }
  export function useState(initial) {
    const i = cursor++, state = slots;
    if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial;
    return [state[i], next => { state[i] = typeof next === 'function' ? next(state[i]) : next; }];
  }
  export function useMemo(fn, deps) {
    const i = cursor++, old = slots[i];
    if (!old || deps.some((d, j) => d !== old.deps[j])) slots[i] = { deps, value: fn() };
    return slots[i].value;
  }
  export function useEffect(fn, deps) {
    const i = cursor++, old = slots[i];
    if (old && deps.every((d,j) => d === old.deps[j])) return;
    old?.cleanup?.();
    slots[i] = { deps, cleanup: fn() };
  }
`);
const { fixture } = await import(hooks);
const deps = {
  ...jsx, 'preact/hooks': hooks, '../api': apiUrl, '../commanderOpsApi': opsUrl,
  '../ui': data('export const Modal="dialog", Notice="notice";'),
  '../ReplyReader': data('export const ReplyReader="reader";'), '../replyText': await moduleUrl('replyText.ts'),
};
const { MessageBlocks, DiffModal, TurnDiff, splitHistory, turnMessages } = await import(await moduleUrl('views/MessageBlocks.tsx', deps));
const { WorktreeBadge, useIsolation, useRepository, isolationHint } = await import(await moduleUrl('views/WorktreeBadge.tsx', deps));
const nodes = value => Array.isArray(value) ? value.flatMap(nodes) : value?.props ? [value, ...nodes(value.props.children)] : [];
const find = (view, type) => nodes(view).filter(v => v.type === type);
const buttons = view => find(view, 'button').map(v => v.props);
const run = write => write();
await i18n.setLocale('en');

function mockApi(ctx, reply) {
  const requests = [];
  globalThis.location = { origin: 'http://localhost', hash: '#commander' };
  ctx.after(() => { delete globalThis.location; });
  ctx.mock.method(globalThis, 'fetch', async (url, init) => {
    requests.push([url, init.method ?? 'GET', init.body && JSON.parse(init.body)]);
    const result = await reply(url, init);
    return result instanceof Response ? result : Response.json(result);
  });
  return requests;
}

test('isolation defaults on, persists opt-out and only recognizes a managed Git checkout', async ctx => {
  const prefs = new Map();
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => prefs.get(key), setItem: (key, value) => prefs.set(key, value),
  } });
  ctx.after(() => saved ? Object.defineProperty(globalThis, 'localStorage', saved) : delete globalThis.localStorage);
  const [enabled, choose] = fixture(useIsolation)();
  assert.equal(enabled, true);
  choose(false);
  assert.equal(fixture(useIsolation)()[0], false);
  const calls = mockApi(ctx, url => url.includes('/git/summary') ? {
    git_available: true, is_git_repo: !url.includes('plain'), branch: url.includes('plain') ? null : tree.branch,
  } : [{ ...tree, is_hyperade: !url.includes('unmanaged') }]);
  for (const id of ['', 'plain', 'unmanaged', 'linked']) {
    const repo = fixture(() => useRepository(target, id, 0)[0]);
    repo();
    await setImmediate();
    const value = repo();
    assert.equal(!!value?.git, ['unmanaged', 'linked'].includes(id));
    assert.equal(value?.tree?.branch, id === 'linked' ? tree.branch : undefined);
  }
  assert.equal(calls.length, 5);
});

test('late workspace paths and equivalent targets reuse the same repository probe', async ctx => {
  let path, signal;
  const calls = mockApi(ctx, (url, init) => {
    if (url.includes('/git/summary')) {
      signal = init.signal;
      return { git_available: true, is_git_repo: true, branch: tree.branch };
    }
    return [{ path: 'base' }, { ...tree, is_hyperade: true, path: 'linked' }];
  });
  const repo = fixture(() => useRepository({ ...target }, 'isolated', 0, path)[0]);
  repo();
  const first = signal;
  path = 'linked';
  repo();
  assert.equal(first.aborted, false);
  await setImmediate();
  assert.equal(repo().tree.path, 'linked');
  path = 'base';
  assert.equal(repo().tree, undefined);
  path = 'linked';
  const value = repo();
  assert.equal(value.tree.path, path);
  assert.equal(value.primaryPath, 'base');
  assert.deepEqual(calls.map(([url]) => url), [
    agent + '/git/summary?workspace_id=isolated', agent + '/worktrees?workspace_id=isolated',
  ]);
});

test('isolation needs a resolved workspace and a first commit; explicitly opting out never waits for Git', async ctx => {
  const { plan } = await import(await moduleUrl('views/CommanderView.tsx', {}, source => `
    export function plan(workspaces, isolated, probe, isolationHint, created, workspace = '') {
      const readiness = '', boundWorkspace = '';
      const selection = { workspace }, treeTask = {}, thread = '', blocked = false, draft = 'hello', demo = false;
      const running = false, uploading = false, recovery = 0, target = {}, useRepository = () => [probe], useMemo = fn => fn();
      ${source.slice(source.indexOf('  const draftTree ='), source.indexOf('  const rowProps ='))}
      return { canSend, isolate, showIsolation, hint, activeWorkspaceId };
    }
  `));
  const base = { id: 'base' };
  for (const projects of [[], [base, { id: 'other' }]]) {
    const pending = plan(projects, true, undefined, isolationHint);
    assert.equal(pending.canSend, true);
    assert.equal(pending.showIsolation, false);
    assert.equal(pending.hint, '');
    assert.equal(plan(projects, false, undefined, isolationHint).canSend, true);
  }
  mockApi(ctx, url => {
    if (url.includes('failed')) throw new DOMException('timeout', 'TimeoutError');
    return { git_available: true, is_git_repo: true, unborn: true };
  });
  for (const id of ['unborn', 'failed']) {
    const projects = [{ id }];
    const read = fixture(() => useRepository(target, id, 0)[0]);
    assert.equal(plan(projects, true, read(), isolationHint).canSend, true);
    assert.equal(plan(projects, false, undefined, isolationHint).canSend, true);
    await setImmediate();
    const repo = read();
    const pending = plan(projects, true, repo, isolationHint);
    if (id === 'unborn') {
      assert.equal(pending.canSend, false);
      assert.match(pending.hint, /first commit/);
    } else {
      assert.equal(pending.canSend, true);
      assert.equal(pending.showIsolation, false);
    }
    assert.equal(plan(projects, false, repo, isolationHint).canSend, true);
  }
  assert.equal(plan([base], true, { git: false }, isolationHint).showIsolation, false);
  const ready = plan([base, { id: 'other' }], true, { git: true }, isolationHint, undefined, 'base');
  assert.equal(ready.isolate && ready.canSend, true);
  assert.equal(plan([base], true, undefined, isolationHint, tree, 'base').activeWorkspaceId, 'isolated');
});

test('a lost create receipt is reconciled before retry; a failed start keeps the checkout and supports mid-thread effort changes', async ctx => {
  let starts = 0;
  const task = { task_id: 'request-1', branch: 'hyperade/request-1', path: '/repo/isolated' };
  const calls = mockApi(ctx, url => {
    if (url.endsWith('/worktrees')) throw new TypeError('lost response');
    if (url.includes('/worktrees?')) return [{ ...task, is_hyperade: true }];
    if (url.endsWith('/workspaces')) return [{ id: 'isolated', path: task.path }];
    return ++starts === 1 ? {} : { thread_id: thread };
  });
  const ui = await import(await moduleUrl('views/CommanderView.tsx', deps, source => `
    import { t } from '../i18n';
    import { createWorktree } from '../commanderOpsApi';
    import { startTurn } from '../routeApi';
    ${source.slice(source.indexOf('export function ModelPicker'), source.indexOf('export function ApprovalCard'))}
    let serial = 0;
    export let created;
    const noop = () => {}, batch = {}, pinned = {}, retryId = {}, treeTask = {}, stagedDraftRef = {}, newId = () => 'request-' + ++serial;
    export async function send(target, thread, draftTree, isolated, model, effort, executionPolicy = 'default') {
      const ready = true, boundWorkspace = '', activeWorkspaceId = 'isolated', demo = false;
      const saveDraft = noop, saveMedia = noop, draftScope = 'draft';
      const live = { detail: { workspace_id: 'isolated' } }, selection = { workspace: 'base' };
      const canSend = true, isCurrent = () => true, running = false, scope = 'draft', draft = 'hello', attachments = [], attachedContexts = [];
      const isolate = !thread && isolated && !draftTree, source = 'base', expectedSeq = () => 3;
      const getState = () => ({epoch:1}), epoch = 1, supportsModels = false, eventVersion = noop, extMod = undefined, clearContexts = noop;
      const setCreated = value => { created = value; }, refreshWorkspaces = noop, setMedia = noop, setMediaError = noop, choose = noop, setDraft = noop;
      const saveReceipt = (_, receipt) => receipt.thread_id;
      let pending;
      const act = (_, operation) => { pending = operation(); };
      ${source.slice(source.indexOf('  function send()'), source.indexOf('  const renderThreadRow'))}
      send();
      await pending;
    }
  `));
  const { send, ModelPicker } = ui;
  await assert.rejects(send(target, '', undefined, true), /lost response/);
  assert.equal(starts, 0);
  await assert.rejects(send(target, '', undefined, true), /receipt/);
  assert.equal(ui.created.workspace_id, 'isolated');
  await send(target, '', ui.created, true);
  await send(target, '', undefined, false);
  const catalog = { default_model: 'a', models: [{ id: 'a', efforts: ['low'] }, { id: 'b', efforts: ['medium', 'high'], default_effort: 'medium' }] };
  let choice = { model: 'a', effort: 'low' };
  const picker = disabled => find(ModelPicker({ ...choice, catalog, disabled, change: next => { choice = next; } }), 'select');
  assert.ok(picker(true).every(v => v.props.disabled));
  picker(false)[0].props.onChange({ currentTarget: { value: 'b' } });
  assert.deepEqual(choice, { model: 'b', effort: '' });
  picker(false)[1].props.onChange({ currentTarget: { value: 'high' } });
  await send(target, thread, undefined, true, choice.model, choice.effort);
  assert.deepEqual(calls.slice(0, 3), [
    [agent + '/worktrees', 'POST', { workspace_id: 'base', task_id: task.task_id }],
    [agent + '/worktrees?workspace_id=base', 'GET', undefined], [agent + '/workspaces', 'GET', undefined],
  ]);
  assert.deepEqual(calls.slice(3).map(([url, , body]) => [url, body.workspace_id]), ['isolated', 'isolated', 'base', 'isolated'].map(id => [agent + '/turns', id]));
  assert.deepEqual(calls[3], calls[4]);
  assert.deepEqual(calls.at(-1)[2], { thread_id: thread, prompt: 'hello', workspace_id: 'isolated',
    model: 'b', effort: 'high', request_id: 'request-4', expected_turn_seq: 3 });
  assert.equal(find(picker(false)[1], 'option')[0].props.children, 'Effort · medium');
  picker(false)[1].props.onChange({ currentTarget: { value: '' } });
  await send(target, thread, undefined, true, choice.model, choice.effort);
  assert.equal(calls.at(-1)[2].effort, 'medium');
});

test('a missing worktree retries with the same task id and rejects a mismatched receipt', async ctx => {
  const { createWorktree } = await import(opsUrl);
  let receipt = tree;
  const calls = mockApi(ctx, url => url.includes('?') ? [] : receipt);
  assert.deepEqual(await createWorktree(target, 'base', 'test', true), tree);
  assert.deepEqual(calls[1][2], { workspace_id: 'base', task_id: 'test' });
  receipt = { ...tree, workspace_id: 'base' };
  await assert.rejects(createWorktree(target, 'base', 'test', false), /worktree receipt/);
  receipt = tree;
  await assert.rejects(createWorktree(target, 'base', 'other', false), /worktree receipt/);
});

test('dirty cleanup shows at most 50 paths, cancel drops force and only a second confirmation sends force=1', async ctx => {
  const paths = Array.from({ length: 60 }, (_, i) => 'dir/' + i);
  const calls = mockApi(ctx, url => url.includes('force=1') ? { ok: true, branch_deleted: true }
    : Response.json({ error: 'dirty_worktree', dirty_paths: paths }, { status: 409 }));
  let removed = 0;
  const view = fixture(() => WorktreeBadge({ target, tree, workspace: 'repo & a', run, removed: () => removed++ }));
  const clean = async () => {
    buttons(view())[0].onClick();
    await buttons(view()).at(-1).onClick();
  };
  await clean();
  assert.equal(calls.length, 1);
  assert.deepEqual(find(view(), 'pre')[0].props.children.split('\n'), paths.slice(0, 50));
  buttons(view()).find(b => b.children === 'Cancel').onClick();
  assert.equal(removed, 0);
  await clean();
  assert.equal(removed, 0);
  await buttons(view()).at(-1).onClick();
  assert.equal(removed, 1);
  const url = agent + '/worktrees/test?workspace_id=repo+%26+a';
  assert.deepEqual(calls.map(([path, method]) => [path, method]), [url, url, url + '&force=1'].map(path => [path, 'DELETE']));
});

test('a busy worktree cannot be force-removed even if the server includes paths', async ctx => {
  const calls = mockApi(ctx, () => Response.json({ error: 'thread_busy', dirty_paths: ['sample'] }, { status: 409 }));
  const view = fixture(() => WorktreeBadge({ target, tree, workspace: 'repo', run, removed: assert.fail }));
  buttons(view())[0].onClick();
  await assert.rejects(buttons(view()).at(-1).onClick(), /thread_busy/);
  assert.equal(find(view(), 'pre').length, 0);
  assert.equal(calls.length, 1);
  assert.doesNotMatch(calls[0][0], /force=1/);
});

test('removal reports the retained branch and pending checkpoint cleanup independently', async ctx => {
  const calls = mockApi(ctx, () => ({ ok: true, checkpoint_cleanup_pending: true, branch_deleted: false }));
  let notice;
  const view = fixture(() => WorktreeBadge({ target, tree, workspace: 'repo', run, removed: value => { notice = value; } }));
  buttons(view())[0].onClick();
  find(view(), 'input')[0].props.onChange({ currentTarget: { checked: true } });
  await buttons(view()).at(-1).onClick();
  assert.match(calls[0][0], /delete_branch=1/);
  assert.match(notice, /Branch hyperade\/test was kept/);
  assert.match(notice, /directory was removed.*cleanup is still pending/);
});

test('frame merges text and tool upserts, preserves pending approvals, rejects stale turn blocks and never duplicates a delta', async ctx => {
  let paint;
  globalThis.requestAnimationFrame = fn => { paint = fn; return 1; };
  globalThis.cancelAnimationFrame = () => { paint = undefined; };
  ctx.after(() => { delete globalThis.requestAnimationFrame; delete globalThis.cancelAnimationFrame; });
  mockApi(ctx, () => ({ nodes: [{ id: target.node, adapters: [target.adapter] }] }));
  const state = await loadState('batch');
  await state.refreshMesh();
  const emit = (type, payload) => state.applyEvent({ type, payload }, false, target, thread, key);
  const key = state.threadKey(target, thread);
  const live = () => state.getThreadState(state.getState(), key);
  const block = (kind, text) => emit('turn.block', { turn_id: 'a', op: 'append', block: { kind, text } });
  const tool = status => emit('turn.block', { turn_id: 'a', op: 'upsert', block: { kind: 'tool_call', name: 'test', call_id: '1', status } });
  emit('turn.started', { turn_id: 'a' });
  const readAt = state.eventVersion();
  let writes = 0;
  ctx.after(state.subscribeState(() => writes++));
  block('thinking', 'work');
  tool('running');
  for (let i = 0; i < 500; i++) {
    block('text', 'x');
    emit('turn.delta', { delta: 'x' });
  }
  emit('turn.metrics', { turn_id: 'a', output_tokens: 7 });
  assert.equal(writes, 0);
  paint();
  assert.equal(writes, 1);
  const original = live().blocks;
  assert.equal(original.length, 3);
  tool('ok');
  state.saveDetail(key, { messages: [], pending_approvals: [{ request_id: 'p' }] }, readAt, state.getState().epoch);
  assert.equal(live().approvals[0].request_id, 'p');
  assert.equal(original[1].status, 'running');
  assert.equal(live().blocks[1].status, 'ok');
  assert.equal(live().blocks[2].text, 'x'.repeat(500));
  emit('turn.completed', { turn_id: 'a' });
  emit('turn.checkpoint', { turn_id: 'a', seq: 9, kind: 'after', files_changed: 1, additions: 1, deletions: 2 });
  paint();
  const rows = turnMessages([], live());
  assert.equal(rows.length, 1);
  assert.equal(rows[0].blocks.length, 3);
  assert.equal(rows[0].meta.output_tokens, 7);
  assert.equal(rows[0].meta.checkpoint_seq, 9);
  assert.equal(live().running, false);
  emit('turn.started', { turn_id: 'b' });
  block('text', 'late');
  assert.equal(live().blocks, undefined);
  assert.equal(live().metrics, undefined);
});

test('continuous replay retains a turn, a rejected cursor discards it, and both Drop events reach listeners', async ctx => {
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  globalThis.requestAnimationFrame = () => 1;
  globalThis.cancelAnimationFrame = () => {};
  ctx.after(() => { delete globalThis.requestAnimationFrame; delete globalThis.cancelAnimationFrame; });
  const frame = (seq, type, payload) => 'data: ' + JSON.stringify({ seq, type, payload,
    node_id: target.node, adapter_id: target.adapter, thread_id: thread }) + '\n\n';
  const block = (seq, turn_id, text) => frame(seq, 'turn.block', { turn_id, op: 'append', block: { kind: 'text', text } });
  const stream = value => new Response(value, { headers: { 'Content-Type': 'text/event-stream' } });
  let cursor = 1;
  const calls = mockApi(ctx, url => {
    if (url === '/api/mesh/state') return { nodes: [{ id: target.node, adapters: [target.adapter] }], event_cursor: cursor };
    if (url.endsWith('since=1')) return stream(block(2, 'a', 'old') + block(3, '', ' answer'));
    if (url.endsWith('since=3')) { cursor = 700; return new Response(null, { status: 409 }); }
    if (url.endsWith('since=700')) return stream(frame(701, 'drop.clip_added', {}) + block(702, 'b', 'new') + frame(703, 'drop.outbox_updated', {}));
    return { running: true, turn_seq: cursor, messages: [{ role: 'user', text: cursor === 1 ? 'A' : 'B' }] };
  });
  const state = await loadState('cursor reset');
  await state.refreshMesh();
  const key = state.threadKey(target, thread);
  const live = () => state.getThreadState(state.getState(), key);
  state.saveReceipt(target, { thread_id: thread, turn_id: 'a', status: 'running', turn_seq: 1 }, 'A', 'request', state.eventVersion());
  const drops = [];
  state.deferredListeners.add(event => drops.push(event.type));
  ctx.after(state.connectEvents(state.getState().epoch));
  await setImmediate();
  assert.equal(live().turn, 'a');
  ctx.mock.timers.tick(500);
  await setImmediate();
  assert.equal(live().blocks[0].text, 'old answer');
  ctx.mock.timers.tick(1000);
  await setImmediate();
  assert.equal(calls.at(-1)[0], '/api/events?since=700');
  assert.equal(live().turn, 'b');
  assert.equal(live().prompt, undefined);
  assert.equal(live().blocks[0].text, 'new');
  assert.deepEqual(drops, ['drop.clip_added', 'drop.outbox_updated']);
});

test('opening mid-turn keeps earlier text and upserts, then trusts the completed plain projection', () => {
  const tool = { kind: 'tool_call', call_id: 'tool', status: 'running' };
  const tail = [{ role: 'user', text: 'ask' },
    { role: 'assistant', text: 'first', blocks: [{ kind: 'text', text: 'first' }, tool] },
    { role: 'assistant', text: 'middle an' }];
  const live = { running: true, messages: [{ id: 's', text: 'answer' }],
    blocks: [{ ...tool, status: 'ok' }, { kind: 'text', text: 'answer' }] };
  const reply = turnMessages(tail, live).at(-1);
  assert.deepEqual(reply.blocks.map(block => block.text ?? block.status), ['first', 'ok', 'middle answer']);
  assert.equal(tool.status, 'running');
  const rendered = find(MessageBlocks({ message: reply }), 'reader').map(v => v.props.text);
  assert.deepEqual(rendered, ['first', 'middle answer']);
  const ended = { ...live, running: false, detailVersion: 5, runningVersion: 6 };
  assert.deepEqual(turnMessages(tail, ended).at(-1).blocks, reply.blocks, 'keep the merged reply until the final read');
  const final = [{ role: 'user', text: 'ask' }, { role: 'assistant', text: 'complete answer' }];
  assert.deepEqual(turnMessages(final, { ...ended, detailVersion: 7 }), final);
});

test('text outside the block byte budget remains visible exactly once', () => {
  const tool = { kind: 'tool_call', call_id: 'one', status: 'ok' };
  const read = (text, blocks) => find(MessageBlocks({ message: { text, blocks } }), 'reader').map(v => v.props.text);
  assert.deepEqual(read('answer', [tool]), ['answer']);
  assert.deepEqual(read('answer', [tool, { kind: 'text', text: 'ans' }]), ['answer']);
  assert.deepEqual(read('answer', [tool, { kind: 'text', text: 'wer' }]), ['answer']);
  assert.deepEqual(read('answer', [tool, { kind: 'text', text: 'answer' }]), ['answer']);
  assert.deepEqual(read('one two', [{ kind: 'text', text: 'one' }, tool, { kind: 'text', text: 'two' }]), ['one', 'two']);
});

test('all file chips in a turn retain its confirmed checkpoint when a fresh projection moves it into history', () => {
  const file = path => ({ role: 'assistant', text: '', blocks: [{ kind: 'file_change', path, status: 'M' }] });
  const history = [{ role: 'user', text: 'ask' }, file('a'), file('b'), { role: 'assistant', text: 'done' }];
  const links = new Map();
  const live = { turn: 't', messages: [], checkpoint: { seq: 7, turn_id: 't' } };
  const rows = turnMessages(history, live);
  splitHistory(history, links, 7, 'ask');
  const { earlier, tail } = splitHistory([...structuredClone(history), { role: 'user', text: 'ask' }, file('c')], links);
  for (const group of [rows, earlier]) for (const row of group.slice(1, 3)) {
    let request;
    buttons(MessageBlocks({ message: row, openDiff: value => { request = value; } }))[0].onClick();
    assert.deepEqual(request, { path: row.blocks[0].path, seq: 7 });
  }
  assert.equal(tail[1].meta, undefined);
  assert.equal(history[1].meta, undefined);
  const projected = structuredClone(history);
  projected[1].meta = { checkpoint_seq: 5 };
  assert.equal(splitHistory(projected).tail[2].meta.checkpoint_seq, 5);
  assert.equal(splitHistory(projected, links, undefined, 'next').projected, undefined);
});

test('500 turns keep a stable prefix, tool-only history and folded output; legacy replies use ReplyReader', () => {
  const blocks = [
    { kind: 'thinking', duration_ms: 3200, text: 'reason' },
    { kind: 'tool_call', call_id: '1', name: 'check', status: 'error', output: 'log', truncated: true },
    { kind: 'file_change', path: 'src/a.ts', status: 'R', additions: 4, deletions: 1 },
  ];
  const message = { role: 'assistant', blocks, text: '', meta: { checkpoint_seq: 4 } };
  const history = Array.from({ length: 500 }, (_, i) => [{ role: 'user', text: String(i) }, message]).flat();
  const { earlier, tail } = splitHistory(history);
  assert.equal(earlier.length, 998);
  assert.equal(earlier[1], message);
  assert.deepEqual(turnMessages(tail, { prompt: '499', messages: [] }), tail);
  let request;
  const result = MessageBlocks({ message, openDiff: value => { request = value; } });
  const [thinking, tool] = result.props.children[0];
  const thought = fixture(() => thinking.type(thinking.props));
  const call = fixture(() => tool.type(tool.props));
  assert.equal(find(thought(), 'pre').length, 0);
  assert.match(JSON.stringify(thought().props.children[0].props.children[1].props.children), /3\.2s/);
  assert.equal(find(call(), 'pre').length, 0);
  assert.equal(find(call(), 'span')[0].props['data-status'], 'error');
  assert.ok(find(call(), 'small').some(node => node.props.children === 'Output truncated'));
  call().props.onToggle({ currentTarget: { open: true } });
  assert.equal(find(call(), 'pre')[0].props.children, 'log');
  buttons(result)[0].onClick();
  assert.deepEqual(request, { path: 'src/a.ts', seq: 4 });
  assert.equal(find(MessageBlocks({ message: { text: 'legacy', blocks: [] } }), 'reader')[0].props.text, 'legacy');
});

test('checkpoint list and event use actual sequences, file diff targets one path and restore requires confirmation', async ctx => {
  const after = { kind: 'after', seq: 8, files_changed: 2, additions: 4, deletions: 1 };
  const calls = mockApi(ctx, url => {
    if (url.endsWith('/restore')) return { ok: true, seq: 8, pre_restore: { seq: 9 } };
    if (url.endsWith('/diff')) return { diff: 'all', files: [{ path: 'src/a.ts', diff: '+answer' }] };
    return [after, { ...after, kind: 'before', seq: 6 }];
  });
  let request, event;
  let synced = 0;
  const view = fixture(() => TurnDiff({ target, thread, event, seq: event?.seq, run, onRestored: async () => { synced++; },
    onLayout() {}, openDiff: value => { request = value; } }));
  assert.equal(view(), null);
  await setImmediate();
  buttons(view())[0].onClick();
  assert.deepEqual(request, { seq: 8 });
  const patch = fixture(() => DiffModal({ target, thread, request: { ...request, path: 'src/a.ts' }, workspace: 'w' }));
  patch();
  await setImmediate();
  assert.equal(find(patch(), 'pre')[0].props.children, '+answer');
  buttons(view())[1].onClick();
  assert.match(find(view(), 'p')[0].props.children, /pre_restore/);
  buttons(view()).find(b => b.children === 'Cancel').onClick();
  assert.equal(calls.length, 2);
  buttons(view())[1].onClick();
  assert.equal(calls.length, 2);
  assert.equal(synced, 0);
  await buttons(view()).at(-1).onClick();
  assert.equal(synced, 1);
  await setImmediate();
  assert.deepEqual(calls, [[checkpoints, 'GET', undefined], [checkpoints + '/8/diff', 'GET', undefined],
    [checkpoints + '/8/restore', 'POST', {}]]);
  assert.match(find(view(), 'small')[0].props.children, /pre_restore #9/);
  event = { ...after, seq: 12 };
  buttons(view())[0].onClick();
  assert.deepEqual(request, { seq: 12 });
  await setImmediate();
  assert.equal(find(view(), 'select')[0].props.value, 12, 'a late list must not hide the new event');
});

test('a terminal without a checkpoint refreshes the list and labels the previous diff as history', async ctx => {
  const after = { kind: 'after', seq: 11, files_changed: 1, additions: 2, deletions: 3 };
  let running = true, revision = 1;
  const calls = mockApi(ctx, () => [after]);
  const view = fixture(() => TurnDiff({ target, thread, running, revision, onLayout() {} }));
  view();
  await setImmediate();
  running = false;
  revision++;
  view();
  await setImmediate();
  assert.deepEqual(calls.map(row => row[0]), [checkpoints, checkpoints]);
  assert.equal(find(view(), 'option')[0].props.children[0], 'Past diff');
});

test('restore invalidates stale reads and retry bodies until the new thread sequence is available', async ctx => {
  let resolve;
  const calls = mockApi(ctx, url => url === '/api/mesh/state' ? { nodes: [{ id: target.node, adapters: [target.adapter] }] }
    : new Promise(done => { resolve = done; }));
  const state = await loadState('restore');
  await state.refreshMesh();
  const key = state.threadKey(target, thread), epoch = state.getState().epoch;
  const readAt = state.eventVersion();
  const old = { messages: [], turn_seq: 3 };
  state.saveDetail(key, old, readAt, epoch);
  const { controls } = await import(await moduleUrl('views/CommanderView.tsx', deps, source => `
    import { t } from '../i18n';
    import { errorText } from '../api';
    export function controls({ eventVersion, saveDetail, getThreadState, getState, refreshThread }, target, thread, epoch, key) {
      const retryId = { current: { seq: 3 } }, isCurrent = () => true, errors = [], setDetailError = value => errors.push(value);
      ${source.slice(source.indexOf('  function expectedSeq()'), source.indexOf('  function setModelChoice'))}
      return { retryId, syncAfterRestore, expectedSeq, errors };
    }
  `));
  const ui = controls(state, target, thread, epoch, key);
  const sync = ui.syncAfterRestore();
  assert.equal(calls.at(-1)[0], agent + '/threads/session%2Fa');
  assert.equal(ui.retryId.current, undefined);
  state.saveDetail(key, old, readAt, epoch);
  assert.equal(state.getThreadState(state.getState(), key).detail, undefined);
  assert.equal(ui.expectedSeq(), undefined);
  resolve({ ...old, turn_seq: 4 });
  await sync;
  assert.equal(ui.expectedSeq(), 4);
  const failed = ui.syncAfterRestore();
  resolve(new Response(null, { status: 503 }));
  await failed;
  assert.match(ui.errors[0], /Could not sync/);
  assert.equal(state.getThreadState(state.getState(), key).detail, undefined);
  assert.equal(ui.expectedSeq(), undefined);
});

test('Commander remains lazy, with matched strings, no hard-coded CJK or left accent and off-screen containment', async () => {
  const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
  const [view, api, state, css] = await Promise.all(['views/CommanderView.tsx', 'api.ts', 'state.ts', 'ops.css'].map(read));
  assert.doesNotMatch(api + state, /commanderOpsApi|\/worktrees|\/checkpoints/);
  assert.match(view, /!demo && !thread && .*repo\.git/);
  assert.match(view, /supportsModels && !!catalog\?\.models\.length && <ModelPicker/);
  assert.match(css, /\.cmd-turns article\[data-role\]\s*\{\s*content-visibility:\s*auto;\s*contain-intrinsic-size:\s*auto/);
  const sources = await Promise.all(['views/MessageBlocks.tsx', 'views/WorktreeBadge.tsx', 'ReplyReader.tsx'].map(read));
  assert.doesNotMatch(view + sources.join(''), /[\u3400-\u9fff]/);
  assert.doesNotMatch(css, /border-(left|inline-start)\s*:/);
  const dictionary = async locale => {
    const content = await read('i18n/commander/' + locale + '.ts');
    const entries = JSON.parse(content.slice(content.indexOf('{'), content.lastIndexOf('}') + 1));
    return Object.fromEntries(Object.entries(entries).map(([key, value]) => [key, (value.match(/\{\w+\}/g) ?? []).sort()]));
  };
  assert.deepEqual(await dictionary('en'), await dictionary('zh-CN'));
});
