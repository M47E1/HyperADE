import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

const hUrl = await moduleUrl('splitHelpers.ts');
const {
  clampExtraPanes, clampSplitPanes, eligibleHostNodes, filterPaneEvents, formatPatchSummary,
  HANDOFF_MAX_ITEMS, HANDOFF_MAX_ITEM_CHARS, handoffErrorKey, makeRaceTaskId, matchesPaneEvent,
  maxSplitColumns, parseHandoffLines, summarizeFanoutResults,
} = await import(hUrl);
const handoffUrl = await moduleUrl('handoffApi.ts', { './api': apiUrl, './splitHelpers': hUrl });
const { applyHandoff, handoffErrorMessage, prepareHandoff } = await import(handoffUrl);
const { ApiError } = await import(apiUrl);
const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
await i18n.setLocale('en');

test('split columns change only at 1280 and 1720, including mobile and invalid widths', () => {
  for (const [columns, widths] of [[1, [0, 390, 890, 891, 1279, NaN, Infinity]], [2, [1280, 1440, 1719]], [3, [1720, 2560]]]) {
    for (const width of widths) assert.equal(maxSplitColumns(width), columns, String(width));
  }
});

test('clamping preserves order and reserves the primary column only for extra panes', () => {
  const panes = Object.freeze(['c', 'a', 'b', 'd']);
  for (const [cols, all, extras] of [[1, ['c'], []], [2, ['c', 'a'], ['c']], [3, ['c', 'a', 'b'], ['c', 'a']]]) {
    assert.deepEqual(clampSplitPanes(panes, cols), all);
    assert.deepEqual(clampExtraPanes(panes, cols), extras);
  }
  assert.deepEqual(clampSplitPanes([], 3), []);
  assert.deepEqual(clampExtraPanes(['only'], 3), ['only']);
});

const pane = { nodeId: 'desk', adapterId: 'codex', threadId: 'thread' };
const event = { node_id: 'desk', adapter_id: 'codex', thread_id: 'thread' };
test('pane events require all three identifiers; absent fields are not wildcards', () => {
  const rejected = [null, undefined, {}];
  for (const [id, field] of [['nodeId', 'node_id'], ['adapterId', 'adapter_id'], ['threadId', 'thread_id']]) {
    const { [field]: omitted, ...missing } = event;
    rejected.push(missing, { ...event, [field]: null }, { ...event, [field]: omitted.toUpperCase() });
    assert.equal(matchesPaneEvent({ ...pane, [id]: '' }, { ...event, [field]: '' }), false);
  }
  assert.equal(matchesPaneEvent(pane, event), true);
  for (const other of rejected) assert.equal(matchesPaneEvent(pane, other), false, JSON.stringify(other));
  const last = { ...event, seq: 2 };
  assert.deepEqual(filterPaneEvents(pane, [event, ...rejected, last]), [event, last]);
});

test('fan-out keeps success order and attributes failures to their original targets', () => {
  const targets = ['a', 'b', 'c'].map(adapterId => ({ nodeId: 'desk', adapterId, workspaceId: 'base' }));
  const ok = value => ({ status: 'fulfilled', value });
  const fail = reason => ({ status: 'rejected', reason });
  assert.deepEqual(summarizeFanoutResults([ok(3), ok(1), ok(2)], targets), {
    succeeded: [3, 1, 2], failed: [], partial: false, allFailed: false,
  });
  assert.deepEqual(summarizeFanoutResults([ok(3), fail(Error('busy')), ok(2)], targets), {
    succeeded: [3, 2], failed: [{ index: 1, target: targets[1], reason: 'busy' }], partial: true, allFailed: false,
  });
  assert.deepEqual(summarizeFanoutResults([fail(1), fail(2), fail(3)], targets, n => 'error ' + n), {
    succeeded: [], failed: targets.map((target, index) => ({ index, target, reason: 'error ' + (index + 1) })),
    partial: false, allFailed: true,
  });
  assert.equal(summarizeFanoutResults([], []).allFailed, false);
});

test('race task IDs sanitize, limit and fall back before adding a one-based suffix', () => {
  assert.equal(makeRaceTaskId(' A/B-C_9! ', 0), 'race-ab-c_9-1');
  assert.equal(makeRaceTaskId('?!', 2), 'race-run-3');
  assert.equal(makeRaceTaskId('X'.repeat(33), 1), 'race-' + 'x'.repeat(32) + '-2');
});

