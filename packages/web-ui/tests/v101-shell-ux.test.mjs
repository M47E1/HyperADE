import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import postcss from 'postcss';
import ts from 'typescript';
import { h, options, render } from 'preact';
import { act } from 'preact/test-utils';
import { apiUrl, i18n, moduleUrl, typesUrl } from './load.mjs';

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
const hubImports = { ...jsx, '../icons': await moduleUrl('icons.tsx', jsx), '../hud': await moduleUrl('hud.tsx', jsx) };
const primary = { local_setup: true, can_check_update: true, demo_mode: false };
const remote = { local_setup: false, can_check_update: false, demo_mode: false };

function locationFor(ctx) {
  globalThis.location = { origin: 'https://unit.test', hash: '#topology' };
  ctx.after(() => { delete globalThis.location; });
}

async function loadState(ctx, api = apiUrl) {
  locationFor(ctx);
  const url = await moduleUrl('state.ts', { './api': api, './types': typesUrl },
    src => src + '\nexport { applyMesh, update }; export const url = import.meta.url;');
  return import(url + '#' + encodeURIComponent(ctx.name));
}

test('recovery repeats after a failed attempt, coalesces bursts, resets on live and ignores stale streams', async ctx => {
  const api = data('export * from ' + JSON.stringify(apiUrl) + ';' + `
    export let report;
    export function watchEvents(_, connection) { report = connection; return () => {}; }
  `);
  const state = await loadState(ctx, api);
  const bridge = await import(api);
  let attempts = 0, finish;
  ctx.after(bridge.installSessionRecovery(() => {
    attempts++;
    return new Promise(resolve => { finish = resolve; });
  }));
  const { observeHubStream } = await import(await moduleUrl('views/HubConnection.tsx', {
    ...hubImports, 'preact/hooks': import.meta.resolve('preact/hooks'), '../api': api, '../state': state.url,
    '../native': data('export const post = () => {};'),
  }, src => src.replace("import './hubConnection.css';", '')));
  state.monitorHub(observeHubStream);
  state.applyMesh(primary);
  const close = state.connectEvents(0);
  const fail = n => { while (n--) bridge.report(false); };
  fail(2);
  assert.equal(attempts, 0);
  fail(7);
  await setImmediate();
  assert.equal(attempts, 1);
  finish(false);
  await setImmediate();
  fail(3);
  await setImmediate();
  assert.equal(attempts, 2);
  finish(true);
  await setImmediate();
  fail(2);
  bridge.report(true);
  assert.equal(state.getState().connection, 'live');
  fail(2);
  assert.equal(attempts, 2);
  fail(1);
  await setImmediate();
  assert.equal(attempts, 3);
  finish(false);
  await setImmediate();
  close();
  bridge.report(true);
  fail(6);
  assert.equal(attempts, 3);
  assert.equal(state.getState().connection, 'offline');
  for (const mesh of [remote, { ...primary, demo_mode: true }]) {
    state.applyMesh(mesh);
    const stop = state.connectEvents(state.getState().epoch);
    fail(6);
    stop();
    assert.equal(attempts, 3);
  }
});

