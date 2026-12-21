import assert from 'node:assert/strict';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, i18n, moduleUrl } from './load.mjs';

const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const roomApi = await moduleUrl('roomApi.ts', { './api': apiUrl });
const api = await import(roomApi);
const stubs = data(`
  export const state = {
    mesh: { local_setup: true, can_check_update: true, self: { id: 'local' }, event_cursor: 10 },
    nodes: ['local', 'peer'].map(id => ({ id, adapters: [{ id: 'dev' }, { id: 'qa' }] }))
  };
  export const getState = () => state, useStore = select => select(state), agentDisplay = id => id;
  export const isMobileClient = null, pushTarget = null, beginWrite = null, markRoomsUnavailable = null,
    selectCommander = null, Modal = null, Notice = null, readWorkspaces = async () => [];
`);
const { state } = await import(stubs);
const hooks = data(`
  let slots, index;
  export function mount(component) {
    const values = [];
    const render = props => { slots = values; index = 0; return component(props); };
    render.stop = () => values.forEach(value => value.cleanup?.());
    return render;
  }
  export function useState(initial) {
    const slot = slots[index++] ??= { value: typeof initial === 'function' ? initial() : initial };
    return [slot.value, next => { slot.value = typeof next === 'function' ? next(slot.value) : next; }];
  }
  export function useRef(current) { return useState({ current })[0]; }
  export function useEffect(run, deps) {
    const i = index++, prev = slots[i];
    if (!prev || deps.some((value, k) => value !== prev.deps[k])) {
      prev?.cleanup?.();
      slots[i] = { deps, cleanup: run() };
    }
  }
  export function useLayoutEffect() {}
`);
const { mount } = await import(hooks);
const view = async (name, expose = '') => import(await moduleUrl('views/' + name + '.tsx', {
  '../draftStore': await moduleUrl('draftStore.ts'),
  'preact/compat': import.meta.resolve('preact/compat'), 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
  'preact/hooks': hooks, '../roomApi': roomApi, '../api': apiUrl, '../i18n/room/zh-CN': await moduleUrl('i18n/room/zh-CN.ts'),
  '../App': stubs, '../state': stubs, '../ui': stubs, '../uiCore': stubs, '../types': stubs, '../routeApi': stubs,
}, src => src.replace("import './room.css';", '') + '\n' + expose));
const rooms = await view('RoomView', 'export { RoomPanel, RoomHeader, Seats, Tasks, SeatCard, AddSeatForm, RoomChronicle };');
const modal = await view('RoomCreateModal', 'export { SeatFields };');
const { default: Chronicle, extractMilestones } = await view('RoomChronicle');
await i18n.withScope('room', Promise.resolve());
await i18n.setLocale('en');

function props(tree, type) {
  if (Array.isArray(tree)) return tree.flatMap(child => props(child, type));
  if (!tree?.props) return [];
  return [...(tree.type === type ? [tree.props] : []), ...props(tree.props.children, type)];
}
const button = (tree, key) => props(tree, 'button').find(p => p.children === i18n.t(key));
const seat = { room_id: 'r', id: 's', epoch: 9, nickname: 'author', is_starter: true, status: 'idle',
  node_id: 'local', adapter_id: 'dev', workspace_id: 'project', permission_tier: 'ask' };
const room = { id: 'r', title: 'Team', mode: 'divide', epoch: 4, status: 'active', phase: 'running', updated_at: 20 };
const detail = { room, seats: [seat], tasks: [], active_snapshots: [] };
const write = async operation => { await operation(); return true; };
const seatUrl = '/api/rooms/r/seats/s';

