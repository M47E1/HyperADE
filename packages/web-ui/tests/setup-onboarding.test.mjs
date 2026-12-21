import test from 'node:test';
import assert from 'node:assert/strict';
import { readdir, readFile } from 'node:fs/promises';
import postcss from 'postcss';
import { apiUrl, i18n, localeUrl, moduleUrl, typesUrl } from './load.mjs';

const setupApi = await import(await moduleUrl('views/setupApi.ts', { '../api': apiUrl }));
const source = path => readFile(new URL('../src/' + path, import.meta.url), 'utf8');
const layerChildren = css => css.nodes.flatMap(n => n.name?.toLowerCase() === 'layer' && n.nodes ? n.nodes : []);

function props(css, selector) {
  const result = {};
  css.walkRules(rule => {
    if (rule.selectors.includes(selector)) rule.walkDecls(d => { result[d.prop] = d.value.trim(); });
  });
  return result;
}

test('zero-specificity reset yields to padded controls and legible primary actions in all themes', async () => {
  assert.match(await source('App.tsx'), /import '\.\/style\.css';\s*import '\.\/controls\.css';\s*import '\.\/shellActions\.css';/);
  const styles = postcss.parse(await source('style.css'));
  const controls = postcss.parse(await source('controls.css'));
  const reset = props(styles, ':where(button)');
  assert.equal(reset.padding, '0');
  assert.equal(reset.background, 'transparent');
  assert.equal(reset.gap, '6px');
  styles.walkRules(rule => {
    if (rule.selectors.includes('button')) rule.walkDecls(d =>
      assert.doesNotMatch(d.prop, /^(?:background|color|padding|border|font)\b/, rule.selector));
  });
  const selector = ':where(.panel,.notice,dialog,.peer-pair,.theme-page,.onboarding-banner) :where(button:not(.theme-dot,.preset-card),.file-button)';
  const base = props(controls, selector);
  assert.equal(base['min-height'], '36px');
  assert.equal(base.padding, '0 14px');
  assert.equal(base.background, 'var(--btn-bg)');
  assert.equal(base.border, '1px solid var(--btn-border)');
  assert.equal(base['clip-path'], 'var(--btn-clip)');
  assert.equal(base['border-radius'], 'var(--btn-radius)');
  assert.equal(base['outline-offset'], '2px');
  assert.equal(props(styles, ':is(button,input,textarea,select):focus-visible')['outline-offset'], '-3px');
  assert.equal(props(styles, '.mast .eyebrow').color, '#ffe6f5');
  const page = postcss.parse(await source('views/theme.css'));
  const eyebrow = props(page, '.page-heading .eyebrow').color ?? props(styles, '.page-heading .eyebrow').color
    ?? props(styles, '.eyebrow').color;
  assert.equal(eyebrow, 'var(--muted)');
  assert.equal(props(controls, '.primary').color, 'var(--btn-primary-ink)');
  assert.equal(props(controls, '.primary').background, 'var(--accent)');
  assert.equal(props(controls, ':root')['--danger'], 'var(--bad)');
  const light = props(controls, ':root[data-theme=light]');
  assert.equal(light['--bad'], '#b4235a');
  assert.equal(light['--warn'], '#9a5a08');
  const badge = props(postcss.parse(await source('views/update.css')), '.inbox-badge');
  assert.equal(badge.background, 'var(--warn)');
  assert.equal(badge.color, 'var(--warn-ink)');
  const luminance = hex => {
    if (hex.length === 4) hex = hex.replace(/[0-9a-f]/gi, '$&$&');
    const [r, g, b] = hex.slice(1).match(/../g).map(channel => {
      const v = parseInt(channel, 16) / 255;
      return v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4;
    });
    return .2126 * r + .7152 * g + .0722 * b;
  };
  for (const theme of ['dark', 'light', 'geek']) {
    const root = ':root[data-theme=' + theme + ']';
    const tokens = { ...props(styles, ':root'), ...props(styles, root), ...props(controls, ':root'), ...props(controls, root) };
    assert.equal(tokens['--ctrl-radius'], theme === 'geek' ? '4px' : '6px');
    assert.equal(tokens['--dialog-radius'], '0px');
    for (const [ink, fill] of [['--btn-primary-ink', '--accent'], ['--ink', '--btn-bg'], ['--ink', '--btn-bg-hover'],
      ['--warn-ink', '--warn'], ['--bad', '--card'], ['--warn', '--card'], ['--muted', '--bg']]) {
      const [a, b] = [ink, fill].map(name => luminance(tokens[name].replace(/var\((--[\w-]+)\)/, (_, key) => tokens[key])) + .05);
      assert.ok(Math.max(a, b) / Math.min(a, b) >= 4.5, [theme, ink, fill].join(' '));
    }
  }
});