test('only the same-origin SSE 401 renews once and a connected Hub wakes the original stream', async ctx => {
  const state = await loadState(ctx);
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  let notify, disconnected = false;
  class Observer {
    constructor(callback) { notify = (...entries) => callback({ getEntries: () => entries }); }
    observe(opts) { assert.deepEqual(opts.entryTypes, ['resource']); }
    disconnect() { disconnected = true; }
  }
  globalThis.window = Object.assign(new EventTarget(), { PerformanceObserver: Observer, setTimeout, clearTimeout });
  globalThis.document = Object.assign(new EventTarget(), { visibilityState: 'visible' });
  let close, cleanup;
  ctx.after(() => {
    if (!disconnected) close?.();
    cleanup?.();
    delete globalThis.window;
    delete globalThis.document;
  });
  const native = data('export const sent = [], post = message => sent.push(message);');
  const hooks = data('export let cleanup; export const useEffect = fn => { cleanup = fn(); }, useState = x => [x, () => {}], useRef = () => ({});');
  const { default: HubConnection } = await import(await moduleUrl('views/HubConnection.tsx', {
    ...hubImports, 'preact/hooks': hooks, '../api': apiUrl, '../native': native,
    '../state': data(`export * from '${state.url}'; import { getState } from '${state.url}';
      export const refreshMesh = () => {}, refreshTheme = () => {}, refreshExtensions = () => {}, useStore = select => select(getState());`),
  }, src => src.replace("import './hubConnection.css';", '')));
  const { sent } = await import(native);
  HubConnection();
  cleanup = (await import(hooks)).cleanup;
  const mesh = { ...primary, event_cursor: 7 };
  state.applyMesh(mesh);
  const requests = [];
  ctx.mock.method(globalThis, 'fetch', async (path, { signal }) => {
    if (path === '/api/mesh/state') return Response.json(mesh);
    requests.push(path);
    if (requests.length <= 2) return new Response(null, { status: requests.length === 1 ? 503 : 401 });
    return new Response(new ReadableStream({
      start(controller) { signal.addEventListener('abort', () => controller.close(), { once: true }); },
    }), { headers: { 'Content-Type': 'text/event-stream' } });
  });
  close = state.connectEvents(0);
  await setImmediate();
  const entry = { name: location.origin + requests[0], initiatorType: 'fetch', responseStatus: 401 };
  notify({ ...entry, responseStatus: 503 }, { ...entry, responseStatus: 403 },
    { ...entry, initiatorType: 'img' }, { ...entry, name: 'https://other.test/api/events' },
    { ...entry, name: location.origin + '/api/events-extra' });
  assert.deepEqual(sent, ['get_hub_status']);
  assert.deepEqual(requests, ['/api/events?since=7']);
  ctx.mock.timers.tick(5000);
  await setImmediate();
  assert.equal(requests.length, 2);
  assert.deepEqual(sent, ['get_hub_status', 'reconnect_hub']);
  notify(entry, entry);
  notify(entry);
  await setImmediate();
  assert.deepEqual(sent, ['get_hub_status', 'reconnect_hub']);
  window.dispatchEvent(new CustomEvent('hyperade:hub-status', { detail: { status: 'connected', managed: true } }));
  await setImmediate();
  await setImmediate();
  assert.equal(state.getState().connection, 'live');
  assert.equal(requests.length, 3);
  close();
  assert.equal(disconnected, true);
  notify(entry);
  assert.equal(sent.length, 2);
});

test('native Hub status owns the banner, details and permitted recovery actions', async ctx => {
  const state = await loadState(ctx);
  state.update({ meshError: 'offline' });
  const { banner } = await import(await moduleUrl('App.tsx', {}, src => `
    export function banner(native, state) {
      const useStore = select => select(state);
      ${src.match(/const meshError = useStore\(.*?;/)[0]}
      return meshError;
    }`));
  const native = data('export const sent = [], post = action => sent.push(action);');
  const { sent } = await import(native);
  const { default: HubConnection } = await import(await moduleUrl('views/HubConnection.tsx', {
    ...hubImports, 'preact/hooks': import.meta.resolve('preact/hooks'), '../api': apiUrl, '../native': native, '../state': state.url,
  }, src => src.replace("import './hubConnection.css';", '')));
  const root = {}, previous = options.vnode;
  globalThis.window = Object.assign(new EventTarget(), { setTimeout, clearTimeout });
  globalThis.document = {};
  let row;
  options.vnode = node => {
    previous?.(node);
    if (node.props.role === 'status') { row = node.props.children; node.type = () => null; }
  };
  ctx.after(() => {
    render(null, root);
    options.vnode = previous;
    delete globalThis.window;
    delete globalThis.document;
  });
  assert.equal(banner(true, state.getState()), 'offline');
  act(() => render(h(HubConnection), root));
  assert.deepEqual(sent, ['get_hub_status']);
  for (const status of ['error', 'exited', 'reconnecting', 'restarting']) {
    for (const managed of [true, false]) for (const external_only of [true, false, undefined]) {
      const detail = { status, managed, detail: '  Hub unavailable  ' };
      if (external_only !== undefined) detail.external_only = external_only;
      act(() => window.dispatchEvent(new CustomEvent('hyperade:hub-status', { detail })));
      assert.equal(state.getState().hubStatus, status);
      assert.ok(!banner(true, state.getState()));
      assert.equal(banner(false, state.getState()), 'offline');
      const [label, actions] = row;
      const stopped = status === 'error' || status === 'exited';
      assert.equal(Boolean(actions), stopped);
      const reason = label.props.children[1];
      if (!stopped) { assert.ok(!reason); continue; }
      assert.equal(reason.props.children.at(-1), 'Hub unavailable');
      const buttons = actions.props.children.filter(Boolean);
      assert.equal(buttons.at(-1).props.children, i18n.t('retryLink'));
      const start = status === 'error' && !managed && !external_only;
      const restart = status === 'exited' && managed && !external_only;
      assert.equal(buttons.length, start || restart ? 2 : 1);
      if (start || restart) {
        assert.equal(buttons[0].props.class, 'primary');
        assert.equal(buttons[0].props.children, i18n.t(start ? 'startManagedHub' : 'restartHub'));
        buttons[0].props.onClick();
        assert.equal(sent.at(-1), start ? 'start_managed_hub' : 'restart_hub');
      }
    }
  }
  act(() => render(null, root));
  assert.equal(state.getState().hubStatus, 'connected');
  assert.equal(banner(true, state.getState()), 'offline');
});

