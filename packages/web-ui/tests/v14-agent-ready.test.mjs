import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

for (const scope of ['modals', 'settings']) await i18n.withScope(scope, Promise.resolve());
await i18n.setLocale('zh-CN');
const { t } = i18n;

const dataMod = code => `data:text/javascript;base64,${Buffer.from(code).toString('base64')}`;
const readSrc = rel => readFile(new URL(`../src/${rel}`, import.meta.url), 'utf8');
const jsx = import.meta.resolve('preact/jsx-runtime');
const hooks = import.meta.resolve('preact/hooks');

const mockStateUrl = dataMod(`
  export const state = {
    epoch: 7,
    demo: false,
    mesh: { self: { id: 'desk' }, local_setup: true },
    nodes: [{ id: 'desk', name: 'Desk', transport: 'loopback', online: true, adapters: [{ id: 'codex', online: true }, { id: 'agy-acp', online: true }] }],
    selection: { node: 'desk', adapter: 'codex', workspace: '', thread: '' },
  };
  export const calls = { selections: [], refreshes: 0 };
  export const getState = () => state;
  export const useStore = sel => sel(state);
  export const subscribeState = () => () => {};
  export const selectCommander = sel => { calls.selections.push(sel); state.selection = sel; };
  export const refreshMesh = async () => { calls.refreshes++; };
  export const refreshExtensions = async () => {};
`);
const mockState = await import(mockStateUrl);

const extApiUrl = await moduleUrl('extensionsApi.ts', { './api': apiUrl });
const extApi = await import(extApiUrl);

const agentReadyUrl = await moduleUrl('agentReady.ts', {
  './extensionsApi': extApiUrl,
  './state': mockStateUrl,
  './types': typesUrl,
});
const ar = await import(agentReadyUrl);

const uiStub = dataMod(`
  export const Modal = ({ children, ...p }) => ({ type: 'dialog', props: { ...p, children } });
  export const Notice = ({ children, ...p }) => ({ type: 'notice', props: { ...p, children } });
`);
const openIconsStub = dataMod('export const Copy = () => null, RefreshCw = () => null;');

function patchGlobal(ctx, key, value) {
  const prev = Object.getOwnPropertyDescriptor(globalThis, key);
  Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  ctx.after(() => {
    if (prev) Object.defineProperty(globalThis, key, prev);
    else delete globalThis[key];
  });
}

const walk = v => {
  if (Array.isArray(v)) return v.flatMap(walk);
  if (!v || typeof v !== 'object') return [];
  return [v, ...(v.props?.children !== undefined ? walk(v.props.children) : [])];
};
const byType = (tree, type) => walk(tree).filter(n => n.type === type);
const textOf = v => {
  if (v == null || typeof v === 'boolean') return '';
  if (typeof v === 'string' || typeof v === 'number') return String(v);
  if (Array.isArray(v)) return v.map(textOf).join('');
  return v.props?.children !== undefined ? textOf(v.props.children) : '';
};
const findButton = (tree, label) => byType(tree, 'button').find(b => textOf(b).trim() === label);

const roots = new Set();
function mount(ctx, fn) {
  const root = {};
  roots.add(root);
  ctx.after(() => {
    const hadDoc = Boolean(globalThis.document);
    if (!hadDoc) Object.defineProperty(globalThis, 'document', { configurable: true, writable: true, value: new EventTarget() });
    try { act(() => render(null, root)); }
    finally {
      if (!hadDoc) delete globalThis.document;
      roots.delete(root);
    }
  });
  let tree;
  function Probe() { tree = fn(); return null; }
  return () => { act(() => render(h(Probe), root)); return tree; };
}
const flush = () => act(async () => { await setImmediate(); });

test.beforeEach(ctx => {
  patchGlobal(ctx, 'document', new EventTarget());
  patchGlobal(ctx, 'window', new EventTarget());
});

