import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, i18n, moduleUrl, routeApiUrl } from './load.mjs';

const target = { node: 'desk', adapter: 'codex' };
const agent = '/api/nodes/desk/agents/codex';
const base = agent + '/git/';
const workspace_id = 'repo & one';
const primaryId = 'primary';
const target_branch = 'release/current';
const tree = { branch: 'hyperade/task', task_id: 'task' };
const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const hooks = data(`
  let slots, index;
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
  export function useMemo(create, deps) {
    const i = index++, old = slots[i];
    if (!old || deps.some((d,j) => d !== old.deps[j])) slots[i] = { deps, value: create() };
    return slots[i].value;
  }
  export const useCallback = (fn, deps) => useMemo(() => fn, deps);
  export function useEffect(fn, deps) {
    const i = index, prev = slots[i];
    useMemo(() => { prev?.cleanup?.(); return fn(); }, deps);
    slots[i].cleanup = slots[i].value;
  }
`);
const { fixture } = await import(hooks);
const parser = await moduleUrl('diffParser.ts');
const { commentsMarkdown, parseUnified, splitDiff } = await import(parser);
const api = await moduleUrl('gitActionsApi.ts', { './api': apiUrl });
const ops = await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl });
const { readCheckpointDiff } = await import(ops);
const deps = {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/hooks': hooks,
  'preact/compat': data('export const memo = f => f;'),
  '../api': apiUrl, '../commanderOpsApi': ops, '../diffParser': parser, '../gitActionsApi': api,
  '../ui': data('export const Modal = "dialog", Notice = "notice";'),
};
const pane = await moduleUrl('views/DiffPane.tsx', deps);
const { default: DiffPane } = await import(pane);
const { default: Panel } = await import(await moduleUrl('views/GitDiffModal.tsx',
  { ...deps, './DiffPane': pane }, source => source.replace("import './diff.css';", '')));
await i18n.setLocale('en');

const nodes = v => Array.isArray(v) ? v.flatMap(nodes) : v?.props ? [v, ...nodes(v.props.children)] : [];
const find = (v, type) => nodes(v).filter(node => node.type === type).map(node => node.props);
const button = (v, text) => {
  const item = find(v, 'button').find(b => b.children === text);
  assert.ok(item, 'missing button: ' + text);
  return item;
};
function submit(view, fields = {}) {
  find(view, 'form')[0].onSubmit({ preventDefault() {}, currentTarget: new Map(Object.entries(fields)) });
}
function browser(ctx, wide = true) {
  const media = new EventTarget();
  media.matches = wide;
  for (const [key, value] of Object.entries({
    innerWidth: wide ? 1440 : 390, location: { origin: 'http://localhost' },
    requestAnimationFrame: fn => fn(),
    matchMedia: query => { assert.equal(query, '(min-width: 1200px)'); return media; },
    FormData: class { constructor(fields) { return fields; } },
  })) {
    const old = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, value });
    ctx.after(() => old ? Object.defineProperty(globalThis, key, old) : delete globalThis[key]);
  }
  return media;
}

const first = { path: 'src/a.ts', additions: 1, deletions: 1, diff: '@@ -4,2 +4,2 @@ f()\n-old\n+new\n rest\n' };
const second = { path: 'b.ts', orig_path: 'old.ts', diff: '@@ -0,0 +1 @@\n+<img onerror=bad()>' };
const comments = [
  { path: first.path, side: 'old', line: 4, snippet: 'old', comment: 'Why remove?' },
  { path: first.path, side: 'new', line: 4, snippet: 'new', comment: 'Rename.' },
  { path: second.path, side: 'new', line: 1, snippet: '<img onerror=bad()>', comment: 'Escape.\nAdd a test.' },
];
const markdown = [
  '### `src/a.ts:4` (old)\n\n>     old\n\nWhy remove?',
  '### `src/a.ts:4` (new)\n\n>     new\n\nRename.',
  '### `b.ts:1` (new)\n\n>     <img onerror=bad()>\n\nEscape.\nAdd a test.',
].join('\n\n');

let mounts;
function hub(ctx, reply = () => {}) {
  const active = mounts = [];
  ctx.after(() => active.forEach(render => render.dispose()));
  const calls = [];
  ctx.mock.method(globalThis, 'fetch', async (url, init) => {
    const body = init.body && JSON.parse(init.body);
    calls.push([url, init.method ?? 'GET', body]);
    const action = url.slice(base.length).split('?')[0];
    const workspace = new URL(url, location.origin).searchParams.get('workspace_id');
    const result = await reply(action, body, workspace) ?? (action === 'summary' ? {
      git_available: true, is_git_repo: true, branch: workspace === primaryId ? target_branch : tree.branch,
      counts: { staged: 1, unstaged: 1, untracked: 1, conflicted: 0 },
      files: [{ path: first.path, index_status: 'M', worktree_status: 'M' },
        { path: 'hidden', index_status: '?', worktree_status: '?', redacted: true }],
    } : action === 'pr/status' ? { available: true, authenticated: true }
      : !body ? { files: [first, second] } : { ok: true });
    return result instanceof Response ? result : Response.json(result);
  });
  return calls;
}

function panel(options = {}) {
  let pending;
  const props = { target, workspaceId: workspace_id, thread: 't/1', readCheckpoint: readCheckpointDiff,
    primaryId: options.tree ? primaryId : undefined,
    run: (job, report) => { pending = job().catch(err => report(err.message)); }, ...options };
  const render = fixture(() => Panel(props));
  mounts.push(render);
  // Render the actual per-file controls as well as the top-level buttons.
  const view = () => {
    const result = render();
    const actions = nodes(result).filter(node => node.type.name === 'FileActions');
    return [result, ...actions.map(node => node.type(node.props))];
  };
  const settle = async () => {
    await pending;
    view(); await setImmediate();
    view(); await setImmediate();
    return view();
  };
  return { view, settle, render, props };
}

