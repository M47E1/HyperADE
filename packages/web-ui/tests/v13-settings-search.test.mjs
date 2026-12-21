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

test('theme.css tightens radii, defines target flash, and has zero left accent borders', async () => {
  const css = await read('views/theme.css');
  assert.match(css, /--settings-panel-radius:\s*8px;/);
  assert.match(css, /--settings-ctrl-radius:\s*6px;/);
  assert.match(css, /:root\[data-theme=geek\]\s*\.theme-page[\s\S]*--settings-panel-radius:\s*6px;[\s\S]*--settings-ctrl-radius:\s*4px;/);
  assert.match(css, /\.theme-page\s+\.panel[\s\S]*clip-path:\s*none;/);
  assert.match(css, /\.setting-target-flash/);
  assert.match(css, /@keyframes setting-target-pulse/);
  assert.doesNotMatch(css, /border-?(?:left|inline-?start)|\bborder-l\b|box-?shadow[^;{}]*inset\s+[1-9]\d*px\s+0/i);
});

test('ThemeView wires 6 quick tasks, slash focus guard, and pendingTarget scroll guard', async () => {
  const source = await read('views/ThemeView.tsx');
  assert.match(source, /hyperade:open-update/);
  assert.match(source, /if \(pendingTarget\.current\) return;/);
  assert.match(source, /active\.tagName === 'INPUT' \|\| active\.tagName === 'TEXTAREA' \|\| active\.tagName === 'SELECT' \|\| active\.isContentEditable/);
  assert.match(source, /scrollIntoView\(\{\s*block:\s*'center',\s*behavior:\s*'smooth'\s*\}\)/);
  assert.doesNotMatch(source, /border-?(?:left|inline-?start)|\bborder-l\b|box-?shadow[^;{}]*inset\s+[1-9]\d*px\s+0/i);
});
