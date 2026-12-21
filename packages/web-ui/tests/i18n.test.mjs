import assert from 'node:assert/strict';
import test from 'node:test';
import { apiUrl, i18n, i18nUrl, localeUrl, moduleUrl, typesUrl } from './load.mjs';

test('auto follows zh* only, explicit choices override it and scopes can load before or after switching', async () => {
  const { resolveLocale, setLocale, t, withScope } = await import(i18nUrl + '#fresh');
  for (const browser of ['zh', 'zh-Hant', 'ZH-TW']) assert.equal(resolveLocale('auto', browser), 'zh-CN');
  assert.equal(resolveLocale('auto', 'fr-FR'), 'en');
  assert.equal(resolveLocale('en', 'zh-CN'), 'en');
  assert.equal(resolveLocale('zh-CN', 'en-US'), 'zh-CN');
  assert.equal(t('settings'), 'Settings');
  assert.equal(t('engine'), 'engine');
  assert.equal(await withScope('commander', Promise.resolve('view')), 'view');
  assert.equal(t('engine'), 'Engine');
  await setLocale('zh-CN');
  assert.equal(t('engine'), '引擎');
  assert.equal(t('removeFile', { name: '$&{file}' }), '移除附件 $&{file}');
  for (const scope of ['settings', 'drop', 'modals']) await withScope(scope, Promise.resolve());
  assert.deepEqual([t('desktop'), t('invalidSession'), t('welcome')], ['桌面客户端', '无效的传输会话。', '欢迎使用 HyperADE']);
  await setLocale('en');
  assert.deepEqual([t('desktop'), t('invalidSession'), t('welcome')], ['Desktop app', 'Invalid transfer session.', 'Welcome to HyperADE']);
});

test('mesh counts and global search labels survive either scope order', async () => {
  for (const order of [['mesh', 'commander'], ['commander', 'mesh']]) {
    const { setLocale, t, withScope } = await import(i18nUrl + '#search-' + order[0]);
    for (const [lang, label, count] of [['en', 'All nodes', 'All (3)'], ['zh-CN', '所有节点', '全部 (3)']]) {
      await setLocale(lang);
      for (const scope of order) await withScope(scope, Promise.resolve());
      assert.deepEqual([t('searchAllNodes'), t('allNodes', { count: 3 })], [label, count]);
    }
  }
});

test('a missing sub-dictionary falls back to English; view errors propagate and the last choice wins', async () => {
  const rt = await import(await localeUrl(source => source.replace("import('./commander/zh-CN')", "Promise.reject(Error('missing'))")));
  await rt.withScope('commander', Promise.resolve());
  await rt.withScope('settings', Promise.resolve());
  await rt.setLocale('zh-CN');
  assert.deepEqual([rt.t('settings'), rt.t('desktop'), rt.t('engine')], ['设置', '桌面客户端', 'Engine']);
  assert.equal(rt.translationFailed('commander'), true);
  assert.equal(rt.translationFailed('settings'), false);
  await rt.withScope('commander', Promise.resolve());
  await assert.rejects(rt.withScope('drop', Promise.reject(Error('view failed'))), /view failed/);
  await Promise.all([rt.setLocale('zh-CN'), rt.setLocale('en')]);
  assert.equal(rt.language, 'en');
  assert.equal(rt.translationFailed('commander'), false);
});

test('auto fetches only the active shell and topology dictionary, plus the Chinese core when needed', async ctx => {
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  ctx.after(() => saved ? Object.defineProperty(globalThis, 'navigator', saved) : delete globalThis.navigator);
  const url = await localeUrl(source => 'export const requests = new Set();\n' + source.replace(
    /import\('\.\/([^']+)'\)/g, (call, path) => `(requests.add("${path}"), ${call})`));
  for (const locale of ['en', 'zh-CN']) {
    Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { language: locale } });
    for (const layout of ['board', 'mesh']) {
      const rt = await import(url + '#' + locale + layout);
      await rt.setLocale('auto');
      await rt.withScope(layout, Promise.resolve());
      const expected = new Set(['shell/' + locale, layout + '/' + locale]);
      if (locale === 'zh-CN') expected.add('zh-CN');
      assert.deepEqual(rt.requests, expected);
    }
  }
});