test('quiet onboarding actions have a visible rest state and sidebar hover excludes the current page', async () => {
  const tour = postcss.parse(await source('views/onboarding.css'));
  const ghost = props(tour, '.ghost');
  assert.equal(ghost.border, '1px solid color-mix(in srgb,var(--hair) 72%,transparent)');
  assert.equal(ghost.background, 'color-mix(in srgb,var(--ink) 5%,transparent)');
  assert.equal(props(tour, '.ghost:hover:not(:disabled)')['border-color'], 'var(--btn-border-hover)');
  const theme = postcss.parse(await source('views/theme.css'));
  assert.equal(props(theme, '.settings-sidebar>a').border, '1px solid transparent');
  const current = props(theme, '.settings-sidebar>a[aria-current=page]');
  assert.equal(current.background, 'var(--card)');
  assert.equal(current['border-color'], 'color-mix(in srgb,var(--accent) 42%,var(--hair))');
  assert.equal(props(theme, '.settings-sidebar>a:not([aria-current=page]):is(:hover,:focus-visible)').background,
    'color-mix(in srgb,var(--ink) 7%,transparent)');
});

test('shell and topology controls retain their own surfaces and hit targets after visiting Settings', async () => {
  const style = postcss.parse(await source('style.css'));
  assert.match(props(style, '.chip').background, /var\(--unit,\s*var\(--accent\)\)/);
  assert.equal(props(style, '.unit-copy :is(button,a,input,textarea,select,[contenteditable])')['pointer-events'], 'auto');
  assert.equal(props(style, 'input:is([type=checkbox],[type=radio])')['clip-path'], 'none');
  const controls = postcss.parse(await source('controls.css'));
  const standalone = layerChildren(controls).find(n => n.selector?.includes('.hub-connection button'));
  for (const target of ['main>.row.wrap>button', '.empty-note>button', '.approval-jump']) assert.ok(standalone.selector.includes(target));
  assert.equal(standalone.nodes.find(d => d.prop === 'background').value, 'var(--btn-bg)');
  assert.equal(props(controls, '.approval-jump')['align-self'], 'flex-start');
  assert.equal(props(postcss.parse(await source('views/hubConnection.css')), '.hub-connection button')['white-space'], 'nowrap');
  const theme = postcss.parse(await source('views/theme.css'));
  theme.walkRules(rule => rule.selectors.forEach(s => assert.doesNotMatch(s, /^\.mission-pill\b/)));
  assert.equal(props(theme, '.preview-bust img')['object-fit'], 'contain');
  assert.equal(props(theme, '.preset-card')['white-space'], 'normal');
});

test('Commander widgets stay horizontal and only direct dock forms receive composer geometry', async () => {
  const css = postcss.parse(await source('ops.css'));
  const mini = props(css, 'button.war-mini-btn');
  assert.equal(mini.background, 'var(--btn-bg)');
  assert.equal(mini.border, '1px solid var(--btn-border)');
  assert.equal(mini['min-height'], '28px');
  assert.equal(mini['clip-path'], 'var(--chamfer-6)');
  assert.equal(mini['outline-offset'], '2px');
  assert.equal(props(css, '.commander :is(input,button):focus-visible')['outline-offset'], undefined);
  for (const s of ['.cmd-hero', '.cmd-quota', '.cmd-actions', '.cmd-chat > .conversation-header'])
    assert.equal(props(css, s)['flex-wrap'], 'wrap', s);
  assert.equal(props(css, '.cmd-quota button')['white-space'], 'nowrap');
  assert.equal(props(css, '.cmd-quota button').flex, 'none');
  assert.equal(props(css, '.cmd-chat')['container-type'], 'inline-size');
  assert.equal(props(css, '.cmd-chat .approval')['align-items'], 'stretch');
  assert.equal(props(css, '.cmd-ctx-form button[type=submit]').width, 'auto');
  css.walkRules(rule => assert.doesNotMatch(rule.selector, /\.cmd-chat\s+form\b/));
  assert.equal(props(css, '.cmd-dock > form').display, 'flex');
  assert.equal(props(css, '.cmd-dock > form .cmd-input-wrap')['flex-basis'], '100%');
  const short = layerChildren(css).find(n => n.name === 'media' && n.params === '(max-height:560px)');
  for (const rule of [props(short, '.cmd-dock > form'), props(css, 'html.is-vv-kbd .cmd-dock > form')]) {
    assert.equal(rule.position, 'static');
    assert.equal(rule.contain, 'layout');
  }
  assert.equal(props(css, '.cmd-alert').padding, '7px 12px');
  assert.equal(props(css, '.cmd-project select')['line-height'], '1.3');
});

