import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render, toChildArray } from 'preact';
import { act } from 'preact/test-utils';
import { apiUrl, i18n, i18nUrl, moduleUrl, typesUrl } from './load.mjs';

const api = await import(apiUrl);
const denied = () => Response.json({ error: 'authentication_required' }, { status: 401 });
const data = source => 'data:text/javascript;base64,' + Buffer.from(source).toString('base64');
const deps = {
  'preact/hooks': import.meta.resolve('preact/hooks'), 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
  '../api': apiUrl, '../types': typesUrl, '../ui': data("export const Modal = 'modal', Notice = 'notice';"),
};
function browser(t) {
  globalThis.location = { origin: 'https://unit.test' };
  globalThis.window = new EventTarget();
  t.after(() => { delete globalThis.window; delete globalThis.location; });
  t.mock.timers.enable({ apis: ['setTimeout'] });
}

test('401 keeps machine errors, stops standalone retries and permits recovery wake', async t => {
  browser(t);
  let calls = 0;
  t.mock.method(globalThis, 'fetch', async () => { calls++; return denied(); });
  await assert.rejects(api.apiFetch('/api/test'), /authentication_required/);
  assert.equal(api.isSessionExpired(), true);
  t.after(api.watchEvents(() => {}, () => {}, async () => {}));
  await setImmediate();
  t.mock.timers.tick(60_000);
  window.dispatchEvent(new Event('online'));
  await setImmediate();
  assert.equal(calls, 2);
  t.after(api.installSessionRecovery(async () => true));
  fetch.mock.mockImplementation(async () => {
    if (++calls === 3) return denied();
    return new Response(new ReadableStream(), { headers: { 'Content-Type': 'text/event-stream' } });
  });
  window.dispatchEvent(new Event('online'));
  await setImmediate();
  t.mock.timers.tick(500);
  await setImmediate();
  assert.equal(calls, 4);
  assert.equal(api.isSessionExpired(), false);
});

test('public health cannot resume SSE; one protected success wakes only paused, still mounted streams', async t => {
  browser(t);
  const streams = [];
  let restored = false;
  t.mock.method(globalThis, 'fetch', async path => {
    if (!path.startsWith('/api/events')) return Response.json({});
    streams.push(path);
    return restored ? new Response(new ReadableStream(), { headers: { 'Content-Type': 'text/event-stream' } }) : denied();
  });
  const watch = cursor => api.watchEvents(() => {}, () => {}, async () => {}, cursor);
  t.after(watch(1));
  const close = watch(2);
  t.after(watch(3));
  await setImmediate();
  close();
  assert.equal(api.isSessionExpired(), true);
  restored = true;
  await api.apiFetch('/api/health?startup=1');
  window.dispatchEvent(new Event('online'));
  t.mock.timers.tick(30_000);
  await setImmediate();
  assert.equal(api.isSessionExpired(), true);
  assert.equal(streams.length, 3);
  await api.apiFetch('/api/mesh/state');
  await setImmediate();
  assert.equal(api.isSessionExpired(), false);
  assert.deepEqual(streams.slice(3).sort(), ['/api/events?since=1', '/api/events?since=3']);
  await api.apiFetch('/api/mesh/state');
  await setImmediate();
  assert.equal(streams.length, 5);
});

