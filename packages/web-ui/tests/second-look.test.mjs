import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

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
const splitUrl = await moduleUrl('splitHelpers.ts');
const uiUrl = data('export const Modal = "dialog", Notice = "notice";');
const stateUrl = data(`
  export const state = {
    epoch: 1, demo: false, mesh: { self: { id: 'local' } },
    selection: { node: 'local', adapter: 'codex', thread: 't' },
    nodes: [
      { id: 'local', name: 'Local', online: true, adapters: [
        { id: 'codex', display_name: 'Codex', online: true },
        { id: 'claude-code', display_name: 'Claude Code', online: true },
        { id: 'ro-bot', display_name: 'RO Bot', online: true, capabilities: { read_only_enforced: true } },
      ] },
      { id: 'peer', name: 'Peer', online: true, adapters: [
        { id: 'codex', online: true, read_only_mode: 'enforced' },
        { id: 'agy-acp', online: true, capabilities: { approvals: true } },
      ] },
    ],
  };
  export const getState = () => state;
  export const useStore = sel => sel(state);
  export const beginWrite = () => () => {};
`);
const { requestSecondLook } = await import(opsUrl);
const { ApiError } = await import(apiUrl);
const {
  default: SecondLookModal,
  SECOND_LOOK_MAX_FOCUS,
  classifyAdapterReadOnly,
  secondLookErrorInfo,
  secondLookTargetReasonKey,
} = await import(await moduleUrl('views/SecondLookModal.tsx', {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
  'preact/hooks': hooks,
  '../api': apiUrl,
  '../commanderOpsApi': opsUrl,
  '../splitHelpers': splitUrl,
  '../state': stateUrl,
  '../types': typesUrl,
  '../ui': uiUrl,
}));
const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const walk = v => Array.isArray(v) ? v.flatMap(walk) : v?.props ? [v, ...walk(v.props.children)] : [];
const textOf = v => typeof v === 'string' || typeof v === 'number' ? String(v) : Array.isArray(v) ? v.map(textOf).join('') : v?.props ? textOf(v.props.children) : '';

const { default: CommanderView, secondLookReplyIndex, jumps } = await import(await moduleUrl('views/CommanderView.tsx', {
  '../draftStore': await moduleUrl('draftStore.ts'),
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
  'preact/hooks': hooks, '../state': stateUrl, '../splitHelpers': splitUrl,
}, source => `
  import { useState, useMemo, useCallback, useRef, useEffect } from 'preact/hooks';
  import { saveSelection, readSavedSelection, saveDraft, readDraft } from '../draftStore';
  const useLayoutEffect = useEffect;
  import { getState, useStore } from '../state';
  import { hasAvailableAgents } from '../onboarding';
  import { clampExtraPanes, maxSplitColumns } from '../splitHelpers';
  const AgentPane = 'pane', Suspense = 'suspense', SecondLookModal = 'review';
  const useMedia = q => q.includes('min-width'), threadKey = (_, id) => id, canonicalThread = (_, __, id) => id;
  let next = 0;
  export const jumps = [];
  const newId = () => String(++next), selectCommander = dest => jumps.push(dest);
  export ${source.slice(source.indexOf('function secondLookReplyIndex('), source.indexOf('export function ModelPicker('))}
  ${source.slice(source.indexOf('export default function CommanderView('), source.indexOf('function resolveRaceWorkspace('))}
`));

function mockApi(ctx, reply) {
  const calls = [];
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { origin: 'http://localhost' } });
  ctx.after(() => saved ? Object.defineProperty(globalThis, 'location', saved) : delete globalThis.location);
  ctx.mock.method(globalThis, 'fetch', async (url, init) => {
    const body = init.body && JSON.parse(init.body);
    calls.push([url, init.method ?? 'GET', body]);
    const res = await reply(url, body, calls.length);
    return res instanceof Response ? res : Response.json(res);
  });
  return calls;
}

await i18n.setLocale('en');

test('Second Look selects only a completed final text row across history and the current turn', () => {
  const assistant = (text, flags) => ({ role: 'assistant', text, ...flags });
  const rows = [assistant('done'), { role: 'user', text: 'next' }, assistant('interim'), assistant('answer')];
  assert.equal(secondLookReplyIndex({ messages: rows, running: true }, true), 0);
  assert.equal(secondLookReplyIndex({ messages: rows, running: false }, false), 3);
  assert.equal(secondLookReplyIndex({ messages: rows.slice(2), running: true }, true), -1);
  assert.equal(secondLookReplyIndex({ messages: [assistant('unknown')] }, false), -1);
  assert.equal(secondLookReplyIndex({ messages: [
    assistant('draft', { final: false }), assistant('answer', { status: 'completed' }),
  ] }, false), 1);
  const byId = [assistant('done', { turn_id: 'a' }), assistant('interim', { turn_id: 'b' }),
    assistant('still running', { turn_id: 'b', final: true })];
  assert.equal(secondLookReplyIndex({ messages: byId, running: true }, true), 0);
  for (const flags of [{ status: 'failed' }, { turn_status: 'cancelled' }, { status: 'streaming' },
    { completed: false }, { final: false }, { streaming: true }]) {
    assert.equal(secondLookReplyIndex({ messages: [...rows, assistant('bad', flags)], running: false }, false), 0);
  }
  const blocks = [{ kind: 'tool_call', summary: 'command', output: 'output' }];
  assert.equal(secondLookReplyIndex({ messages: [assistant('', { blocks })], running: false }, false), -1);
  assert.equal(secondLookReplyIndex({ messages: [assistant('tool call × 1', { blocks })], running: false }, false), -1);
  for (const key of ['type', 'kind']) {
    const row = assistant('', { blocks: [...blocks, { [key]: 'text', text: 'plain' }] });
    assert.equal(secondLookReplyIndex({ messages: [row], running: false }, false), 0);
  }
});

