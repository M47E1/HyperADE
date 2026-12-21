import assert from 'node:assert/strict';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

await i18n.withScope('room', Promise.resolve());
await i18n.setLocale('zh-CN');
const { t } = i18n;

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
      { id: 'dsh', display_name: 'DSH', online: false },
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

const all = v => Array.isArray(v) ? v.flatMap(all) : v?.props ? [v, ...all(v.props.children)] : [];
const props = (tree, type) => all(tree).filter(n => n.type === type).map(n => n.props);
const text = v => Array.isArray(v) ? v.map(text).join('') : v?.props ? text(v.props.children) : typeof v === 'string' ? v : '';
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
  });
  return { calls, storage };
}

test('RuleEditor defaults fallback_on_429 to true on new thread rules, excludes primary from backup dropdown, and submits payload', async ctx => {
  setupEnv(ctx, url => {
    if (url.includes('/workspaces')) return { workspaces: [{ id: 'ws-1', name: 'hyperade' }] };
    if (url === '/api/notify/config') return { enabled: false, channels: [] };
    return {};
  });
  const saved = [];
  const view = mount(() => autos.RuleEditor({
    disabled: false, error: '', close() {},
    save: async v => { saved.push(v); return true; },
  }));
  view();
  await flush();

  const fbSwitch = () => props(view(), 'input').find(p => p.id === 'auto-fallback-429');
  const fbSelect = () => props(view(), 'select').find(p => p.id === 'auto-fallback-adapter');

  // New rule defaults to fallback_on_429 = true and auto-pick backup ("").
  assert.equal(fbSwitch().checked, true);
  assert.equal(fbSelect().value, '');

  // Backup select excludes the primary adapter (codex) and lists others.
  const optionValues = all(fbSelect().children).filter(n => n.type === 'option').map(n => n.props.value);
  assert.deepEqual(optionValues, ['', 'agy-acp', 'claude-code', 'dsh']);
  assert.ok(!optionValues.includes('codex'));

  // Select explicit backup adapter claude-code and submit.
  act(() => {
    fireInput(props(view(), 'input')[0], 'Daily Audit');
    props(view(), 'select')[1].onChange({ currentTarget: { value: 'ws-1' } });
    fbSelect().onChange({ currentTarget: { value: 'claude-code' } });
    fireInput(props(view(), 'textarea')[0], 'Run checks');
  });
  await act(async () => { await props(view(), 'form')[0].onSubmit({ preventDefault() {} }); });
  assert.equal(saved[0].schedule.fallback_on_429, true);
  assert.equal(saved[0].schedule.fallback_adapter_id, 'claude-code');

  // Switching primary adapter to claude-code automatically clears conflicting backup selection.
  act(() => {
    props(view(), 'select')[0].onChange({ currentTarget: { value: 'claude-code' } });
  });
  await flush();
  assert.equal(fbSelect().value, '');

  // Turning off fallback switch hides backup select and submits fallback_on_429: false.
  act(() => {
    fbSwitch().onChange({ currentTarget: { checked: false } });
    props(view(), 'select')[1].onChange({ currentTarget: { value: 'ws-1' } });
  });
  assert.equal(fbSelect(), undefined);
  await act(async () => { await props(view(), 'form')[0].onSubmit({ preventDefault() {} }); });
  assert.equal(saved[1].schedule.fallback_on_429, false);
  assert.equal(saved[1].schedule.fallback_adapter_id, undefined);
});