test('mesh errors translate browser network failures only; a good snapshot clears the banner', async ctx => {
  const state = await loadState(ctx);
  let message;
  ctx.mock.method(globalThis, 'fetch', async () => {
    if (message) throw new TypeError(message);
    return Response.json({ event_cursor: 18 });
  });
  for (const [locale, pattern] of [['en', /Reconnecting/], ['zh-CN', /正在重连/]]) {
    await i18n.setLocale(locale);
    assert.match(i18n.t('meshFailed'), locale === 'en' ? /local Hub.*network/ : /本机 Hub.*网络/);
    for (message of ['Failed to fetch', 'TypeError: Failed to fetch', 'Load failed', 'NetworkError when attempting to fetch resource.']) {
      await state.refreshMesh();
      assert.match(state.getState().meshError, pattern);
      assert.equal(state.getState().meshError, i18n.t('meshFailed'));
    }
    for (message of ['Failed to fetch metadata', 'HTTP 403', i18n.t('meshTimeout')]) {
      await state.refreshMesh();
      assert.equal(state.getState().meshError, message);
    }
    message = '';
    assert.equal((await state.refreshMesh()).event_cursor, 18);
    assert.equal(state.getState().meshError, '');
  }
});

test('the shared shell notice dismisses immediately and does not reappear in Demo', async () => {
  const { banner } = await import(await moduleUrl('App.tsx', jsx, src => {
    const expression = src.match(/\{(notice && !demo && <Notice>.*?<\/Notice>)\}/)[1];
    return "import { t } from './i18n'; const Notice = 'notice';" +
      'export function banner(notice, demo, setNotice) { return ' + expression + '; }';
  }));
  for (const locale of ['en', 'zh-CN']) {
    await i18n.setLocale(locale);
    let value = 'Saved';
    const show = demo => banner(value, demo, next => { value = next; });
    assert.ok(!show(true));
    const button = show(false).props.children.find(child => child?.type === 'button');
    assert.equal(button.props.children, i18n.t('close'));
    button.props.onClick();
    assert.ok(!show(false));
  }
  assert.match(await read('views/TopologyView.tsx'), /<PairModal[^]*?onNotice=\{onNotice\}/);
});

test('the desktop slot is a named extension link, including with installed tabs; mobile adds no target', async () => {
  const { renderNav } = await import(await moduleUrl('App.tsx', jsx, src => `
    import { t } from './i18n';
    ${src.slice(src.indexOf('export function navLayout'), src.indexOf('export function homeHash'))}
    export function renderNav(navSlots, compact, demo) {
      const routes = Object.fromEntries(['topology', 'commander', 'drop'].map(label => [label, { label, short: label, icon: 'svg' }]));
      const tabs = [], tab = 'topology', pending = 0, ExtensionTab = 'extension';
      ${src.slice(src.indexOf('const items = navLayout'), src.indexOf("return <div class={'app'"))}
      return nav.props.children;
    }`));
  for (const locale of ['en', 'zh-CN']) {
    await i18n.setLocale(locale);
    for (const count of [0, 1, 2, 3, 8]) {
      const slots = Array.from({ length: count }, (_, i) => ({ key: 'ext/tools/' + i }));
      const desktop = renderNav(slots, false, false);
      assert.equal(desktop.at(-2).key, 'drop');
      const link = desktop.at(-1);
      assert.equal(link.type, 'a');
      assert.equal(link.props.class, 'nav-empty-slot');
      assert.equal(link.props.href, '#settings/extensions');
      assert.equal(link.props.title, i18n.t('extensionSlot'));
      assert.equal(link.props['aria-label'], link.props.title);
      assert.equal(renderNav(slots, true, false).length, 3 + count);
    }
    assert.equal(renderNav([], false, true).at(-1).props.href, '#settings');
  }
});

