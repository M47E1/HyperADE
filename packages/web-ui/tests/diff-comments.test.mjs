import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, moduleUrl, scopeUrls, typesUrl } from './load.mjs';

const data = source => 'data:text/javascript;base64,' + Buffer.from(source).toString('base64');
const parserUrl = await moduleUrl('diffParser.ts');
const { parseDiff, splitDiff, LINE_PAGE, reviewMarkdown } = await import(parserUrl);
const ops = await moduleUrl('commanderOpsApi.ts', { './api': apiUrl });
const reads = await moduleUrl('commanderApi.ts', { './api': apiUrl });
const ui = data('export function Modal() {} export function Notice() {}');
const { Modal } = await import(ui);
const target = { node: 'node/a', adapter: 'codex' };
const base = '/api/nodes/node%2Fa/agents/codex/git/';
const patch = [
  'diff --git a/a.ts b/a.ts', '--- a/a.ts', '+++ b/a.ts', '@@ -3,4 +8,3 @@',
  ' same', '-before', '---literal', '+after', ' tail', '@@ -20,0 +26 @@', '+last', '',
].join('\n');
const second = '@@ -1 +1 @@\n-old text\n+new text\n';

let frame;
function slot(make, deps) {
  const index = frame.index++;
  const old = frame.values[index];
  if (old && deps?.length === old.deps?.length && deps.every((v, i) => Object.is(v, old.deps[i]))) return old;
  return frame.values[index] = Object.assign(make(old), { deps });
}
globalThis.__diffHooks = {
  useState(initial) {
    const saved = slot(() => ({ value: typeof initial === 'function' ? initial() : initial }), []);
    return [saved.value, value => { saved.value = typeof value === 'function' ? value(saved.value) : value; }];
  },
  useRef: value => slot(() => ({ value: { current: value } }), []).value,
  useMemo: (fn, deps) => slot(() => ({ value: fn() }), deps).value,
  useCallback: (fn, deps) => slot(() => ({ value: fn }), deps).value,
  useEffect: (fn, deps) => slot(old => {
    const entry = {};
    frame.effects.push(() => { old?.cleanup?.(); entry.cleanup = fn(); });
    return entry;
  }, deps),
  useId: () => slot(() => ({ value: 'id-' + frame.index }), []).value,
};
const hooks = data('export const { useState, useRef, useMemo, useCallback, useEffect, useId } = globalThis.__diffHooks; export const useLayoutEffect = useEffect;');
const jsx = { preact: import.meta.resolve('preact'), 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/hooks': hooks };
const { default: DiffPane } = await import(await moduleUrl('views/DiffPane.tsx', {
  ...jsx, '../api': apiUrl, '../commanderApi': reads, '../commanderOpsApi': ops, '../diffParser': parserUrl, '../ui': ui,
}));
const compat = data(`export const lazy = () => function GitDiffModal() {}; export function Suspense() {}
  export const createPortal = (children, container) => ({ type: 'test-portal', props: { children, container } });`);
const { default: GitDiffModal } = await import(await moduleUrl('views/GitDiffModal.tsx', {
  ...jsx, 'preact/compat': compat,
}, source => source.replace("import '../diff.css';", '')));

function fiber(component) {
  const owner = { values: [], effects: [], index: 0 };
  return {
    render(props) {
      frame = owner; owner.index = 0;
      try { return component(props); } finally { frame = undefined; }
    },
    flush() { for (const callback of owner.effects.splice(0)) callback(); },
    cleanup() { for (const value of owner.values) value.cleanup?.(); },
  };
}
const nodes = (v, pred) => Array.isArray(v) ? v.flatMap(c => nodes(c, pred))
  : v?.props ? [...(pred(v) ? [v] : []), ...nodes(v.props.children, pred)] : [];
const text = v => Array.isArray(v) ? v.map(text).join('')
  : typeof v === 'number' || typeof v === 'string' ? String(v) : v?.props ? text(v.props.children) : '';
function one(v, pred) {
  const matches = nodes(v, pred);
  assert.equal(matches.length, 1, 'expected one matching VNode');
  return matches[0];
}
const named = (v, label) => one(v, n => n.type === 'button' && text(n) === label);
const press = (v, label) => named(v, label).props.onClick();
const input = (v, value) => (v.props.onInput ?? v.props.oninput)({ currentTarget: { value } });
const submit = (v, values = {}) => v.props.onSubmit({ currentTarget: { values }, preventDefault() {} });
const settle = async () => { await setImmediate(); await setImmediate(); };
const globals = (t, values) => {
  for (const [key, value] of Object.entries(values)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { value, configurable: true, writable: true });
    t.after(() => previous ? Object.defineProperty(globalThis, key, previous) : delete globalThis[key]);
  }
};

