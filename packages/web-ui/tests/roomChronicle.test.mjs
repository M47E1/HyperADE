import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import ts from 'typescript';
import { apiUrl, i18n, moduleUrl } from './load.mjs';

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const dataModule = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const hooks = dataModule(`
  let state, index, nextId = 0;
  export function reset(...values) { state = values; }
  export function render(fn) { index = 0; return fn(); }
  export function useId() {
    const key = index++;
    if (!(key in state)) state[key] = 'id-' + (++nextId);
    return state[key];
  }
  export function useState(value) {
    const key = index++;
    if (!(key in state)) state[key] = typeof value === 'function' ? value() : value;
    return [state[key], next => { state[key] = typeof next === 'function' ? next(state[key]) : next; }];
  }
  export function useRef(current) { return useState({ current })[0]; }
  export function useEffect() {} export function useLayoutEffect() {}
`);
const { render, reset } = await import(hooks);
const zhUrl = await moduleUrl('i18n/room/zh-CN.ts');
const zh = (await import(zhUrl)).default;
const imports = {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/hooks': hooks,
  '../i18n/room/zh-CN': zhUrl,
};
const { default: RoomMap, layoutRoomMap } = await import(await moduleUrl('views/RoomMap.tsx', imports));
const { default: RoomChronicle, extractMilestones, clusterChronicle } =
  await import(await moduleUrl('views/RoomChronicle.tsx', imports));
await i18n.withScope('room', Promise.resolve());
await i18n.setLocale('en');

function props(tree, type) {
  if (Array.isArray(tree)) return tree.flatMap(child => props(child, type));
  if (!tree?.props) return [];
  return [...(tree.type === type ? [tree.props] : []), ...props(tree.props.children, type)];
}

const seats = ['idle', 'busy', 'waiting', 'dormant', 'removed'].map((status, i) =>
  ({ id: 's' + i, nickname: 'seat-' + i, room_id: 'r', status }));
const room = { id: 'r', title: 'Team', lead_seat_id: 's1', phase: 'running', status: 'active', updated_at: 70.5 };
const detail = { room, seats, tasks: [], active_snapshots: [] };
const message = (id, kind, ts, from = 's0', to = 's1') => ({
  id, kind, room_id: 'r', created_at: ts, from_seat_id: from, to_seat_id: to, body: 'Note ' + id,
});
const task = (id, status, updated_at, kind = 'work') => ({ id, title: id, room_id: 'r', kind, status, updated_at });

test('map geometry is stable, finite and inside the viewBox for zero, one, two and many seats', () => {
  for (const n of [0, 1, 2, 3, 4, 5, 9, 32]) {
    const rows = Array.from({ length: n }, (_, i) => ({ ...seats[0], id: 's' + i }));
    const messages = rows.flatMap(({ id: from }, i) => rows.filter(row => row.id !== from)
      .map(({ id: to }, j) => message(i * n + j + 1, 'peer', i, from, to)));
    const map = layoutRoomMap({ ...detail, seats: rows }, messages);
    assert.deepEqual(map, layoutRoomMap({ ...detail, seats: rows.toReversed() }, messages.toReversed()));
    assert.equal(map.nodes.length, n);
    assert.equal(new Set(map.nodes.map(({ x, y }) => [x, y].join())).size, n);
    const [, , width, height] = map.viewBox.split(' ').map(Number);
    assert.ok(width > 0 && height > 0);
    for (const { x, y } of map.nodes) assert.ok(x > 0 && x < width && y > 0 && y < height);
    if (n === 1) assert.deepEqual([map.nodes[0].x, map.nodes[0].y], [width / 2, height / 2]);
    if (n > 1) assert.equal(map.nodes[0].lead, true);
    assert.equal(map.edges.length, messages.length);
    for (const { x1, x2, y1, y2 } of map.edges) {
      assert.ok([x1, x2, y1, y2].every(Number.isFinite));
      assert.ok(Math.hypot(x2 - x1, y2 - y1) >= 24, 'leave a visible shaft before the 12-unit arrowhead');
    }
  }
});

