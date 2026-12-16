import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { apiUrl, moduleUrl } from './load.mjs';

const setupApi = await import(await moduleUrl('views/setupApi.ts', { '../api': apiUrl }));
const source = path => readFile(new URL('../src/' + path, import.meta.url), 'utf8');

test('Theme shows setup ahead of visuals; diagnostics, rescans, and mutations use JSON APIs', async t => {
  const theme = await source('views/ThemeView.tsx');
  const setup = await source('views/SetupPanel.tsx');
  assert.match(theme, /本机接入与系统配置/);
  assert.ok(theme.indexOf('<SetupPanel') < theme.indexOf('preset-grid'));
  assert.match(setup, /本机 Agent 接入与热重扫[\s\S]+await rescanSetup\(\)[\s\S]+await refreshMesh\(\)/);
  assert.match(setup, /自定义 ACP 与外部插件/);
  assert.match(await source('views/CommanderView.tsx'), /href="#theme">前往接入本机 Agent/);
  assert.deepEqual(setupApi.parseAcpCommand('"C:\\Program Files\\Agent\\app.exe" --acp --mode=test'), {
    command: 'C:\\Program Files\\Agent\\app.exe', args: ['--acp', '--mode=test'],
  });
  assert.throws(() => setupApi.parseAcpCommand('"unfinished'));
});

test('setup, host pairing and mobile toggles call the local API with the correct verbs and bodies', async t => {
  const oldLocation = globalThis.location;
  globalThis.location = { origin: 'http://127.0.0.1:12345' };
  t.after(() => { globalThis.location = oldLocation; });
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    calls.push([path, init.method ?? 'GET', init.body ? JSON.parse(init.body) : null]);
    if (init.method) assert.equal(init.headers.get('Content-Type'), 'application/json');
    assert.equal(init.credentials, 'same-origin');
    return Response.json({});
  });
  await setupApi.readSetup();
  await setupApi.rescanSetup();
  await setupApi.changeAcp({ action: 'remove', id: 'example' });
  await setupApi.changeExtDir('add', '/example');
  await setupApi.readHostNode();
  for (const action of ['enable', 'code', 'disable']) await setupApi.changeHostNode(action);
  await setupApi.changeMobileAccess(true);
  await setupApi.changeMobileAccess(false);
  assert.deepEqual(calls, [
    ['/api/setup/state', 'GET', null], ['/api/setup/rescan', 'POST', {}],
    ['/api/setup/custom-acp', 'POST', { action: 'remove', id: 'example' }],
    ['/api/setup/ext-dirs', 'POST', { action: 'add', path: '/example' }],
    ['/api/mesh/host-node', 'GET', null], ['/api/mesh/host-node/enable', 'POST', {}],
    ['/api/mesh/host-node/code', 'POST', {}], ['/api/mesh/host-node/disable', 'POST', {}],
    ['/api/onboarding/mobile-access', 'POST', { enabled: true }],
    ['/api/onboarding/mobile-access', 'POST', { enabled: false }],
  ]);
});

test('PairModal keeps both directions and countdown; QrModal only renders an actually reachable QR', async () => {
  const pair = await source('views/PairModal.tsx');
  assert.match(pair, /连其他电脑[\s\S]+让其他电脑连我/);
  assert.match(pair, /expires_in[\s\S]+setInterval[\s\S]+Ed25519 公钥指纹/);
  assert.match(pair, /update\('code'\)[\s\S]+update\('enable'\)[\s\S]+update\('disable'\)/);
  const qr = await source('views/QrModal.tsx');
  assert.match(qr, /mobileAccess\(true\)[\s\S]+一键开启手机 Tailscale 私网接入/);
  assert.match(qr, /mobileAccess\(false\)[\s\S]+关闭手机私网监听/);
  assert.match(qr, /!qr\.reachable_from_phone[\s\S]+连接同一 Tailscale 私网/);
  assert.match(qr, /qr\.reachable_from_phone && <div[\s\S]+<img src=/);
  for (const s of [pair, qr, await source('views/SetupPanel.tsx'), await source('views/theme.css')]) {
    assert.doesNotMatch(s, /border-left\s*:|border-inline-start\s*:|borderLeft\s*:/i);
  }
});
