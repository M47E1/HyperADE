import assert from 'node:assert/strict';
import test from 'node:test';
import { apiUrl, enUrl, i18nUrl, moduleUrl, scopeUrls, typesUrl, zhCNUrl } from './load.mjs';

const i18n = await import(i18nUrl);
const { resolveLocale, setLocale, t, formatRelativeTime, formatClock, __resetI18nForTest } = i18n;
const compat = import.meta.resolve('preact/compat');
const dataModule = source => `data:text/javascript;base64,${Buffer.from(source).toString('base64')}`;
test.beforeEach(__resetI18nForTest);

function mockGlobal(ctx, key, value) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, key);
  Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  ctx.after(() => previous ? Object.defineProperty(globalThis, key, previous) : delete globalThis[key]);
}

test('automatic locale uses the browser language unless an override is present', ctx => {
  mockGlobal(ctx, 'navigator', { language: 'zh-Hant-TW' });
  assert.equal(resolveLocale('auto'), 'zh-CN');
  assert.equal(resolveLocale('auto', 'ZH-sG'), 'zh-CN');
  assert.equal(resolveLocale('auto', 'en-US'), 'en');
  assert.equal(resolveLocale('auto', ''), 'en');
  assert.equal(resolveLocale('en', 'zh-CN'), 'en');
  assert.equal(resolveLocale('zh-CN', 'fr-CA'), 'zh-CN');
  globalThis.navigator = undefined;
  assert.equal(resolveLocale('auto'), 'en');
});

test('messages interpolate numbers and raw text exactly once without interpreting HTML', () => {
  assert.equal(t('common.close'), 'Close');
  assert.equal(t('nav.pendingApprovalAria', { count: 0 }), '0 pending approvals');
  const raw = '<b>{mode} & $&</b>';
  assert.equal(t('common.loadingView', { label: raw }), `Loading ${raw}…`);
  assert.equal(t('unknown.key'), 'unknown.key');
});

test('Chinese chunk is evaluated lazily, and an English request wins while it is pending', async ctx => {
  const doc = { documentElement: { lang: 'en' } };
  mockGlobal(ctx, 'document', doc);
  let loads = 0;
  mockGlobal(ctx, 'i18nChunkProbe', () => { loads++; });
  const observed = await moduleUrl('i18n/zh-CN.ts', {}, source => source + '\nglobalThis.i18nChunkProbe();');
  const fresh = await import(await moduleUrl('i18n/index.ts', {
    './en': enUrl, './zh-CN': observed, 'preact/compat': compat,
  }));
  assert.equal(loads, 0);
  const pending = fresh.setLocale('zh-CN');
  assert.equal(fresh.t('common.close'), 'Close');
  assert.equal(doc.documentElement.lang, 'en');
  assert.equal(await fresh.setLocale('en'), 'en');
  assert.equal(await pending, 'en');
  assert.equal(loads, 1);
  assert.equal(fresh.t('common.close'), 'Close');
  assert.equal(doc.documentElement.lang, 'en');
  assert.equal(await fresh.setLocale('zh-CN'), 'zh-CN');
  assert.equal(fresh.t('nav.pendingApprovalAria', { count: 3 }), '3 项待审批');
  assert.equal(doc.documentElement.lang, 'zh-CN');
  assert.equal(loads, 1);
});

test('failed lazy loads share a promise, leave English active and can be retried', async ctx => {
  let attempts = 0;
  mockGlobal(ctx, 'loadTestChinese', () => ++attempts === 1 ? Promise.reject(Error('offline')) : import(zhCNUrl));
  const fresh = await import(await moduleUrl('i18n/index.ts', {
    './en': enUrl, 'preact/compat': compat,
  }, source => source.replace("import('./zh-CN')", 'globalThis.loadTestChinese()')));
  const first = fresh.setLocale('zh-CN'), second = fresh.setLocale('zh-CN');
  await Promise.all([assert.rejects(first, /offline/), assert.rejects(second, /offline/)]);
  assert.equal(attempts, 1);
  assert.equal(fresh.t('common.close'), 'Close');
  assert.equal(await fresh.setLocale('zh-CN'), 'zh-CN');
  assert.equal(fresh.t('common.close'), '关闭');
  assert.equal(attempts, 2);
  const pending = fresh.setLocale('zh-CN');
  fresh.__resetI18nForTest();
  assert.equal(await pending, 'en');
  assert.equal(fresh.t('common.close'), 'Close');
});