const traffic = [
  message(3, 'question', 11.5), message(9, 'peer', 10), message(2, 'peer', 11.5),
  message(4, 'answer', 12, 's1', 's0'), message(5, 'review', 13, 's1', 's2'), message(6, 'peer', 14, 's2', 's0'),
  message(10, 'question', 15, 's0', 's4'), message(11, 'answer', 16, 's4', 's1'),
  message(12, 'user', 17), message(13, 'system', 18), message(14, 'review', 19, 's2', null),
  message(15, 'review', 20, 's1', 's1'), message(16, 'question', 21, 's0', 'missing'),
  { ...message(17, 'peer', 22), room_id: 'other' }, message(18, 'answer', NaN),
];
const blind = { ...detail, room: { ...room, phase: 'blind_collect' } };

test('directed links keep the newest timestamp then ID; removed, foreign and blind traffic never connects', () => {
  const { nodes, edges } = layoutRoomMap(detail, traffic);
  assert.deepEqual(nodes.map(node => node.id), ['s1', 's0', 's2', 's3']);
  assert.deepEqual(edges.map(edge => [edge.id, edge.from, edge.to, edge.kind]), [
    [3, 's0', 's1', 'question'], [4, 's1', 's0', 'answer'], [5, 's1', 's2', 'review'], [6, 's2', 's0', 'peer'],
  ]);
  assert.deepEqual(edges, layoutRoomMap(detail, traffic.toReversed()).edges);
  assert.notDeepEqual([edges[0].x1, edges[0].y1], [edges[1].x2, edges[1].y2]);
  const isolated = layoutRoomMap(blind, traffic);
  assert.deepEqual(isolated.nodes, nodes);
  assert.deepEqual(isolated.edges, []);
  assert.equal(isolated.blind, true);
});

test('SVG has styled arrows, a keyboard equivalent and a room-scoped selection with inert excerpts', () => {
  reset();
  const snapshot = { seat_id: 's0', room_id: 'r', text_buf: '<b>plain text</b>', updated_at: 4 };
  const data = { ...detail, tasks: [{ ...task('Build', 'doing', 1), owner_seat_id: 's0' }],
    active_snapshots: [snapshot, { ...snapshot, room_id: 'other', text_buf: 'wrong', updated_at: 8 }] };
  const show = (current = data) => render(() => RoomMap({ detail: current, messages: traffic }));
  const tree = show();
  const svg = props(tree, 'svg').find(node => node.role === 'img');
  assert.ok(svg['aria-label']);
  assert.equal(new Set(props(tree, 'line').map(p => p['stroke-dasharray'])).size, 4);
  const firstIds = props(tree, 'marker').map(p => p.id);
  assert.deepEqual(props(tree, 'line').map(p => p['marker-end']), firstIds.map(id => 'url(#' + id + ')'));
  reset();
  const second = show();
  const secondIds = props(second, 'marker').map(p => p.id);
  assert.deepEqual(props(second, 'line').map(p => p['marker-end']), secondIds.map(id => 'url(#' + id + ')'));
  assert.equal(firstIds.filter(id => secondIds.includes(id)).length, 0);
  const buttons = props(second, 'button');
  assert.deepEqual(buttons.map(p => p['aria-pressed']), [true, false, false, false]);
  buttons[1].onClick();
  assert.deepEqual(props(show(), 'p').map(p => p.children.at(-1)), ['Build', snapshot.text_buf]);
  assert.equal(props(show(blind), 'line').length, 0);
  assert.equal(props(show(blind), 'p')[0].children, i18n.t('roomMapBlind'));
  assert.equal(props(show({ ...detail, seats: [] }), 'p')[0].children, i18n.t('roomNoSeats'));
});