test('mobile Drop shares all host switch tokens and can truncate long device names', async () => {
  const ops = postcss.parse(await source('ops.css'));
  for (const key of ['--host-fill', '--host-ink', '--host-ring', '--host-live']) {
    assert.ok(props(ops, '.drop-controls')[key]);
    assert.equal(props(ops, '.drop-controls')[key], props(ops, '.cmd-host-row')[key]);
    for (const theme of ['light', 'geek']) assert.ok(props(ops, ':root[data-theme=' + theme + '] :is(.cmd-host-row,.drop-controls)')[key]);
  }
  assert.match(await source('views/DropView.tsx'), /<SegmentedSwitch kind="host"[^]*?<span title=\{row.name\}>\{row.name\}<\/span>[^]*?<\/SegmentedSwitch>/);
  assert.equal(props(ops, '.cmd-host-switch button > span')['text-overflow'], 'ellipsis');
  assert.equal(props(ops, '.mobile-drop-deck .btn-refresh')['min-height'], '40px');
});

test('shared form styles gate dialogs and settings, but never block the topology layouts', async ctx => {
  const { withScope } = await import(await localeUrl(src => src.replace("import('../formControls.css')",
    "Promise.reject(new Error('form CSS unavailable'))")));
  globalThis.document = {};
  ctx.after(() => { delete globalThis.document; });
  for (const scope of ['board', 'mesh']) assert.equal(await withScope(scope, Promise.resolve(scope)), scope);
  for (const scope of ['modals', 'settings']) await assert.rejects(withScope(scope, Promise.resolve()), /form CSS unavailable/);
  const css = postcss.parse(await source('formControls.css'));
  const dialog = layerChildren(css).find(n => n.selector === 'dialog');
  assert.equal(dialog.nodes.find(d => d.prop === 'clip-path').value, 'var(--chamfer-12)');
  assert.equal(dialog.nodes.find(d => d.prop === 'border-radius').value, 'var(--dialog-radius)');
});

test('UI styles and inline declarations contain no left accent strips', async () => {
  for (const file of await readdir(new URL('../src/', import.meta.url), { recursive: true })) {
    if (!/\.(css|tsx)$/.test(file)) continue;
    const text = await source(file);
    assert.doesNotMatch(text, /border(?:-left|-inline-start|Left|InlineStart)|\binset\s+[1-9][\d.]*\w+\s+0\b/i, file);
  }
});

