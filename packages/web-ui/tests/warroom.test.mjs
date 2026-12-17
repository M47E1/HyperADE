import assert from 'node:assert/strict';
import test from 'node:test';
import { apiUrl, moduleUrl, typesUrl } from './load.mjs';

const { extensionAsset, requestExtension, readExtensions } = await import(apiUrl);
const { uploadTheme } = await import(await moduleUrl('preferencesApi.ts', { './api': apiUrl }));
const useStore = 'data:text/javascript,export const getState = () => ({});';
const preactUrl = import.meta.resolve('preact');
const hooksUrl = import.meta.resolve('preact/hooks');
const jsxUrl = import.meta.resolve('preact/jsx-runtime');
const types = await import(typesUrl);

test('topology is the default and legacy mesh alias; deep links and extension routes survive', () => {
  assert.deepEqual(types.tabs, ['topology', 'commander', 'drop', 'theme']);
  for (const hash of ['', '#mesh', '#unknown', '#topology']) assert.equal(types.tabFromHash(hash), 'topology');
  for (const hash of ['#commander', '#drop', '#theme', '#ext/hello-warroom/0']) assert.equal(types.tabFromHash(hash), hash.slice(1));
  assert.equal(types.tabFromHash('#ext/../0'), 'topology');
});

test('three palettes and per-theme wallpaper precedence; clearing falls back to global then grid', () => {
  const { dark, light, geek } = types.presets;
  assert.deepEqual([dark.bg, light.bg, geek.bg], ['#231c33', '#f3ecf0', '#142436']);
  const config = {
    preset: 'geek', wallpaper_url: '/theme-custom/global.webp',
    wallpapers: { geek: '/theme-custom/geek.png', dark: null },
  };
  assert.equal(types.wallpaperFor(config), '/theme-custom/geek.png');
  assert.equal(types.wallpaperFor(config, 'light'), '/theme-custom/global.webp');
  assert.equal(types.wallpaperFor(config, 'dark'), '/theme-custom/global.webp');
  assert.equal(types.wallpaperFor({ ...config, wallpaper_url: null }, 'dark'), null);
});

test('global and per-theme wallpaper uploads use the Wave 1A contract', async t => {
  globalThis.location = { origin: 'https://unit.test' };
  t.after(() => { delete globalThis.location; });
  const file = new File(['data'], 'wall.png', { type: 'image/png' });
  const kinds = [];
  t.mock.method(globalThis, 'fetch', async (path, request) => {
    assert.equal(path, '/api/theme/upload');
    assert.equal(request.body, file);
    kinds.push(request.headers.get('X-HyperADE-Theme-Kind'));
    return Response.json({ ok: true });
  });
  for (const kind of ['wallpaper', 'wallpaper_dark', 'wallpaper_light', 'wallpaper_geek']) await uploadTheme(kind, file);
  assert.deepEqual(kinds, ['wallpaper', 'wallpaper_dark', 'wallpaper_light', 'wallpaper_geek']);
});

test('extension asset paths are confined to their exact origin, ID, folder and type', () => {
  const base = '/api/ext-assets/demo/ui/';
  assert.equal(extensionAsset('demo', base + 'index.mjs', 'module'), base + 'index.mjs');
  assert.equal(extensionAsset('demo', base + 'a%20b.css', 'style'), base + 'a%20b.css');
  for (const url of ['https://unit.test' + base + 'index.js', '//unit.test' + base + 'index.js',
    '/api/ext-assets/demo2/ui/index.js', base + 'index.css', base + '../outside.js', base + '%2e%2E/outside.js',
    base + '%252e%252e/outside.js', base + 'nested%2Findex.js', base + 'bad%5Cindex.js',
    base + 'index.js?pick=x', base + 'index.js#x', base + 'index.js\n', base + 'bad%00.js']) {
    assert.equal(extensionAsset('demo', url, 'module'), undefined, url);
  }
});

