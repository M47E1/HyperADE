import assert from 'node:assert/strict';
import test from 'node:test';
import ts from 'typescript';
import { apiUrl, i18n, i18nUrl, localeUrl, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

const { controlTurn } = await import(apiUrl);
const { answerApproval, readModels, createWorkspace, startTurn, turnConflict, unpairPeer, uploadMedia, MAX_MEDIA_SIZE } = await import(routeApiUrl);
const { isAdapterId, agentDisplay } = await import(typesUrl);
const loadCard = async url => import(await moduleUrl('views/CommanderView.tsx', {
  '../i18n': url, 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
}, source => "import { t, translationFailed } from '../i18n';\n" + ts.createSourceFile('CommanderView.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  .statements.find(row => ts.isFunctionDeclaration(row) && row.name?.text === 'ApprovalCard').getText()));
const { ApprovalCard } = await loadCard(i18nUrl);
const nodes = value => Array.isArray(value) ? value.flatMap(nodes) : value?.props ? [value, ...nodes(value.props.children)] : [];
const buttons = card => nodes(card).filter(node => node.type === 'button');

function mockApi(t, reply) {
  const requests = [];
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: { origin: 'http://localhost' } });
  t.after(() => {
    if (saved) Object.defineProperty(globalThis, 'location', saved);
    else delete globalThis.location;
  });
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    requests.push({ url, ...init });
    const value = reply(url, init);
    return value instanceof Response ? value : Response.json(value);
  });
  return requests;
}

test('attachment upload uses raw bytes and a single Unicode-safe encoding, preserving the suffix', async t => {
  const requests = mockApi(t, (_, { body }) => ({ media_id: 'upload-a', name: 'saved.png', size: body.size }));
  const signal = new AbortController().signal;
  const short = new File(['x'], '项目 100%.png');
  const long = new File(['abc'], `${'袋😀'.repeat(107)}.png`);
  for (const file of [short, long]) await uploadMedia('local', file, signal);
  const [a, b] = requests;
  const header = 'X-HyperADE-Media-Name';
  assert.equal(a.url, '/api/nodes/local/media');
  assert.equal(a.method, 'POST');
  assert.equal(a.headers.get('Content-Type'), 'application/octet-stream');
  assert.equal(a.headers.get(header), encodeURIComponent(short.name));
  assert.equal(b.body, long);
  assert.equal(b.signal, signal);
  const wireName = b.headers.get(header);
  assert.ok(wireName.length <= 1500);
  assert.ok(wireName.length > 1485);
  const name = decodeURIComponent(wireName);
  assert.ok(name.endsWith('.png'));
  assert.ok(long.name.startsWith(name.slice(0, -4)));
  await assert.rejects(uploadMedia('local', { size: MAX_MEDIA_SIZE + 1 }, signal), /25 M(?:i)?B/);
  assert.equal(requests.length, 2);
});

test('adapter IDs validate at the boundary, with built-in labels and custom fallback', () => {
  for (const id of ['codex', 'agy-acp', 'claude-code', 'opencode', 'gemini-cli', 'kimi-code', 'qwen-code', 'pi-rpc', 'dsh']) {
    assert.equal(isAdapterId(id), true);
    assert.notEqual(agentDisplay(id, 'ignored'), 'ignored');
  }
  for (const id of ['', 'X', 'bad/id', 'bad%2fid', '..', 'codex\n', 'a'.repeat(33), '_x', null]) assert.equal(isAdapterId(id), false);
  assert.equal(isAdapterId('x'.repeat(32)), true);
  assert.equal(agentDisplay('extra_acp-2', 'Fixture ACP'), 'Fixture ACP');
  assert.equal(agentDisplay('extra_acp-2'), 'extra_acp-2');
  assert.equal(agentDisplay('constructor'), 'constructor');
  assert.throws(() => readModels({ node: 'local', adapter: '../bad' }), /代理 ID/);
});

test('ACP buttons render the summary and post exact option IDs; Pi and Codex retain their controls', async t => {
  const requests = mockApi(t, () => ({ ok: true }));
  const target = { node: 'desk', adapter: 'extra_acp-2' };
  const approval = { request_id: 'p', summary: 'Review /tmp/fixture', options: [
    { optionId: 'approve/a', name: 'Once', kind: 'allow_once' }, { optionId: 'reject/b', name: 'Never', kind: 'reject_always' },
    { optionId: 'persist', name: 'Persistent', kind: 'allow_always' },
    { optionId: 'forever', name: 'Forever', kind: 'allow_forever' },
    { optionId: 'always', name: 'Always', kind: 'always' },
  ] };
  const answer = decision => answerApproval(target, 'task/a', approval.request_id, decision);
  const card = ApprovalCard({ approval, busy: false, answer });
  assert.ok(nodes(card).some(node => node.type === 'p' && node.props.children === approval.summary));
  assert.deepEqual(buttons(card).map(node => node.props.children), ['Once', 'Never']);
  await buttons(card)[1].props.onClick();
  assert.equal(requests[0].url, '/api/nodes/desk/agents/extra_acp-2/threads/task%2Fa/approve');
  assert.deepEqual(JSON.parse(requests[0].body), { request_id: 'p', decision: { optionId: 'reject/b' } });
  assert.deepEqual(buttons(ApprovalCard({ approval: { request_id: 'pi' }, confirm: true, answer })).map(n => n.props.children), ['是', '否']);
  const codex = ApprovalCard({ approval: { request_id: 'q', questions: [{ id: 'q', question: 'Prompt?' }] }, answer });
  assert.equal(buttons(codex)[0].props.type, 'submit');
});

