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
const hooks = import.meta.resolve('preact/hooks');

const walk = v => !v ? [] : Array.isArray(v) ? v.flatMap(walk) : v?.props ? [v, ...walk(v.props.children)] : [v];

function setupEnv(ctx) {
  const prev = {
    window: globalThis.window,
    document: globalThis.document,
    location: globalThis.location,
    localStorage: Object.getOwnPropertyDescriptor(globalThis, 'localStorage'),
  };
  const win = Object.assign(new EventTarget(), { setTimeout, clearTimeout, focus: ctx.mock.fn() });
  const ls = new Map();
  globalThis.window = win;
  globalThis.document = Object.assign(new EventTarget(), { visibilityState: 'visible' });
  globalThis.location = { origin: 'https://unit.test', hash: '#topology' };
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: {
      getItem: k => ls.get(k) ?? null,
      setItem: (k, v) => ls.set(k, String(v)),
      removeItem: k => ls.delete(k),
    },
  });
  ctx.after(() => {
    globalThis.window = prev.window;
    globalThis.document = prev.document;
    globalThis.location = prev.location;
    if (prev.localStorage) Object.defineProperty(globalThis, 'localStorage', prev.localStorage);
    else delete globalThis.localStorage;
  });
  return { win, ls };
}

test('v1.3 Wave 3 shell chrome: Start button without +, v1.4.0 global badge, Swarm (Beta) nav, v8 skewed swatches, no sprite pill', async () => {
  const app = await read('App.tsx');
  const topbar = await read('views/TopbarTools.tsx');
  const style = postcss.parse(await read('style.css'));
  const shellCss = await read('shellActions.css');

  // Version & global bottom-right badge
  assert.match(app, /<b>Hyper <span>ADE<\/span><\/b><small>v1\.4\.0<\/small>/);
  assert.match(app, /!mobile && tab !== 'topology' && <span class="app-version-badge"/);
  await i18n.setLocale('zh-CN');
  assert.equal(i18n.t('footer'), 'Hyper ADE　·　v1.4.0');
  assert.equal(i18n.t('rooms'), '蜂群（测试中）');
  assert.equal(i18n.t('roomsShort'), '蜂群');
  assert.equal(i18n.t('startHub'), '开始');
  assert.ok(!i18n.t('startHub').includes('+'));
  await i18n.setLocale('en');
  assert.equal(i18n.t('footer'), 'Hyper ADE　·　v1.4.0');
  assert.equal(i18n.t('rooms'), 'Swarm (Beta)');
  assert.equal(i18n.t('roomsShort'), 'Swarm');
  assert.equal(i18n.t('startHub'), 'Start');

  // Topbar search button merged into Start; Ctrl+K opens Start hub with focusSearch=true
  assert.doesNotMatch(app, /shell-search-btn/);
  assert.match(app, /openStartHub\(false\)/);
  assert.match(app, /if \(key === 'k'\) \{\s*event\.preventDefault\(\);\s*openStartHub\(true\);/);
  assert.match(app, /rooms: page\('rooms', 'roomsShort'/);

  // Lazy boundaries preserved (no static imports of heavy views/search in App.tsx)
  assert.doesNotMatch(app, /from '\.\/views\/(?:settingsSearch|AddHubModal|OnboardingModal|CommandPalette|AutomationsView|RoomView)'/);

  // Sprite quick pill completely removed
  assert.doesNotMatch(topbar, /showSpritePill|revealSpritePill|sprite-quick-pill/);
  assert.doesNotMatch(shellCss, /sprite-quick-pill/);
  assert.doesNotMatch(await read('style.css'), /sprite-quick-pill/);
  assert.match(topbar, /<Check size=\{12\}\/>/);

  // v8.0 skewed parallelogram theme dots & global badge styles
  const rule = sel => {
    const out = {};
    style.walkRules(r => { if (r.selectors.includes(sel)) r.walkDecls(d => { out[d.prop] = d.value.trim(); }); });
    return out;
  };
  const dot = rule('.theme-dot');
  assert.equal(dot.width, '25px');
  assert.equal(dot.height, '24px');
  assert.equal(dot['border-radius'], '3px');
  assert.equal(dot.transform, 'skewX(-14deg)');
  assert.equal(dot['clip-path'], 'none');
  assert.equal(rule('.theme-dot svg').transform, 'skewX(14deg)');
  const mobDot = rule('.app.is-mobile .theme-dot');
  assert.equal(mobDot.width, '21px');
  assert.equal(mobDot.height, '20px');
  const badge = rule('.app-version-badge');
  assert.equal(badge.position, 'fixed');
  assert.equal(badge['pointer-events'], 'none');
});

test('Start hub (AddHubModal) supports 3 layers, default-agent new chat, live theme/sprite toggles, canAdd gating, and bottom live search', async ctx => {
  await i18n.withScope('modals', Promise.resolve());
  await i18n.withScope('commander', Promise.resolve());
  await i18n.setLocale('zh-CN');
  const { ls } = setupEnv(ctx);

  const storeMod = data(`
    export const state = {
      nodes: [
        { id: 'local', name: 'Local', transport: 'loopback', online: true, adapters: [
          { id: 'codex', probe_status: 'ready', online: true },
          { id: 'claude-code', probe_status: 'ready', online: true },
        ] },
      ],
      selection: { node: 'local', adapter: 'codex', workspace: 'w', thread: 't1' },
      theme: { preset: 'dark', sprite_enabled: true },
      epoch: 1,
      extensions: [],
    };
    export const selected = [];
    export const getState = () => state;
    export const getCommanderBusy = () => '';
    export const selectCommander = s => selected.push(s);
    export const useStore = f => f(state);
  `);
  const { state, selected } = await import(storeMod);
  const searchMod = await moduleUrl('views/settingsSearch.ts', {
    '../i18n/settings/en': await moduleUrl('i18n/settings/en.ts'),
    '../i18n/settings/zh-CN': await moduleUrl('i18n/settings/zh-CN.ts'),
  });
  const paletteMod = await moduleUrl('views/CommandPalette.tsx', {
    ...jsx, 'preact/hooks': hooks, '../kit': data('export const lazy = load => load;'),
    '../types': typesUrl, '../state': storeMod, '../ui': data('export const Modal = "modal";'),
    '../routeApi': data('export const readThreads = async () => ({ threads: [] });'),
  }, src => src.replace("import './commandPalette.css';", ''));

  const { default: AddHubModal, pickDefaultChatTarget } = await import(await moduleUrl('views/AddHubModal.tsx', {
    ...jsx, 'preact/hooks': hooks,
    '../icons': await moduleUrl('icons.tsx', jsx),
    '../kit': data('export const lazy = load => load;'),
    '../onboarding': await moduleUrl('onboarding.ts'),
    '../routeApi': data('export const readThreads = async () => ({ threads: [] });'),
    '../state': storeMod,
    '../types': typesUrl,
    '../ui': data('export function Modal({ title, children }) { return { type: "modal", props: { title, children } }; }'),
    './CommandPalette': paletteMod,
    './settingsSearch': searchMod,
    './GlobalSearchModal': data('export default function GlobalSearchModal() { return { type: "global-search", props: {} }; }'),
  }, src => src
    .replace("import './addHubModal.css';", '')
    .replace("withScope('commander', import('./CommandPalette'))", `import(${JSON.stringify(paletteMod)})`)
    .replace("import('./settingsSearch')", `import(${JSON.stringify(searchMod)})`)));

  // Default agent resolution prioritizes hyperade-default-agent
  assert.deepEqual(pickDefaultChatTarget(state.nodes, state.selection, 'claude-code'), {
    node: 'local', adapter: 'claude-code', workspace: '', thread: '', intent: 'new',
  });
  assert.deepEqual(pickDefaultChatTarget(state.nodes, state.selection, 'nonexistent'), {
    node: 'local', adapter: 'codex', workspace: '', thread: '', intent: 'new',
  });

  const root = { nodeType: 1, childNodes: [], appendChild() {}, removeChild() {}, insertBefore() {} };
  const calls = [];
  let tree;
  function Probe({ canAdd }) {
    tree = AddHubModal({
      close: () => calls.push('close'),
      canAdd,
      chooseTheme: patch => calls.push(patch),
      slots: ['topology', 'commander', 'rooms', 'automations', 'drop'],
      onOpenPair: () => calls.push('pair'),
      onOpenQr: () => calls.push('qr'),
      onOpenSsh: () => calls.push('ssh'),
      onOpenColab: () => calls.push('colab'),
      onAddCompute: () => calls.push('compute'),
      onAddPeripheral: () => calls.push('ext'),
    });
    return null;
  }

  // Non-canAdd mode: hides Layer 2 (Connect), keeps Layers 1 & 3 + bottom search
  act(() => render(h(Probe, { canAdd: false }), root));
  await setImmediate();
  assert.equal(walk(tree).filter(n => n.type === 'section' && n.props?.class === 'add-hub-card').length, 2);

  // canAdd=true: renders all 3 layers
  act(() => render(h(Probe, { canAdd: true }), root));
  await setImmediate();
  assert.equal(walk(tree).filter(n => n.type === 'section' && n.props?.class === 'add-hub-card').length, 3);

  // Live theme & sprite buttons do NOT close the modal
  const findBtn = label => walk(tree).find(n => n.type === 'button' && walk(n).some(c => c === label || c.props?.children === label));
  act(() => findBtn(i18n.t('geek')).props.onClick());
  act(() => findBtn(i18n.t('startSpriteOn')).props.onClick());
  assert.deepEqual(calls, [{ preset: 'geek' }, { sprite_enabled: false }]);

  // New AI chat uses saved hyperade-default-agent
  ls.set('hyperade-default-agent', 'claude-code');
  act(() => findBtn(i18n.t('startNewChat')).props.onClick());
  assert.equal(selected.at(-1).adapter, 'claude-code');
  assert.equal(selected.at(-1).intent, 'new');
  assert.equal(location.hash, '#commander');
  assert.equal(calls.at(-1), 'close');

  // Typing in bottom search hides all 3 layers and shows matching commands + settings + full-text entry
  const searchInput = () => walk(tree).find(n => n.type === 'input' && n.props?.type === 'search');
  act(() => searchInput().props.onInput({ currentTarget: { value: '飞书' } }));
  assert.equal(walk(tree).filter(n => n.type === 'section' && n.props?.class === 'add-hub-card').length, 0);
  const options = walk(tree).filter(n => n.props?.role === 'option');
  assert.ok(options.length >= 2, 'should include matching Feishu setting + full-text search');
  assert.ok(options.some(o => walk(o).some(c => typeof c === 'string' && c.includes('推送'))));
  assert.ok(options.some(o => walk(o).some(c => c === i18n.t('startFullTextSearch'))));

  // Escape with query clears query and restores all 3 layers without closing
  const beforeCloseCount = calls.filter(c => c === 'close').length;
  act(() => searchInput().props.onKeyDown({ key: 'Escape', preventDefault() {} }));
  assert.equal(walk(tree).filter(n => n.type === 'section' && n.props?.class === 'add-hub-card').length, 3);
  assert.equal(calls.filter(c => c === 'close').length, beforeCloseCount);

  // Escape when empty closes modal
  act(() => searchInput().props.onKeyDown({ key: 'Escape', preventDefault() {} }));
  assert.equal(calls.filter(c => c === 'close').length, beforeCloseCount + 1);
  act(() => render(null, root));
});

test('3-step x 2-card OnboardingModal persists default agent, worktree habit, desktop notify, auto-update, and native shell prefs', async ctx => {
  await i18n.withScope('modals', Promise.resolve());
  await i18n.setLocale('zh-CN');
  const { win, ls } = setupEnv(ctx);

  const nativeMod = data('export let isNativeFlag = true; export const sent = [], isNative = () => isNativeFlag, post = m => sent.push(m); export const setNative = v => { isNativeFlag = v; };');
  const { sent, setNative } = await import(nativeMod);
  const stateMod = data(`
    export const state = {
      theme: { preset: 'dark', sprite_enabled: true, sprite_model: 'codex' },
      nodes: [{ id: 'local', transport: 'loopback', adapters: [
        { id: 'codex', probe_status: 'ready', online: true },
        { id: 'agy-acp', probe_status: 'ready', online: true },
      ] }],
    };
    export const useStore = f => f(state);
  `);
  const { default: OnboardingModal } = await import(await moduleUrl('views/OnboardingModal.tsx', {
    ...jsx, 'preact/hooks': hooks,
    '../hud': data('export const Emblem = "emblem";'),
    '../icons': await moduleUrl('icons.tsx', jsx),
    '../native': nativeMod,
    '../onboarding': await moduleUrl('onboarding.ts'),
    '../state': stateMod,
    '../types': typesUrl,
    '../ui': data('export function Modal({ title, children }) { return { type: "modal", props: { title, children } }; } export const Notice = "notice";'),
    '../updatePreferences': await moduleUrl('updatePreferences.ts'),
  }, src => src.replace("import './onboarding.css';", '')));

  const root = { nodeType: 1, childNodes: [], appendChild() {}, removeChild() {}, insertBefore() {} };
  const themePatches = [];
  let tree;
  function Probe({ step }) {
    tree = OnboardingModal({
      open: true, step,
      onStepChange: () => {}, onPause: () => {}, onComplete: () => {},
      disabled: false, chooseTheme: patch => themePatches.push(patch),
    });
    return null;
  }

  // Step 0: exactly 2 cards (Theme + Visual Style)
  act(() => render(h(Probe, { step: 0 }), root));
  assert.equal(walk(tree).filter(n => n.type === 'section' && n.props?.class?.includes('onboarding-card')).length, 2);
  const findBtn = label => walk(tree).find(n => n.type === 'button' && walk(n).some(c => c === label || c.props?.children === label));
  act(() => findBtn(i18n.t('light')).props.onClick());
  act(() => findBtn(i18n.t('onboardStyleMinimal')).props.onClick());
  assert.deepEqual(themePatches, [{ preset: 'light' }, { sprite_enabled: false }]);

  // Step 1: exactly 2 cards (Local Agents + Edit Habit), writes frozen localStorage keys
  act(() => render(h(Probe, { step: 1 }), root));
  assert.equal(walk(tree).filter(n => n.type === 'section' && n.props?.class?.includes('onboarding-card')).length, 2);
  act(() => findBtn('Antigravity').props.onClick());
  assert.equal(ls.get('hyperade-default-agent'), 'agy-acp');
  act(() => findBtn(i18n.t('onboardSafeModeTitle')).props.onClick());
  assert.equal(ls.get('hyperade:isolated-worktree'), 'false');
  act(() => findBtn(i18n.t('onboardAutoModeTitle')).props.onClick());
  assert.equal(ls.get('hyperade:isolated-worktree'), 'true');

  // Step 2 (Native): exactly 2 cards, requests get_shell_prefs and sends tray/shortcut commands + persists notify/auto-update
  act(() => render(h(Probe, { step: 2 }), root));
  assert.equal(walk(tree).filter(n => n.type === 'section' && n.props?.class?.includes('onboarding-card')).length, 2);
  assert.ok(sent.includes('get_shell_prefs'));
  act(() => win.dispatchEvent(new CustomEvent('hyperade:shell-prefs', { detail: { close_to_tray: true, shortcut: false } })));
  const switches = () => walk(tree).filter(n => n.type === 'input' && n.props?.class === 'ios-switch');
  assert.equal(switches().length, 4);
  act(() => switches()[0].props.onChange({ currentTarget: { checked: false } }));
  act(() => switches()[1].props.onChange({ currentTarget: { checked: true } }));
  act(() => switches()[2].props.onChange({ currentTarget: { checked: false } }));
  act(() => switches()[3].props.onChange({ currentTarget: { checked: false } }));
  assert.ok(sent.includes('set_close_action:exit'));
  assert.ok(sent.includes('set_shortcut:on'));
  assert.equal(ls.get('hyperade-desktop-notify'), '0');
  assert.equal(ls.get('hyperade-auto-check-updates'), '0');

  // Step 2 (Web): shows gentle browser hint instead of native tray/shortcut switches
  act(() => render(null, root));
  setNative(false);
  act(() => render(h(Probe, { step: 2 }), root));
  assert.equal(switches().length, 2);
  assert.ok(walk(tree).some(n => n.props?.children === i18n.t('onboardWebBgHint')));
  act(() => render(null, root));
});

test('SSE automation.run_finished passes allowlist, dispatches from hub only, and validates target/navigate hashes', async ctx => {
  const { win } = setupEnv(ctx);
  const { watchEvents } = await import(apiUrl);
  const { automationTargetHash, isAllowedNavigateHash } = await import(await moduleUrl('App.tsx', {}, src =>
    src.slice(src.indexOf('export function pushTarget'), src.indexOf('export interface SetupActions'))));

  // Target hash validation (positive + adversarial)
  assert.equal(
    automationTargetHash({ target_kind: 'thread', node_id: 'local', adapter_id: 'codex', thread_id: 'thr_123' }),
    '#commander?node=local&adapter=codex&thread=thr_123',
  );
  assert.equal(automationTargetHash({ target_kind: 'room' }), '#rooms');
  assert.equal(automationTargetHash({ target_kind: 'unknown' }), '#automations');
  assert.equal(
    automationTargetHash({ target_kind: 'thread', node_id: 'local', adapter_id: 'codex', thread_id: 'secret_token_1' }),
    '#automations',
    'sensitive token-like thread id must fall back safely',
  );

  // Allowed navigate hash validation
  for (const ok of ['#topology', '#rooms', '#automations', '#settings/appearance', '#commander?node=local&adapter=codex&thread=abc123']) {
    assert.equal(isAllowedNavigateHash(ok), true, ok);
  }
  for (const bad of ['javascript:alert(1)', 'https://evil.test', '#unknown', '#commander?node=a&adapter=b&thread=sk-secret123', null]) {
    assert.equal(isAllowedNavigateHash(bad), false, String(bad));
  }

  // SSE allowlist admits automation.run_finished
  let writer;
  ctx.mock.method(globalThis, 'fetch', async (_, { signal }) => {
    const { readable, writable } = new TransformStream();
    const w = writer = writable.getWriter();
    signal?.addEventListener('abort', () => { void w.abort().catch(() => {}); }, { once: true });
    return new Response(readable, { headers: { 'Content-Type': 'text/event-stream' } });
  });
  const seen = [];
  const stop = watchEvents(e => seen.push(e), () => {}, async () => {});
  ctx.after(stop);
  await setImmediate();
  await setImmediate();
  const payload = { auto_name: '晨报', status: 'ok', target_kind: 'room', notify_desktop: true };
  await writer.write(new TextEncoder().encode(
    `data: ${JSON.stringify({ seq: 1, type: 'automation.run_finished', node_id: 'hub', adapter_id: 'system', ts: '2026-12-21T01:00:00Z', payload })}\n\n`,
  ));
  await setImmediate();
  await setImmediate();
  assert.equal(seen.length, 1);
  assert.equal(seen[0].type, 'automation.run_finished');
  assert.deepEqual(seen[0].payload, payload);

  // state.ts dispatches automation.run_finished only when fromHub && !demo
  const stateMod = await import(await moduleUrl('state.ts', { './api': apiUrl, './types': typesUrl },
    src => src + '\nexport { applyMesh }; // wave3-auto'));
  const received = [];
  win.addEventListener('automation.run_finished', e => received.push(e.detail));
  stateMod.applyMesh({ nodes: [], demo_mode: false });
  const closeStateStream = stateMod.connectEvents(stateMod.getState().epoch);
  ctx.after(closeStateStream);
  await setImmediate();
  await setImmediate();
  await writer.write(new TextEncoder().encode(
    `data: ${JSON.stringify({ seq: 2, type: 'automation.run_finished', node_id: 'peer', adapter_id: 'system', ts: '2026-12-21T01:01:00Z', payload })}\n\n` +
    `data: ${JSON.stringify({ seq: 3, type: 'automation.run_finished', node_id: 'hub', adapter_id: 'system', ts: '2026-12-21T01:02:00Z', payload })}\n\n`,
  ));
  await setImmediate();
  await setImmediate();
  assert.equal(received.length, 1, 'non-hub automation.run_finished must be ignored');
  assert.deepEqual(received[0], payload);
});
