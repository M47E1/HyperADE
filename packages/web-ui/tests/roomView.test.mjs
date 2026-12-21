import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import ts from 'typescript';
import { apiUrl, i18n, i18nUrl, moduleUrl, typesUrl } from './load.mjs';

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const roomApi = await moduleUrl('roomApi.ts', { './api': apiUrl });
const api = await import(roomApi);
const dataModule = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const shellUrl = await moduleUrl('App.tsx', {}, source =>
  ts.createSourceFile('App.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX).statements
    .filter(row => ['viewTab', 'homeHash', 'pushTarget', 'navLayout', 'roomNavTabs', 'isMobileClient'].includes(row.name?.text))
    .map(row => row.getText()).join('\n'));
const stateUrl = dataModule(`
  export const state = { mesh: { event_cursor: 10 }, demo: false, nodes: [], epoch: 1, recovery: 0 };
  export const getState = () => state;
  export const markRoomsUnavailable = () => { state.roomsUnavailable = true; };
  export const useStore = f => f(state);
  export const selectCommander = selection => { state.selection = selection; };
  export const beginWrite = () => { if (state.demo) throw Error('unexpected write'); return () => {}; };
`);
const hooks = dataModule(`
  let values, index;
  export function reset() { values = []; index = 0; }
  export function render(fn) { index = 0; return fn(); }
  export function useState(value) {
    const key = index++;
    if (!(key in values)) values[key] = typeof value === 'function' ? value() : value;
    return [values[key], next => { values[key] = typeof next === 'function' ? next(values[key]) : next; }];
  }
  export function useRef(current) { return useState({ current })[0]; }
  export function useEffect() {}
  export function useLayoutEffect() {}
`);
const ui = dataModule('export function Modal() {} export function Notice() {}');
const view = async (file, expose = '') => import(await moduleUrl('views/' + file + '.tsx', {
  '../draftStore': await moduleUrl('draftStore.ts'),
  'preact/compat': import.meta.resolve('preact/compat'), 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
  'preact/hooks': hooks, '../api': apiUrl, '../roomApi': roomApi, '../types': typesUrl,
  '../App': shellUrl, '../state': stateUrl, '../ui': ui, '../uiCore': ui,
  '../kit': dataModule('export const useMedia = () => false;'),
}, src => src.replace("import './room.css';", '') + '\n' + expose));
const rooms = await view('RoomView', 'export { RoomHeader, MessageFeed, SeatCard };');
const modal = await view('RoomCreateModal', 'export { SeatFields };');
const autos = await view('AutomationsView', 'export { RuleEditor, Receiver };');
const { render, reset } = await import(hooks);
await i18n.withScope('room', Promise.resolve());
await i18n.setLocale('en');

function nodes(tree) {
  if (Array.isArray(tree)) return tree.flatMap(nodes);
  if (!tree?.props) return [];
  return [tree, ...nodes(tree.props.children)];
}
const props = (tree, type) => nodes(tree).filter(n => n.type === type).map(n => n.props);

test('Room views use inert text, tonal surfaces and a single-column mobile breakpoint', async () => {
  for (const file of ['views/RoomView.tsx', 'views/RoomCreateModal.tsx', 'views/AutomationsView.tsx', 'views/room.css', 'roomApi.ts']) {
    const code = await read(file);
    assert.doesNotMatch(code, /[\u3400-\u9fff]|dangerouslySetInnerHTML|innerHTML|outerHTML|insertAdjacentHTML/i, file);
    assert.doesNotMatch(code, /border-?(?:left|inline-?start)|box-?shadow[^;{}]*inset\s+(?!0(?:px)?\s)/i, file);
    for (const [block] of code.matchAll(/\{[^{}]*\}/g)) {
      if (/position\s*:\s*['"]?(?:absolute|fixed)/i.test(block)) {
        assert.doesNotMatch(block, /(?:width|inline-?size)\s*:\s*['"]?[1-8](?:\.\d+)?(?:px)?\b/i, file);
      }
    }
  }
  assert.match(await read('views/room.css'), /@media \(max-width: 890px\)[\s\S]*grid-template-columns: minmax\(0, 1fr\)/);
});

test('navigation keeps the legacy fallback and Commander placement with and without extensions', async () => {
  const { navLayout, viewTab, homeHash } = await import(shellUrl);
  const { tabFromHash } = await import(typesUrl);
  for (const hash of ['#rooms', '#automations', '#topology', '#commander', '#drop', '#ext/test/2']) {
    assert.equal(homeHash(hash, 'auto', 1), hash);
    assert.equal(viewTab(tabFromHash(hash), hash), hash.slice(1));
  }
  for (const hash of ['', '#rooms?x', '#unknown']) assert.equal(viewTab(tabFromHash(hash), hash), 'topology');
  assert.equal(viewTab(tabFromHash('#settings'), '#settings'), 'theme');
  const extra = { key: 'ext/demo/0' };
  assert.deepEqual(navLayout(['rooms', 'automations', extra], false), ['topology', 'commander', 'rooms', 'automations', extra, 'drop', null]);
  assert.deepEqual(navLayout(['rooms', 'automations'], true), ['topology', 'rooms', 'commander', 'automations', 'drop']);
  const app = await read('App.tsx');
  assert.match(app, /const tabs = roomNavTabs\(compact, \{ mobileClient: isMobileClient\(\), ready, demo, canCheck, roomsUnavailable \}\);\s*const items = navLayout\(\[\.\.\.tabs, \.\.\.navSlots\], compact\)/);
  assert.match(app, /compact && id === 'commander' \? 'is-center-cmd'/);
});

test('T4: room navigation respects mobile hints, compact layout, primary desktop and denied remote reads', async () => {
  const { navLayout, roomNavTabs, isMobileClient } = await import(shellUrl);
  for (const userAgent of ['Mobile', 'android', 'iPhone', 'IPAD']) {
    assert.equal(isMobileClient({ userAgent, userAgentData: { mobile: false } }), true);
  }
  assert.equal(isMobileClient({ userAgentData: { mobile: true } }), true);
  assert.equal(isMobileClient({ userAgent: 'desktop' }), false);
  const primary = { ready: true, canCheck: true, demo: false, mobileClient: false, roomsUnavailable: false };
  const remote = { ...primary, canCheck: false };
  const demo = { ...remote, demo: true };
  for (const opts of [primary, demo]) {
    assert.deepEqual(navLayout(roomNavTabs(false, opts), false), ['topology', 'commander', 'rooms', 'automations', 'drop', null]);
  }
  for (const opts of [primary, remote, demo]) {
    assert.deepEqual(navLayout(roomNavTabs(true, opts), true), ['topology', 'commander', 'drop']);
    assert.deepEqual(roomNavTabs(false, { ...opts, mobileClient: true }), []);
  }
  assert.deepEqual(roomNavTabs(false, remote), ['rooms']);
  assert.deepEqual(roomNavTabs(false, { ...remote, roomsUnavailable: true }), []);
  assert.deepEqual(roomNavTabs(false, { ...remote, ready: false }), []);
});

test('shell and room dictionaries match exactly; views, modal, styles and room scope are lazy', async () => {
  for (const file of ['App.tsx', 'main.tsx']) {
    const tree = ts.createSourceFile(file, await read(file), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    for (const item of tree.statements.filter(ts.isImportDeclaration)) {
      assert.doesNotMatch(item.moduleSpecifier.text, /RoomView|AutomationsView|RoomCreateModal|room\.css|roomApi|i18n\/room/);
    }
  }
  const app = await read('App.tsx');
  assert.match(app, /function page\([\s\S]*?view: lazy\(load,/);
  for (const name of ['RoomView', 'AutomationsView']) {
    assert.ok(app.split('\n').some(line => line.includes(': page(')
      && line.includes("() => withScope('room', import('./views/" + name + "')))")));
  }
  assert.match(await read('views/RoomView.tsx'), /lazy\(\(\) => import\('\.\/RoomCreateModal'\)/);
  const fresh = await import(i18nUrl + '#room-scope');
  await fresh.setLocale('zh-CN');
  assert.equal(fresh.lookup('roomBlind'), undefined);
  await fresh.withScope('room', Promise.resolve());
  for (const scope of ['room', 'shell']) {
    const dictionary = async lang => (await import(await moduleUrl('i18n/' + scope + '/' + lang + '.ts'))).default;
    const [en, zh] = await Promise.all(['en', 'zh-CN'].map(dictionary));
    const keys = dict => Object.fromEntries(Object.entries(dict).map(([k, v]) => [k, (v.match(/\{\w+\}/g) ?? []).sort()]));
    assert.deepEqual(keys(en), keys(zh));
    if (scope === 'room') {
      assert.equal(fresh.t('roomBlind'), zh.roomBlind);
      await fresh.setLocale('en');
      assert.equal(fresh.t('autoTunnelRisk'), en.autoTunnelRisk);
    }
  }
});

function mockApi(ctx, response = () => Response.json({ ok: true })) {
  globalThis.location = { origin: 'https://unit.test', hash: '#rooms' };
  ctx.after(() => { delete globalThis.location; });
  const calls = [];
  ctx.mock.method(globalThis, 'fetch', async (url, init) => {
    const method = init.method ?? 'GET';
    assert.equal(init.credentials, 'same-origin');
    assert.equal(init.redirect, 'error');
    assert.ok(['GET', 'POST', 'DELETE'].includes(method));
    if (method === 'POST') assert.equal(init.headers.get('Content-Type'), 'application/json');
    else assert.equal(Object.hasOwn(init, 'body'), false);
    calls.push([method, url, init.body && JSON.parse(init.body)]);
    return response(url, init);
  });
  return calls;
}

test('room, task and seat routes encode each segment and preserve epochs, POST actions and bodyless DELETE', async ctx => {
  const calls = mockApi(ctx);
  const id = 'r/1 #', sid = 's?2%';
  const path = '/api/rooms/r%2F1%20%23';
  const seat = { node_id: 'n', adapter_id: 'codex', workspace_id: 'ws', permission_tier: 'plan', nickname: 'dev' };
  const input = { title: 'Team', mode: 'divide', max_turns: 60, seats: [seat] };
  const task = { title: 'Read', kind: 'review', needs: ['first'] };
  await api.listRooms();
  await api.listRooms('archived');
  await api.listRooms('all');
  await api.createRoom(input);
  await api.readRoom(id);
  await api.addSeat(id, seat);
  const edits = [{ permission_tier: 'ask', expected_seat_epoch: 5 },
    ...['dormant', 'wake', 'rebind', 'afresh', 'stop'].map(action => ({ action, expected_seat_epoch: 6 }))];
  for (const edit of edits) await api.updateSeat(id, sid, edit);
  await api.removeSeat(id, sid);
  await api.listTasks(id);
  await api.createTask(id, task);
  await api.sendMessage(id, '@dev review', 8);
  await api.pauseRoom(id, 8);
  await api.resumeRoom(id, 9, false);
  await api.archiveRoom(id);
  await api.deleteRoom(id);
  assert.throws(() => api.readRoom('..'));
  assert.deepEqual(calls, [
    ...['active', 'archived', 'all'].map(status => ['GET', '/api/rooms?status=' + status + '&limit=50', undefined]),
    ['POST', '/api/rooms', input], ['GET', path, undefined], ['POST', path + '/seats', seat],
    ...edits.map(edit => ['POST', path + '/seats/s%3F2%25', edit]),
    ['DELETE', path + '/seats/s%3F2%25', undefined], ['GET', path + '/tasks', undefined],
    ['POST', path + '/tasks', task], ['POST', path + '/message', { body: '@dev review', expected_room_epoch: 8 }],
    ['POST', path + '/pause', { expected_room_epoch: 8 }], ['POST', path + '/resume', { expected_room_epoch: 9, reset_turns: false }],
    ['POST', path + '/archive', {}], ['DELETE', path, undefined],
  ]);
});

for (const creating of [false, true]) {
  test((creating ? 'RoomCreateModal' : 'AddSeatForm') + ' rechecks local ownership and confirms all full-access grants before POST', async ctx => {
    const { state } = await import(stateUrl);
    const original = state.mesh;
    const local = { local_setup: true, self: { id: 'local' } };
    state.mesh = local;
    const prompts = [];
    let approved = false;
    globalThis.window = { confirm(message) { prompts.push(message); return approved; } };
    ctx.after(() => { state.mesh = original; delete globalThis.window; });
    const calls = mockApi(ctx);
    reset();
    const form = () => render(() => creating
      ? modal.default({ disabled: false, submit: api.createRoom })
      : modal.AddSeatForm({ disabled: false, submit: seat => api.addSeat('r', seat) }));
    const grant = { node_id: 'local', adapter_id: 'codex', workspace_id: 'w', permission_tier: 'full_access', nickname: 'dev' };
    const seats = [grant];
    if (creating) {
      const title = props(form(), 'input')[0];
      (title.oninput ?? title.onInput)({ currentTarget: { value: 'Team' } });
      seats.push({ ...grant, node_id: 'peer', nickname: 'reader', permission_tier: 'read_only' },
        { node_id: 'local', adapter_id: 'review', workspace_id: 'w', permission_tier: 'full_access' });
    }
    for (const seat of seats) {
      if (creating) props(form(), 'button').find(p => p.children === i18n.t('roomAddSeat')).onClick();
      props(form(), modal.SeatFields).at(-1).change(seat);
    }
    const event = { preventDefault() {} };
    const submit = props(form(), 'form')[0].onSubmit;
    // Change the mesh after rendering, without handing the form a fresh closure.
    state.mesh = { ...local, local_setup: false };
    submit(event);
    state.mesh = { ...local, self: { id: 'peer' } };
    submit(event);
    state.mesh = local;
    if (creating) {
      props(form(), modal.SeatFields).at(-1).change({ ...seats.at(-1), node_id: 'peer' });
      props(form(), 'form')[0].onSubmit(event);
      props(form(), modal.SeatFields).at(-1).change(seats.at(-1));
    }
    assert.deepEqual(prompts, []);
    assert.deepEqual(calls, []);
    submit(event);
    assert.deepEqual(calls, [], 'cancel must not submit');
    assert.equal(prompts.length, 1);
    assert.match(prompts[0], /@dev/);
    if (creating) assert.match(prompts[0], /review\/local/);
    assert.doesNotMatch(prompts[0], /reader/);
    approved = true;
    submit(event);
    assert.equal(prompts.length, 2);
    assert.deepEqual(calls, [creating
      ? ['POST', '/api/rooms', { title: 'Team', mode: 'divide', max_turns: 60, seats }]
      : ['POST', '/api/rooms/r/seats', grant]]);
  });
}

test('messages page from the minimum ID, deduplicate in ascending order and keep history on head refresh', async ctx => {
  const messages = (...ids) => ids.map(id => ({ id, body: String(id) }));
  const calls = mockApi(ctx, url => Response.json(url.includes('before_id=')
    ? { messages: messages(40, 10), has_more: false } : { messages: messages(70, 50, 60, 60), has_more: true }));
  let feed = rooms.mergePage({ messages: [], more: false }, await api.listMessages('room'));
  assert.equal(feed.more, true);
  feed = rooms.mergePage(feed, await api.listMessages('room', feed.messages[0].id), true);
  assert.deepEqual(calls.map(row => row[1]), ['/api/rooms/room/messages?limit=50', '/api/rooms/room/messages?before_id=50&limit=50']);
  assert.throws(() => api.listMessages('room', -1));
  feed = rooms.mergePage(feed, { messages: [...messages(80, 70), { id: 60, body: 'new' }], has_more: true });
  assert.deepEqual(feed.messages.map(m => m.body), ['10', '40', '50', 'new', '70', '80']);
  assert.equal(feed.more, false);
  const newest = messages(...Array.from({ length: 50 }, (_, i) => 200 - i));
  assert.deepEqual(rooms.mergePage(feed, { messages: newest }), { messages: newest.toReversed(), more: true });
});

const rule = {
  id: 'a/b', name: 'Example', enabled: true, trigger_kind: 'webhook', webhook_mode: 'custom_v2',
  allow_tunnel: true, target_kind: 'room', target: { room_id: 'r1' }, prompt_template: 'Check',
  secret: { configured: true },
};

test('automation routes only accept write-only secrets, explicit null clears and blank means preserve', async ctx => {
  const key = 'fixture-only-value';
  const calls = mockApi(ctx, (url, init) => {
    assert.ok(!url.includes(key));
    assert.ok(!JSON.stringify([...init.headers]).includes(key));
    if (url.endsWith('/runs?limit=50')) return Response.json({ runs: [] });
    if (init.method === 'DELETE') return Response.json({ ok: true });
    if (init.method === 'POST') return Response.json({ automation: { ...rule, secret: { configured: true, value: key } } });
    return Response.json({ automations: [{ ...rule, target: undefined, target_json: JSON.stringify(rule.target) }] });
  });
  assert.deepEqual(await api.listAutomations(), { automations: [rule] });
  const created = await api.createAutomation({ name: rule.name, secret: key });
  assert.deepEqual(created, { automation: rule });
  for (const secret of ['', '   ', undefined, rule.secret, null, key]) {
    assert.deepEqual(await api.updateAutomation(rule.id, { name: 'Edit', secret }), { automation: rule });
  }
  await api.updateAutomation(rule.id, { enabled: false });
  await api.listRuns(rule.id);
  await api.deleteAutomation(rule.id);
  assert.equal(api.webhookPath(rule.id), '/api/webhooks/a%2Fb');
  const path = '/api/automations/a%2Fb';
  assert.deepEqual(calls, [
    ['GET', '/api/automations', undefined], ['POST', '/api/automations', { name: rule.name, secret: key }],
    ...Array.from({ length: 4 }, () => ['POST', path, { name: 'Edit' }]),
    ['POST', path, { name: 'Edit', secret: null }], ['POST', path, { name: 'Edit', secret: key }],
    ['POST', path, { enabled: false }], ['GET', path + '/runs?limit=50', undefined], ['DELETE', path, undefined],
  ]);
  for (const invalid of ['null', '[]', 'false', 'not json']) assert.equal(api.parseTarget(invalid), undefined);
});

test('automation create and update also accept bare rules from B5-06', async ctx => {
  mockApi(ctx, () => Response.json(rule));
  assert.deepEqual(await api.createAutomation({ name: rule.name }), { automation: rule });
  assert.deepEqual(await api.updateAutomation(rule.id, { enabled: true }), { automation: rule });
});

test('automation POST and DELETE errors retain only HTTP status, never a reflected secret or raw body', async ctx => {
  const { ApiError } = await import(apiUrl);
  const secret = 'fixture-only-value';
  mockApi(ctx, () => Response.json({ error: secret, message: secret, secret }, { status: 400 }));
  const sanitized = err => {
    assert.ok(err instanceof ApiError);
    assert.equal(err.status, 400);
    assert.equal(err.message, i18n.t('httpError', { status: 400 }));
    assert.deepEqual([err.detail, err.code, err.data], [undefined, undefined, undefined]);
    assert.ok(!String(err).includes(secret) && !JSON.stringify(err).includes(secret));
    return true;
  };
  await assert.rejects(api.createAutomation({ name: rule.name, secret }), sanitized);
  await assert.rejects(api.updateAutomation('example', { secret }), sanitized);
  await assert.rejects(api.deleteAutomation('example'), sanitized);
});

test('automation DELETE hides non-HTTP error details', async ctx => {
  mockApi(ctx, () => { throw new Error('fixture-only-value'); });
  await assert.rejects(api.deleteAutomation(rule.id), { message: i18n.t('requestFailed') });
});

test('editor does not prefill secrets, clearing is explicit, and webhook headers and tunnel warning follow mode', () => {
  reset();
  const saved = [];
  const edit = () => render(() => autos.RuleEditor({ rule, save: item => saved.push(item) }));
  const field = tree => props(tree, 'input').find(p => p.type === 'password');
  const clearBox = tree => props(tree, 'input').find(p => p.type === 'checkbox' && p.role !== 'switch');
  const btn = (tree, key) => props(tree, 'button').find(p => p.children === i18n.t(key));
  const submit = () => props(edit(), 'form')[0].onSubmit({ preventDefault() {} });
  const tree = edit();
  assert.equal(field(tree).value, undefined);
  assert.equal(field(tree).defaultValue, undefined);
  assert.ok(props(tree, 'p').some(p => p.role === 'alert' && p.children === i18n.t('autoTunnelRisk')));
  submit();
  assert.equal(saved[0].secret, undefined);
  assert.deepEqual(saved[0].target, rule.target);
  clearBox(tree).onChange({ currentTarget: { checked: true } });
  assert.equal(field(edit()).disabled, true);
  submit();
  assert.equal(saved[1].secret, null);
  for (const mode of ['github', 'custom_v2']) {
    const info = autos.Receiver({ id: rule.id, mode });
    const [path] = props(info, 'input');
    assert.equal(path.readOnly, true);
    assert.equal(path.value, '/api/webhooks/a%2Fb');
    const text = props(info, 'small')[0].children;
    for (const header of mode === 'github' ? ['X-Hub-Signature-256'] :
      ['X-HyperADE-Signature-V2', 'X-HyperADE-Timestamp', 'X-HyperADE-Nonce']) assert.ok(text.includes(header));
  }
  btn(edit(), 'autoAdvLoop').onClick();
  assert.equal(field(edit()), undefined, 'non-webhook hides secret field');
  assert.equal(props(edit(), 'input').find(p => p.type === 'number').min, 60);
  submit();
  assert.equal(saved[2].allow_tunnel, false);
  assert.equal(saved[2].webhook_mode, null);
  assert.equal(saved[2].schedule.mode, 'interval_only');
  btn(edit(), 'autoTarget_thread').onClick();
  submit();
  assert.equal(saved.length, 3, 'never reuse a room target as a thread');
});

test('all room schema states, permissions and message kinds have localized labels', async () => {
  const { $defs } = JSON.parse(await readFile(new URL('../../protocol/schemas/room.schema.json', import.meta.url)));
  assert.deepEqual(api.tiers, $defs.roomSeat.properties.permission_tier.enum);
  for (const [record, field, prefix] of [
    ['room', 'mode', 'roomMode'], ['room', 'status', 'roomStatus'], ['roomSeat', 'status', 'roomSeat'],
    ['roomSeat', 'permission_tier', 'roomTier'], ['roomTask', 'status', 'roomTask'],
    ['roomTask', 'kind', 'roomKind'], ['roomMessage', 'kind', 'roomMessage'],
  ]) {
    for (const value of $defs[record].properties[field].enum) {
      const key = prefix + '_' + value;
      assert.ok(i18n.lookup(key), key);
    }
  }
});

const seats = ['idle', 'busy', 'waiting', 'dormant', 'removed'].map((status, i) =>
  ({ id: 's' + i, room_id: 'a', nickname: ['dev', 'dev-2', 'qa', 'sleep', 'old'][i], status }));

test('read-only and plan seats show prompt-only warnings in both the form and the live room', () => {
  const warning = i18n.t('roomPromptOnlyWarning');
  assert.match(warning, /still modify files/i);
  for (const tier of api.tiers) {
    const seat = { ...seats[0], permission_tier: tier };
    const soft = tier === 'read_only' || tier === 'plan';
    reset();
    const form = render(() => modal.SeatFields({ seat }));
    const card = render(() => rooms.SeatCard({ seat, snapshots: [] }));
    for (const tree of [form, card]) {
      const label = props(tree, 'option').find(p => p.value === tier).children;
      assert.equal(label.includes('prompt_only'), soft);
      assert.doesNotMatch(label, /enforced/i);
      assert.equal(nodes(tree).some(n => n.props.children === warning), soft);
    }
    assert.equal(props(card, 'span').some(p => String(p.children).includes('prompt_only')), soft);
  }
});

test('seat diff uses only the resolved checkout, never the source or a thread override', async ctx => {
  const { state } = await import(stateUrl);
  const original = state.nodes;
  state.nodes = [{ id: 'n', adapters: [{ id: 'codex' }] }];
  globalThis.location = { hash: '#rooms' };
  ctx.after(() => { state.nodes = original; delete state.selection; delete globalThis.location; });
  const diff = (worktree_workspace_id, thread_id) => {
    const seat = { ...seats[0], node_id: 'n', adapter_id: 'codex', permission_tier: 'plan', workspace_id: 'source',
      worktree_branch: 'hyperade/task', worktree_task_id: 'task', worktree_workspace_id, thread_id };
    return props(rooms.SeatCard({ seat, snapshots: [] }), 'button').find(p => p.children === i18n.t('roomDiff'));
  };
  for (const id of [undefined, null, '', '  ', 42, 'source']) {
    const button = diff(id, null);
    assert.equal(button.disabled, true);
    button.onClick();
    assert.equal(state.selection, undefined);
  }
  assert.equal(diff(null, 'thread').disabled, true);
  assert.equal(location.hash, '#rooms');
  for (const thread of [null, 'thread']) {
    delete state.selection;
    const button = diff('checkout', thread);
    assert.equal(button.disabled, false);
    button.onClick();
    assert.deepEqual(state.selection, { node: 'n', adapter: 'codex', workspace: 'checkout', thread: '', intent: 'diff' });
    assert.equal(location.hash, '#commander');
  }
});

test('blind isolation, turn clamp, active mention matching and snapshot ownership follow the room schema', () => {
  assert.deepEqual(['idle', 'running', 'blind_collect', 'synthesizing'].map(rooms.isBlindPhase), [false, false, true, false]);
  assert.deepEqual(['', 'bad', '0', '500', '85.5'].map(modal.clampTurns), [60, 60, 1, 200, 85]);
  assert.deepEqual(rooms.mentionOptions(seats, '@'), seats.slice(0, 3));
  assert.deepEqual(rooms.mentionOptions(seats, 'Ask @DE'), seats.slice(0, 2));
  assert.deepEqual(rooms.mentionOptions(seats, 'me@dev'), []);
  assert.deepEqual(rooms.mentionOptions(seats, '@qa '), []);
  const snapshot = { room_id: 'a', seat_id: 's0', stream_key: 'turn', text_buf: '<b>text</b>', meta: { truncated: true } };
  assert.deepEqual(rooms.seatSnapshots(seats[0], [{ ...snapshot, room_id: 'b' }, { ...snapshot, seat_id: 's1' }, snapshot]), [snapshot]);
  reset();
  const card = render(() => rooms.SeatCard({ seat: { ...seats[0], permission_tier: 'ask' }, snapshots: [snapshot] }));
  assert.equal(props(card, 'pre')[0].children, snapshot.text_buf);
  assert.ok(props(card, 'small').some(p => String(p.children).includes(i18n.t('roomTruncated'))));
});

test('message composer inserts the selected seat at the caret and sends only to the current room epoch', async ctx => {
  const calls = mockApi(ctx);
  reset();
  const editor = () => render(() => rooms.MessageFeed({
    feed: { messages: [] }, detail: { seats, room: { id: 'r', status: 'active', epoch: 7 } },
    disabled: false, write: async operation => { await operation(); return true; },
  }));
  const field = nodes(editor()).find(n => n.type === 'textarea');
  field.ref.current = { value: 'Ask @de about tests', selectionStart: 7, focus() {}, setSelectionRange() {} };
  (field.props.oninput ?? field.props.onInput)({ currentTarget: field.ref.current });
  const choices = props(editor(), 'button').filter(p => Array.isArray(p.children));
  assert.deepEqual(choices.map(p => p.children.join('')), ['@dev', '@dev-2']);
  choices[1].onClick();
  assert.equal(props(editor(), 'textarea')[0].value, 'Ask @dev-2 about tests');
  await props(editor(), 'form')[0].onSubmit({ preventDefault() {} });
  assert.deepEqual(calls, [['POST', '/api/rooms/r/message', { body: 'Ask @dev-2 about tests', expected_room_epoch: 7 }]]);
  assert.equal(props(editor(), 'textarea')[0].value, '');

  for (const [before, after, expected] of [
    ['Check @', '--dry-run', 'Check @dev --dry-run'],
    ['Ask @', 'README.md', 'Ask @dev README.md'],
    ['Ask @de', '  README.md', 'Ask @dev  README.md'],
  ]) {
    field.ref.current.value = before + after;
    field.ref.current.selectionStart = before.length;
    (field.props.oninput ?? field.props.onInput)({ currentTarget: field.ref.current });
    props(editor(), 'button').find(p => Array.isArray(p.children) && p.children.join('') === '@dev').onClick();
    assert.equal(props(editor(), 'textarea')[0].value, expected);
  }
});

test('SSE coalesces matching room frames, ignores other IDs and cancels pending refresh on unmount', async ctx => {
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  let stream;
  const calls = mockApi(ctx, () => new Response(new ReadableStream({ start(c) { stream = c; } }),
    { headers: { 'Content-Type': 'text/event-stream' } }));
  let refreshed = 0;
  const stop = rooms.watchRoom('a', () => refreshed++);
  ctx.after(() => { stop(); stream.close(); });
  assert.equal(calls[0][1], '/api/events?since=10');
  const send = (seq, type, room_id) => stream.enqueue(new TextEncoder().encode('data: ' +
    JSON.stringify({ seq, type, payload: { room_id }, node_id: 'hub', adapter_id: 'system' }) + '\n\n'));
  send(11, 'room.updated', 'b');
  send(12, 'turn.stopped', 'a');
  await setImmediate();
  ctx.mock.timers.tick(500);
  assert.equal(refreshed, 0);
  send(13, 'room.updated', 'a');
  send(14, 'room.paused', 'a');
  await setImmediate();
  ctx.mock.timers.tick(500);
  assert.equal(refreshed, 1);
  send(15, 'room.paused', 'a');
  await setImmediate();
  ctx.mock.timers.tick(500);
  assert.equal(refreshed, 2);
  send(16, 'room.updated', 'a');
  await setImmediate();
  stop();
  ctx.mock.timers.tick(500);
  assert.equal(refreshed, 2);
});

test('slow refreshes coalesce, read detail plus head once more, and cannot publish into the next room', async ctx => {
  const waits = [], requests = [], seen = [];
  let stream;
  mockApi(ctx, (url, init) => {
    if (url.startsWith('/api/events')) return new Response(new ReadableStream({ start(c) { stream = c; } }),
      { headers: { 'Content-Type': 'text/event-stream' } });
    requests.push([url, init.signal]);
    if (url.endsWith('/messages?limit=50')) return Response.json({ messages: [{ id: requests.length }] });
    return new Promise(resolve => waits.push(() => resolve(Response.json({ room: { id: 'a' } }))));
  });
  const observer = rooms.observeRoom('a', (detail, page) => seen.push([detail.room.id, page.messages[0].id]), assert.fail);
  ctx.after(() => { observer.stop(); stream.close(); });
  const first = observer.refresh();
  await observer.refresh();
  await observer.refresh();
  assert.equal(requests.length, 2);
  waits.shift()();
  await setImmediate();
  assert.deepEqual(seen, [['a', 2]]);
  assert.deepEqual(requests.map(([url]) => url), [
    '/api/rooms/a', '/api/rooms/a/messages?limit=50', '/api/rooms/a', '/api/rooms/a/messages?limit=50',
  ]);
  observer.stop();
  assert.ok(requests.every(([, signal]) => signal.aborted));
  waits.shift()();
  await first;
  assert.deepEqual(seen, [['a', 2]]);
});

test('both demo pages show a read-only notice and disable creation; destructive actions need confirmation', async ctx => {
  const { state } = await import(stateUrl);
  state.demo = true;
  ctx.after(() => { state.demo = false; delete globalThis.window; });
  for (const [page, key] of [[rooms.default, 'roomCreate'], [autos.default, 'autoCreate']]) {
    reset();
    const tree = render(page);
    assert.ok(nodes(tree).some(n => n.props.children === i18n.t('roomDemo')));
    assert.equal(props(tree, 'button').find(p => p.children === i18n.t(key)).disabled, true);
  }
  let confirmed = false;
  globalThis.window = { confirm() { return confirmed; } };
  const calls = mockApi(ctx);
  reset();
  const header = render(() => rooms.RoomHeader({
    room: { id: 'r', status: 'archived', title: 'Title', mode: 'divide' }, write: fn => fn(), leave() {},
  }));
  const remove = props(header, 'button').find(p => p.children === i18n.t('roomDelete'));
  remove.onClick();
  assert.equal(calls.length, 0);
  confirmed = true;
  remove.onClick();
  assert.deepEqual(calls, [['DELETE', '/api/rooms/r', undefined]]);
  assert.match(await read('views/AutomationsView.tsx'), /window\.confirm\(t\('autoDeleteConfirm'[\s\S]*?deleteAutomation\(rule\.id\)/);
});
