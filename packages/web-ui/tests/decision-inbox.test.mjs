import assert from 'node:assert/strict';
import test from 'node:test';
import { readFile } from 'node:fs/promises';
import { apiUrl, i18n, moduleUrl, typesUrl } from './load.mjs';

function walk(node, out = []) {
  if (!node || typeof node !== 'object') return out;
  if (Array.isArray(node)) {
    for (const child of node) walk(child, out);
    return out;
  }
  out.push(node);
  if (node.props?.children !== undefined) walk(node.props.children, out);
  return out;
}

const baseItem = {
  id: 'dec-1',
  source: 'adapter',
  kind: 'approval',
  node_id: 'local',
  adapter_id: 'codex',
  thread_id: 't1',
  epoch: 1,
  request_id: 'req-1',
  title: 'Run tests',
  summary: 'pytest -q',
  options_json: '[]',
  options: [],
  risk_level: 'normal',
  filtered: false,
  status: 'pending',
  reason: '',
  created_at: 1,
  settled_at: 'N/A',
};

test('DecisionInbox stays lazy, inert, free of left accent borders, and has no batch approve or allow_always', async () => {
  const read = name => readFile(new URL('../src/views/' + name, import.meta.url), 'utf8');
  const inboxSrc = await read('DecisionInbox.tsx');
  const inboxCss = await read('decisionInbox.css');
  const topbarSrc = await read('TopbarTools.tsx');
  const updateCss = await read('update.css');
  assert.doesNotMatch(inboxSrc, /dangerouslySetInnerHTML|innerHTML|border-(?:left|inline-start)|borderLeft|borderInlineStart/i);
  assert.doesNotMatch(inboxSrc, /approve\s*all|batch[-_ ]?approve|always allow in this room/i);
  assert.doesNotMatch(inboxCss, /border-(?:left|inline-start)|border-l\b/i);
  assert.doesNotMatch(updateCss, /border-(?:left|inline-start)|border-l\b/i);
  assert.match(await read('../uiCore.tsx'), /DecisionInbox = lazy\(\(\) => withScope\('modals', import\('\.\/views\/DecisionInbox'\)\)\)/);
  assert.doesNotMatch(topbarSrc, /DecisionInbox/);
  assert.match(await read('../App.tsx'), /import \{[^}]*DecisionInbox[^}]*\} from '\.\/uiCore'/);
  assert.match(topbarSrc, /disabled=\{demo \|\| disabled\}/);
});

const mod = await import(await moduleUrl('views/DecisionInbox.tsx', {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/hooks': import.meta.resolve('preact/hooks'),
  '../api': apiUrl, '../ui': 'data:text/javascript,export function Modal(p){return p;}export function Notice(p){return {type:"Notice",props:p};}',
}, src => src.replace("import './decisionInbox.css';", '')));

test('T4: structured and free-text answers honor secret metadata without masking the optional reason', () => {
  for (const flag of [{ isSecret: true }, { secret: true }, { type: 'password' }, {}]) {
    const type = Object.keys(flag).length ? 'password' : 'text';
    for (const fields of [flag, { options: [{ id: 'first', ...flag }, { id: 'second' }] }]) {
      const item = { ...baseItem, kind: 'question', ...fields };
      const inputs = walk(mod.DecisionItemCard({ item, busy: false, answersById: {}, reason: '', freeAnswer: '' }))
        .filter(n => n.type === 'input');
      assert.deepEqual(inputs.map(n => n.props.type), fields.options ? [type, 'text', 'text'] : [type, 'text']);
      assert.ok(inputs.every(n => n.props.autoComplete === 'off'));
    }
  }
});

test('question IDs matching prototype keys require own string answers and survive JSON submission', () => {
  const ids = ['constructor', 'toString', '__proto__'];
  const item = { ...baseItem, kind: 'question', options: ids.map(id => ({ id })) };
  const card = walk(mod.DecisionItemCard({ item, busy: false, answersById: {}, reason: '', freeAnswer: '' }));
  assert.deepEqual(card.filter(n => n.type === 'input').map(n => n.props.value), ['', '', '', '']);
  assert.equal(card.find(n => n.type === 'button').props.disabled, true);
  const answers = Object.fromEntries(ids.map(id => [id, ' ' + id + ' ']));
  assert.equal(mod.buildAnswerPayload(item, '', Object.create(answers)), undefined);
  assert.equal(mod.buildAnswerPayload(item, '', { ...answers, constructor: 1 }), undefined);
  const payload = mod.buildAnswerPayload(item, '', answers);
  assert.equal(Object.getPrototypeOf(payload), Object.prototype);
  assert.deepEqual(JSON.parse(JSON.stringify(payload)), Object.fromEntries(ids.map(id => [id, { answers: [id] }])));
});

