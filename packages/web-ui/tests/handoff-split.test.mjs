import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, fleetSeatsUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

const hUrl = await moduleUrl('splitHelpers.ts');
const {
  clampExtraPanes, clampSplitPanes, eligibleHostNodes, filterPaneEvents, formatPatchSummary,
  HANDOFF_MAX_ITEMS, HANDOFF_MAX_ITEM_CHARS, HANDOFF_MAX_NEXT_CHARS, handoffErrorKey, isSplitDiffValid,
  makeRaceTaskId, matchesPaneEvent, maxSplitColumns, migrateDiffSessions, parseHandoffLines, resolveRedirectThread,
  sliceCodePoints, summarizeFanoutResults,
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

test('handoff lines and next_step truncate by Unicode code points without splitting surrogate pairs', () => {
  const emoji = '\u{1F680}';
  const fits = 'a'.repeat(HANDOFF_MAX_ITEM_CHARS - 1) + emoji;
  assert.equal(fits.length, HANDOFF_MAX_ITEM_CHARS + 1);
  assert.deepEqual(parseHandoffLines(fits), [fits]);
  const overflow = 'a'.repeat(HANDOFF_MAX_ITEM_CHARS) + emoji;
  const [trimmed] = parseHandoffLines(overflow);
  assert.equal(trimmed, 'a'.repeat(HANDOFF_MAX_ITEM_CHARS));
  assert.doesNotMatch(trimmed, /[\uD800-\uDFFF]/);
  const nextFits = 'b'.repeat(HANDOFF_MAX_NEXT_CHARS - 1) + emoji;
  assert.equal(sliceCodePoints(nextFits, HANDOFF_MAX_NEXT_CHARS), nextFits);
  const nextTrimmed = sliceCodePoints('b'.repeat(HANDOFF_MAX_NEXT_CHARS) + emoji, HANDOFF_MAX_NEXT_CHARS);
  assert.equal(nextTrimmed, 'b'.repeat(HANDOFF_MAX_NEXT_CHARS));
  assert.doesNotMatch(nextTrimmed, /[\uD800-\uDFFF]/);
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
    host('local', { transport: 'loopback', online: undefined }), host('localOff', { transport: 'loopback', online: false }),
    host('self', { online: undefined }), host('off', { online: false })];
  const ids = self => eligibleHostNodes(rows, self).map(n => n.id);
  assert.deepEqual(ids(), ['remote', 'legacy', 'local']);
  assert.deepEqual(ids('self'), ['remote', 'legacy', 'local', 'self']);
  assert.deepEqual(ids('off'), ids());
  assert.deepEqual(ids('localOff'), ids());
});

