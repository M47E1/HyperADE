import assert from 'node:assert/strict';
import test from 'node:test';
import { apiUrl, enUrl, i18nUrl, moduleUrl, typesUrl, zhCNUrl } from './load.mjs';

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
  assert.equal(t('nav.pendingApprovals', { count: 0 }), 'Pending approvals: 0');
  const raw = '<b>{mode} & $&</b>';
  assert.equal(t('settings.modeSwitching', { mode: raw }), `Switching to ${raw}…`);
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
  assert.equal(fresh.t('nav.pendingApprovals', { count: 3 }), '3 项待审批');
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

test('English and Chinese dictionaries have identical keys and placeholders', async () => {
  const { default: en } = await import(enUrl);
  const { zhCN } = await import(zhCNUrl);
  const keys = Object.keys(en).sort();
  assert.deepEqual(Object.keys(zhCN).sort(), keys);
  const placeholders = text => text.match(/\{\w+\}/g)?.sort() ?? [];
  for (const key of keys) assert.deepEqual(placeholders(zhCN[key]), placeholders(en[key]), key);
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

test('theme keeps the default Chinese shell, loads explicit locale, then applies auto on return', async ctx => {
  mockGlobal(ctx, 'location', { hash: '', origin: 'https://unit.test' });
  mockGlobal(ctx, 'navigator', { language: 'en-US' });
  mockGlobal(ctx, 'document', { documentElement: { lang: 'zh-CN' } });
  const explicit = Promise.withResolvers(), automatic = Promise.withResolvers();
  let imports = 0;
  mockGlobal(ctx, 'importThemeLocale', load => { imports++; return load(); });
  mockGlobal(ctx, 'applyThemeLocale', pref => {
    const result = setLocale(pref);
    (pref === 'auto' ? automatic : explicit).resolve(result);
    return result;
  });
  const state = await import(await moduleUrl('state.ts', {
    './api': apiUrl, './types': typesUrl, 'preact/compat': compat,
    './i18n': dataModule('export const setLocale = globalThis.applyThemeLocale;'),
  }, source => source.replace("import('./i18n')", "globalThis.importThemeLocale(() => import('./i18n'))")));
  let theme = { locale: 'auto' };
  ctx.mock.method(globalThis, 'fetch', async path => {
    if (path === '/api/mesh/state') return Response.json({ self: { id: 'local' }, nodes: [] });
    assert.equal(path, '/api/theme');
    return Response.json(theme);
  });
  assert.equal(state.getState().theme.locale, 'auto');
  await state.refreshMesh();
  await state.refreshTheme();
  await state.mutateTheme(state.getState().epoch, async () => ({ preset: 'light' }));
  assert.equal(imports, 0);
  assert.equal(document.documentElement.lang, 'zh-CN');

  theme = { locale: 'zh-CN' };
  await state.refreshTheme();
  assert.equal(state.getState().theme.locale, 'zh-CN');
  await explicit.promise;
  assert.equal(imports, 1);
  assert.equal(t('common.close'), '关闭');
  assert.equal(document.documentElement.lang, 'zh-CN');
  await state.mutateTheme(state.getState().epoch, async () => ({ preset: 'light' }));
  assert.equal(state.getState().theme.locale, 'zh-CN');
  theme = { preset: 'dark' };
  await state.refreshTheme();
  assert.equal(state.getState().theme.locale, 'auto');
  await automatic.promise;
  assert.equal(document.documentElement.lang, 'en');
  assert.equal(t('common.close'), 'Close');
});