test('lazy update and inbox fallbacks are app children, never header tools', async () => {
  const modals = ['DecisionInbox', 'UpdateModal'];
  for (const file of ['App.tsx', 'views/TopbarTools.tsx']) {
    const tree = ts.createSourceFile(file, await read(file), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    const found = [];
    function visit(node) {
      if (ts.isJsxSelfClosingElement(node) || ts.isJsxOpeningElement(node)) {
        const name = node.tagName.getText(tree);
        if (modals.includes(name)) {
          found.push(name);
          // Skip the conditional expression but not JSX containers or fragments.
          let parent = ts.isJsxOpeningElement(node) ? node.parent.parent : node.parent;
          while (parent && !ts.isJsxElement(parent) && !ts.isJsxFragment(parent)) parent = parent.parent;
          assert.ok(parent?.children.some(child => ts.isJsxElement(child) &&
            child.openingElement.tagName.getText(tree) === 'main'), name + ' must be a sibling of main');
        }
      }
      ts.forEachChild(node, visit);
    }
    visit(tree);
    assert.deepEqual(found.sort(), file === 'App.tsx' ? modals : []);
  }
});

test('native shortcuts use the guarded reload once and preserve the hash when confirmed', async ctx => {
  const previous = { window: globalThis.window, location: globalThis.location };
  ctx.after(() => Object.assign(globalThis, previous));
  const calls = [];
  let allow = true;
  globalThis.window = { chrome: { webview: { postMessage: () => assert.fail('unexpected bridge call') } },
    confirm(msg) { assert.equal(msg, i18n.t('reloadWindowConfirm')); calls.push('confirm'); return allow; } };
  globalThis.location = { hash: '#settings/extensions', reload() { calls.push(this.hash); } };
  const { reloadWindow } = await import(await moduleUrl('native.tsx', { ...jsx, './icons': hubImports['../icons'] }) + '#keys');
  const { press } = await import(await moduleUrl('App.tsx', {}, src => `
    export function press(native, event, reloadWindow) {
      const document = { querySelector: () => ({}) };
      ${src.slice(src.indexOf('const onKeyDown ='), src.indexOf("window.addEventListener('keydown', onKeyDown)"))}
      onKeyDown(event);
    }`));
  for (const native of [true, false]) {
    for (const [key, flags, match] of [
      ['F5', {}, true], ['r', { ctrlKey: true }, true], ['R', { metaKey: true }, true],
      ['F5', { defaultPrevented: true }], ['r', { ctrlKey: true, defaultPrevented: true }],
      ['r', {}], ['r', { ctrlKey: true, shiftKey: true }], ['r', { metaKey: true, altKey: true }],
    ]) {
      calls.length = 0;
      press(native, { key, ...flags, preventDefault() { calls.push('prevent'); } }, reloadWindow);
      assert.deepEqual(calls, native && match ? ['prevent', 'confirm', '#settings/extensions'] : []);
    }
  }
  calls.length = 0;
  allow = false;
  press(true, { key: 'F5', preventDefault() { calls.push('prevent'); } }, reloadWindow);
  press(true, { key: 'F5', repeat: true, preventDefault() { calls.push('prevent'); } }, reloadWindow);
  assert.deepEqual(calls, ['prevent', 'confirm', 'prevent']);
});

test('WindowControls exposes 3 clean native window buttons; reloadWindow remains guarded for shortcuts', async ctx => {
  const calls = [];
  let dialog = false, allow = false;
  const previous = { window: globalThis.window, document: globalThis.document, location: globalThis.location };
  ctx.after(() => Object.assign(globalThis, previous));
  globalThis.location = { hash: '#topology', reload() { calls.push(this.hash); } };
  globalThis.document = { querySelector: selector => selector === 'dialog[open]' && dialog };
  globalThis.window = { confirm(msg) { assert.equal(msg, i18n.t('reloadWindowConfirm')); calls.push('confirm'); return allow; } };
  const source = await moduleUrl('native.tsx', { ...jsx, './icons': hubImports['../icons'] });
  assert.equal((await import(source + '#web')).WindowControls(), null);
  window.chrome = { webview: { postMessage: msg => calls.push('bridge:' + msg) } };
  const native = await import(source + '#shell');
  const controls = native.WindowControls().props.children;
  assert.equal(controls.length, 3);
  assert.ok(controls.every(btn => btn.props['aria-label'] !== i18n.t('reloadWindow')));
  native.reloadWindow();
  dialog = true;
  native.reloadWindow();
  dialog = false;
  location.hash = '#commander';
  native.reloadWindow();
  allow = true;
  location.hash = '#settings/extensions';
  native.reloadWindow();
  assert.deepEqual(calls, ['#topology', 'confirm', 'confirm', 'confirm', '#settings/extensions']);
  for (const btn of controls) btn.props.onClick();
  assert.deepEqual(calls.slice(-3), ['bridge:minimize', 'bridge:maximize', 'bridge:close']);
});

test('Ctrl+K uses exactly the shell pages in both locales, including read-only and denied rooms', async ctx => {
  locationFor(ctx);
  const { isMobileClient, roomNavTabs, navLayout } = await import(await moduleUrl('App.tsx', {},
    src => src.slice(src.indexOf('export function isMobileClient'), src.indexOf('export function homeHash'))));
  const { commandsFor, matchCommands } = await import(await moduleUrl('views/CommandPalette.tsx', {
    ...jsx, 'preact/hooks': import.meta.resolve('preact/hooks'), '../types': typesUrl,
    '../kit': data('export const lazy = load => load;'), '../ui': data('export const Modal = "dialog";'),
    '../state': data('export const getCommanderBusy = () => {}, getState = () => ({}), useStore = () => {}, selectCommander = () => {};'),
  }, src => src.replace("import './commandPalette.css';", '')));
  const { paletteSlots } = await import(await moduleUrl('App.tsx', {}, src => {
    const expression = src.match(/<AddHubModal[^]*?setup=\{canAdd \? setupActions : undefined\} slots=\{([^}]+)\}/)[1];
    return 'export const paletteSlots = items => ' + expression;
  }));
  const main = ['topology', 'commander', 'rooms', 'automations', 'drop'];
  const base = ['topology', 'commander', 'drop'];
  const ext = { key: 'ext/tools/0', slot: { label: 'My tools' }, ext: {} };
  for (const locale of ['en', 'zh-CN']) {
    await i18n.setLocale(locale);
    for (const [mesh, options, expected] of [
      [primary, {}, main], [remote, { demo: true }, main],
      [remote, {}, ['topology', 'commander', 'rooms', 'drop']],
      [{ local_setup: true, can_check_update: false }, { roomsUnavailable: true }, base],
      [remote, { roomsUnavailable: true }, base], [undefined, {}, base],
      [primary, { compact: true }, base], [primary, { userAgent: 'iPad' }, base],
      [primary, { userAgentData: { mobile: true }, demo: true }, base],
    ]) {
      const tabs = roomNavTabs(options.compact, { ready: !!mesh, canCheck: mesh?.can_check_update === true,
        mobileClient: isMobileClient(options), ...options });
      const slots = paletteSlots(navLayout(options.demo ? tabs : [...tabs, ext], options.compact));
      assert.ok(!slots.includes(null));
      const commands = commandsFor([], {}, [], {}, { slots, disabled: true });
      assert.deepEqual(commands.filter(c => main.includes(c.keywords)).map(c => c.keywords), expected);
      for (const id of expected) {
        const command = matchCommands(commands, id)[0];
        assert.equal(command.label, i18n.t(id));
        command.run();
        assert.equal(location.hash, '#' + id);
      }
      if (!options.demo) {
        matchCommands(commands, ext.slot.label)[0].run();
        assert.equal(location.hash, '#' + ext.key);
      }
    }
  }
});

