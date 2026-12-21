import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import postcss from 'postcss';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import { apiUrl, i18n, moduleUrl, typesUrl } from './load.mjs';

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
const css = postcss.parse((await Promise.all(['style.css', 'cloud.css', 'views/room.css', 'views/theme.css'].map(read))).join('\n'));
function styles(selector, width = 1280) {
  const props = {};
  css.walkRules(rule => {
    const media = rule.parent.params || '';
    if (!rule.selectors.includes(selector) || +media.match(/min-width:\s*(\d+)/)?.[1] > width ||
        +media.match(/max-width:\s*(\d+)/)?.[1] < width) return;
    rule.walkDecls(d => { props[d.prop] = d.value; });
  });
  return props;
}

test('QA-029/060/002 artwork stays inside the hit target; only gutters expose the beams', () => {
  assert.equal(styles('.unit').overflow, 'clip');
  assert.equal(styles('.character').height, '100%');
  for (const type of ['strip', 'stage']) assert.equal(styles('.' + type + ' .character').top, '0');
  css.walkRules(rule => {
    if (/\.character\b/.test(rule.selector)) rule.walkDecls(d => {
      if (d.prop === 'height') assert.equal(d.value, '100%');
      if (d.prop === 'top') assert.equal(d.value, '0');
      if (d.prop === 'transform') assert.doesNotMatch(d.value, /scale|translateY/);
    });
    if (rule.selector.includes('.unit-surface')) rule.walkDecls('background', d => assert.doesNotMatch(d.value, /gradient/));
  });
  assert.equal(styles('.strip .emblem').background, 'none');
  assert.equal(styles('.strip .emblem')['mask-image'], 'none');
  assert.equal(styles('.beams')['z-index'], '0');
  assert.equal(styles('.is-revised .beams')['z-index'], undefined);
  for (const col of ['.device-col', '.relay']) {
    assert.equal(styles(col)['z-index'], '1');
    assert.equal(styles(col).background, 'var(--bg)');
  }
});

test('QA-003/006/049/051 desktop shell locks chrome, wraps navigation and gives the log remaining height', async () => {
  assert.equal(styles('.app').height, '100dvh');
  assert.equal(styles('.app').overflow, 'hidden');
  assert.equal(styles('main')['overflow-y'], 'auto');
  assert.equal(styles('.settings-sidebar').position, 'sticky');
  for (const width of [944, 1197, 1280, 1351, 1420]) {
    const nav = styles('.top nav', width);
    assert.equal(nav.width, '100%');
    assert.equal(nav['flex-wrap'], 'wrap');
    assert.equal(nav.height, 'auto');
    assert.equal(styles('.nav-empty-slot', width).flex, 'none');
    assert.equal(styles('.app .top nav button', width).flex, 'none');
  }
  assert.match(await read('App.tsx'), /<main key=\{tab\}/);
  assert.equal(styles('.is-rooms main').background, 'var(--bg)');
  for (const name of ['.room-layout', '.room-panel', '.room-feed', '.room-log']) {
    assert.equal(styles(name).flex, '1');
    assert.equal(styles(name)['min-height'], '0');
  }
  assert.equal(styles('.room-log')['overflow-y'], 'auto');
  assert.equal(styles('.room-feed form').flex, 'none');
});

