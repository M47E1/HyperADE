import assert from 'node:assert/strict';
import { getEventListeners } from 'node:events';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

const data = source => 'data:text/javascript;base64,' + Buffer.from(source).toString('base64');
const hooks = data(`
  let index, slots, effects;
  export function fixture(render, runEffects = false) {
    const state = [];
    return () => { index = 0; slots = state; effects = runEffects; return render(); };
  }
  export function useState(initial) {
    const i = index++, state = slots;
    if (!(i in state)) state[i] = initial;
    return [state[i], value => { state[i] = value; }];
  }
  export const useRef = () => ({});
  export function useEffect(fn, deps) {
    if (!effects) return;
    const i = index++, old = slots[i];
    if (old && deps.every((d,j) => d === old.deps[j])) return;
    old?.cleanup?.();
    slots[i] = { deps, cleanup: fn() };
  }
`);
const { fixture } = await import(hooks);
const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
const state = data(`
  export const store = { nodes: [], usage: new Map(), theme: { sprite_enabled: true } };
  export const getState = () => store;
  export const getCommanderBusy = state => state.commanderBusy;
  export const selectCommander = selection => { store.selection = selection; };
  export const useStore = select => select(store);
`);
const { store } = await import(state);
const deps = {
  ...jsx, 'preact/hooks': hooks, '../kit': data('export const lazy = load => load;'),
  'preact/compat': data('export const lazy = load => load, Suspense = "div";'), '../types': typesUrl, '../state': state,
  '../ui': data('export const Modal = "dialog";'), '../icons': await moduleUrl('icons.tsx', jsx),
};
const { default: CommandPalette, commandsFor, matchCommands } = await import(await moduleUrl(
  'views/CommandPalette.tsx', deps, source => source.replace("import './commandPalette.css';", '')));
const { default: UsageBadge, usageStats } = await import(await moduleUrl('views/UsageBadge.tsx', deps));
const { homeHash } = await import(await moduleUrl('App.tsx', {}, source =>
  source.slice(source.indexOf('export function homeHash'), source.indexOf('export default function App'))));
const nodes = [
  { id: 'desktop', name: 'Desktop', adapters: [{ id: 'codex' }, { id: 'agy-acp' }] },
  { id: 'laptop', name: 'Laptop', adapters: [{ id: 'claude-code' }] },
];
const selection = { node: 'desktop', adapter: 'codex', workspace: 'w', thread: 'old' };

async function loadState(ctx) {
  globalThis.location = { hash: '', origin: 'https://unit.test' };
  ctx.after(() => { delete globalThis.location; });
  return import(await moduleUrl('state.ts', {
    './api': apiUrl, './types': typesUrl,
  }, source => source + '\nexport { applyEvent, applyMesh, recoverThreads }; // ' + ctx.name));
}

test('home resolves only empty hashes, with a single node, multiple nodes or a saved preference', () => {
  for (const hash of ['', '#']) {
    for (const count of [0, 1, 2]) {
      assert.equal(homeHash(hash, 'auto', count), count === 1 ? '#commander' : '#topology');
      for (const start of ['topology', 'commander']) assert.equal(homeHash(hash, start, count), '#' + start);
    }
  }
  for (const hash of ['#topology', '#commander', '#drop', '#settings', '#settings/extensions', '#mesh', '#ext/tools/0']) {
    for (const start of ['topology', 'commander', 'auto']) assert.equal(homeHash(hash, start, 1), hash);
  }
});