test('unified keeps file headers, hunk titles, counts, CRLF and missing-newline markers distinct', () => {
  const patch = ['--- a/x', '+++ b/x', '@@ -9,3 +15,4 @@ function x()', ' a', '---before', '+++after', '+', ' b',
    '@@ -22 +40 @@', '-c', '\\ No newline at end of file', '+d', '@@ -44,0 +63 @@', '+end',
    '@@ -55 +70,0 @@', '-last', ''].join('\r\n');
  const lines = parseUnified(patch);
  assert.deepEqual(lines.slice(0, 3).map(l => l.kind), ['meta', 'meta', 'hunk']);
  assert.equal(lines[2].text, '@@ -9,3 +15,4 @@ function x()');
  assert.deepEqual(lines.filter(l => l.old || l.new).map(l => [l.text, l.old, l.new]), [
    ['a', 9, 15], ['--before', 10, undefined], ['++after', undefined, 16], ['', undefined, 17], ['b', 11, 18],
    ['c', 22, undefined], ['d', undefined, 40], ['end', undefined, 63], ['last', 55, undefined],
  ]);
  assert.deepEqual(parseUnified(''), []);
});

test('split pairs replacements within one edit group, leaving gaps on the correct side', () => {
  const lines = parseUnified('@@ -2,4 +9,4 @@\n-a\n-b\n+c\n x\n-d\n+e\n+f\n@@ -20 +21 @@\n g\n');
  assert.deepEqual(splitDiff(lines).map(row => row.full?.kind ?? [row.left?.old, row.right?.new]), [
    'hunk', [2, 9], [3, undefined], [4, 10], [5, 11], [undefined, 12], 'hunk', [20, 21],
  ]);
});

test('suppressBlankEmpty consumes both ranges only inside a hunk', () => {
  const lines = parseUnified('\n@@ -3,3 +8,3 @@\n a\n\n-b\n+c\n\n@@ -9,0 +14 @@\n\n+x\n');
  assert.deepEqual(lines.map(l => [l.kind, l.old, l.new]), [
    ['meta'], ['hunk'], ['context', 3, 8], ['context', 4, 9], ['delete', 5], ['add', undefined, 10],
    ['meta'], ['hunk'], ['meta'], ['add', undefined, 14],
  ].map(([kind, old, next]) => [kind, old, next]));
  assert.equal(lines[3].text, '');
});

test('split attaches missing-newline markers to their side without breaking replacement pairs', () => {
  const marker = '\\ No newline at end of file';
  for (const [old, next] of [[true, false], [false, true], [true, true]]) {
    const lines = parseUnified(['@@ -4 +6 @@', '-x', old && marker, '+y', next && marker].filter(Boolean).join('\n'));
    const rows = splitDiff(lines);
    assert.equal(rows.length, 2);
    const { left, right } = rows[1];
    assert.deepEqual([left.old, left.text, right.new, right.text], [4, 'x', 6, 'y']);
    assert.equal(left.noNewline, old ? marker : undefined);
    assert.equal(right.noNewline, next ? marker : undefined);
    assert.equal(lines.some(l => l.noNewline), false);
  }
});

test('each file displays 400 rows at a time in both views and renders HTML as text', () => {
  const file = { ...second, diff: '@@ -0,0 +1,801 @@\n' + '+<img onerror=bad()>\n'.repeat(801) };
  for (const split of [false, true]) {
    const view = fixture(() => DiffPane({ file, split, comments: [], drafts: new Map() }));
    const size = v => nodes(v).filter(node => node.props['data-kind']).length;
    assert.equal(size(view()), 400);
    button(view(), 'Load 400 more lines').onClick();
    assert.equal(size(view()), 800);
    button(view(), 'Load 2 more lines').onClick();
    assert.equal(size(view()), 802);
    assert.equal(find(view(), 'img').length, 0);
    assert.ok(find(view(), 'code').some(c => c.children.includes('<img onerror=bad()>')));
  }
  for (const flag of ['redacted', 'binary']) {
    const view = fixture(() => DiffPane({ file: { ...file, [flag]: true }, comments: [], drafts: new Map() }));
    assert.equal(find(view(), 'code').length, 0);
  }
});

test('old and new gutters on two files save, edit and delete three independent Markdown notes', ctx => {
  browser(ctx);
  let saved = [];
  function editor(file, split) {
    const drafts = new Map();
    const view = fixture(() => DiffPane({ file, split, comments: saved, drafts, change: rows => { saved = rows; } }));
    return (label, comment) => {
      if (label) find(view(), 'button').find(b => b['aria-label'] === label).onClick();
      if (comment) submit(view(), { comment });
      return view();
    };
  }
  const a = editor(first, false), b = editor(second, true);
  a('Comment on Old line 4', 'Why remove?');
  a('Comment on New line 4', 'Rename.');
  b('Comment on New line 1', 'Escape.\nAdd a test.');
  assert.deepEqual(saved, comments);
  assert.equal(commentsMarkdown(saved), markdown);
  button(b(), 'Edit').onClick();
  b(null, 'Revised');
  assert.equal(saved[2].comment, 'Revised');
  button(b(), 'Delete').onClick();
  assert.deepEqual(saved, comments.slice(0, 2));
});