async function fixture(t, handler = () => {}, opts = {}) {
  const requests = [];
  const inserted = [], sent = [];
  const status = path => ({ path, index_status: 'M', worktree_status: 'M', redacted: false });
  const files = opts.files ?? [patch, second].map((diff, i) => ({
    path: ['src/a.ts', 'src/b.ts'][i], diff, additions: 2, deletions: 1,
  }));
  const summary = { branch: 'hyperade/task', head: 'abcdef00', git_available: true, is_git_repo: true, files: files.map(f => status(f.path)) };
  globals(t, { location: { origin: 'http://localhost', hash: '#commander' },
    FormData: class { constructor(form) { this.values = form.values; } get(key) { return this.values[key]; } has(key) { return key in this.values; } },
  });
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    const request = { path, method: init.method ?? 'GET', body: init.body ? JSON.parse(init.body) : undefined };
    requests.push(request);
    let response = handler(request);
    if (response === undefined) {
      if (path.startsWith(base + 'summary?')) response = summary;
      else if (path.startsWith(base + 'diff?')) response = { files };
      else if (path.startsWith(base + 'pr/status?')) response = { available: true, authenticated: true };
      else throw new Error('Missing mock: ' + path);
    }
    return response instanceof Response ? response : Response.json(response);
  });
  let owner = fiber(DiffPane);
  const fileOwners = new Map();
  const props = { target, workspaceId: 'work space', thread: 'thread/a', managedBranch: summary.branch, drawer: false, session: {},
    runWrite: async operation => { await operation(); return true; },
    insert: (md, drawer) => { inserted.push([md, drawer]); return true; },
    send: async md => { sent.push(md); return true; }, ...opts.props };
  const render = () => owner.render(props);
  const fileView = i => {
    const vnode = nodes(render(), n => n.type?.name === 'DiffFile')[i];
    assert.ok(vnode);
    const id = JSON.stringify([vnode.props.file.path, Boolean(vnode.props.file.untracked)]);
    if (!fileOwners.has(id)) fileOwners.set(id, fiber(vnode.type));
    const component = fileOwners.get(id);
    const result = component.render(vnode.props);
    component.flush();
    return result;
  };
  async function update() { for (let i = 0; i < 3; i++) { render(); owner.flush(); await settle(); } return render(); }
  await update();
  t.after(() => owner.cleanup());
  const reopen = async () => {
    owner.cleanup();
    owner = fiber(DiffPane);
    fileOwners.clear();
    return update();
  };
  return { render, fileView, update, reopen, requests, props, inserted, sent, posts: () => requests.filter(r => r.method === 'POST') };
}

test('unified hunk numbers and split pairing preserve context and unequal replacement blocks', () => {
  const parsed = parseDiff(patch);
  assert.equal(parsed.hunks.length, 2);
  assert.deepEqual(parsed.hunks.map(hunk => hunk.lines.map(l => [l.type, l.oldLine, l.newLine, l.text])), [
    [['context', 3, 8, 'same'], ['del', 4, undefined, 'before'], ['del', 5, undefined, '--literal'],
      ['add', undefined, 9, 'after'], ['context', 6, 10, 'tail']],
    [['add', undefined, 26, 'last']],
  ]);
  assert.deepEqual(splitDiff(parsed.lines).filter(r => !r.meta).map(r => [r.old?.oldLine, r.new?.newLine]),
    [[3, 8], [4, 9], [5, undefined], [6, 10], [undefined, 26]]);
  assert.deepEqual(splitDiff(parseDiff('@@ -1 +1 @@\n-old\n\\ No newline at end of file\n+new\n').lines)
    .map(r => r.meta?.text ?? [r.old?.text, r.new?.text]), ['@@ -1 +1 @@', ['old', 'new'], '\\ No newline at end of file']);
});

test('large or long-line files ignore Split and paginate in exact 400-line steps', async t => {
  assert.equal(LINE_PAGE, 400);
  const repeated = count => `@@ -0,0 +1,${count} @@\n` + '+line\n'.repeat(count);
  assert.equal(parseDiff(repeated(1999)).guarded, false);
  assert.equal(parseDiff('@' + 'x'.repeat(4095)).guarded, false);
  const f = await fixture(t, undefined, { files: [
    { path: 'many', diff: repeated(2000) },
    { path: 'long', diff: '@@ -0,0 +1,500 @@\n+' + 'x'.repeat(4096) + '\n' + '+short\n'.repeat(499) },
  ] });
  press(f.render(), 'Split');
  for (const i of [0, 1]) {
    let tree = f.fileView(i);
    assert.match(text(tree), /Large diff · unified only/);
    assert.equal(nodes(tree, n => n.props.class === 'diff-split-row').length, 0);
    assert.equal(nodes(tree, n => n.props.class === 'diff-unified-row' || n.props.class === 'diff-meta').length, 400);
    press(tree, i === 0 ? 'Load 400 more lines' : 'Load 101 more lines');
    tree = f.fileView(i);
    assert.equal(nodes(tree, n => n.props.class === 'diff-unified-row' || n.props.class === 'diff-meta').length, i === 0 ? 800 : 501);
  }
});