test('settings split setup and visuals without losing diagnostics, rescans, or mutations', async () => {
  const theme = await source('views/ThemeView.tsx');
  const setup = await source('views/SetupPanel.tsx');
  for (const [key, title] of Object.entries({ general: '常规与系统', agentSettings: 'Agent 与 ACP', computeSettings: '算力与外设',
    extensionSettings: '扩展与插件', appearance: '外观与主题' })) {
    assert.ok(theme.includes("t('" + key + "')"));
    assert.equal(i18n.t(key), title);
  }
  assert.match(theme, /section === 'agents' && (?:<div[^>]*>\{|\()localSetup \|\| demo\s*\? <SetupPanel[^>]*section="agents"/);
  assert.match(theme, /section === 'appearance'[\s\S]+preset-grid/);
  assert.match(theme, /section === 'extensions' && <>\s*(?:<div[^>]*>)?\{\(localSetup \|\| demo\) && <SetupPanel[^>]*section="extensions"/);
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
  const { hasCompletedOnboarding, markOnboardingCompleted, clearOnboardingCompleted,
    ONBOARDING_STORAGE_KEY } = await import(await moduleUrl('onboarding.ts'));
  const data = new Map();
  const before = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  t.after(() => {
    if (before) Object.defineProperty(globalThis, 'localStorage', before);
    else delete globalThis.localStorage;
  });
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => data.get(key), setItem: (key, value) => data.set(key, value), removeItem: key => data.delete(key),
  } });
  assert.equal(ONBOARDING_STORAGE_KEY, 'hyperade-onboarded-v1');
  assert.equal(hasCompletedOnboarding(), false);
  markOnboardingCompleted();
  assert.equal(data.get(ONBOARDING_STORAGE_KEY), '1');
  assert.equal(hasCompletedOnboarding(), true);
  clearOnboardingCompleted();
  assert.equal(data.has(ONBOARDING_STORAGE_KEY), false);
  assert.equal(hasCompletedOnboarding(), false);
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, get() { throw new Error('blocked'); } });
  assert.equal(hasCompletedOnboarding(), false);
  assert.doesNotThrow(markOnboardingCompleted);
  assert.doesNotThrow(clearOnboardingCompleted);
  const app = await source('App.tsx');
  assert.match(app, /state\.mesh\?\.local_setup === true[\s\S]+const canAdd = ready && localSetup && !demo && !switching/);
  assert.match(app, /<div class="add-menu-wrap">[\s\S]+start-hub-btn[\s\S]+t\('startHub'\)/);
  assert.match(app, /<AddHubModal[^>]*canAdd=\{canAdd\}/);
  assert.match(app, /const OnboardingModal = lazy\(\(\) => withScope\('modals', import\('\.\/views\/OnboardingModal'\)\)\)/);
  assert.match(app, /canAdd && <>\s*\{!onboarded && <OnboardingModal/);
  assert.match(app, /\(event.ctrlKey \|\| event.metaKey\)[\s\S]+event.key === ','[\s\S]+openSettings\(\)/);
  assert.match(app, /onAddPeripheral: openExtensionSetup[\s\S]+<AddHubModal[\s\S]+onAddPeripheral=\{openExtensionSetup\}/);
  assert.match(await source('views/ThemeView.tsx'), /section === 'general' && <>\s*\{renderCoreCard\(\)\}[\s\S]+data-setting-id="general"[\s\S]+canAdd && onReopenOnboarding && <button type="button" onClick=\{onReopenOnboarding\}>\{t\('reopenOnboarding'\)\}<\/button>/);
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

test('QR modal defaults to Tailscale, expands Cloudflare and opens the offline five-step tutorial', async t => {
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
  assert.ok(walk(initial).some(n => n.type.name === 'TailscalePanel'));
  assert.ok(!walk(initial).some(n => n.type.name === 'CloudflarePanel'));
  const advanced = walk(initial).find(n => n.type === 'details' && n.props.class === 'qr-advanced');
  assert.ok(!advanced.props.open);
  advanced.props.onToggle({ currentTarget: { open: true } });
  const cfPanel = walk(render(parent, QrModal, props)).find(n => n.type.name === 'CloudflarePanel');
  assert.ok(cfPanel);
  const panel = () => render(child, cfPanel.type, cfPanel.props);
  assert.equal(walk(panel()).filter(n => n.type === 'li').length, 0);
  const manual = () => walk(panel()).find(n => n.type === 'details' && n.props.class === 'qr-manual-details');
  assert.ok(manual() && !manual().props.open);
  manual().props.onToggle({ currentTarget: { open: true } });
  assert.equal(walk(panel()).filter(n => n.type === 'li').length, 5);
  assert.ok(walk(panel()).some(n => n.type === 'code' && n.props.children === 'brew install cloudflared'));
  manual().props.onToggle({ currentTarget: { open: false } });
  assert.equal(walk(panel()).filter(n => n.type === 'li').length, 0);
  advanced.props.onToggle({ currentTarget: { open: false } });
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