test('a staged and a working version at the same line keep their own snippets and comments', ctx => {
  browser(ctx);
  let saved = [comments[1]];
  const file = { ...first, diff: first.diff.replace('+new', '+working copy') };
  const drafts = new Map();
  const view = fixture(() => DiffPane({ file, split: true, comments: saved, drafts, change: rows => { saved = rows; } }));
  assert.equal(find(view(), 'p').length, 0);
  find(view(), 'button').find(b => b['aria-label'] === 'Comment on New line 4').onClick();
  assert.equal(find(view(), 'textarea')[0].value, '');
  submit(view(), { comment: 'Keep it' });
  assert.deepEqual(saved.map(c => c.snippet), ['new', 'working copy']);
  assert.deepEqual(find(view(), 'p').map(p => p.children), ['Keep it']);
});

test('live refresh retains the old view and controlled draft, including after a file round trip', async ctx => {
  browser(ctx);
  let pending;
  hub(ctx, action => action === 'diff' ? pending?.promise : undefined);
  const { view, props, settle } = panel({ sessions: new Map() });
  await settle();
  const editor = () => fixture(() => DiffPane(find(view(), DiffPane)[0]));
  const pane = editor();
  find(pane(), 'button').find(b => b['aria-label'] === 'Comment on New line 4').onClick();
  find(pane(), 'textarea')[0].onInput({ currentTarget: { value: 'unfinished' } });
  pending = Promise.withResolvers();
  props.revision = 2;
  view();
  assert.equal(button(view(), 'Discard').disabled, true);
  assert.equal(find(pane(), 'textarea')[0].value, 'unfinished');
  pending.resolve({ files: [{ ...first, diff: first.diff.replace(' rest', ' refreshed') }, second] });
  await settle();
  assert.equal(find(pane(), 'textarea')[0].value, 'unfinished');
  props.request = { path: second.path };
  assert.equal(find(await settle(), DiffPane)[0].file.path, second.path);
  props.request = { path: first.path };
  await settle();
  const restored = editor();
  assert.equal(find(restored(), 'textarea')[0].value, 'unfinished');
  submit(restored(), { comment: 'finished' });
  assert.equal(find(view(), DiffPane)[0].comments[0].comment, 'finished');
  assert.equal(find(view(), DiffPane)[0].drafts.size, 0);
});

test('desktop aside resizes by pointer and keyboard, collapses, then becomes a modal below 1200px', ctx => {
  const media = browser(ctx);
  hub(ctx);
  let closed = false;
  const frame = panel({ close: () => { closed = true; } }).render();
  const view = fixture(() => frame.type(frame.props));
  assert.equal(view().type, 'aside');
  const grip = find(view(), 'div').find(v => v.role === 'separator');
  const gripNode = { setPointerCapture(id) { this.id = id; }, hasPointerCapture(id) { return id === this.id; },
    parentElement: { getBoundingClientRect: () => ({ right: 1400 }), clientWidth: 600 } };
  const event = { currentTarget: gripNode, pointerId: 2, clientX: 800 };
  grip.onPointerDown(event); grip.onPointerMove(event);
  assert.equal(view().props.style.width, 600);
  grip.onKeyDown({ ...event, key: 'ArrowRight', preventDefault() {} });
  assert.equal(view().props.style.width, 568);
  media.matches = false;
  media.dispatchEvent(new Event('change'));
  assert.equal(view().type, 'dialog');
  media.matches = true;
  media.dispatchEvent(new Event('change'));
  button(view(), 'Collapse').onClick();
  assert.equal(closed, true);
  media.matches = false;
  Object.defineProperty(globalThis, 'innerWidth', { value: 390 });
  const narrow = fixture(() => frame.type(frame.props));
  assert.equal(narrow().type, 'dialog');
  media.matches = true;
  media.dispatchEvent(new Event('change'));
  assert.ok(narrow().props.style.width >= 360);
});

test('comments survive close, never leak across targets or snapshots, and clear only on delivery or fill', async ctx => {
  browser(ctx);
  hub(ctx);
  const sessions = new Map();
  const saved = panel({ sessions });
  find(await saved.settle(), DiffPane)[0].change(comments);
  for (const other of [{ target: { ...target, node: 'other' } }, { target: { ...target, adapter: 'dsh' } },
    { thread: 't/2' }, { workspaceId: 'next' }, { request: { seq: 7 } }]) {
    assert.deepEqual(find(await panel({ sessions, ...other }).settle(), DiffPane)[0].comments, []);
  }
  let delivery, inserted;
  const { view, settle } = panel({ sessions,
    fill: text => { inserted = text; return true; },
    send: (text, done, fail) => { delivery = { text, done, fail }; } });
  const review = await settle();
  const keys = v => nodes(v).filter(n => n.props.class === 'diff-note row wrap').map(n => n.key);
  assert.equal(new Set(keys(review)).size, comments.length);
  assert.deepEqual(keys(review), keys(view()));
  button(review, 'Send 3 comments to Agent').onClick();
  assert.equal(delivery.text, markdown);
  delivery.fail('offline');
  assert.deepEqual(find(view(), DiffPane)[0].comments, comments);
  button(view(), 'Send 3 comments to Agent').onClick();
  delivery.done();
  assert.deepEqual(find(view(), DiffPane)[0].comments, []);
  find(view(), DiffPane)[0].change(comments);
  button(view(), 'Insert into Commander').onClick();
  assert.equal(inserted, markdown);
  assert.deepEqual(find(view(), DiffPane)[0].comments, []);
  find(view(), DiffPane)[0].change(comments);
  button(view(), 'Clear comments').onClick();
  assert.deepEqual(find(view(), DiffPane)[0].comments, []);
});