test('three line comments in two files, edit/delete, exact Markdown and clearing only delivered comments', async t => {
  const f = await fixture(t);
  const edit = (file, line, value) => {
    const view = f.fileView(file);
    one(view, v => v.type === 'button' && v.props['aria-label'] === line).props.onClick();
    const editor = one(f.fileView(file), n => n.type === 'form');
    input(one(editor, v => v.type === 'textarea'), value);
    submit(one(f.fileView(file), n => n.type === 'form'));
  };
  edit(0, 'Comment on old line 4', 'Keep fallback');
  edit(0, 'Comment on new line 9', 'Add a test');
  edit(1, 'Comment on new line 1', 'rename');
  edit(1, 'Comment on new line 1', 'Rename this');
  edit(0, 'Comment on new line 10', 'unused');
  press(f.render(), 'src/a.ts · Line 10');
  press(f.fileView(0), 'Delete comment');
  const expected = [
    '### Diff Review', '- `src/a.ts#L4`: Keep fallback', '  ```', '  before', '  ```',
    '- `src/a.ts#L9`: Add a test', '  ```', '  after', '  ```',
    '- `src/b.ts#L1`: Rename this', '  ```', '  new text', '  ```',
  ].join('\n');
  assert.equal(reviewMarkdown(f.props.session.comments, 'Diff Review'), expected);
  assert.doesNotMatch(reviewMarkdown([{ path: 'a', line: 1, snippet: Array(9).fill('x').join('\n'), comment: 'skip' }], 'Diff Review'), /```/);
  press(f.render(), 'Send 3 comments to Agent');
  assert.deepEqual(f.inserted, [[expected, false]]);
  assert.deepEqual(f.props.session.comments, []);
  edit(0, 'Comment on old line 4', 'Direct');
  one(f.render(), n => n.type === 'select').props.onChange({ currentTarget: { value: 'direct' } });
  f.props.running = true;
  assert.equal(named(f.render(), 'Send 1 comments to Agent').props.disabled, true);
  f.props.running = false;
  f.props.send = async () => false;
  press(f.render(), 'Send 1 comments to Agent');
  await settle();
  assert.equal(f.props.session.comments.length, 1);
  f.props.send = async md => { f.sent.push(md); return true; };
  press(f.render(), 'Send 1 comments to Agent');
  await settle();
  assert.match(f.sent[0], /src\/a.ts#L4.*Direct/);
  assert.deepEqual(f.props.session.comments, []);
});

test('stage, unstage, discard confirmation and undo receipt, draft and commit use correct scopes', async t => {
  const f = await fixture(t, r => r.method !== 'POST' ? undefined :
    r.path.endsWith('/stage') ? { staged: true } : r.path.endsWith('/discard') ? { discarded: true, pre_discard_seq: 42 }
      : r.path.endsWith('/commit') ? { commit: '1234567890', branch: 'hyperade/task', summary: 'Done' } : {},
  { props: { onUndo: seq => assert.equal(seq, 42) } });
  press(f.fileView(0), 'Stage'); await f.update();
  press(f.fileView(0), 'Unstage'); await f.update();
  press(f.fileView(0), 'Discard');
  let modal = one(f.render(), n => n.type === Modal);
  assert.match(text(modal), /src\/a.ts.*pre_discard safety snapshot/);
  assert.equal(f.posts().length, 2);
  press(modal, 'Cancel');
  assert.equal(f.posts().length, 2);
  press(f.fileView(0), 'Discard');
  modal = one(f.render(), n => n.type === Modal);
  submit(one(modal, n => n.type === 'form'));
  assert.match(text(await f.update()), /checkpoint #42/);
  press(f.render(), 'Undo restore');
  press(f.render(), 'Draft Commit Message with Agent');
  assert.match(f.inserted[0][0], /staged Git diff.*Do not stage, commit, or push/);
  assert.equal(named(f.render(), 'Commit').props.disabled, true);
  input(one(f.render(), n => n.type === 'textarea'), '  Update files  ');
  submit(one(f.render(), n => n.type === 'form'));
  assert.match(text(await f.update()), /Created commit 1234567/);
  assert.deepEqual(f.posts().map(({ path, body }) => [path, body]), [
    [base + 'stage', { workspace_id: 'work space', paths: ['src/a.ts'] }],
    [base + 'unstage', { workspace_id: 'work space', paths: ['src/a.ts'] }],
    [base + 'discard', { workspace_id: 'work space', paths: ['src/a.ts'], thread_id: 'thread/a' }],
    [base + 'commit', { workspace_id: 'work space', message: 'Update files' }],
  ]);
});

test('status-only files remain actionable when the all-scope patch has no net change', async t => {
  const f = await fixture(t, r => r.path.startsWith(base + 'diff?') ? { files: [] } : undefined);
  assert.match(text(f.fileView(0)), /src\/a.ts/);
  assert.equal(named(f.fileView(0), 'Unstage').props.disabled, false);
  assert.equal(named(f.fileView(0), 'Discard').props.disabled, false);
});

const failure = (status, error, extra) => Response.json({ error, ...extra }, { status });

test('R1: Commander sends Diff-origin drafts to the source despite isolation and only isolates after explicit unlink', async t => {
  const writes = [];
  const selection = { ...target, workspace: '', thread: '' };
  const state = { tab: 'commander', epoch: 1, demo: false, recovery: 0, threads: new Map(), selection };
  const live = { messages: [], approvals: [], artifacts: [], revision: 0 };
  const agent = { id: 'codex', online: true, capabilities: { workspaces: true } };
  const node = { id: target.node, name: 'Local', adapters: [agent] };
  const props = { target, selection, epoch: 1, offline: false, node, agent, roster: [node], computeOnly: [] };
  const select = next => { props.selection = state.selection = next; };
  const store = {
    getState: () => state, getThreadState: () => live, useStore: selector => selector(state),
    observedRunning: () => false, threadKey: (_, thread) => thread, selectCommander: select,
    beginWrite: () => () => {}, eventVersion: () => 1, getListRevision: () => 0, observeThreadList() {},
    nodeIsOnline: () => true, refreshThread: async () => {}, saveReceipt: (_, receipt) => receipt.thread_id,
    controlSelectedTurn() {}, dismissApproval() {},
  };
  globals(t, {
    __reviewCommanderStore: store, location: { origin: 'http://localhost' }, requestAnimationFrame: () => 1,
    localStorage: { getItem: key => key === 'hyperade:isolated-worktree' ? 'true' : null, setItem() {} },
  });
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    if (init.method === 'POST') {
      const body = JSON.parse(init.body);
      writes.push({ path, body });
      if (path.endsWith('/worktrees')) return Response.json({ workspace_id: 'fresh', branch: 'hyperade/' + body.task_id });
      if (path.endsWith('/turns')) return Response.json({ thread_id: 'new-thread' });
    } else {
      if (path.endsWith('/workspaces')) return Response.json([{ id: 'source', name: 'Source repo' }]);
      if (path.endsWith('/health')) return Response.json({ online: true });
      if (path.endsWith('/threads')) return Response.json({ threads: [] });
      if (path.includes('/worktrees?')) return Response.json({ worktrees: [{ workspace_id: 'source', branch: 'main' }] });
    }
    return Response.json({ error: 'not_found' }, { status: 404 });
  });
  const stubs = data(`
    export const isEphemeralNode = () => false, formatTtl = () => '', transportBadge = () => '';
    export const takeHandoffs = () => [], subscribeHandoffs = () => () => {};
    export const useArtifactPreview = () => ({ open() {} }), projectTurn = value => value;
    export function Art() {} export function ExtensionHost() {} export function SegmentedSwitch() {}
    export function RefreshButton() {} export function Artifacts() {} export function MessageRow() {}
    export function RestoreCheckpointDialog() {} export function WorktreeBadge() {} export function Notice() {}
    export function Sparkles() {} export function Square() {} export function X() {}
    export function ArrowLeft() {} export function ArrowUp() {} export function ChevronDown() {} export function ChevronRight() {}
    export function Clock() {} export function FolderKanban() {} export function Paperclip() {} export function Plus() {}
    export function RefreshCw() {} export function Search() {}
  `);
  const { AgentPane } = await import(await moduleUrl('views/CommanderView.tsx', {
    ...jsx, 'preact/compat': compat, '../api': apiUrl, '../commanderApi': reads, '../commanderOpsApi': ops,
    '../types': typesUrl, '../commanderMessages': await moduleUrl('commanderMessages.ts'),
    '../state': data('export const { ' + Object.keys(store).join(',') + ' } = globalThis.__reviewCommanderStore;'),
    ...Object.fromEntries(['handoff', 'icons', 'IconsExtra', 'Art', 'extensions', 'fleetSeats', 'SegmentedSwitch',
      'RefreshButton', 'ui', 'ReplyArtifacts', 'MessageBlocks', 'WorktreeBadge'].map(name => ['../' + name, stubs])),
  }, source => source.replace(/^import '[^']+\.css';\r?$/gm, '') + '\nexport { AgentPane };'));
  const owner = fiber(AgentPane);
  const render = () => owner.render(props);
  const update = async () => { for (let i = 0; i < 3; i++) { render(); owner.flush(); await settle(); } return render(); };
  t.after(() => owner.cleanup());
  const insert = message => {
    const open = nodes(render(), v => v.type?.name === 'GitDiffModal').at(0);
    if (!open) one(render(), v => v.type === 'button' && v.props['aria-pressed'] === false && /Git/.test(text(v))).props.onClick();
    assert.equal(one(render(), v => v.type?.name === 'GitDiffModal').props.insert(message, false), true);
  };
  const send = () => {
    assert.equal(one(render(), v => v.props['aria-label'] === 'Send').props.disabled, false);
    submit(one(render(), v => v.type === 'form' && nodes(v, c => c.type === 'textarea').length));
  };
  await update();
  assert.equal(one(render(), v => v.props.role === 'switch').props.checked, true);
  insert('Draft a commit message'); insert('### Diff Review'); insert('### Git merge conflicts');
  assert.match(text(render()), /sent to Source repo, not to a new worktree/);
  send(); await update();
  assert.equal(writes.length, 1);
  assert.match(writes[0].path, /\/turns$/);
  assert.equal(writes[0].body.workspace_id, 'source');
  assert.equal(writes[0].body.prompt, 'Draft a commit message\n\n### Diff Review\n\n### Git merge conflicts');

  select({ ...target, workspace: 'source', thread: '' }); await update();
  insert('Keep only the draft text');
  press(render(), 'Remove workspace binding');
  assert.doesNotMatch(text(render()), /sent to Source repo, not to a new worktree/);
  send(); await update();
  assert.match(writes[1].path, /\/worktrees$/);
  assert.equal(writes[1].body.workspace_id, 'source');
  assert.equal(writes[2].body.workspace_id, 'fresh');
  assert.equal(writes[2].body.prompt, 'Keep only the draft text');
});

test('R1: staged and unstaged comments on the same line retain separate text, snippets, and scope labels', async t => {
  const f = await fixture(t, r => {
    if (!r.path.startsWith(base + 'diff?')) return;
    const scope = new URL(r.path, 'http://localhost').searchParams.get('scope');
    return { files: [{ path: 'src/a.ts', diff: `@@ -1 +1 @@\n-before\n+${scope} content\n` }] };
  });
  for (const [scope, message] of [['Staged', 'Inspect the index'], ['Unstaged', 'Inspect the working copy']]) {
    press(f.render(), scope); await f.update();
    one(f.fileView(0), v => v.props['aria-label'] === 'Comment on new line 1').props.onClick();
    const editor = one(f.fileView(0), n => n.type === 'form');
    assert.equal(one(editor, v => v.type === 'textarea').props.value, '');
    input(one(editor, v => v.type === 'textarea'), message);
    submit(one(f.fileView(0), n => n.type === 'form'));
  }
  assert.equal(new Set(f.props.session.comments.map(row => row.id)).size, 2);
  assert.match(text(f.render()), /src\/a.ts · Line 1 · Staged.*src\/a.ts · Line 1 · Unstaged/);
  press(f.render(), 'src/a.ts · Line 1 · Staged');
  assert.equal(nodes(f.fileView(0), n => n.type === 'form').length, 0, 'a comment from Staged must not anchor to the Unstaged line');
  press(f.render(), 'Send 2 comments to Agent');
  assert.equal(f.inserted[0][0], [
    '### Diff Review', '- `src/a.ts#L1` [Staged]: Inspect the index', '  ```', '  staged content', '  ```',
    '- `src/a.ts#L1` [Unstaged]: Inspect the working copy', '  ```', '  unstaged content', '  ```',
  ].join('\n'));
});