test('useLocale passes stable primitive snapshots and notifies only on committed locale changes', async ctx => {
  let args;
  mockGlobal(ctx, 'captureLocaleStore', (...value) => { args = value; return args[1](); });
  const fresh = await import(await moduleUrl('i18n/index.ts', {
    './en': enUrl, './zh-CN': zhCNUrl,
    'preact/compat': dataModule('export const useSyncExternalStore = globalThis.captureLocaleStore;'),
  }));
  assert.equal(fresh.useLocale(), 'en');
  const [subscribe, getSnapshot, getServerSnapshot] = args;
  const observed = [];
  const unsubscribe = subscribe(() => observed.push(getSnapshot()));
  await fresh.setLocale('zh-CN');
  await fresh.setLocale('zh-CN');
  assert.equal(fresh.useLocale(), 'zh-CN');
  assert.deepEqual(args, [subscribe, getSnapshot, getServerSnapshot]);
  assert.equal(getServerSnapshot(), 'en');
  unsubscribe();
  await fresh.setLocale('en');
  assert.deepEqual(observed, ['zh-CN']);
});

test('English and Chinese dictionaries have identical keys and placeholder sets', async () => {
  const placeholders = text => [...new Set(text.match(/\{\w+\}/g) ?? [])].sort();
  for (const { english, chinese } of [{ english: enUrl, chinese: zhCNUrl }, ...Object.values(scopeUrls)]) {
    const { default: en } = await import(english);
    const { zhCN } = await import(chinese);
    const keys = Object.keys(en).sort();
    assert.deepEqual(Object.keys(zhCN).sort(), keys);
    for (const key of keys) assert.deepEqual(placeholders(zhCN[key]), placeholders(en[key]), key);
  }
});

test('scopes load on demand, update mounted subscribers, and switch back to English', async ctx => {
  const subscriptions = [];
  mockGlobal(ctx, 'captureScopeStore', (subscribe, snapshot) => {
    subscriptions.push({ subscribe, snapshot });
    return snapshot();
  });
  const fresh = await import(await moduleUrl('i18n/index.ts', {
    './en': enUrl, './zh-CN': zhCNUrl,
    'preact/compat': dataModule('export const useSyncExternalStore = globalThis.captureScopeStore;'),
  }));
  const pending = Promise.withResolvers();
  let loads = 0;
  const scope = fresh.createScope({ 'route.title': 'Hello {name}' }, () => { loads++; return pending.promise; });
  scope.useScope();
  const notified = [];
  const scoped = subscriptions[0];
  const localized = Promise.withResolvers();
  let snapshot = scoped.snapshot();
  scoped.subscribe(() => {
    const next = scoped.snapshot();
    if (next !== snapshot) notified.push(scope.t('route.title', { name: 'A' }));
    if (next) localized.resolve();
    snapshot = next;
  });
  assert.equal(loads, 0);
  const switching = fresh.setLocale('zh-CN');
  assert.equal(scope.t('route.title', { name: 'A' }), 'Hello A');
  assert.equal(await switching, 'zh-CN');
  assert.equal(loads, 1);
  assert.equal(scope.t('route.title', { name: 'A' }), 'Hello A');
  assert.deepEqual(notified, []);
  pending.resolve({ 'route.title': '你好 {name}' });
  await localized.promise;
  assert.deepEqual(notified, ['你好 A']);
  const late = Promise.withResolvers();
  const later = fresh.createScope({ title: 'Later' }, () => late.promise);
  later.useScope();
  const ready = Promise.withResolvers();
  subscriptions.at(-1).subscribe(() => ready.resolve(later.t('title')));
  assert.equal(later.t('title'), 'Later');
  late.resolve({ title: '稍后' });
  assert.equal(await ready.promise, '稍后');
  await fresh.setLocale('en');
  assert.equal(later.t('title'), 'Later');
  assert.deepEqual(notified, ['你好 A', 'Hello A']);
});