test('Commander blocks cross-worktree handoff and sends only comments, preserving the draft and attachments', async ctx => {
  browser(ctx);
  const calls = hub(ctx, () => ({ thread_id: 't' }));
  const { bind } = await import(await moduleUrl('views/CommanderView.tsx', deps, source => {
    const start = source.indexOf('<GitDiffModal key=');
    return `
      import { startTurn } from '../routeApi';
      import { readCheckpointDiff } from '../commanderOpsApi';
      export function bind(target, isolated, thread = '', draft = '', attachments = [], executionPolicy = 'default') {
        const readiness = '', boundWorkspace = '', workspaceList = [], capabilities = {};
        const selection = { workspace: 'w' }, workspaces = [{ id: 'w' }], useRepository = () => [{ git: true }];
        const demo = false, blocked = false, uploading = false, running = false, restart = false, busy = '';
        const treeTask = {}, recovery = 0, isolationHint = () => '', created = undefined;
        const live = { detail: { workspace_id: 'w' } }, GitDiffModal = 'panel', reviews = { sessions: new Map() }, patch = {};
        const noop = () => {}, composer = {}, busyForTarget = () => busy, pinned = {}, retryId = {}, batch = {}, stagedDraftRef = {}, scope = '';
        const choose = noop, runGit = noop, gitDisabled = false, isCurrent = () => true, setDraft = fn => { draft = fn(draft); };
        const epoch = 1, getState = () => ({ epoch }), newId = () => 'id', expectedSeq = () => 2, eventVersion = noop;
        const model = '', effort = '', supportsModels = false, saveReceipt = (_, receipt) => receipt.thread_id;
        let pending;
        const act = (_, job) => { pending = job(); }, useMemo = fn => fn();
        ${source.slice(source.indexOf('  const draftTree ='), source.indexOf('  const rowProps ='))}
        ${source.slice(source.indexOf('  function send()'), source.indexOf('  const renderThreadRow'))}
        const panel = (${source.slice(start, source.indexOf('/>', start) + 2)});
        return { ...panel.props, draft: () => draft, finish: () => pending };
      }`;
  }));
  const isolated = bind(target, true);
  assert.equal(isolated.isolating, true);
  assert.equal(isolated.fill, undefined);
  assert.equal(isolated.send, undefined);
  const base = bind(target, false);
  assert.ok(base.sessions instanceof Map);
  assert.equal(typeof base.send, 'function');
  assert.ok(base.fill('Review staged files'));
  assert.equal(base.draft(), 'Review staged files');
  assert.equal(calls.length, 0);
  const active = bind(target, true, 't', 'Private draft', [{ media_id: 'other' }]);
  let delivered = false;
  active.send(markdown, () => { delivered = true; });
  await active.finish();
  assert.equal(delivered, true);
  assert.equal(active.draft(), 'Private draft');
  assert.deepEqual(calls, [[agent + '/turns', 'POST', {
    prompt: markdown, thread_id: 't', workspace_id: 'w', request_id: 'id', expected_turn_seq: 2,
  }]]);
  const readOnly = bind(target, false, 't', '', [], 'read_only');
  readOnly.send(markdown, () => {});
  await readOnly.finish();
  assert.deepEqual(calls[1][2], { ...calls[0][2], execution_policy: 'read_only' });
});

test('Commander verifies the primary session before switching and only populates the verified scope', async () => {
  const { transfer } = await import(await moduleUrl('views/CommanderView.tsx', {}, source => `
    export async function transfer(prompt, listed, actual, selected = actual, busyForTarget = () => false, draft = '') {
      const primaryReview = {}, target = {}, epoch = 1, selection = {}, live = {}, diffScope = 'primary-diff';
      const page = { threads: [{ id: 'child', workspace_id: 'child' }, { id: 'dest', workspace_id: listed }] };
      const isCurrent = () => true, getState = () => ({}), threadKey = (_, id) => id;
      const refreshThread = async (_, id) => { if (id !== 'dest') throw Error(); };
      const getThreadState = () => ({detail: {workspace_id: actual}});
      let thread = 'child', patch, chosen;
      const choose = (id, workspace) => { chosen = [id, workspace]; thread = id; selection.workspace = workspace; };
      const setActionError = () => {}, setMedia = setActionError, setMediaError = setActionError, clearContexts = setActionError;
      const prevScope = undefined, takeScopeExtPrompt = () => '';
      const setDraft = value => draft = typeof value === 'function' ? value(draft) : value, setPatch = value => patch = value;
      ${source.slice(source.indexOf('  async function openPrimary('), source.indexOf('  const renderThreadRow'))}
      if (!await openPrimary('primary', prompt)) return false;
      live.detail = { workspace_id: selected };
      ${source.slice(source.indexOf('    const pending = primaryReview.current;'), source.indexOf('    setCreated(tree =>'))}
      return { draft, patch, chosen };
    }`));
  assert.equal(await transfer('resolve', 'other', 'primary'), false);
  assert.equal(await transfer('resolve', 'primary', 'other'), false);
  assert.equal(await transfer('resolve', 'primary', 'primary', 'primary', () => true), false);
  assert.equal((await transfer('resolve', 'primary', 'primary', 'other')).draft, '');
  assert.equal((await transfer('resolve', 'primary', 'primary', 'other', undefined, 'saved')).draft, 'saved');
  const chosen = ['dest', 'primary'];
  assert.deepEqual(await transfer('resolve', 'primary', 'primary'), { chosen, draft: 'resolve', patch: undefined });
  assert.deepEqual(await transfer('', 'primary', 'primary'), { chosen, draft: '', patch: { scope: 'primary-diff' } });
  assert.deepEqual(await transfer('', 'primary', 'primary', 'primary', undefined, 'saved'),
    { chosen, draft: 'saved', patch: { scope: 'primary-diff' } });
  assert.equal((await transfer('resolve', 'primary', 'primary', 'primary', undefined, 'saved')).draft, 'saved\n\nresolve');
});