test('a stale split action leaves panes, drafts, retry, and main pane untouched when full', ctx => {
  const render = fixture(ctx, CommanderView);
  const props = type => walk(render()).find(n => n.type === type).props;
  const source = { nodeId: 'local', adapterId: 'codex', threadId: 't' };
  const result = { review_node_id: 'local', review_adapter_id: 'claude-code', review_thread_id: 'review' };
  props('pane').onOpenSecondLook(source);
  props('review').onOpenReview(result, 'split');
  assert.equal(props('pane').extraPanes[0].threadId, 'review');
  props('pane').onOpenSecondLook(source);
  const stale = props('review');
  assert.equal(stale.canSplit, true);
  props('pane').onAddPane();
  const { extraPanes, onPaneLocal } = props('pane');
  const last = extraPanes.at(-1).paneId;
  const local = { draft: 'keep me', retry: { requestId: 'keep this too' } };
  onPaneLocal(last, local);
  assert.equal(props('review').canSplit, false);
  stale.onOpenReview({ ...result, review_thread_id: 'new' }, 'split');
  assert.deepEqual(props('pane').extraPanes, extraPanes);
  assert.equal(props('pane').getPaneLocal(last), local);
  assert.deepEqual(jumps, []);
  assert.equal(props('review').canSplit, false);
  props('review').onOpenReview({ ...result, review_thread_id: 'new' }, 'jump');
  assert.deepEqual(jumps.map(dest => dest.thread), ['new']);
});

test('requestSecondLook encodes thread IDs and omits blank optional strings', async ctx => {
  const calls = mockApi(ctx, () => ({
    review_node_id: 'local', review_adapter_id: 'claude-code', review_thread_id: 'r1',
    read_only_mode: 'prompt_only', truncated: false, warnings: [],
  }));
  await requestSecondLook({ node: 'local', adapter: 'codex' }, 'dir/a b', {
    target_node_id: '  ', target_adapter_id: 'claude-code', focus: '  ', include_diff: false,
  });
  assert.deepEqual(calls, [[
    '/api/nodes/local/agents/codex/threads/dir%2Fa%20b/second-look',
    'POST',
    { target_adapter_id: 'claude-code', include_diff: false },
  ]]);
});

test('read-only classification and error parsing are honest and strict', () => {
  assert.equal(classifyAdapterReadOnly({ id: 'codex', capabilities: { approvals: true } }), 'prompt_only');
  assert.equal(classifyAdapterReadOnly({ id: 'claude-code', capabilities: { read_only: true } }), 'prompt_only');
  assert.equal(classifyAdapterReadOnly({ id: 'ro', capabilities: { read_only_enforced: true } }), 'enforced');
  assert.equal(classifyAdapterReadOnly({ id: 'ro', read_only_mode: 'enforced' }), 'enforced');
  assert.equal(classifyAdapterReadOnly({ id: 'agy-acp', capabilities: { read_only_enforced: true, approvals: false } }), 'prompt_only');
  assert.equal(classifyAdapterReadOnly({ id: 'ro', read_only_mode: 'enforced', skip_permissions: true }), 'prompt_only');

  assert.deepEqual(secondLookErrorInfo(new ApiError(409, 'x', 'target_confirmation_required', { reason: 'cross_node' })),
    { kind: 'target', reason: 'cross_node' });
  assert.deepEqual(secondLookErrorInfo(new ApiError(409, 'x', 'sensitive_confirmation_required', { warnings: ['w1', 2] })),
    { kind: 'sensitive', warnings: ['w1'] });
  assert.equal(secondLookErrorInfo(new ApiError(403, 'x', 'forbidden')).key, 'secondLookErrForbidden');
  assert.equal(secondLookErrorInfo(new ApiError(413, 'x', 'payload_too_large')).key, 'secondLookErrTooLarge');
  assert.equal(secondLookTargetReasonKey('skip_permissions'), 'secondLookConfirmSkipPerm');
  assert.equal(secondLookTargetReasonKey('cross_node_and_skip_permissions'), 'secondLookConfirmBoth');
  assert.equal(secondLookTargetReasonKey('cross_node'), 'secondLookConfirmCrossNode');
  assert.equal(secondLookTargetReasonKey('target_changed'), 'secondLookConfirmChanged');
  assert.equal(SECOND_LOOK_MAX_FOCUS, 1000);
});