test('a live local hub or a compute tunnel alone never lights the phone, and stale status cannot restore it', async ctx => {
  const state = await loadState(ctx);
  const signal = new AbortController().signal;
  const ingress = () => state.mobileIngress(signal);
  const local = { name: 'Desk', id: 'desk', online: true, transport: 'loopback' };
  const mesh = { ...primary, nodes: [local] };
  const response = { demo_mode: false, config: { enabled: false }, listener_running: false };
  const fetch = ctx.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(url, '/api/onboarding/cloudflare');
    assert.equal(init.method ?? 'GET', 'GET');
    return Response.json(response);
  });
  for (const snapshot of [remote, { ...mesh, demo_mode: true }]) {
    state.applyMesh(snapshot);
    state.update({ connection: 'live' });
    assert.equal(await ingress(), 'unknown');
  }
  state.applyMesh(mesh);
  assert.equal(await ingress(), 'unknown');
  state.update({ connection: 'live' });
  assert.equal(await state.mobileIngress(AbortSignal.abort()), 'unknown');
  assert.equal(fetch.mock.callCount(), 0);
  assert.equal(await ingress(), 'standbyLink');
  state.applyMesh({ ...mesh, nodes: [local, { id: 'compute', online: true, transport: 'reverse_tunnel' }] });
  response.listener_running = true;
  assert.equal(await ingress(), 'standbyLink');
  response.config.enabled = true;
  assert.equal(await ingress(), 'ready');
  response.listener_running = false;
  assert.equal(await ingress(), 'offline');
  response.listener_running = 'true';
  assert.equal(await ingress(), 'unknown');
  response.listener_running = true;
  response.demo_mode = true;
  assert.equal(await ingress(), 'unknown');
  response.demo_mode = false;
  const old = ingress();
  state.applyMesh(remote);
  assert.equal(await old, 'unknown');
  const calls = fetch.mock.callCount();
  state.applyMesh({ ...mesh, reachable_from_phone: true });
  assert.equal(await ingress(), 'ready');
  state.update({ connection: 'offline' });
  assert.equal(await ingress(), 'unknown');
  assert.equal(fetch.mock.callCount(), calls);
  const board = await read('DesktopBoard.tsx');
  assert.match(board, /phone-hop' \+ \(ingress === 'ready'/);
  assert.doesNotMatch(board, /data\.meshOnline \? t\('ready'\)/);
});