test('milestones project current status, worktrees, work, open reviews, Q&A and relevant system messages only', () => {
  const data = { ...detail, seats: [
    { ...seats[0], worktree_branch: 'hyperade/test', last_activity_at: 70 },
    { ...seats[1], worktree_branch: '   ', last_activity_at: 80 },
    { ...seats[2], worktree_branch: 'unknown-time', last_activity_at: null },
  ], tasks: [
    task('pending', 'open', 0), task('start', 'doing', 10), task('wait', 'need', 20), task('finish', 'done', 30),
    task('stop', 'cancelled', 40), task('check', 'open', 40, 'review'), { ...task('foreign', 'done', 30), room_id: 'other' },
  ] };
  const messages = [message(3, 'review', 60), message(2, 'answer', 55), message(1, 'question', 50),
    message(4, 'peer', 60), message(5, 'user', 10), message(6, 'system', 65),
    { ...message(7, 'system', 60), head_line: 'Approval required' },
    { ...message(8, 'system', 61), body: 'Ready for hand-off' },
    { ...message(9, 'system', 62), body: zh.roomHandoff },
    { ...message(10, 'system', 63), root_id: 'approval:7' },
    { ...message(11, 'answer', 64), room_id: 'other' }];
  const rows = extractMilestones(data, messages);
  assert.deepEqual(rows.map(row => row.id), [
    'task:start', 'task:wait', 'task:finish', 'task:check', 'task:stop', 'message:1', 'message:2', 'message:3',
    'message:7', 'message:8', 'message:9', 'message:10', 'worktree:s0', 'room:r',
  ]);
  assert.deepEqual(rows, extractMilestones({ ...data, tasks: data.tasks.toReversed() }, messages.toReversed()));
  assert.deepEqual(rows[3].labels, ['roomKind_review', 'roomTask_open']);
  assert.deepEqual(rows.slice(5, 8).map(row => row.kind), ['question', 'answer', 'review']);
  assert.deepEqual(rows.slice(8, 12).map(row => row.labels[1]), ['roomApproval', 'roomHandoff', 'roomHandoff', 'roomApproval']);
  assert.equal(rows.at(-2).text, '@seat-0 · hyperade/test');
  assert.deepEqual(rows.at(-1).labels, ['roomStatus_active', 'roomPhase_running']);
  assert.equal(rows.at(-1).ts, 70.5);
});

test('missing, non-numeric, negative and unrepresentable seconds do not create phantom milestones', () => {
  for (const ts of [undefined, null, '123', NaN, Infinity, -Infinity, -1, Number.MAX_VALUE]) {
    const data = { room: { ...room, updated_at: ts }, tasks: [task('bad', 'doing', ts)],
      seats: [{ ...seats[0], worktree_branch: 'bad', last_activity_at: ts }] };
    assert.deepEqual(extractMilestones(data, [message(1, 'question', ts)]), []);
    assert.deepEqual(clusterChronicle([{ id: 'bad', ts }], 0), []);
  }
});

test('five-minute windows are newest first, ordered by timestamp then ID inside, and close strictly after 1800s', () => {
  assert.deepEqual(clusterChronicle([], 100), []);
  const rows = Object.freeze([{ id: 'b', ts: 300 }, { id: 'first', ts: 0 }, { id: 'before', ts: 299.999 },
    { id: 'after', ts: 300.1 }, { id: 'a', ts: 300 }]);
  const clusters = clusterChronicle(rows, 2400);
  assert.deepEqual(clusters.map(c => [c.startSec, c.endSec, c.defaultCollapsed, c.milestones.map(m => m.id)]), [
    [300, 600, false, ['a', 'b', 'after']], [0, 300, true, ['first', 'before']],
  ]);
  const [older] = clusterChronicle(rows, 2400.1);
  assert.equal(older.id, clusters[0].id);
  assert.equal(older.defaultCollapsed, true);
  assert.equal(clusterChronicle(rows, 2399.9)[0].defaultCollapsed, false);
});

test('cluster controls preserve manual choices on refresh and render fractional Unix seconds as local time', ctx => {
  ctx.mock.method(Date, 'now', () => 2100 * 1000);
  const expanded = {};
  const show = messages => RoomChronicle({ detail, messages, expanded, onExpand: (id, open) => { expanded[id] = open; } });
  const tree = show([]);
  assert.equal(props(tree, 'time')[0].children, new Intl.DateTimeFormat('en', { timeStyle: 'medium' }).format(70500));
  props(tree, 'button')[0].onClick();
  const updated = show([message(1, 'question', 310), message(2, 'review', 120)]);
  assert.deepEqual(props(updated, 'button').map(p => p['aria-expanded']), [true, false]);
  assert.equal(props(updated, 'li').length, 1);
  props(updated, 'button')[1].onClick();
  assert.equal(props(show([message(2, 'review', 120)]), 'li').length, 2);
});

