import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import ts from 'typescript';
import { apiUrl, moduleUrl, scopeUrls, typesUrl } from './load.mjs';

const data = source => 'data:text/javascript;base64,' + Buffer.from(source).toString('base64');
const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
const compat = import.meta.resolve('preact/compat');
const opsUrl = await moduleUrl('commanderOpsApi.ts', { './api': apiUrl });
const commanderApiUrl = await moduleUrl('commanderApi.ts', { './api': apiUrl });
const messagesUrl = await moduleUrl('commanderMessages.ts');
const { visibleMessages } = await import(messagesUrl);
const target = { node: 'local', adapter: 'codex' };
const base = '/api/nodes/local/agents/codex';
const tick = async () => { await setImmediate(); await setImmediate(); };
const all = (value, predicate) => Array.isArray(value) ? value.flatMap(v => all(v, predicate))
  : value?.props ? [...(predicate(value) ? [value] : []), ...all(value.props.children, predicate)] : [];
const text = value => Array.isArray(value) ? value.map(text).join('')
  : typeof value === 'string' || typeof value === 'number' ? String(value) : value?.props ? text(value.props.children) : '';
const one = (vnode, predicate) => {
  const rows = all(vnode, predicate);
  assert.equal(rows.length, 1);
  return rows[0];
};
const button = (vnode, label) => one(vnode, v => v.type === 'button' && text(v) === label);
const change = (vnode, props) => vnode.props.onChange({ currentTarget: props });

// Fixtures exercise real VNodes and handlers without a browser or DOM dependency.
let frame;
function hook(factory, deps) {
  const owner = frame, index = owner.index++;
  const before = owner.slots[index];
  if (deps && before && deps.length === before.deps?.length && deps.every((v, i) => Object.is(v, before.deps[i]))) return before;
  return owner.slots[index] = Object.assign(factory(before, owner), { deps });
}
globalThis.__b112Hooks = {
  useState(initial) {
    const slot = hook(() => ({ value: typeof initial === 'function' ? initial() : initial }), []);
    return [slot.value, value => { slot.value = typeof value === 'function' ? value(slot.value) : value; }];
  },
  useRef: value => hook(() => ({ value: { current: value } }), []).value,
  useMemo: (create, deps) => hook(() => ({ value: create() }), deps).value,
  useCallback: (call, deps) => hook(() => ({ value: call }), deps).value,
  useEffect: (effect, deps) => hook((before, owner) => {
    const slot = {};
    owner.effects.push(() => { before?.clean?.(); slot.clean = effect(); });
    return slot;
  }, deps),
};
// Keep effect cleanup on the same object stored by the hook harness.
function fiber(Component) {
  const owner = { slots: [], index: 0, effects: [] };
  return {
    render(props) {
      frame = owner; owner.index = 0;
      try { return Component(props); } finally { frame = undefined; }
    },
    effects() { for (const run of owner.effects.splice(0)) run(); },
  };
}
const hooks = data('export const { useState, useRef, useMemo, useCallback, useEffect } = globalThis.__b112Hooks;');
const art = data('export function Art() {}');
const reader = data('export function ReplyReader() {}');
const ui = data('export function Modal() {} export function Notice() {}');
const blocksUrl = await moduleUrl('MessageBlocks.tsx', {
  ...jsx, 'preact/hooks': hooks, 'preact/compat': compat, './Art': art, './ReplyReader': reader, './ui': ui,
});
const badgeUrl = await moduleUrl('WorktreeBadge.tsx', {
  ...jsx, 'preact/hooks': hooks, './api': apiUrl, './ui': ui, './commanderOpsApi': opsUrl,
});
const { MessageBlocks, MessageRow, projectTurn, RestoreCheckpointDialog, TurnDiffPill } = await import(blocksUrl);
const { WorktreeBadge } = await import(badgeUrl);
const { Modal, Notice } = await import(ui);
const { ReplyReader } = await import(reader);

function mockApi(t, reply, hash = '#commander') {
  const requests = [];
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { hash, origin: 'http://localhost' } });
  t.after(() => descriptor ? Object.defineProperty(globalThis, 'location', descriptor) : delete globalThis.location);
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    const request = { path, init, method: init.method ?? 'GET', body: init.body && JSON.parse(init.body) };
    requests.push(request);
    const value = await reply(request);
    return value instanceof Response ? value : Response.json(value);
  });
  return requests;
}