test('file chips use the workspace path style, never the browser platform', async ctx => {
  browser(ctx);
  const calls = hub(ctx);
  for (const [root, path, expected] of [
    ['D:/repo/', 'D:\\repo\\src\\a.ts', 'src/a.ts'],
    ['\\\\server\\share\\repo', '//server/share/repo/src\\a.ts', 'src/a.ts'],
    ['C:\\repo', 'src\\a.ts', 'src/a.ts'],
    ['/repo', '/repo/src\\a.ts', 'src\\a.ts'],
    ['/repo\\name', '/repo\\name/src\\a.ts', 'src\\a.ts'],
    [undefined, 'src\\a.ts', 'src\\a.ts'],
  ]) {
    const start = calls.length;
    const review = await panel({ root, request: { path } }).settle();
    const [url] = calls.slice(start).find(([url]) => url.startsWith(base + 'diff?'));
    assert.equal(new URL(url, location.origin).searchParams.get('path'), expected);
    assert.deepEqual(find(review, DiffPane).map(v => v.file), root?.startsWith('/') ? [] : [first]);
    if (root === undefined) {
      const item = find(review, 'button').find(b => b.children?.[1] === first.path);
      assert.equal(item['aria-pressed'], true);
    }
  }
});

test('opaque live selections honor renamed files and never retry a rejected POSIX literal as a different path', async ctx => {
  browser(ctx);
  const renamed = { ...second, orig_path: first.path };
  let reject = false;
  const calls = hub(ctx, action => action !== 'diff' ? undefined
    : reject ? Response.json({ error: 'invalid_request' }, { status: 400 }) : { files: [renamed] });
  const request = { path: 'src\\a.ts' };
  assert.deepEqual(find(await panel({ request }).settle(), DiffPane).map(v => v.file), [renamed]);
  reject = true;
  const rejected = await panel({ request }).settle();
  assert.equal(find(rejected, DiffPane).length, 0);
  assert.ok(find(rejected, 'notice').some(n => n.error));
  assert.deepEqual(calls.filter(([url]) => url.startsWith(base + 'diff?'))
    .map(([url]) => new URL(url, location.origin).searchParams.get('path')), [request.path, request.path]);
});

test('explicit live path separator takes priority over an accepted opaque path filter', async ctx => {
  browser(ctx);
  const request = { path: 'src\\a.ts' };
  let path_separator;
  const calls = hub(ctx, action => action === 'diff' ? { path_separator, files: [first] }
    : { git_available: true, is_git_repo: true, truncated: true, files: [] });
  for (const separator of ['/', '\\']) {
    path_separator = separator;
    const review = await panel({ request }).settle();
    assert.deepEqual(find(review, DiffPane).map(v => v.file), separator === '/' ? [] : [first]);
  }
  assert.deepEqual(calls.filter(([url]) => url.startsWith(base + 'diff?'))
    .map(([url]) => new URL(url, location.origin).searchParams.get('path')), [request.path, request.path]);
});

test('opaque checkpoint selection needs Windows evidence and preserves exact literal matches', async ctx => {
  browser(ctx);
  const request = { path: 'src\\a.ts', seq: 5 };
  const literal = { ...second, path: request.path };
  let response;
  const calls = hub(ctx, () => response);
  for (const [path_separator, files, expected] of [
    ['\\', [first, second], [first]],
    ['/', [first, second], []],
    [undefined, [first, second], []],
    [undefined, [first, literal], [literal]],
  ]) {
    response = { path_separator, files };
    const review = await panel({ request }).settle();
    assert.deepEqual(find(review, DiffPane).map(v => v.file), expected);
  }
  assert.deepEqual(calls.map(([url]) => url), Array(4).fill(agent + '/threads/t%2F1/checkpoints/5/diff'));
});

test('file chips normalize workspace paths; checkpoint links use only the thread route and cannot write', async ctx => {
  browser(ctx);
  const calls = hub(ctx);
  const live = panel({ root: 'C:\\project', request: { path: 'C:\\project\\src\\a.ts' } });
  assert.deepEqual(find(await live.settle(), DiffPane).map(v => v.file.path), [first.path]);
  assert.equal(calls[1][0], base + 'diff?workspace_id=repo+%26+one&scope=all&path=src%2Fa.ts&include_untracked=1');
  const checkpoint = panel({ request: { path: 'old.ts', seq: 5 }, tree });
  const result = await checkpoint.settle();
  assert.deepEqual(calls.slice(2), [[agent + '/threads/t%2F1/checkpoints/5/diff', 'GET', undefined]]);
  assert.deepEqual(find(result, DiffPane).map(v => v.file.path), ['b.ts']);
  assert.match(find(result, 'notice')[0].children, /Read-only checkpoint/);
  assert.equal(find(result, 'button').some(b => ['Stage', 'Commit', 'Push'].includes(b.children)), false);
  button(result, 'Show all files').onClick();
  button(checkpoint.view(), 'Split').onClick();
  assert.deepEqual(find(checkpoint.view(), DiffPane).map(v => v.split), [true, true]);
  assert.equal(calls.length, 3);
  checkpoint.props.request = { path: 'old.ts', seq: 5 };
  assert.deepEqual(find(await checkpoint.settle(), DiffPane).map(v => v.file.path), ['b.ts']);
});

const writes = calls => calls.filter(([, method]) => method === 'POST')
  .map(([url, , body]) => [url.slice(base.length), body]);
const failure = (status, error, data) => Response.json({ error, ...data }, { status });