function mockApi(ctx, respond = () => Response.json({ ok: true })) {
  const calls = [], prompts = [], original = state.mesh;
  globalThis.location = { origin: 'https://unit.test', hash: '#rooms' };
  globalThis.window = Object.assign(new EventTarget(), { confirm(text) { prompts.push(text); return false; } });
  ctx.after(() => { state.mesh = original; delete globalThis.location; delete globalThis.window; });
  ctx.mock.method(globalThis, 'fetch', async (url, init) => {
    calls.push([init.method ?? 'GET', url, init.body && JSON.parse(init.body)]);
    return respond(url, init);
  });
  return { calls, prompts };
}

test('seat stop never pauses the room; fresh sessions require an idle, enabled seat and confirmation', ctx => {
  const { calls, prompts } = mockApi(ctx);
  const card = mount(rooms.SeatCard);
  const show = (status = 'idle', disabled = false) => card({ seat: { ...seat, status }, snapshots: [], disabled, write });
  const header = mount(rooms.RoomHeader)({ room, disabled: false, write, onRoom() {} });
  assert.equal(i18n.t('roomStop'), 'Stop seat');
  assert.equal(i18n.t('roomPause'), 'Pause room');
  button(show('busy'), 'roomStop').onClick();
  button(header, 'roomPause').onClick();
  assert.deepEqual(calls, [
    ['POST', seatUrl, { action: 'stop', pause_room: false, expected_seat_epoch: 9 }],
    ['POST', '/api/rooms/r/pause', { expected_room_epoch: 4 }],
  ]);
  assert.equal(button(show('removed'), 'roomAfresh'), undefined);
  for (const tree of [show('busy'), show('waiting'), show('dormant'), show('idle', true)]) {
    const fresh = button(tree, 'roomAfresh');
    assert.equal(fresh.disabled, true);
    fresh.onClick();
  }
  assert.deepEqual(prompts, []);
  const fresh = button(show(), 'roomAfresh');
  assert.equal(fresh.disabled, false);
  fresh.onClick();
  assert.deepEqual(prompts, [i18n.t('roomAfreshConfirm', { name: 'author' })]);
  assert.equal(calls.length, 2);
  window.confirm = () => true;
  fresh.onClick();
  assert.deepEqual(calls[2], ['POST', seatUrl, { action: 'afresh', expected_seat_epoch: 9 }]);
});

test('rebind edits only the four binding fields and checks the live owner and target before a full grant', async ctx => {
  const card = mount(rooms.SeatCard), form = mount(modal.AddSeatForm), fields = mount(modal.SeatFields);
  ctx.after(fields.stop);
  const { calls, prompts } = mockApi(ctx);
  const show = () => card({ seat, snapshots: [], disabled: false, write });
  button(show(), 'roomRebind').onClick();
  const [binding] = props(show(), rooms.AddSeatForm);
  const edit = () => form(binding);
  const inputs = () => fields(props(edit(), modal.SeatFields)[0]);
  const select = (index, value) => props(inputs(), 'select')[index].onChange({ currentTarget: { value } });
  const values = () => props(inputs(), 'select').map(p => p.value);
  const submit = () => props(edit(), 'form')[0].onSubmit({ preventDefault() {} });
  assert.deepEqual(values(), ['local', 'dev', 'project', 'ask']);
  assert.equal(props(inputs(), 'input').length, 0);
  select(0, 'peer');
  assert.deepEqual(values(), ['peer', '', '', 'ask']);
  select(1, 'qa');
  select(2, 'other');
  assert.equal(props(inputs(), 'option').find(p => p.value === 'full_access').disabled, true);
  select(3, 'full_access');
  submit();
  select(0, 'local');
  select(1, 'qa');
  select(2, 'ws / two+');
  select(3, 'full_access');
  const owner = state.mesh;
  const stale = props(edit(), 'form')[0].onSubmit;
  const quick = props(show(), 'select')[0].onChange;
  state.mesh = { ...owner, local_setup: false };
  stale({ preventDefault() {} });
  state.mesh = { ...owner, self: { id: 'peer' } };
  stale({ preventDefault() {} });
  quick({ currentTarget: { value: 'full_access' } });
  state.mesh = owner;
  assert.deepEqual(prompts, []);
  submit();
  assert.equal(prompts.length, 1);
  assert.deepEqual(calls, []);
  window.confirm = () => true;
  submit();
  await setImmediate();
  assert.deepEqual(calls, [['POST', seatUrl, { action: 'rebind', node_id: 'local', adapter_id: 'qa',
    workspace_id: 'ws / two+', permission_tier: 'full_access', expected_seat_epoch: 9 }]]);
  assert.equal(props(show(), rooms.AddSeatForm).length, 0);

  button(show(), 'roomRebind').onClick();
  const [next] = props(show(), rooms.AddSeatForm);
  const remote = mount(modal.AddSeatForm);
  const target = { node_id: 'peer', adapter_id: 'dev', workspace_id: 'shared', permission_tier: 'plan' };
  props(remote(next), modal.SeatFields)[0].change({ ...target, nickname: 'ignored', is_starter: true });
  window.confirm = assert.fail;
  props(remote(next), 'form')[0].onSubmit({ preventDefault() {} });
  await setImmediate();
  assert.deepEqual(calls[1], ['POST', seatUrl, { action: 'rebind', ...target, expected_seat_epoch: 9 }]);
});

