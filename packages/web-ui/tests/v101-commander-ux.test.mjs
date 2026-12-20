import assert from 'node:assert/strict';
import { getEventListeners } from 'node:events';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import ts from 'typescript';
import { apiUrl, i18n, moduleUrl } from './load.mjs';

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const view = name => read('views/' + name + '.tsx');
const data = source => 'data:text/javascript;base64,' + Buffer.from(source).toString('base64');
const deps = {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
  'preact/hooks': import.meta.resolve('preact/hooks'), '../api': apiUrl,
  '../ui': data('export const Modal = "dialog", Notice = "notice";'),
};
const nodes = v => Array.isArray(v) ? v.flatMap(nodes) : v?.props ? [v, ...nodes(v.props.children)] : [];
const find = (v, type) => nodes(v).filter(n => n.type === type).map(n => n.props);
const flush = () => act(async () => { await setImmediate(); });
const fixtures = new WeakMap();
function fixture(ctx) {
  if (!fixtures.has(ctx)) {
    const mounted = new Set(), restore = [];
    fixtures.set(ctx, { mounted, restore });
    // node:test runs after hooks in registration order. All roots need the same DOM until unmount.
    ctx.after(() => {
      try { for (const paint of mounted) paint.close(); }
      finally { for (const reset of restore.reverse()) reset(); }
    });
  }
  return fixtures.get(ctx);
}
function mount(ctx, fn) {
  if (!globalThis.document) globals(ctx, { document: new EventTarget() });
  const { mounted } = fixture(ctx);
  const root = {};
  let tree;
  function Probe() { tree = fn(); return null; }
  const paint = () => { act(() => render(h(Probe), root)); return tree; };
  paint.close = () => { if (mounted.delete(paint)) act(() => render(null, root)); };
  mounted.add(paint);
  paint();
  return paint;
}
function globals(ctx, values) {
  const { restore } = fixture(ctx);
  for (const [key, value] of Object.entries(values)) {
    const old = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, value });
    restore.push(() => old ? Object.defineProperty(globalThis, key, old) : delete globalThis[key]);
  }
}

