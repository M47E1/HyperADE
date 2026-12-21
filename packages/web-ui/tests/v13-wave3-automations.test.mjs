import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

await i18n.withScope('room', Promise.resolve());
await i18n.setLocale('zh-CN');
const { t } = i18n;

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const hooks = import.meta.resolve('preact/hooks');
const jsx = import.meta.resolve('preact/jsx-runtime');
const ui = data('export const Notice = "notice", Modal = "modal";');
const roomApiUrl = await moduleUrl('roomApi.ts', { './api': apiUrl });
const roomApi = await import(roomApiUrl);

const stateUrl = data(`
  export const state = {
    mesh: { local_setup: true, can_check_update: true, self: { id: 'local' } },
    nodes: [{ id: 'local', name: 'Local', online: true, transport: 'loopback', adapters: [
      { id: 'codex', display_name: 'Codex', online: true },
      { id: 'agy-acp', display_name: 'Antigravity', online: true },
      { id: 'claude-code', display_name: 'Claude Code', online: true },
    ] }],
    demo: false, switching: false, epoch: 1, recovery: 0, hubOffline: false,
  };
  export const getState = () => state;
  export const useStore = f => f(state);
  export const beginWrite = () => () => {};
  export const markRoomsUnavailable = () => {};
  export const selectCommander = () => {};
`);
const { state } = await import(stateUrl);

const autos = await import(await moduleUrl('views/AutomationsView.tsx', {
  'preact/hooks': hooks, 'preact/jsx-runtime': jsx,
  '../api': apiUrl, '../roomApi': roomApiUrl, '../routeApi': routeApiUrl, '../state': stateUrl, '../types': typesUrl, '../ui': ui,
}, src => src.replace("import './room.css';", '') + '\nexport { RuleEditor, History };'));

const rooms = await import(await moduleUrl('views/RoomView.tsx', {
  'preact/compat': import.meta.resolve('preact/compat'), 'preact/hooks': hooks, 'preact/jsx-runtime': jsx,
  '../draftStore': await moduleUrl('draftStore.ts'),
  '../api': apiUrl, '../roomApi': roomApiUrl, '../state': stateUrl, '../types': typesUrl, '../uiCore': ui,
  '../App': data('export const isMobileClient = () => false, pushTarget = () => false;'),
}, src => src.replace("import './room.css';", '') + '\nexport { RoomHeader, SeatCard, MessageFeed };'));

const all = v => Array.isArray(v) ? v.flatMap(all) : v?.props ? [v, ...all(v.props.children)] : [];
const props = (tree, type) => all(tree).filter(n => n.type === type).map(n => n.props);
const text = v => Array.isArray(v) ? v.map(text).join('') : v?.props ? text(v.props.children) : typeof v === 'string' ? v : '';
const button = (tree, label) => props(tree, 'button').find(p => text(p.children).trim() === label);
const fireInput = (el, value) => (el.onInput ?? el.oninput)({ currentTarget: { value } });
const flush = () => act(async () => { await setImmediate(); });

const roots = new Set();
function mount(fn) {
  const root = {};
  roots.add(root);
  let tree;
  function Probe() { tree = fn(); return null; }
  return () => { act(() => render(h(Probe), root)); return tree; };
}

