import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

for (const scope of ['settings', 'modals', 'drop', 'room']) await i18n.withScope(scope, Promise.resolve());
await i18n.setLocale('en');
const { t } = i18n;
const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const stub = (names, code = '') => data(names.split(' ').map(name => "export const " + name + "='" + name + "';").join('') + code);
const hooks = import.meta.resolve('preact/hooks');
const stateUrl = data(`
  export const state = {}, calls = [], deferredListeners = new Set();
  export const useStore = f => f(state), getState = () => state, subscribeState = () => () => {};
  export const beginWrite = () => () => {}, mutateTheme = (_, fn) => fn();
  export const refreshMesh = async () => {}, refreshExtensions = async () => { calls.push('refresh'); };
  export const selectCommander = target => calls.push(target), selectDrop = () => {};
  export const nodeIsOnline = () => true, nodeAvailability = () => '';
`);
const { state, calls, deferredListeners } = await import(stateUrl);
const ui = stub('Notice Modal PageHeading NodeIcon', 'export const themeAsset = () => "";');
const deps = {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/hooks': hooks,
  'preact/compat': import.meta.resolve('preact/compat'), '../api': apiUrl, '../routeApi': routeApiUrl,
  '../types': typesUrl, '../state': stateUrl, '../ui': ui, '../uiCore': ui,
  '../native': data(`import {state,calls} from '${stateUrl}';
    export const isNative = () => state.native, post = message => calls.push(message);`),
  '../openIcons': stub('AgentIcon CheckIcon Files UploadIcon Archive ArrowUp ChevronRight FileText Film FolderOpen ImageIcon Music RefreshCw Search UploadCloud'),
  '../IconsExtra': stub('Smartphone ArrowLeftRight Cloud Cpu Monitor Radio'),
  '../hud': stub('Emblem', 'export const nodeRtt = () => 0;'), '../RefreshButton': data("export const RefreshButton = 'button';"),
};
const viewUrl = (name, extra = {}, expose = '') => moduleUrl('views/' + name + '.tsx', { ...deps, ...extra },
  src => src.replace(/import '[^']+\.css';/g, '') + '\n' + expose);
const nodes = v => Array.isArray(v) ? v.flatMap(nodes) : v?.props ? [v, ...nodes(v.props.children)] : [];
const props = (v, type) => nodes(v).filter(n => n.type === type).map(n => n.props);
const text = v => Array.isArray(v) ? v.map(text).join('') : v?.props ? text(v.props.children) : typeof v === 'string' ? v : '';
const button = (v, key) => props(v, 'button').find(b => text(b.children) === t(key));
const event = value => ({ currentTarget: { value } });
const submit = tree => props(tree, 'form')[0].onSubmit({ preventDefault() {} });
const flush = () => act(async () => { await setImmediate(); });

// Exercise real hooks and handlers, without mounting any browser or native control.
const roots = new Set();
function mount(fn) {
  const root = {};
  roots.add(root);
  let tree;
  function Probe() { tree = fn(); return null; }
  return () => { act(() => render(h(Probe), root)); return tree; };
}
test.beforeEach(ctx => {
  for (const key of Object.keys(state)) delete state[key];
  Object.assign(state, { nodes: [], theme: {}, epoch: 1, recovery: 0, demo: false, switching: false,
    mesh: { local_setup: true, can_check_update: true }, selection: {}, extensions: [] });
  calls.length = 0;
  const globals = { window: new EventTarget(), document: new EventTarget(), location: new URL('https://unit.test/?hidden=1#settings') };
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  for (const [key, value] of Object.entries(globals)) Object.defineProperty(globalThis, key, { configurable: true, value });
  ctx.after(() => {
    for (const root of roots) act(() => render(null, root));
    roots.clear();
    for (const key of Object.keys(globals)) {
      if (previous[key]) Object.defineProperty(globalThis, key, previous[key]);
      else delete globalThis[key];
    }
  });
});

const prefsUrl = await viewUrl('DesktopPreferences', {}, 'export { ComposerPreferences };');
const { ComposerPreferences, ComposerSettings, DesktopPreferences } = await import(prefsUrl);
const searchUrl = await moduleUrl('views/settingsSearch.ts', {
  '../i18n/settings/en': await moduleUrl('i18n/settings/en.ts'),
  '../i18n/settings/zh-CN': await moduleUrl('i18n/settings/zh-CN.ts'),
});
const { default: ThemeView, SshModal: LazySsh, LicenseModal: LazyLicense } = await import(await viewUrl('ThemeView', {
  './DesktopPreferences': prefsUrl, './NotifyPanel': stub('NotifyPanel'), './SetupPanel': stub('SetupPanel'),
  './settingsSearch': searchUrl,
  '../updatePreferences': data('export const autoCheckUpdates = () => false, saveAutoCheckUpdates = () => true;'),
  '../api': data(`import { state, calls } from '${stateUrl}';
    export const errorText = e => e.message;
    export async function writeTheme(patch) { calls.push(patch); if (state.fail) throw Error('not saved'); return patch; }`),
}, 'export { SshModal, LicenseModal };'));

test('local browser gets lazy slash/STT and SSH without the native bridge; denied contexts do not', () => {
  const show = mount(() => ThemeView({}));
  state.mesh.can_check_update = false;
  assert.equal(props(show(), DesktopPreferences).length, 0);
  assert.equal(props(show(), ComposerSettings).length, 1);
  const composer = mount(ComposerSettings);
  assert.equal(props(composer(), ComposerPreferences).length, 0);
  button(composer(), 'composerSettings').onClick();
  assert.equal(props(composer(), ComposerPreferences).length, 1);
  state.native = true;
  assert.equal(props(show(), DesktopPreferences).length, 1);
  location.hash = '#settings/compute';
  act(() => { window.dispatchEvent(new Event('hashchange')); });
  button(show(), 'manageSsh').onClick();
  assert.equal(props(show(), LazySsh).length, 1);
  assert.equal(calls.length, 0);
  for (const denied of [{ demo: true }, { switching: true }, { mesh: { local_setup: false } }, { mesh: null }]) {
    Object.assign(state, { demo: false, switching: false, mesh: { local_setup: true } }, denied);
    location.hash = '#settings/general';
    act(() => { window.dispatchEvent(new Event('hashchange')); });
    assert.equal(props(show(), ComposerSettings).length, 0);
    location.hash = '#settings/compute';
    act(() => { window.dispatchEvent(new Event('hashchange')); });
    assert.equal(button(show(), 'manageSsh'), undefined);
    assert.equal(props(show(), LazySsh).length, 0);
  }
});

test('live search filters real settings controls in place and auto-expands advanced sections; license opens in-app modal', () => {
  const show = mount(() => ThemeView({}));
  const searchInput = () => props(show(), 'input').find(p => p.type === 'search');
  const type = value => act(() => {
    const input = searchInput();
    (input.onInput ?? input.oninput)(event(value));
  });

  type('壁纸');
  assert.ok(nodes(show()).some(n => n.props?.['data-setting-id'] === 'custom-images'));
  assert.ok(!nodes(show()).some(n => n.props?.['data-setting-id'] === 'mcp'));

  type('MCP');
  const adv = props(show(), 'details').find(p => p.class === 'settings-advanced');
  assert.equal(adv?.open, true);
  assert.ok(nodes(show()).some(n => n.props?.['data-setting-id'] === 'mcp'));

  type('ACP');
  const setup = props(show(), 'SetupPanel').find(p => p.section === 'agents');
  assert.equal(setup?.expandAdvanced, true);

  type('更新');
  assert.ok(nodes(show()).some(n => n.props?.['data-setting-id'] === 'updates'));
  assert.ok(props(show(), 'input').some(p => p.type === 'checkbox' && p.class === 'ios-switch'));

  type('__unmatched_xyz__');
  assert.ok(text(show()).includes(t('settingsSearchEmpty')));
  button(show(), 'settingsSearchClear').onClick();
  assert.equal(searchInput().value, '');

  location.hash = '#settings/appearance';
  act(() => { window.dispatchEvent(new Event('hashchange')); });
  assert.equal(props(show(), LazyLicense).length, 0);
  button(show(), 'license').onClick();
  assert.equal(props(show(), LazyLicense).length, 1);
});

test('general saves report success and errors in place; appearance preserves mood and wallpaper but no model writes', async () => {
  const show = mount(() => ThemeView({}));
  props(show(), 'select')[1].onChange(event('commander'));
  await flush();
  assert.ok(text(show()).includes(t('savedSettings')));
  state.fail = true;
  props(show(), 'select')[0].onChange(event('zh-CN'));
  await flush();
  assert.ok(text(show()).includes('not saved'));
  assert.ok(!text(show()).includes(t('savedSettings')));
  assert.deepEqual(calls, [{ start_tab: 'commander' }, { locale: 'zh-CN' }]);
  const source = await read('views/ThemeView.tsx');
  assert.doesNotMatch(source, /spriteModels|save\(\{\s*sprite_model\b/);
  assert.match(source, /save\(\{ sprite_mood:/);
  assert.match(source, /wallpaper_url: null/);
});

test('native save requires a matching shell acknowledgement, not the initial snapshot or a failed write', () => {
  const show = mount(DesktopPreferences);
  const reply = patch => window.dispatchEvent(new CustomEvent('hyperade:shell-prefs', {
    detail: { shortcut: false, autostart: false, close_to_tray: false, ...patch },
  }));
  show();
  assert.equal(props(show(), 'select').length, 0);
  const switches = () => props(show(), 'input').filter(p => p.type === 'checkbox' && p.class === 'ios-switch');
  assert.equal(switches().length, 3);
  assert.equal(switches()[1].checked, true);
  reply({});
  assert.equal(switches()[1].checked, false);
  assert.ok(!text(show()).includes(t('savedSettings')));
  const enableShortcut = () => switches()[2].onChange({ currentTarget: { checked: true } });
  enableShortcut();
  assert.ok(text(show()).includes(t('savingSettings')));
  reply({ error: 'denied' });
  assert.ok(text(show()).includes(t('settingsSaveFailed')));
  enableShortcut();
  reply({ shortcut: true });
  assert.ok(text(show()).includes(t('savedSettings')));
  switches()[1].onChange({ currentTarget: { checked: true } });
  reply({ shortcut: true, close_to_tray: true });
  assert.equal(switches()[1].checked, true);
  assert.deepEqual(calls, ['get_shell_prefs', 'set_shortcut:on', 'set_shortcut:on', 'set_close_action:tray']);
});

const roomUrl = await moduleUrl('roomApi.ts', { './api': apiUrl });
const api = await import(roomUrl);
const { RuleEditor, default: Automations } = await import(await viewUrl('AutomationsView', { '../roomApi': roomUrl }, 'export { RuleEditor };'));

test('C3 timeout 9, fractional and blank reject even direct submits; 10 and secret whitespace survive retry', async () => {
  const rule = { name: 'Nightly', trigger_kind: 'webhook', webhook_mode: 'custom_v2', prompt_template: '  prompt\n',
    target_kind: 'thread', target: { thread_id: 't' }, secret: { configured: true } };
  let ok = false;
  const edit = mount(() => RuleEditor({ rule, save: async input => { calls.push(input); return ok; } }));
  const field = { value: '  synthetic  ' };
  nodes(edit()).find(v => v.props.type === 'password').ref.current = field;
  const timeout = () => props(edit(), 'input').filter(p => p.type === 'number').at(-1);
  const enterTimeout = value => {
    const input = timeout();
    (input.onInput ?? input.oninput)(event(value));
  };
  assert.equal(timeout().min, 10);
  for (const invalid of ['9', '10.1', '', 'NaN']) {
    enterTimeout(invalid);
    await submit(edit());
  }
  assert.equal(calls.length, 0);
  enterTimeout('10');
  await submit(edit());
  assert.equal(field.value, '  synthetic  ');
  assert.equal(calls[0].timeout_s, 10);
  assert.equal(calls[0].prompt_template, rule.prompt_template);
  assert.equal(calls[0].secret, field.value);
  const clear = () => props(edit(), 'input').find(p => p.type === 'checkbox' && p.role !== 'switch');
  clear().onChange({ currentTarget: { checked: true } });
  await submit(edit());
  assert.equal(calls[1].secret, null);
  clear().onChange({ currentTarget: { checked: false } });
  ok = true;
  await submit(edit());
  assert.deepEqual(calls[2], calls[0]);
  assert.equal(field.value, '');
});

test('automation field-specific API errors are visible, with raw or secret-bearing bodies suppressed', async ctx => {
  let body = { error: 'invalid_automation', field: 'timeout_s', reason: 'minimum 10 seconds' };
  ctx.mock.method(globalThis, 'fetch', async (_, init) => init.method === 'POST'
    ? Response.json(body, { status: 400 }) : Response.json({ automations: [] }));
  const show = mount(Automations);
  show();
  await flush();
  assert.equal(button(show(), 'roomRefresh'), undefined);
  button(show(), 'autoCreate').onClick();
  const editor = () => props(show(), RuleEditor)[0];
  assert.equal(await editor().save({ secret: 'synthetic' }), false);
  assert.match(editor().error, /timeout_s.*minimum 10 seconds/);
  body = { error: 'git_subdirectory_unsupported', field: 'target.workspace_id', message: 'Use the Git repository root.' };
  await assert.rejects(api.updateAutomation('a', { target: { workspace_id: 'subdir' } }), {
    status: 400, detail: 'target.workspace_id: Use the Git repository root.',
  });
  body = { error: 'invalid_schedule', field: 'schedule', reason: 'invalid time format' };
  await assert.rejects(api.updateAutomation('a', { schedule: { mode: 'daily', time: '99:99', notify_desktop: true, notify_mobile: false } }), {
    status: 400, detail: 'schedule: invalid time format',
  });
  for (body of [{ message: 'synthetic' }, { field: '__proto__', reason: 'bad' },
    { field: 'target.unknown', message: 'bad' }, { field: 'secret', reason: 'echo synthetic' }]) {
    await assert.rejects(api.updateAutomation('a', { secret: 'synthetic' }), err =>
      err.status === 400 && !err.data && !err.detail && !JSON.stringify(err).includes('synthetic'));
  }
});

test('C2: versioned URLs change both the slot key and native ESM identity; bad frames and untrusted URLs cannot override it', async () => {
  const host = await import(await moduleUrl('extensions.tsx', {
    './api': apiUrl, './state': stateUrl, preact: import.meta.resolve('preact'),
    'preact/hooks': hooks, 'preact/jsx-runtime': deps['preact/jsx-runtime'],
  }, source => source + '\nexport { loadModule };'));
  const ext = { id: 'demo', ui: { entry: '/api/ext-assets/demo/ui/test.mjs', style: '/api/ext-assets/demo/ui/test.css',
    slots: [{ kind: 'nav_tab' }] } };
  const slot = () => host.extensionSlots([ext], { kind: 'nav_tab' })[0];
  const key = () => host.ExtensionHost({ extensions: [ext], kind: 'nav_tab' }).props.children[0].key;
  const send = (version, type = 'extensions.updated') => {
    for (const listener of deferredListeners) listener({ type, node_id: 'hub', adapter_id: 'system', payload: { reason: 'reload', version } });
  };
  const load = () => host.loadModule('data:text/javascript,export default {};//' + new URL(slot().entry, location).search);
  send(1);
  const first = await load(), firstKey = key();
  assert.ok(slot().entry.endsWith('?v=1'));
  send(1); send(null); send({}); send(''); send(-1); send(2, 'other');
  for (const listener of deferredListeners) listener({ type: 'extensions.updated', node_id: 'peer', adapter_id: 'system',
    payload: { reason: 'reload', version: 2 } });
  state.demo = true;
  send(2);
  state.demo = false;
  assert.equal(await load(), first);
  assert.equal(key(), firstKey);
  assert.deepEqual(calls, ['refresh']);
  send(2);
  assert.notEqual(await load(), first);
  assert.notEqual(key(), firstKey);
  assert.ok(slot().style.endsWith('?v=2'));
  window.dispatchEvent(new CustomEvent('extensions.updated', { detail: { reason: 'reload', version: 'r&other=1' } }));
  assert.deepEqual([...new URL(slot().entry, location).searchParams], [['v', 'r&other=1']]);
  ext.ui.entry += '?override=1';
  assert.equal(slot(), undefined);
});

const extApi = stub('extractFindings extractTrustPrompt fetchExtensionCatalog installExtension isValidExtensionScan isValidSha256 scanExtension toggleExtension watchPendingExtensionInstall preflightExtensionConfig readExtensionConfig saveExtensionConfig', `
  import {calls} from '${stateUrl}';
  export const flattenExtensionState = () => [], hasPendingExtensionRefresh = () => false, extErrorText = String;
  export const isExtensionEnabled = ext => ext.enabled, isManageableExtension = ext => ext.managed === true;
  export const subscribePendingExtensionInstalls = () => () => {}, getPendingExtensionInstalls = () => [];
  export const scheduleExtensionsRefresh = () => {}, deleteExtension = async id => calls.push(id);
  export const reloadExtensions = async () => ({version: 123});
`);
const { initialFormState, buildConfigPayload } = await import(await viewUrl('ExtensionConfigForm', {
  '../extensionsApi': extApi,
}, 'export { initialFormState };'));

test('model-gateway single-field edit omits an unset switch; stored and explicitly chosen booleans survive', () => {
  const label = { key: 'label', type: 'string' };
  for (const field of [{ key: 'enabled', type: 'boolean' }, { key: 'enabled', type: 'boolean', default: false }]) {
    const schema = [label, field];
    const { values } = initialFormState(schema, {});
    values.label = '  gateway  ';
    const patch = v => buildConfigPayload(schema, v, {}, {}).payload;
    assert.deepEqual(patch(values), { label: values.label });
    for (const enabled of [true, false]) {
      assert.equal(patch({ ...values, enabled }).enabled, enabled);
      assert.equal(patch(initialFormState(schema, { enabled }).values).enabled, enabled);
    }
  }
});

test('managed directory requires an explicit modal action, rejects a stale version and refreshes on manual reload', async () => {
  const { ExtensionsHub } = await import(await viewUrl('ExtensionsHub', {
    '../extensionsApi': extApi, './BuildWithAgentModal': stub('BuildWithAgentModal'), './ExtensionConfigForm': stub('ExtensionConfigForm'),
  }));
  state.extensions = [{ id: 'sample', name: 'Sample', managed: true, enabled: true, version: '1' }];
  const show = mount(() => ExtensionsHub({ ready: true, localSetup: true, demo: false, epoch: 1 }));
  button(show(), 'remove').onClick();
  assert.ok(text(show()).includes(t('extRemoveBody', { id: 'sample' })));
  button(show(), 'cancel').onClick();
  button(show(), 'remove').onClick();
  state.extensions = [{ ...state.extensions[0], version: '2' }];
  assert.equal(button(show(), 'extRemoveConfirm').disabled, true);
  button(show(), 'extRemoveConfirm').onClick();
  assert.deepEqual(calls, []);
  button(show(), 'cancel').onClick();
  button(show(), 'remove').onClick();
  button(show(), 'extRemoveConfirm').onClick();
  await flush();
  assert.deepEqual(calls, ['sample']);
  let updated;
  window.addEventListener('extensions.updated', e => { updated = e.detail; });
  button(show(), 'extHubReload').onClick();
  await flush();
  assert.equal(updated.version, 123);
});

async function checkConfirm(show, key, expected, write) {
  let approved = false, prompt;
  window.confirm = message => { prompt = message; return approved; };
  button(show(), key).onClick();
  await flush();
  assert.equal(prompt, expected);
  assert.deepEqual(calls, []);
  approved = true;
  button(show(), key).onClick();
  await flush();
  assert.deepEqual(calls, [write]);
}

test('SSH cancellation preserves explicit cleanup for a prototype-named node', async () => {
  const node = { id: 'constructor', name: 'Lab', host: 'lab.invalid' };
  const { default: SshModal } = await import(await viewUrl('SshModal', {
    '../kit': hooks, '../sshApi': stub('connectSshNode formatSshError normalizeSshPayload probeSshNode reconnectSshNode', `
      import {calls} from '${stateUrl}';
      export const listSshConfigHosts = async () => ({}), listSshNodes = async () => ({nodes: [${JSON.stringify(node)}]});
      export const removeSshNode = async (...args) => calls.push(args);`),
  }));
  const show = mount(() => SshModal({ close() {} }));
  show();
  await flush();
  props(show(), 'input').at(-1).onChange({ currentTarget: { checked: true } });
  await checkConfirm(show, 'sshRemove', t('sshCleanupConfirm', node), ['constructor', true]);
});

test('channel and custom ACP deletion are cancellable and write only the chosen IDs', async () => {
  const { NotifyPanel } = await import(await viewUrl('NotifyPanel', {
    '../webpush': stub('disablePush enablePush preparePush pushError', 'export const pushSupport = () => "pushUnsupported";'),
    '../routeApi': stub('testNotify', `import {calls} from '${stateUrl}';
      export const readNotifyConfig = async () => ({events: [], channels: [{id: 'one', label: 'Alerts', config: {}}]});
      export const writeNotifyConfig = async patch => { calls.push(patch); return readNotifyConfig(); };`),
  }));
  const notify = mount(() => NotifyPanel({ ready: true, demo: false }));
  notify();
  await flush();
  await checkConfirm(notify, 'remove', t('channelRemoveConfirm', { name: 'Alerts' }), { remove_channel_id: 'one' });
  calls.length = 0;
  const { NodeAgents } = await import(await viewUrl('AgentManagerModal', {
    '../nativePicker': stub('pickExecutable'),
    './setupApi': stub('changeAgentPath diagnosticReason probeAgent rescanNode setupError', `import {calls} from '${stateUrl}';
      export const readAgentSetup = async () => ({diagnostics: [], custom_acp: [{id:'abc', display_name:'Custom'}]});
      export const changeNodeAcp = async (...args) => calls.push(args);`),
  }, 'export { NodeAgents };'));
  const agents = mount(() => NodeAgents({ id: 'desk', tab: 'custom' }));
  agents();
  await flush();
  await checkConfirm(agents, 'remove', t('acpRemoveConfirm', { name: 'Custom', id: 'abc', node: 'desk' }),
    ['desk', { action: 'remove', id: 'abc' }]);
});

const { default: DropView } = await import(await viewUrl('DropView', {
  '../draftStore': await moduleUrl('draftStore.ts'),
  '../kit': data(`import {state} from '${stateUrl}'; export const useMedia = () => state.mobile;`),
  '../fleetSeats': stub('formatTtl', 'export const isEphemeralNode = () => false, transportBadge = () => "LAN";'),
  '../icons': stub('Activity Send ShieldCheck X'), '../SegmentedSwitch': stub('SegmentedSwitch'),
  '../handoff': data(`import {calls} from '${stateUrl}'; export const queueHandoff = item => calls.push(item);`),
  '../routeApi': stub('dropDownloadPath filesFromDrop notifyDropShare readClips readOutbox revokeShare sendClip shareDrop', `
    import {calls} from '${stateUrl}';
    export const clipTooLarge = () => false, MAX_MEDIA_SIZE = 500, deleteClip = async id => calls.push(id);
    export const readRecent = async () => ({files: [{name: 'a b.txt', size: 42, mtime: 1}]});
    export const handoffDrop = async body => { calls.push(body); return {...body, name: body.filename, media_id: 'file'}; };`),
  '../drop': stub('cancel clearFinished enqueue jobMessage resume', `
    import {state} from '${stateUrl}';
    const queue = [];
    export const getQueue = () => queue, subscribe = () => () => {}, isRemoteDrop = () => false;
    export const watchDropList = (_, set) => { set(state.clips); return () => {}; };
    export const watchDropUpdates = (_, __, cb) => { state.update = cb; return () => {}; };
    export const liveClips = items => items.filter(x => x.expires_at * 1000 > Date.now());
    export const dropWrite = (_, fn) => fn();`),
}));

test('unified clip stream filters expired items, tracks unread/markSeen, preserves raw text and confirms deletion', async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  const clip = { id: 'first', text: '  unchanged\n', created_at: nowSec, expires_at: nowSec + 120 };
  const node = { id: 'desk', name: 'Desk', online: true, drop_enabled: true, adapters: [] };
  Object.assign(state, {
    nodes: [node], mesh: { self: node }, dropNode: node.id, mobile: false,
    clips: [clip, { ...clip, id: 'expired', expires_at: 1 }],
  });
  const copied = [];
  const prevNav = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  Object.defineProperty(globalThis, 'navigator', {
    configurable: true,
    value: { clipboard: { writeText: async value => { copied.push(value); } } },
  });
  try {
    const show = mount(DropView);
    const clipRows = () => props(show(), 'li').filter(p => typeof p.class === 'string' && p.class.includes('drop-clip-row'));
    const delBtn = () => props(show(), 'button').find(p => p['aria-label'] === t('clipDelete'));
    show();
    await flush();
    assert.equal(props(show(), 'details').length, 0);
    assert.equal(clipRows().length, 1);
    assert.equal(clipRows()[0]['data-unread'], true);
    assert.equal(props(show(), 'pre')[0].children, clip.text);

    button(show(), 'clipCopy').onClick();
    await flush();
    assert.deepEqual(copied, [clip.text]);
    assert.equal(clipRows()[0]['data-unread'], false);

    state.clips = [clip, { ...clip, id: 'second', text: 'second clip' }];
    act(() => { state.update(); });
    await flush();
    assert.equal(clipRows().length, 2);
    assert.equal(clipRows()[0]['data-unread'], false);
    assert.equal(clipRows()[1]['data-unread'], true);

    let approved = false, prompt;
    window.confirm = message => { prompt = message; return approved; };
    delBtn().onClick();
    await flush();
    assert.equal(prompt, t('clipDeleteConfirm'));
    assert.deepEqual(calls, []);
    approved = true;
    delBtn().onClick();
    await flush();
    assert.deepEqual(calls, ['first']);
  } finally {
    if (prevNav) Object.defineProperty(globalThis, 'navigator', prevNav);
    else delete globalThis.navigator;
  }
});

test('QR copies exactly the displayed download link even if QR creation fails, and reports clipboard denial', async () => {
  const { default: Share } = await import(await viewUrl('DropShareQrModal', {
    '../dropQr': data('export const dropQr = () => undefined;'),
  }));
  const id = 'ab'.repeat(16);
  const show = mount(() => Share({ node: 'desk', id, close() {}, copy: async value => {
    if (state.fail) throw Error('clipboard denied');
    calls.push(value);
  } }));
  button(show(), 'dropCopyLink').onClick();
  await flush();
  assert.deepEqual(calls, ['https://unit.test/api/nodes/desk/drop/download/' + id]);
  assert.equal(calls[0], props(show(), 'input')[0].value);
  assert.ok(text(show()).includes(t('dropLinkCopied')));
  state.fail = true;
  button(show(), 'dropCopyLink').onClick();
  await flush();
  assert.ok(text(show()).includes(t('dropCopyFailed')));
  assert.ok(!text(show()).includes(t('dropLinkCopied')));
});

for (const mobile of [false, true]) test('handoff uses the chosen media engine, never an offline replacement; mobile=' + mobile, async () => {
  const node = { id: 'desk', name: 'Desk', online: true, drop_enabled: true, adapters: [
    { id: 'codex' }, { id: 'agy-acp' }, { id: 'offline', online: false }, { id: 'text', capabilities: { media: false } },
  ] };
  Object.assign(state, { nodes: [node], mesh: { self: node }, dropNode: node.id, mobile });
  const show = mount(DropView);
  show();
  await flush();
  if (!mobile) props(show(), 'button').find(p => p.class === 'log-grid log-target').onClick();
  const select = () => props(show(), 'select').find(p => p['aria-label'] === t('handoffEngine'));
  assert.equal(button(show(), 'toCmd').disabled, true);
  assert.deepEqual(props(select().children, 'option').map(p => p.value).filter(Boolean), ['codex', 'agy-acp']);
  select().onChange(event('agy-acp'));
  assert.equal(select().value, 'agy-acp');
  node.adapters[1].online = false;
  assert.equal(button(show(), 'toCmd').disabled, true);
  button(show(), 'toCmd').onClick();
  assert.deepEqual(calls, []);
  node.adapters[1].online = true;
  button(show(), 'toCmd').onClick();
  await flush();
  assert.deepEqual(calls[0], { source_node_id: 'desk', target_node_id: 'desk', filename: 'a b.txt' });
  assert.equal(calls[1].targetAdapter, 'agy-acp');
  assert.equal(calls[2].adapter, 'agy-acp');
  assert.equal(location.hash, '#commander');
});

test('all changed scopes preserve bilingual placeholders and no component adds a leading accent strip', async () => {
  for (const scope of ['settings', 'drop', 'modals']) {
    const dictionary = async lang => (await import(await moduleUrl('i18n/' + scope + '/' + lang + '.ts'))).default;
    const placeholders = d => Object.fromEntries(Object.entries(d).map(([k, v]) => [k, (v.match(/\{\w+\}/g) ?? []).sort()]));
    assert.deepEqual(placeholders(await dictionary('en')), placeholders(await dictionary('zh-CN')), scope);
  }
  const views = ['ThemeView', 'DesktopPreferences', 'LicenseModal', 'AutomationsView', 'DropView', 'DropShareQrModal', 'SshModal',
    'NotifyPanel', 'AgentManagerModal', 'ExtensionsHub', 'ExtensionConfigForm'];
  for (const file of ['extensions.tsx', ...views.map(name => 'views/' + name + '.tsx')]) {
    assert.doesNotMatch(await read(file), /border-?(?:left|inline-?start)|\bborder-l\b|box-?shadow[^;{}]*inset\s+[1-9]\d*px\s+0/i, file);
  }
});