test('a failed route dictionary leaves the core and other routes in Chinese and retries on re-entry', async ctx => {
  const doc = { documentElement: { lang: 'en' } };
  mockGlobal(ctx, 'document', doc);
  mockGlobal(ctx, 'readScopeSnapshot', (_, snapshot) => snapshot());
  const fresh = await import(await moduleUrl('i18n/index.ts', {
    './en': enUrl, './zh-CN': zhCNUrl,
    'preact/compat': dataModule('export const useSyncExternalStore = globalThis.readScopeSnapshot;'),
  }));
  const initial = Promise.withResolvers(), retry = Promise.withResolvers();
  let attempts = 0;
  const route = fresh.createScope({ title: 'Route' }, () => ++attempts === 1 ? initial.promise : retry.promise);
  const healthy = fresh.createScope({ title: 'Other' }, async () => ({ title: '其他' }));
  assert.equal(await fresh.setLocale('zh-CN'), 'zh-CN');
  const failure = assert.rejects(route.load(), /offline/);
  initial.reject(Error('offline'));
  await failure;
  await healthy.load();
  assert.equal(doc.documentElement.lang, 'zh-CN');
  assert.equal(fresh.t('common.close'), '关闭');
  assert.equal(healthy.t('title'), '其他');
  assert.equal(route.t('title'), 'Route');
  assert.equal(attempts, 1);

  assert.equal(route.useScope(), false);
  assert.equal(route.useScope(), false);
  assert.equal(attempts, 2);
  retry.resolve({ title: '页面' });
  await route.load();
  assert.equal(route.useScope(), true);
  assert.equal(route.t('title'), '页面');
  assert.equal(attempts, 2);
});

test('time formatters handle boundaries, future times, and invalid values safely', ctx => {
  const now = Date.UTC(2025, 0, 2);
  ctx.mock.method(Date, 'now', () => now);
  const iso = seconds => new Date(now + seconds * 1000).toISOString();
  const relative = new Intl.RelativeTimeFormat('en', { numeric: 'auto' });
  for (const [seconds, value, unit] of [[0, 0, 'second'], [-59, -59, 'second'], [-60, -1, 'minute'],
    [3600, 1, 'hour'], [-86400, -1, 'day']]) {
    assert.equal(formatRelativeTime(iso(seconds), 'en'), relative.format(value, unit));
  }
  if (Intl.RelativeTimeFormat.supportedLocalesOf('zh-CN').length) {
    const chinese = new Intl.RelativeTimeFormat('zh-CN', { numeric: 'auto' });
    assert.equal(formatRelativeTime(iso(-120), 'zh-CN'), chinese.format(-2, 'minute'));
  }
  const midnight = new Date(2025, 0, 2, 0, 5);
  assert.equal(formatClock(midnight.getTime(), 'en'), '00:05');
  assert.equal(formatClock(midnight.toISOString(), 'zh-CN'), '00:05');
  for (const invalid of [null, undefined, '', 'not a date']) {
    assert.equal(formatRelativeTime(invalid, 'en'), '—');
    assert.equal(formatClock(invalid, 'en'), '—');
  }
  assert.equal(formatClock(NaN, 'en'), '—');
  assert.equal(formatClock(Infinity, 'en'), '—');
  assert.equal(formatClock(new Date(NaN), 'en'), '—');
});

test('time formatters keep a safe cached fallback when ICU support is unavailable', ctx => {
  ctx.mock.method(Date, 'now', () => Date.UTC(2025, 0, 2));
  const unavailable = ctx.mock.method(Intl.RelativeTimeFormat, 'supportedLocalesOf', () => []);
  ctx.mock.method(Intl.DateTimeFormat, 'supportedLocalesOf', () => { throw Error('no locale data'); });
  assert.equal(formatRelativeTime('2025-01-01T23:58:00Z', 'zh-CN'), '-2m');
  assert.equal(formatRelativeTime('2025-01-02T00:02:00Z', 'zh-CN'), '+2m');
  assert.equal(unavailable.mock.callCount(), 1);
  assert.equal(formatClock(new Date(2025, 0, 2, 9, 7), 'zh-CN'), '09:07');
});