function setupEnv(ctx, respond) {
  const storage = new Map();
  const calls = [];
  const globals = {
    location: { origin: 'https://unit.test', hash: '#automations' },
    localStorage: {
      getItem: k => storage.has(k) ? storage.get(k) : null,
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: k => storage.delete(k),
    },
    window: Object.assign(new EventTarget(), { confirm: () => true }),
    document: new EventTarget(),
  };
  const prev = Object.getOwnPropertyDescriptors(globalThis);
  for (const [k, v] of Object.entries(globals)) Object.defineProperty(globalThis, k, { configurable: true, value: v });
  ctx.mock.method(globalThis, 'fetch', async (url, init = {}) => {
    const method = init.method ?? 'GET';
    const body = init.body ? JSON.parse(init.body) : undefined;
    calls.push([method, url, body]);
    const res = await respond(url, method, body);
    return res instanceof Response ? res : Response.json(res ?? { ok: true });
  });
  ctx.after(() => {
    for (const root of roots) act(() => render(null, root));
    roots.clear();
    for (const k of Object.keys(globals)) {
      if (prev[k]) Object.defineProperty(globalThis, k, prev[k]);
      else delete globalThis[k];
    }
    state.mesh = { local_setup: true, can_check_update: true, self: { id: 'local' } };
    state.nodes = [{ id: 'local', name: 'Local', online: true, transport: 'loopback', adapters: [
      { id: 'codex', display_name: 'Codex', online: true },
      { id: 'agy-acp', display_name: 'Antigravity', online: true },
      { id: 'claude-code', display_name: 'Claude Code', online: true },
    ] }];
  });
  return { calls, storage };
}

test('roomApi.runAutomation posts empty JSON to /run and accepts 202 response', async ctx => {
  const { calls } = setupEnv(ctx, (url, method) => {
    if (method === 'POST' && url === '/api/automations/rule%2F1/run') {
      return Response.json({ run_id: 'run_42', status: 'running' }, { status: 202 });
    }
    return { ok: true };
  });
  const res = await roomApi.runAutomation('rule/1');
  assert.deepEqual(res, { run_id: 'run_42', status: 'running' });
  assert.deepEqual(calls, [['POST', '/api/automations/rule%2F1/run', {}]]);
});