test('handoff errors distinguish prepare vs apply limits and repo mismatch wording', () => {
  assert.equal(handoffErrorKey(413, undefined, 'prepare'), 'handoffErrPrepareTooLarge');
  assert.equal(handoffErrorKey(413, 'payload_too_large', 'prepare'), 'handoffErrPrepareTooLarge');
  assert.equal(handoffErrorKey(413, 'patch_too_large', 'prepare'), 'handoffErrTooLarge');
  assert.equal(handoffErrorKey(413, 'git_output_limit', 'prepare'), 'handoffErrTooLarge');
  assert.equal(handoffErrorKey(413, 'git_output_limit', 'apply'), 'handoffErrTooLarge');
  assert.equal(handoffErrorKey(413, undefined, 'apply'), 'handoffErrTooLarge');
  assert.equal(handoffErrorKey(409, 'repo_ref_mismatch', 'prepare'), 'handoffErrPrepareMismatch');
  assert.equal(handoffErrorKey(409, 'repo_ref_mismatch', 'apply'), 'handoffErrRepoMismatch');
  assert.match(handoffErrorMessage(new ApiError(413, 'x', 'payload_too_large'), 'prepare'), /256 KiB/);
  assert.match(handoffErrorMessage(new ApiError(413, 'x', 'git_output_limit'), 'prepare'), /16 MiB/);
  assert.match(handoffErrorMessage(new ApiError(413, 'x', 'payload_too_large'), 'apply'), /16 MiB/);
  assert.equal(handoffErrorMessage(new ApiError(409, 'x', 'repo_ref_mismatch'), 'prepare'), i18n.lookup('handoffErrPrepareMismatch'));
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
    const unmount = () => {
      for (const item of state) {
        if (item && typeof item === 'object' && 'cleanup' in item) { item.cleanup?.(); item.cleanup = undefined; }
      }
    };
    ctx.after(unmount);
    const run = () => { slots = state; index = 0; return render(); };
    run.unmount = unmount;
    return run;
  }
  export function useState(initial) {
    const i = index++, state = slots;
    if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial;
    return [state[i], next => { state[i] = typeof next === 'function' ? next(state[i]) : next; }];
  }
  export const useRef = current => useState({ current })[0];
  export function useMemo(create, deps) {
    const i = index++, old = slots[i];
    if (!old || !deps || deps.some((d, j) => d !== old.deps[j])) slots[i] = { deps, value: create() };
    return slots[i].value;
  }
  export const useCallback = (fn, deps) => useMemo(() => fn, deps);
  export function useEffect(fn, deps) {
    const i = index, prev = slots[i];
    useMemo(() => { prev?.cleanup?.(); return fn(); }, deps);
    slots[i].cleanup = slots[i].value;
  }
  export const useLayoutEffect = useEffect;
`);
const { fixture } = await import(hooks);
const opsUrl = await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl });
const uiUrl = data('export const Modal = "dialog", Notice = "notice";');
const stateUrl = data(`
  export const refreshMeshAfterWrite = async () => {};
  const blank = { approvals: [], artifacts: [], revision: 0 };
  const defaultNodes = () => [{ id: 'desk', name: 'Desk', online: true, adapters: ['codex', 'other', 'third'].map(id => ({ id })) }];
  const state = {
    tab: 'commander', epoch: 1, demo: false, recovery: 0, pendingApprovals: 0, extensions: [],
    selection: { node: 'desk', adapter: 'codex', workspace: '', thread: '' },
    nodes: defaultNodes(), threads: new Map(), busy: new Map(), running: new Map(),
  };
  export const log = { receipts: [], controls: [], refreshes: [], busy: [], selections: [] };
  export let hooks = {};
  export function resetState(overrides = {}) {
    state.tab = 'commander'; state.epoch = 1; state.demo = false; state.recovery = 0;
    state.pendingApprovals = 0; state.extensions = [];
    state.selection = { node: 'desk', adapter: 'codex', workspace: '', thread: '' };
    state.nodes = defaultNodes(); state.threads = new Map(); state.busy = new Map(); state.running = new Map();
    Object.assign(state, overrides);
    log.receipts.length = 0; log.controls.length = 0; log.refreshes.length = 0; log.busy.length = 0; log.selections.length = 0;
    hooks = {};
  }
  export const getState = () => state;
  export const useStore = select => select(state);
  export const nodeIsOnline = n => n.online !== false;
  export const selectCommander = next => {
    log.selections.push(next);
    state.selection = { ...state.selection, ...next };
  };
  export const saveDetail = () => {};
  export const beginWrite = () => () => {};
  export const eventVersion = () => 1;
  export const threadKey = (target, id) => JSON.stringify([target.node, target.adapter, id]);
  export const getThreadState = (s, key) => s.threads.get(key) ?? blank;
  export const observedRunning = (s, key) => Boolean(s.running.get(key));
  export const getListRevision = () => 0;
  export const getCommanderBusy = (s, target) => s.busy.get(JSON.stringify([target.node, target.adapter]));
  export const setCommanderBusy = (epoch, target, kind) => {
    log.busy.push([epoch, target, kind]);
    if (epoch !== state.epoch) return;
    const k = JSON.stringify([target.node, target.adapter]);
    if (kind) state.busy.set(k, kind); else state.busy.delete(k);
  };
  export const saveReceipt = (target, receipt, prompt, requestId, readAt) => {
    log.receipts.push({ target, receipt, prompt, requestId, readAt });
    return receipt.thread_id;
  };
  export const observeThreadList = () => {};
  export const dismissApproval = () => {};
  export const controlSelectedTurn = async (target, id, action, text) => {
    log.controls.push({ target, id, action, text });
    if (hooks.control) return hooks.control(target, id, action, text);
  };
  export const refreshThread = async (target, id, epoch) => {
    log.refreshes.push({ target, id, epoch });
    const recovery = state.recovery;
    const result = await hooks.refresh?.(target, id, epoch);
    if (result !== undefined) return result;
    if (state.epoch !== epoch || state.recovery !== recovery) return;
    const row = state.threads.get(threadKey(target, id));
    if (row?.detail) {
      row.detailVersion = (row.detailVersion ?? 0) + 1;
      return row.detail;
    }
  };
`);
const mockState = await import(stateUrl);
const worktreeUrl = await moduleUrl('views/WorktreeBadge.tsx', {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/hooks': hooks,
  '../api': apiUrl, '../commanderOpsApi': opsUrl, '../ui': uiUrl,
});
const { WorktreeBadge, useRepository, isolationHint } = await import(worktreeUrl);
const deps = {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/hooks': hooks,
  '../api': apiUrl, '../types': typesUrl, '../handoffApi': handoffUrl,
  '../commanderOpsApi': opsUrl, '../ui': uiUrl, '../state': stateUrl,
};
const { default: HandoffModal } = await import(await moduleUrl('views/HandoffModal.tsx', deps));
const { default: FanoutModal } = await import(await moduleUrl('views/FanoutModal.tsx', deps));
const splitDeps = {
  ...deps, '../splitHelpers': hUrl, './WorktreeBadge': worktreeUrl,
  '../icons': data('export const Square = "i", X = "i";'),
  '../IconsExtra': data('export const ArrowLeftRight="i";'),
  '../openIcons': data('export const ArrowUp="i",FolderKanban="i",RefreshCw="i";'),
  '../ReplyArtifacts': data('export const Artifacts = "div", useArtifactPreview = () => ({ open: () => {}, close: () => {}, modal: null });'),
  './MessageBlocks': data('export const checkpointSeq = () => undefined, finalProjection = () => false, MessageBlocks = "div", splitHistory = (m = []) => ({ earlier: [], tail: m }), turnMessages = t => t;'),
};
const { default: SplitAgentPane } = await import(await moduleUrl('views/SplitAgentPane.tsx', splitDeps));
const gitActionsUrl = await moduleUrl('gitActionsApi.ts', { './api': apiUrl });
const { RaceBar } = await import(await moduleUrl('views/SplitAgentPane.tsx', deps, source =>
  source.slice(0, source.indexOf('type ApprovalViewProps')).replace("import('../gitActionsApi')", `import(${JSON.stringify(gitActionsUrl)})`)));
const nodes = v => Array.isArray(v) ? v.flatMap(nodes) : v?.props ? [v, ...nodes(v.props.children)] : [];
const find = (v, type) => nodes(v).filter(n => n.type === type).map(n => n.props);
const button = (v, key, params) => {
  const item = find(v, 'button').find(b => b.children === i18n.t(key, params));
  assert.ok(item, 'missing button: ' + key);
  return item;
};
const submit = async v => {
  find(v, 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
};
const failure = (status, error, data) => Response.json({ error, ...data }, { status });

async function openHandoff(ctx, respond) {
  mockState.resetState();
  const completed = [];
  const calls = mockApi(ctx, path => path === prepare ? { handoff, patch: null, warnings: [] } : respond());
  const view = fixture(ctx, () => HandoffModal({ source: { ...pane, paneId: 'p' }, epoch: 1, onComplete: r => completed.push(r) }));
  view();
  await setImmediate();
  return { view, calls, completed };
}

test('handoff defaults to isolated with patch, restores redacted text, allows explicit re-prepare and auto-prepares on stale confirm', async ctx => {
  const { view, calls, completed } = await openHandoff(ctx, () => ({ workspace_id: 'child', thread_id: 'new' }));
  assert.deepEqual(find(view(), 'input').map(i => i.checked), [true, true]);
  assert.equal(calls.find(([path]) => path === prepare)[2].include_patch, true);
  const redacted = ['safe\nfiltered', 'redacted step', 'redacted question', 'redacted constraint'];
  for (const i of redacted.keys()) {
    const fields = find(view(), 'textarea');
    assert.deepEqual(fields.map(f => f.value), redacted);
    assert.equal(button(view(), 'handoffConfirm').disabled, false);
    fields[i].onInput({ currentTarget: { value: 'edited' } });
    assert.equal(button(view(), 'handoffConfirm').disabled, false);
    button(view(), 'handoffRePrepare').onClick();
    await setImmediate();
  }
  assert.equal(calls.filter(([path]) => path === prepare).length, 5);
  assert.equal(calls.some(([path]) => path === apply), false);
  // Editing and clicking confirm directly auto-prepares then applies in one step
  find(view(), 'textarea')[1].onInput({ currentTarget: { value: 'direct step' } });
  await submit(view());
  await setImmediate();
  assert.equal(calls.filter(([path]) => path === prepare).length, 6);
  assert.equal(calls.filter(([path]) => path === apply).length, 1);
  assert.equal(completed.length, 1);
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

test('handoff clears workspaces on target switch, blocks while wsLoading, resets mismatch on useWorktree toggle and deduplicates double submit', async ctx => {
  mockState.resetState();
  let resolveThirdWs, resolveApply;
  const calls = [];
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { origin: 'http://localhost' } });
  ctx.after(() => { saved ? Object.defineProperty(globalThis, 'location', saved) : delete globalThis.location; mockState.resetState(); });
  let applyCount = 0;
  ctx.mock.method(globalThis, 'fetch', async (path, init) => {
    const body = init.body && JSON.parse(init.body);
    calls.push([path, init.method ?? 'GET', body]);
    if (path === prepare) return Response.json({ handoff, patch: null, warnings: [] });
    if (path.includes('/other/workspaces')) return Response.json([{ id: 'ws-shared', name: 'Shared' }]);
    if (path.includes('/third/workspaces')) return new Promise(r => { resolveThirdWs = r; });
    if (path === apply) {
      applyCount++;
      if (applyCount === 1) return failure(409, 'repo_ref_mismatch');
      return new Promise(r => { resolveApply = r; });
    }
    return Response.json({ ok: true });
  });
  let handler = () => assert.fail('stale onComplete should not run');
  const completed = [];
  const view = fixture(ctx, () => HandoffModal({ source: { ...pane, paneId: 'p', workspaceId: 'ws-shared' }, epoch: 1, close: () => {}, onComplete: handler }));
  view();
  await setImmediate();
  assert.equal(button(view(), 'handoffConfirm').disabled, false);
  // Trigger mismatch on 'other', check consent, then switch adapter to 'third' while workspaces stay pending.
  await submit(view());
  find(view(), 'input')[2].onChange({ currentTarget: { checked: true } });
  // Uncheck useWorktree -> mismatch & consent must reset immediately.
  assert.equal(find(view(), 'input')[0].disabled, false);
  find(view(), 'input')[0].onChange({ currentTarget: { checked: false } });
  assert.equal(find(view(), 'input').length, 2);
  assert.equal(find(view(), 'input')[0].checked, false);
  // Switch adapter to 'third': old workspace cleared and confirm stays blocked until 'third' workspaces resolve.
  find(view(), 'select')[1].onChange({ currentTarget: { value: 'third' } });
  assert.equal(button(view(), 'handoffConfirm').disabled, true);
  await submit(view());
  assert.equal(calls.filter(([p]) => p === apply).length, 1);
  resolveThirdWs(Response.json([{ id: 'ws-third', name: 'Third' }]));
  await setImmediate();
  assert.equal(button(view(), 'handoffConfirm').disabled, false);
  // Replace onComplete before submit resolves and issue two synchronous submits (S4 lock).
  const form = find(view(), 'form')[0];
  form.onSubmit({ preventDefault() {} });
  form.onSubmit({ preventDefault() {} });
  assert.equal(calls.filter(([p]) => p === apply).length, 2);
  const secondBody = calls.filter(([p]) => p === apply)[1][2];
  assert.equal(secondBody.workspace_id, 'ws-third');
  assert.equal(secondBody.use_worktree, true);
  assert.equal('allow_base_mismatch' in secondBody, false);
  handler = result => completed.push(result);
  view();
  resolveApply(Response.json({ workspace_id: 'ws-third-out', thread_id: 't-new', warnings: [] }));
  await setImmediate();
  assert.deepEqual(completed, [{ paneId: 'p', nodeId: 'desk', adapterId: 'third', workspaceId: 'ws-third-out', threadId: 't-new', warnings: [] }]);
});

test('handoff only allows reuse of the same known workspace on the same node and restores isolation on 409', async ctx => {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  mockState.getState().nodes.push({ id: 'lab', name: 'Lab', online: true, adapters: [{ id: 'codex' }] });
  const calls = mockApi(ctx, (path, body) => {
    if (path === prepare) return { handoff, patch: null, warnings: [] };
    return body.use_worktree ? { workspace_id: 'child', thread_id: 'new' } : failure(409, 'worktree_isolation_required');
  });
  for (const [targetNode, workspaceId, locked] of [
    ['lab', 'base', true], ['desk', 'different', true], ['desk', undefined, true], ['desk', 'base', false],
  ]) {
    const source = { ...pane, paneId: 'p', workspaceId };
    const view = fixture(ctx, () => HandoffModal({ source, epoch: 1, close: () => {}, onComplete: () => {} }));
    view();
    await setImmediate();
    if (targetNode !== source.nodeId) {
      find(view(), 'select')[0].onChange({ currentTarget: { value: targetNode } });
      view();
      await setImmediate();
    }
    const checkbox = find(view(), 'input')[0];
    assert.equal(checkbox.disabled, locked);
    assert.equal(checkbox.checked, true);
    assert.equal(find(view(), 'small').some(s => s.children === i18n.t('handoffWorktreeRequiredHint')), locked);
    checkbox.onChange({ currentTarget: { checked: false } });
    assert.equal(find(view(), 'input')[0].checked, locked);
    await submit(view());
    const [path, , body] = calls.at(-1);
    assert.equal(path, apply);
    assert.equal(body.target_node_id, targetNode);
    assert.equal(body.workspace_id, 'base');
    assert.equal(body.use_worktree, locked);
    if (!locked) {
      assert.equal(find(view(), 'notice')[0].children, i18n.t('handoffErrWorktreeRequired'));
      assert.equal(find(view(), 'input')[0].checked, true);
    }
    view.unmount();
  }
});

test('fan-out blocks offline selected targets, deduplicates submit, and stops across unmount or epoch change', async ctx => {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  const pendingTrees = [], pendingTurns = [];
  const calls = mockApi(ctx, path => {
    if (path.endsWith('/worktrees')) return new Promise(r => pendingTrees.push(r));
    if (path.endsWith('/turns')) return new Promise(r => pendingTurns.push(r));
    return { ok: true };
  });
  const launched = [];
  let epoch = 1;
  const view = fixture(ctx, () => FanoutModal({ sourceNodeId: 'desk', sourceWorkspaceId: 'base', epoch, maxCols: 3,
    onLaunched: panes => launched.push(...panes), close: () => {} }));
  const checks = find(view(), 'input');
  checks[0].onChange();
  checks[1].onChange();
  find(view(), 'textarea')[0].onInput({ currentTarget: { value: 'race' } });
  await setImmediate();
  const setAdapterOnline = (id, online) => {
    const s = mockState.getState();
    s.nodes = s.nodes.map(n => ({ ...n, adapters: n.adapters.map(a => (a.id === id ? { ...a, online } : a)) }));
  };
  assert.equal(button(view(), 'fanoutLaunch', { count: 2 }).disabled, false);
  // Mark 'other' offline while still checked -> blocked with warning, checkbox stays enabled to uncheck.
  setAdapterOnline('other', false);
  assert.equal(button(view(), 'fanoutLaunch', { count: 2 }).disabled, true);
  assert.equal(find(view(), 'input')[1].disabled, false);
  await submit(view());
  assert.equal(calls.filter(([p]) => p.endsWith('/worktrees')).length, 0);
  // Dropping onlineCount to 1 (third also offline) hides quota/list and keeps launch disabled.
  setAdapterOnline('third', false);
  assert.equal(button(view(), 'fanoutLaunch', { count: 2 }).disabled, true);
  assert.ok(find(view(), 'notice').some(n => n.children === i18n.t('fanoutNoTargets')));
  // Bring targets back online, then flip 'other' offline in store WITHOUT re-rendering (stale-closure submit re-check).
  setAdapterOnline('other', true);
  setAdapterOnline('third', true);
  const readyForm = find(view(), 'form')[0];
  setAdapterOnline('other', false);
  readyForm.onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.equal(calls.filter(([p]) => p.endsWith('/worktrees')).length, 0);
  // Restore online, launch twice synchronously (S4), then bump epoch before worktree resolves.
  setAdapterOnline('other', true);
  const form = find(view(), 'form')[0];
  form.onSubmit({ preventDefault() {} });
  form.onSubmit({ preventDefault() {} });
  assert.equal(pendingTrees.length, 2);
  // Resolve first tree and bump epoch before turn resolves -> second tree skips startTurn, first skips saveReceipt.
  pendingTrees[0](Response.json({ task_id: calls.find(([p]) => p.endsWith('/worktrees'))[2].task_id, workspace_id: 'w1', branch: 'hyperade/' + calls.find(([p]) => p.endsWith('/worktrees'))[2].task_id }));
  await setImmediate();
  assert.equal(pendingTurns.length, 1);
  epoch = 2;
  mockState.getState().epoch = 2;
  pendingTrees[1](Response.json({ task_id: calls.filter(([p]) => p.endsWith('/worktrees'))[1][2].task_id, workspace_id: 'w2', branch: 'hyperade/' + calls.filter(([p]) => p.endsWith('/worktrees'))[1][2].task_id }));
  pendingTurns[0](Response.json({ thread_id: 'late-thread' }));
  await setImmediate();
  assert.equal(calls.filter(([p]) => p.endsWith('/turns')).length, 1);
  assert.equal(mockState.log.receipts.length, 0);
  assert.equal(launched.length, 0);
});

test('fan-out actually stops on view.unmount() mid-request even when epoch stays unchanged', async ctx => {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  const pendingTrees = [], pendingTurns = [];
  const calls = mockApi(ctx, path => {
    if (path.endsWith('/worktrees')) return new Promise(r => pendingTrees.push(r));
    if (path.endsWith('/turns')) return new Promise(r => pendingTurns.push(r));
    return { ok: true };
  });
  let launched = 0, closed = 0;
  const view = fixture(ctx, () => FanoutModal({
    sourceNodeId: 'desk', sourceWorkspaceId: 'base', epoch: 1, maxCols: 3,
    onLaunched: () => launched++, close: () => closed++,
  }));
  const checks = find(view(), 'input');
  checks[0].onChange();
  checks[1].onChange();
  find(view(), 'textarea')[0].onInput({ currentTarget: { value: 'race unmount' } });
  await setImmediate();
  find(view(), 'form')[0].onSubmit({ preventDefault() {} });
  assert.equal(pendingTrees.length, 2);
  const firstTask = calls.filter(([p]) => p.endsWith('/worktrees'))[0][2].task_id;
  const secondTask = calls.filter(([p]) => p.endsWith('/worktrees'))[1][2].task_id;
  pendingTrees[0](Response.json({ task_id: firstTask, workspace_id: 'w1', branch: 'hyperade/' + firstTask }));
  await setImmediate();
  assert.equal(pendingTurns.length, 1);
  // Real unmount with epoch staying 1 in both prop and store.
  view.unmount();
  pendingTrees[1](Response.json({ task_id: secondTask, workspace_id: 'w2', branch: 'hyperade/' + secondTask }));
  pendingTurns[0](Response.json({ thread_id: 'late-after-unmount' }));
  await setImmediate();
  assert.equal(calls.filter(([p]) => p.endsWith('/turns')).length, 1);
  assert.equal(mockState.log.receipts.length, 0);
  assert.equal(launched, 0);
  assert.equal(closed, 0);
});

const agent = '/api/nodes/desk/agents/';
test('fan-out warns about quota, keeps the successful pane and rolls back only a definite 4xx without force', async ctx => {
  mockState.resetState();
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
  mockState.resetState();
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

test('Merge Winner resolves the true primary checkout branch from readWorktrees instead of parentWorkspaceId', async ctx => {
  mockState.resetState();
  const errors = [];
  let rows = [
    { path: '/repo', branch: 'main', is_hyperade: false, task_id: null },
    { path: '/wt/base-task', branch: 'hyperade/base-task', is_hyperade: true, task_id: 'base-task' },
    { path: '/wt/race-1-1', branch: 'hyperade/race-1-1', is_hyperade: true, task_id: 'race-1-1' },
  ];
  const calls = mockApi(ctx, path => path.includes('/worktrees?') ? rows : { ok: true });
  const view = fixture(ctx, () => RaceBar({
    target: { node: 'desk', adapter: 'codex' }, workspaceId: 'child-ws', epoch: 1,
    raceMeta: { parentWorkspaceId: 'linked-base-ws', taskId: 'race-1-1', branch: 'hyperade/race-1-1' },
    onError: msg => errors.push(msg), onNotice: () => {}, onDiff: () => {}, onCleaned: () => {},
  }));
  button(view(), 'raceMerge').onClick();
  await setImmediate();
  assert.equal(calls[0][0], agent + 'codex/worktrees?workspace_id=child-ws');
  const dialog = find(view(), 'dialog')[0].children;
  assert.equal(find(dialog, 'p')[0].children, i18n.t('diffMergeConfirm', { branch: 'hyperade/race-1-1', target: 'main' }));
  // Detached primary checkout must fail closed with diffNoPrimary.
  rows = [{ path: '/repo', branch: null, is_hyperade: false, task_id: null }];
  button(dialog, 'cancel').onClick();
  button(view(), 'raceMerge').onClick();
  await setImmediate();
  assert.deepEqual(errors, [i18n.t('diffNoPrimary')]);
});

test('Merge Winner keeps dirty, empty and unconfirmed merges open and reports only a successful merge', async ctx => {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  const notices = [];
  let reply;
  mockApi(ctx, path => path.includes('/worktrees?') ? [{ branch: 'main' }] : reply);
  const view = fixture(ctx, () => RaceBar({
    target: { node: 'desk', adapter: 'codex' }, workspaceId: 'child', epoch: 1,
    raceMeta: { parentWorkspaceId: 'base', taskId: 'task', branch: 'hyperade/task' },
    onError: assert.fail, onNotice: msg => notices.push(msg),
  }));
  const dialog = () => find(view(), 'dialog')[0].children;
  button(view(), 'raceMerge').onClick();
  await setImmediate();
  for (const [result, error, paths = []] of [
    [failure(409, 'source_worktree_dirty', { dirty_paths: ['a.ts'] }), 'raceMergeSourceDirty', ['a.ts']],
    [failure(409, 'nothing_to_merge'), 'raceNothingToMerge'],
    [{ ok: true, merged: false }, 'diffAck'],
    [{ ok: true, already_up_to_date: true }, 'raceNothingToMerge'],
  ]) {
    reply = result;
    button(dialog(), 'raceMerge').onClick();
    await setImmediate();
    assert.equal(find(view(), 'dialog').length, 1);
    assert.equal(find(dialog(), 'notice')[0].children, i18n.t(error));
    assert.deepEqual(find(dialog(), 'pre').map(p => p.children), paths);
    assert.deepEqual(notices, []);
  }
  reply = { ok: true, head: 'abc' };
  button(dialog(), 'raceMerge').onClick();
  await setImmediate();
  assert.equal(find(view(), 'dialog').length, 0);
  assert.deepEqual(notices, [i18n.t('raceMerged', { branch: 'hyperade/task', target: 'main' })]);
});

test('WorktreeBadge disables force-delete for race-* worktrees even after dirty 409', async ctx => {
  const paths = Array.from({ length: 60 }, (_, i) => 'f-' + i);
  const calls = mockApi(ctx, () => failure(409, 'dirty_worktree', { dirty_paths: paths }));
  const raceTree = { task_id: 'race-abcd-1', branch: 'hyperade/race-abcd-1' };
  const view = fixture(ctx, () => WorktreeBadge({
    target: { node: 'desk', adapter: 'codex' }, workspace: 'base', tree: raceTree,
    disabled: false, busy: false, run: job => { void job(); }, removed: assert.fail,
  }));
  button(view(), 'cleanTree').onClick();
  button(find(view(), 'dialog')[0].children, 'cleanTree').onClick();
  await setImmediate();
  assert.deepEqual(calls, [[agent + 'codex/worktrees/race-abcd-1?workspace_id=base', 'DELETE', undefined]]);
  const dialog = find(view(), 'dialog')[0].children;
  assert.equal(find(dialog, 'pre')[0].children.split('\n').length, 50);
  assert.deepEqual(find(dialog, 'button').map(b => b.children), [i18n.t('close')]);
});

test('SplitAgentPane avoids nodes[0] fallback, invalidates stale target data, honors isolation and captures immutable send context', async ctx => {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  const roster = [
    { id: 'desk', name: 'Desk', online: true, adapters: [{ id: 'codex', capabilities: { steer: true } }, { id: 'other', steer_mode: 'restart', capabilities: { steer: true } }] },
    { id: 'lab', name: 'Lab', online: true, adapters: [{ id: 'codex' }] },
  ];
  mockState.getState().nodes = roster;
  let resolveTurn, resolveOtherWs, serial = 0;
  ctx.mock.method(crypto, 'getRandomValues', bytes => bytes.fill(++serial));
  const calls = [];
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { origin: 'http://localhost' } });
  ctx.after(() => { saved ? Object.defineProperty(globalThis, 'location', saved) : delete globalThis.location; });
  ctx.mock.method(globalThis, 'fetch', async (path, init) => {
    const body = init.body && JSON.parse(init.body);
    calls.push([path, init.method ?? 'GET', body]);
    if (path.includes('/desk/agents/other/workspaces')) return new Promise(r => { resolveOtherWs = r; });
    if (path.includes('/workspaces')) return Response.json([{ id: 'repo-a', name: 'RepoA' }]);
    if (path.includes('/threads')) return Response.json({ threads: [{ id: 't1', title: 'One' }] });
    if (path.includes('/health')) return Response.json({ online: true, capabilities: { steer: true } });
    if (path.includes('/git/summary')) return Response.json({ git_available: true, is_git_repo: true, branch: 'main' });
    if (path.endsWith('/worktrees')) return Response.json({ task_id: body.task_id, workspace_id: 'wt-1', branch: 'hyperade/' + body.task_id, workspace: { id: 'wt-1', name: 'wt' } });
    if (path.endsWith('/turns')) return new Promise(r => { resolveTurn = r; });
    return Response.json({ ok: true });
  });
  let currentNodes = roster, isolated = true;
  let currentPane = { paneId: 'p1', nodeId: 'desk', adapterId: 'codex', threadId: '', workspaceId: '' };
  const changes = [], sendingEvents = [], locals = [];
  const view = fixture(ctx, () => SplitAgentPane({
    pane: currentPane, epoch: 1, focused: true, canClose: true, nodes: currentNodes, demo: false, isolated,
    ApprovalView: 'div', onFocus: () => {}, onClose: () => {}, onOpenDiff: () => {}, onNotice: () => {}, onOpenHandoff: () => {},
    onSetIsolated: v => { isolated = v; },
    onChange: (patch, expected) => changes.push({ patch, expected }),
    onSendingChange: v => sendingEvents.push(v),
    onLocalChange: v => locals.push(v),
  }));
  view();
  await setImmediate();
  view();
  await setImmediate();
  // #5: isolated=true creates a worktree before startTurn.
  find(view(), 'textarea')[0].onInput({ currentTarget: { value: 'hello isolated' } });
  assert.equal(locals.at(-1).draft, 'hello isolated');
  find(view(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.equal(calls.some(([p]) => p.endsWith('/desk/agents/codex/worktrees')), true);
  assert.equal(sendingEvents.at(-1), true);
  assert.ok(resolveTurn);
  // #2 & #3: switch pane to 'other' while turn is in flight and 'other' workspaces are pending.
  currentPane = { paneId: 'p1', nodeId: 'desk', adapterId: 'other', threadId: '', workspaceId: '' };
  const switched = view();
  assert.equal(find(switched, 'select')[3].disabled, true);
  assert.equal(find(switched, 'select')[2].disabled, true);
  // Resolve original turn -> receipt saved under original target 'codex', no crash, no stale pane update.
  resolveTurn(Response.json({ thread_id: 't-new' }));
  await setImmediate();
  assert.equal(mockState.log.receipts.length, 1);
  assert.deepEqual(mockState.log.receipts[0].target, { node: 'desk', adapter: 'codex' });
  assert.equal(changes.length, 0);
  // Resolve 'other' workspaces -> picker unlocks.
  resolveOtherWs(Response.json([{ id: 'repo-b', name: 'RepoB' }]));
  await setImmediate();
  // S3: restart steer_mode hint appears when running.
  currentPane = { paneId: 'p1', nodeId: 'desk', adapterId: 'other', threadId: 't-run', workspaceId: 'repo-b' };
  const runKey = mockState.threadKey({ node: 'desk', adapter: 'other' }, 't-run');
  mockState.getState().running.set(runKey, true);
  mockState.getState().threads.set(runKey, { approvals: [], artifacts: [], revision: 1, detail: { id: 't-run', messages: [], turn_seq: 5, workspace_id: 'repo-b' } });
  const runningView = view();
  await setImmediate();
  assert.equal(find(runningView, 'textarea')[0]['aria-describedby'], 'steer-restart-hint-p1');
  // S2: steer succeeds while refresh fails -> draft cleared, splitSteerSent notice shown, detailError set, no actionError; retry clears detailError.
  mockState.hooks.refresh = async () => { throw new Error('boom'); };
  find(view(), 'textarea')[0].onInput({ currentTarget: { value: 'nudge' } });
  find(view(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  const afterSteer = view();
  assert.equal(find(afterSteer, 'textarea')[0].value, '');
  const statuses = find(afterSteer, 'span').filter(s => s.role === 'status').map(s => s.children);
  const alerts = find(afterSteer, 'span').filter(s => s.role === 'alert').map(s => s.children);
  assert.ok(statuses.includes(i18n.t('splitSteerSent')));
  assert.ok(alerts.some(a => String(a).includes('boom')));
  assert.equal(alerts.length, 1);
  // Retry refresh succeeds -> detailError cleared.
  mockState.hooks.refresh = async () => {};
  find(afterSteer, 'button').find(b => b['aria-label'] === i18n.t('retry')).onClick();
  view();
  await setImmediate();
  assert.equal(find(view(), 'span').filter(s => s.role === 'alert').length, 0);
  // #7: 409 stale_turn_seq on stop triggers refreshThread.
  const beforeRefreshes = mockState.log.refreshes.length;
  mockState.hooks.control = async () => { throw new ApiError(409, 'stale', 'stale_turn_seq'); };
  find(view(), 'button').find(b => b['aria-label'] === i18n.t('stopTurn')).onClick();
  await setImmediate();
  assert.equal(mockState.log.refreshes.length, beforeRefreshes + 1);
  // #1: remove node 'desk' -> no fallback to 'lab', shows splitTargetUnavailable and blocks reads/writes.
  const callCountBeforeDrop = calls.length;
  currentNodes = [roster[1]];
  const missingView = view();
  await setImmediate();
  assert.equal(calls.length, callCountBeforeDrop);
  assert.ok(find(missingView, 'p').some(p => p.children === i18n.t('splitTargetUnavailable')));
  assert.equal(find(missingView, 'button').find(b => b.type === 'submit').disabled, true);
});

test('isSplitDiffValid and resolveRedirectThread enforce pane binding and redirect chains', () => {
  const extras = [{ paneId: 'p1', nodeId: 'desk', adapterId: 'codex', threadId: 't1', workspaceId: 'w1' }];
  const diff = { paneId: 'p1', epoch: 1, nodeId: 'desk', adapterId: 'codex', threadId: 't1', workspaceId: 'w1' };
  assert.equal(isSplitDiffValid(diff, extras, 1, 'w1'), true);
  assert.equal(isSplitDiffValid(diff, [], 1, 'w1'), false);
  assert.equal(isSplitDiffValid(diff, extras, 2, 'w1'), false);
  assert.equal(isSplitDiffValid(diff, [{ ...extras[0], threadId: 't2' }], 1, 'w1'), false);
  assert.equal(isSplitDiffValid(diff, extras, 1, 'w2'), false);
  assert.equal(isSplitDiffValid(diff, extras, 1, ''), false);
  const redirects = new Map([['tmp', 'mid'], ['mid', 'real'], ['loopA', 'loopB'], ['loopB', 'loopA']]);
  const lookup = (_n, _a, id) => redirects.get(id);
  assert.equal(resolveRedirectThread({ node: 'desk', adapter: 'codex' }, 'tmp', lookup), 'real');
  assert.equal(resolveRedirectThread({ node: 'desk', adapter: 'codex' }, 'loopA', lookup), 'loopA');
  assert.equal(resolveRedirectThread({ node: 'desk', adapter: 'codex' }, 'none', lookup), 'none');
});

test('Commander preserves sibling panes on promotion, guards busy sidebar pick and splitDiff writes, and tracks primaryRace redirects', async () => {
  const view = await read('views/CommanderView.tsx');
  assert.match(view, /<AgentPane key=\{epoch\}/);
  assert.match(view, /promotedState\?\.|promotedState\.draft/);
  assert.match(view, /allowForce=\{!primaryRaceMeta\}/);
  assert.match(view, /isPaneSending\(currentExtra\.paneId\)/);
  assert.match(view, /!isSplitDiffCurrent\(snap\)/);
  assert.match(view, /isSplitPaneOffline\(snap\.paneId\)/);
  assert.match(view, /clampExtraPanes\(visibleExtrasRef\.current,\s*maxColsRef\.current\)/);
  assert.match(view, /primaryRaceRedirect = useStore/);
  assert.match(view, /canonicalThread\(latestState,/);
});

test('live redirects update just the pane thread, ignoring absent and self redirects', ctx => {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  mockFetch(ctx, path => path.endsWith('/workspaces') ? [] : { threads: [] });
  const changes = [], live = { approvals: [], artifacts: [], revision: 0 };
  const state = mockState.getState();
  state.threads.set(mockState.threadKey({ node: pane.nodeId, adapter: pane.adapterId }, pane.threadId), live);
  const render = fixture(ctx, () => SplitAgentPane({
    pane: { ...pane, paneId: 'p1', workspaceId: '' }, epoch: state.epoch, nodes: state.nodes,
    onChange: (patch, expected) => changes.push({ patch, expected }),
  }));
  render();
  live.redirect = pane.threadId;
  render();
  live.redirect = 'moved';
  render();
  render();
  assert.deepEqual(changes, [{ patch: { threadId: 'moved' }, expected: pane }]);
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

function patchGlobal(ctx, key, value) {
  const saved = Object.getOwnPropertyDescriptor(globalThis, key);
  Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  ctx.after(() => (saved ? Object.defineProperty(globalThis, key, saved) : delete globalThis[key]));
}

function mockFetch(ctx, handler) {
  const calls = [];
  patchGlobal(ctx, 'location', { origin: 'http://localhost', hash: '#commander' });
  ctx.mock.method(globalThis, 'fetch', async (path, init = {}) => {
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : init.body;
    calls.push([String(path), init.method ?? 'GET', body, init.signal]);
    const res = await handler(String(path), init.method ?? 'GET', body, init);
    return res instanceof Response ? res : Response.json(res ?? { ok: true });
  });
  return calls;
}

test('SplitAgentPane blocks missing explicit workspace without falling back to workspaces[0] or treeTask.source', async ctx => {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  const calls = mockFetch(ctx, path => {
    if (path.includes('/workspaces')) return [{ id: 'ws-only', name: 'Only' }];
    if (path.includes('/threads')) return { threads: [] };
    if (path.includes('/health')) return { online: true };
    if (path.includes('/git/summary')) return { git_available: true, is_git_repo: true, branch: 'main' };
    return { thread_id: 't-ok' };
  });
  const changes = [];
  let isolated = false;
  let currentPane = { paneId: 'p1', nodeId: 'desk', adapterId: 'codex', threadId: '', workspaceId: 'ws-gone' };
  const view = fixture(ctx, () => SplitAgentPane({
    pane: currentPane, epoch: 1, focused: true, canClose: true, nodes: mockState.getState().nodes, demo: false, isolated,
    initialLocal: { draft: 'keep for gone', treeTask: { id: 'tk', source: 'ws-only', targetKey: '["desk","codex"]' } },
    ApprovalView: 'div', onFocus: () => {}, onClose: () => {}, onOpenDiff: () => {}, onNotice: () => {}, onOpenHandoff: () => {},
    onSetIsolated: v => { isolated = v; }, onChange: p => changes.push(p),
  }));
  view();
  await setImmediate();
  const missing = view();
  assert.ok(find(missing, 'span').some(s => s.role === 'alert' && s.children === i18n.t('splitWorkspaceUnavailable')));
  assert.equal(find(missing, 'button').find(b => b.type === 'submit').disabled, true);
  assert.equal(find(missing, 'select')[3].value, '');
  await submit(missing);
  // Also check isolated=true never probes git/summary or creates a worktree on ws-only.
  isolated = true;
  const missingIso = view();
  await setImmediate();
  assert.equal(find(missingIso, 'button').find(b => b.type === 'submit').disabled, true);
  await submit(missingIso);
  assert.equal(calls.some(([p]) => p.includes('/git/summary') || p.endsWith('/worktrees') || p.endsWith('/turns')), false);
  // Picking the valid workspace clears the block and updates pane state.
  find(missingIso, 'select')[3].onChange({ currentTarget: { value: 'ws-only' } });
  assert.deepEqual(changes.at(-1), { workspaceId: 'ws-only' });
  currentPane = { ...currentPane, workspaceId: 'ws-only' };
  isolated = false;
  view();
  find(view(), 'textarea')[0].onInput({ currentTarget: { value: 'send valid' } });
  assert.equal(find(view(), 'button').find(b => b.type === 'submit').disabled, false);
  // Explicit empty workspaceId with single workspace still auto-picks ws-only.
  const autoView = fixture(ctx, () => SplitAgentPane({
    pane: { paneId: 'p2', nodeId: 'desk', adapterId: 'codex', threadId: '', workspaceId: '' },
    epoch: 1, focused: true, canClose: true, nodes: mockState.getState().nodes, demo: false, isolated: false,
    ApprovalView: 'div', onFocus: () => {}, onClose: () => {}, onOpenDiff: () => {}, onNotice: () => {}, onOpenHandoff: () => {},
    onSetIsolated: () => {}, onChange: () => {},
  }));
  autoView();
  await setImmediate();
  find(autoView(), 'textarea')[0].onInput({ currentTarget: { value: 'auto' } });
  await submit(autoView());
  assert.equal(calls.filter(([p]) => p.endsWith('/turns')).at(-1)[2].workspace_id, 'ws-only');
});

test('useRepository returns an error state and blocks isolation when readWorktrees fails on a hyperade/ branch', async ctx => {
  let failTrees = true, resolveTrees;
  mockFetch(ctx, path => {
    if (path.includes('/git/summary')) return { git_available: true, is_git_repo: true, branch: 'hyperade/t1' };
    if (path.includes('/worktrees?')) return new Promise((res, rej) => { resolveTrees = [res, rej]; });
    return {};
  });
  const target = { node: 'desk', adapter: 'codex' };
  const view = fixture(ctx, () => useRepository(target, 'ws-1', 0));
  view();
  await setImmediate();
  // While readWorktrees is still pending, repo must stay undefined (not ready).
  assert.equal(view()[0], undefined);
  assert.ok(resolveTrees);
  resolveTrees[0](failure(500, 'worktree_list_failed'));
  await setImmediate();
  const [failedRepo, retry] = view();
  assert.ok(failedRepo?.error);
  assert.equal(failedRepo.git, true);
  assert.ok(isolationHint('ws-1', failedRepo).length > 0);
  // Retrying when readWorktrees succeeds clears the error and populates tree.
  failTrees = false;
  retry();
  view();
  await setImmediate();
  assert.equal(failTrees, false);
  resolveTrees[0](Response.json([
    { path: '/repo', branch: 'main', is_hyperade: false, task_id: null },
    { path: '/repo-wt', branch: 'hyperade/t1', is_hyperade: true, task_id: 't1' },
  ]));
  await setImmediate();
  const [okRepo] = view();
  assert.equal(okRepo.error, undefined);
  assert.equal(okRepo.tree?.task_id, 't1');
  assert.equal(isolationHint('ws-1', okRepo), '');
});

test('RaceBar ignores stale readWorktrees(A) response after switching to target B', async ctx => {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  const pending = [];
  const errors = [];
  mockFetch(ctx, path => {
    if (path.includes('/worktrees?')) return new Promise(r => pending.push(r));
    return { ok: true };
  });
  let props = {
    target: { node: 'desk', adapter: 'codex' }, workspaceId: 'wt-a', epoch: 1, disabled: false,
    raceMeta: { raceId: 'r1', parentWorkspaceId: 'base-a', taskId: 'race-r1-1', branch: 'hyperade/race-r1-1' },
    onDiff: () => {}, onNotice: () => {}, onError: m => errors.push(m), onCleaned: () => {},
  };
  const view = fixture(ctx, () => RaceBar(props));
  button(view(), 'raceMerge').onClick();
  assert.equal(pending.length, 1);
  // Switch props in the same RaceBar instance to B without unmounting.
  props = {
    ...props, target: { node: 'desk', adapter: 'other' }, workspaceId: 'wt-b',
    raceMeta: { raceId: 'r2', parentWorkspaceId: 'base-b', taskId: 'race-r2-2', branch: 'hyperade/race-r2-2' },
  };
  view();
  assert.equal(button(view(), 'raceMerge').disabled, false);
  pending[0](Response.json([{ path: '/repo-a', branch: 'branch-from-A', is_hyperade: false, task_id: null }]));
  await setImmediate();
  assert.equal(find(view(), 'dialog').length, 0);
  assert.deepEqual(errors, []);
});

test('SplitAgentPane checks live mesh in samePane, persists paused worktree on unmount, refreshes on unmounted 409, and isolates draftTree on target switch', async ctx => {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  let resolveTree, rejectTurn, resolveStop, rejectStop;
  const calls = mockFetch(ctx, path => {
    if (path.includes('/workspaces')) return [{ id: 'ws-a', name: 'A' }];
    if (path.includes('/threads')) return { threads: [{ id: 't1', title: 'T1' }] };
    if (path.includes('/health')) return { online: true, capabilities: { steer: true } };
    if (path.includes('/git/summary')) return { git_available: true, is_git_repo: true, branch: 'main' };
    if (path.endsWith('/worktrees')) return new Promise(r => { resolveTree = r; });
    if (path.endsWith('/turns')) return new Promise((_, rej) => { rejectTurn = rej; });
    return { ok: true };
  });
  // #4: target removed from live mesh during createWorktree prevents startTurn.
  let currentPane = { paneId: 'p1', nodeId: 'desk', adapterId: 'codex', threadId: '', workspaceId: 'ws-a' };
  const view1 = fixture(ctx, () => SplitAgentPane({
    pane: currentPane, epoch: 1, focused: true, canClose: true, nodes: mockState.getState().nodes, demo: false, isolated: true,
    ApprovalView: 'div', onFocus: () => {}, onClose: () => {}, onOpenDiff: () => {}, onNotice: () => {}, onOpenHandoff: () => {},
    onSetIsolated: () => {}, onChange: () => {},
  }));
  view1();
  await setImmediate();
  view1();
  await setImmediate();
  find(view1(), 'textarea')[0].onInput({ currentTarget: { value: 'iso' } });
  find(view1(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.ok(resolveTree);
  mockState.getState().nodes = [{ id: 'desk', name: 'Desk', online: true, adapters: [{ id: 'other' }] }];
  const taskId1 = calls.filter(([p]) => p.endsWith('/worktrees')).at(-1)[2].task_id;
  resolveTree(Response.json({ task_id: taskId1, workspace_id: 'wt-drop', branch: 'hyperade/' + taskId1 }));
  await setImmediate();
  assert.equal(calls.some(([p]) => p.endsWith('/turns')), false);

  // #4: syncAfterControl checks stillSame BEFORE calling refreshThread when target vanishes during stop.
  mockState.resetState();
  const runKey = mockState.threadKey({ node: 'desk', adapter: 'codex' }, 't1');
  mockState.getState().running.set(runKey, true);
  mockState.getState().threads.set(runKey, { approvals: [], artifacts: [], revision: 1, detail: { id: 't1', messages: [], turn_seq: 4 } });
  mockState.hooks.control = () => new Promise(r => { resolveStop = r; });
  const viewStop = fixture(ctx, () => SplitAgentPane({
    pane: { paneId: 'p-stop', nodeId: 'desk', adapterId: 'codex', threadId: 't1', workspaceId: '' },
    epoch: 1, focused: true, canClose: true, nodes: mockState.getState().nodes, demo: false, isolated: false,
    ApprovalView: 'div', onFocus: () => {}, onClose: () => {}, onOpenDiff: () => {}, onNotice: () => {}, onOpenHandoff: () => {},
    onSetIsolated: () => {}, onChange: () => {},
  }));
  viewStop();
  await setImmediate();
  const beforeStopRef = mockState.log.refreshes.length;
  find(viewStop(), 'button').find(b => b['aria-label'] === i18n.t('stopTurn')).onClick();
  await setImmediate();
  mockState.getState().nodes = [{ id: 'desk', name: 'Desk', online: true, adapters: [{ id: 'other' }] }];
  resolveStop();
  await setImmediate();
  assert.equal(mockState.log.refreshes.length, beforeStopRef);

  // #5: createWorktree resolves after unmount -> saved via onLocalChange + notice, no startTurn.
  mockState.resetState();
  resolveTree = undefined;
  const locals = [], notices = [];
  const view2 = fixture(ctx, () => SplitAgentPane({
    pane: { paneId: 'p2', nodeId: 'desk', adapterId: 'codex', threadId: '', workspaceId: 'ws-a' },
    epoch: 1, focused: true, canClose: true, nodes: mockState.getState().nodes, demo: false, isolated: true,
    ApprovalView: 'div', onFocus: () => {}, onClose: () => {}, onOpenDiff: () => {}, onOpenHandoff: () => {},
    onNotice: m => notices.push(m), onSetIsolated: () => {}, onChange: () => {}, onLocalChange: l => locals.push(l),
  }));
  view2();
  await setImmediate();
  view2();
  await setImmediate();
  find(view2(), 'textarea')[0].onInput({ currentTarget: { value: 'pause me' } });
  find(view2(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  view2.unmount();
  const taskId2 = calls.filter(([p]) => p.endsWith('/worktrees')).at(-1)[2].task_id;
  resolveTree(Response.json({ task_id: taskId2, workspace_id: 'wt-paused', branch: 'hyperade/' + taskId2 }));
  await setImmediate();
  assert.equal(calls.some(([p]) => p.endsWith('/turns')), false);
  assert.equal(locals.at(-1)?.created?.workspace_id, 'wt-paused');
  assert.ok(locals.at(-1)?.treeTask?.id);
  assert.equal(notices.at(-1), i18n.t('splitWorktreeCreatedPaused', { branch: 'hyperade/' + taskId2 }));

  // #8: draftTree on codex is NOT passed to git/summary on first render after switching to other.
  mockState.resetState();
  resolveTree = undefined;
  rejectTurn = undefined;
  let switchPane = { paneId: 'p3', nodeId: 'desk', adapterId: 'codex', threadId: '', workspaceId: 'ws-a' };
  const view3 = fixture(ctx, () => SplitAgentPane({
    pane: switchPane, epoch: 1, focused: true, canClose: true, nodes: mockState.getState().nodes, demo: false, isolated: true,
    ApprovalView: 'div', onFocus: () => {}, onClose: () => {}, onOpenDiff: () => {}, onNotice: () => {}, onOpenHandoff: () => {},
    onSetIsolated: () => {}, onChange: () => {},
  }));
  view3();
  await setImmediate();
  view3();
  await setImmediate();
  find(view3(), 'textarea')[0].onInput({ currentTarget: { value: 'fail turn' } });
  find(view3(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  const taskId3 = calls.filter(([p]) => p.endsWith('/worktrees')).at(-1)[2].task_id;
  resolveTree(Response.json({ task_id: taskId3, workspace_id: 'wt-codex-only', branch: 'hyperade/' + taskId3 }));
  await setImmediate();
  rejectTurn(new TypeError('network lost'));
  await setImmediate();
  switchPane = { paneId: 'p3', nodeId: 'desk', adapterId: 'other', threadId: '', workspaceId: '' };
  view3();
  await setImmediate();
  assert.equal(calls.some(([p]) => p.includes('/other/git/summary') && p.includes('wt-codex-only')), false);

  // #7: unmounted startTurn and stop receiving 409 stale_turn_seq clear retry and refresh thread.
  mockState.resetState();
  rejectTurn = undefined;
  const tKey = mockState.threadKey({ node: 'desk', adapter: 'codex' }, 't1');
  mockState.getState().threads.set(tKey, { approvals: [], artifacts: [], revision: 1, detail: { id: 't1', messages: [], turn_seq: 5 } });
  const cleared = [];
  const view4 = fixture(ctx, () => SplitAgentPane({
    pane: { paneId: 'p4', nodeId: 'desk', adapterId: 'codex', threadId: 't1', workspaceId: '' },
    epoch: 1, focused: true, canClose: true, nodes: mockState.getState().nodes, demo: false, isolated: false,
    ApprovalView: 'div', onFocus: () => {}, onClose: () => {}, onOpenDiff: () => {}, onNotice: () => {}, onOpenHandoff: () => {},
    onSetIsolated: () => {}, onChange: () => {}, onClearRetry: exp => cleared.push(exp),
  }));
  find(view4(), 'textarea')[0].onInput({ currentTarget: { value: 'stale send' } });
  find(view4(), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  const refBefore4 = mockState.log.refreshes.length;
  view4.unmount();
  rejectTurn(new ApiError(409, 'stale', 'stale_turn_seq'));
  await setImmediate();
  assert.deepEqual(cleared, [{ nodeId: 'desk', adapterId: 'codex', threadId: 't1' }]);
  assert.equal(mockState.log.refreshes.length, refBefore4 + 1);

  mockState.resetState();
  mockState.getState().running.set(tKey, true);
  mockState.getState().threads.set(tKey, { approvals: [], artifacts: [], revision: 1, detail: { id: 't1', messages: [], turn_seq: 5 } });
  mockState.hooks.control = () => new Promise((_, rej) => { rejectStop = rej; });
  const view5 = fixture(ctx, () => SplitAgentPane({
    pane: { paneId: 'p5', nodeId: 'desk', adapterId: 'codex', threadId: 't1', workspaceId: '' },
    epoch: 1, focused: true, canClose: true, nodes: mockState.getState().nodes, demo: false, isolated: false,
    ApprovalView: 'div', onFocus: () => {}, onClose: () => {}, onOpenDiff: () => {}, onNotice: () => {}, onOpenHandoff: () => {},
    onSetIsolated: () => {}, onChange: () => {},
  }));
  view5();
  await setImmediate();
  const refBefore5 = mockState.log.refreshes.length;
  find(view5(), 'button').find(b => b['aria-label'] === i18n.t('stopTurn')).onClick();
  await setImmediate();
  view5.unmount();
  rejectStop(new ApiError(409, 'stale', 'stale_turn_seq'));
  await setImmediate();
  assert.equal(mockState.log.refreshes.length, refBefore5 + 1);
});

const diffParserUrl = await moduleUrl('diffParser.ts');
const diffPaneUrl = await moduleUrl('views/DiffPane.tsx', {
  ...deps, 'preact/compat': data('export const memo = f => f;'), '../diffParser': diffParserUrl,
});
const { default: DiffPane } = await import(diffPaneUrl);
const { default: GitDiffModal } = await import(await moduleUrl('views/GitDiffModal.tsx', {
  ...deps, '../gitActionsApi': gitActionsUrl, '../diffParser': diffParserUrl,
  './DiffPane': diffPaneUrl,
}, src => src.replace("import './diff.css';", '')));

test('GitDiffModal aborts push and PR when stillValid() flips false after readGitSummary resolves', async ctx => {
  patchGlobal(ctx, 'innerWidth', 1400);
  patchGlobal(ctx, 'matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
  patchGlobal(ctx, 'FormData', class {
    constructor(form) { this.map = new Map(Object.entries(form?._fields ?? {})); }
    get(k) { return this.map.get(k) ?? ''; }
    has(k) { return Boolean(this.map.get(k)); }
  });
  let holdSummary = false, resolveSummary;
  const calls = mockFetch(ctx, path => {
    if (path.includes('/git/summary')) {
      const reply = { git_available: true, is_git_repo: true, branch: 'hyperade/task', head: '12345678', files: [], counts: { staged: 0, unstaged: 0, untracked: 0, conflicted: 0 } };
      return holdSummary ? new Promise(r => { resolveSummary = () => r(Response.json(reply)); }) : reply;
    }
    if (path.includes('/git/diff')) return { files: [] };
    if (path.includes('/git/pr/status')) return { available: true, authenticated: true };
    return { branch: 'hyperade/task', remote: 'origin', url: 'https://example.invalid/pr/1' };
  });
  let valid = true, pending, runCalls = 0;
  const run = job => { runCalls++; pending = job(); };
  const target = { node: 'desk', adapter: 'codex' };
  const tree = { branch: 'hyperade/task', task_id: 'task' };
  const view = fixture(ctx, () => GitDiffModal({
    target, workspaceId: 'ws-1', primaryId: 'ws-main',
    tree, stillValid: () => valid,
    run, close: () => {},
  }));
  view();
  await setImmediate();
  view();
  await setImmediate();
  // Push aborted when stillValid turns false while readGitSummary is in flight.
  holdSummary = true;
  button(view(), 'diffPush').onClick();
  find(view(), 'form')[0].onSubmit({ preventDefault() {}, currentTarget: { _fields: {} } });
  await setImmediate();
  assert.equal(runCalls, 1);
  assert.ok(pending);
  assert.ok(resolveSummary);
  valid = false;
  resolveSummary();
  await pending;
  assert.equal(calls.some(([p]) => p.endsWith('/git/push')), false);
  // PR aborted the same way.
  valid = true;
  pending = undefined;
  resolveSummary = undefined;
  button(view(), 'diffPr').onClick();
  find(view(), 'form')[0].onSubmit({ preventDefault() {}, currentTarget: { _fields: { title: 'T', body: 'B', draft: false } } });
  await setImmediate();
  assert.equal(runCalls, 2);
  assert.ok(pending);
  assert.ok(resolveSummary);
  valid = false;
  resolveSummary();
  await pending;
  assert.equal(calls.some(([p]) => p.endsWith('/git/pr')), false);
});

const cmdControl = {
  repoCalls: [],
  artifactCloses: 0,
  mediaMatches: () => true,
  isolated: true,
};
const cmdControlUrl = data(`export const ctrl = globalThis.__hyperadeCmdCtrl;`);
globalThis.__hyperadeCmdCtrl = cmdControl;
const cmdDeps = {
  '../cooldown': await moduleUrl('cooldown.ts'),
  '../draftStore': await moduleUrl('draftStore.ts'),
  ...deps,
  'preact/compat': data('export const lazy = () => "lazy", memo = f => f, Suspense = ({ children }) => children;'),
  '../handoff': data('export const subscribeHandoffs = () => () => {}, takeHandoffs = () => [];'),
  '../icons': data('export const Sparkles = "i", Square = "i", X = "i";'),
  '../IconsExtra': data('export const ArrowLeftRight="i",ChevronDown="i",Network="i",Plus="i",Route="i";'),
  '../openIcons': data('export const ArrowLeft="i",ArrowUp="i",ChevronRight="i",Clock="i",FolderKanban="i",Paperclip="i",RefreshCw="i",Save="i",Search="i";'),
  '../Art': data('export const Art = "i";'),
  '../extensions': data('export const ExtensionHost = "div";'),
  '../fleetSeats': fleetSeatsUrl,
  '../SegmentedSwitch': data('export const SegmentedSwitch = ({ children }) => children;'),
  '../RefreshButton': data('export const RefreshButton = "button";'),
  '../kit': data(`import { ctrl } from ${JSON.stringify(cmdControlUrl)}; export const useMedia = q => ctrl.mediaMatches(q);`),
  '../uiCore': data('export const Notice = "notice", PairModal = "lazy", ColabModal = "lazy";'),
  '../ReplyArtifacts': data(`import { ctrl } from ${JSON.stringify(cmdControlUrl)}; const close = () => { ctrl.artifactCloses++; }; export const Artifacts = "div", useArtifactPreview = () => ({ open: () => {}, close, modal: null });`),
  './MessageBlocks': data('export const checkpointSeq = () => undefined, finalProjection = () => false, MessageBlocks = "div", splitHistory = (m = []) => ({ earlier: [], tail: m }), turnMessages = t => t, TurnDiff = "div";'),
  '../splitHelpers': hUrl,
  './WorktreeBadge': data(`import { ctrl } from ${JSON.stringify(cmdControlUrl)}; export const isolationHint = () => "", useIsolation = () => [ctrl.isolated, v => { ctrl.isolated = v; }], useRepository = (t, id) => { ctrl.repoCalls.push([t.node, t.adapter, id]); return [{ git: true }, () => {}]; }, WorktreeBadge = "div";`),
  './UsageBadge': data('export default "div";'),
};
const extApiStubUrl = await moduleUrl('extensionsApi.ts', { './api': apiUrl });
const { default: CommanderView, AgentPane } = await import(await moduleUrl('views/CommanderView.tsx', cmdDeps, src =>
  src.replace('function AgentPane(', 'export function AgentPane(')
    .replace("import '../ops.css';", '')
    .replace("import '../replyReader.css';", '')
    .replace("import('../extensionsApi')", `import(${JSON.stringify(extApiStubUrl)})`),
));

test('T4: Commander management buttons and an open manager disappear without local setup', ctx => {
  mockState.resetState();
  const state = mockState.getState();
  ctx.after(() => { delete state.mesh; mockState.resetState(); });
  patchGlobal(ctx, 'localStorage', { getItem: () => null });
  ctx.mock.method(cmdControl, 'mediaMatches', () => false);
  mockFetch(ctx, path => path.endsWith('/workspaces') ? [] : { threads: [] });
  const commander = fixture(ctx, CommanderView);
  let props;
  const primary = fixture(ctx, () => AgentPane(props));
  const check = (local_setup, demo) => {
    state.mesh = { local_setup };
    state.demo = demo;
    props = nodes(commander()).find(n => n.type === AgentPane).props;
    const add = find(primary(), 'button').find(b => b.class === 'cmd-slot-add');
    assert.equal(!!add, local_setup && !demo);
    return add;
  };
  check(false, false);
  check(true, true);
  check(true, false).onClick();
  const manager = () => find(commander(), 'lazy').some(p => p.nodeId === 'desk');
  assert.equal(manager(), true);
  check(false, false);
  assert.equal(manager(), false);
  state.nodes = [];
  for (const local_setup of [false, true]) {
    state.mesh = { local_setup };
    assert.equal(find(commander(), 'button').some(b => b.children === i18n.t('addAgent')), local_setup);
  }
});

async function projectPane(ctx, workspaces, threads = []) {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  mockState.getState().nodes[0].adapters[0].capabilities = { workspaces: true };
  patchGlobal(ctx, 'localStorage', { getItem: () => null });
  patchGlobal(ctx, 'requestAnimationFrame', () => 0);
  patchGlobal(ctx, 'FormData', URLSearchParams);
  ctx.mock.method(cmdControl, 'mediaMatches', () => false);
  const calls = mockFetch(ctx, (path, method, body) => {
    if (path.endsWith('/workspaces')) return workspaces(method, body);
    if (path.endsWith('/threads')) return { threads };
    return { online: true };
  });
  const commander = fixture(ctx, CommanderView);
  let props;
  const primary = fixture(ctx, () => AgentPane(props));
  const view = () => {
    props = nodes(commander()).find(n => n.type === AgentPane).props;
    return primary();
  };
  view();
  await setImmediate();
  find(view(), 'button').find(b => b.children?.[1] === i18n.t('byProject')).onClick();
  const groups = () => find(view(), 'button').filter(b => b.class === 'cmd-group-toggle')
    .map(b => [find(b.children, 'strong')[0].children, find(b.children, 'span')[0].children]);
  const status = () => find(view(), 'p').find(p => p.class === 'cmd-empty-list')?.children;
  const open = () => find(view(), 'button').find(b => b['aria-label'] === i18n.t('newProject')).onClick();
  const dialog = () => find(view(), 'dialog').find(d => d.class === 'project-dialog');
  const create = async name => {
    find(dialog().children, 'form')[0].onSubmit({ preventDefault() {}, currentTarget: { name, parent: 'base', gitInit: 'on' } });
    await setImmediate();
    return find(dialog().children, 'notice')[0]?.children;
  };
  return { view, groups, status, open, create, posts: () => calls.filter(([, m]) => m === 'POST').map(([, , body]) => body) };
}

test('By project shows searchable empty groups and selects a trimmed new project before the refresh returns', async ctx => {
  const roots = [{ id: 'base', name: 'Base' }, { id: 'docs', name: 'Docs' }];
  let refresh;
  const pane = await projectPane(ctx, (method, body) => {
    if (method === 'GET') return refresh ?? roots;
    roots.push({ id: 'new', name: body.name });
    return roots.at(-1);
  });
  assert.deepEqual(pane.groups(), [['Base', 0], ['Docs', 0]]);
  assert.equal(pane.status(), undefined);
  find(pane.view(), 'button').find(b => b.class === 'cmd-find').onClick();
  const search = value => find(pane.view(), 'input').find(i => i.type === 'search').onInput({ currentTarget: { value } });
  search(' DOC ');
  assert.deepEqual(pane.groups(), [['Docs', 0]]);
  assert.equal(pane.status(), undefined);
  search('absent');
  assert.deepEqual(pane.groups(), []);
  assert.equal(pane.status(), i18n.t('noMatch'));
  search('');
  let release;
  refresh = new Promise(resolve => { release = resolve; });
  pane.open();
  await pane.create('  新项目  ');
  assert.deepEqual(pane.posts(), [{ name: '新项目', parent_id: 'base', git_init: true }]);
  assert.deepEqual(mockState.getState().selection, { node: 'desk', adapter: 'codex', workspace: 'new', thread: '' });
  assert.deepEqual(pane.groups(), [['新项目', 0]]);
  assert.equal(pane.status(), undefined);
  release(roots);
  await setImmediate();
  assert.deepEqual(pane.groups(), [['新项目', 0]]);
});

test('By project resolves early Codex cwd rows to a single selectable project when workspaces arrive', async ctx => {
  let release;
  const roots = new Promise(resolve => { release = resolve; });
  const pane = await projectPane(ctx, () => roots, [{ id: 't', title: 'Thread', workspace_id: 'd:/repo/' }]);
  assert.deepEqual(pane.groups(), [[i18n.t('otherProjects'), 1]]);
  release([{ id: 'base', name: 'Base', path: 'D:\\Repo' }]);
  await setImmediate();
  assert.deepEqual(pane.groups(), [['Base', 1]]);
  find(pane.view(), 'button').find(b => b.class === 'cmd-group-new').onClick();
  assert.equal(mockState.getState().selection.workspace, 'base');
  assert.deepEqual(pane.groups(), [['Base', 1]]);
});

test('By project matches a POSIX cwd before the workspace arrives and keeps drive roots distinct from drive-relative paths', async ctx => {
  let release;
  const roots = new Promise(resolve => { release = resolve; });
  const pane = await projectPane(ctx, () => roots, ['/repo', '/', 'c:/', 'c:'].map((cwd, i) =>
    ({ id: 't' + i, title: 'Thread', workspace_id: cwd })));
  release([
    { id: 'base', name: 'Base', path: '/repo/' },
    { id: 'root', name: 'Root', path: '/' },
    { id: 'drive', name: 'Drive', path: 'C:\\' },
  ]);
  await setImmediate();
  assert.deepEqual(pane.groups(), [['Base', 1], ['Root', 1], ['Drive', 1], [i18n.t('otherProjects'), 1]]);
});

test('New project rejects unsafe folder names without POST and localizes creation errors', async ctx => {
  let failureResponse;
  const pane = await projectPane(ctx, method => method === 'POST' ? failureResponse : [{ id: 'base', name: 'Base' }]);
  pane.open();
  assert.equal(await pane.create('   '), i18n.t('projectRequired'));
  for (const name of ['.', '..', 'x. ', 'a/b', 'a\\b', 'D:repo', ...[...'<>"|?*%\u0001\u007f'].map(ch => 'a' + ch + 'b')]) {
    assert.equal(await pane.create(name), i18n.t('projectInvalidName'), name);
  }
  assert.deepEqual(pane.posts(), []);
  ctx.after(() => i18n.setLocale('en'));
  for (const locale of ['en', 'zh-CN']) {
    await i18n.setLocale(locale);
    for (const [status, code, key] of [
      [409, 'already_exists', 'projectAlreadyExists'], [400, 'invalid_request', 'projectInvalidRequest'],
      [409, 'workspace_registry_full', 'projectRegistryFull'], [400, 'unsupported', 'projectUnsupported'],
    ]) {
      failureResponse = failure(status, code, { message: 'raw server detail' });
      assert.equal(await pane.create('Valid'), i18n.t(key), code);
    }
  }
});

// Render both sides of the imperative bridge, including the actual lazy modal's props.
async function reviewFixture(ctx, threadId = 'feature', worktreesReady, initialLocal) {
  mockState.resetState();
  const state = mockState.getState();
  const oldIsolation = cmdControl.isolated;
  ctx.after(() => { mockState.resetState(); cmdControl.isolated = oldIsolation; });
  cmdControl.isolated = false;
  patchGlobal(ctx, 'localStorage', { getItem: () => null });
  patchGlobal(ctx, 'requestAnimationFrame', fn => fn());
  ctx.mock.method(cmdControl, 'mediaMatches', q => q === '(min-width:1280px)');
  const target = { node: 'desk', adapter: 'other' };
  const agent = state.nodes[0].adapters[1];
  agent.capabilities = { steer: true };
  const receipt = { thread_id: 'feature' };
  const threads = [{ id: 'feature', workspace_id: 'wt' }, { id: 'base-thread', workspace_id: 'base' }];
  for (const detail of threads) state.threads.set(mockState.threadKey(target, detail.id),
    { approvals: [], artifacts: [], revision: 1, detail: { ...detail, messages: [], turn_seq: 4 } });
  const calls = mockFetch(ctx, (path, method, body) => {
    if (path.endsWith('/workspaces')) return [{ id: 'base', path: '/repo' }, { id: 'wt', path: '/wt' }];
    if (path.endsWith('/threads')) return { threads };
    if (path.includes('/git/summary')) return path.endsWith('workspace_id=base')
      ? { git_available: true, is_git_repo: true, branch: 'main', merging: true, merge_source: 'hyperade/review',
          counts: { conflicted: 1 }, files: [{ path: 'src/app.ts', index_status: 'U', worktree_status: 'U' }] }
      : { git_available: true, is_git_repo: true, branch: 'hyperade/review' };
    if (path.includes('/git/diff') || /\/checkpoints\/\d+\/diff$/.test(path)) {
      return { files: [{ path: 'src/app.ts', diff: '@@ -1 +1 @@\n-old\n+new' }] };
    }
    if (path.includes('/worktrees?')) return Promise.resolve(worktreesReady).then(() => [
      { path: '/repo', branch: 'main' }, { path: '/wt', branch: 'hyperade/review', is_hyperade: true, task_id: 'review' },
    ]);
    if (path.endsWith('/turns')) return body.prompt === 'fail' ? failure(500, 'send failed') : receipt;
    return { online: true };
  });
  const commander = fixture(ctx, CommanderView);
  const props = () => nodes(commander()).find(n => n.type === AgentPane).props;
  props().onToggleSplit();
  const { paneId } = props().extraPanes[0];
  props().onUpdatePane(paneId, { threadId, workspaceId: 'wt' });
  if (initialLocal) props().onPaneLocal(paneId, initialLocal);
  let primaryProps, splitProps;
  const primary = fixture(ctx, () => AgentPane(primaryProps));
  const split = fixture(ctx, () => SplitAgentPane(splitProps));
  function parent() {
    primaryProps = props();
    return primary();
  }
  function child() {
    splitProps = find(parent(), 'lazy').find(p => p.pane?.paneId === paneId);
    return split();
  }
  const modal = () => {
    child();
    return find(parent(), 'lazy').find(p => p.stillValid);
  };
  child();
  await setImmediate();
  child();
  await setImmediate();
  button(child(), 'raceDiff').onClick();
  return { state, calls, target, agent, props, paneId, child, modal, split, receipt };
}

test('T4: split diff fills/focuses the correct pane, sends or steers without consuming its draft and reports errors', async ctx => {
  const { state, calls, target, props, paneId, child, modal } = await reviewFixture(ctx);
  const input = () => nodes(child()).find(n => n.type === 'textarea');
  input().props.onInput({ currentTarget: { value: 'my draft' } });
  let focused = 0, delivered = 0;
  const errors = [];
  const send = text => modal().send(text, () => { delivered++; }, err => errors.push(err));
  input().ref.current = { focus: () => focused++ };
  props().onFocusPane('primary');
  assert.equal(modal().fill('comment'), true);
  assert.equal(focused, 1);
  assert.equal(props().focusedPaneId, paneId);
  const draft = 'my draft\n\ncomment';
  assert.equal(input().props.value, draft);
  await send('review');
  const turn = calls.find(([path]) => path.endsWith('/turns'));
  assert.equal(turn[0], '/api/nodes/desk/agents/other/turns');
  assert.deepEqual(turn[2], { prompt: 'review', workspace_id: 'wt', thread_id: 'feature', expected_turn_seq: 4, request_id: turn[2].request_id });
  assert.equal(mockState.log.receipts[0].prompt, 'review');
  await send('fail');
  assert.deepEqual(errors, ['send failed']);
  assert.equal(delivered, 1);
  assert.equal(input().props.value, draft);
  state.running.set(mockState.threadKey(target, 'feature'), true);
  await send('steer review');
  assert.deepEqual(mockState.log.controls, [{ target, id: 'feature', action: 'steer', text: 'steer review' }]);
  assert.equal(delivered, 2);
  assert.equal(input().props.value, draft);
  assert.deepEqual(mockState.log.selections, []);
});

const reviewTree = { thread: 'feature', targetKey: JSON.stringify(['desk', 'other']), workspace_id: 'wt',
  task_id: 'review', branch: 'hyperade/review', workspace: { id: 'wt', path: '/wt' } };

test('T4: a new receipt ID without SSE carries the draft, worktree, inline draft and checkpoint comments', async ctx => {
  const { receipt, state, target, props, paneId, child, modal } = await reviewFixture(ctx, 'feature', undefined,
    { draft: 'unsent', created: reviewTree });
  const review = modal();
  const checkpoint = { seq: 7 };
  const history = await reviewEditor(ctx, { ...review, request: checkpoint });
  const note = { path: 'src/app.ts', line: 1, side: 'old', snippet: 'old', comment: 'keep checkpoint comment' };
  history.file().change([note]);
  history.close();
  const original = await reviewEditor(ctx, review);
  original.file().change([{ ...note, comment: 'send only this' }]);
  original.draft('unfinished inline draft');
  receipt.thread_id = 'canonical';
  button(original.panel(), 'diffSend', { count: 1 }).onClick();
  await setImmediate();
  assert.match(mockState.log.receipts.at(-1).prompt, /send only this/);
  assert.equal(state.threads.get(mockState.threadKey(target, 'feature')).redirect, undefined);
  assert.equal(props().extraPanes[0].threadId, 'canonical');
  original.close();
  child();
  assert.equal(find(child(), 'textarea')[0].value, 'unsent');
  assert.deepEqual(props().getPaneLocal(paneId).created, { ...reviewTree, thread: 'canonical' });
  button(child(), 'raceDiff').onClick();
  const reopened = modal();
  assert.equal(reopened.thread, 'canonical');
  const current = await reviewEditor(ctx, reopened);
  assert.deepEqual(current.file().comments, [], 'delivered comments stay cleared');
  assert.equal(find(current.editor(), 'textarea')[0]?.value, 'unfinished inline draft');
  current.close();
  const restored = await reviewEditor(ctx, { ...reopened, request: checkpoint });
  assert.deepEqual(restored.file().comments, [note]);
  assert.equal(restored.file().drafts.size, 0);
});

test('T4: delayed thread.updated after a split review receipt retains the draft and created worktree only across redirects', async ctx => {
  const { state, target, props, paneId, child, modal } = await reviewFixture(ctx, 'feature', undefined, { draft: '', created: reviewTree });
  const key = id => mockState.threadKey(target, id);
  const input = () => find(child(), 'textarea')[0];
  input().onInput({ currentTarget: { value: 'do not send' } });
  let delivered = 0;
  await modal().send('review only', () => delivered++, assert.fail);
  assert.equal(delivered, 1);
  assert.equal(mockState.log.receipts.at(-1).receipt.thread_id, 'feature');
  assert.equal(input().value, 'do not send');
  input().onInput({ currentTarget: { value: 'newer draft' } });
  const original = state.threads.get(key('feature'));
  // The store projects thread.updated(initial_thread_id=A) as A.redirect = B.
  state.threads.set(key('moved'), { ...original, redirect: 'final' });
  state.threads.set(key('final'), { ...original });
  original.redirect = 'moved';
  for (const id of ['moved', 'final']) {
    child();
    assert.equal(props().extraPanes[0].threadId, id);
  }
  child();
  assert.equal(input().value, 'newer draft');
  assert.deepEqual(props().getPaneLocal(paneId).created, { ...reviewTree, thread: 'final' });
  assert.deepEqual(mockState.log.selections, []);
  find(child(), 'select').find(s => s.class === 'cmd-split-thread').onChange({ currentTarget: { value: 'base-thread' } });
  child();
  assert.equal(input().value, '');
  assert.equal(props().getPaneLocal(paneId).created, undefined);
});

test('T4: diff session migration respects node, adapter, workspace, checkpoint and existing destination sessions', () => {
  const target = { node: 'desk', adapter: 'other' };
  const key = (thread, workspace = 'wt', seq = null, node = target.node, adapter = target.adapter) =>
    JSON.stringify([node, adapter, workspace, thread, seq]);
  const keys = [key('A'), key('A', 'other/worktree', 7), key('A', 'wt', 0), key('B', 'wt', 0),
    key('A', 'wt', null, 'peer'), key('A', 'wt', null, 'desk', 'codex'), key('unrelated'),
    JSON.stringify(['desk', 'other', 'wt', 'A']), 'unrecognized'];
  const sessions = new Map(keys.map(k => [k, { drafts: new Map(), message: k }]));
  const moved = migrateDiffSessions(sessions, target, 'A', 'B');
  assert.deepEqual([...sessions.keys()], keys, 'migration must not mutate its input');
  assert.equal(moved.size, keys.length);
  assert.equal(moved.get(key('B')), sessions.get(keys[0]));
  assert.equal(moved.get(key('B', 'other/worktree', 7)), sessions.get(keys[1]));
  assert.ok(!moved.has(keys[0]) && !moved.has(keys[1]));
  for (const k of keys.slice(2)) assert.equal(moved.get(k), sessions.get(k), k);
});

async function reviewEditor(ctx, review) {
  const panel = fixture(ctx, () => GitDiffModal(review));
  panel();
  await setImmediate();
  const file = () => find(panel(), DiffPane)[0];
  const editor = fixture(ctx, () => DiffPane(file()));
  function draft(value) {
    find(editor(), 'button').filter(b => b.class === 'diff-number').at(-1).onClick();
    find(editor(), 'textarea')[0].onInput({ currentTarget: { value } });
  }
  return { panel, file, editor, draft, close: () => { editor.unmount(); panel.unmount(); } };
}

for (const action of ['redirect', 'redirect during openPrimary', 'composer receipt', 'manual switch']) {
  test('T4: unsent split Diff comments and editor drafts follow only a verified redirect: ' + action, async ctx => {
    const { target, state, props, child, modal, receipt } = await reviewFixture(ctx);
    const review = modal();
    const original = await reviewEditor(ctx, review);
    const note = { path: 'src/app.ts', line: 1, side: 'old', snippet: 'old', comment: 'please keep this' };
    original.file().change([note]);
    original.draft('unfinished comment');
    const drafts = original.file().drafts;
    assert.equal(drafts.get(note.path).text, 'unfinished comment');
    const gate = Promise.withResolvers();
    const opening = action === 'redirect during openPrimary';
    if (opening) mockState.hooks.refresh = () => gate.promise;
    const pending = opening && review.openPrimary('base', 'must not replace my draft');
    const key = id => mockState.threadKey(target, id);
    const source = state.threads.get(key('feature'));
    state.threads.set(key('moved'), { ...source, detail: { ...source.detail, id: 'moved' } });
    const manual = action === 'manual switch';
    if (manual) find(child(), 'select').find(s => s.class === 'cmd-split-thread').onChange({ currentTarget: { value: 'moved' } });
    else if (action === 'composer receipt') {
      receipt.thread_id = 'moved';
      review.close();
      find(child(), 'textarea')[0].onInput({ currentTarget: { value: 'ordinary message' } });
      await submit(child());
    } else {
      source.redirect = 'moved';
      child();
    }
    assert.equal(props().extraPanes[0].threadId, 'moved');
    original.close();
    child();
    gate.resolve();
    if (opening) assert.equal(await pending, false);
    assert.equal(find(child(), 'textarea')[0].value, '');
    button(child(), 'raceDiff').onClick();
    const reopened = modal();
    assert.equal(reopened.thread, 'moved');
    assert.equal(reopened.workspaceId, 'wt');
    const current = await reviewEditor(ctx, reopened);
    const oldKey = JSON.stringify([target.node, target.adapter, 'wt', 'feature', null]);
    assert.equal(reopened.sessions.has(oldKey), manual);
    assert.deepEqual(current.file().comments, manual ? [] : [note]);
    assert.equal(current.file().drafts === drafts, !manual);
    assert.equal(find(current.editor(), 'textarea')[0]?.value, manual ? undefined : 'unfinished comment');
    if (manual) assert.equal(reopened.sessions.get(oldKey).drafts, drafts);
  });
}

test('T4: refreshThread returns only its own adopted detail, never a snapshot discarded by recovery or a newer read', async ctx => {
  let reply = { id: 'base-thread', workspace_id: 'base', messages: [] };
  mockApi(ctx, () => reply);
  location.hash = '#commander';
  const store = await import(await moduleUrl('state.ts', {
    './api': apiUrl, './types': typesUrl,
    // This store-only test must not install the shell's global aria attribute conversion.
    './kit': data('export const lazyRecovery = {}, useSyncExternalStore = (_, read) => read();'),
  }, src => src + '\nexport { applyMesh, recoverThreads };'));
  const target = { node: 'desk', adapter: 'other' };
  store.applyMesh({ nodes: [{ id: target.node, adapters: [target.adapter] }] });
  const { epoch } = store.getState();
  const { signal } = new AbortController();
  const refresh = () => store.refreshThread(target, 'base-thread', epoch, signal);
  const row = () => store.getThreadState(store.getState(), store.threadKey(target, 'base-thread'));
  const accepted = await refresh();
  assert.equal(accepted, row().detail);
  assert.equal(accepted.workspace_id, 'base');
  const version = row().detailVersion;
  const first = Promise.withResolvers();
  reply = first.promise;
  const stale = refresh();
  await store.recoverThreads(signal);
  first.resolve({ ...accepted, workspace_id: 'stale' });
  assert.equal(await stale, undefined);
  assert.equal(row().detailVersion, version);
  assert.equal(row().detail, accepted);
  const second = Promise.withResolvers();
  reply = second.promise;
  const superseded = refresh();
  reply = { ...accepted, title: 'newest' };
  const newest = await refresh();
  second.resolve(accepted);
  assert.equal(await superseded, undefined);
  assert.equal(row().detail, newest);
  assert.equal(newest.title, 'newest');
});

test('T4: split openPrimary cannot rely on the cached workspace across recovery, even after a fresh reconnect read', async ctx => {
  const { state, target, props, child, modal } = await reviewFixture(ctx);
  const dest = state.threads.get(mockState.threadKey(target, 'base-thread'));
  dest.detailVersion = 4;
  const gate = Promise.withResolvers();
  mockState.hooks.refresh = () => gate.promise;
  const pending = modal().openPrimary('base', 'stale review');
  state.recovery++;
  gate.resolve();
  assert.equal(await pending, false, 'snapshotFloor dropped the old request');
  assert.equal(dest.detailVersion, 4);
  assert.equal(props().extraPanes[0].threadId, 'feature');
  assert.equal(modal().busy, false);
  mockState.hooks.refresh = (_, id) => {
    if (id !== 'base-thread') return;
    state.recovery++;
    dest.detailVersion++;
    return dest.detail;
  };
  assert.equal(await modal().openPrimary('base', 'also stale'), false);
  assert.equal(props().extraPanes[0].threadId, 'feature');
  assert.equal(find(child(), 'textarea')[0].value, '');
  const late = Promise.withResolvers();
  mockState.hooks.refresh = () => late.promise;
  const waiting = modal().openPrimary('base', 'never insert');
  state.recovery++;
  assert.equal(modal().busy, false, 'reconnect invalidates the lock immediately');
  find(child(), 'textarea')[0].onInput({ currentTarget: { value: 'draft after reconnect' } });
  late.resolve();
  assert.equal(await waiting, false);
  assert.equal(props().extraPanes[0].threadId, 'feature');
  assert.equal(find(child(), 'textarea')[0].value, 'draft after reconnect');
});

test('T4: split openPrimary rejects an unchanged version and a response superseded by another matching detail', async ctx => {
  const { state, target, props, modal } = await reviewFixture(ctx);
  const dest = state.threads.get(mockState.threadKey(target, 'base-thread'));
  dest.detailVersion = 7;
  mockState.hooks.refresh = () => dest.detail;
  assert.equal(await modal().openPrimary('base', 'same version'), false);
  mockState.hooks.refresh = () => {
    dest.detailVersion++;
    return { ...dest.detail };
  };
  assert.equal(await modal().openPrimary('base', 'different snapshot'), false);
  assert.equal(props().extraPanes[0].threadId, 'feature');
});

for (const source of ['redirect', 'detail.id', 'both']) {
  test('T4: split openPrimary confirms the uncached canonical thread reported by ' + source, async ctx => {
    const { state, target, props, child, modal } = await reviewFixture(ctx);
    const key = id => mockState.threadKey(target, id);
    const gate = Promise.withResolvers();
    const requested = [];
    const dest = state.threads.get(key('base-thread'));
    mockState.hooks.refresh = async (_, id) => {
      requested.push(id);
      if (id === 'base-thread') {
        if (source !== 'detail.id') dest.redirect = 'fresh';
        if (source !== 'redirect') dest.detail = { ...dest.detail, id: 'fresh' };
      }
      if (id === 'fresh') {
        await gate.promise;
        state.threads.set(key(id), { approvals: [], artifacts: [], revision: 0, detail: { id, workspace_id: 'base', messages: [] } });
      }
    };
    const pending = modal().openPrimary('base', 'fresh prompt');
    await setImmediate();
    assert.deepEqual(requested, ['base-thread', 'fresh']);
    if (source === 'detail.id') assert.equal(dest.redirect, undefined);
    assert.equal(props().extraPanes[0].threadId, 'feature');
    assert.ok(modal().busy);
    gate.resolve();
    assert.equal(await pending, true);
    assert.equal(props().extraPanes[0].threadId, 'fresh');
    child();
    assert.equal(find(child(), 'textarea')[0].value, 'fresh prompt');
  });
}

test('T4: split openPrimary rejects conflicting detail.id and SSE before following either target', async ctx => {
  const { state, target, props, child, modal } = await reviewFixture(ctx);
  const key = id => mockState.threadKey(target, id);
  const dest = state.threads.get(key('base-thread'));
  const requested = [];
  mockState.hooks.refresh = (_, id) => {
    requested.push(id);
    dest.redirect = 'from-event';
    dest.detail = { ...dest.detail, id: 'from-detail' };
  };
  assert.equal(await modal().openPrimary('base', 'ambiguous'), false);
  assert.deepEqual(requested, ['base-thread']);
  assert.equal(props().extraPanes[0].threadId, 'feature');
  assert.equal(find(child(), 'textarea')[0].value, '');
  assert.equal(modal().busy, false);
});

for (const conflict of ['recovery', 'epoch', 'draft', 'redirect', 'workspace', 'detail.id', 'late SSE', 'back-reference']) {
  test('T4: canonical refresh cannot switch the split pane after a conflicting ' + conflict + ' change', async ctx => {
    const { state, target, props, child, modal } = await reviewFixture(ctx);
    const key = id => mockState.threadKey(target, id);
    const dest = state.threads.get(key('base-thread'));
    const canonical = { ...dest, detail: { ...dest.detail, id: 'canonical' } };
    state.threads.set(key('canonical'), canonical);
    const gate = Promise.withResolvers();
    mockState.hooks.refresh = (_, id) => {
      if (id === 'base-thread') {
        if (conflict === 'late SSE' || conflict === 'back-reference') dest.detail = { ...dest.detail, id: 'canonical' };
        else dest.redirect = 'canonical';
      }
      if (id === 'canonical') return gate.promise;
    };
    const pending = modal().openPrimary('base', 'stale prompt');
    await setImmediate();
    assert.equal(mockState.log.refreshes.at(-1).id, 'canonical');
    if (conflict === 'draft') find(child(), 'textarea')[0].onInput({ currentTarget: { value: 'keep me' } });
    else if (conflict === 'redirect' || conflict === 'late SSE') dest.redirect = 'another';
    else if (conflict === 'workspace') canonical.detail.workspace_id = 'foreign';
    else if (conflict === 'detail.id') canonical.detail.id = 'another';
    else if (conflict === 'back-reference') canonical.detail.id = 'base-thread';
    else state[conflict]++;
    gate.resolve();
    assert.equal(await pending, false);
    if (conflict === 'epoch') state.epoch--; // Inspect the original pane before Commander discards the old epoch.
    assert.equal(props().extraPanes[0].threadId, 'feature');
    assert.equal(find(child(), 'textarea')[0].value, conflict === 'draft' ? 'keep me' : '');
  });
}

test('T4: split openPrimary follows the verified canonical ID after a redirect during refresh', async ctx => {
  const { state, target, props, child, modal } = await reviewFixture(ctx);
  const key = id => mockState.threadKey(target, id);
  const gate = Promise.withResolvers();
  mockState.hooks.refresh = () => gate.promise;
  const pending = modal().openPrimary('base', 'verified review');
  const dest = state.threads.get(key('base-thread'));
  dest.redirect = 'intermediate';
  state.threads.set(key('intermediate'), { ...dest, redirect: 'canonical' });
  state.threads.set(key('canonical'), { ...dest, redirect: undefined, detail: { ...dest.detail, id: 'canonical' } });
  gate.resolve();
  assert.equal(await pending, true);
  assert.deepEqual(mockState.log.refreshes.slice(-2).map(r => r.id), ['base-thread', 'canonical']);
  assert.equal(props().extraPanes[0].threadId, 'canonical');
  child();
  assert.equal(find(child(), 'textarea')[0].value, 'verified review');
  assert.deepEqual(mockState.log.selections, []);
});

test('T4: split openPrimary rejects missing, cyclic or wrong-workspace redirects without staging a prompt', async ctx => {
  const { state, target, props, paneId, child, modal } = await reviewFixture(ctx);
  const key = id => mockState.threadKey(target, id);
  const dest = state.threads.get(key('base-thread'));
  const review = modal();
  mockState.hooks.refresh = () => { dest.redirect = 'canonical'; };
  assert.equal(await review.openPrimary('base', 'missing'), false);
  const resolved = { ...dest, redirect: undefined, detail: { ...dest.detail, id: 'canonical', workspace_id: 'foreign' } };
  state.threads.set(key('canonical'), resolved);
  assert.equal(await review.openPrimary('base', 'wrong destination'), false);
  resolved.detail.workspace_id = 'base';
  dest.detail.workspace_id = 'foreign';
  assert.equal(await review.openPrimary('base', 'wrong origin'), false);
  dest.detail.workspace_id = 'base';
  resolved.redirect = 'base-thread';
  assert.equal(await review.openPrimary('base', 'cycle'), false);
  assert.equal(props().extraPanes[0].threadId, 'feature');
  resolved.redirect = undefined;
  props().onUpdatePane(paneId, { threadId: 'canonical', workspaceId: 'base' });
  child();
  assert.equal(find(child(), 'textarea')[0].value, '');
});

for (const prompt of ['resolve these conflicts', '']) {
  test('T4: split openPrimary verifies target workspace and ' + (prompt ? 'stages prompt' : 'reopens the diff'), async ctx => {
    const { state, target, props, child, modal } = await reviewFixture(ctx);
    const dest = state.threads.get(mockState.threadKey(target, 'base-thread')).detail;
    const review = modal();
    assert.equal(review.primaryId, 'base');
    assert.equal(await review.openPrimary('wt', 'same thread'), false);
    dest.workspace_id = 'wrong';
    assert.equal(await review.openPrimary('base', 'wrong workspace'), false);
    assert.equal(props().extraPanes[0].threadId, 'feature');
    dest.workspace_id = 'base';
    assert.equal(await review.openPrimary('base', prompt), true);
    assert.deepEqual(mockState.log.refreshes.at(-1), { target, id: 'base-thread', epoch: 1 });
    assert.equal(props().extraPanes[0].workspaceId, 'base');
    assert.equal(props().extraPanes[0].threadId, 'base-thread');
    child();
    assert.equal(find(child(), 'textarea')[0].value, prompt);
    if (prompt) assert.equal(modal(), undefined);
    else assert.equal(modal().thread, 'base-thread');
    assert.equal(review.fill('stale'), false);
    assert.deepEqual(mockState.log.selections, []);
  });
}

test('T4: split openPrimary locks even stale review callbacks and preserves comments and intervening draft edits', async ctx => {
  patchGlobal(ctx, 'matchMedia', () => ({ matches: true }));
  const { props, paneId, child, modal, calls } = await reviewFixture(ctx);
  const review = modal();
  let current = review;
  const panel = fixture(ctx, () => GitDiffModal(current));
  panel();
  await setImmediate();
  const session = [...review.sessions.values()][0];
  const notes = [{ path: 'src/app.ts', line: 3, side: 'new', snippet: 'fn()', comment: 'keep my review' }];
  session.comments = notes;
  const oldFill = button(panel(), 'diffFill');
  assert.equal(oldFill.disabled, false);
  const gate = Promise.withResolvers();
  mockState.hooks.refresh = () => gate.promise;
  const pending = review.openPrimary('base', 'resolve');
  // Old handlers can still fire before the next render. A refused fill must not consume the comments.
  oldFill.onClick();
  assert.deepEqual(session.comments, notes);
  assert.equal(review.fill('conflicting fill'), false);
  review.send('conflicting send', () => assert.fail('unexpected delivery'), assert.fail);
  const duplicate = review.openPrimary('base', 'duplicate');
  assert.equal(mockState.log.refreshes.filter(r => r.id === 'base-thread').length, 1);
  assert.equal(props().paneStatus[paneId].openingPrimary, true);
  current = modal();
  assert.equal(current.busy, true);
  for (const key of ['fill', 'send', 'openPrimary']) assert.equal(current[key], undefined, key);
  for (const key of ['diffFill', 'diffClear', 'diffResolve']) assert.equal(button(panel(), key).disabled, true, key);
  assert.equal(button(panel(), 'diffSend', { count: 1 }).disabled, true);
  const input = () => find(child(), 'textarea')[0];
  assert.equal(input().value, '');
  assert.equal(input().disabled, false);
  input().onInput({ currentTarget: { value: 'new unsent draft' } });
  gate.resolve();
  assert.deepEqual(await Promise.all([pending, duplicate]), [false, false]);
  assert.equal(props().extraPanes[0].threadId, 'feature');
  assert.equal(input().value, 'new unsent draft');
  assert.deepEqual(session.comments, notes);
  assert.ok(!calls.some(([path]) => path.endsWith('/turns')));
  current = modal();
  assert.equal(current.busy, false);
  assert.equal(current.openPrimary, undefined, 'do not switch away from an unsent draft');
  assert.equal(button(panel(), 'diffFill').disabled, false);
  assert.equal(await review.openPrimary('base', 'do not overwrite'), false);
  assert.equal(input().value, 'new unsent draft');
});

test('T4: split openPrimary rejects an edit even if the draft is restored before refresh completes', async ctx => {
  const { props, child, modal } = await reviewFixture(ctx);
  const gate = Promise.withResolvers();
  mockState.hooks.refresh = () => gate.promise;
  const pending = modal().openPrimary('base', 'stale');
  for (const value of ['typed', '']) find(child(), 'textarea')[0].onInput({ currentTarget: { value } });
  gate.resolve();
  assert.equal(await pending, false);
  assert.equal(props().extraPanes[0].threadId, 'feature');
  assert.equal(modal().busy, false);
  assert.equal(await modal().openPrimary('base', 'retry'), true);
});

test('T4: stale split refresh cannot release the lock of a newer openPrimary on the same pane', async ctx => {
  const { props, child, modal } = await reviewFixture(ctx);
  const first = Promise.withResolvers(), second = Promise.withResolvers();
  mockState.hooks.refresh = () => first.promise;
  const old = modal();
  const stale = old.openPrimary('base', 'old');
  old.close();
  button(child(), 'raceDiff').onClick();
  mockState.hooks.refresh = () => second.promise;
  const reopened = modal();
  const active = reopened.openPrimary('base', 'latest');
  first.resolve();
  assert.equal(await stale, false);
  assert.equal(modal().busy, true);
  assert.equal(reopened.fill('must not interfere'), false);
  assert.equal(props().extraPanes[0].threadId, 'feature');
  second.resolve();
  assert.equal(await active, true);
  child();
  assert.equal(find(child(), 'textarea')[0].value, 'latest');
});

test('T4: failed split refresh releases the lock; a retry finishing in a different epoch cannot switch', async ctx => {
  const { state, props, modal } = await reviewFixture(ctx);
  mockState.hooks.refresh = async () => { throw new Error('offline'); };
  assert.equal(await modal().openPrimary('base', 'fail'), false);
  assert.equal(modal().busy, false);
  const gate = Promise.withResolvers();
  mockState.hooks.refresh = () => gate.promise;
  const pending = modal().openPrimary('base', 'stale');
  state.epoch++;
  gate.resolve();
  assert.equal(await pending, false);
  state.epoch--;
  assert.equal(props().extraPanes[0].threadId, 'feature');
});

test('T4: a split diff opened before repository discovery receives its live tree and can resolve on primary', async ctx => {
  const worktrees = Promise.withResolvers();
  const { props, paneId, child, modal } = await reviewFixture(ctx, 'feature', worktrees.promise);
  let current = modal();
  const panel = fixture(ctx, () => GitDiffModal(current));
  const original = props().splitDiff;
  assert.equal(current.tree, undefined);
  assert.equal(current.primaryId, undefined);
  panel();
  await setImmediate();
  assert.ok(!find(panel(), 'button').some(b => b.children === i18n.t('diffResolve')));
  worktrees.resolve();
  await setImmediate();
  current = modal();
  assert.equal(props().splitDiff, original, 'metadata should not reopen the review');
  assert.equal(original.tree, undefined);
  assert.equal(current.tree?.branch, 'hyperade/review');
  assert.equal(current.tree.task_id, 'review');
  assert.equal(current.tree, props().paneStatus[paneId].tree);
  assert.equal(current.primaryId, 'base');
  panel();
  await setImmediate();
  const resolve = button(panel(), 'diffResolve');
  assert.equal(resolve.disabled, false);
  await resolve.onClick();
  assert.equal(props().extraPanes[0].threadId, 'base-thread');
  child();
  assert.match(find(child(), 'textarea')[0].value, /src\/app\.ts/);
});

test('T4: split diff prefers one live primary/tree pair and falls back to one snapshot during rediscovery', async ctx => {
  const { props, paneId, modal } = await reviewFixture(ctx);
  const original = modal();
  const status = props().paneStatus[paneId];
  const tree = { task_id: 'fresh', branch: 'hyperade/fresh' };
  props().onPaneStatus(paneId, { ...status, primaryId: 'fresh-base', tree });
  const live = modal();
  assert.equal(live.primaryId, 'fresh-base');
  assert.equal(live.tree, tree);
  props().onPaneStatus(paneId, { ...status, primaryId: undefined, tree: undefined });
  const fallback = modal();
  assert.equal(fallback.primaryId, original.primaryId);
  assert.equal(fallback.tree, original.tree);
});

test('T4: split diff never borrows a live tree from a mismatched target, thread or workspace', async ctx => {
  const { props, paneId, modal } = await reviewFixture(ctx, 'feature', new Promise(() => {}));
  const old = modal();
  assert.equal(typeof old.openPrimary, 'function');
  const status = props().paneStatus[paneId];
  const foreign = { tree: { task_id: 'foreign', branch: 'hyperade/foreign' }, primaryId: 'other-base' };
  for (const key of ['nodeId', 'adapterId', 'threadId', 'workspaceId']) {
    props().onPaneStatus(paneId, { ...status, ...foreign, [key]: 'other-scope' });
    const current = modal();
    assert.equal(current?.tree, undefined, key);
    assert.equal(current?.primaryId, undefined, key);
    assert.equal(current?.openPrimary, undefined, key);
    assert.equal(old.fill('stale'), false, key);
  }
});

test('T4: split review actions disappear on offline, busy, restart, demo, unmount and stale async switches', async ctx => {
  const { state, agent, props, child, modal, target, split } = await reviewFixture(ctx);
  const review = modal();
  const locked = () => {
    const current = modal();
    for (const key of ['fill', 'send', 'openPrimary']) assert.equal(current[key], undefined, key);
    assert.equal(review.fill('stale'), false);
  };
  agent.online = false; locked(); agent.online = true;
  mockState.setCommanderBusy(1, target, 'git'); locked(); mockState.setCommanderBusy(1, target);
  state.running.set(mockState.threadKey(target, 'feature'), true);
  agent.steer_mode = 'restart'; locked();
  state.running.clear();
  state.demo = true; locked(); state.demo = false;
  let release;
  mockState.hooks.refresh = () => new Promise(resolve => { release = resolve; });
  const current = modal();
  const pending = current.openPrimary('base', 'stale review');
  current.close();
  button(child(), 'raceDiff').onClick();
  const reopened = modal();
  release();
  assert.equal(await pending, false);
  assert.equal(props().extraPanes[0].threadId, 'feature');
  assert.equal(current.fill('stale'), false);
  assert.equal(reopened.fill('new'), true);
  split.unmount();
  assert.equal(reopened.fill('late'), false);
});

test('T4: new split draft blocks review send and creating an isolated worktree blocks all review actions', async ctx => {
  const { child, modal } = await reviewFixture(ctx, '');
  assert.equal(typeof modal().send, 'function');
  find(child(), 'textarea')[0].onInput({ currentTarget: { value: 'pending' } });
  assert.equal(modal().send, undefined);
  assert.equal(typeof modal().fill, 'function');
  cmdControl.isolated = true;
  const locked = modal();
  for (const key of ['fill', 'send', 'openPrimary']) assert.equal(locked[key], undefined, key);
});

test('AgentPane compares race diffs concurrently, isolates results, aborts reads on close and opens the selected full diff', async ctx => {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  patchGlobal(ctx, 'localStorage', { getItem: () => null });
  ctx.mock.method(cmdControl, 'mediaMatches', q => q.startsWith('(min-width:'));
  const state = mockState.getState();
  state.nodes.push({ id: 'lab', name: 'Lab', online: true, adapters: [{ id: 'codex' }] });
  state.selection.thread = 't1';
  state.threads.set(mockState.threadKey(state.selection, 't1'), {
    approvals: [], artifacts: [], revision: 1, detail: { id: 't1', workspace_id: 'w1', messages: [] },
  });
  const pending = [], opened = [];
  const calls = mockFetch(ctx, path => {
    if (path.includes('/git/diff?')) return new Promise(resolve => pending.push(resolve));
    if (path.endsWith('/workspaces')) return [{ id: 'w1', name: 'First' }];
    if (path.includes('/threads')) return { threads: [] };
    return { online: true };
  });
  const diffs = () => calls.filter(([path]) => path.includes('/git/diff?'));
  const commander = fixture(ctx, CommanderView);
  const props = nodes(commander()).find(n => n.type === AgentPane).props;
  const race = n => ({ raceId: 'r', taskId: 'race-' + n, parentWorkspaceId: 'base', branch: 'hyperade/race-' + n });
  const second = { paneId: 'p2', nodeId: 'desk', adapterId: 'other', threadId: 't2', workspaceId: 'old' };
  let extraPanes = [second];
  const view = fixture(ctx, () => AgentPane({
    ...props, primaryRaceMeta: race(1), extraPanes, paneStatus: { p2: { workspaceId: 'w2', offline: false } },
    onOpenSplitDiff: req => opened.push(req),
  }));
  const compare = () => nodes(view()).find(n => n.type?.name === 'RaceDiffCompareDialog');
  const open = () => {
    const trigger = find(view(), 'button').find(b => b.class === 'war-mini-btn cmd-more-trigger');
    if (trigger && !trigger['aria-expanded']) trigger.onClick();
    button(view(), 'raceCompareDiffs').onClick();
    const node = compare();
    assert.ok(node);
    const dialog = fixture(ctx, () => node.type(node.props));
    assert.equal(find(dialog(), 'dialog')[0]['aria-label'], i18n.t('raceCompareTitle'));
    return dialog;
  };
  assert.equal(find(view(), 'button').some(b => b.children === i18n.t('raceCompareDiffs')), false);
  extraPanes = [
    { ...second, raceMeta: race(2) },
    { paneId: 'p3', nodeId: 'lab', adapterId: 'codex', threadId: 't3', workspaceId: 'w3', raceMeta: race(3) },
  ];
  await setImmediate();
  assert.equal(diffs().length, 0);
  const dialog = open();
  assert.deepEqual(diffs().map(([path]) => path), [
    agent + 'codex/git/diff?workspace_id=w1&scope=all&include_untracked=1',
    agent + 'other/git/diff?workspace_id=w2&scope=all&include_untracked=1',
    '/api/nodes/lab/agents/codex/git/diff?workspace_id=w3&scope=all&include_untracked=1',
  ]);
  const empty = { files: [], diff: '', additions: 0, deletions: 0 };
  const patch = { path: 'a.ts', diff: '-old\n+new', additions: 1, deletions: 1 };
  const hidden = { path: 'b.ts', diff: 'not for display', additions: 0, deletions: 0, redacted: true };
  const binary = { path: 'c.bin', diff: 'not text', additions: 0, deletions: 0, binary: true };
  pending[2](failure(503, 'offline', { message: 'Lab failed' }));
  pending[0]({ files: [patch, hidden, binary], diff: patch.diff, additions: 1, deletions: 1, truncated: true, redacted: true, binary: true });
  await setImmediate();
  const columns = find(dialog(), 'section');
  assert.deepEqual(columns.map(s => s['data-race-compare-key']), ['primary', 'p2', 'p3']);
  const [first, waiting, failed] = columns.map(s => s.children);
  assert.deepEqual(find(first, 'span').filter(s => s.class === 'badge').map(s => s.children),
    [i18n.t('raceCompareFiles', { count: 3 }), '+1', '-1', i18n.t('shortPatch'), i18n.t('hiddenPatch'), i18n.t('binaryPatch')]);
  assert.deepEqual(find(first, 'pre').map(p => p.children), [patch.diff, i18n.t('hiddenPatch'), i18n.t('binaryPatch')]);
  assert.equal(find(waiting, 'p')[0].children, i18n.t('reading'));
  assert.equal(find(failed, 'notice')[0].error, true);
  assert.equal(find(failed, 'notice')[0].children, 'Lab failed');
  pending[1](empty);
  await setImmediate();
  assert.equal(find(find(dialog(), 'section')[1].children, 'p')[0].children, i18n.t('emptyPatch'));

  button(dialog(), 'raceCompareRefresh').onClick();
  dialog();
  const signals = diffs().slice(3).map(call => call[3]);
  assert.equal(signals.length, 3);
  assert.ok(signals.every(s => !s.aborted));
  button(dialog(), 'close').onClick();
  assert.equal(compare(), undefined);
  dialog.unmount();
  assert.ok(signals.every(s => s.aborted));
  for (const resolve of pending.slice(3)) resolve(empty);
  await setImmediate();
  // The fixture retains hook slots after cleanup, so late writes would replace the loading state.
  assert.deepEqual(find(dialog(), 'p').map(p => p.children), Array(3).fill(i18n.t('reading')));

  const reopened = open();
  button(find(reopened(), 'section')[1].children, 'raceCompareOpenFull').onClick();
  assert.equal(compare(), undefined);
  reopened.unmount();
  assert.deepEqual(opened, [{
    paneId: 'p2', epoch: 1, target: { node: 'desk', adapter: 'other' }, workspaceId: 'w2', thread: 't2',
    tree: { task_id: 'race-2', branch: 'hyperade/race-2' }, request: {},
  }]);
});

test('RaceDiffCompareDialog uses raceMeta.workspaceId before thread detail loads and never falls back to parentWorkspaceId', async ctx => {
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  patchGlobal(ctx, 'localStorage', { getItem: () => null });
  ctx.mock.method(cmdControl, 'mediaMatches', q => q.startsWith('(min-width:'));
  let serial = 0;
  ctx.mock.method(crypto, 'getRandomValues', bytes => bytes.fill(++serial));
  const state = mockState.getState();
  state.nodes.push({ id: 'lab', name: 'Lab', online: true, adapters: [{ id: 'codex' }] });
  const calls = mockFetch(ctx, (path, method, body) => {
    if (path.endsWith('/worktrees') && method === 'POST') {
      return { ...body, workspace_id: 'child-' + body.task_id, branch: 'hyperade/' + body.task_id };
    }
    if (path.endsWith('/turns')) return { thread_id: 't-' + body.workspace_id };
    if (path.includes('/git/diff?')) return { files: [], diff: '', additions: 0, deletions: 0 };
    if (path.endsWith('/workspaces')) return [{ id: 'base', name: 'Base' }];
    if (path.includes('/threads')) return { threads: [] };
    return { online: true };
  });
  // FanoutModal records the created child workspaceId inside raceMeta for every launched pane.
  const launched = [];
  const fanout = fixture(ctx, () => FanoutModal({
    sourceNodeId: 'desk', sourceWorkspaceId: 'base', epoch: 1, maxCols: 3,
    onLaunched: panes => launched.push(...panes), close: () => {},
  }));
  const boxes = find(fanout(), 'input');
  boxes[0].onChange();
  boxes[1].onChange();
  find(fanout(), 'textarea')[0].onInput({ currentTarget: { value: 'race' } });
  await setImmediate();
  await submit(fanout());
  fanout.unmount();
  assert.equal(launched.length, 2);
  for (const item of launched) {
    assert.equal(item.raceMeta.parentWorkspaceId, 'base');
    assert.equal(item.raceMeta.workspaceId, item.workspaceId);
    assert.notEqual(item.raceMeta.workspaceId, 'base');
  }
  // CommanderView preserves raceMeta.workspaceId on primaryRaceMeta without thread detail loaded.
  const cmdView = fixture(ctx, CommanderView);
  const fanoutNode = nodes(cmdView()).find(n => n.type === AgentPane);
  fanoutNode.props.onOpenFanout({ workspaceId: 'base' });
  const modalNode = nodes(cmdView()).find(n => n.props?.onLaunched);
  modalNode.props.onLaunched(launched);
  const launchedProps = nodes(cmdView()).find(n => n.type === AgentPane).props;
  assert.equal(launchedProps.primaryRaceMeta.workspaceId, launched[0].workspaceId);
  assert.equal(state.selection.workspace, '');
  const diffs = () => calls.filter(([path]) => path.includes('/git/diff?')).map(([path]) => path);
  const withMeta = fixture(ctx, () => AgentPane(launchedProps));
  withMeta();
  await setImmediate();
  find(withMeta(), 'button').find(b => b.class === 'war-mini-btn cmd-more-trigger').onClick();
  button(withMeta(), 'raceCompareDiffs').onClick();
  const cmp1 = nodes(withMeta()).find(n => n.type?.name === 'RaceDiffCompareDialog');
  const d1 = fixture(ctx, () => cmp1.type(cmp1.props));
  const d1Tree = d1();
  assert.deepEqual(diffs(), [
    agent + `codex/git/diff?workspace_id=${launched[0].workspaceId}&scope=all&include_untracked=1`,
    agent + `other/git/diff?workspace_id=${launched[1].workspaceId}&scope=all&include_untracked=1`,
  ]);
  assert.equal(button(find(d1Tree, 'section')[0].children, 'raceCompareOpenFull').disabled, true);
  assert.equal(button(find(d1Tree, 'section')[1].children, 'raceCompareOpenFull').disabled, false);
  d1.unmount();
  withMeta.unmount();

  // When raceMeta.workspaceId is absent and no child thread workspace is confirmed (or equals parentWorkspaceId), skip readGitDiff.
  const before = calls.length;
  state.selection = { node: 'desk', adapter: 'codex', workspace: '', thread: 't-pending' };
  const withoutMeta = fixture(ctx, () => AgentPane({
    ...launchedProps,
    selection: state.selection,
    primaryRaceMeta: { raceId: 'r', taskId: 'race-1', parentWorkspaceId: 'base', branch: 'hyperade/race-1' },
    extraPanes: [
      { paneId: 'p2', nodeId: 'desk', adapterId: 'other', threadId: 't2', workspaceId: 'w2',
        raceMeta: { raceId: 'r', taskId: 'race-2', parentWorkspaceId: 'base', branch: 'hyperade/race-2' } },
      { paneId: 'p3', nodeId: 'lab', adapterId: 'codex', threadId: 't3', workspaceId: 'base',
        raceMeta: { raceId: 'r', taskId: 'race-3', parentWorkspaceId: 'base', branch: 'hyperade/race-3' } },
    ],
    paneStatus: {},
  }));
  withoutMeta();
  await setImmediate();
  find(withoutMeta(), 'button').find(b => b.class === 'war-mini-btn cmd-more-trigger').onClick();
  button(withoutMeta(), 'raceCompareDiffs').onClick();
  const cmp2 = nodes(withoutMeta()).find(n => n.type?.name === 'RaceDiffCompareDialog');
  const d2 = fixture(ctx, () => cmp2.type(cmp2.props));
  const d2Tree = d2();
  const afterCalls = calls.slice(before).filter(([path]) => path.includes('/git/diff?')).map(([path]) => path);
  assert.deepEqual(afterCalls, [agent + 'other/git/diff?workspace_id=w2&scope=all&include_untracked=1']);
  const cols = find(d2Tree, 'section');
  assert.deepEqual(cols.map(c => c['data-unresolved']), ['true', undefined, 'true']);
  for (const idx of [0, 2]) {
    assert.equal(find(cols[idx].children, 'p')[0].children, i18n.t('raceCompareWorkspacePending'));
    assert.equal(button(cols[idx].children, 'raceCompareOpenFull').disabled, true);
  }
  button(d2Tree, 'raceCompareRefresh').onClick();
  d2();
  const refreshed = calls.slice(before).filter(([path]) => path.includes('/git/diff?')).map(([path]) => path);
  assert.equal(refreshed.some(path => path.includes('workspace_id=base') || path.includes('workspace_id=&')), false);
  assert.equal(refreshed.length, 2);
  d2.unmount();
  withoutMeta.unmount();

  // Primary "Full diff" stays disabled and blocked when activeWorkspaceId differs from raceMeta.workspaceId.
  const sel = { node: 'desk', adapter: 'codex', workspace: '', thread: 't-mismatch' };
  const tKey = mockState.threadKey(sel, 't-mismatch');
  state.selection = sel;
  state.threads.set(tKey, {
    approvals: [], artifacts: [], revision: 1, detail: { id: 't-mismatch', workspace_id: 'ws-parent', messages: [] },
  });
  const mismatchView = fixture(ctx, () => AgentPane({
    ...launchedProps,
    selection: sel,
    primaryRaceMeta: { raceId: 'r', taskId: 'race-1', parentWorkspaceId: 'ws-parent', workspaceId: 'ws-child', branch: 'hyperade/race-1' },
    extraPanes: [
      { paneId: 'p2', nodeId: 'desk', adapterId: 'other', threadId: 't2', workspaceId: 'ws-other',
        raceMeta: { raceId: 'r', taskId: 'race-2', parentWorkspaceId: 'ws-parent', workspaceId: 'ws-other', branch: 'hyperade/race-2' } },
    ],
    paneStatus: {},
  }));
  mismatchView();
  await setImmediate();
  find(mismatchView(), 'button').find(b => b.class === 'war-mini-btn cmd-more-trigger').onClick();
  button(mismatchView(), 'raceCompareDiffs').onClick();
  const cmp3 = nodes(mismatchView()).find(n => n.type?.name === 'RaceDiffCompareDialog');
  const d3 = fixture(ctx, () => cmp3.type(cmp3.props));
  const primaryBtn = button(find(d3(), 'section')[0].children, 'raceCompareOpenFull');
  assert.equal(primaryBtn.disabled, true);
  primaryBtn.onClick();
  const openDiffModal = () => nodes(mismatchView()).find(n => n.type === 'lazy' && 'readCheckpoint' in (n.props ?? {}));
  assert.ok(nodes(mismatchView()).find(n => n.type?.name === 'RaceDiffCompareDialog'));
  assert.equal(openDiffModal(), undefined);
  // Even a stale callback claiming canOpenFull=true is blocked while activeWorkspaceId is ws-parent.
  cmp3.props.onOpenFull({ ...cmp3.props.targets[0], canOpenFull: true });
  assert.equal(openDiffModal(), undefined);
  d3.unmount();

  state.threads.set(tKey, {
    approvals: [], artifacts: [], revision: 2, detail: { id: 't-mismatch', workspace_id: 'ws-child', messages: [] },
  });
  const cmp4 = nodes(mismatchView()).find(n => n.type?.name === 'RaceDiffCompareDialog');
  const d4 = fixture(ctx, () => cmp4.type(cmp4.props));
  const matchedBtn = button(find(d4(), 'section')[0].children, 'raceCompareOpenFull');
  assert.equal(matchedBtn.disabled, false);
  matchedBtn.onClick();
  assert.equal(nodes(mismatchView()).find(n => n.type?.name === 'RaceDiffCompareDialog'), undefined);
  assert.equal(openDiffModal()?.props.workspaceId, 'ws-child');
  d4.unmount();
  mismatchView.unmount();
});

test('CommanderView closes projectDialog and resets S2 state on target switch, isolates treeTask on first render, blocks busy closePrimary, and guards same-tuple uploads/receipts', async ctx => {
  const storage = new Map();
  patchGlobal(ctx, 'localStorage', {
    getItem: k => storage.get(k) ?? null,
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: k => storage.delete(k),
  });
  patchGlobal(ctx, 'FormData', class {
    constructor(form) { this.map = new Map(Object.entries(form?._fields ?? {})); }
    get(k) { return this.map.get(k) ?? ''; }
    has(k) { return Boolean(this.map.get(k)); }
  });
  patchGlobal(ctx, 'requestAnimationFrame', () => 0);
  mockState.resetState();
  ctx.after(() => mockState.resetState());
  cmdControl.repoCalls = [];
  cmdControl.artifactCloses = 0;
  cmdControl.mediaMatches = q => q === '(min-width:1280px)';
  cmdControl.isolated = false;
  const roster = [
    { id: 'desk', name: 'Desk', online: true, adapters: [{ id: 'codex', capabilities: { workspaces: true, media: true, models: true } }, { id: 'other', capabilities: { workspaces: true, models: true } }] },
    { id: 'lab', name: 'Lab', online: true, adapters: [{ id: 'codex', capabilities: { workspaces: true } }] },
  ];
  mockState.getState().nodes = roster;
  let resolveUpload, resolveTurn, failWorktree = false;
  const calls = mockFetch(ctx, (path, method) => {
    if (path.includes('/workspaces') && method === 'POST') return { id: 'ws-created', name: 'Created' };
    if (path.includes('/workspaces')) return [{ id: 'w1', name: 'W1' }];
    if (path.includes('/threads')) return { threads: [] };
    if (path.includes('/health')) return { online: true, capabilities: { workspaces: true, media: true, models: true } };
    if (path.includes('/models')) return { default_model: 'm1', models: [{ id: 'm1', label: 'M1', efforts: ['low'] }, { id: 'm2', label: 'M2', efforts: ['high'] }] };
    if (path.includes('/media')) return new Promise(r => { resolveUpload = r; });
    if (path.endsWith('/worktrees')) return failWorktree ? Promise.reject(new TypeError('lost')) : { task_id: 'tk', workspace_id: 'wt', branch: 'hyperade/tk' };
    if (path.endsWith('/turns')) return resolveTurn === 'hold' ? new Promise(r => { resolveTurn = r; }) : { thread_id: 't-new' };
    return { ok: true };
  });

  // #1, S2 & #8: projectDialog closes/resets, byProject resets, artifact closes, stale submit aborts, treeTask doesn't leak to B.
  let target = { node: 'desk', adapter: 'codex' };
  let selection = { node: 'desk', adapter: 'codex', workspace: '', thread: '' };
  mockState.getState().selection = selection;
  let primaryPaneId = 'primary', activePaneId = 'primary';
  let promotedState;
  const consumed = [];
  const makePaneProps = () => ({
    target, selection, epoch: 1, offline: false,
    node: roster.find(r => r.id === target.node),
    agent: roster.find(r => r.id === target.node).adapters.find(a => a.id === target.adapter),
    roster, computeOnly: [], reviews: { sessions: new Map() },
    maxCols: 2, primaryPaneId, promotedState, extraPanes: [], focusedPaneId: 'primary', indexCollapsed: false,
    workspaceTick: 0, sendingPanes: [], paneStatus: {},
    isPaneSending: () => false, isSplitPaneOffline: () => false, isSplitDiffCurrent: () => false,
    getPaneLocal: () => undefined, getPrimaryPaneId: () => activePaneId,
    onConsumePromoted: seq => { consumed.push(seq); promotedState = undefined; },
    onAddNode: () => {}, onManage: () => {}, onToggleIndex: () => {}, onToggleSplit: () => {},
    onAddPane: () => {}, onClosePrimary: () => {}, onFocusPane: () => {}, onUpdatePane: () => {},
    onClosePane: () => {}, onPaneSending: () => {}, onPaneLocal: () => {}, onPaneStatus: () => {},
    onOpenHandoff: () => {}, onOpenFanout: () => {}, onOpenSplitDiff: () => {}, onCloseSplitDiff: () => {},
    onClearPrimaryRace: () => {}, onNotice: () => {},
  });
  const paneView = fixture(ctx, () => AgentPane(makePaneProps()));
  let tree = paneView();
  await setImmediate();
  // Attach mock refs for projectDialog & projectForm.
  const dialogNode = nodes(tree).find(n => n.type === 'dialog' && n.props.class === 'project-dialog');
  const formNode = nodes(dialogNode).find(n => n.type === 'form');
  let dialogCloses = 0, formResets = 0;
  dialogNode.ref.current = { open: false, showModal() { this.open = true; }, close() { this.open = false; dialogCloses++; } };
  formNode.ref.current = { reset() { formResets++; } };
  // Toggle byProject on (S2) and open project dialog (#1).
  find(paneView(), 'button').find(b => b.children?.[1] === i18n.t('byProject')).onClick();
  assert.equal(find(paneView(), 'button').find(b => b.children?.[1] === i18n.t('byProject'))['aria-pressed'], true);
  find(paneView(), 'button').find(b => b['aria-label'] === i18n.t('newProject')).onClick();
  assert.equal(dialogNode.ref.current.open, true);
  // Seed a failed treeTask on desk/codex for #8.
  cmdControl.isolated = true;
  failWorktree = true;
  find(paneView(), 'textarea')[0].onInput({ currentTarget: { value: 'iso-fail' } });
  find(paneView(), 'form').find(f => !f.class).onSubmit({ preventDefault() {} });
  await setImmediate();
  // Switch target to lab/codex: #1 dialog closes, S2 byProject & artifact reset, #8 repo never queried with w1.
  cmdControl.repoCalls = [];
  target = { node: 'lab', adapter: 'codex' };
  selection = { node: 'lab', adapter: 'codex', workspace: '', thread: '' };
  mockState.getState().selection = selection;
  const switchedTree = paneView();
  assert.equal(cmdControl.repoCalls.some(([n, , id]) => n === 'lab' && id === 'w1'), false);
  assert.equal(dialogCloses, 1);
  assert.equal(dialogNode.ref.current.open, false);
  assert.equal(formResets >= 2, true);
  assert.equal(cmdControl.artifactCloses >= 1, true);
  assert.equal(find(paneView(), 'button').find(b => b.children?.[1] === i18n.t('byProject'))['aria-pressed'], false);
  // Submitting the stale project dialog form on lab does NOT POST /workspaces.
  nodes(nodes(switchedTree).find(n => n.type === 'dialog')).find(n => n.type === 'form')
    .props.onSubmit({ preventDefault() {}, currentTarget: { _fields: { name: 'WrongHost' } } });
  await setImmediate();
  assert.equal(calls.some(([p, m]) => p.includes('/workspaces') && m === 'POST'), false);

  // #3: same-tuple promotion clears staged media, discards in-flight upload and ignores stale startTurn receipt.
  cmdControl.isolated = false;
  target = { node: 'desk', adapter: 'codex' };
  selection = { node: 'desk', adapter: 'codex', workspace: '', thread: '' };
  mockState.getState().selection = selection;
  const sameView = fixture(ctx, () => AgentPane(makePaneProps()));
  sameView();
  await setImmediate();
  const fileInput = find(sameView(), 'input').find(i => i.type === 'file');
  fileInput.onChange({ currentTarget: { files: [{ name: 'a.txt', size: 10 }], value: '' } });
  await setImmediate();
  resolveUpload(Response.json({ media_id: 'm-old', name: 'a.txt', size: 10 }));
  await setImmediate();
  assert.ok(find(sameView(), 'div').some(d => d.class === 'cmd-staged'));
  // Start a second upload (pending) and a turn (pending), then promote synchronously to pane-2 on same tuple!
  resolveUpload = undefined;
  find(sameView(), 'input').find(i => i.type === 'file').onChange({ currentTarget: { files: [{ name: 'b.txt', size: 10 }], value: '' } });
  await setImmediate();
  const staleUploadResolve = resolveUpload;
  // Switch activePaneId synchronously as handleClosePrimary does.
  activePaneId = 'pane-2';
  staleUploadResolve(Response.json({ media_id: 'm-late', name: 'b.txt', size: 10 }));
  await setImmediate();
  primaryPaneId = 'pane-2';
  const promotedTree = sameView();
  assert.equal(find(promotedTree, 'div').some(d => d.class === 'cmd-staged'), false);
  // Now test stale startTurn receipt on same tuple after synchronous promotion, and confirm no leaked media_ids.
  mockState.log.selections.length = 0;
  resolveTurn = 'hold';
  find(sameView(), 'textarea')[0].onInput({ currentTarget: { value: 'old turn' } });
  find(sameView(), 'form').find(f => !f.class).onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.equal(calls.filter(([p]) => p.endsWith('/turns')).at(-1)[2].media_ids, undefined);
  const staleTurnResolve = resolveTurn;
  activePaneId = 'pane-3';
  staleTurnResolve(Response.json({ thread_id: 't-stale-old' }));
  await setImmediate();
  assert.equal(mockState.log.selections.length, 0);

  // #5, #6 & #12 via real CommanderView + AgentPane!
  mockState.resetState();
  mockState.getState().nodes = roster;
  mockState.getState().selection = { node: 'desk', adapter: 'codex', workspace: '', thread: '' };
  storage.set('hyperade:model:desk:other', JSON.stringify({ model: 'm2', effort: 'high' }));
  resolveTurn = undefined;
  const cmdView = fixture(ctx, () => CommanderView());
  const getAgentProps = () => nodes(cmdView()).find(n => n.type === AgentPane).props;
  getAgentProps().onToggleSplit();
  const extra = getAgentProps().extraPanes[0];
  assert.equal(extra.adapterId, 'other');
  // #5: primary busy blocks handleClosePrimary and disables close button with splitPaneBusy title.
  mockState.setCommanderBusy(1, { node: 'desk', adapter: 'codex' }, 'send');
  const busyPrimaryProps = getAgentProps();
  const apBusy = fixture(ctx, () => AgentPane(busyPrimaryProps));
  const closeBtn1 = find(apBusy(), 'button').find(b => b['aria-label'] === i18n.t('splitClosePane'));
  assert.equal(closeBtn1.disabled, true);
  assert.equal(closeBtn1.title, i18n.t('splitPaneBusy'));
  busyPrimaryProps.onClosePrimary();
  assert.equal(getAgentProps().primaryPaneId, 'primary');
  assert.ok(find(cmdView(), 'notice').some(n => n.children === i18n.t('splitPaneBusy')));
  // #5: next-primary secondary pane sending also blocks handleClosePrimary.
  mockState.setCommanderBusy(1, { node: 'desk', adapter: 'codex' }, undefined);
  getAgentProps().onPaneSending(extra.paneId, true);
  getAgentProps().onClosePrimary();
  assert.equal(getAgentProps().primaryPaneId, 'primary');
  getAgentProps().onPaneSending(extra.paneId, false);
  // #6: seed secondary paneLocal with trailing-space draft and retry context (no model/effort).
  const retryCtx = JSON.stringify({ prompt: 'hello', workspace_id: 'w1' });
  getAgentProps().onPaneStatus(extra.paneId, { workspaceId: 'w1', offline: false });
  getAgentProps().onPaneLocal(extra.paneId, {
    draft: 'hello ',
    retry: { context: retryCtx, id: 'req-keep-1', workspaceId: 'w1', model: '', effort: '' },
  });
  // Later workspace status drift must not change the workspace pinned when retry was created.
  getAgentProps().onPaneStatus(extra.paneId, { workspaceId: 'w2', offline: false });
  getAgentProps().onClosePrimary();
  const afterPromote = getAgentProps();
  assert.equal(afterPromote.primaryPaneId, extra.paneId);
  assert.equal(afterPromote.promotedState?.draft, 'hello');
  assert.equal(afterPromote.promotedState?.scope, JSON.stringify([extra.paneId, 'desk', 'other', '', 'w1']));
  // #12: mount AgentPane #1, verify promotedState is applied AND consumed (cleared in parent).
  let ap1Props = getAgentProps();
  const ap1 = fixture(ctx, () => AgentPane(ap1Props));
  ap1();
  await setImmediate();
  ap1Props = getAgentProps();
  assert.equal(ap1Props.promotedState, undefined);
  assert.equal(find(ap1(), 'textarea')[0].value, 'hello');
  // #6: retry submit reuses exact request_id despite saved m2/high in localStorage.
  // Also flush a render with catalog loaded before asserting retry preserves request_id without model/effort.
  ap1();
  await setImmediate();
  const pickerNode = nodes(ap1()).find(n => n.type?.name === 'ModelPicker');
  assert.ok(pickerNode?.props.catalog.models.some(m => m.id === 'm2'));
  assert.equal(pickerNode.props.model, '');
  assert.equal(pickerNode.props.effort, '');
  const turnsBefore = calls.filter(([p]) => p.endsWith('/turns')).length;
  find(ap1(), 'form').find(f => !f.class).onSubmit({ preventDefault() {} });
  await setImmediate();
  const retryBody = calls.filter(([p]) => p.endsWith('/turns'))[turnsBefore][2];
  assert.equal(retryBody.request_id, 'req-keep-1');
  assert.equal(retryBody.prompt, 'hello');
  assert.equal(retryBody.model, undefined);
  assert.equal(retryBody.effort, undefined);
  assert.equal(storage.get('hyperade:model:desk:other'), JSON.stringify({ model: 'm2', effort: 'high' }));
  // #12: unmount & remount AgentPane #2 in the same epoch -> stale promoted draft is NOT restored.
  ap1.unmount();
  mockState.getState().selection = { node: 'desk', adapter: 'other', workspace: 'w1', thread: '' };
  const ap2Props = getAgentProps();
  assert.equal(ap2Props.promotedState, undefined);
  const ap2 = fixture(ctx, () => AgentPane(ap2Props));
  ap2();
  assert.equal(find(ap2(), 'textarea')[0].value, '');
});