for (const denied of [404, 501, 503, 'network', 403]) test('R1: PR probe failure ' + denied + ' does not disable any Git write', async t => {
  let recovered = false;
  const f = await fixture(t, r => {
    if (r.path.includes('/pr/status?')) {
      if (recovered) return { available: true, authenticated: true };
      if (denied === 'network') throw new TypeError('network failed');
      return failure(denied, denied === 403 ? 'git_remote_local_only' : 'unavailable');
    }
    if (r.path.endsWith('/stage')) return { staged: true };
  });
  assert.equal(named(f.render(), 'Create PR').props.disabled, true);
  assert.equal(named(f.render(), 'Push').props.disabled, false);
  assert.equal(named(f.render(), 'Merge to base').props.disabled, false);
  assert.equal(one(f.render(), n => n.type === 'textarea').props.disabled, false);
  for (const action of ['Stage', 'Unstage', 'Discard']) assert.equal(named(f.fileView(0), action).props.disabled, false, action);
  press(f.fileView(0), 'Stage'); await f.update();
  assert.equal(f.posts().length, 1);
  assert.equal(f.props.session.unavailable, undefined);
  recovered = true;
  press(f.render(), 'Refresh');
  assert.equal(named(await f.update(), 'Create PR').props.disabled, false);
});