test('cloud and mobile share a neutral local hub label; only live Tailscale routes earn that name', async () => {
  await i18n.withScope('mesh', Promise.resolve());
  const { meshGraph } = await import(await moduleUrl('meshGraph.ts', {
    './state': data('export const nodeIsOnline = n => n.online === true;'), './types': typesUrl,
    './topologyData': data('export const availability = () => "", cardId = (n,a) => n.id + "/" + a.id;'),
  }));
  const local = { name: 'Desk', id: 'desk', adapters: [], online: true, transport: 'loopback' };
  for (const locale of ['en', 'zh-CN']) {
    await i18n.setLocale(locale);
    for (const mobile of [false, true]) {
      const hub = (node, extra = {}) => meshGraph({ local: node, remotes: [], singleNode: true,
        meshOnline: true, tsLink: i18n.t('direct'), ...extra }, mobile).by.ts.label;
      const active = { ...local, transport: 'tailscale' };
      assert.equal(hub(local), i18n.t('localCore'));
      assert.equal(hub(active), 'Tailscale');
      assert.equal(hub(active, { demo: true }), i18n.t('localCore'));
      assert.equal(hub({ ...active, online: false }), i18n.t('localCore'));
      assert.equal(hub({ ...active, online: undefined }), i18n.t('localCore'));
      assert.equal(hub(local, { singleNode: false, remotes: [{ ...active, id: 'peer', transport: 'lan' }] }), i18n.t('meshHub'));
      assert.equal(hub(local, { singleNode: false, remotes: [{ ...active, id: 'peer' }] }), 'Tailscale');
    }
  }
  for (const name of ['DesktopCloud.tsx', 'MobileHome.tsx']) assert.doesNotMatch(await read(name), /['"]tailscale['"]/i);
});

test('1280px toolbar, 390px safe areas, passive mission text and no left accent strips', async () => {
  const css = postcss.parse((await Promise.all(['style.css', 'board.css', 'mobileFleet.css', 'shellActions.css'].map(read))).join('\n'));
  const at = (width, selector) => {
    const styles = {};
    css.walkRules(rule => {
      const media = rule.parent.params || '';
      if (!rule.selectors.includes(selector) || +media.match(/min-width:\s*(\d+)/)?.[1] > width ||
          +media.match(/max-width:\s*(\d+)/)?.[1] < width) return;
      rule.walkDecls(({ prop, value }) => { styles[prop] = value; });
    });
    return styles;
  };
  assert.equal(at(1280, '.app .top nav button').flex, 'none');
  assert.equal(at(1280, '.app .top nav').gap, '6px');
  assert.equal(at(1280, '.app .top .shell-settings>span:not(.inbox-badge)').display, 'none');
  assert.match(at(390, '.mobile-tabs').padding, /max\(10px,env\(safe-area-inset-bottom\)\)/);
  assert.match(at(390, '.app.is-mobile .top').padding, /max\(14px,env\(safe-area-inset-right\)\)/);
  for (const selector of ['.mobile-tabs button', '.app.is-mobile .add-menu-wrap>button']) {
    assert.ok(parseInt(at(390, selector)['min-height']) >= 44);
  }
  assert.equal(at(1280, '.window-controls button')['clip-path'], 'none');
  assert.equal(at(1280, '.window-controls button')['border-radius'], '0');
  assert.equal(at(1280, '.window-controls button')['border-bottom'], '0');
  assert.notEqual(at(1280, '.mission-pill').cursor, 'pointer');
  assert.match(await read('views/TopologyView.tsx'), /<span class="mission-pill"/);
  css.walkDecls(({ prop, value }) => {
    assert.doesNotMatch(prop, /^border-(left|inline-start)\b/i);
    if (prop === 'box-shadow') assert.doesNotMatch(value, /\binset\s+[1-9][\d.]*\w+\s+0\b/);
  });
});

test('AddHubModal renders 3 Start Hub layers and dispatches every route action', async ctx => {
  locationFor(ctx);
  const { default: AddHubModal } = await import(await moduleUrl('views/AddHubModal.tsx', {
    ...jsx,
    'preact/hooks': data('export const useState = v => [typeof v === "function" ? v() : v, () => {}], useEffect = () => {}, useMemo = fn => fn(), useRef = v => ({ current: v });'),
    '../icons': hubImports['../icons'],
    '../kit': data('export const lazy = load => load;'),
    '../onboarding': await moduleUrl('onboarding.ts'),
    '../routeApi': data('export const readThreads = async () => ({ threads: [] });'),
    '../state': data('export const getCommanderBusy = () => "", selectCommander = () => {}, useStore = f => f({ nodes: [], selection: { node: "", adapter: "", workspace: "", thread: "" }, theme: { preset: "dark", sprite_enabled: true }, epoch: 0, extensions: [] });'),
    '../types': typesUrl,
    '../ui': data('export function Modal({ title, children }) { return { type: "modal", props: { title, children } }; }'),
  }, src => src.replace("import './addHubModal.css';", '')));
  await i18n.withScope('modals', Promise.resolve());
  await i18n.setLocale('zh-CN');
  const fired = [];
  const tree = AddHubModal({
    close: () => fired.push('close'),
    canAdd: true,
    chooseTheme: patch => fired.push(patch),
    onOpenPair: () => fired.push('pair'),
    onOpenQr: () => fired.push('qr'),
    onOpenSsh: () => fired.push('ssh'),
    onOpenColab: () => fired.push('colab'),
    onAddCompute: () => fired.push('compute'),
    onAddPeripheral: () => fired.push('ext'),
  });
  const walk = node => !node ? [] : Array.isArray(node) ? node.flatMap(walk)
    : node.props?.children ? [node, ...walk(node.props.children)] : [node];
  const nodes = walk(tree);
  assert.equal(nodes.filter(n => n.type === 'section' && n.props.class === 'add-hub-card').length, 3);
  const byLabel = label => nodes.find(n => n.type === 'button' && walk(n).some(c => c === label || c.props?.children === label));
  for (const label of [i18n.t('addHubMobileQr'), i18n.t('pairHosts'), i18n.t('addHubSshBtn'), i18n.t('addHubColabBtn'), i18n.t('addHubLocalCompute'), i18n.t('startExtCenter')]) {
    const btn = byLabel(label);
    assert.ok(btn, label);
    btn.props.onClick();
  }
  assert.deepEqual(fired, ['qr', 'pair', 'ssh', 'colab', 'compute', 'ext']);
});
