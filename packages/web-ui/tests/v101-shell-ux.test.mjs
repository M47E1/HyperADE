import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import postcss from 'postcss';
import { apiUrl, i18n, moduleUrl, typesUrl } from './load.mjs';

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
const primary = { local_setup: true, can_check_update: true, demo_mode: false };
const remote = { local_setup: false, can_check_update: false, demo_mode: false };

function locationFor(ctx) {
  globalThis.location = { origin: 'https://unit.test', hash: '#topology' };
  ctx.after(() => { delete globalThis.location; });
}

async function loadState(ctx, api = apiUrl) {
  locationFor(ctx);
  const url = await moduleUrl('state.ts', { './api': api, './types': typesUrl },
    src => src + '\nexport { applyMesh, update };');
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
  const hooks = data('export let cleanup; export const useEffect = fn => { cleanup = fn(); }, useState = x => [x, () => {}];');
  const { default: HubConnection } = await import(await moduleUrl('views/HubConnection.tsx', {
    ...jsx, 'preact/hooks': hooks, '../api': apiUrl, '../native': native,
    '../state': data('export const refreshMesh = () => {}, refreshTheme = () => {};'),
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

test('mesh errors translate browser network failures only; a good snapshot clears the banner', async ctx => {
  const state = await loadState(ctx);
  let message;
  ctx.mock.method(globalThis, 'fetch', async () => {
    if (message) throw new TypeError(message);
    return Response.json({ event_cursor: 18 });
  });
  for (const [locale, pattern] of [['en', /Reconnecting/], ['zh-CN', /正在重连/]]) {
    await i18n.setLocale(locale);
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

test('Ctrl+K uses exactly the shell pages in both locales, including read-only and denied rooms', async ctx => {
  locationFor(ctx);
  const { isMobileClient, roomNavTabs, navLayout } = await import(await moduleUrl('App.tsx', {},
    src => src.slice(src.indexOf('export function isMobileClient'), src.indexOf('export function homeHash'))));
  const { commandsFor, matchCommands } = await import(await moduleUrl('views/CommandPalette.tsx', {
    ...jsx, 'preact/hooks': import.meta.resolve('preact/hooks'), '../types': typesUrl,
    '../kit': data('export const lazy = load => load;'), '../ui': data('export const Modal = "dialog";'),
    '../state': data('export const getCommanderBusy = () => {}, getState = () => ({}), useStore = () => {}, selectCommander = () => {};'),
  }, src => src.replace("import './commandPalette.css';", '')));
  const app = await read('App.tsx');
  assert.match(app, /<CommandPalette[^]*?setup=\{canAdd \? setupActions : undefined\} slots=\{items\}/);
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
      const slots = navLayout(options.demo ? tabs : [...tabs, ext], options.compact);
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
  assert.notEqual(at(1280, '.mission-pill').cursor, 'pointer');
  assert.match(await read('views/TopologyView.tsx'), /<span class="mission-pill"/);
  css.walkDecls(({ prop, value }) => {
    assert.doesNotMatch(prop, /^border-(left|inline-start)\b/i);
    if (prop === 'box-shadow') assert.doesNotMatch(value, /\binset\s+[1-9][\d.]*\w+\s+0\b/);
  });
});