test('QA-004 Ctrl+, returns to general and resets scroll even on repeated shortcuts', async () => {
  const { press } = await import(await moduleUrl('App.tsx', {}, src => `
    export function press(location, window) {
      const setAddMenu = pauseOnboarding, document = {querySelector: () => null};
      function pauseOnboarding() {}
      ${src.slice(src.indexOf('const openSettings ='), src.indexOf('const openExtensionSetup ='))}
      ${src.slice(src.indexOf('const onKeyDown ='), src.indexOf('if (addMenu) document.addEventListener'))}
      onKeyDown({ ctrlKey: true, key: ',', preventDefault() {} });
    }`));
  const { mount } = await import(await moduleUrl('views/ThemeView.tsx', {}, src => `
    export function mount(content, window, location) {
      const hash = location.hash, mcpCopySeq = {current: 0}, pendingTarget = {current: null}, flashTimer = {current: 0}, searchInput = {current: null};
      const section = 'general', jumpTick = 0, setSearchMod = () => {};
      const useEffect = f => f(), useLayoutEffect = f => f(), setHash = () => resetSection();
      ${src.slice(src.indexOf('function resetSection()'), src.lastIndexOf('useEffect(', src.indexOf('setSshOpen(false)')))}
    }`));
  const main = {}, heading = { focus(opts) { assert.ok(opts.preventScroll); this.focused = true; } };
  const panel = { closest: () => main, querySelector: () => heading };
  const location = { hash: '#settings/agents' }, win = new EventTarget();
  mount({ current: panel }, win, location);
  for (let i = 0; i < 2; i++) {
    main.scrollTop = panel.scrollTop = 800;
    heading.focused = false;
    press(location, win);
    assert.equal(location.hash, '#settings');
    if (!i) win.dispatchEvent(new Event('hashchange'));
    assert.deepEqual([main.scrollTop, panel.scrollTop, heading.focused], [0, 0, true]);
  }
});

test('QA-001/023 both locales place four agents and fleet labels without collisions in the SVG', async () => {
  const { meshGraph } = await import(await moduleUrl('meshGraph.ts', {
    './state': data('export const nodeIsOnline = n => n.online;'), './types': typesUrl,
    './topologyData': data('export const availability = () => "Online · RTT 20 ms", cardId = (n,a) => n.id + a.id;'),
  }));
  const { cloudLabels } = await import(await moduleUrl('DesktopCloud.tsx', {}, src =>
    src.slice(src.indexOf('export function cloudLabels'), src.indexOf('export const DesktopCloud'))));
  for (const lang of ['en', 'zh-CN']) {
    await i18n.setLocale(lang);
    for (const count of [1, 2, 3, 4, 6, 8]) {
      const [local, ...remotes] = Array.from({ length: count }, (_, i) => ({
        id: 'host-' + i, name: 'Workstation-' + i, online: true,
        adapters: ['codex', 'agy-acp', 'claude-code', 'deepseek'].map(id => ({ id, display_name: id === 'deepseek' ? 'DeepSeek Harness' : undefined })),
      }));
      const { nodes } = meshGraph({ local, remotes, tsLink: 'LAN', meshOnline: true, running: () => false }, false);
      const agents = nodes.filter(n => n.agent?.node === local.id);
      assert.equal(new Set(agents.map(n => [n.x, n.y].join())).size, 4);
      const labels = cloudLabels(nodes);
      assert.deepEqual(labels, cloudLabels(nodes));
      const occupied = [];
      nodes.forEach((n, i) => {
        assert.ok(labels[i], lang + ' ' + count + ' ' + n.id);
        const { x, y } = labels[i];
        const w = Math.max(n.host ? 54 : 0, n.label.length * 3.5, (n.info?.length || 0) * 3);
        const top = y - 11, bottom = y + (n.host ? 18 : 4);
        assert.ok(x >= w && x + w <= 960 && top > 28 && bottom < 406);
        for (const b of occupied) assert.ok(top >= b.bottom || bottom <= b.top || Math.abs(x - b.x) >= w + b.w, n.id + '/' + b.id);
        occupied.push({ x, w, top, bottom, id: n.id });
      });
    }
  }
  const light = styles(':root[data-theme=light] .cloud-stage');
  assert.ok(+light['--cloud-dim-edge'] >= .5 && +light['--cloud-dim-node'] >= .8);
});