test('file and bulk index writes, explicit discard confirmation, checkpoint-bound undo and commit byte limit', async ctx => {
  browser(ctx);
  const calls = hub(ctx, action => action === 'discard' ? { ok: true, checkpoint_id: 'ab'.repeat(20) } : undefined);
  let inserted;
  const { view, settle } = panel({ fill: text => { inserted = text; return true; } });
  const initial = await settle();
  assert.equal(find(initial, 'button').some(b => b.children === 'Push'), false, 'not a managed worktree');
  assert.ok(find(initial, 'button').filter(b => b.children === 'Stage')[1].disabled, 'redacted file');
  for (const label of ['Stage', 'Unstage', 'Stage all incl. untracked', 'Unstage all']) {
    button(view(), label).onClick();
    await settle();
  }
  button(view(), 'Discard').onClick();
  assert.match(find(view(), 'p')[0].children, /src\/a.ts.*pre_discard/);
  button(view(), 'Cancel').onClick();
  assert.equal(writes(calls).length, 4);
  button(view(), 'Discard').onClick();
  submit(view());
  button(await settle(), 'Undo discard').onClick();
  await settle();
  button(view(), 'Ask Agent for a commit message').onClick();
  assert.match(inserted, /staged diff/);
  assert.equal(writes(calls).length, 6);
  const input = value => find(view(), 'textarea')[0].onInput({ currentTarget: { value } });
  input('    ');
  assert.ok(button(view(), 'Commit').disabled);
  input('é'.repeat(4097));
  assert.ok(button(view(), 'Commit').disabled);
  const message = 'é'.repeat(4096);
  input(message);
  assert.equal(button(view(), 'Commit').disabled, false);
  button(view(), 'Commit').onClick();
  assert.equal(find(await settle(), 'textarea')[0].value, '');
  assert.deepEqual(writes(calls), [
    ['stage', { workspace_id, paths: [first.path] }], ['unstage', { workspace_id, paths: [first.path] }],
    ['stage', { workspace_id, paths: '*' }], ['unstage', { workspace_id, paths: '*' }],
    ['discard', { workspace_id, paths: [first.path] }], ['discard/undo', { workspace_id, checkpoint_id: 'ab'.repeat(20) }],
    ['commit', { workspace_id, message }],
  ]);
  assert.ok(calls.filter(([url]) => url === base + 'summary?workspace_id=repo+%26+one').length >= 8);
});

test('file navigation keeps pending comment receipts and a late discard wakes only its own workspace', async ctx => {
  browser(ctx);
  const discard = Promise.withResolvers();
  const calls = hub(ctx, action => action === 'discard' ? discard.promise : undefined);
  let delivered;
  const review = panel({ send: (_, done) => { delivered = done; } });
  find(await review.settle(), DiffPane)[0].change(comments);
  button(review.view(), 'Send 3 comments to Agent').onClick();
  review.props.request = { path: second.path };
  await review.settle();
  delivered();
  assert.deepEqual(find(review.view(), DiffPane)[0].comments, []);
  button(review.view(), 'Discard').onClick();
  submit(review.view());
  review.render.dispose();
  const reopened = panel({ thread: 'another' });
  await reopened.settle();
  discard.resolve({ ok: true, checkpoint_id: 'c'.repeat(40) });
  await setImmediate();
  assert.equal(button(await reopened.settle(), 'Undo discard').disabled, false);
  for (const other of [{ workspaceId: 'other' }, { target: { ...target, node: 'other' } },
    { target: { ...target, adapter: 'other' } }, { request: { seq: 7 } }, { demo: true }]) {
    assert.equal(find(await panel(other).settle(), 'button').some(b => b.children === 'Undo discard'), false);
  }
  const returned = panel();
  button(await returned.settle(), 'Undo discard').onClick();
  await returned.settle();
  assert.equal(find(await reopened.settle(), 'button').some(b => b.children === 'Undo discard'), false);
  assert.deepEqual(writes(calls).at(-1), ['discard/undo', { workspace_id, checkpoint_id: 'c'.repeat(40) }]);
});

test('reopening a review before delivery syncs comment, commit and PR receipts without clearing newer notes', async ctx => {
  browser(ctx);
  const commit = Promise.withResolvers(), pr = Promise.withResolvers();
  hub(ctx, action => action === 'commit' ? commit.promise : action === 'pr' ? pr.promise : undefined);
  const sessions = new Map();
  let done;
  const open = () => panel({ sessions, tree, send: (_, callback) => { done = callback; } });
  const firstReview = open();
  find(await firstReview.settle(), DiffPane)[0].change(comments);
  button(firstReview.view(), 'Send 3 comments to Agent').onClick();
  firstReview.render.dispose();
  const snapshot = panel({ sessions, request: { seq: 3 } });
  assert.deepEqual(find(await snapshot.settle(), DiffPane)[0].comments, []);
  snapshot.render.dispose();
  const secondReview = open();
  const added = { ...comments[1], comment: 'Newer' };
  find(await secondReview.settle(), DiffPane)[0].change([comments[0], added, comments[2]]);
  done();
  assert.deepEqual(find(secondReview.view(), DiffPane)[0].comments, [added]);
  find(secondReview.view(), 'textarea')[0].onInput({ currentTarget: { value: 'commit' } });
  button(secondReview.view(), 'Commit').onClick();
  secondReview.render.dispose();
  const thirdReview = open();
  assert.equal(find(await thirdReview.settle(), 'textarea')[0].value, 'commit');
  commit.resolve({ ok: true });
  await setImmediate();
  assert.equal(find(await thirdReview.settle(), 'textarea')[0].value, '');
  button(thirdReview.view(), 'Create PR').onClick();
  submit(thirdReview.view(), { title: 'PR', body: 'notes' });
  await setImmediate();
  thirdReview.render.dispose();
  const finalReview = open();
  await finalReview.settle();
  const url = 'https://github.com/example/project/pull/22';
  pr.resolve({ url, number: 22 });
  await setImmediate();
  assert.equal(find(await finalReview.settle(), 'a')[0].href, url);
});

