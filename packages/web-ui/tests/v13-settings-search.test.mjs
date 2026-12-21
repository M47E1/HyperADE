import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { moduleUrl } from './load.mjs';

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const { SETTINGS_SEARCH_INDEX, searchSettings } = await import(await moduleUrl('views/settingsSearch.ts', {
  '../i18n/settings/en': await moduleUrl('i18n/settings/en.ts'),
  '../i18n/settings/zh-CN': await moduleUrl('i18n/settings/zh-CN.ts'),
}));

test('SETTINGS_SEARCH_INDEX covers 22 real items across all 5 sections and every targetId exists in ThemeView', async () => {
  assert.equal(SETTINGS_SEARCH_INDEX.length, 22);
  const sections = new Set(SETTINGS_SEARCH_INDEX.map(item => item.section));
  assert.deepEqual([...sections].sort(), ['agents', 'appearance', 'compute', 'extensions', 'general']);

  const byId = new Map(SETTINGS_SEARCH_INDEX.map(item => [item.id, item]));
  assert.equal(byId.get('pair-hosts')?.section, 'compute');
  assert.equal(byId.get('pair-hosts')?.targetId, 'pair-hosts');
  assert.equal(byId.get('qr-access')?.section, 'compute');
  assert.equal(byId.get('qr-access')?.targetId, 'qr-access');
  assert.equal(byId.get('ssh-hosts')?.section, 'compute');
  assert.equal(byId.get('ssh-hosts')?.targetId, 'ssh-hosts');
  assert.equal(byId.get('onboarding')?.section, 'general');
  assert.equal(byId.get('onboarding')?.targetId, 'onboarding');

  const ids = new Set();
  for (const item of SETTINGS_SEARCH_INDEX) {
    assert.ok(item.id && !ids.has(item.id), `duplicate or empty id: ${item.id}`);
    ids.add(item.id);
    assert.ok(item.title['zh-CN'] && item.title.en, `missing bilingual title for ${item.id}`);
    assert.ok(item.desc['zh-CN'] && item.desc.en, `missing bilingual desc for ${item.id}`);
    assert.ok(item.keywords.length > 0, `missing keywords for ${item.id}`);
  }

  const themeView = await read('views/ThemeView.tsx');
  const anchors = new Set([...themeView.matchAll(/data-setting-id="([^"]+)"/g)].map(m => m[1]));
  for (const item of SETTINGS_SEARCH_INDEX) {
    assert.ok(anchors.has(item.targetId), `missing data-setting-id="${item.targetId}" in ThemeView.tsx`);
  }
});

test('searchSettings matches bilingual aliases accurately and handles empty/invalid queries safely', () => {
  const cases = [
    ['Tailscale', 'pair-hosts'],
    ['代理', 'pair-hosts'],
    ['proxy', 'pair-hosts'],
    ['飞书', 'notify'],
    ['Feishu', 'notify'],
    ['Telegram', 'notify'],
    ['Webhook', 'notify'],
    ['Web Push', 'notify'],
    ['SSH', 'ssh-hosts'],
    ['Colab', 'compute-colab'],
    ['Codex', 'agents-rescan'],
    ['Claude', 'agents-rescan'],
    ['Agy', 'agents-rescan'],
    ['ACP', 'agents-acp'],
    ['壁纸', 'appearance-images'],
    ['wallpaper', 'appearance-images'],
    ['立绘', 'appearance-sprites'],
    ['sprite', 'appearance-sprites'],
    ['MCP', 'mcp'],
    ['快捷键', 'composer-stt'],
    ['更新', 'updates'],
    ['扫码', 'qr-access'],
    ['配对', 'pair-hosts'],
    ['算力', 'compute-colab'],
    ['GPU', 'compute-colab'],
    ['扩展', 'extensions-hub'],
    ['插件', 'extensions-dirs'],
    ['语言', 'language'],
    ['启动页', 'start-tab'],
    ['开机自启', 'desktop-prefs'],
    ['托盘', 'desktop-prefs'],
    ['节点图标', 'appearance-images'],
    ['主题', 'appearance-presets'],
    ['引导', 'onboarding'],
  ];

  for (const [query, expectedId] of cases) {
    const hits = searchSettings(query, 'zh-CN');
    assert.ok(hits.some(hit => hit.id === expectedId), `query "${query}" should match "${expectedId}"`);
  }

  const multi = searchSettings('飞书 通知', 'zh-CN');
  assert.equal(multi[0]?.id, 'notify');
  const english = searchSettings('wallpaper icon', 'en');
  assert.equal(english[0]?.id, 'appearance-images');

  assert.deepEqual(searchSettings(''), []);
  assert.deepEqual(searchSettings('   \t\n  '), []);
  assert.deepEqual(searchSettings('__no_such_setting_xyz__'), []);
});

test('TopbarTools listens for and cleans up hyperade:open-update', async () => {
  const source = await read('views/TopbarTools.tsx');
  assert.match(source, /window\.addEventListener\('hyperade:open-update',\s*openUpdate\)/);
  assert.match(source, /window\.removeEventListener\('hyperade:open-update',\s*openUpdate\)/);
  assert.match(source, /const openUpdate = \(\) => \{\s*setOpen\(true\);\s*void check\(\);\s*\};/);
});

test('theme.css uses 760px single-column rows, iOS switches, rounded previews, and zero left accent borders', async () => {
  const css = await read('views/theme.css');
  assert.match(css, /--settings-panel-radius:\s*8px;/);
  assert.match(css, /--settings-ctrl-radius:\s*6px;/);
  assert.match(css, /:root\[data-theme=geek\]\s*\.theme-page[\s\S]*--settings-panel-radius:\s*6px;[\s\S]*--settings-ctrl-radius:\s*4px;/);
  assert.match(css, /\.theme-page\s+\.panel[\s\S]*clip-path:\s*none;/);
  assert.match(css, /\.settings-content[\s\S]*max-width:\s*760px;/);
  assert.match(css, /\.theme-page\s+input\.ios-switch[\s\S]*border-radius:\s*999px;[\s\S]*clip-path:\s*none;/);
  assert.match(css, /\.theme-page\s+input\.ios-switch::after/);
  assert.match(css, /\.swatch\s*\{[\s\S]*clip-path:\s*none;[\s\S]*border-radius:\s*var\(--settings-ctrl-radius,\s*6px\);/);
  assert.match(css, /\.wallpaper-preview\s*\{[\s\S]*clip-path:\s*none;[\s\S]*border-radius:\s*var\(--settings-ctrl-radius,\s*6px\);/);
  assert.match(css, /\.sprite-preview\s*\{[\s\S]*clip-path:\s*none;[\s\S]*border-radius:\s*var\(--settings-ctrl-radius,\s*6px\);/);
  assert.doesNotMatch(css, /clip-path:\s*var\(--chamfer-/);
  assert.doesNotMatch(css, /\.settings-quick-tasks\b|\.quick-task-btn\b/);
  assert.match(css, /\.setting-target-flash/);
  assert.match(css, /@keyframes setting-target-pulse/);
  assert.doesNotMatch(css, /border-?(?:left|inline-?start)|\bborder-l\b|box-?shadow[^;{}]*inset\s+[1-9]\d*px\s+0/i);
});

test('ThemeView removes quick tasks, uses live search, in-app LicenseModal, and preserves guards', async () => {
  const source = await read('views/ThemeView.tsx');
  assert.doesNotMatch(source, /settings-quick-tasks|quickTasks/);
  assert.doesNotMatch(source, /<a\s+href="\/theme\/sprites\/LICENSE\.md"/);
  assert.match(source, /lazy\(\(\) => import\('\.\/LicenseModal'\)\)/);
  assert.match(source, /setLicenseOpen\(true\)/);
  assert.match(source, /\['general', t\('navGeneral'\)\][\s\S]*\['appearance', t\('navAppearance'\)\][\s\S]*\['compute', t\('navCompute'\)\][\s\S]*\['agents', t\('navAgents'\)\][\s\S]*\['extensions', t\('navExtensions'\)\]/);
  assert.match(source, /hyperade:open-update/);
  assert.match(source, /if \(pendingTarget\.current\) return;/);
  assert.match(source, /active\.tagName === 'INPUT' \|\| active\.tagName === 'TEXTAREA' \|\| active\.tagName === 'SELECT' \|\| active\.isContentEditable/);
  assert.match(source, /scrollIntoView\(\{\s*block:\s*'center',\s*behavior:\s*'smooth'\s*\}\)/);
  assert.doesNotMatch(source, /dangerouslySetInnerHTML/);
  assert.doesNotMatch(source, /border-?(?:left|inline-?start)|\bborder-l\b|box-?shadow[^;{}]*inset\s+[1-9]\d*px\s+0/i);
});

test('LicenseModal decodes UTF-8 safely, blocks non-https links, and parses real LICENSE.md without HTML sinks', async () => {
  const source = await read('views/LicenseModal.tsx');
  assert.match(source, /new TextDecoder\('utf-8'\)/);
  assert.doesNotMatch(source, /dangerouslySetInnerHTML|innerHTML/);
  assert.match(source, /target="_blank"\s+rel="noreferrer noopener"/);

  const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
  const mod = await import(await moduleUrl('views/LicenseModal.tsx', {
    'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
    'preact/hooks': import.meta.resolve('preact/hooks'),
    '../ui': data('export const Modal = "Modal", Notice = "Notice";'),
  }));

  assert.equal(mod.isSafeHttpsUrl('https://creativecommons.org/licenses/by-nc-sa/4.0/'), true);
  assert.equal(mod.isSafeHttpsUrl('http://example.com'), false);
  assert.equal(mod.isSafeHttpsUrl('javascript:alert(1)'), false);
  assert.equal(mod.isSafeHttpsUrl('data:text/html,<script>alert(1)</script>'), false);
  assert.equal(mod.isSafeHttpsUrl('/relative/path'), false);

  const walk = v => Array.isArray(v) ? v.flatMap(walk) : v?.props ? [v, ...walk(v.props.children)] : [];
  const sample = mod.LicenseMarkdown({
    markdown: '# Title\n\n- [Safe](https://example.com/ok) and [Bad](javascript:alert(1)) and [Http](http://insecure.test)\n',
  });
  const anchors = walk(sample).filter(n => n.type === 'a');
  assert.equal(anchors.length, 1);
  assert.equal(anchors[0].props.href, 'https://example.com/ok');
  assert.equal(anchors[0].props.target, '_blank');
  assert.equal(anchors[0].props.rel, 'noreferrer noopener');

  const realLicense = await readFile(new URL('../public/theme/sprites/LICENSE.md', import.meta.url), 'utf8');
  const blocks = mod.parseMarkdownBlocks(realLicense);
  assert.ok(blocks.some(b => b.kind === 'h1'));
  assert.ok(blocks.some(b => b.kind === 'h2'));
  assert.ok(blocks.some(b => b.kind === 'ul'));
  const table = blocks.find(b => b.kind === 'table');
  assert.ok(table && table.headers.length === 5 && table.rows.length === 7);
});

test('ThemeView live search filters out environment-hidden entries so non-desktop tray or read-only STT never render empty bodies', async ctx => {
  const { h, render } = await import('preact');
  const { act } = await import('preact/test-utils');
  const { apiUrl, i18n, routeApiUrl, typesUrl } = await import('./load.mjs');
  await i18n.withScope('settings', Promise.resolve());
  await i18n.setLocale('zh-CN');
  const { t } = i18n;
  const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
  const stub = (names, code = '') => data(names.split(' ').map(name => "export const " + name + "='" + name + "';").join('') + code);
  const stateUrl = data(`
    export const state = {
      nodes: [], theme: {}, epoch: 1, demo: false, switching: false, hubOffline: false,
      mesh: { local_setup: true, can_check_update: true }, native: false,
    };
    export const useStore = f => f(state), getState = () => state, mutateTheme = (_, fn) => fn();
  `);
  const { state } = await import(stateUrl);
  const ui = stub('Notice Modal PageHeading NodeIcon', 'export const themeAsset = () => "";');
  const searchUrl = await moduleUrl('views/settingsSearch.ts', {
    '../i18n/settings/en': await moduleUrl('i18n/settings/en.ts'),
    '../i18n/settings/zh-CN': await moduleUrl('i18n/settings/zh-CN.ts'),
  });
  const { default: ThemeView } = await import(await moduleUrl('views/ThemeView.tsx', {
    'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
    'preact/hooks': import.meta.resolve('preact/hooks'),
    'preact/compat': import.meta.resolve('preact/compat'),
    '../api': apiUrl, '../routeApi': routeApiUrl, '../types': typesUrl, '../state': stateUrl, '../ui': ui,
    '../native': data(`import { state } from '${stateUrl}'; export const isNative = () => Boolean(state.native);`),
    '../openIcons': stub('CheckIcon Files Search UploadIcon'),
    '../IconsExtra': stub('Smartphone'),
    '../hud': stub('Emblem'),
    './SetupPanel': stub('SetupPanel'),
    './NotifyPanel': stub('NotifyPanel'),
    './DesktopPreferences': stub('ComposerSettings DesktopPreferences'),
    './settingsSearch': searchUrl,
    '../updatePreferences': data('export const autoCheckUpdates = () => false, saveAutoCheckUpdates = () => true;'),
  }, src => src.replace(/import '[^']+\.css';/g, '')));

  const orig = { window: globalThis.window, document: globalThis.document, location: globalThis.location };
  globalThis.window = new EventTarget();
  globalThis.document = new EventTarget();
  globalThis.location = new URL('https://unit.test/#settings');
  const root = {};
  ctx.after(() => {
    act(() => render(null, root));
    Object.assign(globalThis, orig);
  });

  let tree;
  function Probe() { tree = ThemeView({}); return null; }
  const show = () => { act(() => render(h(Probe), root)); return tree; };
  const flat = v => Array.isArray(v) ? v.flatMap(flat) : v?.props ? [v, ...flat(v.props.children)] : [];
  const text = v => Array.isArray(v) ? v.map(text).join('') : v?.props ? text(v.props.children) : typeof v === 'string' ? v : '';
  const type = value => act(() => {
    const input = flat(show()).find(n => n.type === 'input' && n.props?.type === 'search');
    (input.props.onInput ?? input.props.oninput)({ currentTarget: { value } });
  });

  // Non-desktop searching 'tray': must show empty state, never "找到 1 项" with blank body
  state.native = false;
  type('tray');
  assert.ok(text(show()).includes(t('settingsSearchEmpty')));
  assert.ok(!flat(show()).some(n => n.props?.class?.includes?.('settings-search-bar')));
  assert.ok(!flat(show()).some(n => n.props?.['data-setting-id'] === 'desktop'));

  // Non-local (canAdd = false) searching 'STT': must not render empty advanced <details>
  state.mesh = { local_setup: false, can_check_update: false };
  type('STT');
  assert.ok(text(show()).includes(t('settingsSearchEmpty')));
  assert.ok(!flat(show()).some(n => n.type === 'details' && n.props?.class === 'settings-advanced'));

  // Native desktop searching 'tray': matches and renders DesktopPreferences
  state.native = true;
  type('tray');
  assert.ok(flat(show()).some(n => n.props?.['data-setting-id'] === 'desktop'));
  assert.ok(flat(show()).some(n => n.type === 'DesktopPreferences'));
});