test('QA-022 a mounted probe retranslates the same result without a new request', async () => {
  const api = data('export let calls = 0; export async function probeAgent(){ calls++; return {probe_status: "ready", latency_ms: 37}; }');
  const { show } = await import(await moduleUrl('UnitCards.tsx', { ...jsx, './types': typesUrl }, src => `
    import { t } from './i18n';
    import { probeLabel } from './types';
    const state = [], ScanLine = 'svg'; let cursor;
    function useState(init) {
      const i = cursor++;
      if (!(i in state)) state[i] = init;
      return [state[i], next => state[i] = next];
    }
    const useRef = () => useState({})[0], useLayoutEffect = () => {};
    ${src.slice(src.indexOf('function AgentProbe'), src.indexOf('export function AgentCard')).replace("'./views/setupApi'", JSON.stringify(api))}
    export function show() { cursor = 0; return AgentProbe({target: {}}).props.children; }`));
  await i18n.setLocale('en');
  show()[0].props.onClick();
  await setImmediate();
  const en = show()[1].props.children;
  assert.equal(en, i18n.t('latency', { ms: 37 }));
  await i18n.setLocale('zh-CN');
  assert.notEqual(show()[1].props.children, en);
  assert.equal(show()[1].props.children, i18n.t('latency', { ms: 37 }));
  assert.equal((await import(api)).calls, 1);
});

test('QA-046/047 disconnected projections never mutate the last mesh or duplicate native failures', async ctx => {
  globalThis.location = { hash: '#topology' };
  ctx.after(() => delete globalThis.location);
  const url = await moduleUrl('state.ts', { './api': apiUrl, './types': typesUrl }, src => src + '\nexport { update, applyMesh };');
  const state = await import(url);
  const { useTopology } = await import(await moduleUrl('topologyData.ts', {
    './hud': data('export const nodeRtt = () => "0 ms";'),
    './state': data(`export * from '${url}'; import {getState} from '${url}'; export const useStore = f => f(getState());`),
  }));
  const { banner } = await import(await moduleUrl('App.tsx', {}, src => `
    import { t } from './i18n';
    export function banner(state, native) {
      const useStore = f => f(state);
      ${src.slice(src.indexOf('const offline = useStore'), src.indexOf('const modeError ='))}
      return failure;
    }`));
  state.applyMesh({ local_setup: true, nodes: [{ id: 'desk', name: 'desk', online: true, adapters: ['codex'] }] });
  state.update({ connection: 'live' });
  for (const status of ['connected', 'error', 'reconnecting', 'restarting', 'connected']) {
    state.setHubStatus(status);
    const snapshot = state.getState();
    assert.equal(snapshot.connection, 'live');
    assert.equal(snapshot.hubOffline, status !== 'connected', status);
    assert.equal(state.telemetry(snapshot).online, status === 'connected' ? 1 : 0, status);
  }
  const saved = state.getState();
  for (const [connection, hubStatus] of [['offline', 'connected'], ['live', 'exited'], ['live', 'error']]) {
    state.update({ connection, hubStatus, meshError: 'Failed to fetch' });
    const view = useTopology();
    assert.equal(view.online, 0);
    assert.equal(view.meshOnline, false);
    assert.equal(view.local.online, false);
    assert.equal(view.tsLink, i18n.t('offline'));
    assert.equal(banner(state.getState(), false), i18n.t('hubLost'));
    assert.equal(!!banner(state.getState(), true), hubStatus === 'connected');
    assert.equal(state.getState().nodes, saved.nodes);
    assert.equal(state.getState().selection, saved.selection);
  }
  state.update({ demo: true });
  assert.equal(state.getState().hubOffline, false);
  state.update({ demo: false, connection: 'live', hubStatus: 'connected', meshError: '' });
  assert.equal(useTopology().online, 1);
  assert.ok(!banner(state.getState(), true));
});