test('DecisionItemCard disables accept/answer for filtered items, hides allow_always, and maps answers', async () => {
  await i18n.setLocale('en');
  // Filtered approval: Accept disabled, Decline/Cancel enabled, warning notice rendered.
  const submitted = [];
  const filteredTree = mod.DecisionItemCard({
    item: { ...baseItem, filtered: true, risk_level: 'high' },
    busy: false, reason: '', freeAnswer: '', answersById: {},
    onReason: () => {}, onFreeAnswer: () => {}, onQuestionAnswer: () => {},
    onSubmit: (d, a) => submitted.push([d, a]),
  });
  const nodes = walk(filteredTree);
  const buttons = nodes.filter(n => n.type === 'button');
  const byLabel = Object.fromEntries(buttons.map(b => [b.props.children, b]));
  assert.equal(byLabel.Accept.props.disabled, true);
  assert.equal(byLabel.Decline.props.disabled, false);
  assert.equal(byLabel.Cancel.props.disabled, false);
  byLabel.Accept.props.onClick();
  byLabel.Decline.props.onClick();
  assert.deepEqual(submitted, [['decline', undefined]]);
  assert.ok(nodes.some(n => n.props?.error === true && String(n.props.children).includes('filtered')));

  // ACP allow_always options are never offered in the inbox.
  const safe = mod.safeChoiceOptions({
    ...baseItem,
    options: [
      { optionId: 'once', name: 'Allow once', kind: 'allow_once' },
      { optionId: 'always', name: 'Allow always', kind: 'allow_always' },
      { optionId: 'forever', kind: 'allow_forever' },
      { optionId: 'persist', kind: 'always' },
      { optionId: 'no', name: 'Reject', kind: 'reject_once' },
    ],
  });
  assert.deepEqual(safe.map(o => o.optionId), ['once', 'no']);

  // Question payload maps structured question IDs and free-text fallback.
  const qItem = {
    ...baseItem, kind: 'question',
    options: [{ id: 'env', question: 'Environment?' }],
  };
  assert.equal(mod.buildAnswerPayload(qItem, '', {}), undefined);
  assert.deepEqual(mod.buildAnswerPayload(qItem, '', { env: 'prod' }), { env: { answers: ['prod'] } });
  assert.equal(mod.buildAnswerPayload({ ...baseItem, kind: 'question' }, '  ok  ', {}), 'ok');
  assert.equal(mod.riskBadgeClass('critical'), 'badge danger');
  assert.equal(mod.riskBadgeClass('medium'), 'badge warning');
  assert.equal(mod.riskBadgeClass('normal'), 'badge');

  // Filtered question disables Answer button and hides answer inputs.
  const filteredQ = walk(mod.DecisionItemCard({
    item: { ...qItem, filtered: true },
    busy: false, reason: '', freeAnswer: 'x', answersById: { env: 'secret' },
    onReason: () => {}, onFreeAnswer: () => {}, onQuestionAnswer: () => {},
    onSubmit: () => {},
  }));
  const answerBtn = filteredQ.find(n => n.type === 'button' && n.props.children === 'Answer');
  assert.equal(answerBtn.props.disabled, true);
  assert.equal(filteredQ.filter(n => n.type === 'input').length, 1); // Only the optional reason input.
});

test('inbox.updated passes the SSE allowlist and dispatches only from Hub in live mode', async t => {
  const win = new EventTarget();
  Object.assign(globalThis, { window: win, location: { hash: '#topology', origin: 'http://example.test' } });
  t.after(() => { delete globalThis.window; delete globalThis.location; });
  const state = await import(await moduleUrl('state.ts', {
    './api': apiUrl, './types': typesUrl,
  }));
  const encoder = new TextEncoder();
  let controller;
  const response = new Response(new ReadableStream({ start(c) { controller = c; } }), {
    status: 200, headers: { 'Content-Type': 'text/event-stream' },
  });
  let demo = false;
  t.mock.method(globalThis, 'fetch', async url => {
    if (url.startsWith('/api/events')) return response;
    return Response.json({ nodes: [], demo_mode: demo, event_cursor: 0 });
  });
  await state.refreshMesh();
  const close = state.connectEvents(state.getState().epoch);
  t.after(() => { close(); controller.close(); });
  await new Promise(r => setImmediate(r));
  const counts = [];
  win.addEventListener('inbox.updated', e => counts.push(e.detail?.pending_count));
  const send = obj => controller.enqueue(encoder.encode('data: ' + JSON.stringify(obj) + '\n\n'));
  send({ seq: 1, type: 'inbox.updated', node_id: 'peer', adapter_id: 'codex', ts: '2026-12-01T00:00:00Z', payload: { pending_count: 9 } });
  send({ seq: 2, type: 'approval.external', node_id: 'hub', adapter_id: 'mcp', ts: '2026-12-01T00:00:00Z', payload: { status: 'pending' } });
  // A repeated sequence must be dropped: approval.external advanced the cursor without incrementing the badge.
  send({ seq: 2, type: 'inbox.updated', node_id: 'hub', adapter_id: 'system', ts: '2026-12-01T00:00:00Z', payload: { pending_count: 8 } });
  send({ seq: 3, type: 'inbox.updated', node_id: 'hub', adapter_id: 'system', ts: '2026-12-01T00:00:00Z', payload: { pending_count: 3 } });
  await new Promise(r => setTimeout(r, 20));
  assert.deepEqual(counts, [3]);
});