test('App follows languagechange in auto, updates html lang, and removes the listener on cleanup', async ctx => {
  const browser = { language: 'en-US' };
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: browser });
  ctx.after(() => saved ? Object.defineProperty(globalThis, 'navigator', saved) : delete globalThis.navigator);
  const window = new EventTarget(), document = { documentElement: {} };
  const url = i18nUrl + '#languagechange';
  const rt = await import(url);
  const app = await import(await moduleUrl('App.tsx', { './i18n': url }, source => {
    const sync = source.indexOf('useEffect(', source.indexOf('const [locale, setLanguage]'));
    const html = source.lastIndexOf('useEffect(', source.indexOf('document.documentElement.lang'));
    return `import { setLocale, t } from './i18n';
      const useEffect = fn => fn();
      export function watch(theme, window, setLanguage) { return ${source.slice(sync, source.indexOf('const ready', sync))} }
      export function render(locale, document, pending) { ${source.slice(html, source.indexOf('useEffect(', html + 1))} }`;
  }));
  let updates = 0;
  const mount = locale => app.watch({ locale }, window, lang => { updates++; app.render(lang, document, 1); });
  const tick = () => new Promise(resolve => setImmediate(resolve));
  const cleanup = mount('auto');
  await tick();
  assert.equal(document.documentElement.lang, 'en');
  browser.language = 'zh-Hant';
  window.dispatchEvent(new Event('languagechange'));
  await tick();
  assert.equal(rt.t('settings'), '设置');
  assert.equal(document.documentElement.lang, 'zh-CN');
  assert.match(document.title, /待审批/);
  cleanup();
  assert.equal(mount('en'), undefined);
  await tick();
  const count = updates;
  window.dispatchEvent(new Event('languagechange'));
  await tick();
  assert.equal(updates, count);
  assert.equal(document.documentElement.lang, 'en');
});

test('initial theme read retries a transient failure and applies the stored preferences', async ctx => {
  globalThis.location = { hash: '', origin: 'https://unit.test' };
  ctx.after(() => { delete globalThis.location; });
  const fetch = ctx.mock.method(globalThis, 'fetch', async () => Response.json({ locale: 'zh-CN', sprite_enabled: false }));
  fetch.mock.mockImplementationOnce(async () => new Response(null, { status: 503 }));
  const { getState, refreshTheme } = await import(await moduleUrl('state.ts', {
    './api': apiUrl, './types': typesUrl,
  }));
  assert.equal(getState().theme.locale, 'auto');
  await refreshTheme();
  assert.deepEqual(fetch.mock.calls.map(c => c.arguments[0]), ['/api/theme', '/api/theme']);
  assert.equal(getState().theme.locale, 'zh-CN');
  assert.equal(getState().theme.sprite_enabled, false);
  assert.equal(getState().themeError, '');
});

test('shared switches send only the selected preference; minimal and commercial use inline emblems', async () => {
  const state = 'data:text/javascript,export const theme={sprite_enabled:true,sprite_model:"codex",sprite_mood:"idle"};export const useStore=f=>f({theme});';
  const { theme } = await import(state);
  const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
  const hooks = import.meta.resolve('preact/hooks');
  for (const commercial of [false, true]) {
    const types = commercial ? await moduleUrl('types.ts', {}, s => 'const __COMMERCIAL__ = true;\n' + s) : typesUrl;
    const { ThemeSwitches } = await import(await moduleUrl('views/TopbarTools.tsx', {
      ...jsx, 'preact/hooks': hooks, '../uiCore': await moduleUrl('uiCore.tsx', jsx),
      '../types': types, '../state': state, '../api': apiUrl, '../icons': await moduleUrl('icons.tsx', jsx),
      '../native': 'data:text/javascript,export const native=false,post=()=>{};',
      '../updatePreferences': await moduleUrl('updatePreferences.ts'),
    }, s => s.replace("import './update.css';", '')));
    const buttons = () => ThemeSwitches({ chooseTheme: patch => patch }).props.children.filter(Boolean);
    theme.sprite_enabled = true;
    await i18n.setLocale('en');
    assert.equal(buttons().length, commercial ? 1 : 2);
    assert.equal(buttons().at(-1).props.children, '中文');
    assert.deepEqual(buttons().at(-1).props.onClick(), { locale: 'zh-CN' });
    await i18n.setLocale('zh-CN');
    assert.equal(buttons().at(-1).props.children, 'EN');
    assert.deepEqual(buttons().at(-1).props.onClick(), { locale: 'en' });
    if (!commercial) {
      assert.deepEqual(buttons()[0].props.onClick(), { sprite_enabled: false });
      theme.sprite_enabled = false;
      assert.deepEqual(buttons()[0].props.onClick(), { sprite_enabled: true });
    }
    const deps = { ...jsx, './types': types, './state': state, './kit': hooks, 'preact/hooks': hooks };
    const art = await import(await moduleUrl('Art.tsx', deps));
    const hud = await moduleUrl('hud.tsx', jsx);
    const { Emblem } = await import(hud);
    const { Portrait } = await import(await moduleUrl('views/ThemeView.tsx', {
      ...jsx, '../types': types, '../hud': hud, 'preact/hooks': hooks,
    }, source => `import { useState } from 'preact/hooks'; import { Emblem } from '../hud';
      import { spriteFamily, spriteUrl } from '../types';
      ${source.slice(source.indexOf('function PortraitImage'), source.indexOf('export default function ThemeView'))}
      export { Portrait };`));
    for (const className of ['character', 'war-watermark']) {
      assert.equal(art.Art({ family: 'codex', className }).type, art.Emblem);
    }
    assert.equal(Portrait({ theme }).props.children.type, Emblem);
    theme.sprite_enabled = true;
    const preview = Portrait({ theme }).props.children;
    if (commercial) assert.equal(preview.type, Emblem);
    else assert.equal(preview.props.src, '/theme/sprites/gpt_smile.webp');
  }
});
