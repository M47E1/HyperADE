import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { apiUrl, i18n, moduleUrl, typesUrl } from './load.mjs';

const read = name => readFile(new URL('../src/' + name, import.meta.url), 'utf8');
const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
const all = tree => Array.isArray(tree) ? tree.flatMap(all) : tree?.props ? [tree, ...all(tree.props.children)] : [];
const find = (tree, type) => all(tree).filter(v => v.type === type).map(v => v.props);
const cmd = await read('views/CommanderView.tsx');
const split = await read('views/SplitAgentPane.tsx');
const css = await read('ops.css');
const hooks = data(`
  let slots, cursor;
  export function mount(render) {
    const state = [];
    return () => { slots = state; cursor = 0; return render(); };
  }
  export function useState(value) {
    const i = cursor++, state = slots;
    if (!(i in state)) state[i] = value;
    return [state[i], next => { state[i] = next; }];
  }
  export const useId = () => 'heading', useRef = current => useState({current})[0];
  export function useEffect(fn) { slots[cursor++] ??= { cleanup: fn() }; }
  export let layout;
  export function useLayoutEffect(fn) { layout = fn; }
`);
const fixture = await import(hooks);
const app = await moduleUrl('App.tsx', {}, s => s.slice(s.indexOf('export function isMobileClient'), s.indexOf('type NavPage')));
const ui = await import(await moduleUrl('ui.tsx', {
  ...jsx, 'preact/hooks': hooks, './App': app,
  './openIcons': data('export const ChipIcon="i", CloseIcon="i"'),
  './uiCore': data('export const Notice="aside", themeAsset=String'),
}));

test('QA-005: only an idle, clean, outside-to-outside click dismisses; header stays pinned', async () => {
  const field = { value: '', defaultValue: '' };
  const controls = [field, { value: '300', defaultValue: '' }];
  const dialog = {
    getBoundingClientRect: () => ({ left: 20, top: 20, right: 90, bottom: 90 }),
    querySelectorAll: () => controls,
  };
  const event = (x, target = dialog) => ({ clientX: x, clientY: 50, target, currentTarget: dialog });
  let closes = 0, busy = false;
  const paint = fixture.mount(() => ui.Modal({ close: () => closes++, busy }));
  paint().ref.current = dialog;
  fixture.layout();
  const click = (down, up) => { paint().props.onPointerDown(down); paint().props.onClick(up); };
  click(event(50, field), event(5));
  click(event(50), event(5));
  click(event(5), event(50));
  busy = true;
  click(event(5), event(5));
  assert.equal(closes, 0);
  busy = false;
  click(event(5), event(5));
  assert.equal(closes, 1);
  field.value = 'unsaved';
  click(event(5), event(5));
  assert.equal(closes, 1);
  field.value = '';
  click(event(5), event(5));
  assert.equal(closes, 2);
  assert.match(await read('formControls.css'), /dialog \.dialog-heading\s*\{[^}]*position: sticky;[^}]*top: -22px;[^}]*background: linear-gradient\(var\(--panel\), var\(--panel\)\), var\(--bg\);/);
  assert.equal(cmd.match(/onPointerDown=\{dialogs.backdropDown\}/g).length, 2);
});