test('both panels open on entry and the empty room guide opens the add form in one click', () => {
  const seats = mount(rooms.Seats);
  const empty = { detail: { ...detail, seats: [] }, disabled: false };
  const tree = seats(empty);
  for (const panel of [tree, mount(rooms.Tasks)(empty)]) assert.equal(props(panel, 'details')[0].open, true);
  assert.deepEqual(props(tree, 'li').map(p => p.children), [i18n.t('roomFirstSeat'), i18n.t('roomFirstTask')]);
  const add = button(tree, 'roomAddSeat');
  assert.equal(add.class ?? add.className, 'primary');
  add.onClick();
  const [form] = props(seats(empty), rooms.AddSeatForm);
  assert.equal(form.rebind, undefined);
  form.close();
  assert.equal(props(seats({ detail }), 'ol').length, 0);
  assert.equal(button(seats({ ...empty, disabled: true }), 'roomAddSeat').disabled, true);
});

test('chronicle bounds page sizes, preserves opaque and numeric cursors, and leaves feed defaults alone', async ctx => {
  const { calls } = mockApi(ctx);
  await api.listRooms();
  await api.listRooms('paused');
  await api.listChronicle('a/b');
  await api.listChronicle('r', { limit: 1, before: 'a+b /?&x=1' });
  await api.listChronicle('r', { before: 10.25 });
  await api.listMessages('r');
  await api.listMessages('r', 8, undefined, 200);
  for (const limit of [0, -1, 1.5, 201, NaN, Infinity, '50', null]) {
    assert.throws(() => api.listChronicle('r', { limit }));
    assert.throws(() => api.listMessages('r', undefined, undefined, limit));
  }
  for (const before of ['', '   ', NaN, Infinity, -1, {}, null]) assert.throws(() => api.listChronicle('r', { before }));
  assert.deepEqual(calls.map(([method, url]) => method + ' ' + url), [
    'GET /api/rooms?status=active&limit=50', 'GET /api/rooms?status=paused&limit=50',
    'GET /api/rooms/a%2Fb/chronicle?limit=200', 'GET /api/rooms/r/chronicle?limit=1&before=a%2Bb+%2F%3F%26x%3D1',
    'GET /api/rooms/r/chronicle?limit=200&before=10.25', 'GET /api/rooms/r/messages?limit=50',
    'GET /api/rooms/r/messages?before_id=8&limit=200',
  ]);
});

