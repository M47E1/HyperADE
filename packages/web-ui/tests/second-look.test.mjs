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
    nodes: [
      { id: 'local', name: 'Local', online: true, adapters: [
        { id: 'codex', display_name: 'Codex', online: true },
        { id: 'claude-code', display_name: 'Claude Code', online: true },
        { id: 'ro-bot', display_name: 'RO Bot', online: true, capabilities: { read_only_enforced: true } },
      ] },
      { id: 'peer', name: 'Peer', online: true, adapters: [{ id: 'codex', online: true }] },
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
  assert.equal(SECOND_LOOK_MAX_FOCUS, 1000);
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