test('home falls back without mesh, retries stalled theme reads and preserves explicit navigation', async ctx => {
  const state = await loadState(ctx);
  const { open } = await import(await moduleUrl('App.tsx', {}, source => {
    const route = source.indexOf('function syncRoute()');
    const ready = source.lastIndexOf('useEffect(', source.indexOf('const close = connectEvents'));
    const end = source.indexOf('useEffect(', source.indexOf('setTimeout(syncRoute'));
    return `
      ${source.slice(source.indexOf('export function homeHash'), source.indexOf('export default function App'))}
      export function open({getState, refreshTheme, syncTab}, setOpening) {
        const ready = !!getState().mesh, opening = true, switching = false, demo = false, epoch = 0;
        const history = { replaceState: (_, title, hash) => { location.hash = hash; } };
        const connectEvents = () => () => {}, refreshExtensions = () => {};
        const cleanup = [], useEffect = fn => cleanup.push(fn());
        ${source.slice(route, source.indexOf('useEffect(', route))}
        ${source.slice(ready, end)}
        return () => cleanup.forEach(fn => fn?.());
      }`;
  }));
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  let opening = true;
  const offline = open(state, value => { opening = value; });
  ctx.mock.timers.tick(2000);
  assert.equal(opening, false);
  assert.equal(location.hash, '#topology');
  assert.equal(state.getState().tab, 'topology');
  offline();

  state.applyMesh({ nodes: [nodes[0]] });
  location.hash = '';
  opening = true;
  const fetch = ctx.mock.method(globalThis, 'fetch', async () => Response.json({ start_tab: 'topology' }));
  fetch.mock.mockImplementationOnce((_, {signal}) => new Promise((_, reject) =>
    signal.addEventListener('abort', () => reject(signal.reason))));
  const close = open(state, value => { opening = value; });
  ctx.mock.timers.tick(2000);
  assert.equal(opening, false);
  assert.equal(location.hash, '#commander');
  location.hash = '#settings/extensions';
  await setImmediate();
  ctx.mock.timers.tick(500);
  await setImmediate();
  assert.equal(fetch.mock.callCount(), 2);
  assert.equal(state.getState().theme.start_tab, 'topology');
  assert.equal(location.hash, '#settings/extensions');
  close();
  location.hash = '#drop';
  const cleanup = open(state, () => {});
  ctx.mock.timers.tick(2000);
  assert.equal(location.hash, '#drop');
  cleanup();
});

test('theme reads work without AbortSignal.any, relay cancellation and release timers and listeners', async ctx => {
  const { refreshTheme, getState } = await loadState(ctx);
  const descriptor = Object.getOwnPropertyDescriptor(AbortSignal, 'any');
  delete AbortSignal.any;
  if (descriptor) ctx.after(() => Object.defineProperty(AbortSignal, 'any', descriptor));
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  const parent = new AbortController();
  const fetch = ctx.mock.method(globalThis, 'fetch', async () => Response.json({ preset: 'light' }));
  await refreshTheme(parent.signal);
  assert.equal(getState().theme.preset, 'light');
  ctx.mock.timers.tick(2000);
  assert.equal(fetch.mock.calls[0].arguments[1].signal.aborted, false);
  assert.equal(getEventListeners(parent.signal, 'abort').length, 0);
  fetch.mock.mockImplementationOnce((_, { signal }) => new Promise((_, reject) =>
    signal.addEventListener('abort', () => reject(signal.reason))));
  const pending = refreshTheme(parent.signal);
  parent.abort();
  await pending;
  assert.equal(fetch.mock.calls[1].arguments[1].signal.aborted, true);
  assert.equal(fetch.mock.calls[1].arguments[1].signal.reason, parent.signal.reason);
  assert.equal(getEventListeners(parent.signal, 'abort').length, 0);
  assert.equal(getState().themeError, '');
});

test('mesh refresh preserves pending Commander intent only while the target is unchanged', async ctx => {
  const state = await loadState(ctx);
  const pending = { ...selection, intent: 'diff' };
  state.selectCommander(pending);
  state.applyMesh({ nodes });
  assert.equal(state.getState().selection, pending);
  state.selectCommander(selection);
  state.applyMesh({ nodes });
  assert.equal(state.getState().selection.intent, undefined);
  state.selectCommander(pending);
  state.applyMesh({ nodes: [{ ...nodes[0], adapters: [{ id: 'agy-acp' }] }] });
  assert.deepEqual(state.getState().selection, { node: 'desktop', adapter: 'agy-acp', workspace: '', thread: '' });
});

test('Codex refreshes empty or missing workspace IDs only once after the thread page arrives', async () => {
  const { bind } = await import(await moduleUrl('views/CommanderView.tsx', {}, source => {
    const start = source.lastIndexOf('useEffect(', source.indexOf('refreshedAfterConnect.current'));
    return `
      export function bind(adapter, refreshWorkspaces) {
        const target = {adapter}, thread = 't', refreshedAfterConnect = {current: false}, useEffect = fn => fn();
        return (page, workspaces, activeWorkspaceId) => {
          const workspaceList = workspaces;
          ${source.slice(start, source.indexOf('useEffect(', start + 1))}
        };
      }`;
  }));
  let reads = 0;
  const refresh = () => reads++;
  const check = bind('codex', refresh);
  check(undefined, []);
  check({}, [{ id: 'repo' }], 'repo');
  bind('agy-acp', refresh)({}, []);
  assert.equal(reads, 0);
  check({}, [{ id: 'other' }], 'repo');
  check({}, [], 'repo');
  assert.equal(reads, 1);
  bind('codex', refresh)({}, []);
  assert.equal(reads, 2);
});