test('chronicle wire types outrank subtypes and deduplicate decisions, handoffs, tasks and messages', () => {
  const input = { ...detail, seats: [
    { ...seat, id: 'seat-a' }, { ...seat, id: 'seat-b', nickname: 'reviewer' }, { ...seat, id: 'seat-c', nickname: 'helper' },
  ], tasks: [{ id: 'prepare', room_id: 'r', kind: 'work', title: 'Snapshot', status: 'done', updated_at: 1797700001 }] };
  const feed = [{ id: 101, room_id: 'r', kind: 'user', created_at: 1797700000, body: 'Begin' },
    { id: 102, room_id: 'r', kind: 'question', created_at: 1797700000.5, body: 'Feed copy' }];
  const approval = { id: 'decision:31', type: 'decision', ts: 1797700003.125, room_id: 'r', seat_id: 'seat-a',
    decision_id: 'd31', kind: 'approval', status: 'accepted', filtered: false, title: 'Edit', summary: 'Check docs' };
  const question = { ...approval, id: 'decision:32', decision_id: 'd32', ts: 1797700004, kind: 'question',
    status: 'pending', title: 'Proceed?', summary: 'Proceed?' };
  const handoff = { id: 'handoff:12', type: 'handoff', ts: 1797700002, room_id: 'r', seat_id: 'seat-b',
    task_id: 'review', kind: 'review', status: 'doing', title: 'Review notes', epoch: 2, needs: ['prepare'],
    from_seat_ids: ['seat-a'], to_seat_id: 'seat-b' };
  const task = { id: 'task:11', type: 'task', ts: 1797700001, room_id: 'r', seat_id: 'seat-a', task_id: 'prepare',
    kind: 'work', status: 'done', title: 'Prepare notes', epoch: 3, needs: [], result_summary: 'Notes ready' };
  const message = { id: 'message:101', type: 'message', ts: 1797700000, room_id: 'r', seat_id: null,
    message_id: 101, kind: 'user', body: 'Begin', from_seat_id: null, to_seat_id: null, reply_to_msg_id: null };
  const ask = { ...message, id: 'message:102', ts: 1797700000.5, message_id: 102, kind: 'question', body: 'Ready?' };
  const events = [question, approval, handoff, task, ask, message];
  const rows = extractMilestones(input, feed, [...events, ...events]).filter(row => row.kind !== 'room');
  assert.deepEqual(rows.map(row => [row.kind, row.labels, row.text]), [
    ['message', ['roomMessage_user'], 'Begin'],
    ['message', ['roomMessage_question'], 'Ready?'],
    ['task', ['roomEventTask'], '@author · Prepare notes · done'],
    ['handoff', ['roomHandoff'], '@author → @reviewer · Review notes · doing'],
    ['approval', ['roomApproval'], '@author · Edit · Check docs · accepted'],
    ['approval', ['roomApproval'], '@author · Proceed? · pending'],
  ]);
  assert.deepEqual(rows.slice(0, 3).map(row => row.id), ['message:101', 'message:102', 'task:prepare']);
  assert.equal(rows[4].ts, 1797700003.125);
  const variants = extractMilestones(input, [], [
    { ...handoff, from_seat_ids: ['seat-a', '', '  ', 'seat-c'] },
    { ...task, title: '', head_line: 'Ignored' },
    { ...approval, type: 'unknown' },
  ]);
  assert.equal(variants.find(row => row.kind === 'handoff').text, '@author, @helper → @reviewer · Review notes · doing');
  assert.equal(variants.find(row => row.kind === 'task').text, '@author · Notes ready · done');
  assert.equal(variants.find(row => row.kind === 'approval').text, rows[4].text);
});