test('parseAgentConfigJson extracts JSON from Markdown fences and prose, and rejects non-objects', () => {
  assert.deepEqual(
    ar.parseAgentConfigJson('这是给你的配置：\n```json\n{"host":"gpu-1","port":2222}\n```\n请粘贴使用。'),
    { host: 'gpu-1', port: 2222 },
  );
  assert.deepEqual(
    ar.parseAgentConfigJson('```\n{"public_hostname":"m.example.com","local_port":18091}\n```'),
    { public_hostname: 'm.example.com', local_port: 18091 },
  );
  assert.deepEqual(
    ar.parseAgentConfigJson('参数如下 {"type":"feishu","webhook_url":"https://open.feishu.cn/hook"} 结束'),
    { type: 'feishu', webhook_url: 'https://open.feishu.cn/hook' },
  );
  for (const bad of ['', '   ', '[]', '"hello"', '42', 'null', '{not valid json', 'plain text only']) {
    assert.equal(ar.parseAgentConfigJson(bad), null, `should reject: ${bad}`);
  }
});

test('Cloudflare, Notify, and SSH prompt builders are environment-aware and preserve security boundaries', () => {
  const cfInstalled = ar.buildCloudflareAgentPrompt({
    localPort: 18091, hostname: 'm.example.com', cloudflaredFound: true, os: 'windows',
  });
  assert.match(cfInstalled, /http:\/\/127\.0\.0\.1:18091/);
  assert.match(cfInstalled, /18089/);
  assert.doesNotMatch(cfInstalled, /winget install|brew install/);
  assert.match(cfInstalled, /"public_hostname"/);

  const cfWinMissing = ar.buildCloudflareAgentPrompt({ localPort: 18092, cloudflaredFound: false, os: 'windows' });
  assert.match(cfWinMissing, /http:\/\/127\.0\.0\.1:18092/);
  assert.match(cfWinMissing, /winget install --id Cloudflare\.cloudflared -e/);
  assert.doesNotMatch(cfWinMissing, /brew install/);

  const cfMacMissing = ar.buildCloudflareAgentPrompt({ cloudflaredFound: false, os: 'mac' });
  assert.match(cfMacMissing, /brew install cloudflared/);
  assert.doesNotMatch(cfMacMissing, /winget install/);

  assert.match(ar.buildNotifyAgentPrompt('feishu'), /"type":"feishu"/);
  assert.match(ar.buildNotifyAgentPrompt('telegram'), /"bot_token"/);
  assert.match(ar.buildNotifyAgentPrompt('bark'), /"device_key"/);
  assert.match(ar.buildNotifyAgentPrompt('ntfy'), /"topic"/);

  const sshPrompt = ar.buildSshAgentPrompt({ host: 'gpu.lab', user: 'ops', port: 2222 });
  assert.match(sshPrompt, /ops@gpu\.lab/);
  assert.match(sshPrompt, /2222/);
  assert.match(sshPrompt, /Python 3\.10/);
  assert.match(sshPrompt, /"host":"gpu\.lab"/);

  // Inputs containing quotes/backslashes produce valid JSON examples via JSON.stringify.
  const cfEscaped = ar.buildCloudflareAgentPrompt({ localPort: 18091, hostname: 'bad"host\\x' });
  assert.equal(ar.parseAgentConfigJson(cfEscaped)?.public_hostname, 'bad"host\\x');
  const sshEscaped = ar.buildSshAgentPrompt({ host: 'h"1\\b', user: 'u"2', port: 2200 });
  assert.deepEqual(
    { host: ar.parseAgentConfigJson(sshEscaped)?.host, user: ar.parseAgentConfigJson(sshEscaped)?.user },
    { host: 'h"1\\b', user: 'u"2' },
  );
});