test('QA-011: compact palette supplement matches the App desktop policy in all 32 states', async ctx => {
  const { roomNavTabs } = await import(app);
  const state = data(`
    export const store = { nodes: [], selection: {}, mesh: { can_check_update: true }, extensions: [{ name: 'Extra' }] };
    export const getState = () => store, selectCommander = () => {}, getCommanderBusy = () => false, useStore = fn => fn(store);
  `);
  const { store } = await import(state);
  const { desktopTabs, default: Palette } = await import(await moduleUrl('views/CommandPalette.tsx', {
    ...jsx, 'preact/hooks': hooks, '../kit': data('export const lazy=fn=>fn;'), '../types': typesUrl, '../state': state,
    '../ui': data(`export { isMobileClient } from '${app}'; export const Modal="dialog";`),
  }, s => s.replace("import './commandPalette.css';", 'export { desktopTabs };')));
  for (let bits = 0; bits < 32; ++bits) {
    const opts = Object.fromEntries(['mobileClient', 'ready', 'demo', 'canCheck', 'roomsUnavailable']
      .map((key, i) => [key, Boolean(bits & (1 << i))]));
    assert.deepEqual(desktopTabs(opts), roomNavTabs(false, opts));
  }
  globalThis.document = {};
  globalThis.location = {};
  ctx.after(() => { delete globalThis.document; delete globalThis.location; });
  for (const base of [['commander'], ['commander', 'rooms', 'automations']]) {
    const slots = [...base, { ext: store.extensions[0], slot: {}, key: 'ext/test/0' }];
    const tree = fixture.mount(() => Palette({ slots, disabled: true, close() {} }))();
    const items = find(tree, 'button');
    for (const route of ['rooms', 'automations', 'ext/test/0']) {
      const matches = items.filter(b => b.children === (route.startsWith('ext') ? 'Extra' : i18n.t(route)));
      assert.equal(matches.length, 1);
      matches[0].onClick();
      assert.equal(location.hash, '#' + route);
    }
  }
});

test('QA-043/052: restore draft and selection after close, retry lost focus without stealing another focus', async ctx => {
  class Field {
    isConnected = true;
    selectionStart = 2;
    selectionEnd = 5;
    focus(opts) { assert.equal(opts.preventScroll, true); document.activeElement = this; }
    setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; }
  }
  const draft = new Field(), palette = new Field();
  let retry;
  Object.assign(globalThis, { document: { body: {}, activeElement: palette }, HTMLElement: Field,
    HTMLInputElement: Field, HTMLTextAreaElement: Field, requestAnimationFrame: fn => { retry = fn; } });
  ctx.after(() => {
    for (const k of ['document', 'HTMLElement', 'HTMLInputElement', 'HTMLTextAreaElement', 'requestAnimationFrame']) delete globalThis[k];
  });
  const ref = fixture.mount(() => ui.useDialog(draft))();
  ref.current = {
    showModal() { document.activeElement = this; draft.selectionStart = 0; },
    close() { document.activeElement = document.body; }, contains: () => false,
  };
  const unmount = fixture.layout();
  unmount();
  assert.equal(document.activeElement, draft);
  assert.equal(draft.selectionStart, 2);
  draft.selectionStart = 0;
  retry();
  assert.equal(draft.selectionStart, 0);
  document.activeElement = document.body;
  retry();
  assert.equal(document.activeElement, draft);
  document.activeElement = palette;
  retry();
  assert.equal(document.activeElement, palette);
  assert.match(cmd, /searchTrigger.current = document.activeElement;\s*setGlobalSearch\(true\)/);
  assert.match(await read('views/CommandPalette.tsx'), /<GlobalSearchModal [^>]*trigger=\{trigger.current\}/);
  const preview = await read('ReplyArtifacts.tsx');
  assert.match(preview, /sandbox="allow-scripts"/);
  assert.doesNotMatch(preview, /allow-same-origin/);
  assert.match(preview, /autoFocus aria-keyshortcuts="Escape"/);
  assert.match(preview, /event.source === dialog.querySelector\('iframe'\)\?\.contentWindow/);
  assert.match(preview, /backdropClick\(e\)/);
});