test('room panel starts on the feed, lazily selects either projection and scopes disclosure choices to a room', async () => {
  const source = await read('views/RoomView.tsx');
  const ast = ts.createSourceFile('RoomView.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  for (const item of ast.statements.filter(ts.isImportDeclaration)) {
    assert.doesNotMatch(item.moduleSpecifier.text, /RoomMap|RoomChronicle/);
  }
  for (const name of ['RoomMap', 'RoomChronicle']) assert.ok(source.includes("lazy(() => import('./" + name + "'))"));
  assert.match(source, /<RoomPanel key=\{id\}/);
  // Keep this RoomPanel-only fixture independent of the shell's global aria string conversion.
  const stubs = dataModule(`
    export const isMobileClient = null, pushTarget = null, beginWrite = null, getState = null,
      markRoomsUnavailable = null, selectCommander = null, useStore = null, useMedia = null, Notice = null;
  `);
  const view = await import(await moduleUrl('views/RoomView.tsx', {
    '../draftStore': await moduleUrl('draftStore.ts'),
    ...imports, 'preact/compat': import.meta.resolve('preact/compat'), '../api': apiUrl, '../kit': stubs,
    '../roomApi': await moduleUrl('roomApi.ts', { './api': apiUrl }), '../App': stubs, '../state': stubs, '../uiCore': stubs,
  }, src => src.replace("import './room.css';", '') + '\nexport { RoomPanel, MessageFeed, RoomMap, RoomChronicle };'));
  reset(detail, { messages: traffic });
  const panel = () => render(() => view.RoomPanel({ id: room.id }));
  const buttons = () => props(panel(), 'button');
  assert.deepEqual(buttons().map(p => p['aria-pressed']), [true, false, false]);
  assert.equal(props(panel(), view.MessageFeed)[0].hidden, false);
  assert.equal(props(panel(), view.RoomMap).length + props(panel(), view.RoomChronicle).length, 0);
  buttons()[1].onClick();
  assert.equal(props(panel(), view.RoomMap)[0].messages, traffic);
  assert.equal(props(panel(), view.MessageFeed)[0].hidden, true);
  buttons()[2].onClick();
  const [chronicle] = props(panel(), view.RoomChronicle);
  assert.equal(chronicle.messages, traffic);
  chronicle.onExpand('0', false);
  buttons()[0].onClick();
  buttons()[2].onClick();
  assert.equal(props(panel(), view.RoomChronicle)[0].expanded['0'], false);
});

test('room views use flat surfaces and inert text with matching localized keys and placeholders', async () => {
  for (const file of ['RoomMap.tsx', 'RoomChronicle.tsx', 'RoomView.tsx', 'room.css']) {
    const code = await read('views/' + file);
    assert.doesNotMatch(code, /[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]|dangerouslySetInnerHTML|innerHTML|outerHTML|insertAdjacentHTML/i, file);
    assert.doesNotMatch(code, /border-?(?:left|inline-?start)|box-?shadow[^;{}]*inset/i, file);
    for (const [block] of code.matchAll(/\{[^{}]*\}/g)) {
      if (/position\s*:\s*['"]?(?:absolute|fixed)/i.test(block)) {
        assert.doesNotMatch(block, /(?:width|inline-?size)\s*:\s*['"]?[1-8](?:\.\d+)?(?:px)?\b/i, file);
      }
    }
    if (file === 'RoomMap.tsx' || file === 'RoomChronicle.tsx') {
      assert.doesNotMatch(code, /fetch\(|apiFetch\(|type="range"|from ['"]\.\.\/api['"]/);
    }
  }
  const en = (await import(await moduleUrl('i18n/room/en.ts'))).default;
  const keys = dict => Object.fromEntries(Object.entries(dict).map(([key, text]) => [key, (text.match(/\{\w+\}/g) ?? []).sort()]));
  assert.deepEqual(keys(en), keys(zh));
  for (const key of ['roomPane_feed', 'roomPane_map', 'roomPane_chronicle', 'roomMapBlind', 'roomChronicleHint']) {
    assert.ok(en[key] && zh[key], key);
  }
});