test('handoff lines trim and skip blanks before enforcing both protocol limits', () => {
  assert.deepEqual([HANDOFF_MAX_ITEMS, HANDOFF_MAX_ITEM_CHARS], [64, 4096]);
  const full = 'x'.repeat(HANDOFF_MAX_ITEM_CHARS);
  const items = Array.from({ length: HANDOFF_MAX_ITEMS - 1 }, (_, i) => String(i));
  assert.deepEqual(parseHandoffLines(' \r\n  ' + full + '!\n\t\n' + items.join(' \r\n ') + '\nextra'), [full, ...items]);
  assert.deepEqual(parseHandoffLines(' \t\r\n'), []);
});

test('patch summaries show 12 digest characters and binary size units only for real patches', () => {
  const sha = '0123456789abcdef'.repeat(4);
  for (const [bytes, sizeLabel] of [[1023, '1023 B'], [1024, '1.0 KiB'], [1536, '1.5 KiB'], [2 ** 20, '1.0 MiB']]) {
    assert.deepEqual(formatPatchSummary(sha, bytes), { shortHash: '0123456789ab', sizeLabel });
  }
  for (const bytes of [0, -1, NaN, Infinity]) assert.equal(formatPatchSummary(sha, bytes), null);
  assert.equal(formatPatchSummary(null, 1), null);
});

test('eligible hosts exclude tunnels, ephemeral workers, offline and adapterless nodes; self may be unconfirmed', () => {
  const host = (id, props) => ({ id, adapters: [{}], online: true, ...props });
  const rows = [host('remote', { kind: 'host' }), host('legacy'), host('worker', { kind: 'worker' }),
    host('temporary', { ephemeral: true }), host('tunnel', { transport: 'reverse_tunnel' }), host('empty', { adapters: [] }),
    host('local', { transport: 'loopback', online: undefined }), host('self', { online: undefined }), host('off', { online: false })];
  const ids = self => eligibleHostNodes(rows, self).map(n => n.id);
  assert.deepEqual(ids(), ['remote', 'legacy', 'local']);
  assert.deepEqual(ids('self'), ['remote', 'legacy', 'local', 'self']);
  assert.deepEqual(ids('off'), ids());
});

test('handoff errors localize known API failures and preserve unknown error details', () => {
  for (const [status, code, key] of [
    [409, 'repo_ref_mismatch', 'handoffErrRepoMismatch'], [409, 'patch_sha256_mismatch', 'handoffErrPatchMismatch'],
    [400, 'sensitive_patch_file', 'handoffErrSensitive'], [413, undefined, 'handoffErrTooLarge'],
    [400, 'patch_too_large', 'handoffErrTooLarge'], [400, 'payload_too_large', 'handoffErrTooLarge'],
    [409, 'turn_rejected', 'handoffErrTurnRejected'], [400, 'not_git_repository', 'handoffErrNotGit'],
    [403, 'forbidden', 'handoffErrForbidden'], [409, 'unknown'], [400, 'repo_ref_mismatch'], [500, undefined],
  ]) {
    assert.equal(handoffErrorKey(status, code), key, String(code));
    assert.equal(handoffErrorMessage(new ApiError(status, 'detail', code)), key ? i18n.lookup(key) : 'detail');
  }
  assert.equal(handoffErrorMessage(Error('offline')), 'offline');
});

// Stub the transport, not JSON.stringify: the strict decoder sees only the serialized fields.
function mockApi(ctx, reply = () => ({ ok: true })) {
  const calls = [];
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { origin: 'http://localhost' } });
  ctx.after(() => saved ? Object.defineProperty(globalThis, 'location', saved) : delete globalThis.location);
  ctx.mock.method(globalThis, 'fetch', async (path, init) => {
    const body = init.body && JSON.parse(init.body);
    calls.push([path, init.method ?? 'GET', body]);
    const result = path.endsWith('/workspaces') ? [{ id: 'base', name: 'Project' }] : await reply(path, body);
    return result instanceof Response ? result : Response.json(result);
  });
  return calls;
}

const prepare = '/api/handoff/prepare', apply = '/api/handoff/apply';
const handoff = {
  schema_version: 1, created_at: '2026-01-01T00:00:00Z', source_summary: { adapter_id: 'codex', turn_count: 1 },
  handoff_id: 'h1', repo_ref: { branch: 'base', base_commit: 'a'.repeat(40), remote: '' },
  patch_sha256: null, patch_bytes: 0, done_items: ['safe', 'filtered'], next_step: 'redacted step',
  open_questions: ['redacted question'], constraints: ['redacted constraint'],
};
const destination = { target_node_id: 'desk', adapter_id: 'other', workspace_id: 'base', handoff };