test('Cloudflare, Notify, and SSH JSON parsers validate types, port bounds, and aliases strictly', () => {
  const cfOk = ar.parseCloudflareAgentConfig(`\`\`\`json
  {
    "public_hostname": "phone.example.com",
    "local_port": 18095,
    "team_domain": "myteam.cloudflareaccess.com",
    "aud": "aud-123",
    "tunnel_token": "tok-xyz",
    "allowed_email": "me@example.com"
  }
  \`\`\``);
  assert.deepEqual(cfOk, {
    ok: true,
    values: {
      hostname: 'phone.example.com',
      port: '18095',
      issuer: 'myteam.cloudflareaccess.com',
      aud: 'aud-123',
      token: 'tok-xyz',
      owner_email: 'me@example.com',
    },
  });
  const cfAliases = ar.parseCloudflareAgentConfig('{"hostname":"h.test","port":"18091","issuer":"t.test","owner_email":"a@b.c","token":"t1"}');
  assert.equal(cfAliases.ok, true);
  assert.equal(cfAliases.values.hostname, 'h.test');
  assert.equal(cfAliases.values.port, '18091');

  for (const badPort of [80, 1023, 65536, 18091.5, 'abc']) {
    const res = ar.parseCloudflareAgentConfig(JSON.stringify({ public_hostname: 'a.test', local_port: badPort }));
    assert.deepEqual(res, { ok: false, errorKey: 'arParseBadPort' });
  }
  assert.deepEqual(ar.parseCloudflareAgentConfig('{}'), { ok: false, errorKey: 'arParseNoFields' });
  assert.deepEqual(ar.parseCloudflareAgentConfig('{"public_hostname":123}'), { ok: false, errorKey: 'arParseInvalidFields' });

  const tgOk = ar.parseNotifyAgentConfig('{"type":"telegram","label":"TG","bot_token":"123:abc","chat_id":987654321,"api_base":""}', 'feishu');
  assert.deepEqual(tgOk, {
    ok: true,
    values: { type: 'telegram', label: 'TG', endpoint: '', secret: '123:abc', extra: '987654321', allowHttp: false },
  });
  const barkDefault = ar.parseNotifyAgentConfig('{"type":"bark","device_key":"dev-k"}', 'feishu');
  assert.deepEqual(barkDefault, {
    ok: true,
    values: { type: 'bark', label: '', endpoint: 'https://api.day.app', secret: 'dev-k', extra: '', allowHttp: false },
  });
  assert.deepEqual(ar.parseNotifyAgentConfig('{"type":"unknown","url":"https://a.test"}', 'feishu'), { ok: false, errorKey: 'arParseInvalidFields' });
  assert.deepEqual(ar.parseNotifyAgentConfig('{"type":"feishu","webhook_url":"ftp://bad"}', 'feishu'), { ok: false, errorKey: 'arParseInvalidFields' });

  const sshAutoName = ar.parseSshAgentConfig('{"host":"dev-box","port":2200,"user":"alice"}');
  assert.deepEqual(sshAutoName, {
    ok: true,
    values: { host: 'dev-box', port: '2200', user: 'alice', name: 'dev-box' },
  });
  assert.deepEqual(ar.parseSshAgentConfig('{"host":"dev-box","port":70000}'), { ok: false, errorKey: 'arParseBadPort' });
  assert.deepEqual(ar.parseSshAgentConfig('{"host":"-oProxyCommand=x"}'), { ok: false, errorKey: 'arParseInvalidFields' });
  assert.deepEqual(ar.parseSshAgentConfig('{"host":"alice@dev-box","user":"bob"}'), { ok: false, errorKey: 'arParseInvalidFields' });
});