test('recorded approvals and handoffs survive the feed cap and replace only matching snapshot and feed keys', ctx => {
  ctx.mock.method(Date, 'now', () => 120000);
  const input = { ...detail, tasks: [{ id: 't', room_id: 'r', kind: 'work', title: 'old', status: 'done', updated_at: 4 }] };
  const messages = [{ id: 7, room_id: 'r', kind: 'answer', created_at: 6, body: 'prior' }];
  const events = Array.from({ length: 61 }, (_, id) => [
    { id, kind: 'approval', ts: id, summary: 'Check ' + id, status: 'approved', seat_id: 's' },
    { id, type: 'handoff', created_at: id + 0.5, title: 'Next ' + id, from_seat_id: 's', to_seat_id: 'qa' },
  ]).flat();
  events.push(events[0], { id: 'handoff:0', kind: 'handoff', ts: 0.5, title: 'Next 0', from_seat_id: 's', to_seat_id: 'qa' },
    { id: 'evt1', kind: 'message', message_id: 7, updated_at: 7, head_line: '<b>literal</b>', body: 'ignored' },
    { id: 'evt2', kind: 'task', task_id: 't', ts: 4, body: 'Revised' },
    { id: 'earlier', kind: 'task', task_id: 't', ts: 3, body: 'Previous' },
    { kind: 'worktree', id: 'w', ts: 5, worktree_branch: 'topic' },
    { kind: 'seat', id: 's', ts: 6, seat_id: 's', status: 'busy' },
    { kind: 'room', id: 'r', ts: 21, title: 'Team' },
    { kind: 'approval', id: 'no', ts: -1 }, { kind: 'handoff', id: 'no', ts: '3' },
    { kind: 'message', message_id: 7, room_id: 'other', ts: 8, body: 'foreign' }, { kind: 'unknown', ts: 1 });
  const rows = extractMilestones(input, messages, events);
  assert.equal(rows.length, 127);
  assert.equal(new Set(rows.map(row => row.id)).size, rows.length);
  assert.equal(rows.filter(row => row.labels.includes('roomApproval')).length, 61);
  assert.equal(rows.filter(row => row.labels.includes('roomHandoff')).length, 61);
  const text = id => rows.find(row => row.id === id).text;
  assert.equal(text('approval:60'), '@author · Check 60 · approved');
  assert.equal(text('handoff:0'), '@author → qa · Next 0');
  assert.equal(text('message:7'), '<b>literal</b>');
  assert.equal(text('task:t'), 'Revised');
  assert.equal(text('worktree:w'), 'topic');
  assert.equal(text('seat:s'), '@author · busy');
  assert.deepEqual(extractMilestones(input, messages, []), extractMilestones(input, messages));
  let clicks = 0;
  const tree = Chronicle({ detail: input, messages, events, expanded: {}, hasMore: true, onLoadMore: () => clicks++ });
  assert.equal(props(tree, 'li').length, rows.length);
  assert.ok(props(tree, 'span').some(p => p.children === '<b>literal</b>'));
  button(tree, 'roomEarlierEvents').onClick();
  assert.equal(clicks, 1);
});

test('watchRoom coalesces room.updated frames within 60 ms of the first frame', async ctx => {
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  let stream, refreshed = 0;
  ctx.after(() => { stop(); stream.close(); });
  mockApi(ctx, () => new Response(new ReadableStream({ start(c) { stream = c; } }),
    { headers: { 'Content-Type': 'text/event-stream' } }));
  const stop = rooms.watchRoom('r', () => refreshed++);
  async function update(seq) {
    stream.enqueue(new TextEncoder().encode('data: ' + JSON.stringify({
      seq, type: 'room.updated', payload: { room_id: 'r' }, node_id: 'hub', adapter_id: 'system',
    }) + '\n\n'));
    await setImmediate();
  }
  await update(11);
  ctx.mock.timers.tick(59);
  await update(12);
  assert.equal(refreshed, 0);
  ctx.mock.timers.tick(1);
  assert.equal(refreshed, 1);
  ctx.mock.timers.tick(60);
  assert.equal(refreshed, 1);
});