test('RuleEditor builds contracted schedule payloads for daily, every_days, weekdays, interval_only and webhook with zero raw JSON', async ctx => {
  const { storage } = setupEnv(ctx, url => {
    if (url.includes('/workspaces')) return { workspaces: [{ id: 'ws-hyper', name: 'hyperade' }] };
    if (url === '/api/notify/config') return { enabled: false, channels: [] };
    if (url.startsWith('/api/rooms')) return { rooms: [{ id: 'rm_1', title: 'QA Swarm', status: 'active' }] };
    return {};
  });
  storage.set('hyperade-default-agent', 'agy-acp');
  const saved = [];
  const view = mount(() => autos.RuleEditor({ disabled: false, error: '', close() {}, save: async v => { saved.push(v); return true; } }));
  view();
  await flush();

  // Zero JSON target textarea: only the prompt textarea exists.
  assert.equal(props(view(), 'textarea').length, 1);
  // Default enabled = true, default agent = agy-acp (from localStorage), default time = 09:00.
  assert.equal(props(view(), 'input').find(p => p.role === 'switch').checked, true);
  assert.equal(props(view(), 'select')[0].value, 'agy-acp');
  assert.equal(props(view(), 'input').find(p => p.type === 'time').value, '09:00');
  // Non-webhook hides secret input.
  assert.equal(props(view(), 'input').find(p => p.type === 'password'), undefined);
  // Mobile switch is locked when no notify channel or phone is present.
  const mobileSw = () => props(view(), 'input').find(p => p.id === 'auto-notify-mobile');
  assert.equal(mobileSw().disabled, true);
  assert.equal(mobileSw().checked, false);

  // Fill name, workspace, prompt and submit daily 09:00.
  act(() => {
    fireInput(props(view(), 'input')[0], 'Morning check');
    props(view(), 'select')[1].onChange({ currentTarget: { value: 'ws-hyper' } });
    fireInput(props(view(), 'textarea')[0], 'Run tests');
  });
  await act(async () => { await props(view(), 'form')[0].onSubmit({ preventDefault() {} }); });
  assert.equal(saved[0].trigger_kind, 'interval');
  assert.equal(saved[0].interval_s, 86400);
  assert.deepEqual(saved[0].schedule, { mode: 'daily', time: '09:00', notify_desktop: true, notify_mobile: false, fallback_on_429: true });
  assert.deepEqual(saved[0].target, { node_id: 'local', adapter_id: 'agy-acp', workspace_id: 'ws-hyper' });

  // Switch to every_days (every 5 days at 18:00).
  act(() => { button(view(), t('autoFreqEveryDays')).onClick(); });
  act(() => {
    button(view(), t('autoEveryDaysUnit', { days: 5 })).onClick();
    button(view(), t('autoTime_1800')).onClick();
  });
  await act(async () => { await props(view(), 'form')[0].onSubmit({ preventDefault() {} }); });
  assert.equal(saved[1].interval_s, 5 * 86400);
  assert.deepEqual(saved[1].schedule, { mode: 'every_days', time: '18:00', every_days: 5, notify_desktop: true, notify_mobile: false, fallback_on_429: true });

  // Switch to weekdays (Mon, Wed, Fri at 22:00).
  act(() => { button(view(), t('autoFreqWeekdays')).onClick(); });
  act(() => {
    button(view(), t('autoDay_2')).onClick(); // toggle Tue off
    button(view(), t('autoDay_4')).onClick(); // toggle Thu off
    button(view(), t('autoTime_2200')).onClick();
  });
  await act(async () => { await props(view(), 'form')[0].onSubmit({ preventDefault() {} }); });
  assert.equal(saved[2].interval_s, 86400);
  assert.deepEqual(saved[2].schedule, { mode: 'weekdays', time: '22:00', days: [1, 3, 5], notify_desktop: true, notify_mobile: false, fallback_on_429: true });

  // Switch to fixed loop (every 4 hours).
  act(() => { button(view(), t('autoFreqAdvanced')).onClick(); });
  act(() => { button(view(), t('autoLoop4h')).onClick(); });
  await act(async () => { await props(view(), 'form')[0].onSubmit({ preventDefault() {} }); });
  assert.equal(saved[3].trigger_kind, 'interval');
  assert.equal(saved[3].interval_s, 14400);
  assert.deepEqual(saved[3].schedule, { mode: 'interval_only', notify_desktop: true, notify_mobile: false, fallback_on_429: true });

  // Switch to webhook (github) -> password field now appears.
  act(() => { button(view(), t('autoAdvWebhook')).onClick(); });
  assert.ok(props(view(), 'input').find(p => p.type === 'password'));
  await act(async () => { await props(view(), 'form')[0].onSubmit({ preventDefault() {} }); });
  assert.equal(saved[4].trigger_kind, 'webhook');
  assert.equal(saved[4].interval_s, null);
  assert.equal(saved[4].webhook_mode, 'github');
  assert.deepEqual(saved[4].schedule, { mode: 'webhook', notify_desktop: true, notify_mobile: false, fallback_on_429: true });
});

test('RuleEditor unlocks mobile notify switch when notify channel or phone reachability is active', async ctx => {
  setupEnv(ctx, url => {
    if (url === '/api/notify/config') return { enabled: true, channels: [{ id: 'c1', label: 'Feishu', config: { type: 'feishu' } }] };
    if (url.includes('/workspaces')) return { workspaces: [{ id: 'ws1', name: 'app' }] };
    return {};
  });
  const saved = [];
  const view = mount(() => autos.RuleEditor({ disabled: false, error: '', close() {}, save: async v => { saved.push(v); return true; } }));
  view();
  await flush();
  const mobileSw = () => props(view(), 'input').find(p => p.id === 'auto-notify-mobile');
  assert.equal(mobileSw().disabled, false);
  act(() => {
    mobileSw().onChange({ currentTarget: { checked: true } });
    fireInput(props(view(), 'input')[0], 'Alert');
    props(view(), 'select')[1].onChange({ currentTarget: { value: 'ws1' } });
    fireInput(props(view(), 'textarea')[0], 'Ping');
  });
  await act(async () => { await props(view(), 'form')[0].onSubmit({ preventDefault() {} }); });
  assert.equal(saved[0].schedule.notify_mobile, true);
});