test('findOnlineLocalAgent respects hyperade-default-agent and dispatchPromptToLocalAgent routes to #commander', ctx => {
  const storage = new Map([['hyperade-default-agent', 'agy-acp']]);
  patchGlobal(ctx, 'localStorage', { getItem: k => storage.get(k) ?? null });
  const loc = { hash: '#topology', hostname: 'localhost' };
  patchGlobal(ctx, 'location', loc);
  mockState.calls.selections.length = 0;

  assert.deepEqual(ar.findOnlineLocalAgent(mockState.state.nodes, mockState.state.mesh), {
    nodeId: 'desk', adapterId: 'agy-acp',
  });
  storage.clear();
  assert.deepEqual(ar.findOnlineLocalAgent(mockState.state.nodes, mockState.state.mesh), {
    nodeId: 'desk', adapterId: 'codex',
  });
  assert.equal(ar.findOnlineLocalAgent([{ id: 'desk', online: false, adapters: [{ id: 'codex', online: true }] }], mockState.state.mesh), null);

  assert.equal(ar.dispatchPromptToLocalAgent('Help configure tunnel'), true);
  assert.equal(loc.hash, '#commander');
  assert.deepEqual(mockState.calls.selections.at(-1), { node: 'desk', adapter: 'codex', workspace: '', thread: '' });
  assert.equal(extApi.consumeExtensionPrompt(7), 'Help configure tunnel');
});

test('QrModal hides install commands when cloudflared_found=true, collapses guide, and auto-fills 6 fields from pasted JSON', async ctx => {
  await i18n.setLocale('zh-CN');
  const loc = { hostname: 'localhost', hash: '#topology' };
  patchGlobal(ctx, 'location', loc);
  let copied = '';
  let clipRead = '';
  patchGlobal(ctx, 'navigator', {
    userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
    platform: 'Win32',
    clipboard: {
      writeText: async text => { copied = text; },
      readText: async () => clipRead,
    },
  });

  const cfResponse = {
    config: { hostname: '', port: 18091, issuer: '', aud: '', owner_email: '', enabled: false },
    token_configured: false,
    tunnel_id_prefix: null,
    listener_running: false,
    demo_mode: false,
    runtime: {
      running: false, ready: false, ready_connections: 0, tier: null, attempts: 0,
      last_error: null, cloudflared_found: true, cloudflared_version: '2025.4.1', install_cmd: '',
    },
  };
  const setupApiStub = dataMod(`
    export const changeMobileAccess = async () => ({});
    export const exitDemo = async () => {};
    export const readCloudflare = async () => globalThis.__v14CfState;
    export const rescanCloudflare = async () => globalThis.__v14CfState;
    export const saveCloudflare = async () => globalThis.__v14CfState;
    export const toggleCloudflare = async () => globalThis.__v14CfState;
    export const setupError = e => String(e);
  `);
  globalThis.__v14CfState = cfResponse;
  ctx.after(() => { delete globalThis.__v14CfState; });

  const { default: QrModal } = await import(await moduleUrl('views/QrModal.tsx', {
    'preact/jsx-runtime': jsx,
    'preact/hooks': hooks,
    '../agentReady': agentReadyUrl,
    '../api': apiUrl,
    '../routeApi': dataMod('export const readOnboardingQr = async () => ({ reachable_from_phone: false, demo_mode: false, tailscale_available: false });'),
    '../openIcons': openIconsStub,
    '../ui': uiStub,
    './setupApi': setupApiStub,
  }));

  let closed = 0;
  const show = mount(ctx, () => QrModal({ close: () => { closed++; } }));
  let tree = show();

  // Open Cloudflare section to retrieve CloudflarePanel component and mount it.
  const adv = byType(tree, 'details').find(d => d.props.class === 'qr-advanced');
  act(() => { adv.props.onToggle({ currentTarget: { open: true } }); });
  tree = show();
  const cfEl = walk(tree).find(n => typeof n.type === 'function' && n.type.name === 'CloudflarePanel');
  assert.ok(cfEl);

  const showCf = mount(ctx, () => cfEl.type(cfEl.props));
  showCf();
  await flush();
  let cfTree = showCf();

  // Manual 5-step guide is collapsed by default inside <details class="qr-manual-details">.
  const manual = byType(cfTree, 'details').find(d => d.props.class === 'qr-manual-details');
  assert.ok(manual);
  assert.equal(manual.props.open, false);
  assert.equal(byType(cfTree, 'li').length, 0);

  // Expanding manual guide with cloudflared_found=true hides BOTH winget and brew commands.
  act(() => { manual.props.onToggle({ currentTarget: { open: true } }); });
  cfTree = showCf();
  assert.equal(byType(cfTree, 'li').length, 5);
  const codes = byType(cfTree, 'code').map(c => textOf(c));
  assert.equal(codes.some(c => c.includes('winget install')), false);
  assert.equal(codes.some(c => c.includes('brew install')), false);

  // Copy prompt works and excludes install commands when cloudflared_found=true.
  await act(async () => { findButton(cfTree, t('arCopyPrompt')).props.onClick(); });
  cfTree = showCf();
  assert.match(copied, /http:\/\/127\.0\.0\.1:18091/);
  assert.doesNotMatch(copied, /winget install|brew install/);

  // Paste from clipboard fills all 6 inputs (5 text + 1 password).
  clipRead = '```json\n{"public_hostname":"mob.example.com","local_port":18099,"team_domain":"t.cloudflareaccess.com","aud":"aud99","allowed_email":"u@example.com","tunnel_token":"tok99"}\n```';
  await act(async () => { findButton(cfTree, t('arPasteFill')).props.onClick(); });
  cfTree = showCf();
  const inputs = byType(cfTree, 'input');
  assert.deepEqual(inputs.map(i => i.props.value), [
    'mob.example.com', '18099', 't.cloudflareaccess.com', 'aud99', 'u@example.com', 'tok99',
  ]);
  assert.match(textOf(cfTree), /6/);

  // Send to local agent closes modal and stages prompt.
  act(() => { findButton(cfTree, t('arSendLocalAgent')).props.onClick(); });
  assert.equal(closed, 1);
  assert.equal(loc.hash, '#commander');
  assert.match(extApi.consumeExtensionPrompt(7), /mob\.example\.com/);

  // When cloudflared_found=false on Windows, only winget shows (no brew).
  globalThis.__v14CfState = { ...cfResponse, runtime: { ...cfResponse.runtime, cloudflared_found: false } };
  const showMissing = mount(ctx, () => cfEl.type(cfEl.props));
  showMissing();
  await flush();
  let t2 = showMissing();
  act(() => { byType(t2, 'details').find(d => d.props.class === 'qr-manual-details').props.onToggle({ currentTarget: { open: true } }); });
  t2 = showMissing();
  const winCodes = byType(t2, 'code').map(c => textOf(c));
  assert.equal(winCodes.some(c => c.includes('winget install')), true);
  assert.equal(winCodes.some(c => c.includes('brew install')), false);
});