test('QA-015: revalidation clears the previous invalid name on input and blur', async () => {
  const { validateProjectName } = await import(await moduleUrl('views/CommanderView.tsx', {}, s =>
    'export ' + s.slice(s.indexOf('function validateProjectName'), s.indexOf('function checkProjectName'))));
  assert.equal(validateProjectName('  '), 'projectRequired');
  for (const value of ['bad.', 'bad/name', 'bad\\name', 'bad%name']) assert.equal(validateProjectName(value), 'projectInvalidName');
  assert.equal(validateProjectName(' fixed '), undefined);
  assert.match(cmd, /onInput=\{event => checkProjectName.*onBlur=\{event => checkProjectName/);
});

test('QA-052: only the active sandbox can request preview exit; listeners are removed on close', async ctx => {
  const { listen } = await import(await moduleUrl('ReplyArtifacts.tsx', {}, s =>
    'export function listen(ref, close, window) {' + s.slice(s.indexOf('const dialog = ref.current'), s.indexOf('}, [close]);')) + '}'));
  const listeners = new Map(), frame = {};
  let closes = 0;
  const cleanup = listen({ current: { open: true, querySelector: () => ({ contentWindow: frame }) } },
    () => closes++, {
      addEventListener: (key, cb) => listeners.set(key, cb),
      removeEventListener: (key, cb) => { assert.equal(listeners.get(key), cb); listeners.delete(key); },
    });
  ctx.after(cleanup);
  listeners.get('message')({ source: {}, data: 'preview:close' });
  listeners.get('message')({ source: frame, data: 'other' });
  assert.equal(closes, 0);
  listeners.get('message')({ source: frame, data: 'preview:close' });
  assert.equal(closes, 1);
  listeners.get('keydown')({ key: 'Escape', preventDefault() {} });
  assert.equal(closes, 2);
});

test('QA-016/017: focus slots reserve space and split composers size to the wrapped hint', () => {
  for (const source of [cmd, split]) {
    assert.match(source, /class="badge cmd-focus-badge" aria-hidden=/);
    assert.match(source, /cmd-input-mirror[^\n]+: placeholder\}/);
  }
  assert.match(css, /\.cmd-focus-badge\[aria-hidden=true\]\s*\{\s*visibility: hidden/);
  assert.match(css, /textarea::placeholder\s*\{\s*white-space: pre-wrap/);
  assert.match(css, /content: attr\(data-token\)/);
  assert.match(cmd, /codex: 'CDX', 'claude-code': 'CLD'/);
});

test('QA-017: the four-engine strip exposes all compact labels and wraps at 238px', async () => {
  const { strip } = await import(await moduleUrl('views/CommanderView.tsx', jsx, s => `
    import { t } from '../i18n';
    ${s.slice(s.indexOf('const shortAdapter ='), s.indexOf('const attachmentSize ='))}
    export function strip(adapters) {
      const node = { adapters }, target = { adapter: 'codex' }, sidebarLocked = false;
      return ${s.slice(s.indexOf('<div class="cmd-pill-strip is-engine"'), s.indexOf('</div>}', s.indexOf('<div class="cmd-pill-strip is-engine"')) + 6)};
    }
  `));
  const buttons = find(strip(['codex', 'claude-code', 'agy-acp', 'dsh'].map(id => ({ id }))), 'button');
  assert.deepEqual(buttons.map(b => b['data-token']), ['CDX', 'CLD', 'AGY', 'DSH']);
  for (const b of buttons) {
    assert.equal(b.title, b['aria-label']);
    assert.equal(find(b.children, 'span')[0].children, b.title);
  }
  const narrow = css.slice(css.indexOf('@container (max-width:280px)'), css.indexOf('  .cmd-switch button i {'));
  assert.match(narrow, /\.cmd-pill-strip\.is-engine\s*\{[^}]*flex-wrap: wrap/);
  assert.match(narrow, /\.cmd-pill-strip\.is-engine\) button\[data-token\] span\s*\{\s*display: none/);
  assert.match(narrow, /\.cmd-pill-strip\.is-engine\) button\[data-token\]::after\s*\{\s*content: attr\(data-token\)/);
});

const { ModelPicker, ApprovalCard } = await import(await moduleUrl('views/CommanderView.tsx', jsx, s =>
  "import { t, translationFailed } from '../i18n';\n" + s.slice(s.indexOf('export function ModelPicker'), s.indexOf('async function submitApproval'))));

test('QA-021/027: effort and login diagnostics follow the current locale, not backend prose', async () => {
  const api = await import(await moduleUrl('views/setupApi.ts', { '../api': apiUrl }));
  const { ApiError } = await import(apiUrl);
  for (const lang of ['en', 'zh-CN']) {
    await i18n.setLocale(lang);
    const catalog = { models: [{ id: 'm', efforts: ['low', 'medium', 'high'], default_effort: 'high' }] };
    const options = find(find(ModelPicker({ catalog, model: 'm', effort: 'medium' }), 'select')[1].children, 'option');
    assert.deepEqual(options.map(o => [o.children].flat().join('')), ['high', 'low', 'medium'].map(level => i18n.t('effort') + ' · ' + level));
    const item = { status: 'needs_login', hint: 'raw backend', login_cmd: 'codex login' };
    assert.equal(api.diagnosticReason(item), lang === 'en' ? 'Not signed in. Run codex login' : '尚未登录，请运行 codex login');
    assert.equal(api.diagnosticReason({ ...item, login_cmd: '' }), i18n.t('cliLoginTarget'));
    assert.equal(api.setupError(new ApiError(400, 'raw backend', 'unsafe_directory')),
      lang === 'en' ? 'Enter a local absolute directory path.' : '请输入本机绝对目录路径。');
  }
});

test('QA-027: a completed probe rerenders in the new locale without probing again', async () => {
  const setup = await moduleUrl('views/setupApi.ts', { '../api': apiUrl });
  const { NodeAgents } = await import(await moduleUrl('views/AgentManagerModal.tsx', {
    ...jsx, 'preact/hooks': hooks, '../types': typesUrl, '../native': data('export const isNative=()=>false'),
    '../nativePicker': data('export const pickExecutable=null'), '../ui': data('export const Modal="dialog", Notice="aside"'),
    '../state': data('export const useStore=null, refreshMesh=()=>{}'),
    './setupApi': data(`
      export { diagnosticReason, setupError } from '${setup}';
      export const changeAgentPath=null, changeNodeAcp=null, rescanNode=null;
      export const readAgentSetup=async()=>({diagnostics:[{id:'codex',status:'needs_login',login_cmd:'codex login',executable_path:'cli.exe'}]});
      export const probeAgent=async()=>({probe_status:'needs_login', latency_ms:17, message:'raw backend'});
    `),
  }, s => s + '\nexport { NodeAgents };'));
  await i18n.setLocale('en');
  const paint = fixture.mount(() => NodeAgents({ id: 'desk', tab: 'builtin' }));
  paint();
  await Promise.resolve();
  assert.equal(find(paint(), 'small')[0].children, 'Not signed in. Run codex login · cli.exe');
  find(paint(), 'button').find(b => b.children === i18n.t('probe')).onClick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(find(paint(), 'p')[0].children, 'Sign in · 17ms · Not signed in. Run codex login');
  await i18n.setLocale('zh-CN');
  assert.equal(find(paint(), 'p')[0].children, i18n.t('login') + ' · 17ms · 尚未登录，请运行 codex login');
});

const { ComposerPreferences, TemplateEditor } = await import(await moduleUrl('views/ComposerSuggest.tsx',
  { ...jsx, 'preact/hooks': hooks }, s => `
  import { useState, useEffect, useLayoutEffect } from 'preact/hooks';
  import { t } from '../i18n';
  const Modal = 'modal', Notice = 'aside';
  const readTemplates = async () => [{ id:'a', trigger:'one', label:'One', body:'Body' }];
  const saveTemplate = async item => item;
  const readStt = async () => ({enabled:false, base_url:'', model:'m', allow_loopback:false, has_api_key:true});
  const saveStt = async config => config;
  ${s.slice(s.indexOf('const blank ='))}
  export { TemplateEditor };
`));

async function slashDialog() {
  let closed = false;
  const prefs = fixture.mount(() => ComposerPreferences({ close: () => { closed = true; } }));
  const editors = prefs().props.children.props.children.map(v => {
    const render = fixture.mount(() => v.type(v.props));
    return () => { const view = render(); fixture.layout(); return view; };
  });
  const [template, speech] = editors;
  template(); speech();
  await Promise.resolve();
  find(template(), 'select')[0].onChange({ currentTarget: { value: 'a' } });
  let modalProps;
  const modal = fixture.mount(() => ui.Modal(modalProps).props);
  const dialog = { getBoundingClientRect: () => ({ left: 20, top: 20, right: 90, bottom: 90 }) };
  const event = { target: dialog, currentTarget: dialog, clientX: 1, clientY: 1 };
  function backdrop() {
    template(); speech();
    modalProps = prefs().props;
    const props = modal();
    props.onPointerDown(event);
    props.onClick(event);
    return closed;
  }
  return { template, speech, prefs, backdrop };
}

test('QA-005: selecting an existing slash template is navigation, not an edit', async () => {
  const { template, backdrop } = await slashDialog();
  assert.equal(find(template(), 'textarea')[0].value, 'Body');
  assert.equal(backdrop(), true);
});

test('QA-005: unsaved and saving templates block the backdrop; a successful save unlocks it', async () => {
  const { template, prefs, backdrop } = await slashDialog();
  find(template(), 'textarea')[0].onInput({ currentTarget: { value: 'new body' } });
  assert.equal(backdrop(), false);
  const pending = find(template(), 'button')[0].onClick();
  assert.equal(backdrop(), false);
  assert.equal(prefs().props.busy, true);
  await pending;
  assert.equal(backdrop(), true);
});

test('QA-005: speech changes and saving independently block the slash backdrop', async () => {
  const { speech, prefs, backdrop } = await slashDialog();
  find(speech(), 'input')[4].onChange({ currentTarget: { checked: true } });
  assert.equal(backdrop(), false);
  find(speech(), 'input')[4].onChange({ currentTarget: { checked: false } });
  speech();
  assert.equal(prefs().props.dirty, false);
  const pending = find(speech(), 'button')[0].onClick();
  assert.equal(backdrop(), false);
  await pending;
  assert.equal(backdrop(), true);
});

test('QA-030: each field invalidates Saved; cancelling a switch preserves selection and edits', async ctx => {
  globalThis.window = { confirm: () => false };
  ctx.after(() => { delete globalThis.window; });
  const paint = fixture.mount(() => TemplateEditor({}));
  paint();
  await Promise.resolve();
  const select = target => find(paint(), 'select')[0].onChange({ currentTarget: target });
  select({ value: 'a' });
  for (const [type, index, value] of [['input', 0, 'two'], ['input', 1, 'Two'], ['textarea', 0, 'Text']]) {
    await find(paint(), 'button')[0].onClick();
    assert.equal(find(paint(), 'small')[0].children, i18n.t('composerSaved'));
    find(paint(), type)[index].onInput({ currentTarget: { value } });
    assert.equal(find(paint(), 'small')[0].children, i18n.t('templateUnsaved'));
    const target = { value: '' };
    select(target);
    assert.equal(target.value, 'a');
    assert.equal(find(paint(), type)[index].value, value);
  }
  window.confirm = () => true;
  select({ value: '' });
  assert.equal(find(paint(), 'textarea')[0].value, '');
});

test('QA-055: SSE text is visible once, both feeds follow new approvals and late loads', () => {
  const text = 'Approve simulated action?';
  for (const approval of [{ text }, { text, reason: text }, { text, message: text }]) {
    const card = ApprovalCard({ approval });
    assert.deepEqual(find(card, 'p').map(p => p.children), [text]);
    assert.equal(find(card, 'button').length, 2);
  }
  for (const source of [cmd, split]) {
    assert.match(source, /if \(latestRequest\) pinned.current = true/);
    assert.match(source, /requestAnimationFrame\(scrollToEnd\)/);
    assert.match(source, /onLoadCapture=\{scrollToEnd\}/);
  }
  assert.match(css, /\.cmd-turns:has\(> .approval\)[^}]+scroll-padding-bottom: 20px/);
});