test('R1: refresh retries a transient local write denial without executing the write again', async t => {
  let allowed = false;
  const f = await fixture(t, r => r.path.endsWith('/stage') ? allowed ? { staged: true } : failure(503, 'unavailable') : undefined);
  press(f.fileView(0), 'Stage');
  assert.match(text(await f.update()), /temporarily unavailable/);
  assert.equal(named(f.fileView(0), 'Stage').props.disabled, true);
  allowed = true; press(f.render(), 'Refresh'); await f.update();
  assert.equal(f.posts().length, 1);
  assert.equal(named(f.fileView(0), 'Stage').props.disabled, false);
  press(f.fileView(0), 'Stage'); await f.update();
  assert.equal(f.posts().length, 2);
});

test('R1: a direct-send lease and receipt survive close/reopen without duplicate submissions or stale drafts', async t => {
  let resolve;
  const receipt = new Promise(done => { resolve = done; });
  const comment = { id: '1', path: 'a.ts', line: 2, scope: 'all', side: 'new', snippet: 'code', comment: 'hello' };
  let sends = 0;
  const f = await fixture(t, undefined, { props: { session: { comments: [comment] }, send: () => { sends++; return receipt; } } });
  one(f.render(), n => n.type === 'select').props.onChange({ currentTarget: { value: 'direct' } });
  const staleHandler = named(f.render(), 'Send 1 comments to Agent').props.onClick;
  staleHandler(); staleHandler();
  assert.equal(sends, 1);
  let tree = await f.reopen();
  assert.equal(named(tree, 'Send 1 comments to Agent').props.disabled, true);
  press(tree, 'Send 1 comments to Agent');
  assert.deepEqual(f.inserted, []);
  resolve(true);
  await settle();
  tree = f.render();
  assert.doesNotMatch(text(tree), /Send 1 comments to Agent/);
  staleHandler();
  assert.equal(sends, 1);
  assert.deepEqual(f.props.session.comments, []);
});