test('AutomationsView shows 3 template pills, human-readable cards, silent toggles, run-now, and clean history', async ctx => {
  const rules = [
    {
      id: 'a1', name: '早间巡检', enabled: true, trigger_kind: 'interval', interval_s: 86400,
      webhook_mode: null, allow_tunnel: false, target_kind: 'thread',
      target: { node_id: 'local', adapter_id: 'codex', workspace_id: 'C:/repo/hyperade', inject_memory: true },
      prompt_template: 'check', cooldown_s: 60, max_concurrent: 1, max_runs_per_hour: 12, timeout_s: 600,
      schedule: { mode: 'daily', time: '09:00', notify_desktop: true, notify_mobile: false },
      last_triggered_at: null, created_at: 1, updated_at: 1, secret: { configured: false },
    },
    {
      id: 'a2', name: 'GitHub 审查', enabled: false, trigger_kind: 'webhook', interval_s: null,
      webhook_mode: 'github', allow_tunnel: false, target_kind: 'room',
      target: { room_id: 'rm_1' },
      prompt_template: 'sec', cooldown_s: 60, max_concurrent: 1, max_runs_per_hour: 12, timeout_s: 600,
      schedule: { mode: 'webhook', notify_desktop: true, notify_mobile: true },
      last_triggered_at: null, created_at: 1, updated_at: 1, secret: { configured: false },
    },
  ];
  const { calls } = setupEnv(ctx, (url, method, body) => {
    if (url === '/api/automations' && method === 'GET') return { automations: rules };
    if (url.startsWith('/api/rooms')) return { rooms: [{ id: 'rm_1', title: '安全蜂群', status: 'active' }] };
    if (url === '/api/automations/a1' && method === 'POST') return { automation: { ...rules[0], ...body } };
    if (url === '/api/automations/a1/run' && method === 'POST') return Response.json({ run_id: 'run_secret_id', status: 'running' }, { status: 202 });
    if (url.includes('/runs?')) return { runs: [{ run_id: 'run_secret_id', auto_id: 'a1', status: 'ok', worktree_task_id: 'wt_ugly_99', started_at: 100, finished_at: 120, summary: 'All tests green' }] };
    return {};
  });

  const view = mount(autos.default);
  view();
  await flush();
  await flush();

  // Header & 3 quick-start template pills; no refresh button.
  assert.ok(text(view()).includes(t('autoConsoleTitle')));
  assert.equal(button(view(), t('roomRefresh')), undefined);
  assert.equal(props(view(), 'button').filter(p => p.class === 'auto-template-pill').length, 3);

  // Cards: non-webhook card hides '未配置密钥', webhook card shows it.
  const cards = props(view(), 'article');
  assert.equal(cards.length, 2);
  const c1 = text(cards[0].children);
  const c2 = text(cards[1].children);
  assert.ok(c1.includes('每天 09:00'));
  assert.ok(c1.includes('Codex · hyperade'));
  assert.ok(c1.includes(t('autoBadgeNotifyDesktop')));
  assert.ok(!c1.includes(t('autoUnset')), 'non-webhook must hide unset-secret badge');
  assert.ok(c2.includes(t('autoWebhookGithub')));
  assert.ok(c2.includes('安全蜂群'));
  assert.ok(c2.includes(t('autoBadgeNotifyBoth')));
  assert.ok(c2.includes(t('autoUnset')), 'webhook keeps unset-secret badge');

  // Toggle switch is silent (no repeated '已启用 · 成功' status spam).
  const sw = props(view(), 'input').find(p => p.role === 'switch');
  await act(async () => { sw.onChange({ currentTarget: { checked: false } }); });
  await flush();
  assert.equal(props(view(), 'small').find(p => p.role === 'status'), undefined);

  // Run now calls POST /api/automations/a1/run and displays confirmation.
  const runBtn = props(view(), 'button').find(p => p.class === 'auto-run-btn');
  await act(async () => { runBtn.onClick(); });
  await flush();
  assert.ok(calls.some(([m, u]) => m === 'POST' && u === '/api/automations/a1/run'));
  assert.ok(text(view()).includes(t('autoRunStarted', { name: '早间巡检' })));

  // Clicking a template pill opens RuleEditor prefilled with that template.
  act(() => { props(view(), 'button').find(p => p.class === 'auto-template-pill').onClick(); });
  const editorProps = props(view(), autos.RuleEditor)[0];
  assert.equal(editorProps.preset.mode, 'daily');
  assert.equal(editorProps.preset.time, '09:00');

  // History hides run_id and worktree_task_id, keeping status and summary.
  const hist = mount(() => autos.History({ id: 'a1', revision: 0 }));
  act(() => { props(hist(), 'details')[0].onToggle({ currentTarget: { open: true } }); });
  await flush();
  const histText = text(hist());
  assert.ok(histText.includes('All tests green'));
  assert.ok(!histText.includes('run_secret_id'));
  assert.ok(!histText.includes('wt_ugly_99'));
});