test('QA-047 offline room choices and filter jump keep the cached panel mounted until recovery', async ctx => {
  const view = await import(await moduleUrl('views/RoomView.tsx', {
    ...jsx, 'preact/hooks': import.meta.resolve('preact/hooks'),
  }, src => `
    import { useEffect, useRef, useState } from 'preact/hooks';
    export const state = { mesh: {local_setup: true, can_check_update: true}, hubOffline: false };
    const useStore = f => f(state), isMobileClient = () => false, t = k => k, Notice = 'notice';
    const useSaved = (key, initial) => useState(({selected: 'a', moved: 'paused'})[key] ?? initial);
    const roomFilters = ['active'], markRoomsUnavailable = null;
    const roomRead = async () => ({rooms: [{id: 'b', status: 'active', title: 'B'}]});
    export const unmounted = [];
    export function RoomPanel({id}) {
      useEffect(() => () => { unmounted.push(id); }, []);
      return null;
    }
    ${src.slice(src.indexOf('function canWriteRooms('))}`));
  const root = {};
  globalThis.document = {};
  ctx.after(() => { render(null, root); delete globalThis.document; });
  const nodes = v => Array.isArray(v) ? v.flatMap(nodes) : v?.props ? [v, ...nodes(v.props.children)] : [];
  let tree;
  function Probe() {
    tree = nodes(view.default());
    return tree.find(v => v.type === view.RoomPanel) ?? null;
  }
  const draw = () => act(() => render(h(Probe), root));
  const choice = () => tree.find(v => v.props.class === 'room-choice').props;
  const jump = () => tree.find(v => v.type === 'button' && v.props.children === 'roomFilter_paused').props;
  // A native disabled button does not dispatch a click.
  const click = button => act(() => { if (!button.disabled) button.onClick(); });
  draw();
  await act(async () => { await setImmediate(); });
  assert.equal(choice().disabled, false);
  view.state.hubOffline = true;
  draw();
  assert.deepEqual([choice().disabled, jump().disabled], [true, true]);
  click(choice());
  click(jump());
  assert.equal(tree.find(v => v.type === view.RoomPanel).key, 'a');
  assert.deepEqual(view.unmounted, []);
  view.state.hubOffline = false;
  draw();
  assert.equal(jump().disabled, false);
  click(choice());
  assert.deepEqual(view.unmounted, ['a']);
  assert.equal(tree.find(v => v.type === view.RoomPanel).key, 'b');
});

test('QA-046/047 drop retains the snapshot while offline, blocks stale folder submits and room writes', async () => {
  const { check } = await import(await moduleUrl('views/DropView.tsx', {}, src => `
    export function check(state, saved) {
      const getState = () => state, useStore = f => f(state), useEffect = f => f();
      const {nodes, dropNode: selected, epoch, demo, switching} = state;
      const lastDone = 0, refresh = 0, setError = () => {}, setRecentError = setError, setDrag = setError;
      const setRecent = next => saved = next;
      ${src.slice(src.indexOf('const offline = useStore'), src.indexOf('const remote = !!node'))}
      ${src.slice(src.indexOf('useEffect(() => {', src.indexOf('setShareUploads(false)')), src.indexOf('function add(files:'))}
      let sent = false, pendingFolder = {nodeId: selected, files: ['one']};
      const add = () => sent = true, t = k => k, setPendingFolder = setError;
      ${src.slice(src.indexOf('function confirmFolder()'), src.indexOf('const targetCloud ='))}
      confirmFolder();
      return {canSend, sent, saved};
    }`));
  const saved = { node: 'a', data: { files: ['one'] } };
  const state = { hubOffline: true, dropNode: 'a', epoch: 1, nodes: [{ id: 'a', online: true, drop_enabled: true }] };
  assert.deepEqual(check(state, saved), { canSend: false, sent: false, saved });
  const { write } = await import(await moduleUrl('views/RoomView.tsx', {}, src => `
    const disabled = false, getState = () => ({hubOffline: true}), canWriteRooms = () => true;
    export ${src.slice(src.indexOf('const write: Actions'), src.indexOf('return <section class="room-ui room-layout"'))}
  `));
  assert.equal(await write(() => assert.fail('offline write')), false);
  const room = await read('views/RoomView.tsx');
  assert.match(room, /const disabled = offline \|\|/);
  assert.match(room, /!offline && listError && <Notice/);
  assert.match(room, /!offline && error && <Notice/);
});
