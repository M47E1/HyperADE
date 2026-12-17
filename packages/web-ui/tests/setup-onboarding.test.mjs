import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { apiUrl, i18nUrl, moduleUrl, scopeUrls, typesUrl } from './load.mjs';

const setupApi = await import(await moduleUrl('views/setupApi.ts', { '../api': apiUrl }));
const source = path => readFile(new URL('../src/' + path, import.meta.url), 'utf8');

test('settings split setup and visuals without losing diagnostics, rescans, or mutations', async () => {
  const theme = await source('views/ThemeView.tsx');
  const setup = await source('views/SetupPanel.tsx');
  for (const title of ['tabGeneral', 'tabAgents', 'tabCompute', 'tabExtensions', 'tabAppearance'].map(key => `tx('settings.${key}')`)) assert.ok(theme.includes(title));
  assert.match(theme, /section === 'agents' && \(localSetup \|\| demo\s*\? <SetupPanel[^>]*section="agents"/);
  assert.match(theme, /section === 'appearance'[\s\S]+preset-grid/);
  assert.match(theme, /section === 'extensions' && <>\s*\{\(localSetup \|\| demo\) && <SetupPanel[^>]*section="extensions"/);
  assert.match(theme, /section === 'compute'[\s\S]+onClick=\{onAddCompute\}[\s\S]+onClick=\{onAddPeripheral\}[\s\S]+!computeNodes.length/);
  assert.match(setup, /setup\.localAgentsTitle[\s\S]+await rescanSetup\(\)[\s\S]+await refreshMesh\(\)/);
  assert.match(setup, /setup\.customAcpTitle[\s\S]+changeAcp\([\s\S]+setup\.pluginDirsTitle[\s\S]+updateDir\('add', path.trim\(\)\)/);
  assert.match(setup, /installed\.map\(renderDiagnostic\)[\s\S]+<details class="setup-other-agents">[\s\S]+setup\.otherSupportedAgents[\s\S]+others\.map\(renderDiagnostic\)/);
  assert.match(theme, /item\.kind === 'ephemeral' && item\.capabilities\?\.compute === true &&[\s\S]+settings\.proxyOrBind/);
  assert.match(await source('views/CommanderView.tsx'), /href="#settings\/agents">{tx\('cmd\.onboardingAgentsLink'\)/);
  assert.deepEqual(setupApi.parseAcpCommand('"C:\\Program Files\\Agent\\app.exe" --acp --mode=test'), {
    command: 'C:\\Program Files\\Agent\\app.exe', args: ['--acp', '--mode=test'],
  });
  assert.throws(() => setupApi.parseAcpCommand('"unfinished'));
});

test('topbar and onboarding hide Minimal in commercial builds and save each quick preference by epoch', async () => {
  const [topbar, onboarding, quickPrefs] = await Promise.all([
    source('views/TopbarTools.tsx'), source('views/OnboardingModal.tsx'), source('views/quickPrefs.ts'),
  ]);
  assert.match(quickPrefs, /await mutateTheme\(epoch, \(\) => writeTheme\(patch\)\)/);
  for (const view of [topbar, onboarding]) {
    assert.match(view, /\buseQuickPreferences\(/);
    assert.match(view, /\{!commercial && <button[^>]*aria-pressed=\{!theme\.sprite_enabled\}[\s\S]*?changePreference\(\{ sprite_enabled: !theme\.sprite_enabled \}\)/);
  }
  assert.match(topbar, /const isZh = useLocale\(\) === 'zh-CN'/);
  assert.match(topbar, /const languageBadge = t\('settings\.languageBadge'\)/);
  assert.match(topbar, /aria-label=\{`\$\{languageBadge\} — \$\{languageLabel\}`\}[\s\S]*?changePreference\(\{ locale: isZh \? 'en' : 'zh-CN' \}\)[\s\S]*?\{languageBadge\}\s*<\/button>/);
  assert.match(onboarding, /const locale = useLocale\(\)/);
  assert.match(onboarding, /step === 0 &&[\s\S]+?onboarding-quickbar[\s\S]+?\['en', 'zh-CN'\][\s\S]+?aria-pressed=\{locale === option\}[\s\S]+?changePreference\(\{ locale: option \}\)[\s\S]+?class="onboarding-agents"/);
});

test('quick preference writes cannot run before GET /api/theme is ready', async ctx => {
  const stub = code => `data:text/javascript,${encodeURIComponent(code)}`;
  const fixture = { loaded: false, writes: [], epoch: 7 };
  globalThis.quickPrefsFixture = fixture;
  ctx.after(() => { delete globalThis.quickPrefsFixture; });
  const { useQuickPreferences } = await import(await moduleUrl('views/quickPrefs.ts', {
    'preact/hooks': stub('export const useState = value => [value, () => {}];'),
    '../api': stub('export const errorText = String, writeTheme = patch => globalThis.quickPrefsFixture.writes.push(patch);'),
    '../state': stub(`export const getState = () => ({themeLoaded: globalThis.quickPrefsFixture.loaded, epoch: 7});
      export const useStore = select => select(getState());
      export const mutateTheme = (epoch, write) => { globalThis.quickPrefsFixture.epoch = epoch; return write(); };`),
  }));
  const { changePreference } = useQuickPreferences();
  await changePreference({ sprite_enabled: false });
  assert.deepEqual(fixture.writes, []);
  fixture.loaded = true;
  await changePreference({ sprite_enabled: true });
  await changePreference({ locale: 'zh-CN' });
  assert.deepEqual(fixture.writes, [{ sprite_enabled: true }, { locale: 'zh-CN' }]);
  assert.equal(fixture.epoch, 7);
});

test('onboarding renders both locales and exposes the language and portrait controls', async ctx => {
  const stub = code => `data:text/javascript,${encodeURIComponent(code)}`;
  const locale = await import(i18nUrl);
  const fixture = { themeLoaded: false, theme: { locale: 'auto', sprite_enabled: false }, nodes: [], writes: [] };
  globalThis.onboardFixture = fixture;
  ctx.after(async () => { await locale.setLocale('en'); delete globalThis.onboardFixture; });
  const { default: Onboarding } = await import(await moduleUrl('views/OnboardingModal.tsx', {
    'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
    'preact/hooks': stub('export const useState = value => [value, () => {}], useEffect = () => {};'),
    '../i18n': stub(`export { t } from ${JSON.stringify(i18nUrl)}; export const useLocale = () => globalThis.onboardFixture.locale;`),
    '../state': stub('export const useStore = select => select(globalThis.onboardFixture);'),
    '../types': typesUrl,
    '../native': stub('export const createDesktopShortcut = () => {}, isNative = () => false;'),
    '../ui': stub('export const Notice = () => null, Modal = () => null;'),
    './quickPrefs': stub('export const useQuickPreferences = () => ({ changePreference: patch => globalThis.onboardFixture.writes.push(patch) });'),
  }, source => source.replace("import './onboarding.css';", '')));
  const walk = node => Array.isArray(node) ? node.flatMap(walk) : node?.props ? [node, ...walk(node.props.children)] : [];
  const render = () => Onboarding({ open: true });
  fixture.locale = 'en';
  let view = render();
  assert.equal(view.props.title, 'Welcome to HyperADE');
  let controls = walk(view).filter(node => node.type === 'button' && typeof node.props['aria-pressed'] === 'boolean');
  assert.equal(controls.length, 3);
  assert.ok(controls.every(node => node.props.disabled));
  fixture.themeLoaded = true;
  controls = walk(render()).filter(node => node.type === 'button' && typeof node.props['aria-pressed'] === 'boolean');
  assert.ok(controls.every(node => !node.props.disabled));
  controls[1].props.onClick();
  controls[2].props.onClick();
  assert.deepEqual(fixture.writes, [{ locale: 'zh-CN' }, { sprite_enabled: true }]);
  await locale.setLocale('zh-CN');
  // The switch commits the shell first; let the independently loaded modal dictionary apply.
  await import(scopeUrls.modals.chinese);
  await new Promise(resolve => setImmediate(resolve));
  fixture.locale = 'zh-CN';
  view = render();
  assert.equal(view.props.title, '欢迎使用 HyperADE');
  assert.equal(walk(view).find(node => node.type === 'h3').props.children, '确认本机 Agent');
});

test('general settings save a three-way language preference without moving the appearance checkbox', async () => {
  const theme = await source('views/ThemeView.tsx');
  const general = theme.split("{section === 'general' &&")[1]?.split("{section === 'agents' &&")[0];
  assert.ok(general);
  assert.match(general, /<label class="field"><span>\{t\('settings\.language'\)\}<\/span><select[^>]*value=\{theme\.locale \?\? 'auto'\}[\s\S]*?save\(\{ locale: event\.currentTarget\.value as LocalePref \}\)/);
  assert.deepEqual([...general.matchAll(/<option value="([^"]+)"/g)].map(match => match[1]), ['auto', 'en', 'zh-CN']);
  assert.match(theme, /section === 'appearance'[\s\S]+?\{commercial \? <Notice>\{tx\('settings\.commercialSpriteNotice'\)\}<\/Notice> : <>[\s\S]+?checked=\{theme\.sprite_enabled\}[\s\S]+?\/>\{tx\('settings\.showCompanion'\)\}<\/label>/);
});

test('quick preference surfaces use War-Room tokens, no left accents, and a compact narrow topbar', async () => {
  const files = ['views/TopbarTools.tsx', 'views/OnboardingModal.tsx', 'views/ThemeView.tsx', 'views/update.css', 'views/onboarding.css'];
  const contents = await Promise.all(files.map(source));
  for (const [index, value] of contents.entries()) {
    assert.doesNotMatch(value, /\bborder(?:-left|-inline-start)(?:-\w+)?\s*:|\bborder(?:Left|InlineStart)\w*\s*:/i, files[index]);
    assert.doesNotMatch(value, /\b(?:box-shadow|boxShadow)[^;}\n]*\binset\b/i, files[index]);
    assert.doesNotMatch(value, /var\(\s*--(?:surface|border)\b/, files[index]);
  }
  assert.match(contents[0], /import '\.\/update\.css'/);
  assert.doesNotMatch(contents[0], /TopbarTools\.css/);
  assert.match(await source('App.tsx'), /const TopbarTools = lazy\(\(\) => import\('\.\/views\/TopbarTools'\)\)/);
  assert.doesNotMatch(await source('shellActions.css'), /shell-toggle|TopbarTools/);
  const css = contents[3];
  assert.match(css, /@media\(max-width:1080px\)\s*\{\s*\.shell-toggle-label\s*\{\s*display:none/);
  const narrow = css.split('@media(max-width:370px)')[1];
  assert.ok(narrow, '320px viewport uses the <=370px rules');
  assert.match(narrow, /\.top:not\(\.native-top\)\{padding-inline:6px\}/);
  assert.match(narrow, /\.top-right,[^{}]+\.theme-switch\{gap:2px\}/);
  assert.match(narrow, /\.shell-settings\.shell-toggle\{min-width:24px;padding-inline:3px\}/);
  assert.match(await source('style.css'), /\bbody\{[^}]*\bmin-width:320px\b/);
});

test('disabling sprites renders inline geometric emblems for both Art and Portrait', async () => {
  const state = 'export const useStore = select => select({ theme: { sprite_enabled: false, sprite_model: "codex", sprite_mood: "idle" } });';
  const hooks = import.meta.resolve('preact/hooks');
  const imports = { './types': typesUrl, './state': `data:text/javascript,${encodeURIComponent(state)}`,
    'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
  const [art, hud] = await Promise.all([
    moduleUrl('Art.tsx', { ...imports, './kit': hooks }).then(url => import(url)),
    moduleUrl('hud.tsx', { ...imports, 'preact/hooks': hooks }).then(url => import(url)),
  ]);
  const artwork = art.Art({ family: 'codex' });
  const portrait = hud.Portrait({ adapter: 'codex', className: 'test-portrait' }).props.children;
  assert.equal(artwork.type, art.Emblem);
  assert.equal(art.Emblem(artwork.props).type, 'svg');
  assert.equal(portrait.type, hud.Emblem);
  assert.equal(hud.Emblem().type, 'svg');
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
  assert.match(app, /canAdd && <Suspense fallback=\{null\}>\s*\{!onboarded && <OnboardingModal/);
  assert.match(app, /\(event.ctrlKey \|\| event.metaKey\)[\s\S]+event.key === ','[\s\S]+openSettings\(\)/);
  assert.match(app, /onAddPeripheral: openExtensionSetup[\s\S]+\[t\('nav\.addPeripheral'\), setupActions.onAddPeripheral\]/);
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
  assert.match(pair, /role="tablist"[\s\S]+role="tab"[\s\S]+pair\.tabClient[\s\S]+role=\{localSetup \? 'tabpanel'/);
  assert.match(pair, /\[mutual, setMutual\] = useState\(true\)/);
  assert.match(pair, /pairPeer\(\{ code, tailscale_ip: peer\.ip, port: peer\.port, mutual: localSetup && mutual \}\)/);
  assert.match(pair, /checked=\{mutual\}[^>]*[\s\S]+pair\.mutualControl/);
  assert.match(pair, /expires_in[\s\S]+setInterval[\s\S]+pair\.expiredRegenerate[\s\S]+pair\.ed25519Fingerprint/);
  assert.match(pair, /peer\.challenge_id === attempt\.current/);
  assert.match(pair, /receipt\.challenge_id === attempt\.current/);
  assert.doesNotMatch(pair, /baseline\.ids/);
  assert.match(pair, /update\('code'\)[\s\S]+update\('enable'\)[\s\S]+update\('disable'\)/);
  const qr = await source('views/QrModal.tsx');
  assert.match(qr, /mobileAccess\(true\)[\s\S]+qr\.enableMobilePrivate/);
  assert.match(qr, /mobileAccess\(false\)[\s\S]+qr\.disableMobilePrivate/);
  assert.match(qr, /!qr\.reachable_from_phone[\s\S]+qr\.tailscaleUnavailable/);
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
  assert.equal(walk(initial).find(n => n.type === 'button' && n.props['aria-pressed']).props.children, 'Cloudflare Public Ingress');
  const cfPanel = walk(initial).find(n => n.type.name === 'CloudflarePanel');
  assert.ok(cfPanel);
  const panel = () => render(child, cfPanel.type, cfPanel.props);
  assert.equal(walk(panel()).filter(n => n.type === 'li').length, 0);
  click(panel(), 'Setup Guide');
  assert.equal(walk(panel()).filter(n => n.type === 'li').length, 5);
  assert.ok(walk(panel()).some(n => n.type === 'code' && n.props.children === 'brew install cloudflared'));
  click(panel(), 'Setup Guide');
  assert.equal(walk(panel()).filter(n => n.type === 'li').length, 0);
  click(initial, 'Tailscale / Private Network');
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