test('only the active chronicle pages and refreshes with SSE/revision; stale reads and 404s never replace the feed', async ctx => {
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  let stream, revision = 0;
  const render = mount(rooms.RoomPanel);
  const panel = () => render({ id: 'r', revision, epoch: 1, recovery: 0, onRoom() {} });
  const history = () => props(panel(), rooms.RoomChronicle)[0];
  const head = { id: 'a', kind: 'approval', ts: 10, summary: 'Approved' };
  const tail = { id: 'h', kind: 'handoff', ts: 2, title: 'Review' };
  const messages = [{ id: 8, room_id: 'r', kind: 'question', created_at: 6, body: 'Ready?' }];
  const pending = [];
  // FIFO: abort the observer and close its stream before restoring the browser globals.
  ctx.after(() => { render.stop(); stream?.close(); });
  const { calls } = mockApi(ctx, (url, init) => {
    if (url.startsWith('/api/events')) return new Response(new ReadableStream({ start(c) { stream = c; } }),
      { headers: { 'Content-Type': 'text/event-stream' } });
    if (url.endsWith('/messages?limit=50')) return Response.json({ messages });
    if (url === '/api/rooms/r') return Response.json(detail);
    return new Promise(resolve => pending.push({ url, signal: init.signal, resolve }));
  });
  async function reply(body, status = 200) {
    pending.shift().resolve(Response.json(body, { status }));
    await setImmediate();
  }
  async function refresh() {
    revision++;
    panel();
    await setImmediate();
    panel();
  }
  panel();
  await setImmediate();
  button(panel(), 'roomPane_map').onClick();
  panel();
  assert.equal(pending.length, 0);
  button(panel(), 'roomPane_chronicle').onClick();
  panel();
  assert.equal(pending[0].url, '/api/rooms/r/chronicle?limit=200');
  assert.equal(history().loading, true);
  await reply({ events: [head], has_more: true, next_before: 'p+1' });
  assert.equal(history().hasMore, true);
  history().onLoadMore();
  assert.equal(pending[0].url, '/api/rooms/r/chronicle?limit=200&before=p%2B1');
  await reply({ events: [head, tail], has_more: false });
  assert.deepEqual(history().events, [head, tail]);
  assert.equal(history().hasMore, false);

  for (const [seq, type] of [[11, 'room.updated'], [12, 'room.paused']]) {
    stream.enqueue(new TextEncoder().encode('data: ' + JSON.stringify({
      seq, type, payload: { room_id: 'r' }, node_id: 'hub', adapter_id: 'system',
    }) + '\n\n'));
  }
  await setImmediate();
  ctx.mock.timers.tick(59);
  assert.equal(calls.length, 5);
  ctx.mock.timers.tick(1);
  await setImmediate();
  panel();
  assert.equal(pending.length, 1);
  const latest = { ...head, id: 'new', ts: 31 };
  await reply({ events: [latest, head], has_more: true, next_before: 'p+2' });
  assert.deepEqual(history().events, [latest, head, tail]);

  for (const next_before of ['', '  ']) {
    await refresh();
    await reply({ events: [latest, head, tail], has_more: true, next_before });
    assert.equal(history().hasMore, false);
    history().onLoadMore();
    assert.equal(pending.length, 0);
  }
  await refresh();
  await refresh();
  assert.equal(pending[0].signal.aborted, true);
  await reply({ events: [tail] });
  assert.deepEqual(history().events, [latest, head, tail]);
  await reply({ error: 'absent' }, 404);
  const fallback = history();
  assert.equal(fallback.loading, false);
  assert.equal(fallback.hasMore, false);
  assert.deepEqual(extractMilestones(fallback.detail, fallback.messages, fallback.events), extractMilestones(detail, messages));
  await refresh();
  button(panel(), 'roomPane_feed').onClick();
  panel();
  assert.equal(pending[0].signal.aborted, true);
  await reply({ events: [tail] });
  button(panel(), 'roomPane_chronicle').onClick();
  panel();
  assert.equal(history().events, undefined);
  render.stop();
  assert.equal(pending[0].signal.aborted, true);
  await reply({ events: [latest] });
});