test('SSE reduces ordered append/upsert, nested and flat metrics, checkpoint forms and turn boundaries', async t => {
  let animate;
  Object.assign(globalThis, {
    requestAnimationFrame: fn => { animate = fn; return 1; },
    cancelAnimationFrame: () => { animate = undefined; },
  });
  t.after(() => { delete globalThis.requestAnimationFrame; delete globalThis.cancelAnimationFrame; });
  const stream = new TransformStream(), writer = stream.writable.getWriter();
  const self = { id: 'local', name: 'Local', adapters: [{ id: 'codex' }] };
  mockApi(t, ({ path }) => path.startsWith('/api/events')
    ? new Response(stream.readable, { headers: { 'Content-Type': 'text/event-stream' } })
    : { self, nodes: [self], event_cursor: 0, demo_mode: false });
  const state = await import(await moduleUrl('state.ts', {
    './api': apiUrl, './types': typesUrl, 'preact/compat': compat,
  }));
  await state.refreshMesh();
  const close = state.connectEvents(state.getState().epoch);
  t.after(() => { close(); void writer.abort().catch(() => {}); });
  const key = state.threadKey(target, 't1');
  const live = () => state.getThreadState(state.getState(), key);
  let seq = 0;
  const send = async (turn_id, events) => {
    const rows = events.map(([type, payload]) => 'data: ' + JSON.stringify({
      seq: ++seq, node_id: 'local', adapter_id: 'codex', thread_id: 't1', type, payload: { turn_id, ...payload },
    }) + '\n\n');
    await writer.write(new TextEncoder().encode(rows.join('')));
    await tick();
    animate?.();
  };
  const thinking = { kind: 'thinking', text: 'Working' };
  const tool = { kind: 'tool_call', call_id: 'one', name: 'Test', status: 'running' };
  const done = { ...tool, status: 'ok', output: 'pass' };
  await send('turn-1', [
    ['turn.started', {}], ['turn.block', { op: 'append', block: thinking }],
    ['turn.block', { op: 'upsert', block: tool }],
  ]);
  const previous = live().structured.blocks;
  const last = { kind: 'text', text: 'Finished' };
  await send('turn-1', [
    ['turn.block', { op: 'append', block: last }], ['turn.block', { op: 'upsert', block: done }],
    ['turn.metrics', { meta: { model: 'sample', input_tokens: 0 } }],
    ['turn.metrics', { effort: 'high', duration_ms: 3210, output_tokens: 9 }],
    ['turn.checkpoint', { checkpoint_seq: 0 }],
  ]);
  assert.deepEqual(previous, [thinking, tool]);
  assert.deepEqual(live().structured, { blocks: [thinking, done, last],
    meta: { model: 'sample', input_tokens: 0, effort: 'high', duration_ms: 3210, output_tokens: 9, checkpoint_seq: 0 } });
  await send('turn-1', [['turn.completed', {}], ['turn.checkpoint', { seq: 4, kind: 'post_turn', files_changed: 2, additions: 5, deletions: 1 }]]);
  await send('unknown-turn', [['turn.block', { op: 'append', block: thinking }]]);
  assert.deepEqual(live().structured.blocks, [thinking, done, last]);
  assert.equal(live().structured.meta.checkpoint_seq, 4);
  assert.equal(live().structured.meta.files_changed, 2);
  assert.equal(live().running, false);
  await send('turn-2', [['turn.started', {}]]);
  assert.equal(live().structured, undefined);
});

test('structured blocks expand on demand, paginate UTF-8 output, focus files and preserve legacy replies', () => {
  const thinking = { kind: 'thinking', text: 'hidden thought', duration_ms: 3200 };
  const output = '1234567😀\n'.repeat(140);
  const tool = { kind: 'tool_call', call_id: 'one', name: 'Test', status: 'ok', summary: 'passed', output };
  const file = { kind: 'file_change', status: 'M', path: 'path with space.ts', additions: 5, deletions: 1 };
  const anchor = fiber(MessageBlocks), clicked = [];
  const props = { message: { role: 'assistant', text: 'legacy', blocks: [thinking, tool, file] },
    node: 'local', preview() {}, streaming: false, onDiff: path => clicked.push(path) };
  const card = anchor.render(props);
  const [tVNode, cVNode] = all(card, v => ['Thinking', 'Tool'].includes(v.type?.name));
  const thought = fiber(tVNode.type), call = fiber(cVNode.type);
  assert.equal(all(thought.render(tVNode.props), v => v.type === 'pre').length, 0);
  button(thought.render(tVNode.props), 'Thinking · 3.2s').props.onClick();
  assert.equal(text(one(thought.render(tVNode.props), v => v.type === 'pre')), 'hidden thought');
  button(thought.render(tVNode.props), 'Thinking · 3.2s').props.onClick();
  assert.equal(all(thought.render(tVNode.props), v => v.type === 'pre').length, 0);
  assert.equal(all(call.render(cVNode.props), v => v.type?.name === 'ToolOutput').length, 0);
  assert.match(text(call.render(cVNode.props)), /TestOKOutputpassed/);
  button(call.render(cVNode.props), 'Output').props.onClick();
  const outVNode = one(call.render(cVNode.props), v => v.type?.name === 'ToolOutput');
  const out = fiber(outVNode.type);
  assert.equal(text(one(out.render(outVNode.props), v => v.type === 'pre')).split('\n').length, 120);
  const wide = text(one(out.render({ output: '😀'.repeat(4000) }), v => v.type === 'pre'));
  assert.equal(Buffer.byteLength(wide), 8192);
  assert.equal(wide, '😀'.repeat(2048));
  button(out.render(outVNode.props), 'Show more').props.onClick();
  assert.equal(text(one(out.render(outVNode.props), v => v.type === 'pre')), output);
  button(call.render(cVNode.props), 'Output').props.onClick();
  assert.equal(all(call.render(cVNode.props), v => v.type?.name === 'ToolOutput').length, 0);
  one(card, v => v.props.class === 'cmd-file-chip').props.onClick();
  assert.deepEqual(clicked, [file.path]);
  for (const blocks of [undefined, []]) {
    const fallback = anchor.render({ ...props, message: { ...props.message, blocks } });
    assert.equal(fallback.type, ReplyReader);
    assert.equal(fallback.props.text, 'legacy');
  }
});