test('demo and 403 are read-only; a denied or busy write never dispatches a second POST', async ctx => {
  browser(ctx);
  const calls = hub(ctx, (_, body) => body && failure(403, 'git_actions_local_only'));
  for (const options of [{ demo: true, tree }, { busy: true }, { disabled: true }]) {
    const v = await panel(options).settle();
    for (const title of ['Stage', 'Discard', 'Commit']) assert.ok(button(v, title).disabled);
    button(v, 'Stage').onClick();
  }
  assert.equal(writes(calls).length, 0);
  assert.equal(calls.some(([url]) => url.includes('/pr/status')), false);
  const { view, settle } = panel();
  button(await settle(), 'Stage').onClick();
  assert.match(find(await settle(), 'notice')[0].children, /local desktop/);
  for (const label of ['Stage', 'Unstage', 'Discard', 'Commit']) assert.ok(button(view(), label).disabled);
  button(view(), 'Stage').onClick();
  assert.equal(writes(calls).length, 1);
});

test('managed worktree confirms the actual primary branch, routes conflicts to primary, aborts and confirms push', async ctx => {
  browser(ctx);
  const calls = hub(ctx, action => {
    if (action === 'merge') return failure(409, 'merge_conflict', { conflicts: ['a.ts', 'b #1'] });
    if (action === 'push') return failure(409, 'git_auth_required');
  });
  let prompt;
  const { view, settle } = panel({ tree, fill: () => assert.fail('never fill the task composer'),
    openPrimary: async (id, text) => { assert.equal(id, primaryId); prompt = text; return true; } });
  button(await settle(), 'Merge to base').onClick();
  assert.equal(find(view(), 'p')[0].children, 'Merge hyperade/task into release/current in the primary checkout?');
  button(view(), 'Cancel').onClick();
  assert.equal(writes(calls).length, 0);
  button(view(), 'Merge to base').onClick();
  submit(view());
  assert.equal(find(await settle(), 'pre')[0].children, 'a.ts\nb #1');
  await button(view(), 'Ask Agent to resolve').onClick();
  assert.match(prompt, /hyperade\/task.*primary checkout.*\na.ts\nb #1/);
  button(view(), 'Abort merge').onClick();
  assert.equal(find(await settle(), 'pre').length, 0);
  button(view(), 'Push').onClick();
  assert.match(find(view(), 'p')[0].children, /origin\/hyperade\/task/);
  button(view(), 'Cancel').onClick();
  assert.equal(writes(calls).length, 2);
  button(view(), 'Push').onClick();
  submit(view());
  assert.match(find(await settle(), 'notice')[0].children, /Git authentication required/);
  assert.deepEqual(writes(calls), [
    ['merge', { workspace_id, source_branch: tree.branch, target_branch }],
    ['merge/abort', { workspace_id, source_branch: tree.branch }], ['push', { workspace_id, remote: 'origin', expected_branch: tree.branch }],
  ]);
});

test('a partial discard keeps its undo receipt, and a merge finished elsewhere does not block future merges', async ctx => {
  browser(ctx);
  const calls = hub(ctx, action => {
    if (action === 'discard') return failure(409, 'checkpoint_conflict', { checkpoint_id: 'c'.repeat(40) });
    if (action === 'merge') return failure(409, 'merge_conflict', { conflicts: ['f'] });
    if (action === 'merge/abort') return failure(409, 'no_merge_in_progress');
  });
  const { view, settle } = panel({ tree });
  button(await settle(), 'Discard').onClick();
  submit(view());
  await settle();
  assert.equal(find(view(), 'dialog').length, 0);
  button(view(), 'Undo discard').onClick();
  button(await settle(), 'Merge to base').onClick();
  submit(view());
  button(await settle(), 'Abort merge').onClick();
  assert.equal(button(await settle(), 'Merge to base').disabled, false);
  assert.deepEqual(writes(calls)[1], ['discard/undo', { workspace_id, checkpoint_id: 'c'.repeat(40) }]);
});

test('Git restores owned merge controls across pages and allows a zero-diff merge commit only after resolution', async ctx => {
  browser(ctx);
  let merging = true, conflicted = 1;
  const calls = hub(ctx, (action, body, workspace) => {
    if (action === 'commit') merging = false;
    if (action === 'summary' && workspace === primaryId) return {
      git_available: true, is_git_repo: true, branch: target_branch, merging, merge_source: merging ? tree.branch : null,
      counts: { staged: conflicted, conflicted, unstaged: 0, untracked: 0 },
      files: conflicted ? [{ path: 'a', index_status: 'U', worktree_status: 'U' },
        { path: 'secret', index_status: 'A', worktree_status: 'A', redacted: true }] : [],
    };
  });
  const child = panel({ tree, openPrimary: async () => false, fill: () => assert.fail('wrong composer') });
  assert.equal(find(await child.settle(), 'pre')[0].children, 'a');
  await button(child.view(), 'Ask Agent to resolve').onClick();
  assert.match(find(child.view(), 'notice')[0].children, /Switch to the primary checkout/);
  assert.equal(writes(calls).length, 0);
  child.render.dispose();
  let prompt;
  const main = panel({ workspaceId: primaryId, fill: text => { prompt = text; return true; } });
  assert.ok(button(await main.settle(), 'Unstage all').disabled);
  assert.ok(button(main.view(), 'Unstage').disabled);
  find(main.view(), 'textarea')[0].onInput({ currentTarget: { value: 'finish' } });
  assert.ok(button(main.view(), 'Commit').disabled);
  await button(main.view(), 'Ask Agent to resolve').onClick();
  assert.match(prompt, /hyperade\/task.*\na$/);
  assert.equal(button(main.view(), 'Abort merge').disabled, false);
  conflicted = 0;
  main.props.revision = 1;
  assert.equal(button(await main.settle(), 'Commit').disabled, false);
  let opened;
  const reloaded = panel({ tree, openPrimary: async (...args) => { opened = args; return true; } });
  await button(await reloaded.settle(), 'Review merge commit').onClick();
  assert.deepEqual(opened, [primaryId, '']);
  assert.ok(button(reloaded.view(), 'Merge to base').disabled);
  button(main.view(), 'Commit').onClick();
  await main.settle();
  assert.equal(button(await reloaded.settle(), 'Merge to base').disabled, false);
  assert.equal(find(main.view(), 'button').some(b => b.children === 'Abort merge'), false);
  find(main.view(), 'textarea')[0].onInput({ currentTarget: { value: 'empty' } });
  assert.ok(button(main.view(), 'Commit').disabled);
  assert.deepEqual(writes(calls), [['commit', { workspace_id: primaryId, message: 'finish' }]]);
});

test('late branch changes reject all three confirmed actions and an unknown primary cannot be merged', async ctx => {
  browser(ctx);
  const calls = hub(ctx, (_, body) => body && failure(409, 'branch_changed'));
  const unknown = panel({ tree, primaryId: undefined });
  assert.ok(button(await unknown.settle(), 'Merge to base').disabled);
  const review = panel({ tree });
  for (const label of ['Push', 'Create PR', 'Merge to base']) {
    button(await review.settle(), label).onClick();
    submit(review.view(), { title: 'PR', body: 'ok' });
    assert.match(find(await review.settle(), 'notice')[0].children, /checked-out branch changed/);
    assert.equal(find(review.view(), 'dialog').length, 0);
  }
  assert.deepEqual(writes(calls), [
    ['push', { workspace_id, expected_branch: tree.branch, remote: 'origin' }],
    ['pr', { workspace_id, expected_branch: tree.branch, title: 'PR', body: 'ok', draft: false }],
    ['merge', { workspace_id, source_branch: tree.branch, target_branch }],
  ]);
});

test('push must acknowledge the confirmed remote and branch before reporting success', async ctx => {
  browser(ctx);
  let branch = 'main', remote = 'origin';
  hub(ctx, action => action === 'push' ? { ok: true, branch, remote } : undefined);
  const { view, settle } = panel({ tree });
  button(await settle(), 'Push').onClick();
  submit(view());
  assert.match(find(await settle(), 'notice')[0].children, /not confirmed/);
  branch = tree.branch;
  remote = 'other';
  button(view(), 'Push').onClick();
  submit(view());
  assert.match(find(await settle(), 'notice')[0].children, /not confirmed/);
  remote = 'origin';
  button(view(), 'Push').onClick();
  submit(view());
  assert.equal(find(await settle(), 'notice')[0].children, 'Pushed to origin/hyperade/task.');
});

test('push cancels if the confirmed branch changed; PR status gates gh, draft body and safe link', async ctx => {
  browser(ctx);
  let available = false, authenticated = false, branchChanged = false;
  const url = 'https://github.com/example/project/pull/15';
  const calls = hub(ctx, action => {
    if (action === 'pr/status') return { available, authenticated };
    if (action === 'pr') return { url, number: 15 };
    if (action === 'summary' && branchChanged) return { branch: 'main', is_git_repo: true, git_available: true };
  });
  for (const hint of [/Install GitHub CLI/, /gh auth login/]) {
    const v = await panel({ tree }).settle();
    assert.ok(button(v, 'Create PR').disabled);
    assert.ok(find(v, 'small').some(item => hint.test(item.children)));
    available = true;
  }
  authenticated = true;
  const { view, settle } = panel({ tree });
  const ready = await settle();
  assert.ok(calls.some(([path, method]) => path === base + 'pr/status?workspace_id=repo+%26+one' && method === 'GET'));
  assert.equal(button(ready, 'Create PR').disabled, false);
  button(ready, 'Create PR').onClick();
  assert.equal(writes(calls).length, 0);
  submit(view(), { title: 'Title', body: 'Body', draft: 'on' });
  assert.equal(find(await settle(), 'a')[0].href, url);
  button(view(), 'Push').onClick();
  branchChanged = true;
  submit(view());
  assert.deepEqual(writes(calls), [['pr', { workspace_id, title: 'Title', body: 'Body', draft: true, expected_branch: tree.branch }]]);
  const { gitActions } = await import(api);
  ctx.mock.method(globalThis, 'fetch', async () => Response.json({ url: 'javascript:alert(1)' }));
  await assert.rejects(gitActions(target, workspace_id).pr('title', '', false, tree.branch), /not confirmed/);
});

test('the new panel, CSS and API stay behind the existing lazy route, with no raw HTML or accent bars', async () => {
  const read = path => readFile(new URL('../src/' + path, import.meta.url), 'utf8');
  const [view, panel, pane, css, api, app] = await Promise.all(['views/CommanderView.tsx', 'views/GitDiffModal.tsx',
    'views/DiffPane.tsx', 'views/diff.css', 'api.ts', 'App.tsx'].map(read));
  assert.match(view, /lazy\(.*import\('\.\/GitDiffModal'\)/);
  assert.match(view, /<GitDiffModal key=\{JSON.stringify\(\[diffScope, patch.seq\]\)\}/);
  assert.doesNotMatch(view + api + app, /gitActionsApi|diffParser|diff\.css|\.\/DiffPane/);
  assert.match(panel, /import '\.\/diff\.css'/);
  assert.doesNotMatch(panel + pane, /dangerouslySetInnerHTML|\.innerHTML|[\u3400-\u9fff]/);
  assert.doesNotMatch(css, /border-(left|inline-start)\s*:/);
  assert.match(css, /@media \(min-width:1200px\)[\s\S]+:has\(> \.diff-dock\)\s*\{\s*grid-template-columns/);
});