test('RuleEditor respects legacy rule without fallback_on_429 and clears fallback_adapter_id when reset to auto', async ctx => {
  setupEnv(ctx, url => {
    if (url.includes('/workspaces')) return { workspaces: [{ id: 'ws-1', name: 'hyperade' }] };
    if (url === '/api/notify/config') return { enabled: false, channels: [] };
    return {};
  });
  const legacyRule = {
    id: 'legacy-1', name: 'Legacy', enabled: true, trigger_kind: 'interval', interval_s: 86400,
    webhook_mode: null, allow_tunnel: false, target_kind: 'thread',
    target: { node_id: 'local', adapter_id: 'codex', workspace_id: 'ws-1' },
    prompt_template: 'check', cooldown_s: 60, max_concurrent: 1, max_runs_per_hour: 12, timeout_s: 600,
    schedule: { mode: 'daily', time: '09:00', notify_desktop: true, notify_mobile: false },
    last_triggered_at: null, created_at: 1, updated_at: 1, secret: { configured: false },
  };
  const viewLegacy = mount(() => autos.RuleEditor({
    rule: legacyRule, disabled: false, error: '', close() {}, save: async () => true,
  }));
  viewLegacy();
  await flush();
  assert.equal(props(viewLegacy(), 'input').find(p => p.id === 'auto-fallback-429').checked, false);

  const saved = [];
  const namedRule = {
    ...legacyRule,
    id: 'named-1',
    schedule: { ...legacyRule.schedule, fallback_on_429: true, fallback_adapter_id: 'claude-code' },
  };
  const viewNamed = mount(() => autos.RuleEditor({
    rule: namedRule, disabled: false, error: '', close() {}, save: async v => { saved.push(v); return true; },
  }));
  viewNamed();
  await flush();
  const fbSelect = () => props(viewNamed(), 'select').find(p => p.id === 'auto-fallback-adapter');
  assert.equal(fbSelect().value, 'claude-code');
  act(() => { fbSelect().onChange({ currentTarget: { value: '' } }); });
  await act(async () => { await props(viewNamed(), 'form')[0].onSubmit({ preventDefault() {} }); });
  assert.equal(saved[0].schedule.fallback_on_429, true);
  assert.equal(saved[0].schedule.fallback_adapter_id, null);
});

test('AutomationsView renders fallback badge on cards, fallback note + excerpt in History, and readAutomationBrief hits /brief', async ctx => {
  const rules = [{
    id: 'a-fb', name: '早间巡检', enabled: true, trigger_kind: 'interval', interval_s: 86400,
    webhook_mode: null, allow_tunnel: false, target_kind: 'thread',
    target: { node_id: 'local', adapter_id: 'codex', workspace_id: 'ws-1' },
    prompt_template: 'check', cooldown_s: 60, max_concurrent: 1, max_runs_per_hour: 12, timeout_s: 600,
    schedule: { mode: 'daily', time: '09:00', notify_desktop: true, notify_mobile: false, fallback_on_429: true, fallback_adapter_id: 'agy-acp' },
    last_triggered_at: null, created_at: 1, updated_at: 1, secret: { configured: false },
  }];
  const { calls } = setupEnv(ctx, (url, method) => {
    if (url === '/api/automations' && method === 'GET') return { automations: rules };
    if (url.includes('/runs?')) {
      return {
        runs: [{
          run_id: 'r-fb-1', auto_id: 'a-fb', status: 'ok', dedupe_key: null,
          started_at: 100, finished_at: 120, summary: 'Automation r-fb-1: ok',
          digest: {
            target_adapter: 'agy-acp',
            fallback_from: 'codex',
            node_id: 'local',
            thread_id: 'th-9',
            excerpt: 'All 42 tests passed with zero regressions.',
          },
        }],
      };
    }
    if (url.startsWith('/api/automations/brief')) {
      return { rules_count: 1, hours: 24, runs: [] };
    }
    return {};
  });

  const view = mount(autos.default);
  view();
  await flush();
  await flush();
  const cardText = text(props(view(), 'article')[0].children);
  assert.ok(cardText.includes(t('autoFallbackBadgeNamed', { agent: 'Antigravity' })));

  const hist = mount(() => autos.History({ id: 'a-fb', revision: 0 }));
  act(() => { props(hist(), 'details')[0].onToggle({ currentTarget: { open: true } }); });
  await flush();
  const histText = text(hist());
  assert.ok(histText.includes('Codex'));
  assert.ok(histText.includes('Antigravity'));
  assert.ok(histText.includes('All 42 tests passed with zero regressions.'));

  const brief = await roomApi.readAutomationBrief(24);
  assert.equal(brief.rules_count, 1);
  assert.equal(brief.hours, 24);
  assert.ok(calls.some(([m, u]) => m === 'GET' && u === '/api/automations/brief?hours=24'));

  await roomApi.readAutomationBrief(999);
  assert.ok(calls.some(([m, u]) => m === 'GET' && u === '/api/automations/brief?hours=24'));
});