test('Open in posts only registered IDs for Codex paths and stays hidden for other nodes or mobile', async () => {
  const { menu } = await import(await moduleUrl('views/CommanderView.tsx', jsx, source => {
    const select = source.indexOf('{!mobile && mesh?.can_open_workspace');
    return `
      export function menu(target, workspaces, activeWorkspaceId, post, mobile = false) {
        const draftTree = undefined, node = {id: target.node}, mesh = {can_open_workspace: true, self: {id: 'desktop'}};
        const busy = '', t = key => key, act = (_, run) => run(), useMemo = fn => fn();
        ${source.slice(source.indexOf('const pathKey ='), source.indexOf('const activeWorkspaceName ='))}
        return <>${source.slice(select, source.indexOf('</select>}', select) + 10)}</>;
      }`;
  }));
  const workspaces = [{ id: 'registered', name: 'repo', path: '/repo' }, { id: 'windows', path: 'D:\\Repo' }];
  const sent = [];
  const select = (id, target = selection, mobile) => menu(target, workspaces, id, (...args) => sent.push(args), mobile).props.children;
  for (const id of ['/repo', 'registered']) {
    select(id).props.onChange({ currentTarget: { value: 'cursor' } });
    assert.deepEqual(sent.pop(), ['/api/local/open-workspace', { workspace_id: 'registered', target: 'cursor' }]);
  }
  select('d:/repo/').props.onChange({ currentTarget: { value: 'terminal' } });
  assert.deepEqual(sent.pop(), ['/api/local/open-workspace', { workspace_id: 'windows', target: 'terminal' }]);
  assert.ok(!select('/unregistered'));
  assert.ok(!select('/repo', { ...selection, adapter: 'agy-acp' }));
  assert.ok(!select('registered', { ...selection, node: 'remote' }));
  assert.ok(!select('registered', selection, true));
});

test('palette searches translated names and IDs and executes scoped commands', async ctx => {
  await i18n.setLocale('en');
  globalThis.location = { hash: '#topology' };
  ctx.after(() => { delete globalThis.location; });
  const calls = [];
  const setup = { onOpenPair: () => calls.push('pair'), onOpenColab: () => calls.push('colab') };
  const slots = [{ key: 'ext/tools/0', ext: { name: 'Tools' }, slot: { label: 'My Tools' } }];
  const options = { chooseTheme: patch => calls.push(patch), setup, slots };
  const commands = commandsFor(nodes, selection, [{ title: 'First draft', id: 'recent' }], store.theme, options);
  const run = query => matchCommands(commands, query)[0].run();
  run('lptp');
  assert.deepEqual(store.selection, { node: 'laptop', adapter: 'claude-code', workspace: '', thread: '' });
  assert.equal(location.hash, '#commander');
  run('agy-acp');
  assert.equal(store.selection.adapter, 'agy-acp');
  run('FrStDrFt');
  assert.equal(store.selection.thread, 'recent');
  run('new thread');
  assert.equal(store.selection.thread, '');
  assert.equal(store.selection.intent, 'new');
  run('gitdiff');
  assert.deepEqual(store.selection, { ...selection, intent: 'diff' });
  for (const query of ['dark', 'light', 'geek', 'minimal', 'English', 'Chinese', 'pair', 'Colab']) run(query);
  assert.deepEqual(calls, [{ preset: 'dark' }, { preset: 'light' }, { preset: 'geek' }, { sprite_enabled: false },
    { locale: 'en' }, { locale: 'zh-CN' }, 'pair', 'colab']);
  run('settings');
  assert.equal(location.hash, '#settings');
  run('modules');
  assert.equal(location.hash, '#settings/extensions');
  run('my tools');
  assert.equal(location.hash, '#ext/tools/0');
  assert.deepEqual(matchCommands(commandsFor(nodes, selection, [], store.theme, { slots }), 'colab'), []);
  await i18n.setLocale('zh-CN');
  assert.equal(matchCommands(commandsFor(nodes, selection, [], store.theme, options), '切引擎')[0].label, '切换引擎 · Codex');
});