test('prepare posts the requested text and flags but never sends a blank workspace ID', async ctx => {
  const calls = mockApi(ctx);
  const minimal = { ...event, done_items: ['done'], next_step: 'verify' };
  const req = { ...minimal, include_patch: false, open_questions: ['when?'], constraints: ['local only'] };
  await prepareHandoff(minimal);
  for (const workspace_id of ['', ' \t ', ' base ']) await prepareHandoff({ ...req, workspace_id });
  assert.deepEqual(calls, [minimal, req, req, { ...req, workspace_id: 'base' }].map(body => [prepare, 'POST', body]));
});

test('apply omits nullish patches and unset flags while preserving an explicit patch and both booleans', async ctx => {
  const calls = mockApi(ctx);
  for (const patch of [null, undefined]) await applyHandoff({ ...destination, patch });
  const patch = '--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new\n';
  const full = { ...destination, patch, use_worktree: false, allow_base_mismatch: true,
    handoff: { ...handoff, patch_bytes: Buffer.byteLength(patch), patch_sha256: createHash('sha256').update(patch).digest('hex') } };
  await applyHandoff(full);
  const strict = { ...destination, use_worktree: true, allow_base_mismatch: false };
  await applyHandoff(strict);
  assert.deepEqual(calls, [destination, destination, full, strict].map(body => [apply, 'POST', body]));
});

