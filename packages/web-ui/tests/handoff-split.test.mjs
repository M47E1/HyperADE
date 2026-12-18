import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

const hUrl = await moduleUrl('splitHelpers.ts');
const {
  clampExtraPanes, clampSplitPanes, eligibleHostNodes, filterPaneEvents, formatPatchSummary,
  HANDOFF_MAX_ITEMS, HANDOFF_MAX_ITEM_CHARS, HANDOFF_MAX_NEXT_CHARS, handoffErrorKey, isSplitDiffValid,
  makeRaceTaskId, matchesPaneEvent, maxSplitColumns, parseHandoffLines, resolveRedirectThread,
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
  assert.equal(handoffErrorKey(413, undefined, 'apply'), 'handoffErrTooLarge');
  assert.equal(handoffErrorKey(409, 'repo_ref_mismatch', 'prepare'), 'handoffErrPrepareMismatch');
  assert.equal(handoffErrorKey(409, 'repo_ref_mismatch', 'apply'), 'handoffErrRepoMismatch');
  assert.match(handoffErrorMessage(new ApiError(413, 'x', 'payload_too_large'), 'prepare'), /256 KiB/);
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
`);
const { fixture } = await import(hooks);
const opsUrl = await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl });
const uiUrl = data('export const Modal = "dialog", Notice = "notice";');
const stateUrl = data(`
  const blank = { approvals: [], artifacts: [], revision: 0 };
  const defaultNodes = () => [{ id: 'desk', name: 'Desk', online: true, adapters: ['codex', 'other', 'third'].map(id => ({ id })) }];
  const state = { epoch: 1, demo: false, recovery: 0, nodes: defaultNodes(), threads: new Map(), busy: new Map(), running: new Map() };
  export const log = { receipts: [], controls: [], refreshes: [], busy: [] };
  export let hooks = {};
  export function resetState(overrides = {}) {
    state.epoch = 1; state.demo = false; state.recovery = 0;
    state.nodes = defaultNodes(); state.threads = new Map(); state.busy = new Map(); state.running = new Map();
    Object.assign(state, overrides);
    log.receipts.length = 0; log.controls.length = 0; log.refreshes.length = 0; log.busy.length = 0;
    hooks = {};
  }
  export const getState = () => state;
  export const useStore = select => select(state);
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
    if (hooks.refresh) return hooks.refresh(target, id, epoch);
  };
`);
const mockState = await import(stateUrl);
const worktreeUrl = await moduleUrl('views/WorktreeBadge.tsx', {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/hooks': hooks,
  '../api': apiUrl, '../commanderOpsApi': opsUrl, '../ui': uiUrl,
});
const { WorktreeBadge } = await import(worktreeUrl);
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
  '../IconsExtra': data('export const ArrowLeftRight = "i", ArrowUp = "i", FolderKanban = "i", RefreshCw = "i";'),
  '../ReplyArtifacts': data('export const Artifacts = "div", useArtifactPreview = () => ({ open: () => {}, modal: null });'),
  './MessageBlocks': data('export const checkpointSeq = () => undefined, finalProjection = () => false, MessageBlocks = "div", splitHistory = (m = []) => ({ earlier: [], tail: m }), turnMessages = t => t;'),
};
const { default: SplitAgentPane } = await import(await moduleUrl('views/SplitAgentPane.tsx', splitDeps));
// Exercise the real race controls and redirect effect without mounting the chat feed.
const { RaceBar, follow } = await import(await moduleUrl('views/SplitAgentPane.tsx', deps, source => `
  ${source.slice(0, source.indexOf('type ApprovalViewProps'))}
  export function follow(pane, live, onChange) {
    ${source.slice(source.indexOf('  const onChangeRef ='), source.indexOf('  useEffect(', source.indexOf('live.redirect')))}
  }
`));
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
    if (path.includes('/other/workspaces')) return Response.json([{ id: 'ws-other', name: 'Other' }]);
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
  const view = fixture(ctx, () => HandoffModal({ source: { ...pane, paneId: 'p' }, epoch: 1, close: () => {}, onComplete: handler }));
  view();
  await setImmediate();
  assert.equal(button(view(), 'handoffConfirm').disabled, false);
  // Trigger mismatch on 'other', check consent, then switch adapter to 'third' while workspaces stay pending.
  await submit(view());
  find(view(), 'input')[2].onChange({ currentTarget: { checked: true } });
  // Uncheck useWorktree -> mismatch & consent must reset immediately.
  find(view(), 'input')[0].onChange({ currentTarget: { checked: false } });
  assert.equal(find(view(), 'input').length, 2);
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
  assert.equal(secondBody.use_worktree, false);
  assert.equal('allow_base_mismatch' in secondBody, false);
  handler = result => completed.push(result);
  view();
  resolveApply(Response.json({ workspace_id: 'ws-third-out', thread_id: 't-new', warnings: [] }));
  await setImmediate();
  assert.deepEqual(completed, [{ paneId: 'p', nodeId: 'desk', adapterId: 'third', workspaceId: 'ws-third-out', threadId: 't-new', warnings: [] }]);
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
  const changes = [], live = {};
  const render = fixture(ctx, () => follow(pane, live, (patch, expected) => changes.push({ patch, expected })));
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