test('RoomView declutters room ID, empty branch N/A, sidebar refresh button and message #id/length', async ctx => {
  setupEnv(ctx, () => ({}));
  const header = mount(() => rooms.RoomHeader({
    room: { id: 'rm_ugly_123', title: 'Design Swarm', mode: 'divide', status: 'active', phase: 'idle', epoch: 1, unassisted_turns: 0, max_turns: 60 },
    disabled: false, write: async () => true, leave() {}, onRoom() {},
  }));
  assert.ok(text(header()).includes('Design Swarm'));
  assert.ok(!text(header()).includes('rm_ugly_123'));

  const seatNoBranch = mount(() => rooms.SeatCard({
    seat: { id: 's1', room_id: 'r1', node_id: 'local', adapter_id: 'codex', workspace_id: 'ws', nickname: 'dev', status: 'idle', permission_tier: 'ask', worktree_branch: null, worktree_task_id: null, thread_id: null, epoch: 1, last_activity_at: null },
    snapshots: [], disabled: false, write: async () => true,
  }));
  assert.equal(props(seatNoBranch(), 'code').length, 0);

  const seatWithBranch = mount(() => rooms.SeatCard({
    seat: { id: 's2', room_id: 'r1', node_id: 'local', adapter_id: 'codex', workspace_id: 'ws', nickname: 'dev', status: 'idle', permission_tier: 'ask', worktree_branch: 'hyperade/t1', worktree_task_id: null, thread_id: null, epoch: 1, last_activity_at: null },
    snapshots: [], disabled: false, write: async () => true,
  }));
  assert.deepEqual(props(seatWithBranch(), 'code').map(p => p.children), ['hyperade/t1']);

  const feed = mount(() => rooms.MessageFeed({
    detail: { room: { id: 'r1', status: 'active', epoch: 1 }, seats: [], tasks: [], active_snapshots: [] },
    feed: { messages: [{ id: 99, kind: 'user', body: 'Hello swarm', char_len: 11, from_seat_id: null, to_seat_id: null, reply_to_msg_id: null }], more: false },
    older() {}, paging: false, offline: false, hidden: false, disabled: false, write: async () => true,
  }));
  const feedText = text(feed());
  assert.ok(feedText.includes('Hello swarm'));
  assert.ok(!feedText.includes('#99'));
  assert.ok(!feedText.includes('11 字符'));

  // Compliance check: zero left accent borders and zero CJK in source/CSS.
  for (const file of ['views/AutomationsView.tsx', 'views/RoomView.tsx', 'views/room.css', 'roomApi.ts']) {
    const src = await read(file);
    assert.doesNotMatch(src, /border-?(?:left|inline-?start)|box-?shadow[^;{}]*inset/i, file);
    assert.doesNotMatch(src, /[\u2e80-\u9fff\uff00-\uffef]/, file);
  }
});