test('WorktreeBadge clean-delete, dirty and baseline confirmation, local-only refusal and partial forced removal', async t => {
  let denied = true, dirty = true;
  const paths = Array.from({ length: 55 }, (_, i) => 'file-' + i);
  const requests = mockApi(t, ({ path }) => {
    const force = new URL(path, location.origin).searchParams.get('force');
    if (force === '0') return dirty ? Response.json({ error: 'dirty_worktree', dirty_paths: paths }, { status: 409 })
      : Response.json({ error: 'worktree_baseline_unavailable' }, { status: 409 });
    return denied ? Response.json({ error: 'worktree_force_local_only' }, { status: 403 }) : { removed: true, branch_deleted: false };
  });
  let operation;
  const removed = [];
  const pane = fiber(WorktreeBadge);
  const props = { target, workspaceId: 'isolated id', row: { branch: 'hyperade/task', task_id: 'task', dirty: true, ahead: 1, behind: 2 },
    run: callback => { operation = callback(); }, onRemoved: branchKept => removed.push(branchKept) };
  const render = () => pane.render(props);
  assert.match(text(render()), /hyperade\/taskDirtyAhead 1 · Behind 2/);
  button(render(), 'Delete worktree').props.onClick();
  assert.equal(requests.length, 0);
  button(one(render(), v => v.type === Modal), 'Delete worktree').props.onClick();
  await operation;
  assert.equal(requests[0].path, base + '/worktrees/task?workspace_id=isolated+id&force=0&delete_branch=0');
  assert.equal(all(render(), v => v.type === 'li').length, 50);
  assert.match(text(render()), /permanently discards uncommitted edits/);
  button(render(), 'Force Delete').props.onClick();
  await operation;
  assert.match(text(one(render(), v => v.type === Notice)), /only allowed on the local host/);
  assert.equal(new URL(requests[1].path, location.origin).searchParams.get('delete_branch'), '0');
  assert.deepEqual(removed, []);
  button(render(), 'Cancel').props.onClick();
  dirty = false;
  button(render(), 'Delete worktree').props.onClick();
  button(one(render(), v => v.type === Modal), 'Delete worktree').props.onClick();
  await operation;
  assert.match(text(render()), /could not verify/);
  assert.equal(all(render(), v => v.type === 'li').length, 0);
  denied = false;
  change(one(render(), v => v.type === 'input'), { checked: true });
  button(render(), 'Force Delete').props.onClick();
  await operation;
  assert.equal(requests.at(-1).path, base + '/worktrees/task?workspace_id=isolated+id&force=1&delete_branch=1');
  assert.deepEqual(removed, ['hyperade/task']);
});