test('T4: filtered approvals allow only decline, including ACP options and input forms', () => {
  for (const fields of [
    {}, { options: [{ optionId: 'once', kind: 'allow_once' }, { optionId: 'reject', kind: 'reject_once' }] },
    { questions: [{ id: 'q1' }, { id: 'q2', options: [{ label: 'one' }] }] },
    { method: 'item/tool/requestUserInput', questions: [] },
  ]) {
    const sent = [];
    const props = { approval: { ...fields, filtered: true }, answer: action => sent.push(action) };
    const card = ApprovalCard({ ...props, busy: false });
    const rows = nodes(card);
    assert.ok(rows.some(n => n.props.class === 'badge danger' && n.props.children === i18n.t('filteredApproval')));
    assert.ok(rows.some(n => n.props.role === 'alert' && n.props.children === i18n.t('filteredApprovalWarning')));
    const inputs = rows.filter(n => ['input', 'select'].includes(n.type));
    assert.equal(inputs.length, fields.questions?.length ?? 0);
    assert.ok(inputs.every(n => n.props.disabled));
    const actions = buttons(card).map(n => n.props);
    assert.deepEqual(actions.map(b => b.children), [i18n.t(fields.questions ? 'submitAnswer' : 'once'), i18n.t('decline')]);
    assert.deepEqual(actions.map(b => b.disabled), [true, false]);
    card.props.onSubmit({ preventDefault() {} });
    actions[0].onClick?.();
    actions[1].onClick();
    assert.deepEqual(sent, ['decline']);
    assert.ok(buttons(ApprovalCard({ ...props, busy: true })).every(n => n.props.disabled));
  }
});

test('approval paths, decision labels and retry hint survive missing Commander dictionaries', async () => {
  const url = await localeUrl(source => source.replace(/import\('\.\/commander\/(?:en|zh-CN)'\)/g, "Promise.reject(Error('missing'))"));
  const rt = await import(url);
  const { ApprovalCard } = await loadCard(url);
  await rt.withScope('commander', Promise.resolve());
  const approval = { cwd: '/work/a $& {x}', grantRoot: '/allowed/{root}/src', command: ['inspect', '--all'] };
  for (const locale of ['zh-CN', 'en']) {
    await rt.setLocale(locale);
    const card = ApprovalCard({ approval, busy: false, answer: () => assert.fail('unexpected decision') });
    const rows = nodes(card);
    const paths = rows.filter(row => row.props.class === 'muted').map(row => row.props.children.at(-1));
    assert.deepEqual(paths, [approval.cwd, approval.grantRoot]);
    assert.match(rows.find(row => row.props.role === 'alert').props.children, /重试|retry/);
    assert.equal(buttons(card)[0].props.children, locale === 'en' ? 'Approve once' : '仅批准本次');
    const fallback = rt.t('namedError', { name: approval.cwd, error: approval.grantRoot });
    assert.ok(fallback.includes(approval.cwd) && fallback.includes(approval.grantRoot));
  }
});

test('write lease preserves sequence zero and distinguishes conflict errors; unpair uses a JSON body', async t => {
  const requests = mockApi(t, (url, init) => url.endsWith('/steer') && init.body.includes('conflict')
    ? Response.json({ error: 'stale_turn_seq' }, { status: 409 }) : { unpaired: true, node_id: 'desk', remote_revoked: false });
  const target = { node: 'desk', adapter: 'pi-rpc' };
  const turn = { thread_id: 'task', prompt: 'Go', request_id: 'a', expected_turn_seq: 0 };
  await startTurn(target, turn);
  await controlTurn(target, 'task', 'stop', undefined, 1);
  await controlTurn(target, 'task', 'steer', 'Continue', 2);
  await assert.rejects(controlTurn(target, 'task', 'steer', 'conflict', 2), error => /另一客户端更新/.test(turnConflict(error)));
  assert.deepEqual(await unpairPeer('desk'), { unpaired: true, node_id: 'desk', remote_revoked: false });
  assert.equal(requests.at(-1).url, '/api/mesh/unpair');
  assert.deepEqual(requests.map(row => JSON.parse(row.body)), [turn, { expected_turn_seq: 1 },
    { text: 'Continue', expected_turn_seq: 2 }, { text: 'conflict', expected_turn_seq: 2 }, { node_id: 'desk' }]);
});

test('Commander API sends the exact workspace, model and attached-turn contracts', async t => {
  const requests = mockApi(t, url => url.endsWith('/models') ? { models: [], default_model: 'sonnet' } : {});
  const target = { node: 'local', adapter: 'claude-code' };
  const workspace = { name: '截图', parent_id: 'root', git_init: true };
  const turn = { prompt: 'Review', workspace_id: 'created', model: 'sonnet', effort: 'high', media_ids: ['upload-a'], request_id: 'request-a' };
  assert.equal((await readModels(target)).default_model, 'sonnet');
  await createWorkspace(target, workspace);
  await createWorkspace(target, { name: 'default parent', git_init: false });
  await startTurn(target, turn);
  const path = '/api/nodes/local/agents/claude-code/';
  assert.deepEqual(requests.map(row => [row.url, row.method, row.body && JSON.parse(row.body)]), [
    [path + 'models', undefined, undefined],
    [path + 'workspaces', 'POST', workspace],
    [path + 'workspaces', 'POST', { name: 'default parent', git_init: false }],
    [path + 'turns', 'POST', turn],
  ]);
});