test('Commander actions lock only the same epoch, node and adapter', async ctx => {
  const { applyMesh, getCommanderBusy, getState, selectCommander, setCommanderBusy } = await loadState(ctx);
  applyMesh({ nodes });
  const { epoch } = getState();
  const other = { ...selection, node: 'laptop' };
  setCommanderBusy(epoch, selection, 'send');
  assert.equal(getCommanderBusy(getState(), selection), 'send');
  assert.equal(getCommanderBusy(getState(), { ...selection, adapter: 'agy-acp' }), undefined);
  selectCommander(other);
  assert.equal(getCommanderBusy(getState()), undefined);
  setCommanderBusy(epoch, other, 'stop');
  setCommanderBusy(epoch, selection);
  assert.equal(getCommanderBusy(getState()), 'stop');
  applyMesh({ nodes, demo: true });
  assert.equal(getCommanderBusy(getState(), other), undefined);
  setCommanderBusy(getState().epoch, other, 'approve');
  setCommanderBusy(epoch, other);
  assert.equal(getCommanderBusy(getState(), other), 'approve');
});

test('busy Commander prevents context switches, including an already rendered command', async ctx => {
  await i18n.setLocale('en');
  globalThis.location = { hash: '#commander' };
  ctx.after(() => { delete globalThis.location; delete store.commanderBusy; });
  store.selection = selection;
  const list = busy => commandsFor(nodes, selection, [{ title: 'project-x', id: 'other' }], store.theme, { slots: [] }, busy);
  const before = list(false);
  store.commanderBusy = 'send';
  const during = list(true);
  for (const query of ['laptop', 'agy-acp', 'project-x', 'new thread']) {
    assert.equal(matchCommands(during, query).length, 0);
    matchCommands(before, query)[0].run();
    assert.equal(store.selection, selection);
  }
  assert.ok(matchCommands(during, 'settings').length);
  assert.ok(matchCommands(during, 'gitdiff').length);
});

test('narrow chat reopens on reselect and focuses a new thread only after the pane is visible', async ctx => {
  await i18n.setLocale('en');
  globalThis.location = { hash: '#commander' };
  ctx.after(() => { delete globalThis.location; });
  const { consume } = await import(await moduleUrl('views/CommanderView.tsx', deps, source => {
    const start = source.lastIndexOf('useEffect(', source.indexOf('const { intent } = selection'));
    return `
      import { getState, selectCommander } from '../state';
      export function consume(selection, setShowChat, composer, requestAnimationFrame) {
        const mobile = true;
        const useEffect = fn => fn(), activeWorkspaceId = 'w', live = {}, detailError = '', workspaceList = [], workspaceError = '';
        ${source.slice(start, source.indexOf('useEffect(', start + 1))}
      }`;
  }));
  const commands = commandsFor(nodes, selection, [{ id: selection.thread, title: 'Same chat' }], store.theme, { slots: [] });
  matchCommands(commands, 'samechat')[0].run();
  let showChat = false;
  consume(store.selection, value => { showChat = value; });
  assert.equal(showChat, true);
  assert.deepEqual(store.selection, { ...selection, intent: undefined });
  matchCommands(commands, 'new thread')[0].run();
  const events = [];
  let frame;
  consume(store.selection, visible => events.push(visible), { current: { focus: () => events.push('focus') } }, fn => { frame = fn; });
  assert.deepEqual(events, [true]);
  frame();
  assert.deepEqual(events, [true, 'focus']);
});

