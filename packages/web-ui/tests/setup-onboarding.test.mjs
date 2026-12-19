import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { apiUrl, i18n, moduleUrl, typesUrl } from './load.mjs';

const setupApi = await import(await moduleUrl('views/setupApi.ts', { '../api': apiUrl }));
const source = path => readFile(new URL('../src/' + path, import.meta.url), 'utf8');

test('settings split setup and visuals without losing diagnostics, rescans, or mutations', async () => {
  const theme = await source('views/ThemeView.tsx');
  const setup = await source('views/SetupPanel.tsx');
  for (const [key, title] of Object.entries({ general: '常规与系统', agentSettings: 'Agent 与 ACP', computeSettings: '算力与外设',
    extensionSettings: '扩展与插件', appearance: '外观与主题' })) {
    assert.ok(theme.includes("t('" + key + "')"));
    assert.equal(i18n.t(key), title);
  }
  assert.match(theme, /section === 'agents' && \(localSetup \|\| demo\s*\? <SetupPanel[^>]*section="agents"/);
  assert.match(theme, /section === 'appearance'[\s\S]+preset-grid/);
  assert.match(theme, /section === 'extensions' && <>\s*\{\(localSetup \|\| demo\) && <SetupPanel[^>]*section="extensions"/);
  assert.match(theme, /section === 'compute'[\s\S]+onClick=\{onAddCompute\}[\s\S]+onClick=\{onAddPeripheral\}[\s\S]+!computeNodes.length/);
  assert.match(setup, /t\('setupAgents'\)[\s\S]+await rescanSetup\(\)[\s\S]+await refreshMesh\(\)/);
  assert.match(setup, /t\('customAcp'\)[\s\S]+changeAcp\([\s\S]+t\('pluginDirs'\)[\s\S]+updateDir\('add', path.trim\(\)\)/);
  assert.match(setup, /installed\.map\(renderDiagnostic\)[\s\S]+<details class="setup-other-agents">[\s\S]+t\('otherAgents', \{ count: others.length \}\)[\s\S]+others\.map\(renderDiagnostic\)/);
  assert.match(theme, /item\.kind === 'ephemeral' && item\.capabilities\?\.compute === true &&[\s\S]+t\('bind'\)/);
  assert.match(await source('views/CommanderView.tsx'), /href="#settings\/agents">\{t\('setupLocal'\)\}/);
  assert.equal(i18n.t('setupLocal'), '前往接入本机 Agent');
  assert.deepEqual(setupApi.parseAcpCommand('"C:\\Program Files\\Agent\\app.exe" --acp --mode=test'), {
    command: 'C:\\Program Files\\Agent\\app.exe', args: ['--acp', '--mode=test'],
  });
  assert.throws(() => setupApi.parseAcpCommand('"unfinished'));
});

test('new and legacy hash routes open the right settings section; first-run persistence tolerates blocked storage', async t => {
  const { tabFromHash, settingsSectionFromHash } = await import(typesUrl);
  for (const [hash, section] of [
    ['#theme', 'appearance'], ['#settings', 'general'], ['#settings/unknown', 'general'],
    ...['general', 'agents', 'compute', 'extensions', 'appearance'].map(section => ['#settings/' + section, section]),
  ]) {
    assert.equal(tabFromHash(hash), 'theme');
    assert.equal(settingsSectionFromHash(hash), section);
  }
  const { hasCompletedOnboarding, markOnboardingCompleted, ONBOARDING_STORAGE_KEY } = await import(await moduleUrl('onboarding.ts'));
  const data = new Map();
  const before = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  t.after(() => {
    if (before) Object.defineProperty(globalThis, 'localStorage', before);
    else delete globalThis.localStorage;
  });
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => data.get(key), setItem: (key, value) => data.set(key, value),
  } });
  assert.equal(ONBOARDING_STORAGE_KEY, 'hyperade-onboarded-v1');
  assert.equal(hasCompletedOnboarding(), false);
  markOnboardingCompleted();
  assert.equal(data.get(ONBOARDING_STORAGE_KEY), '1');
  assert.equal(hasCompletedOnboarding(), true);
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, get() { throw new Error('blocked'); } });
  assert.equal(hasCompletedOnboarding(), false);
  assert.doesNotThrow(markOnboardingCompleted);
  const app = await source('App.tsx');
  assert.match(app, /state\.mesh\?\.local_setup === true[\s\S]+const canAdd = ready && localSetup && !demo && !switching/);
  assert.match(app, /\{canAdd && <div class="add-menu-wrap"/);
  assert.match(app, /const OnboardingModal = lazy\(\(\) => withScope\('modals', import\('\.\/views\/OnboardingModal'\)\)\)/);
  assert.match(app, /canAdd && <>\s*\{!onboarded && <OnboardingModal/);
  assert.match(app, /\(event.ctrlKey \|\| event.metaKey\)[\s\S]+event.key === ','[\s\S]+openSettings\(\)/);
  assert.match(app, /onAddPeripheral: openExtensionSetup[\s\S]+\[t\('addPlugin'\), setupActions.onAddPeripheral\]/);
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
  assert.match(pair, /role="tablist"[\s\S]+role="tab"[\s\S]+t\('joinPeer'\)[\s\S]+role=\{localSetup \? 'tabpanel'/);
  assert.match(pair, /\[mutual, setMutual\] = useState\(true\)/);
  assert.match(pair, /pairPeer\(\{ code, tailscale_ip: peer\.ip, port: peer\.port, mutual: localSetup && mutual \}\)/);
  assert.match(pair, /checked=\{mutual\}[^>]*[\s\S]+t\('mutual'\)/);
  assert.match(pair, /expires_in[\s\S]+setInterval[\s\S]+t\('codeExpired'\)[\s\S]+t\('fingerprint'\)/);
  assert.equal(i18n.t('mutual'), '双向互控（配对后两台电脑自动互通）');
  assert.match(i18n.t('fingerprint'), /Ed25519 公钥指纹/);
  assert.match(pair, /peer\.challenge_id === attempt\.current/);
  assert.match(pair, /receipt\.challenge_id === attempt\.current/);
  assert.doesNotMatch(pair, /baseline\.ids/);
  assert.match(pair, /update\('code'\)[\s\S]+update\('enable'\)[\s\S]+update\('disable'\)/);
  const qr = await source('views/QrModal.tsx');
  assert.match(qr, /mobileAccess\(true\)[\s\S]+t\('mobileOn'\)/);
  assert.match(qr, /mobileAccess\(false\)[\s\S]+t\('mobileOff'\)/);
  assert.match(qr, /!qr\.reachable_from_phone[\s\S]+t\('unreachable'\)/);
  assert.match(i18n.t('unreachable'), /连接同一 Tailscale 私网/);
  assert.match(qr, /qr\.reachable_from_phone && <div[\s\S]+<img src=/);
  for (const s of [pair, qr, await source('views/SetupPanel.tsx'), await source('views/theme.css'),
    await source('views/OnboardingModal.tsx'), await source('views/onboarding.css'), await source('views/ThemeView.tsx'),
    await source('shellActions.css'), await source('views/pair.css'), await source('views/hubConnection.css')]) {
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
    '../openIcons': dataModule('export const Copy = () => {}, RefreshCw = () => {};'),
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
  assert.match(await source('views/TopologyView.tsx'), /lazy\(\(\) => withScope\('modals', import\('\.\/QrModal'\)\)\)/);
});
