import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';
import vm from 'node:vm';

const read = path => readFile(new URL('../' + path, import.meta.url), 'utf8');
const [worker, app, main, panel, helper] = await Promise.all([
  'public/sw.js', 'src/App.tsx', 'src/main.tsx', 'src/views/NotifyPanel.tsx', 'src/webpush.ts',
].map(read));
const commander = '#commander?node=local&adapter=codex&thread=task-1';
const origin = 'https://hub.example.test';
const invalid = ['https://evil.test/#inbox', origin + '/#inbox', '//evil.test/#inbox', '/api/tasks',
  '#inbox?ticket=x', '#commander?token=x', '#commander?node=local', commander + '&next=x',
  commander + '/etc', commander + '%23', commander + '\n', commander + '#inbox',
  commander.replace('task-1', 'secret'), commander.replace('local', '../node')];

function loadWorker(windows = []) {
  const handlers = {}, notices = [], opened = [];
  const self = {
    location: { origin },
    addEventListener(name, handler) { handlers[name] = handler; },
    registration: { async showNotification(title, options) { notices.push({ title, ...options }); } },
    clients: { async matchAll() { return windows; }, async openWindow(url) { opened.push(url); } },
  };
  vm.runInNewContext(worker, { self, URL });
  async function emit(name, fields) {
    let pending;
    handlers[name]({ ...fields, waitUntil(promise) { pending = promise; } });
    await pending;
  }
  async function click(url) {
    let closed = false;
    await emit('notificationclick', { notification: { data: { url }, close() { closed = true; } } });
    assert.ok(closed);
  }
  return { handlers, notices, opened, emit, click };
}