test('NotifyPanel collapses add form when channels exist, expands when empty, and auto-fills pasted JSON', async ctx => {
  await i18n.setLocale('zh-CN');
  let clipText = null;
  patchGlobal(ctx, 'navigator', {
    clipboard: {
      writeText: async () => {},
      readText: async () => { if (clipText === null) throw new Error('denied'); return clipText; },
    },
  });

  const api = {
    cfg: { enabled: true, events: ['turn.completed'], min_interval: 0, dedup_ttl: 0, channels: [{ id: 'c1', label: 'Existing', config: { type: 'feishu' } }] },
    writes: [],
  };
  globalThis.__v14Notify = api;
  ctx.after(() => { delete globalThis.__v14Notify; });

  const { NotifyPanel } = await import(await moduleUrl('views/NotifyPanel.tsx', {
    'preact/jsx-runtime': jsx,
    'preact/hooks': hooks,
    '../agentReady': agentReadyUrl,
    '../api': apiUrl,
    '../ui': uiStub,
    '../webpush': dataMod('export const disablePush=()=>{},enablePush=()=>{},preparePush=async()=>({}),pushError=()=>"pushFailed",pushSupport=()=>"pushUnsupported";'),
    '../routeApi': dataMod(`
      export const readNotifyConfig = async () => globalThis.__v14Notify.cfg;
      export const testNotify = async () => ({ ok: true, sent: 1, failed: 0 });
      export const writeNotifyConfig = async patch => {
        globalThis.__v14Notify.writes.push(patch);
        if (patch.add_channel) {
          globalThis.__v14Notify.cfg = {
            ...globalThis.__v14Notify.cfg,
            channels: [...globalThis.__v14Notify.cfg.channels, { id: 'c2', ...patch.add_channel }],
          };
        }
        return globalThis.__v14Notify.cfg;
      };
    `),
  }));

  // 1) Existing channel -> form collapsed by default.
  const show1 = mount(ctx, () => NotifyPanel({ ready: true, demo: false }));
  show1();
  await flush();
  let tree = show1();
  assert.equal(byType(tree, 'form').length, 0);
  const toggleBtn = findButton(tree, t('arNotifyAddToggle'));
  assert.ok(toggleBtn);

  // Click "+ 添加推送渠道" -> expands form.
  act(() => { toggleBtn.props.onClick(); });
  tree = show1();
  assert.equal(byType(tree, 'form').length, 1);

  // Clipboard denied -> opens single-box paste fallback textarea -> apply fills telegram config.
  await act(async () => { findButton(tree, t('arNotifyPasteFill')).props.onClick(); });
  tree = show1();
  const ta = byType(tree, 'textarea')[0];
  assert.ok(ta);
  act(() => { ta.props.onInput({ currentTarget: { value: '{"type":"telegram","label":"Bot","bot_token":"t99","chat_id":"-1001","allow_http":true}' } }); });
  tree = show1();
  act(() => { findButton(tree, t('arNotifyPasteApply')).props.onClick(); });
  tree = show1();
  assert.equal(byType(tree, 'select')[0].props.value, 'telegram');
  assert.equal(byType(tree, 'input').find(i => i.props.type === 'password').props.value, 't99');
  assert.equal(byType(tree, 'input').filter(i => i.props.type === 'text')[1].props.value, '-1001');

  // Submitting new channel auto-collapses the form.
  await act(async () => { byType(tree, 'form')[0].props.onSubmit({ preventDefault() {} }); });
  await flush();
  tree = show1();
  assert.equal(byType(tree, 'form').length, 0);

  // 2) No channels -> form expanded by default.
  api.cfg = { enabled: true, events: [], min_interval: 0, dedup_ttl: 0, channels: [] };
  const show2 = mount(ctx, () => NotifyPanel({ ready: true, demo: false }));
  show2();
  await flush();
  assert.equal(byType(show2(), 'form').length, 1);
});