test('R1: staged deletion and untracked copy at one path retain independent actions and cards', async t => {
  const path = 'src/a.ts';
  const tracked = { path, diff: '@@ -1 +0,0 @@\n-deleted\n' };
  const copy = { path, untracked: true, diff: '@@ -0,0 +1 @@\n+untracked\n' };
  const f = await fixture(t, r => {
    if (r.path.startsWith(base + 'summary?')) return { branch: 'hyperade/task', git_available: true, is_git_repo: true,
      files: [{ path, index_status: 'D', worktree_status: ' ' }, { path, index_status: '?', worktree_status: '?' }] };
    if (r.path.startsWith(base + 'diff?')) {
      const scope = new URL(r.path, 'http://localhost').searchParams.get('scope');
      return { files: scope === 'unstaged' ? [copy] : [tracked, copy] };
    }
    if (r.path.endsWith('/unstage')) return {};
    if (r.path.endsWith('/stage')) return { staged: true };
  });
  assert.notEqual(named(f.fileView(0), 'Unstage').props.disabled, true);
  assert.equal(named(f.fileView(0), 'Stage').props.disabled, true);
  assert.equal(named(f.fileView(1), 'Unstage').props.disabled, true);
  assert.equal(named(f.fileView(1), 'Stage').props.disabled, false);
  press(f.render(), 'Staged'); await f.update();
  assert.equal(nodes(f.render(), v => v.type?.name === 'DiffFile').length, 1);
  assert.match(text(f.fileView(0)), /deleted/);
  assert.equal(named(f.fileView(0), 'Unstage').props.disabled, false);
  press(f.fileView(0), 'Unstage'); await f.update();
  press(f.render(), 'Unstaged'); await f.update();
  assert.match(text(f.fileView(0)), /untracked/);
  assert.equal(named(f.fileView(0), 'Discard').props.disabled, false);
  assert.equal(named(f.fileView(0), 'Unstage').props.disabled, true);
  press(f.fileView(0), 'Stage'); await f.update();
  assert.deepEqual(f.posts().map(r => [r.path, r.body.paths]), [[base + 'unstage', [path]], [base + 'stage', [path]]]);
});