const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const hooks = data(`
  let slots, index;
  export function fixture(ctx, render) {
    const state = [];
    ctx.after(() => state.forEach(item => item?.cleanup?.()));
    return () => { slots = state; index = 0; return render(); };
  }
  export function useState(initial) {
    const i = index++, state = slots;
    if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial;
    return [state[i], next => { state[i] = typeof next === 'function' ? next(state[i]) : next; }];
  }
  export const useRef = current => useState({ current })[0];
  export function useMemo(create, deps) {
    const i = index++, old = slots[i];
    if (!old || deps.some((d, j) => d !== old.deps[j])) slots[i] = { deps, value: create() };
    return slots[i].value;
  }
  export function useEffect(fn, deps) {
    const i = index, prev = slots[i];
    useMemo(() => { prev?.cleanup?.(); return fn(); }, deps);
    slots[i].cleanup = slots[i].value;
  }
`);
const { fixture } = await import(hooks);
const deps = {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/hooks': hooks,
  '../api': apiUrl, '../types': typesUrl, '../handoffApi': handoffUrl,
  '../commanderOpsApi': await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl }),
  '../ui': data('export const Modal = "dialog", Notice = "notice";'),
  '../state': data(`
    const adapters = ['codex', 'other', 'third'].map(id => ({ id }));
    const state = { epoch: 1, nodes: [{ id: 'desk', name: 'Desk', online: true, adapters }] };
    export const getState = () => state, useStore = select => select(state), beginWrite = () => () => {};
    export const eventVersion = () => 1, saveReceipt = (_, receipt) => receipt.thread_id, setCommanderBusy = () => {};
  `),
};
const { default: HandoffModal } = await import(await moduleUrl('views/HandoffModal.tsx', deps));
const { default: FanoutModal } = await import(await moduleUrl('views/FanoutModal.tsx', deps));
// Exercise the real race controls and redirect effect without mounting the chat feed.
const { RaceBar, follow } = await import(await moduleUrl('views/SplitAgentPane.tsx', deps, source => `
  ${source.slice(0, source.indexOf('type ApprovalViewProps'))}
  export function follow(pane, live, onChange) {
    ${source.slice(source.indexOf('  const onChangeRef ='), source.indexOf('  useEffect(', source.indexOf('live.redirect')))}
  }
`));
const nodes = v => Array.isArray(v) ? v.flatMap(nodes) : v?.props ? [v, ...nodes(v.props.children)] : [];
const find = (v, type) => nodes(v).filter(n => n.type === type).map(n => n.props);
const button = (v, key) => {
  const item = find(v, 'button').find(b => b.children === i18n.t(key));
  assert.ok(item, 'missing button: ' + key);
  return item;
};
const submit = async v => {
  find(v, 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
};
const failure = (status, error, data) => Response.json({ error, ...data }, { status });

async function openHandoff(ctx, respond) {
  const completed = [];
  const calls = mockApi(ctx, path => path === prepare ? { handoff, patch: null, warnings: [] } : respond());
  const view = fixture(ctx, () => HandoffModal({ source: { ...pane, paneId: 'p' }, epoch: 1, onComplete: r => completed.push(r) }));
  view();
  await setImmediate();
  return { view, calls, completed };
}

test('handoff defaults to isolated with patch, restores redacted text and invalidates the preview on each edit', async ctx => {
  const { view, calls } = await openHandoff(ctx, () => ({}));
  assert.deepEqual(find(view(), 'input').map(i => i.checked), [true, true]);
  assert.equal(calls.find(([path]) => path === prepare)[2].include_patch, true);
  const redacted = ['safe\nfiltered', 'redacted step', 'redacted question', 'redacted constraint'];
  for (const i of redacted.keys()) {
    const fields = find(view(), 'textarea');
    assert.deepEqual(fields.map(f => f.value), redacted);
    assert.equal(button(view(), 'handoffConfirm').disabled, false);
    fields[i].onInput({ currentTarget: { value: 'edited' } });
    assert.equal(button(view(), 'handoffConfirm').disabled, true);
    await submit(view());
    button(view(), 'handoffRePrepare').onClick();
    await setImmediate();
  }
  assert.equal(calls.filter(([path]) => path === prepare).length, 5);
  assert.equal(calls.some(([path]) => path === apply), false);
});

test('only a 409 repo mismatch offers override; a retry requires checking the box and resubmitting', async ctx => {
  assert.match(await read('views/HandoffModal.tsx'), /\[allowMismatch,\s*setAllowMismatch\]\s*=\s*useState\(false\)/);
  const replies = [failure(409, 'patch_sha256_mismatch'), failure(400, 'repo_ref_mismatch'),
    failure(409, 'repo_ref_mismatch'), { workspace_id: 'child', thread_id: 'new' }];
  const { view, calls, completed } = await openHandoff(ctx, () => replies.shift());
  const writes = () => calls.filter(([path]) => path === apply).map(([, , body]) => body);
  const first = { ...destination, use_worktree: true };
  for (let attempt = 1; attempt <= 2; attempt++) {
    await submit(view());
    assert.equal(writes().length, attempt);
    assert.equal(find(view(), 'input').length, 2);
  }
  await submit(view());
  const consent = find(view(), 'input')[2];
  assert.equal(consent.type, 'checkbox');
  assert.equal(consent.checked, false);
  assert.equal(button(view(), 'handoffConfirm').disabled, true);
  await submit(view());
  consent.onChange({ currentTarget: { checked: true } });
  assert.deepEqual(writes(), [first, first, first]);
  assert.equal(button(view(), 'handoffConfirm').disabled, false);
  await submit(view());
  assert.deepEqual(writes(), [first, first, first, { ...first, allow_base_mismatch: true }]);
  assert.deepEqual(completed, [{ paneId: 'p', nodeId: 'desk', adapterId: 'other', workspaceId: 'child', threadId: 'new', warnings: [] }]);
});

const agent = '/api/nodes/desk/agents/';
test('fan-out warns about quota, keeps the successful pane and rolls back only a definite 4xx without force', async ctx => {
  let serial = 0;
  ctx.mock.method(crypto, 'getRandomValues', bytes => bytes.fill(++serial));
  const calls = mockApi(ctx, (path, body) => {
    if (path.endsWith('/worktrees')) return { ...body, workspace_id: 'child-' + body.task_id, branch: 'hyperade/' + body.task_id };
    if (path.endsWith('/other/turns')) return failure(400, 'rejected');
    if (path.endsWith('/third/turns')) return failure(500, 'uncertain');
    return path.endsWith('/turns') ? { thread_id: 'started' } : { ok: true };
  });
  const launched = [];
  const view = fixture(ctx, () => FanoutModal({ sourceNodeId: 'desk', sourceWorkspaceId: 'base', epoch: 1, maxCols: 3,
    onLaunched: panes => launched.push(...panes), close: assert.fail }));
  for (const input of find(view(), 'input')) input.onChange();
  find(view(), 'textarea')[0].onInput({ currentTarget: { value: 'compare' } });
  await setImmediate();
  const banner = find(view(), 'div').find(d => d.class === 'cmd-warn-banner');
  assert.equal(find(banner.children, 'strong')[0].children, i18n.t('fanoutQuotaWarn', { count: 3 }));
  await submit(view());
  assert.deepEqual(calls.filter(([path]) => path.endsWith('/turns')).map(([, , body]) => body.workspace_id).sort(),
    [1, 2, 3].map(n => 'child-race-01010101-' + n));
  assert.deepEqual(launched.map(p => [p.adapterId, p.threadId]), [['codex', 'started']]);
  assert.equal(find(view(), 'notice')[0].children, i18n.t('fanoutPartialSummary', { ok: 1, total: 3 }));
  assert.deepEqual(calls.filter(([, method]) => method === 'DELETE'), [
    [agent + 'other/worktrees/race-01010101-2?workspace_id=base&delete_branch=1', 'DELETE', undefined],
  ]);
});

test('Clean Loser requires confirmation, never forces deletion and blocks on the first 50 dirty paths', async ctx => {
  const paths = Array.from({ length: 60 }, (_, i) => 'src/file-' + i);
  const calls = mockApi(ctx, () => failure(409, 'dirty_worktree', { dirty_paths: paths }));
  const view = fixture(ctx, () => RaceBar({ target: { node: 'desk', adapter: 'codex' }, workspaceId: 'child', epoch: 1,
    raceMeta: { parentWorkspaceId: 'base', taskId: 'task', branch: 'hyperade/task' }, onCleaned: assert.fail }));
  const dialog = () => find(view(), 'dialog')[0].children;
  button(view(), 'raceClean').onClick();
  assert.equal(calls.length, 0);
  button(dialog(), 'raceClean').onClick();
  await setImmediate();
  assert.deepEqual(calls, [[agent + 'codex/worktrees/task?workspace_id=base', 'DELETE', undefined]]);
  assert.deepEqual(find(dialog(), 'pre')[0].children.split('\n'), paths.slice(0, 50));
  assert.deepEqual(find(dialog(), 'button').map(b => b.children), [i18n.t('close')]);
});

test('live redirects update just the pane thread, ignoring absent and self redirects', ctx => {
  const changes = [], live = {};
  const render = fixture(ctx, () => follow(pane, live, patch => changes.push(patch)));
  render();
  live.redirect = pane.threadId;
  render();
  live.redirect = 'moved';
  render();
  render();
  assert.deepEqual(changes, [{ threadId: 'moved' }]);
});

test('fan-out settles each run, both cleanup paths pass force=false and Merge Winner imports Git on confirmation', async () => {
  const fanout = await read('views/FanoutModal.tsx'), split = await read('views/SplitAgentPane.tsx');
  assert.match(fanout, /Promise\.allSettled\(/);
  for (const source of [fanout, split]) {
    const calls = [...source.matchAll(/\bdeleteWorktree\s*\(([^)]*)\)/g)];
    assert.deepEqual(calls.map(m => m[1].split(',')[3]?.trim()), ['false']);
  }
  assert.match(split.slice(split.indexOf('async function confirmMerge'), split.indexOf('async function confirmClean')),
    /await import\(['"]\.\.\/gitActionsApi['"]\)/);
  assert.doesNotMatch(split, /from ['"]\.\.\/gitActionsApi['"]/);
});

test('Commander lazy-loads handoff, fan-out and both split exports without eager diff dependencies', async () => {
  const view = await read('views/CommanderView.tsx');
  for (const name of ['HandoffModal', 'FanoutModal', 'SplitAgentPane']) {
    assert.match(view, new RegExp(name + " = lazy\\(.*import\\('\\./" + name + "'\\)"));
  }
  assert.match(view, /RaceBar = lazy\(.*import\('\.\/SplitAgentPane'\).*default: \w+\.RaceBar/);
  assert.doesNotMatch(view, /gitActionsApi|diffParser|diff\.css|\.\/DiffPane/);
});

test('ops styles use neither left borders nor inset accent strips', async () => {
  const css = await read('ops.css');
  assert.doesNotMatch(css, /\bborder-(?:left|inline-start)\b/i);
  // Zero horizontal offset is used for symmetric rings and top/bottom shadows.
  assert.doesNotMatch(css, /\bbox-shadow\s*:[^;{}]*\binset\s+(?!0(?:px)?\s)\S+\s+0(?:px)?\b/i);
});

test('Commander English and Chinese keys and placeholder sets match', async () => {
  const dictionary = async locale => (await import(await moduleUrl('i18n/commander/' + locale + '.ts'))).default;
  const en = await dictionary('en'), zh = await dictionary('zh-CN');
  const placeholders = text => new Set(text.match(/\{\w+\}/g));
  assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort());
  for (const key of Object.keys(en)) assert.deepEqual(placeholders(en[key]), placeholders(zh[key]), key);
});