test('initial theme applies browser auto, persisted overrides, and auto again', async ctx => {
  mockGlobal(ctx, 'location', { hash: '', origin: 'https://unit.test' });
  mockGlobal(ctx, 'navigator', { language: 'zh-Hant-TW' });
  const doc = { documentElement: { lang: 'en' } };
  mockGlobal(ctx, 'document', doc);
  let applied = Promise.withResolvers();
  mockGlobal(ctx, 'applyThemeLocale', pref => {
    const result = setLocale(pref);
    applied.resolve(result);
    return result;
  });
  const state = await import(await moduleUrl('state.ts', {
    './api': apiUrl, './types': typesUrl, 'preact/compat': compat,
    './i18n': dataModule(`export { t } from ${JSON.stringify(i18nUrl)};
      export const setLocale = globalThis.applyThemeLocale;`),
  }));
  const initial = Promise.withResolvers();
  let theme = { locale: 'auto', sprite_enabled: false };
  let first = true;
  ctx.mock.method(globalThis, 'fetch', async path => {
    if (path === '/api/mesh/state') return Response.json({ self: { id: 'local' }, nodes: [] });
    assert.equal(path, '/api/theme');
    if (first) { first = false; await initial.promise; }
    return Response.json(theme);
  });
  await state.refreshMesh();
  const loading = state.refreshTheme();
  assert.equal(state.getState().themeLoaded, false);
  assert.equal(doc.documentElement.lang, 'en');
  initial.resolve();
  await loading;
  assert.equal(state.getState().themeLoaded, true);
  assert.equal(state.getState().theme.sprite_enabled, false);
  assert.equal(await applied.promise, 'zh-CN');
  assert.equal(t('common.close'), '关闭');

  for (const [pref, expected] of [['en', 'en'], ['zh-CN', 'zh-CN'], ['auto', 'en']]) {
    if (pref === 'auto') globalThis.navigator = { language: 'en-US' };
    applied = Promise.withResolvers();
    theme = { locale: pref };
    await state.refreshTheme();
    assert.equal(state.getState().theme.locale, pref);
    assert.equal(await applied.promise, expected);
    assert.equal(doc.documentElement.lang, expected);
  }
});

async function themeStateFixture(ctx) {
  mockGlobal(ctx, 'location', { hash: '', origin: 'https://unit.test' });
  const url = await moduleUrl('state.ts', { './api': apiUrl, './types': typesUrl, 'preact/compat': compat });
  return import(url + '#' + encodeURIComponent(ctx.name));
}

test('mesh polling retries a failed initial theme read without overlapping pending reads', async ctx => {
  const state = await themeStateFixture(ctx);
  const reply = Promise.withResolvers();
  let reads = 0;
  ctx.mock.method(globalThis, 'fetch', async path => {
    if (path === '/api/mesh/state') return Response.json({ self: { id: 'local' }, nodes: [] });
    assert.equal(path, '/api/theme');
    if (++reads === 1) return new Response(null, { status: 503 });
    return reply.promise;
  });
  await state.refreshMesh();
  await state.refreshTheme();
  assert.equal(state.getState().themeLoaded, false);
  assert.match(state.getState().themeError, /503/);
  const loaded = Promise.withResolvers();
  const unsubscribe = state.subscribeState(() => {
    if (state.getState().themeLoaded) loaded.resolve();
  });
  ctx.after(unsubscribe);
  await state.refreshMesh();
  await state.refreshMesh();
  assert.equal(reads, 2);
  assert.equal(state.getState().themeLoaded, false);
  reply.resolve(Response.json({ ...state.defaultTheme, sprite_enabled: false }));
  await loaded.promise;
  assert.equal(state.getState().theme.sprite_enabled, false);
  assert.equal(state.getState().themeError, '');
  await state.refreshMesh();
  assert.equal(reads, 2);
});

test('saving an Agent description hydrates the theme before a stale initial GET returns', async ctx => {
  const state = await themeStateFixture(ctx);
  const { writeTheme } = await import(apiUrl);
  const initial = Promise.withResolvers(), saving = Promise.withResolvers();
  const descriptions = { 'local:codex': 'Custom description' };
  let reads = 0;
  ctx.mock.method(globalThis, 'fetch', async (path, init) => {
    if (path === '/api/mesh/state') return Response.json({ self: { id: 'local' }, nodes: [] });
    assert.equal(path, '/api/theme');
    if (init.method !== 'POST') { reads++; return initial.promise; }
    assert.deepEqual(JSON.parse(init.body), { agent_descriptions: descriptions });
    return saving.promise;
  });
  await state.refreshMesh();
  const stale = state.refreshTheme();
  const write = state.mutateTheme(state.getState().epoch, () => writeTheme({ agent_descriptions: descriptions }));
  await state.refreshMesh();
  assert.equal(reads, 1);
  assert.equal(state.getState().themeLoaded, false);
  saving.resolve(Response.json({ ...state.defaultTheme, locale: 'en', sprite_enabled: false, agent_descriptions: descriptions }));
  await write;
  assert.equal(state.getState().themeLoaded, true);
  assert.deepEqual(state.getState().theme.agent_descriptions, descriptions);
  assert.equal(state.getState().theme.sprite_enabled, false);
  initial.resolve(Response.json({ ...state.defaultTheme, sprite_enabled: true }));
  await stale;
  assert.equal(state.getState().themeLoaded, true);
  assert.equal(state.getState().theme.sprite_enabled, false);
  assert.deepEqual(state.getState().theme.agent_descriptions, descriptions);
});