test('shell diagnostics preserve codes before modals load, then use full localized messages', async () => {
  for (const lang of ['en', 'zh-CN']) {
    // load.mjs preloads every scope; isolate a fresh module instance for each cold start.
    const url = i18nUrl + '#' + lang;
    const i18n = await import(url);
    const api = await import(await moduleUrl('api.ts', { './i18n': url, './types': typesUrl }));
    await i18n.setLocale(lang);
    const cases = [
      [401, 'authentication_required', 'errAuthExpired', /desktop app/, /桌面端/],
      [504, 'timed_out', 'errTimedOut', /timed out/, /请求超时/],
      [502, 'node_transport_failed', 'errNodeTransport', /may still be online/, /可能仍在线/],
    ];
    for (const [status, code, key] of cases) {
      assert.equal(i18n.lookup(key), undefined);
      const text = api.errorText(new api.ApiError(status, code));
      assert.equal(text, status === 401
        ? `${i18n.t('hubLost')} (${i18n.t('expired')} · hyperade up --open · ${code})`
        : `${i18n.t('requestFailed')} (${i18n.t('retryLink')} · ${code})`);
      assert.match(text, lang === 'en' ? /lost connection|request failed/i : /连接已中断|请求失败/);
      assert.doesNotMatch(text, /offline|离线|节点断连/i);
    }
    await i18n.withScope('modals', Promise.resolve());
    for (const [status, code, key, en, zh] of cases) {
      const text = api.errorText(new api.ApiError(status, 'detail', code));
      assert.equal(text, i18n.lookup(key));
      assert.ok(text.includes(code));
      assert.match(text, lang === 'en' ? en : zh);
      assert.match(text, status === 401 ? /hyperade up --open/ : /只读刷新重试|retry read-only refresh/i);
      assert.doesNotMatch(text, /offline|离线|节点断连/i);
    }
    assert.equal(api.errorText(new api.ApiError(403, 'authentication_required')), 'authentication_required');
    assert.equal(api.errorText(Error('detail')), 'detail');
  }
});

// Let Preact own effects, cleanup and rerenders without mounting any browser DOM.
function fixture(t, component) {
  globalThis.document = {};
  const root = { childNodes: [] };
  let tree;
  function Capture() { tree = component(); return null; }
  const update = () => act(() => render(h(Capture), root));
  update();
  t.after(() => { act(() => render(null, root)); delete globalThis.document; });
  function nodes(type, node = tree) {
    return toChildArray(node).flatMap(child => typeof child !== 'object' ? [] :
      [...(child.type === type ? [child.props] : []), ...nodes(type, child.props.children ?? [])]);
  }
  return { update, nodes, button: key => nodes('button').find(b => b.children === i18n.t(key)) };
}

const { default: Update } = await import(await moduleUrl('views/UpdateModal.tsx', {
  ...deps, '../native': data('export const native=false, post=()=>{};'),
}, src => src.replace("import './updateModal.css';", '')));

test('cancel freezes the displayed version even if the parent later offers an update', t => {
  browser(t);
  const props = { checking: true, info: { current_version: '1', latest_version: '1', deployment_mode: 'source', status: 'ok' } };
  const view = fixture(t, () => Update(props));
  act(() => view.button('updateCancelCheck').onClick());
  props.checking = false;
  props.info = { ...props.info, latest_version: '9', update_available: true, release_notes: 'Late offer' };
  view.update();
  assert.equal(view.nodes('strong')[1].children, '1');
  assert.equal(view.nodes('notice')[0].children, i18n.t('updateCancelled'));
  assert.ok(!view.nodes('div').some(n => n.children === 'Late offer'));
});

test('version is independent of GitHub; parent timeout and local cancel/retry are bounded', async t => {
  browser(t);
  const checks = [];
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    if (url === '/api/health') return Response.json({ version: '1.2.3' });
    assert.equal(url, '/api/system/update/check?force=1');
    checks.push(signal);
    if (checks.length < 3) return new Promise(() => {});
    return Response.json({ current_version: '1.2.3', latest_version: '2.0', status: 'ok', deployment_mode: 'source' });
  });
  const props = { checking: true, recheck: assert.fail };
  const view = fixture(t, () => Update(props));
  const click = key => act(() => view.button(key).onClick());
  await act(setImmediate);
  assert.equal(view.nodes('strong')[0].children, '1.2.3');
  act(() => t.mock.timers.tick(21_999));
  assert.ok(view.button('checkAgain').disabled);
  act(() => t.mock.timers.tick(1));
  assert.equal(view.nodes('notice')[0].children, i18n.t('updateTimeout'));
  props.info = { current_version: '8', latest_version: '9', deployment_mode: 'source', status: 'ok' };
  props.checking = false;
  view.update();
  assert.deepEqual(view.nodes('strong').map(n => n.children), ['1.2.3', '—']);
  assert.equal(view.button('checkAgain').disabled, false);
  click('checkAgain');
  click('updateCancelCheck');
  assert.ok(checks[0].aborted);
  assert.equal(view.nodes('notice')[0].children, i18n.t('updateCancelled'));
  click('checkAgain');
  act(() => t.mock.timers.tick(22_000));
  assert.ok(checks[1].aborted);
  click('checkAgain');
  await act(setImmediate);
  assert.equal(view.nodes('strong')[1].children, '2.0');
});