async function commanderFixture(t, reply) {
  const requests = mockApi(t, reply);
  const values = new Map();
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: k => values.get(k) ?? null, setItem: (k, v) => values.set(k, String(v)),
  } });
  t.after(() => saved ? Object.defineProperty(globalThis, 'localStorage', saved) : delete globalThis.localStorage);
  const agent = { id: 'codex', online: true, capabilities: { workspaces: true, models: true } };
  const node = { id: 'local', name: 'Local', adapters: [agent] };
  const props = { target, selection: { ...target, workspace: 'repo', thread: '' }, epoch: 1,
    offline: false, agent, node, roster: [node], computeOnly: [], onAddNode() {}, onManage() {} };
  const state = { tab: 'commander', epoch: 1, demo: false, recovery: 0,
    threads: new Map(), extensions: [], pendingApprovals: 0, selection: props.selection };
  const live = { messages: [], approvals: [], artifacts: [], revision: 0 };
  const preview = () => {};
  const names = ['Art', 'Notice', 'GitDiffModal', 'Artifacts', 'Sparkles', 'Square', 'X', 'ArrowLeft', 'ArrowUp',
    'ChevronDown', 'ChevronRight', 'Clock', 'FolderKanban', 'Paperclip', 'Plus', 'RefreshCw', 'Search',
    'ExtensionHost', 'SegmentedSwitch', 'RefreshButton', 'ApprovalCard'];
  globalThis.__b112Agent = {
    ...Object.fromEntries(names.map(name => [name, { [name]() {} }[name]])),
    beginWrite: () => () => {}, eventVersion: () => 1, getListRevision: () => 0, getState: () => state,
    getThreadState: () => live, nodeIsOnline: () => true, observeThreadList() {}, observedRunning: () => live.running,
    refreshThread: async () => {}, saveReceipt: (_, receipt) => receipt.thread_id, subscribeHandoffs: () => () => {},
    takeHandoffs: () => [], selectCommander: selection => { props.selection = state.selection = selection; },
    threadKey: (_, id) => id, useStore: select => select(state), useArtifactPreview: () => ({ open: preview }),
    isEphemeralNode: () => false,
  };
  t.after(() => { delete globalThis.__b112Agent; });
  const select = source => {
    const names = new Set(['AgentPane', 'newId', 'loadOps', 'sameSelection', 'modelKey', 'modelFallback',
      'readChoice', 'shortAdapter', 'attachmentSize', 'relativeTime', 'isolationKey', 'isolationFallback', 'readIsolation']);
    const file = ts.createSourceFile('CommanderView.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    return [
      "import { t as tx } from '../i18n/commander';",
      "import { useCallback, useEffect, useMemo, useRef, useState } from 'preact/hooks';",
      "import { Suspense } from 'preact/compat';",
      "import { errorText, MAX_MEDIA_SIZE, turnConflict } from '../api';",
      "import { answerApproval, createWorkspace, MAX_MEDIA_COUNT, readAgent, readModels, readThreads, readWorkspaces, startTurn, uploadMedia } from '../commanderApi';",
      "import { agentDisplay, spriteFamily } from '../types';",
      "import { visibleMessages } from '../commanderMessages';",
      "import { MessageRow, projectTurn, RestoreCheckpointDialog } from '../MessageBlocks';",
      "import { WorktreeBadge } from '../WorktreeBadge';",
      'const {' + Object.keys(globalThis.__b112Agent).join(',') + '} = globalThis.__b112Agent;',
      ...file.statements.filter(n => names.has(n.name?.text ?? n.declarationList?.declarations[0]?.name.getText(file))).map(n => n.getText(file)),
      'export { AgentPane };',
    ].join('\n');
  };
  const { AgentPane } = await import(await moduleUrl('views/CommanderView.tsx', {
    ...jsx, 'preact/hooks': hooks, 'preact/compat': compat, '../api': apiUrl, '../commanderApi': commanderApiUrl,
    '../types': typesUrl, '../commanderMessages': messagesUrl, '../MessageBlocks': blocksUrl, '../WorktreeBadge': badgeUrl,
    '../commanderOpsApi': opsUrl,
  }, source => select(source) + '\nexport const fixtureName = ' + JSON.stringify(t.name) + ';'));
  const pane = fiber(AgentPane);
  const render = () => pane.render(props);
  async function update() { for (let i = 0; i < 3; i++) { render(); pane.effects(); await tick(); } return render(); }
  const enter = draft => {
    const { props: input } = one(render(), v => v.type === 'textarea');
    (input.onInput ?? input.oninput)({ currentTarget: { value: draft } });
  };
  const submit = () => {
    const tree = render();
    assert.equal(one(tree, v => v.type === 'button' && v.props.type === 'submit' && v.props['aria-label'] === 'Send').props.disabled,
      false, 'Composer should permit sending: ' + text(all(tree, v => v.props.role === 'alert')));
    one(tree, v => v.type === 'form' && all(v.props.children, c => c.type === 'textarea').length).props.onSubmit({ preventDefault() {} });
  };
  return { requests, values, props, state, live, render, update, enter, submit };
}

const models = { default_model: 'alpha', models: [
  { id: 'alpha', label: 'Alpha', efforts: ['low', 'high'], default_effort: 'low' },
  { id: 'beta', label: 'Beta', efforts: ['high'], default_effort: 'high' },
] };
const worktree = { workspace_id: 'iso', task_id: 'task', branch: 'hyperade/task', is_hyperade: true, dirty: false,
  ahead: 0, behind: 0, copied_files: ['example.txt'], skipped_files: ['not-copied.txt'] };
function commanderResponse({ path }) {
  if (path.endsWith('/workspaces')) return [{ id: 'repo', name: 'Repo' }];
  if (path.endsWith('/health')) return { online: true };
  if (path.endsWith('/models')) return models;
  if (path.endsWith('/threads')) return { threads: [] };
  if (path.includes('/worktrees?')) return { worktrees: [{ workspace_id: 'repo', branch: 'main' }, worktree] };
  return {};
}

test('default isolation creates first, aborts failed creation, and reuses a receipt after failed send', async t => {
  let createFailures = 1, sendFailures = 1;
  let created;
  const f = await commanderFixture(t, request => {
    if (request.path.endsWith('/worktrees')) return createFailures-- > 0
      ? Response.json({ error: 'invalid_request' }, { status: 400 })
      : (created = { ...worktree, task_id: request.body.task_id, branch: 'hyperade/' + request.body.task_id });
    if (request.path.endsWith('/turns')) return sendFailures-- > 0
      ? Response.json({ error: 'temporarily_unavailable' }, { status: 503 }) : { thread_id: 'new-thread' };
    if (request.path.includes('/worktrees?') && created) return { worktrees: [created] };
    return commanderResponse(request);
  });
  const root = await f.update();
  assert.equal(one(root, v => v.props.role === 'switch').props.checked, true);
  f.enter('Hello');
  f.submit(); await tick();
  assert.match(text(f.render()), /message was not sent/);
  assert.equal(f.requests.some(r => r.path.endsWith('/turns')), false);
  assert.equal(one(f.render(), v => v.type === 'textarea').props.value, 'Hello');
  f.submit(); await tick();
  assert.match(text(f.render()), /1 copied · 1 skipped/);
  f.submit(); await tick();
  const writes = f.requests.filter(r => r.method === 'POST');
  assert.deepEqual(writes.map(r => r.path), [base + '/worktrees', base + '/worktrees', base + '/turns', base + '/turns']);
  assert.match(writes[0].body.task_id, /^[a-f0-9]{32}$/);
  assert.deepEqual(writes[1].body, { workspace_id: 'repo', task_id: writes[0].body.task_id });
  assert.equal(writes[2].body.workspace_id, 'iso');
  assert.equal(writes[2].body.request_id, writes[3].body.request_id);
  assert.equal(f.props.selection.thread, 'new-thread');
  assert.equal(f.props.selection.workspace, 'iso');
  const updated = await f.update();
  const badge = one(updated, v => v.type === WorktreeBadge);
  assert.equal(badge.props.row.branch, created.branch);
  assert.equal(one(updated, v => v.props.class === 'cmd-row').props['aria-current'], 'true');
  badge.props.onRemoved(created.branch);
  assert.match(text(await f.update()), /worktree was removed, but branch .* remains/);
});

