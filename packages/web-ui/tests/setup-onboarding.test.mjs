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
  assert.match(pair, />连接设备<\/button>[\s\S]+>生成配对码<\/button>/);
  assert.match(pair, /\[mutual, setMutual\] = useState\(true\)/);
  assert.match(pair, /pairPeer\(\{ code, tailscale_ip: peer\.ip, port: peer\.port, mutual \}\)/);
  assert.match(pair, /checked=\{mutual\}[^>]*[\s\S]+双向互控（配对后两台电脑自动互通）/);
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

test('Cloudflare onboarding uses local JSON routes with exact request methods and bodies', async t => {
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
  const fields = { hostname: 'mobile.example.com', port: 18091, issuer: 'https://team.cloudflareaccess.com',
    aud: 'fixture', owner_email: 'owner@example.com' };
  await setupApi.readCloudflare();
  await setupApi.saveCloudflare({ ...fields, token: 'synthetic', start: true });
  await setupApi.saveCloudflare({ ...fields, start: false });
  await setupApi.toggleCloudflare(true);
  await setupApi.toggleCloudflare(false);
  await setupApi.rescanCloudflare();
  const base = '/api/onboarding/cloudflare';
  assert.deepEqual(calls, [
    [base, 'GET', null], [base + '/config', 'POST', { ...fields, token: 'synthetic', start: true }],
    [base + '/config', 'POST', { ...fields, start: false }], [base + '/toggle', 'POST', { enabled: true }],
    [base + '/toggle', 'POST', { enabled: false }], [base + '/rescan', 'POST', {}],
  ]);
});

test('QR modal defaults to Cloudflare, switches tabs, and opens the offline five-step tutorial', async t => {
  const dataModule = code => `data:text/javascript;base64,${Buffer.from(code).toString('base64')}`;
  const modal = await moduleUrl('views/QrModal.tsx', {
    'preact/hooks': dataModule('export const useState = value => globalThis.qrHarness.useState(value), useEffect = () => {};'),
    'preact/jsx-runtime': dataModule('export const jsx = (type, props) => ({type, props}), jsxs = jsx, Fragment = "fragment";'),
    '../api': apiUrl,
    '../icons': dataModule('export const Copy = () => {};'),
    '../IconsExtra': dataModule('export const RefreshCw = () => {};'),
    '../ui': dataModule('export const Modal = "modal", Notice = "notice";'),
    './setupApi': await moduleUrl('views/setupApi.ts', { '../api': apiUrl }),
  });
  const prev = globalThis.location;
  globalThis.location = { hostname: 'localhost' };
  t.after(() => { globalThis.location = prev; delete globalThis.qrHarness; });
  let fiber, position;
  globalThis.qrHarness = { useState(value) {
    const i = position++;
    if (!(i in fiber)) fiber[i] = value;
    const state = fiber;
    return [state[i], next => { state[i] = typeof next === 'function' ? next(state[i]) : next; }];
  } };
  function render(state, component, props) {
    fiber = state; position = 0;
    return component(props);
  }
  function walk(value) {
    if (Array.isArray(value)) return value.flatMap(walk);
    return value?.props ? [value, ...walk(value.props.children)] : [];
  }
  const { default: QrModal, cloudflareQr } = await import(modal);
  const parent = [], child = [], props = { close() {} };
  function click(tree, label) {
    const button = walk(tree).find(n => n.type === 'button' && n.props.children === label);
    assert.ok(button, label);
    button.props.onClick();
  }
  const initial = render(parent, QrModal, props);
  assert.equal(walk(initial).find(n => n.type === 'button' && n.props['aria-pressed']).props.children, 'Cloudflare 公网入口');
  const cfPanel = walk(initial).find(n => n.type.name === 'CloudflarePanel');
  assert.ok(cfPanel);
  const panel = () => render(child, cfPanel.type, cfPanel.props);
  assert.equal(walk(panel()).filter(n => n.type === 'li').length, 0);
  click(panel(), '配置教程');
  assert.equal(walk(panel()).filter(n => n.type === 'li').length, 5);
  assert.ok(walk(panel()).some(n => n.type === 'code' && n.props.children === 'brew install cloudflared'));
  click(panel(), '配置教程');
  assert.equal(walk(panel()).filter(n => n.type === 'li').length, 0);
  click(initial, 'Tailscale / 纯内网');
  assert.ok(walk(render(parent, QrModal, props)).some(n => n.type.name === 'TailscalePanel'));
  const qr = { url: 'https://mobile.example.com/', svg: '<svg/>' };
  const configured = { config: { enabled: true }, listener_running: true, demo_mode: false, ...qr };
  assert.deepEqual(cloudflareQr(configured), qr);
  assert.equal(cloudflareQr({ ...configured, listener_running: false }), undefined);
  assert.equal(cloudflareQr({ ...configured, config: { enabled: false } }), undefined);
  assert.equal(cloudflareQr({ ...configured, demo_mode: true }), undefined);
  assert.equal(cloudflareQr({ ...configured, svg: undefined }), undefined);
  assert.match(await source('views/TopologyView.tsx'), /lazy\(\(\) => import\('\.\/QrModal'\)\)/);
});