test('compare badges and launch use current probe state, including stale form submit', async t => {
  const stateUrl = data(`
    export const state = { epoch: 1, mesh: { self: { id: 'desk' } }, nodes: [] };
    export const getState = () => state, useStore = fn => fn(state), beginWrite = () => () => {},
      eventVersion = () => 0, saveReceipt = () => {};
  `);
  const ops = data('export let count = 0; export const createWorktree = () => { count++; }, deleteWorktree = () => {};');
  const { state } = await import(stateUrl);
  const { default: Fanout } = await import(await moduleUrl('views/FanoutModal.tsx', {
    ...deps, '../state': stateUrl, '../commanderOpsApi': ops, '../handoffApi': await moduleUrl('splitHelpers.ts'),
    '../routeApi': data("export const startTurn=()=>{}, readWorkspaces=async()=>['a','b'].map(id=>({id,name:'same',path:'/'+id}));"),
  }));
  const set = status => {
    state.nodes = [{ id: 'remote', name: 'Local node', tailscale_ip: '100.64.0.2', online: true,
      adapters: [undefined, status, 'needs_login', 'error', 'not_installed'].map((probe_status, i) => ({ id: 'a'+i, probe_status })) }];
  };
  set('unverified');
  const { nodes, update } = fixture(t, () => Fanout({ epoch: 1, maxCols: 3 }));
  assert.deepEqual(nodes('input').map(i => i.disabled), [false, false, true, true, true]);
  for (const key of ['checking', 'login', 'startError', 'missing'])
    assert.ok(nodes('span').some(s => s.children === i18n.t(key)));
  assert.equal(nodes('strong')[1].children, 'Local node · 100.64.0.2');
  act(() => {
    nodes('input').slice(0, 2).forEach(i => i.onChange());
    nodes('textarea')[0].onInput({ currentTarget: { value: 'test' } });
  });
  await act(setImmediate);
  assert.match(nodes('option')[0].children.join(''), /same · \/a/);
  const submit = () => nodes('button').find(b => b.type === 'submit');
  assert.equal(submit().disabled, false);
  set('needs_login');
  act(() => nodes('form')[0].onSubmit({ preventDefault() {} }));
  assert.equal((await import(ops)).count, 0);
  update();
  assert.equal(submit().disabled, true);
  assert.equal(nodes('input')[1].disabled, false);
  act(() => nodes('input')[1].onChange());
  assert.equal(nodes('input')[1].disabled, true);
});

test('remote Local node labels preserve identity; recovery markup is inert', async () => {
  const { nodeLabel } = await import(await moduleUrl('DesktopBoard.tsx', {}, src =>
    'export ' + src.slice(src.indexOf('const nodeLabel'), src.indexOf('function HardwareTag'))));
  const peer = Object.freeze({ name: 'Local node', id: 'p', tailscale_ip: '100.64.0.1' });
  assert.equal(nodeLabel(peer, true), peer.name);
  assert.equal(nodeLabel(peer, false), 'Local node · 100.64.0.1');
  assert.equal(nodeLabel({ ...peer, tailscale_ip: '' }, false), 'Local node · p');
  assert.equal(nodeLabel({ ...peer, name: 'Laptop' }, false), 'Laptop');
  const server = await readFile(new URL('../../hub-gateway/hyperade_hub_gateway/server.py', import.meta.url), 'utf8');
  const html = server.match(/_RECOVERY_HTML = """([\s\S]+?)"""/)[1];
  assert.match(html, /hyperade up --open/);
  assert.doesNotMatch(html, /<script|border-(left|inline-start)|src=|href=/i);
});
