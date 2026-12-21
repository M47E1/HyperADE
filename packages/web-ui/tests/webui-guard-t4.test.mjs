import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import ts from 'typescript';
import { apiUrl, i18n, moduleUrl, typesUrl } from './load.mjs';

await i18n.withScope('room', Promise.resolve());
await i18n.setLocale('en');
const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const jsx = import.meta.resolve('preact/jsx-runtime');
const ui = data('export const Notice = "notice", Modal = "dialog";');
const app = await moduleUrl('App.tsx', {}, source =>
  ts.createSourceFile('App.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX).statements
    .filter(s => ['isMobileClient', 'pushTarget', 'roomNavTabs'].includes(s.name?.text)).map(s => s.getText()).join('\n'));
const { roomNavTabs } = await import(app);
const stateUrl = await moduleUrl('state.ts', { './api': apiUrl, './types': typesUrl },
  src => src + '\nexport { applyMesh, recoverThreads };');
const deps = {
  'preact/compat': import.meta.resolve('preact/compat'), 'preact/hooks': import.meta.resolve('preact/hooks'),
  'preact/jsx-runtime': jsx, '../uiCore': ui, '../ui': ui, '../App': app,
  '../roomApi': await moduleUrl('roomApi.ts', { './api': apiUrl }),
  '../api': apiUrl, '../types': typesUrl,
};
const all = v => Array.isArray(v) ? v.flatMap(all) : v?.props ? [v, ...all(v.props.children)] : [];
const props = (tree, type) => all(tree).filter(n => n.type === type).map(n => n.props);
const component = (tree, name) => all(tree).find(n => n.type.name === name);
const button = (tree, key) => props(tree, 'button').find(b => b.children === i18n.t(key));
const notice = (tree, key) => assert.ok(props(tree, 'notice').some(n => n.children === i18n.t(key)), key);
const local = { local_setup: true, can_check_update: true };
const remote = { local_setup: false, can_check_update: false };
const flush = () => act(async () => { await setImmediate(); });

// Run the real hooks, selectors and request layer. Capture returned vnodes instead of mounting a browser DOM.
async function fixture(ctx, respond, { compact = false, ua = 'Desktop', userAgentData } = {}) {
  const roots = new Set(), calls = [], streams = [], controllers = [];
  const media = Object.assign(new EventTarget(), { matches: compact });
  const globals = {
    location: { hash: '#rooms', origin: 'https://unit.test' }, navigator: { userAgent: ua, userAgentData },
    document: new EventTarget(), window: Object.assign(new EventTarget(), { matchMedia: () => media }),
  };
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  for (const [key, value] of Object.entries(globals)) Object.defineProperty(globalThis, key, { configurable: true, value });
  ctx.after(() => {
    for (const root of roots) render(null, root);
    for (const key of Object.keys(globals)) {
      if (previous[key]) Object.defineProperty(globalThis, key, previous[key]);
      else delete globalThis[key];
    }
  });
  ctx.mock.method(globalThis, 'fetch', async (path, init) => {
    const method = init.method ?? 'GET';
    calls.push([method, path, init.body && JSON.parse(init.body)]);
    if (path.startsWith('/api/events')) {
      streams.push(init.signal);
      return new Response(new ReadableStream({
        start(controller) {
          controllers.push(controller);
          init.signal.addEventListener('abort', () => { try { controller.close(); } catch {} }, { once: true });
        },
      }), { headers: { 'Content-Type': 'text/event-stream' } });
    }
    const reply = await respond(path, method);
    return reply instanceof Response ? reply : Response.json(reply);
  });
  const url = stateUrl + '#' + encodeURIComponent(ctx.name);
  const state = await import(url);
  function mount(fn, children) {
    const root = {};
    roots.add(root);
    let tree;
    function Probe() { tree = fn(); return children?.(tree) ?? null; }
    const view = () => { act(() => render(h(Probe), root)); return tree; };
    view.close = () => { act(() => render(null, root)); roots.delete(root); };
    return view;
  }
  async function load(name) {
    return import(await moduleUrl('views/' + name + '.tsx', { ...deps, '../state': url,
      '../draftStore': await moduleUrl('draftStore.ts') + '#' + encodeURIComponent(ctx.name) },
      src => src.replace(/import '\.\/\w+\.css';/, '')));
  }
  let seq = 1;
  async function emitRoomUpdate(room_id) {
    const frame = 'data: ' + JSON.stringify({ seq: seq++, type: 'room.updated', payload: { room_id }, node_id: 'hub', adapter_id: 'system' }) + '\n\n';
    controllers.at(-1).enqueue(new TextEncoder().encode(frame));
    await act(async () => { await new Promise(r => setTimeout(r, 80)); });
  }
  return { state, url, load, mount, calls, streams, media, emitRoomUpdate };
}

for (const mode of [{ compact: true, ua: 'Android Mobile' }, { ua: 'iPad' }, { userAgentData: { mobile: true } }]) {
  test('T4: direct #rooms never requests data with ' + JSON.stringify(mode), async ctx => {
    const { state, load, mount, calls } = await fixture(ctx, () => ({}), mode);
    state.applyMesh(local);
    const view = mount((await load('RoomView')).default);
    const tree = view();
    notice(tree, 'roomDesktopOnly');
    assert.ok(button(tree, 'roomCreate').disabled && button(tree, 'roomFilter_all').disabled);
    assert.equal(button(tree, 'roomRefresh'), undefined);
    await flush();
    assert.deepEqual(calls, []);
  });
}

test('T4: direct #automations waits for a primary mesh and closes access after capability loss', async ctx => {
  const { state, load, mount, calls } = await fixture(ctx, () => ({ automations: [
    { id: 'job', target: {}, trigger_kind: 'interval', target_kind: 'room', secret: {}, enabled: false },
  ] }));
  const view = mount((await load('AutomationsView')).default);
  view();
  act(() => state.applyMesh(remote));
  notice(view(), 'autoLocalOnly');
  assert.ok(button(view(), 'autoCreate').disabled);
  assert.equal(button(view(), 'roomRefresh'), undefined);
  assert.deepEqual(calls, []);
  act(() => state.applyMesh(local));
  await flush();
  assert.deepEqual(calls, [['GET', '/api/automations', undefined]]);
  assert.equal(button(view(), 'autoEdit').disabled, false);
  const toggle = props(view(), 'input').find(i => i.role === 'switch');
  act(() => state.applyMesh({ local_setup: true, can_check_update: false }));
  toggle.onChange({ currentTarget: { checked: true } });
  notice(view(), 'autoLocalOnly');
  assert.equal(button(view(), 'autoEdit'), undefined);
  assert.equal(button(view(), 'roomDelete'), undefined);
  assert.equal(calls.length, 1);
});

test('T4: remote Room 403 sticks across remounts and polling, not across recovery or epoch changes', async ctx => {
  let status = 403;
  const { state, load, mount, calls } = await fixture(ctx, () =>
    Response.json(status === 200 ? { rooms: [] } : { error: 'denied' }, { status }));
  const { default: Rooms } = await load('RoomView');
  const tabs = () => roomNavTabs(false, { ready: true, mobileClient: false, demo: false, canCheck: false,
    roomsUnavailable: state.getState().roomsUnavailable });
  state.applyMesh(remote);
  const first = mount(Rooms);
  assert.deepEqual(tabs(), ['rooms']);
  first();
  await flush();
  assert.deepEqual(tabs(), []);
  notice(first(), 'roomUnavailable');
  first.close();
  state.applyMesh(remote);
  const next = mount(Rooms);
  notice(next(), 'roomUnavailable');
  assert.equal(button(next(), 'roomRefresh'), undefined);
  assert.equal(button(next(), 'roomCreate').disabled, true);
  assert.equal(calls.length, 1);
  status = 200;
  await act(async () => state.recoverThreads(new AbortController().signal));
  await flush();
  assert.equal(calls.length, 2);
  notice(next(), 'roomReadOnly');
  state.markRoomsUnavailable(0, 0);
  assert.deepEqual(tabs(), ['rooms'], 'late denial from before reconnect is ignored');
  next.close();
  state.markRoomsUnavailable(0, 1);
  assert.deepEqual(tabs(), []);
  state.applyMesh({ demo_mode: true });
  state.applyMesh({ ...remote, demo_mode: false });
  state.markRoomsUnavailable(0, 1);
  assert.deepEqual(tabs(), ['rooms']);
  for (const [mesh, code] of [[local, 403], [remote, 500]]) {
    state.applyMesh(mesh);
    status = code;
    const retry = mount(Rooms);
    retry();
    await flush();
    assert.equal(state.getState().roomsUnavailable, false);
    assert.ok(props(retry(), 'notice').some(n => n.error));
    retry.close();
  }
});

// Preserve actual parent/child lifetimes. Let Preact unmount the observer and input hooks if their vnode disappears.
async function roomTree(ctx, mesh, respond = () => undefined) {
  const room = { id: 'r1', title: 'Team', status: 'active', mode: 'divide' };
  const env = await fixture(ctx, path => respond(path) ?? (path.includes('/messages?')
    ? { messages: [{ id: 9, kind: 'user', body: 'head' }], has_more: true }
    : path === '/api/rooms/r1' ? { room, tasks: [], seats: [], active_snapshots: [] } : { rooms: [room] }));
  const { default: Rooms } = await env.load('RoomView');
  const { default: Create } = await env.load('RoomCreateModal');
  const tree = {};
  function Feed({ node }) { tree.feed = node.type(node.props); return null; }
  function Form({ node }) { tree.form = Create(node.props); return null; }
  function Panel({ node }) {
    tree.panel = node.type(node.props);
    const feed = component(tree.panel, 'MessageFeed');
    if (!feed) tree.feed = undefined;
    return feed && h(Feed, { key: feed.key, node: feed });
  }
  env.state.applyMesh(mesh);
  const view = env.mount(Rooms, v => {
    const panel = component(v, 'RoomPanel');
    const form = all(v).find(n => n.props.submit);
    if (!panel) tree.panel = tree.feed = undefined;
    if (!form) tree.form = undefined;
    return [panel && h(Panel, { key: panel.key, node: panel }), form && h(Form, { key: form.key, node: form })];
  });
  const tabs = () => {
    const { mesh, demo, roomsUnavailable } = env.state.getState();
    return roomNavTabs(env.media.matches, { ready: !!mesh, mobileClient: false, demo,
      canCheck: mesh?.can_check_update === true, roomsUnavailable });
  };
  view();
  await flush();
  await flush();
  return { ...env, tree, view, tabs };
}

test('T4: desktop crossing 890px hides compact tabs without losing the room draft, create form or subscription', async ctx => {
  const { view, tree, tabs, media, calls, streams } = await roomTree(ctx, local);
  const input = (field, value) => (field.onInput ?? field.oninput)({ currentTarget: { value, selectionStart: value.length } });
  const message = () => props(tree.feed, 'textarea')[0];
  const title = () => props(tree.form, 'input')[0];
  const max = () => props(tree.form, 'input')[1];
  const mode = () => props(tree.form, 'select')[0];
  act(() => input(message(), 'unsent room message'));
  act(() => button(view(), 'roomCreate').onClick());
  act(() => {
    input(title(), 'unsaved title');
    input(max(), '17');
    mode().onChange({ currentTarget: { value: 'independent' } });
    button(tree.form, 'roomAddSeat').onClick();
  });
  const count = calls.length;
  for (const compact of [false, true, false]) {
    act(() => { media.matches = compact; media.dispatchEvent(new Event('change')); });
    await flush();
    assert.deepEqual(tabs(), compact ? [] : ['rooms', 'automations']);
    assert.ok(component(view(), 'RoomPanel'));
    assert.equal(message().value, 'unsent room message');
    assert.equal(title().value, 'unsaved title');
    assert.equal(max().value, '17');
    assert.equal(mode().value, 'independent');
    assert.equal(all(tree.form).filter(n => n.type.name === 'SeatFields').length, 1);
    assert.equal(streams.length, 1);
    assert.equal(streams[0].aborted, false);
    assert.equal(calls.length, count, 'resizing must not reload the room');
  }
});

const denied = () => Response.json({ error: 'forbidden' }, { status: 403 });
const roomReads = ['/api/rooms/r1', '/api/rooms/r1/messages?limit=50', '/api/rooms/r1/messages?before_id=9&limit=50'];
for (const path of roomReads) {
  test('T4: remote 403 after list success removes stale detail, navigation and SSE: ' + path, async ctx => {
    let reject = false;
    const { state, tree, view, tabs, calls, streams, emitRoomUpdate } = await roomTree(ctx, remote, url =>
      reject && url === path ? denied() : undefined);
    assert.deepEqual(tabs(), ['rooms']);
    assert.ok(tree.feed);
    assert.equal(streams[0].aborted, false);
    const before = calls.length;
    reject = true;
    if (path.includes('before_id')) act(() => { void button(tree.feed, 'roomEarlier').onClick(); });
    else await emitRoomUpdate('r1');
    await flush();
    assert.ok(calls.slice(before).some(([, url]) => url === path));
    assert.equal(state.getState().roomsUnavailable, true);
    notice(view(), 'roomUnavailable');
    assert.equal(tree.panel, undefined);
    assert.equal(tree.feed, undefined);
    assert.deepEqual(tabs(), []);
    assert.equal(streams.length, 1);
    assert.ok(streams[0].aborted, 'room SSE must close');
    const count = calls.length;
    act(() => { state.applyMesh(remote); window.dispatchEvent(new Event('online')); });
    await flush();
    assert.equal(calls.length, count, 'neither polling nor online events can retry a denied room');
  });
}

for (const [mesh, status] of [[local, 403], [remote, 500]]) {
  test('T4: ' + (mesh === local ? 'local 403' : 'remote 500') + ' on room detail remains retryable', async ctx => {
    let failing = true;
    const { state, tree, streams, tabs } = await roomTree(ctx, mesh, path =>
      failing && path === roomReads[0] ? Response.json({ error: 'failed' }, { status }) : undefined);
    assert.equal(state.getState().roomsUnavailable, false);
    assert.ok(tabs().includes('rooms'));
    assert.equal(streams[0].aborted, false);
    assert.ok(props(tree.panel, 'notice').some(n => n.error));
    failing = false;
    act(() => button(tree.panel, 'retry').onClick());
    await flush();
    assert.ok(tree.feed);
    assert.equal(streams.length, 1);
  });
}

for (const change of ['recovery', 'epoch']) {
  test('T4: a late 403 from a previous room read cannot disable the new ' + change, async ctx => {
    const gate = Promise.withResolvers();
    const path = roomReads[change === 'epoch' ? 2 : 1];
    let hold = false;
    const { state, view, tree, tabs, streams, calls, emitRoomUpdate } = await roomTree(ctx, remote, url =>
      hold && url === path ? gate.promise : undefined);
    const before = calls.length;
    hold = true;
    if (change === 'epoch') act(() => { void button(tree.feed, 'roomEarlier').onClick(); });
    else await emitRoomUpdate('r1');
    await flush();
    assert.ok(calls.slice(before).some(([, url]) => url === path));
    hold = false;
    const generation = state.getState()[change];
    if (change === 'recovery') await act(async () => state.recoverThreads(new AbortController().signal));
    else act(() => { state.applyMesh({ demo_mode: true }); state.applyMesh({ ...remote, demo_mode: false }); });
    assert.ok(state.getState()[change] > generation);
    await flush();
    gate.resolve(denied());
    await flush();
    notice(view(), 'roomReadOnly');
    assert.deepEqual(tabs(), ['rooms']);
    assert.equal(state.getState().roomsUnavailable, false);
    assert.ok(tree.feed);
    assert.ok(!props(tree.panel, 'notice').some(n => n.error));
    assert.equal(streams[0].aborted, true);
    assert.equal(streams.at(-1).aborted, false);
    assert.equal(button(tree.feed, 'roomEarlier').disabled, false);
  });
}

test('T4: tunnel rooms stay browsable but all mutations, even stale local callbacks, are blocked', async ctx => {
  const room = { id: 'r1', title: 'Team', status: 'active', mode: 'divide' };
  const seat = { id: 's', node_id: 'n', adapter_id: 'a', nickname: 'dev', status: 'active', permission_tier: 'plan' };
  const { state, load, mount, calls } = await fixture(ctx, path => {
    if (path.includes('/messages?')) return { messages: [{ id: 1, kind: 'user', body: 'visible' }] };
    if (path === '/api/rooms/r1') return { room, tasks: [], seats: [seat], active_snapshots: [] };
    return { rooms: [room] };
  });
  state.applyMesh(local);
  const view = mount((await load('RoomView')).default);
  view();
  await flush();
  const panel = () => component(view(), 'RoomPanel').props;
  const localPanel = panel();
  assert.equal(localPanel.disabled, false);
  assert.equal(await localPanel.write(async () => {}), true);
  await flush();
  act(() => state.applyMesh(remote));
  await flush();
  notice(view(), 'roomReadOnly');
  assert.equal(button(view(), 'roomCreate').disabled, true);
  assert.equal(button(view(), 'roomRefresh'), undefined);
  assert.equal(button(view(), 'roomFilter_all').disabled, false);
  for (const p of [localPanel, panel()]) {
    let writes = 0;
    assert.equal(await p.write(async () => { writes++; }), false);
    assert.equal(writes, 0);
  }
  const child = (tree, name, patch) => {
    const n = component(tree, name);
    return mount(() => n.type({ ...n.props, ...patch }));
  };
  const detail = child(view(), 'RoomPanel');
  detail();
  await flush();
  const checkDisabled = (tree, keys) => {
    for (const key of keys) assert.equal(button(tree, key)?.disabled, true, key);
  };
  checkDisabled(child(detail(), 'RoomHeader')(), ['roomPause', 'roomArchive', 'roomDelete']);
  checkDisabled(child(detail(), 'RoomHeader', { room: { ...room, status: 'paused' } })(), ['roomResume']);
  const seats = child(detail(), 'Seats')();
  checkDisabled(seats, ['roomAddSeat']);
  const card = child(seats, 'SeatCard')();
  assert.equal(props(card, 'select')[0].disabled, true);
  checkDisabled(card, ['roomSleep', 'roomStop', 'remove']);
  checkDisabled(child(seats, 'SeatCard', { seat: { ...seat, status: 'dormant' } })(), ['roomWake']);
  checkDisabled(child(detail(), 'Tasks')(), ['roomAddTask']);
  const feed = child(detail(), 'MessageFeed')();
  assert.ok(all(feed).some(n => n.props.children === 'visible'));
  assert.equal(props(feed, 'textarea')[0].disabled, true);
  checkDisabled(feed, ['send']);
  for (const name of ['map', 'chronicle']) {
    act(() => button(detail(), 'roomPane_' + name).onClick());
    assert.ok(all(detail()).some(n => n.props.detail?.room.id === 'r1' && n.props.messages?.[0].body === 'visible'));
  }
  assert.ok(calls.every(([method]) => method === 'GET'));
});

test('T4: topology capabilities reach normal and dense desktop cards, mobile cards, graph probes and manager', async ctx => {
  const { state, url, mount } = await fixture(ctx, assert.fail);
  const topology = await moduleUrl('topologyData.ts', { './state': url, './hud': data('export const nodeRtt = () => "0";') });
  const { useTopology } = await import(topology);
  const { DesktopBoard } = await import(await moduleUrl('DesktopBoard.tsx', {
    'preact/jsx-runtime': jsx, './types': typesUrl, './state': url, './topologyData': topology,
    './UnitCards': data('export const AgentCard = "agent", MicroAgentCard = "micro";'),
    './icons': data('export const Send = "i", ShieldCheck = "i";'),
    './IconsExtra': data('export const ArrowLeftRight = "i", ArrowUpRight = "i", Cable = "i", ChevronDown = "i", Cloud = "i", Cpu = "i", Monitor = "i", Plus = "i", Radio = "i", Route = "i", Smartphone = "i", Terminal = "i";'),
    './Effects': data('export const OrbitRipple = "i", Section = "section", Topology = "div", useThemeTone = () => "dark";'),
    './extensions': data('export const ExtensionHost = "div", extensionSlots = () => [], getExtLinks = () => [], subscribeExtLinks = () => {};'),
    './uiCore': data('export const themeAsset = () => "";'),
  }, src => src.replace("import './board.css';", '')));
  const managed = [];
  const board = mount(() => DesktopBoard({ data: useTopology(), onManage: id => managed.push(id) }));
  for (const [kind, adapters] of [['agent', ['codex']], ['micro', ['codex', 'a', 'b', 'c', 'd']]]) {
    for (const mesh of [remote, local, remote]) {
      act(() => state.applyMesh({ ...mesh, nodes: [{ id: 'desk', name: 'Desk', online: true, adapters }] }));
      const cards = props(board(), kind);
      assert.equal(cards.length, adapters.length);
      assert.ok(cards.every(c => c.canProbe === mesh.local_setup));
      const add = button(board(), 'addAgent');
      assert.equal(!!add, mesh.local_setup);
      add?.onClick();
    }
  }
  assert.deepEqual(managed, ['desk', 'desk']);
  assert.match(await read('MobileHome.tsx'), /<AgentCard[^>]+canProbe=\{data\.localSetup\}/);
  for (const file of ['DesktopCloud.tsx', 'MobileMesh.tsx']) {
    assert.match(await read(file), /!data\.demo && data\.localSetup && <ProbeButton/);
  }
  const view = await read('views/TopologyView.tsx');
  assert.match(view, /onManage=\{data\.localSetup \? setAgentNode : undefined\}/);
  assert.match(view, /data\.localSetup && agentNode && <AgentManagerModal/);
});

test('T4: both inbox launchers propagate localSetup; the inbox blocks programmatic remote MCP cancel only', async ctx => {
  const app = await read('App.tsx');
  assert.match(await read('views/TopbarTools.tsx'), /setInbox\(true\)/);
  assert.match(app, /setInbox\(target === 'inbox'\)/);
  assert.match(app, /inbox && inboxReady &&\s*<DecisionInbox[^>]+localSetup=\{localSetup\}/);
  const items = ['mcp', 'adapter', 'room'].map(source => ({ id: source, source, kind: 'approval', options: [] }));
  const { mount, load, calls } = await fixture(ctx, (_, method) => method === 'GET' ? { items } : { ok: true });
  const { default: Inbox, DecisionItemCard } = await load('DecisionInbox');
  const input = { localSetup: false, revision: 1, onCount() {}, close() {} };
  const view = mount(() => Inbox(input));
  view();
  await flush();
  const cards = () => props(view(), DecisionItemCard);
  const posts = () => calls.filter(([method]) => method === 'POST');
  const mcp = cards()[0];
  for (const item of [items[0], { ...items[0], kind: 'question' }, { ...items[0], options: [{ optionId: 'once' }] }]) {
    assert.equal(button(DecisionItemCard({ ...mcp, item }), 'inboxCancel'), undefined);
  }
  mcp.onSubmit('cancel');
  await flush();
  assert.deepEqual(posts(), []);
  for (const other of cards().slice(1)) assert.ok(button(DecisionItemCard(other), 'inboxCancel'));
  input.localSetup = true;
  button(DecisionItemCard(cards()[0]), 'inboxCancel').onClick();
  await flush();
  assert.deepEqual(posts(), [['POST', '/api/inbox/mcp/resolve', { decision: 'cancel' }]]);
});

test('T4: MCP cancel fails closed with no capability and rechecks it on old callbacks; adapter cancel still posts', async ctx => {
  const items = [{ id: 'one', source: 'mcp', kind: 'approval' }, { id: 'two', source: 'adapter', kind: 'question' }];
  const { mount, load, calls } = await fixture(ctx, (_, method) => method === 'GET' ? { items } : { ok: true });
  const { default: Inbox, DecisionItemCard } = await load('DecisionInbox');
  const input = { revision: 1, onCount() {}, close() {} };
  const view = mount(() => Inbox(input));
  const cards = () => props(view(), DecisionItemCard);
  const posts = () => calls.filter(([method]) => method === 'POST');
  view();
  await flush();
  const [unknown] = cards();
  assert.equal(button(DecisionItemCard(unknown), 'inboxCancel'), undefined);
  unknown.onSubmit('cancel');
  await flush();
  assert.deepEqual(posts(), []);

  input.localSetup = true;
  const oldCancel = button(DecisionItemCard(cards()[0]), 'inboxCancel').onClick;
  input.localSetup = false;
  const [remoteMcp, remoteAdapter] = cards();
  assert.equal(button(DecisionItemCard(remoteMcp), 'inboxCancel'), undefined);
  oldCancel();
  await flush();
  assert.deepEqual(posts(), []);
  button(DecisionItemCard(remoteAdapter), 'inboxCancel').onClick();
  await flush();
  assert.deepEqual(posts(), [['POST', '/api/inbox/two/resolve', { decision: 'cancel' }]]);
});