await i18n.withScope('commander', Promise.resolve());
await i18n.withScope('modals', Promise.resolve());
await i18n.setLocale('en');
const commander = await view('CommanderView');
const ui = await import(await moduleUrl('views/CommanderView.tsx', deps, source => {
  const ast = ts.createSourceFile('CommanderView.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const fn = name => ast.statements.find(s => ts.isFunctionDeclaration(s) && s.name.text === name).getText();
  const exports = ['threadListStatus', 'isOfflineError', 'searchShortcut', 'contextChoice', 'exportThread'];
  return [
    "import { t, translationFailed } from '../i18n'; import { segment } from '../api';",
    ...exports.map(name => 'export ' + fn(name)), fn('ApprovalCard'),
    'export function bind({getState, getThreadState, threadKey, eventVersion, answerApproval, dismissApproval, refreshThread, saveDetail}) {',
    fn('submitApproval'), 'return submitApproval; }',
  ].join('\n');
}));

test('QA-P2-04: localize offline failures, not identifiers; search beats offline only for a real query', async () => {
  for (const msg of ['offline', ' CODEX Offline ', 'agent_offline']) assert.ok(ui.isOfflineError(msg));
  for (const msg of ['work/offline', 'offline.md', 'Server unavailable']) assert.ok(!ui.isOfflineError(msg));
  for (const size of [undefined, 0]) {
    assert.equal(ui.threadListStatus('  ', size, true, 'offline'), 'agentOffline');
    assert.equal(ui.threadListStatus('abc', size, true, 'offline'), 'noMatch');
  }
  assert.equal(ui.threadListStatus('x', 1, true, ''), undefined);
  assert.equal(ui.threadListStatus('x', undefined, false, ''), 'loadingThreads');
  assert.equal(ui.threadListStatus('x', undefined, false, '403'), undefined);
  assert.equal(ui.threadListStatus('', 0, false, ''), 'emptyThreads');
  assert.match(commander, /threadListStatus\(search, listed\?\.length, listOffline/);
  assert.doesNotMatch(commander + await view('SplitAgentPane'), /t\('offline'\)/);
});

test('QA-P2-05: live Task Digest is discoverable, jumps to a scoped thread and rechecks busy/demo', async ctx => {
  const stateUrl = data('export const store = {mesh:{},usage:new Map(),selection:{node:"old",workspace:"private"}};'
    + 'export const useStore=f=>f(store), getState=()=>store, getCommanderBusy=s=>s.busy, selectCommander=s=>store.selection=s;');
  const { store } = await import(stateUrl);
  const { default: Badge, reportedUsage } = await import(await moduleUrl('views/UsageBadge.tsx', {
    ...deps, '../state': stateUrl, '../icons': data('export const Activity = "i";'),
    'preact/compat': data('export const lazy=()=>"digest", Suspense="div";'),
  }));
  const health = { usage: { today: { turns: 8 }, week: { turns: 50 } } };
  assert.deepEqual(reportedUsage(health), { today: 8, week: 50 });
  assert.deepEqual(reportedUsage({ stats: { today: 0, week: 0 } }), { today: 0, week: 0 });
  for (const today of [51, -1, '8', NaN, 0.1]) assert.equal(reportedUsage({ usage: { today, week: 50 } }), undefined);
  store.usage.set('seen', { time: Date.now(), outcome: 'done' });
  const paint = mount(ctx, () => Badge({ health, loaded: 5 }));
  const launch = find(paint(), 'button')[0];
  assert.ok(launch.children.includes('Task Digest'));
  assert.match(launch.title, /8 \/ 50/);
  act(() => launch.onClick());
  const nav = find(paint(), 'digest')[0];
  const { DigestSections } = await import(await moduleUrl('views/TaskDigest.tsx', deps));
  const row = { id: 1, node_id: 'desk', adapter_id: 'codex', thread_id: 'a/b', title: '<raw> & $&' };
  const digest = { progress: [row, { ...row, id: 2, thread_id: 'N/A' }], waiting: [], stuck: [], generated_at: 1 };
  const [valid, invalid] = find(DigestSections({ digest, ...nav }), 'button');
  assert.equal(valid.children, row.title);
  assert.ok(invalid.disabled && invalid.title);
  invalid.onClick();
  for (const key of ['busy', 'switching', 'demo']) { store[key] = true; valid.onClick(); store[key] = false; }
  assert.equal(store.selection.workspace, 'private');
  act(() => valid.onClick());
  assert.deepEqual(store.selection, { node: 'desk', adapter: 'codex', thread: 'a/b', workspace: '', intent: 'chat' });
  assert.equal(find(paint(), 'dialog').length, 0);
  delete health.usage;
  store.usage.clear();
  assert.match(find(paint(), 'button')[0].title, /Loaded threads.*5/);
  store.demo = true;
  act(() => find(paint(), 'button')[0].onClick());
  assert.equal(find(paint(), 'digest').length, 0);
});

test('global search has a mobile path and a separate shortcut; IME, Ctrl+K, replay and Alt are inert', () => {
  const key = { key: 'F', ctrlKey: true, shiftKey: true };
  assert.ok(ui.searchShortcut(key));
  assert.ok(ui.searchShortcut({ ...key, key: 'f', ctrlKey: false, metaKey: true }));
  for (const change of [{ key: 'k' }, { shiftKey: false }, { ctrlKey: false }, { altKey: true }, { repeat: true },
    { defaultPrevented: true }, { isComposing: true }, { keyCode: 229 }]) assert.ok(!ui.searchShortcut({ ...key, ...change }));
  assert.match(commander, /aria-keyshortcuts="Control\+Shift\+F Meta\+Shift\+F"[^>]*[\s\S]*?<Search [^>]+\/>\{t\('globalSearch'\)\}/);
  assert.match(commander, /\(mobile \|\| indexCollapsed\) && globalSearchButton/);
  assert.match(commander, /removeEventListener\('keydown', keydown\)/);
  assert.doesNotMatch(commander, /<(?:Network|Save)\b/);
});

test('Diff gutters advertise annotations; the number, side and untrusted snippet survive a click', async ctx => {
  const { default: Diff } = await import(await moduleUrl('views/DiffPane.tsx', {
    ...deps, 'preact/compat': data('export const memo = fn => fn;'),
    '../diffParser': data('export * from ' + JSON.stringify(await moduleUrl('diffParser.ts')) +
      '; export const parseUnified=text=>text?[{old:7,new:8,text,kind:"context"}]:[];'),
  }));
  const file = { path: 'a\\b.ts', diff: '<x> + y' };
  const drafts = new Map();
  const paint = mount(ctx, () => Diff({ file, drafts, comments: [], disabled: false }));
  const buttons = find(paint(), 'button');
  assert.equal(buttons.length, 2);
  assert.deepEqual(buttons.map(b => b.children[1]), [7, 8]);
  assert.ok(buttons.every(b => b.title === b['aria-label'] && b.children[0].props.children === '+'));
  act(() => buttons[1].onClick());
  assert.deepEqual(drafts.get(file.path).note, { path: file.path, side: 'new', line: 8, snippet: file.diff, comment: '' });
  file.binary = true;
  assert.equal(find(mount(ctx, () => Diff({ file, drafts, comments: [], disabled: false }))(), 'button').length, 0);
});

test('Git warning controls keep managed-worktree, confirmation, path and stale capability guards', async () => {
  const git = await view('GitDiffModal');
  assert.match(git, /!branch && [^\n]*cmdDiffManagedOnly/);
  for (const kind of ['discard', 'merge', 'push']) assert.match(git, new RegExp("setConfirm\\(\\{ kind: '" + kind + "'"));
  assert.match(git, /class="danger" style=\{danger\}[^>]*[\s\S]*?onClick=\{discard\}/);
  assert.match(git, /autoFocus=\{confirm.kind !== 'pr'\}/);
  assert.match(git, /cmdDiffConfirm/);
  assert.match(git, /if \(!confirm \|\| locked \|\| !isStillValid\(\)\) return/);
  assert.match(git, /patch\?\.path_separator[\s\S]*?!patch\?\.files\.some\(literal\)/);
});

const inbox = await import(await moduleUrl('views/DecisionInbox.tsx', deps, src => src.replace("import './decisionInbox.css';", '')));
const pending = { id: 'd1', source: 'adapter', kind: 'approval', risk_level: 'high', options: [
  { optionId: 'once/a', name: 'Run once', kind: 'allow_once' }, { optionId: 'deny', kind: 'reject_once' },
  { optionId: 'persistent', kind: 'allow_always' },
] };

test('Inbox options require an explicit safe selection; questions preserve labels and keep secrets masked', () => {
  const sent = [];
  const card = props => inbox.DecisionItemCard({ item: pending, answersById: {}, freeAnswer: '', busy: false,
    onSubmit: (...args) => sent.push(args), ...props });
  const first = card();
  assert.match(first.props.style.background, /danger/);
  assert.deepEqual(find(first, 'option').map(p => p.value), ['', 'once/a', 'deny']);
  for (const choice of ['', 'persistent', 'unknown']) {
    const submit = find(card({ choice }), 'button')[0];
    assert.ok(submit.disabled && submit.title);
    submit.onClick();
  }
  find(card({ choice: 'once/a' }), 'button')[0].onClick();
  assert.deepEqual(sent, [['answer', { optionId: 'once/a' }]]);
  assert.deepEqual(inbox.safeChoiceOptions({ options: [...pending.options, { optionId: 'once/a', kind: 'always' }] }), []);
  const label = ' QA / prod & $& ';
  const item = { ...pending, kind: 'question', options: [
    { id: '__proto__', options: [{ label, description: 'Target' }] },
    { id: 'key', isSecret: true, options: [{ label: 'secret' }] },
  ] };
  const input = card({ item });
  assert.deepEqual(find(input, 'option').map(p => p.value), ['', label]);
  assert.equal(find(input, 'input')[0].type, 'password');
  const answer = value => inbox.buildAnswerPayload(item, '', { ['__proto__']: value, key: ' abc ' });
  assert.equal(answer(label.trim()), undefined);
  assert.deepEqual(answer(label), { ['__proto__']: { answers: [label] }, key: { answers: ['abc'] } });
  const filtered = card({ item: { ...pending, filtered: true } });
  assert.equal(find(filtered, 'select').length, 0);
  assert.ok(find(filtered, 'button')[0].title);
  const approval = ui.ApprovalCard({ approval: { risk_level: 'critical' }, busy: true, answer: assert.fail });
  assert.ok(nodes(approval).some(n => n.props.class === 'badge danger'));
  assert.ok(find(approval, 'button').every(b => b.disabled && b.title));
});

test('two inboxes share one listener, one latest read and one write; stale MCP cancel fails closed', async ctx => {
  const window = new EventTarget();
  globals(ctx, { window, location: { origin: 'https://unit.test' } });
  const late = Promise.withResolvers(), posts = [], reads = [];
  const item = { id: 'm', source: 'mcp', kind: 'approval', status: 'pending' };
  ctx.mock.method(globalThis, 'fetch', async (path, init) => {
    if (init.method === 'POST') { posts.push([path, JSON.parse(init.body)]); return Response.json({ ok: true }); }
    reads.push(init.signal);
    if (reads.length === 2) return late.promise;
    return Response.json({ items: posts.length ? [] : [item, item], pending_count: posts.length ? 0 : reads.length === 1 ? 52 : 51 });
  });
  const launch = () => {
    const counts = [];
    const props = { localSetup: true, revision: 0, close() {}, onCount: n => counts.push(n) };
    const paint = mount(ctx, () => inbox.default(props));
    return { counts, props, cards: () => find(paint(), inbox.DecisionItemCard), close: paint.close };
  };
  const a = launch(), b = launch();
  await flush();
  assert.equal(getEventListeners(window, 'inbox.updated').length, 1);
  assert.equal(reads.length, 1);
  assert.equal(a.cards().length, 1);
  const emit = () => window.dispatchEvent(new CustomEvent('inbox.updated', { detail: { pending_count: 51 } }));
  act(() => { emit(); emit(); });
  await flush();
  assert.equal(reads.length, 2);
  assert.deepEqual(b.counts, [52, 51]);
  act(() => { emit(); });
  await flush();
  assert.equal(reads.length, 3);
  assert.equal(reads[1].aborted, false);
  assert.equal(reads[2], reads[1]);
  late.resolve(Response.json({ items: [], pending_count: 0 }));
  await flush();
  for (const view of [a, b]) assert.deepEqual(view.counts, [52, 51]);
  const stale = a.cards()[0].onSubmit;
  a.props.localSetup = false;
  assert.equal(a.cards()[0].canCancel, false);
  act(() => stale('cancel'));
  assert.deepEqual(posts, []);
  const submit = b.cards()[0].onSubmit, other = a.cards()[0].onSubmit;
  act(() => { submit('cancel'); submit('cancel'); other('decline'); });
  await flush();
  assert.deepEqual(posts, [['/api/inbox/m/resolve', { decision: 'cancel' }]]);
  assert.deepEqual(a.counts, [52, 51, 0]);
  assert.deepEqual(a.counts, b.counts);
  a.close();
  assert.equal(getEventListeners(window, 'inbox.updated').length, 1);
  assert.equal(reads[1].aborted, false);
  b.close();
  assert.ok(reads[1].aborted);
  assert.equal(getEventListeners(window, 'inbox.updated').length, 0);
});

test('approval rollback republishes pending cards at the refreshed detail version, never a newer turn, epoch or resolution', async () => {
  for (const scenario of ['pending', 'negative', 'settled', 'newer', 'epoch', 'turn', 'success']) {
    const request = { request_id: 'a' }, other = { request_id: 'b' };
    const initial = { node_instance_id: 'n1', turn_seq: 2 };
    const state = { epoch: 1, recovery: 0 };
    let live = { detail: initial, approvals: [request, other], dismissed: [], version: 1 };
    let dismissed = 0;
    const readAt = 3, notifications = [];
    const onChange = () => notifications.push(live.approvals.map(row => row.request_id));
    function saveDetail(_, detail, version) {
      if (version < (live.detailVersion ?? 0)) return;
      const approvals = detail.pending_approvals.filter(row => !live.dismissed.includes(row.request_id));
      live = { ...live, detail, detailVersion: version, approvals };
      onChange();
    }
    const decide = ui.bind({
      getState: () => state, threadKey: () => 'thread', getThreadState: () => live, eventVersion: () => readAt,
      async answerApproval() {
        if (scenario === 'success') return;
        live = { ...live, approvals: [], dismissed: ['a', 'b'] };
        if (scenario === 'negative') return { ok: false };
        throw new Error('rejected');
      },
      async refreshThread() {
        if (scenario === 'epoch') state.epoch++;
        const detail = { ...initial, turn_seq: scenario === 'turn' ? 3 : 2,
          pending_approvals: scenario === 'settled' ? [other] : [request, other] };
        live = { ...live, version: scenario === 'newer' ? readAt + 1 : 2 };
        // refreshThread performs its own versioned save while both IDs are still dismissed.
        saveDetail('thread', detail, readAt + 1);
        return detail;
      },
      dismissApproval(_, id) { assert.equal(id, 'a'); dismissed++; },
      saveDetail,
    });
    const result = decide({}, 'thread', 1, request, 'decline');
    if (scenario === 'success') { await result; assert.equal(dismissed, 1); continue; }
    await assert.rejects(result, scenario === 'negative' ? /not confirmed/ : /rejected/);
    const restore = scenario === 'pending' || scenario === 'negative';
    assert.equal(live.detailVersion, readAt + 1);
    assert.deepEqual(notifications, restore ? [[], ['a']] : [[]], scenario);
    assert.deepEqual(live.dismissed, restore ? ['b'] : ['a', 'b']);
    assert.deepEqual(live.approvals, restore ? [request] : []);
  }
});

test('only a complete provider token at the caret owns Enter; ordinary files, prefixes and selections stay intact', async () => {
  const provider = { context_provider: { trigger: '@rag' } };
  const choice = (text, caret = text.length, query = '') => ui.contextChoice(text, caret, { start: 2, providers: [provider], query });
  assert.equal(choice('x @rag'), provider);
  assert.equal(choice('x @rag docs', 11, 'docs'), provider);
  for (const text of ['x @', 'x @r', 'x @rag.md', 'x @file', 'x @rag/a']) assert.equal(choice(text), undefined);
  assert.equal(choice('x @rag', 3), undefined);
  assert.equal(choice('x @rag @file', 12, '@file'), undefined);
  assert.match(commander, /!provider && <Suspense[^>]*><ComposerSuggest/);
  assert.match(commander, /event\.defaultPrevented \|\| event\.isComposing[\s\S]*?chooseProvider\(provider\)/);
  assert.match(await view('ComposerSuggest'), /el\.selectionEnd !== token\.end/);
});

test('export preserves the requested format, redaction and scoped ID, revokes URLs and never downloads a failed response', async ctx => {
  const clicks = [], calls = [];
  globals(ctx, { document: { createElement: () => ({ click() { clicks.push(this.download); } }) } });
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  const revoke = ctx.mock.method(URL, 'revokeObjectURL');
  ctx.mock.method(globalThis, 'fetch', async (path, init) => {
    calls.push([path, JSON.parse(init.body)]);
    return new Response('data', { status: calls.length > 2 ? 403 : 200 });
  });
  const run = (format, redact) => ui.exportThread({ node: 'desk', adapter: 'codex' }, 'abc/项目:1', format, redact);
  assert.equal(await run('markdown', true), 'thread-abc_项目_1.md');
  assert.equal(await run('html', false), 'thread-abc_项目_1.html');
  await assert.rejects(run('html', true));
  assert.equal(clicks.length, 2);
  assert.deepEqual(calls[0], ['/api/nodes/desk/agents/codex/threads/abc%2F%E9%A1%B9%E7%9B%AE%3A1/export', { format: 'markdown', redact: true }]);
  assert.deepEqual(calls[1][1], { format: 'html', redact: false });
  ctx.mock.timers.tick(1000);
  assert.equal(revoke.mock.callCount(), 2);
  assert.match(commander, /await exportThread[\s\S]*?if \(isCurrent\(\)\) setExportFile\(file\)/);
  assert.match(commander, /role="status"[^>]*>\{t\('cmdExportReady'/);
});

test('both composers keep disabled drafts wrapped; terminal, Second Look, checkpoints and action hints stay explicit', async () => {
  for (const src of [commander, await view('SplitAgentPane')]) {
    assert.match(src, /<textarea ref=\{composer\}[^>]*wrap="soft"[^>]*overflowX: 'hidden'[^>]*value=\{draft\}/);
    assert.match(src, /title=\{!canSend \? sendHint/);
  }
  assert.match(commander, /<option value="terminal">\{t\('openTerminal'\)\}/);
  assert.match(commander, /canOpenTerminal && <button[^]*?\{t\('terminalTitle'\)\}<\/button>/);
  assert.match(commander, /onClick=\{onSecondLook\}.*secondLookOpen/);
  assert.match(commander, /rowProps\.openDiff\(\{ seq: checkpoint \}\)/);
  assert.match(commander, /seq=\{checkpoint\} running=/);
  assert.match(await view('HandoffModal'), /disabled=\{!canConfirm\} title=\{confirmHint\}/);
  assert.match(await view('SecondLookModal'), /disabled=\{!canSubmit\} title=\{submitHint\}/);
});

test('commander locales match in keys and placeholders; no accent rails, raw HTML or eager heavy imports', async () => {
  const dictionary = async lang => JSON.parse((await read('i18n/commander/' + lang + '.ts')).replace(/^[^{]*|\s*;?\s*$/g, ''));
  const en = await dictionary('en'), zh = await dictionary('zh-CN');
  assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort());
  for (const key in en) {
    const args = s => (s.match(/\{\w+\}/g) ?? []).sort();
    assert.deepEqual(args(en[key]), args(zh[key]), key);
  }
  assert.equal(zh.cmdOffline, '离线');
  assert.notEqual(zh.openTerminal, zh.terminalTitle);
  assert.notEqual(en.openTerminal, en.terminalTitle);
  assert.match(zh.snapshotHistory, /检查点/);
  for (const name of ['CommanderView', 'SplitAgentPane', 'TaskDigest', 'UsageBadge', 'GlobalSearchModal', 'ComposerSuggest',
    'DecisionInbox', 'DiffPane', 'GitDiffModal', 'SecondLookModal', 'HandoffModal', 'TerminalDrawer']) {
    const source = await view(name);
    assert.doesNotMatch(source, /border-?(?:left|inline-?start)|inset\s+[1-9]\d*px\s+0|dangerouslySetInnerHTML|\.innerHTML/i, name);
    const parsed = ts.createSourceFile(name + '.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    assert.equal(parsed.parseDiagnostics.length, 0, name);
  }
  assert.doesNotMatch(commander, /from ['"]\.\/(?:TaskDigest|GlobalSearchModal|ComposerSuggest|TerminalDrawer|GitDiffModal)['"]/);
});