test('SshModal allows blank display name (auto-falls back to host) and supports AI paste auto-fill', async ctx => {
  await i18n.setLocale('zh-CN');
  let clip = '{"host":"gpu-01.internal","port":2222,"user":"root"}';
  patchGlobal(ctx, 'navigator', {
    clipboard: { writeText: async () => {}, readText: async () => clip },
  });

  const calls = [];
  globalThis.__v14SshCalls = calls;
  ctx.after(() => { delete globalThis.__v14SshCalls; });

  const { default: SshModal } = await import(await moduleUrl('views/SshModal.tsx', {
    'preact/jsx-runtime': jsx,
    '../kit': hooks,
    '../agentReady': agentReadyUrl,
    '../ui': uiStub,
    '../state': mockStateUrl,
    '../sshApi': dataMod(`
      import { formatSshError, normalizeSshPayload } from ${JSON.stringify(await moduleUrl('sshApi.ts', { './api': apiUrl }))};
      export { formatSshError, normalizeSshPayload };
      export const listSshConfigHosts = async () => ({ hosts: [] });
      export const listSshNodes = async () => ({ nodes: [] });
      export const probeSshNode = async () => ({ ok: true, python_version: [3, 12] });
      export const connectSshNode = async p => { globalThis.__v14SshCalls.push(p); return { id: 'n1', name: p.name }; };
      export const reconnectSshNode = async () => ({});
      export const removeSshNode = async () => ({});
    `),
  }, s => s.replace("import './colab.css';", '')));

  const show = mount(ctx, () => SshModal({ close: () => {} }));
  show();
  await flush();
  let tree = show();

  // Fill only host, leave name blank -> submit enabled and sends name = host.
  const textInputs = () => byType(tree, 'input').filter(i => i.props.type === 'text');
  act(() => { textInputs()[1].props.onInput({ currentTarget: { value: 'dev-host' } }); });
  tree = show();
  const submitBtn = byType(tree, 'button').find(b => b.props.type === 'submit');
  assert.equal(submitBtn.props.disabled, false);
  await act(async () => { byType(tree, 'form')[0].props.onSubmit({ preventDefault() {} }); });
  await flush();
  tree = show();
  assert.deepEqual(calls[0], { host: 'dev-host', name: 'dev-host' });

  // Paste AI JSON auto-fills host, port, user, and auto-names to host when name omitted.
  await act(async () => { findButton(tree, t('arSshPasteFill')).props.onClick(); });
  tree = show();
  assert.equal(textInputs()[0].props.value, 'gpu-01.internal');
  assert.equal(textInputs()[1].props.value, 'gpu-01.internal');
  assert.equal(textInputs()[2].props.value, 'root');
  assert.equal(byType(tree, 'input').find(i => i.props.type === 'number').props.value, '2222');
});