test('remote same-node AGY cannot rely on cached approvals or retain confirmation after a change', async ctx => {
  mockApi(ctx, () => Response.json({ error: 'target_confirmation_required', reason: 'target_changed' }, { status: 409 }));
  const render = fixture(ctx, () => SecondLookModal({
    source: { nodeId: 'peer', adapterId: 'codex', threadId: 't' }, epoch: 1, canSplit: false,
  }));
  const submit = () => walk(render()).find(n => n.props.type === 'submit');
  assert.equal(submit().props.disabled, true);
  walk(render()).filter(n => n.props.type === 'checkbox').at(-1).props.onChange({ currentTarget: { checked: true } });
  assert.equal(submit().props.disabled, false);
  walk(render()).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.match(textOf(render()), /confirm again/);
  assert.equal(submit().props.disabled, true);
});

test('SecondLookModal requires cross-node and sensitive confirmations before opening the review thread', async ctx => {
  const calls = mockApi(ctx, (_url, body) => {
    if (!body.confirm_sensitive) {
      return Response.json({ error: 'sensitive_confirmation_required', warnings: ['Possible secrets in diff'] }, { status: 409 });
    }
    return Response.json({
      review_node_id: 'peer', review_adapter_id: 'codex', review_thread_id: 'rev-9',
      read_only_mode: 'prompt_only', truncated: true, warnings: ['Possible secrets in diff'],
    }, { status: 201 });
  });
  const opened = [];
  const render = fixture(ctx, () => SecondLookModal({
    source: { nodeId: 'local', adapterId: 'codex', threadId: 't/1' },
    epoch: 1, canSplit: true, close: () => {}, onOpenReview: (r, mode) => opened.push([r.review_thread_id, mode]),
  }));

  let tree = render();
  assert.match(textOf(tree), /Prompt-only soft read-only/);
  const [nodeSelect] = walk(tree).filter(n => n.type === 'select');
  nodeSelect.props.onChange({ currentTarget: { value: 'peer' } });
  tree = render();
  assert.match(textOf(tree), /Prompt-only soft read-only/);
  assert.doesNotMatch(textOf(tree), /Hard read-only enforced/);

  // Cross-node submit is disabled until confirmTarget is checked.
  const submitBtn = t => walk(t).find(n => n.type === 'button' && n.props.type === 'submit');
  assert.equal(submitBtn(tree).props.disabled, true);
  const targetBox = walk(tree).filter(n => n.type === 'input' && n.props.type === 'checkbox').at(-1);
  targetBox.props.onChange({ currentTarget: { checked: true } });
  tree = render();
  assert.equal(submitBtn(tree).props.disabled, false);

  // First submit gets 409 sensitive_confirmation_required.
  walk(tree).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
  await setImmediate();
  tree = render();
  assert.match(textOf(tree), /Possible secrets in diff/);
  assert.equal(submitBtn(tree).props.disabled, true);

  // Confirm sensitive and resubmit -> 201.
  const sensitiveBox = walk(tree).filter(n => n.type === 'input' && n.props.type === 'checkbox').at(-1);
  sensitiveBox.props.onChange({ currentTarget: { checked: true } });
  tree = render();
  walk(tree).find(n => n.type === 'form').props.onSubmit({ preventDefault() {} });
  await setImmediate();
  tree = render();
  assert.equal(calls.length, 2);
  assert.equal(calls[1][2].confirm_target, true);
  assert.equal(calls[1][2].confirm_sensitive, true);
  assert.match(textOf(tree), /rev-9/);

  walk(tree).find(n => n.type === 'button' && textOf(n) === 'Open in split view').props.onClick();
  assert.deepEqual(opened, [['rev-9', 'split']]);
});

test('SecondLookModal is lazy-loaded, free of left accent borders/raw HTML/CJK, and i18n keys match', async () => {
  const [modal, view] = await Promise.all(['views/SecondLookModal.tsx', 'views/CommanderView.tsx'].map(read));
  assert.match(view, /SecondLookModal = lazy\(.*import\('\.\/SecondLookModal'\)\)/);
  assert.match(modal, /\[confirmTarget,\s*setConfirmTarget\]\s*=\s*useState\(false\)/);
  assert.match(modal, /\[confirmSensitive,\s*setConfirmSensitive\]\s*=\s*useState\(false\)/);
  assert.doesNotMatch(modal, /border-(?:left|inline-start)|borderLeft|borderInlineStart|dangerouslySetInnerHTML|innerHTML|[\u3400-\u9fff]/);
  const dict = async loc => JSON.parse((await read(`i18n/commander/${loc}.ts`)).replace(/^[^\{]*|\s*;?\s*$/g, ''));
  const [en, zh] = await Promise.all([dict('en'), dict('zh-CN')]);
  const keys = obj => Object.fromEntries(Object.entries(obj).filter(([k]) => k.startsWith('secondLook'))
    .map(([k, v]) => [k, (v.match(/\{\w+\}/g) ?? []).sort()]));
  assert.ok(Object.keys(keys(en)).length >= 20);
  assert.deepEqual(keys(en), keys(zh));
});