test('ExtensionHost returns null without touching DOM or creating slots for empty manifests', async t => {
  const hosts = await import(await moduleUrl('extensions.tsx', {
    './api': apiUrl, './state': useStore, preact: preactUrl, 'preact/hooks': hooksUrl, 'preact/jsx-runtime': jsxUrl,
  }));
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'document');
  Object.defineProperty(globalThis, 'document', { configurable: true, get() { throw Error('Unexpected DOM access'); } });
  t.after(() => previous ? Object.defineProperty(globalThis, 'document', previous) : delete globalThis.document);
  assert.equal(hosts.ExtensionHost({ kind: 'patch_bay_item', extensions: [] }), null);
  assert.equal(hosts.ExtensionHost({ kind: 'patch_bay_item', extensions: [{ id: 'backend' }] }), null);
  const extensions = [{ id: 'demo', ui: { entry: '/api/ext-assets/demo/ui/index.js', slots: [
    { kind: 'patch_bay_item', id: 'later', order: 8 }, { kind: 'patch_bay_item', id: 'early', order: -2 },
    { kind: 'topology_node_card', node_scope: 'remote', position: 'before_agents' },
    { kind: 'topology_header_widget', node_scope: 'local' }, { kind: 'nav_tab', label: 'Sample' },
  ] } }];
  assert.deepEqual(hosts.extensionSlots(extensions, { kind: 'patch_bay_item' }).map(row => row.slot.id), ['early', 'later']);
  for (const [kind, local, position, expected] of [
    ['topology_node_card', false, 'before_agents', 1], ['topology_node_card', true, 'before_agents', 0],
    ['topology_node_card', false, 'after_agents', 0], ['topology_header_widget', true, undefined, 1],
    ['topology_header_widget', false, undefined, 0], ['nav_tab', undefined, undefined, 1],
  ]) assert.equal(hosts.extensionSlots(extensions, { kind, local, position }).length, expected);
  assert.equal(hosts.ExtensionHost({ kind: 'patch_bay_item', extensions: [{ ...extensions[0],
    ui: { ...extensions[0].ui, style: '/api/ext-assets/other/ui/index.css' } }] }), null);
});

test('extension API listing and scoped fetches keep requests on their dedicated routes', async t => {
  globalThis.location = { origin: 'https://unit.test' };
  t.after(() => { delete globalThis.location; });
  const paths = [];
  t.mock.method(globalThis, 'fetch', async (path, request) => {
    assert.equal(request.credentials, 'same-origin');
    paths.push(path);
    return Response.json([]);
  });
  assert.deepEqual(await readExtensions(), []);
  await requestExtension('demo', 'ping?q=hello there');
  await requestExtension('demo', 'info', {}, 'node-a');
  assert.throws(() => requestExtension('demo', '../other/ping'));
  assert.throws(() => requestExtension('demo', 'ping', {}, '../n'));
  assert.deepEqual(paths, ['/api/extensions', '/api/ext/demo/ping?q=hello+there', '/api/nodes/node-a/ext/demo/info']);
});

test('standard sprites use all seven families; commercial mode suppresses URLs even if the hub enables them', async () => {
  const commercial = await import(await moduleUrl('types.ts', {}, source => 'const __COMMERCIAL__ = true;\n' + source));
  assert.equal(types.commercial, false);
  assert.equal(commercial.commercial, true);
  assert.equal(types.spriteUrl(false, 'codex', 'smile'), undefined);
  for (const id of types.spriteModels) {
    for (const mood of ['smile', 'focus', 'happy', 'full']) {
      assert.match(types.spriteUrl(true, id, mood), /\.webp$/);
      assert.equal(commercial.spriteUrl(true, id, mood), undefined);
    }
  }
  assert.equal(new Set(types.spriteModels.map(id => types.spriteFamily(id)[0])).size, 7);
  assert.equal(types.spriteUrl(true, 'custom', 'smile'), '/theme/sprites/glm_smile.webp');
});