test('root worker is notification-only and has no cache or request interception', () => {
  assert.ok(worker.trimEnd().split(/\r?\n/).length < 80);
  assert.doesNotMatch(worker, /\b(?:fetch|caches|CacheStorage|importScripts|indexedDB)\b|\/api\/|\/theme-custom\//);
  assert.deepEqual(Object.keys(loadWorker().handlers).sort(), ['notificationclick', 'push']);
  assert.match(helper, /register\('\/sw\.js', \{ scope: '\/'/);
});

test('push projects display fields only, handles malformed input and strips secrets', async () => {
  const { emit, notices } = loadWorker();
  await emit('push', { data: { json: () => ({ title: 'Review', body: 'Pending', url: '/' + commander, extra: 'ignore' }) } });
  await emit('push', { data: { json: () => ({ title: 'ticket=abc', body: '/etc/secret', url: '//evil.test' }) } });
  await emit('push', { data: { json() { throw new Error('invalid'); } } });
  assert.deepEqual(JSON.parse(JSON.stringify(notices)), [
    { title: 'Review', body: 'Pending', data: { url: commander } },
    { title: 'HyperADE', body: '', data: { url: '#inbox' } },
    { title: 'HyperADE', body: '', data: { url: '#inbox' } },
  ]);
});

test('both launch and existing-window clicks use the same strictly relative allowlist', async () => {
  const fresh = loadWorker();
  for (const url of invalid) await fresh.click(url);
  assert.deepEqual(fresh.opened, []);
  for (const url of ['#inbox', '/#inbox', commander, '/' + commander]) await fresh.click(url);
  assert.deepEqual(fresh.opened, ['/#inbox', '/#inbox', '/' + commander, '/' + commander]);
  const actions = [];
  const client = { url: origin + '/#settings', async focus() { actions.push('focus'); },
    postMessage(message) { actions.push(message.hash); } };
  const current = loadWorker([{ ...client, url: 'https://evil.test/' }, { ...client, url: origin + '/api/a' },
    { ...client, url: origin + '/?ticket=a' }, client]);
  await current.click(commander);
  assert.deepEqual(actions, ['focus', commander]);
  assert.deepEqual(current.opened, []);
});

test('deep links wait for the authenticated mesh and never dispatch an action', () => {
  const state = { nodes: [{ id: 'local', adapters: [{ id: 'codex' }] }], theme: {} };
  const location = { hash: commander };
  const selections = [], inbox = [];
  const source = app.slice(app.indexOf('export function pushTarget'), app.indexOf('export interface SetupActions'))
    + app.slice(app.indexOf('export function homeHash'), app.indexOf('export default function App'))
    + app.slice(app.indexOf('function syncRoute()'), app.indexOf('useEffect(', app.indexOf('function syncRoute()')));
  const { pushTarget, syncRoute } = vm.runInNewContext(stripTypeScriptTypes(source.replaceAll('export ', ''))
    + '\n({ pushTarget, syncRoute })', {
    location, history: { replaceState(_, title, value) { location.hash = value; } },
    getState: () => state, selectCommander: value => selections.push(value), setInbox: value => inbox.push(value),
    setOpening() {}, syncTab() {},
  });
  for (const value of invalid) assert.equal(pushTarget(value), undefined);
  syncRoute();
  assert.equal(selections.length, 0);
  assert.equal(location.hash, commander);
  state.mesh = {};
  syncRoute();
  assert.equal(location.hash, '#commander');
  assert.deepEqual({ ...selections[0] }, { node: 'local', adapter: 'codex', thread: 'task-1', workspace: '', intent: 'chat' });
  location.hash = commander.replace('local', 'unknown');
  syncRoute();
  assert.equal(selections.length, 1);
  location.hash = '#inbox';
  syncRoute();
  assert.equal(inbox.at(-1), true);
  state.demo = true;
  location.hash = commander;
  syncRoute();
  assert.equal(selections.length, 1);
  assert.match(main, /event\.origin !== location\.origin/);
  assert.match(main, /await refreshMesh\(\)/);
  assert.match(app, /<DecisionInbox /);
});

test('browser states, user-gesture subscription and bodyless cancellation', async () => {
  class ApiError extends Error {}
  const calls = [], storage = new Map();
  const id = 'psub-' + 'a'.repeat(32);
  const publicKey = Buffer.concat([Buffer.of(4), Buffer.alloc(64)]).toString('base64url');
  const window = { isSecureContext: false }, navigator = {};
  const Notification = { permission: 'denied', async requestPermission() { calls.push('prompt'); return 'granted'; } };
  const sub = { endpoint: 'https://push.example.test/sub', toJSON: () => ({ keys: { auth: 'test' } }),
    async unsubscribe() { calls.push('unsubscribed'); } };
  let current;
  const pushManager = { async getSubscription() { return current; }, async subscribe(options) {
    assert.equal(options.applicationServerKey.length, 65);
    assert.equal(options.userVisibleOnly, true);
    return current = sub;
  } };
  const api = vm.runInNewContext(stripTypeScriptTypes(helper.replace(/^import .+$/m, '').replaceAll('export ', ''))
    + '\n({ pushSupport, pushError, preparePush, enablePush, disablePush })', {
    window, navigator, Notification, ApiError, atob, segment: String,
    localStorage: { getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k) },
    async apiFetch(path, opts) { calls.push([path, opts]); return { public_key: publicKey }; },
    async post(path, payload) { calls.push([path, payload]); return { subscription_id: id }; },
  });
  assert.equal(api.pushSupport(), 'pushInsecure');
  window.isSecureContext = true;
  assert.equal(api.pushSupport(), 'pushUnsupported');
  Object.assign(window, { Notification, PushManager: class {} });
  navigator.serviceWorker = { async register() {}, ready: Promise.resolve({ pushManager }) };
  assert.equal(api.pushSupport(), 'pushDenied');
  Notification.permission = 'default';
  assert.equal(api.pushError(Object.assign(new ApiError(), { status: 501, code: 'optional_crypto_required' })), 'pushCrypto');
  const state = await api.preparePush();
  assert.equal(state.id, undefined);
  assert.equal(calls.length, 1);
  assert.equal(await api.enablePush(state), id);
  assert.equal(calls[1], 'prompt');
  assert.equal(calls[2][0], '/api/notify/webpush/subscribe');
  assert.deepEqual([...storage.values()], [id]);
  const restored = await api.preparePush();
  assert.equal(restored.id, id);
  await api.disablePush(restored);
  assert.deepEqual(JSON.parse(JSON.stringify(calls.at(-2))), ['/api/notify/webpush/subscribe/' + id, { method: 'DELETE' }]);
  assert.equal(calls.at(-1), 'unsubscribed');
  assert.equal(storage.size, 0);
});

test('settings copy has parity and no accent rail', async () => {
  const dict = async lang => JSON.parse((await read('src/i18n/settings/' + lang + '.ts')).trim()
    .replace(/^export default /, '').replace(/;$/, ''));
  const en = await dict('en'), zh = await dict('zh-CN');
  assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort());
  for (const key of Object.keys(en)) assert.deepEqual(en[key].match(/\{\w+\}/g), zh[key].match(/\{\w+\}/g));
  assert.match(zh.pushCrypto, /hyperade\[crypto\]/);
  assert.match(panel, /role="switch"/);
  assert.doesNotMatch(panel + app, /border-(?:left|inline-start)|borderLeft|borderInlineStart|border-l\b/i);
});