test('palette and Start hub stay lazy with a clearly selected light-mode option', async () => {
  const source = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
  assert.match(await source('App.tsx'), /const AddHubModal = lazy\(.*import\('\.\/views\/AddHubModal'\)/);
  assert.match(await source('views/AddHubModal.tsx'), /import\('\.\/CommandPalette'\)/);
  assert.match(await source('views/commandPalette.css'), /data-theme=light.*aria-selected=true[^{]*\{[^}]*outline:\s*1px solid/);
  assert.match(await source('views/addHubModal.css'), /data-theme=light.*aria-selected=true[^{]*\{[^}]*outline:\s*1px solid/);
});

test('palette wraps arrow selection, handles empty search and runs Enter or Escape', async () => {
  await i18n.setLocale('en');
  Object.assign(store, { nodes, selection });
  let closed = 0, applied;
  const render = fixture(() => CommandPalette({ slots: [], close: () => closed++, chooseTheme: patch => { applied = patch; } }));
  const input = () => render().props.children.props.children[0].props;
  const key = key => input().onKeyDown({ key, preventDefault() {} });
  key('ArrowUp');
  assert.notEqual(input()['aria-activedescendant'], 'command-0');
  key('ArrowDown');
  assert.equal(input()['aria-activedescendant'], 'command-0');
  input().onInput({ currentTarget: { value: 'nonexistent' } });
  key('Enter');
  assert.equal(closed, 0);
  key('Escape');
  assert.equal(closed, 1);
  input().onInput({ currentTarget: { value: 'geek' } });
  key('Enter');
  assert.deepEqual(applied, { preset: 'geek' });
  assert.equal(closed, 2);
});

test('global search is lazy from both Commander and Ctrl+K, and opens without closing its host', async () => {
  await i18n.setLocale('en');
  for (const name of ['CommanderView', 'CommandPalette']) {
    const src = await readFile(new URL('../src/views/' + name + '.tsx', import.meta.url), 'utf8');
    assert.match(src, /lazy\(\(\) => import\('\.\/GlobalSearchModal'\)\)/);
    assert.doesNotMatch(src, /from ['"]\.\/GlobalSearchModal/);
  }
  Object.assign(store, { nodes, selection });
  let closed = 0;
  const render = fixture(() => CommandPalette({ slots: [], close: () => closed++ }));
  const input = () => render().props.children.props.children[0].props;
  input().onInput({ currentTarget: { value: 'global search' } });
  input().onKeyDown({ key: 'Enter', preventDefault() {} });
  assert.equal(closed, 0);
  assert.match(String(render().type), /GlobalSearchModal/);
  const key = render().key;
  store.epoch = 1;
  assert.notEqual(render().key, key);
  delete store.epoch;
  render().props.close();
  assert.equal(closed, 1);
});

test('global search filters, cancels stale queries, navigates by key or click and requests the chat pane', async ctx => {
  const { default: Search } = await import(await moduleUrl('views/GlobalSearchModal.tsx',
    { ...deps, '../api': apiUrl }, source => source.replace("import './commandPalette.css';", '')));
  await i18n.setLocale('en');
  Object.assign(store, { nodes, selection });
  globalThis.location = { origin: 'https://unit.test', hash: '#topology' };
  ctx.after(() => { delete globalThis.location; delete store.commanderBusy; });
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  const results = ['first', 'a/b'].map(thread_id => ({
    node_id: 'laptop', adapter_id: 'claude-code', thread_id, title: 'Review', snippet: '<example>',
  }));
  results[1].snippet = '<a & b>';
  const fetch = ctx.mock.method(globalThis, 'fetch', async () => Response.json({ results }));
  let closed = 0;
  const render = fixture(() => Search({ close: () => closed++ }), true);
  const controls = () => render().props.children.props.children;
  const input = () => controls()[0].props;
  const filter = (i, value) => controls()[1].props.children[i].props.onChange({ currentTarget: { value } });
  const key = key => input().onKeyDown({ key, preventDefault() {} });
  const type = value => input().onInput({ currentTarget: { value } });
  assert.equal(input().maxLength, 256);
  type('old');
  render();
  ctx.mock.timers.tick(200);
  type('A & B');
  filter(0, 'laptop');
  filter(1, 'claude-code');
  render();
  assert.ok(fetch.mock.calls[0].arguments[1].signal.aborted);
  ctx.mock.timers.tick(200);
  await setImmediate();
  assert.equal(fetch.mock.calls[1].arguments[0], '/api/search?q=A+%26+B&node_id=laptop&adapter_id=claude-code');
  const [first, second] = controls()[2].props.children;
  const button = first.props;
  assert.equal(button.children[2].props.children, '<example>');
  const match = second.props.children[2].props.children.props.children;
  assert.equal(match[1].type, 'mark');
  assert.deepEqual([match[0], match[1].props.children, match[2]], ['<', 'a & b', '>']);
  key('ArrowUp');
  assert.equal(input()['aria-activedescendant'], 'hit-1');
  key('ArrowDown');
  key('ArrowDown');
  key('Enter');
  assert.equal(location.hash, '#commander');
  assert.deepEqual(store.selection, { node: 'laptop', adapter: 'claude-code', workspace: '', thread: 'a/b', intent: 'chat' });
  store.commanderBusy = 'send';
  button.onClick();
  assert.equal(closed, 1);
  delete store.commanderBusy;
  store.selection.workspace = 'other';
  button.onClick();
  assert.equal(store.selection.thread, 'first');
  assert.equal(store.selection.workspace, '');
  store.selection.workspace = 'drafts';
  button.onClick();
  assert.equal(store.selection.workspace, 'drafts');
  type('');
  key('Enter');
  assert.equal(closed, 3);
  key('Escape');
  assert.equal(closed, 4);
});

test('export downloads a redacted attachment by default, allows opt-out and revokes both blob URLs', async ctx => {
  const src = await readFile(new URL('../src/views/CommanderView.tsx', import.meta.url), 'utf8');
  const buttons = src.split('\n').filter(line => line.includes("exportChat('"));
  assert.equal(buttons.length, 2);
  for (const button of buttons) assert.match(button, /class="war-mini-btn file-button"/);
  const { downloadThread } = await import(await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl }));
  globalThis.location = { origin: 'https://unit.test', hash: '#commander' };
  const clicks = [];
  globalThis.document = { createElement(tag) {
    assert.equal(tag, 'a');
    return { click() { clicks.push([this.download, this.href]); } };
  } };
  ctx.after(() => { delete globalThis.location; delete globalThis.document; });
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  const fetch = ctx.mock.method(globalThis, 'fetch', async () => new Response('exported'));
  const revoke = ctx.mock.method(URL, 'revokeObjectURL');
  await downloadThread(selection, 'nested/chat', 'markdown');
  await downloadThread(selection, 'nested/chat', 'html', false);
  for (const [i, format] of ['markdown', 'html'].entries()) {
    const [url, init] = fetch.mock.calls[i].arguments;
    assert.equal(url, '/api/nodes/desktop/agents/codex/threads/nested%2Fchat/export');
    assert.equal(init.method, 'POST');
    assert.deepEqual(JSON.parse(init.body), { format, redact: i === 0 });
    assert.equal(clicks[i][0], i ? 'thread.html' : 'thread.md');
    assert.match(clicks[i][1], /^blob:/);
  }
  ctx.mock.timers.tick(1000);
  assert.deepEqual(revoke.mock.calls.map(call => call.arguments[0]), clicks.map(click => click[1]));
  assert.equal(location.hash, '#commander');
});

test('usage counts observed turns once, ignores redirects and excludes old or undated events', async ctx => {
  const { getState, applyEvent, threadKey } = await loadState(ctx);
  globalThis.requestAnimationFrame = () => 1;
  globalThis.cancelAnimationFrame = () => {};
  ctx.after(() => { delete globalThis.requestAnimationFrame; delete globalThis.cancelAnimationFrame; });
  const now = new Date(2026, 5, 20, 12);
  ctx.mock.method(Date, 'now', () => +now);
  let seq = 0;
  const emit = (type, day, turn_id, extra = {}, thread = 'active') =>
    applyEvent({ type, seq: ++seq, ts: day && new Date(2026, 5, day).toISOString(), payload: { turn_id, ...extra } },
      false, selection, thread, threadKey(selection, thread));
  assert.equal(usageStats(getState().usage), undefined);
  assert.equal(fixture(UsageBadge)().props.children[0].props.children[1], i18n.t('cmdTaskDigest'));
  emit('turn.completed', 13, 'old', { duration_ms: 500 });
  emit('turn.completed', undefined, 'undated');
  emit('turn.completed', 20, 'two');
  assert.equal(usageStats(getState().usage).today.average, undefined);
  emit('turn.failed', 14, 'failed', { duration_ms: 0 });
  emit('turn.started', 20, 'one', {}, 'alias');
  emit('thread.updated', 20, 'one', { initial_thread_id: 'alias' }, 'renamed');
  emit('turn.metrics', 20, 'one', { meta: { duration_ms: 300 } }, 'renamed');
  emit('turn.completed', 20, 'one', { initial_thread_id: 'alias' }, 'renamed');
  emit('turn.completed', 20, 'one', { initial_thread_id: 'alias' }, 'renamed');
  emit('turn.failed', 20, 'interrupted', { cancelled: true });
  assert.deepEqual(usageStats(getState().usage), {
    today: { turns: 3, done: 2, failed: 0, average: 300 },
    week: { turns: 4, done: 2, failed: 1, average: 150 },
  });
});

test('turn.stopped closes only the matching turn, clears approvals and never records success', async ctx => {
  const { getState, applyEvent, getListRevision, threadKey } = await loadState(ctx);
  const key = threadKey(selection, selection.thread);
  const live = () => getState().threads.get(key);
  let seq = 0;
  const emit = (type, fields) => applyEvent({
    type, seq: ++seq, ts: new Date().toISOString(), payload: { turn_id: 'current', ...fields },
  }, false, selection, selection.thread, key);
  emit('turn.started');
  assert.equal([...getState().usage.values()][0].openThread, key);
  emit('turn.approval_required', { request_id: 'pending' });
  emit('turn.stopped', { turn_id: 'previous' });
  assert.deepEqual([live().running, getState().pendingApprovals, live().revision], [true, 1, 0]);
  emit('turn.stopped', { message: 'Stopped by user', text: 'partial' });
  assert.deepEqual([live().running, getState().pendingApprovals, live().revision], [false, 0, 1]);
  assert.equal(getListRevision(getState(), selection), 1);
  assert.equal(live().error, 'Stopped by user');
  assert.equal(live().messages[0].text, 'partial');
  for (const row of getState().usage.values()) {
    assert.equal(row.openThread, undefined);
    assert.equal(row.outcome, undefined);
  }
});

test('stale camelCase turnId and detail-restored turns ignore late turn.stopped events', async ctx => {
  const { getState, applyEvent, saveDetail, eventVersion, threadKey } = await loadState(ctx);
  const key = threadKey(selection, selection.thread);
  const live = () => getState().threads.get(key);
  let seq = 0;
  const emit = (type, payload) => applyEvent({
    type, seq: ++seq, ts: new Date().toISOString(), payload,
  }, false, selection, selection.thread, key);

  emit('turn.started', { turn_id: 'B' });
  emit('turn.approval_required', { request_id: 'req-b', turn_id: 'B' });
  emit('turn.stopped', { turnId: 'A', message: 'Old stop', text: 'old partial' });
  assert.deepEqual([live().running, live().approvals.length, live().revision, live().error, live().messages],
    [true, 1, 0, '', []]);
  assert.equal([...getState().usage.entries()].filter(([id, r]) => id.includes('"B"') && r.openThread === key).length, 1);
  assert.equal([...getState().usage.entries()].filter(([id, r]) => id.includes('"A"') && r.openThread === undefined).length, 1);

  const key2 = threadKey(selection, 'restored');
  saveDetail(key2, {
    id: 'restored', title: 'Restored', updated_at: new Date().toISOString(), running: true,
    turn_seq: 4, node_instance_id: 'inst-2', messages: [],
    pending_approvals: [{ request_id: 'req-a', turnId: 'A' }],
  }, eventVersion(), getState().epoch);
  saveDetail(key2, {
    id: 'restored', title: 'Restored', updated_at: new Date().toISOString(), running: true,
    turn_seq: 5, node_instance_id: 'inst-2', messages: [],
    pending_approvals: [{ request_id: 'req-c', turnId: 'C' }],
  }, eventVersion(), getState().epoch);
  const live2 = () => getState().threads.get(key2);
  assert.equal(live2().turn, 'C');
  applyEvent({ type: 'turn.started', seq: ++seq, ts: new Date().toISOString(), payload: { turn_id: 'C' } },
    false, selection, 'restored', key2);
  applyEvent({ type: 'turn.approval_required', seq: ++seq, ts: new Date().toISOString(), payload: { request_id: 'req-c', turnId: 'C' } },
    false, selection, 'restored', key2);
  // Reset back via a pure consecutive detail refresh (no turn.started for D) to exercise detail-only A -> D advancement.
  saveDetail(key2, {
    id: 'restored', title: 'Restored', updated_at: new Date().toISOString(), running: true,
    turn_seq: 6, node_instance_id: 'inst-2', messages: [],
    pending_approvals: [{ request_id: 'req-d', turnId: 'D' }],
  }, eventVersion(), getState().epoch);
  assert.equal(live2().turn, 'D');
  applyEvent({ type: 'turn.stopped', seq: ++seq, ts: new Date().toISOString(), payload: { turn_id: 'A', message: 'Old A' } },
    false, selection, 'restored', key2);
  applyEvent({ type: 'turn.stopped', seq: ++seq, ts: new Date().toISOString(), payload: { turn_id: 'C', message: 'Old C' } },
    false, selection, 'restored', key2);
  applyEvent({ type: 'turn.stopped', seq: ++seq, ts: new Date().toISOString(), payload: { turn_seq: 4 } },
    false, selection, 'restored', key2);
  applyEvent({ type: 'turn.stopped', seq: ++seq, ts: new Date().toISOString(), payload: { node_instance_id: 'inst-1', turn_id: 'D' } },
    false, selection, 'restored', key2);
  assert.deepEqual([live2().running, live2().approvals.length, live2().revision, live2().error], [true, 1, 0, '']);
  assert.equal([...getState().usage.entries()].filter(([id, r]) => id.includes('"D"') && r.openThread === key2).length, 0);
  // Stale seq/instance on a turn with an open usage entry must not close it.
  saveDetail(key, {
    id: selection.thread, title: 'B', updated_at: new Date().toISOString(), running: true,
    turn_seq: 5, node_instance_id: 'inst-2', messages: [],
    pending_approvals: [{ request_id: 'req-b', turn_id: 'B' }],
  }, eventVersion(), getState().epoch);
  emit('turn.stopped', { turn_seq: 4 });
  emit('turn.stopped', { node_instance_id: 'other', turn_id: 'B' });
  assert.equal([...getState().usage.entries()].filter(([id, r]) => id.includes('"B"') && r.openThread === key).length, 1);
  applyEvent({ type: 'turn.stopped', seq: ++seq, ts: new Date().toISOString(), payload: { turn_id: 'D', message: 'Stopped D' } },
    false, selection, 'restored', key2);
  assert.deepEqual([live2().running, live2().approvals.length, live2().revision, live2().error], [false, 0, 1, 'Stopped D']);
  // Cross-instance swap resets turn_seq; a lower seq on the new instance must still recover turn E.
  saveDetail(key2, {
    id: 'restored', title: 'Restored', updated_at: new Date().toISOString(), running: true,
    turn_seq: 1, node_instance_id: 'inst-3', messages: [],
    pending_approvals: [{ request_id: 'req-e', turnId: 'E' }],
  }, eventVersion(), getState().epoch);
  assert.equal(live2().turn, 'E');
  applyEvent({ type: 'turn.stopped', seq: ++seq, ts: new Date().toISOString(), payload: { turn_id: 'A' } },
    false, selection, 'restored', key2);
  assert.deepEqual([live2().running, live2().approvals.length], [true, 1]);
});

test('turn-less failures only finish in-flight turns; replays never clobber completed metrics', async ctx => {
  const { getState, applyEvent } = await loadState(ctx);
  const ts = new Date().toISOString();
  const emit = (seq, type, payload = {}) => applyEvent({ seq, type, ts, payload }, false, selection, 'old', 'key');
  emit(1, 'turn.started', { turn_id: 'one' });
  emit(2, 'turn.completed', { turn_id: 'one', duration_ms: 120 });
  emit(3, 'turn.failed');
  emit(3, 'turn.failed');
  assert.deepEqual(usageStats(getState().usage).today, { turns: 2, done: 1, failed: 1, average: 120 });
  emit(4, 'turn.started', { turn_id: 'two' });
  emit(5, 'turn.failed');
  emit(5, 'turn.failed');
  assert.deepEqual(usageStats(getState().usage).today, { turns: 3, done: 1, failed: 2, average: 120 });
});

test('turn-less completion replay finishes the observed turn even after an idle reconnect snapshot', async ctx => {
  const { applyMesh, applyEvent, recoverThreads, getState, threadKey } = await loadState(ctx);
  applyMesh({ nodes });
  const key = threadKey(selection, 'old');
  const ts = new Date().toISOString();
  applyEvent({ type: 'turn.started', ts, seq: 1, payload: { turn_id: 'one' } }, false, selection, 'old', key);
  ctx.mock.method(globalThis, 'fetch', async () => Response.json({ running: false, turn_seq: 1 }));
  await recoverThreads(new AbortController().signal, true);
  assert.equal(getState().threads.get(key).running, false);
  const completion = { type: 'turn.completed', ts, seq: 2, payload: { duration_ms: 90 } };
  applyEvent(completion, true, selection, 'old', key);
  applyEvent(completion, true, selection, 'old', key);
  assert.deepEqual(usageStats(getState().usage).today, { turns: 1, done: 1, failed: 0, average: 90 });
});

test('usage survives thread eviction, is bounded, ages out and resets across modes', async ctx => {
  const { applyMesh, applyEvent, getState, threadKey } = await loadState(ctx);
  let now = Date.now();
  ctx.mock.method(Date, 'now', () => now);
  const emit = (seq, thread) => applyEvent({
    type: 'turn.completed', ts: new Date(now).toISOString(), seq, payload: { turn_id: String(seq) },
  }, false, selection, thread, threadKey(selection, thread));
  for (let i = 0; i < 180; i++) emit(i, String(i));
  assert.equal(getState().threads.size, 160);
  emit(0, '0');
  assert.equal(usageStats(getState().usage).week.done, 180);
  for (let i = 180; i < 4100; i++) emit(i, 'active');
  assert.equal(getState().usage.size, 4096);
  now += 8 * 86_400_000;
  emit(4100, 'active');
  assert.equal(getState().usage.size, 1);
  applyMesh({ nodes, demo: true });
  assert.equal(getState().usage.size, 0);
  emit(4101, 'active');
  applyMesh({ nodes, demo: false });
  assert.equal(getState().usage.size, 0);
});