test('managed worktree merge conflict lists files, inserts the prompt, supports abort, and confirms remote push', async t => {
  const f = await fixture(t, r => r.method !== 'POST' ? undefined
    : r.path.endsWith('/merge') ? failure(409, 'merge_conflict', { conflicts: ['src/a.ts', 'src/b.ts'] })
      : r.path.endsWith('/push') ? failure(403, 'git_remote_local_only') : {});
  press(f.render(), 'Merge to base');
  const tree = await f.update();
  assert.match(text(tree), /Merge has conflicts.*src\/a.ts.*src\/b.ts/);
  press(tree, 'Send conflicts to Agent');
  assert.match(f.inserted[0][0], /### Git merge conflicts[\s\S]*- "src\/a.ts"\n- "src\/b.ts"/);
  press(tree, 'Abort merge');
  assert.doesNotMatch(text(await f.update()), /Merge has conflicts/);
  press(f.render(), 'Push');
  const modal = one(f.render(), n => n.type === Modal);
  assert.match(text(modal), /branch hyperade\/task to remote origin/);
  assert.equal(f.posts().length, 2);
  submit(one(modal, n => n.type === 'form'));
  assert.match(text(await f.update()), /only on the local desktop/);
  assert.equal(named(f.render(), 'Push').props.disabled, true);
  assert.deepEqual(f.posts().map(({ path, body }) => [path, body]), [
    [base + 'merge', { workspace_id: 'work space' }],
    [base + 'merge/abort', { workspace_id: 'work space' }],
    [base + 'push', { workspace_id: 'work space', remote: 'origin' }],
  ]);
});

test('PR probe is workspace-scoped, requires gh auth, and links only to safe HTTPS URLs', async t => {
  let ready = false, url = 'javascript:alert(1)';
  const f = await fixture(t, r => r.path.includes('/pr/status?') ? { available: ready, authenticated: ready }
    : r.path.endsWith('/pr') ? { url, number: 7 } : undefined);
  assert.equal(f.requests.find(r => r.path.includes('/pr/status?')).path, base + 'pr/status?workspace_id=work+space');
  assert.equal(named(f.render(), 'Create PR').props.disabled, true);
  assert.match(text(f.render()), /gh auth login/);
  ready = true;
  press(f.render(), 'Refresh'); await f.update();
  const create = async () => {
    press(f.render(), 'Create PR');
    assert.equal(one(f.render(), n => n.type === Modal).props.title, 'Create PR');
    submit(one(one(f.render(), n => n.type === Modal), n => n.type === 'form'), {
      title: ' Change ', body: 'Body', base: 'main', draft: 'on',
    });
    return f.update();
  };
  let tree = await create();
  assert.match(text(tree), /safe HTTPS link/);
  assert.equal(nodes(tree, n => n.type === 'a').length, 0);
  url = 'https://example.test/repo/pull/7';
  tree = await create();
  const { href, target, rel } = one(tree, n => n.type === 'a').props;
  assert.deepEqual([href, target, rel], [url, '_blank', 'noopener noreferrer']);
  assert.deepEqual(f.posts().at(-1).body, { workspace_id: 'work space', title: 'Change', body: 'Body', base: 'main', draft: true });
});

for (const status of [404, 501, 503, 409]) test('write denial ' + status + ' leaves the diff usable and stops more writes', async t => {
  const f = await fixture(t, r => r.method === 'POST' ? failure(status, status === 409 ? 'thread_busy' : 'unavailable') : undefined);
  press(f.fileView(0), 'Stage');
  const tree = await f.update();
  assert.match(text(tree), status === 409 ? /Git writes are paused/ : /unavailable on this Hub/);
  assert.match(text(f.fileView(0)), /before/);
  assert.equal(named(f.fileView(0), 'Stage').props.disabled, true);
  press(f.fileView(0), 'Stage');
  assert.equal(f.posts().length, 1);
});

test('demo disables writes and skips PR probe; checkpoint shows only the historical patch', async t => {
  const f = await fixture(t, undefined, { props: { demo: true } });
  assert.match(text(f.render()), /disabled in demo mode/);
  assert.equal(named(f.fileView(0), 'Discard').props.disabled, true);
  press(f.fileView(0), 'Stage');
  assert.equal(f.posts().length, 0);
  assert.equal(f.requests.some(r => r.path.includes('pr/status')), false);
  f.props.demo = false;
  f.props.checkpointSeq = 12;
  f.props.loadCheckpoint = async () => ({ files: [{ path: 'history', diff: patch }] });
  const before = f.requests.length;
  assert.equal(nodes(await f.update(), n => n.type === 'button' && text(n) === 'Commit').length, 0);
  assert.match(text(f.fileView(0)), /history.*before/);
  assert.equal(nodes(f.fileView(0), n => n.type === 'button' && text(n) === 'Stage').length, 0);
  assert.equal(f.requests.length, before);
});

test('R1: dock has no open dialog to block global shortcuts; resizing into a drawer preserves the pane', t => {
  const saved = new Map([['hyperade:diff-dock-width', 'not a number']]);
  let change;
  const media = { matches: true, addEventListener: (_, cb) => { change = cb; }, removeEventListener() {} };
  const focus = [], calls = [];
  class Element { isConnected = true; focus() { focus.push(this); } }
  const trigger = new Element(), closeButton = new Element();
  const surface = {}, mounted = [];
  const aside = { appendChild: node => mounted.push(['dock', node]) };
  const dialog = { open: false, appendChild: node => mounted.push(['drawer', node]),
    close() { this.open = false; calls.push('close'); }, showModal() { this.open = true; calls.push('drawer'); } };
  globals(t, {
    window: { innerWidth: 1200, matchMedia: query => { assert.equal(query, '(min-width: 1200px)'); return media; },
      addEventListener() {}, removeEventListener() {} },
    localStorage: { getItem: k => saved.get(k), setItem: (k, v) => saved.set(k, v) },
    document: { activeElement: trigger, createElement: () => surface }, HTMLElement: Element,
  });
  const f = fiber(GitDiffModal), props = { workspaceId: 'repo', close() { calls.push('dismiss'); } };
  const dialogNode = tree => one(tree, n => n.type === 'dialog');
  const separator = tree => one(tree, n => n.props.role === 'separator');
  const first = f.render(props);
  const dock = one(first, n => n.type === 'aside');
  dock.ref.current = aside;
  assert.equal(nodes(first, n => n.type === 'dialog').length, 0);
  for (const modifiers of [{ ctrlKey: true }, { metaKey: true }]) {
    let blocked = false;
    dock.props.onKeyDown({ key: ',', ...modifiers, target: { closest: () => null }, preventDefault: () => { blocked = true; } });
    assert.equal(blocked, false);
  }
  named(first, 'Close diff').ref.current = closeButton;
  f.flush();
  assert.deepEqual(calls, []);
  assert.deepEqual(focus, [closeButton]);
  const handle = separator(f.render(props));
  assert.equal(handle.props['aria-valuenow'], 520);
  handle.props.onKeyDown({ key: 'End', preventDefault() {} });
  assert.equal(separator(f.render(props)).props['aria-valuenow'], 660);
  const pointer = { pointerId: 1, button: 0, clientX: 600, currentTarget: { setPointerCapture(id) { assert.equal(id, 1); } } };
  const resized = separator(f.render(props));
  resized.props.onPointerDown(pointer);
  resized.props.onPointerMove({ ...pointer, clientX: 1000 });
  assert.equal(saved.get('hyperade:diff-dock-width'), '360');
  window.innerWidth = 1199; media.matches = false; change();
  const drawer = f.render({ ...props, checkpointSeq: 9 });
  dialogNode(drawer).ref.current = dialog;
  f.flush();
  assert.equal(drawer.props['data-dock'], false);
  assert.match(text(drawer), /#9/);
  assert.deepEqual(calls, ['drawer']);
  assert.equal(dialog.open, true);
  assert.deepEqual(mounted, [['dock', surface], ['drawer', surface]]);
  dialogNode(drawer).props.onCancel({ preventDefault() {} });
  dialogNode(drawer).props.onClick({ target: dialog, currentTarget: dialog });
  assert.deepEqual(calls.slice(-2), ['dismiss', 'dismiss']);
  f.cleanup();
  assert.equal(dialog.open, false);
  assert.equal(focus.at(-1), trigger);
});

test('diff CSS has no left accents and Commander i18n has key and placeholder parity', async () => {
  const { default: en } = await import(scopeUrls.commander.english);
  const { zhCN: zh } = await import(scopeUrls.commander.chinese);
  assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort());
  const tokens = value => [...value.matchAll(/\{\w+\}/g)].map(match => match[0]).sort();
  for (const [key, value] of Object.entries(en)) assert.deepEqual(tokens(value), tokens(zh[key]), key);
  const css = await readFile(new URL('../src/diff.css', import.meta.url), 'utf8');
  assert.doesNotMatch(css, /border-(?:left|inline-start)|::(?:before|after)|inset\s+\d+px/i);
  assert.match(css, /border:\s*1px solid var\(--border\)/);
});