test('BuildWithAgentModal uses copyAgentText fallback when navigator.clipboard fails', async ctx => {
  await i18n.setLocale('en');
  let execCopied = '';
  patchGlobal(ctx, 'navigator', { clipboard: { writeText: async () => { throw new Error('blocked'); } } });
  const doc = Object.assign(new EventTarget(), {
    body: { appendChild(el) { this.last = el; } },
    createElement() {
      return { style: {}, value: '', focus() {}, select() { execCopied = this.value; }, remove() {} };
    },
    execCommand(cmd) { return cmd === 'copy'; },
  });
  patchGlobal(ctx, 'document', doc);

  const { BuildWithAgentModal } = await import(await moduleUrl('views/BuildWithAgentModal.tsx', {
    'preact/jsx-runtime': jsx,
    'preact/hooks': hooks,
    '../agentReady': agentReadyUrl,
    '../extensionsApi': extApiUrl,
    '../state': mockStateUrl,
    '../ui': uiStub,
  }));

  const show = mount(ctx, () => BuildWithAgentModal({ inline: true, ready: true, localSetup: true, demo: false, epoch: 1 }));
  let tree = show();
  act(() => {
    byType(tree, 'input')[0].props.onInput({ currentTarget: { value: 'my-ext' } });
    byType(tree, 'textarea')[0].props.onInput({ currentTarget: { value: 'Fetch weather.' } });
  });
  tree = show();
  await act(async () => { findButton(tree, t('extBuildCopy')).props.onClick(); });
  tree = show();
  assert.match(execCopied, /my-ext/);
  assert.match(textOf(tree), new RegExp(t('extBuildCopied').replace('.', '\\.')));
});

test('v1.4 Track 1 files contain zero Left Accent Borders and matching i18n keys', async () => {
  for (const rel of ['agentReady.ts', 'views/QrModal.tsx', 'views/NotifyPanel.tsx', 'views/SshModal.tsx', 'views/BuildWithAgentModal.tsx']) {
    const src = await readSrc(rel);
    assert.doesNotMatch(src, /border(?:-left|-inline-start|Left|InlineStart)|\binset\s+[1-9][\d.]*\w+\s+0\b/i, rel);
  }
  for (const scope of ['modals', 'settings']) {
    const en = (await import(await moduleUrl(`i18n/${scope}/en.ts`))).default;
    const zh = (await import(await moduleUrl(`i18n/${scope}/zh-CN.ts`))).default;
    assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort(), scope);
  }
});