test('isolated toggle persists OFF; unavailable Git and demo never create a worktree', async t => {
  const f = await commanderFixture(t, request => request.path.endsWith('/turns') ? { thread_id: 'sent' } :
    request.path.includes('worktrees?workspace_id=plain') ? Response.json({ error: 'git_ops_unavailable' }, { status: 503 }) :
      commanderResponse(request));
  change(one(await f.update(), v => v.props.role === 'switch'), { checked: false });
  assert.equal(f.values.get('hyperade:isolated-worktree'), 'false');
  f.enter('Not isolated'); f.submit(); await tick();
  assert.ok(f.requests.some(r => r.path.endsWith('/turns')), text(all(f.render(), v => v.props.role === 'alert')));
  assert.equal(f.requests.find(r => r.path.endsWith('/turns')).body.workspace_id, 'repo');
  for (const [workspace, demo] of [['plain', false], ['repo', true]]) {
    f.state.demo = demo;
    f.props.selection = f.state.selection = { ...target, workspace, thread: '' };
    assert.equal(all(await f.update(), v => v.props.role === 'switch').length, 0);
  }
  assert.equal(f.requests.some(r => r.method === 'POST' && r.path.endsWith('/worktrees')), false);
});

test('existing threads switch model and effort for next turn only; checkpoint diff/restore uses scoped APIs', async t => {
  const patch = { files: [{ path: 'a.ts' }] };
  const f = await commanderFixture(t, request => {
    if (request.path.endsWith('/checkpoints')) return { items: [{ seq: 5, turn_id: 'turn-a', kind: 'post_turn', files_changed: 1 }] };
    if (request.path.endsWith('/checkpoints/5/diff')) return patch;
    if (request.path.endsWith('/checkpoints/5/restore')) return { restored_seq: 5, pre_restore_seq: 6 };
    if (request.path.endsWith('/turns')) return { thread_id: 'thread/a' };
    return commanderResponse(request);
  });
  f.props.selection = f.state.selection = { ...target, workspace: 'repo', thread: 'thread/a' };
  f.live.detail = { workspace_id: 'repo', messages: [{ role: 'assistant', id: 'turn-a', text: 'done' }], turn_seq: 2 };
  const picker = (tree, label) => one(one(tree, v => v.type === 'label' && text(v.props.children[0]) === label), v => v.type === 'select');
  let root = await f.update();
  for (const label of ['Model', 'Thinking effort']) {
    assert.equal(text(one(picker(root, label), v => v.type === 'option' && v.props.value === '')), 'Current / Unchanged');
  }
  change(picker(root, 'Model'), { value: 'beta' });
  change(picker(f.render(), 'Thinking effort'), { value: 'high' });
  assert.deepEqual(JSON.parse(f.values.get('hyperade:model:local:codex')), { model: 'beta', effort: 'high' });
  assert.match(text(f.render()), /Applies to next turn/);
  f.enter('Next'); f.submit(); await tick();
  assert.ok(f.requests.some(r => r.path.endsWith('/turns')), text(all(f.render(), v => v.props.role === 'alert')));
  const next = f.requests.find(r => r.path.endsWith('/turns')).body;
  assert.equal(next.thread_id, 'thread/a');
  assert.equal(next.model, 'beta');
  assert.equal(next.effort, 'high');
  assert.equal(next.expected_turn_seq, 2);
  const row = one(f.render(), v => v.type === MessageRow);
  assert.equal(row.props.checkpoint.seq, 5);
  const pill = TurnDiffPill({ seq: 5, checkpoint: row.props.checkpoint, onDiff: row.props.diff, onRestore: row.props.restore });
  assert.match(text(pill), /Modified files: 1/);
  button(pill, 'View diff').props.onClick();
  const diff = one(f.render(), v => v.type?.name === 'GitDiffModal');
  assert.deepEqual(await diff.props.loadCheckpoint(new AbortController().signal), patch);
  assert.equal(f.requests.at(-1).path, base + '/threads/thread%2Fa/checkpoints/5/diff');
  diff.props.close();
  button(pill, 'Restore').props.onClick();
  const restore = one(f.render(), v => v.type === RestoreCheckpointDialog);
  const modal = RestoreCheckpointDialog(restore.props);
  assert.match(text(modal), /pre_restore safety checkpoint/);
  assert.equal(f.requests.some(r => r.path.endsWith('/restore')), false);
  f.live.running = true;
  root = f.render();
  assert.equal(picker(root, 'Model').props.disabled, true);
  assert.equal(picker(root, 'Thinking effort').props.disabled, true);
  const disabled = one(root, v => v.type === RestoreCheckpointDialog);
  assert.equal(button(RestoreCheckpointDialog(disabled.props), 'Restore').props.disabled, true);
  // A stale pre-running handler must still read the latest running state.
  restore.props.confirm(); await tick();
  assert.equal(f.requests.some(r => r.path.endsWith('/restore')), false);
  f.live.running = false;
  one(f.render(), v => v.type === RestoreCheckpointDialog).props.confirm(); await tick();
  const after = await f.update();
  assert.equal(f.requests.find(r => r.path.endsWith('/restore')).path, base + '/threads/thread%2Fa/checkpoints/5/restore');
  assert.ok(f.requests.filter(r => r.path.endsWith('/checkpoints')).length > 1);
  assert.match(text(after), /Safety checkpoint #6/);
  f.state.demo = true;
  assert.equal(button(f.render(), 'Undo restore').props.disabled, true);
  f.props.agent.capabilities.models = false;
  assert.equal(all(f.render(), v => v.type === 'label' && text(v.props.children[0]) === 'Model').length, 0);
});

test('diff review appends to the draft; direct send and Git writes stay bound to the selected live workspace', async t => {
  const f = await commanderFixture(t, request => request.path.endsWith('/turns')
    ? { thread_id: 'review-thread' } : commanderResponse(request));
  const oldFrame = Object.getOwnPropertyDescriptor(globalThis, 'requestAnimationFrame');
  Object.defineProperty(globalThis, 'requestAnimationFrame', { configurable: true, value: () => 1 });
  t.after(() => oldFrame ? Object.defineProperty(globalThis, 'requestAnimationFrame', oldFrame) : delete globalThis.requestAnimationFrame);
  f.props.selection = f.state.selection = { ...target, workspace: 'repo', thread: 'review-thread' };
  f.live.detail = { workspace_id: 'repo', messages: [], turn_seq: 7 };
  const pane = () => one(f.render(), v => v.type?.name === 'GitDiffModal').props;
  const root = await f.update();
  one(root, v => v.props['aria-pressed'] === false && v.type === 'button' && /Git/.test(text(v))).props.onClick();
  f.enter('Existing draft');
  const markdown = '### Diff Review\n- `a.ts#L1`: check';
  assert.equal(pane().insert(markdown, false), true);
  const input = () => one(f.render(), v => v.type === 'textarea').props.value;
  assert.equal(input(), 'Existing draft\n\n' + markdown);
  const stale = pane();
  let writes = 0;
  f.live.running = true;
  assert.equal(await stale.send(markdown), false);
  assert.equal(await stale.runWrite(async () => { writes++; }), false);
  f.live.running = false; f.state.demo = true;
  assert.equal(await stale.send(markdown), false);
  assert.equal(await stale.runWrite(async () => { writes++; }), false);
  f.state.demo = false;
  assert.equal(await pane().send(markdown), true);
  const sent = f.requests.filter(r => r.path.endsWith('/turns'));
  assert.equal(sent.length, 1);
  assert.deepEqual({ ...sent[0].body, request_id: undefined },
    { workspace_id: 'repo', thread_id: 'review-thread', expected_turn_seq: 7, prompt: markdown, request_id: undefined });
  assert.equal(input(), 'Existing draft\n\n' + markdown);
  f.live.detail = { ...f.live.detail, workspace_id: 'other' };
  f.render();
  assert.equal(await stale.runWrite(async () => { writes++; }), false);
  assert.equal(writes, 0);
});

test('500-turn VNode smoke keeps canonical rows stable and collapsed bodies unmounted', t => {
  const started = performance.now();
  const history = Array.from({ length: 500 }, (_, i) => ({ role: 'assistant', text: 'Reply ' + i, blocks: [
    { kind: 'thinking', text: 'private thought' }, { kind: 'tool_call', call_id: 'call-' + i, name: 'Test', status: 'ok', output: 'output'.repeat(500) },
  ] }));
  const stream = [{ id: 'stream', text: 'new reply' }];
  const visible = visibleMessages(history, 'new prompt', stream);
  const projected = projectTurn(visible, { blocks: [{ kind: 'text', text: 'new reply' }] }, true);
  const media = { node: 'local', preview() {}, streaming: false };
  const anchor = fiber(MessageBlocks);
  for (const [i, row] of history.entries()) {
    assert.equal(projected[i], row);
    const vnode = anchor.render({ ...media, message: row });
    for (const block of all(vnode, v => ['Thinking', 'Tool'].includes(v.type?.name))) {
      assert.equal(all(fiber(block.type).render(block.props), v => v.type === 'pre' || v.type?.name === 'ToolOutput').length, 0);
    }
  }
  const elapsed = performance.now() - started;
  t.diagnostic('500-turn VNode smoke: ' + elapsed.toFixed(1) + ' ms');
  assert.ok(elapsed < 1500, '500 turns must complete within the smoke-test budget');
});

test('partial and mismatched text blocks never hide or double the canonical reply', () => {
  const view = fiber(MessageBlocks);
  const tool = { kind: 'tool_call', call_id: 'one', name: 'Fixture', status: 'ok' };
  const media = { node: 'local', preview() {}, streaming: true };
  for (const [reply, contents] of [
    ['alpha and omega', ['alpha', 'omega']],
    ['beta followed by delta', ['alpha beta']],
    ['same same again', ['same', 'same']],
    ['Done with a long reply', ['Done with']],
    ['full stream', ['full stream plus a not-yet-confirmed extension']],
  ]) {
    const vnode = view.render({ ...media, message: { role: 'assistant', text: reply,
      blocks: contents.flatMap(value => [{ kind: 'text', text: value }, tool]) } });
    assert.equal(all(vnode, v => v.type === ReplyReader).map(v => v.props.text).join(''), reply);
  }
  const vnode = view.render({ ...media, message: { role: 'assistant', text: '', blocks: [{ kind: 'text', text: 'blocks only' }] } });
  assert.equal(one(vnode, v => v.type === ReplyReader).props.text, 'blocks only');
});

test('completed multi-message snapshots keep their own blocks without leaking previous-turn structure', () => {
  const first = { role: 'assistant', text: 'first', blocks: [{ kind: 'thinking', text: 'one thought' }] };
  const last = { role: 'assistant', text: 'second' };
  const user = { role: 'user', text: 'go' };
  const live = { blocks: [...first.blocks, { kind: 'text', text: 'firstsecond' }], meta: { checkpoint_seq: 4 } };
  const rows = projectTurn([user, first, last], live, false);
  assert.equal(rows[1], first);
  assert.equal(rows[2].text, 'second');
  assert.equal(rows[2].blocks, undefined);
  assert.equal(rows[2].meta.checkpoint_seq, 4);
  assert.equal(projectTurn([first, user, last], live, false).at(-1).blocks, live.blocks);
});

test('file chips accept only workspace-relative diff paths, including matched Windows and POSIX roots', () => {
  const view = fiber(MessageBlocks);
  for (const [workspaceRoot, path, expected] of [
    ['C:\\Repo\\', 'c:/rePO/src\\a.ts', 'src/a.ts'],
    ['\\\\server\\share\\Repo', '//SERVER/share/repo/a.ts', 'a.ts'],
    ['/repo', '/repo/src/a.ts', 'src/a.ts'],
    ['/', '/a.ts', 'a.ts'],
    ['/repo', 'src\\a.ts', 'src/a.ts'],
    ['/repo', '/repo-other/a.ts', undefined],
    ['/Repo', '/repo/a.ts', undefined],
    ['C:\\Repo', 'C:\\Repo\\..\\leak.ts', undefined],
    ['C:\\Repo', 'C:drive-relative.ts', undefined],
    ['/repo', '../leak.ts', undefined],
    ['/repo', 'sub/../leak.ts', undefined],
    [undefined, '/unknown/a.ts', undefined],
  ]) {
    const calls = [];
    const root = view.render({ message: { role: 'assistant', text: '', blocks: [{ kind: 'file_change', status: 'M', path }] },
      workspaceRoot, onDiff: name => calls.push(name), node: 'local' });
    const chip = one(root, v => v.props.class === 'cmd-file-chip');
    assert.equal(chip.props.disabled, !expected, path);
    chip.props.onClick?.();
    assert.deepEqual(calls, expected ? [expected] : [], path);
  }
});

test('worktree probe distinguishes explicit unsupported from temporary failures', async t => {
  const { readWorktrees } = await import(opsUrl);
  let status, error, message;
  mockApi(t, () => {
    if (!status) throw new TypeError('connection lost');
    return status === 200 ? { worktrees: [{ branch: 'main' }] } : Response.json({ error, message }, { status });
  });
  for ([status, error, message] of [
    [404, 'not_found'], [501, 'unsupported'], [503, 'git_ops_unavailable'], [503, 'git_unavailable'],
    [400, 'invalid_request', 'Expected a Git workspace root'], [400, 'invalid_request', 'Expected an existing Git workspace'],
  ]) assert.equal(await readWorktrees(target, 'repo'), null);
  for ([status, error, message] of [[500, 'server_error'], [503, 'temporarily_unavailable'], [504, 'git_timeout'], [undefined]]) {
    await assert.rejects(readWorktrees(target, 'repo'));
  }
  status = 200;
  assert.deepEqual(await readWorktrees(target, 'repo'), [{ branch: 'main' }]);
});

test('transient isolation probes block submit until retry succeeds or isolation is explicitly turned off', async t => {
  let healthy = false;
  const f = await commanderFixture(t, request => {
    if (request.path.includes('/worktrees?') && !healthy) return Response.json({ error: 'node_unreachable' }, { status: 503 });
    if (request.path.endsWith('/turns')) return { thread_id: 'plain-thread' };
    return commanderResponse(request);
  });
  await f.update();
  f.enter('do not leak into the main workspace');
  const blocked = f.render();
  assert.equal(one(blocked, v => v.props.role === 'switch').props.checked, true);
  assert.match(text(blocked), /Could not verify isolation/);
  assert.equal(one(blocked, v => v.props['aria-label'] === 'Send').props.disabled, true);
  one(blocked, v => v.type === 'form' && all(v.props.children, c => c.type === 'textarea').length).props.onSubmit({ preventDefault() {} });
  await tick();
  assert.equal(f.requests.some(r => r.method === 'POST'), false);
  healthy = true;
  button(f.render(), 'Retry check').props.onClick();
  assert.equal(one(f.render(), v => v.props['aria-label'] === 'Send').props.disabled, true);
  await f.update();
  assert.equal(one(f.render(), v => v.props['aria-label'] === 'Send').props.disabled, false);
  healthy = false;
  f.state.recovery++;
  await f.update();
  assert.match(text(f.render()), /Could not verify isolation/);
  change(one(f.render(), v => v.props.role === 'switch'), { checked: false });
  f.submit();
  await tick();
  assert.deepEqual(f.requests.filter(r => r.method === 'POST').map(r => [r.path, r.body.workspace_id]), [[base + '/turns', 'repo']]);
});

test('lost create response is recovered by reading the stable task id, without another POST', async t => {
  let created;
  const f = await commanderFixture(t, request => {
    if (request.path.includes('/worktrees?')) return { worktrees: created ? [created] : [{ branch: 'main' }] };
    if (request.path.endsWith('/worktrees')) {
      assert.equal(created, undefined);
      created = { ...worktree, task_id: request.body.task_id, branch: 'hyperade/' + request.body.task_id };
      throw new TypeError('receipt lost');
    }
    if (request.path.endsWith('/turns')) return { thread_id: 'recovered' };
    return commanderResponse(request);
  });
  await f.update();
  f.enter('send into the recovered worktree');
  f.submit();
  await tick();
  assert.match(text(f.render()), /message was not sent/);
  f.submit();
  await tick();
  const relevant = f.requests.filter(r => r.path.includes('/worktrees') || r.path.endsWith('/turns'));
  assert.deepEqual(relevant.map(r => [r.method, r.path]), [
    ['GET', base + '/worktrees?workspace_id=repo'], ['POST', base + '/worktrees'],
    ['GET', base + '/worktrees?workspace_id=repo'], ['POST', base + '/turns'],
  ]);
  assert.equal(relevant.at(-1).body.workspace_id, 'iso');
  assert.equal(f.props.selection.thread, 'recovered');
  assert.equal(f.props.selection.workspace, 'iso');
});

test('the implicit workspace cannot receive a send before its isolation capability is known', async t => {
  let resolveWorkspaces;
  const workspaces = new Promise(resolve => { resolveWorkspaces = resolve; });
  const f = await commanderFixture(t, request => request.path.endsWith('/workspaces') ? workspaces : commanderResponse(request));
  f.props.selection = f.state.selection = { ...target, workspace: '', thread: '' };
  await f.update();
  f.enter('stay isolated');
  assert.equal(one(f.render(), v => v.props['aria-label'] === 'Send').props.disabled, true);
  resolveWorkspaces([{ id: 'repo', name: 'Repo' }]);
  await tick();
  await f.update();
  assert.equal(one(f.render(), v => v.props['aria-label'] === 'Send').props.disabled, false);
});

for (const status of [404, 501, 503]) test('unsupported checkpoint API ' + status + ' suppresses actions without retry loops', async t => {
  const f = await commanderFixture(t, request => request.path.endsWith('/checkpoints')
    ? Response.json({ error: 'not_available' }, { status })
    : commanderResponse(request));
  f.props.selection = f.state.selection = { ...target, workspace: 'repo', thread: 'legacy' };
  f.live.detail = { workspace_id: 'repo', messages: [{ role: 'assistant', text: 'reply', meta: { checkpoint_seq: 3 } }] };
  for (const running of [false, true, false]) {
    f.live.running = running;
    f.state.recovery++;
    const row = one(await f.update(), v => v.type === MessageRow);
    assert.equal(row.props.checkpointAvailable, false);
    assert.equal(row.props.restore, undefined);
    const inner = row.type(row.props);
    assert.equal(all(inner.type(inner.props), v => v.type === TurnDiffPill).length, 0);
  }
  assert.equal(f.requests.filter(r => r.path.endsWith('/checkpoints')).length, 1);
});

test('Commander dictionaries match keys and placeholders; feature styles avoid left accents', async () => {
  const { default: en } = await import(scopeUrls.commander.english);
  const { zhCN } = await import(scopeUrls.commander.chinese);
  assert.deepEqual(Object.keys(en).sort(), Object.keys(zhCN).sort());
  const placeholders = value => [...value.matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort();
  for (const [key, value] of Object.entries(en)) assert.deepEqual(placeholders(zhCN[key]), placeholders(value), key);
  const css = await readFile(new URL('../src/commanderWave.css', import.meta.url), 'utf8');
  assert.match(css, /content-visibility:\s*auto/);
  assert.match(css, /contain-intrinsic-size:\s*auto 120px/);
  assert.match(css, /border:\s*1px solid var\(--border\)/);
  assert.doesNotMatch(css, /border-(?:left|inline-start)\s*:|box-shadow|::(?:before|after)/i);
});
