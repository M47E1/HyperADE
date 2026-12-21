import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import { apiUrl, i18n, moduleUrl, typesUrl } from './load.mjs';

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const stub = (names, code = '') => data(names.split(' ').map(name => `export const ${name}='${name}';`).join('') + code);
const jsx = { 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime') };
const hooks = import.meta.resolve('preact/hooks');
const compat = import.meta.resolve('preact/compat');

const walk = v => !v ? [] : Array.isArray(v) ? v.flatMap(walk) : v?.props ? [v, ...walk(v.props.children)] : [v];
const find = (v, type) => walk(v).filter(n => n.type === type).map(n => n.props);
const text = v => Array.isArray(v) ? v.map(text).join('') : v?.props ? text(v.props.children) : typeof v === 'string' ? v : '';
const flush = () => act(async () => { await setImmediate(); });

const fixtures = new WeakMap();
function getFixture(ctx) {
  if (!fixtures.has(ctx)) {
    const cleanups = [], restores = [];
    fixtures.set(ctx, { cleanups, restores });
    ctx.after(() => {
      try { for (const fn of cleanups.reverse()) fn(); }
      finally { for (const fn of restores.reverse()) fn(); }
    });
  }
  return fixtures.get(ctx);
}

function setupGlobals(ctx, extra = {}) {
  const { restores } = getFixture(ctx);
  const set = (k, v) => {
    const old = Object.getOwnPropertyDescriptor(globalThis, k);
    Object.defineProperty(globalThis, k, { configurable: true, writable: true, value: v });
    restores.push(() => {
      if (old) Object.defineProperty(globalThis, k, old);
      else delete globalThis[k];
    });
  };
  const ls = new Map();
  set('localStorage', {
    getItem: k => ls.get(k) ?? null,
    setItem: (k, v) => ls.set(k, String(v)),
    removeItem: k => ls.delete(k),
  });
  set('window', new EventTarget());
  set('document', Object.assign(new EventTarget(), { activeElement: null, querySelector: () => null }));
  set('location', new URL('https://unit.test/#commander'));
  for (const [k, v] of Object.entries(extra)) set(k, v);
  return { ls };
}

function mount(ctx, fn) {
  if (!globalThis.document) setupGlobals(ctx);
  const { cleanups } = getFixture(ctx);
  const root = {};
  let tree;
  function Probe() { tree = fn(); return null; }
  const paint = () => { act(() => render(h(Probe), root)); return tree; };
  cleanups.push(() => act(() => render(null, root)));
  paint();
  return paint;
}

const cooldownUrl = await moduleUrl('cooldown.ts');
const cooldown = await import(cooldownUrl);
const opsUrl = await moduleUrl('commanderOpsApi.ts', {
  '../../protocol/ts': await moduleUrl('../../protocol/ts/index.ts'),
  './api': apiUrl,
  './routeApi': data('export const readWorkspaces = async () => [];'),
});
const { parseVerifyArgv } = await import(opsUrl);

test('cooldown tracks expiry, notifies listeners, persists auto-switch, picks healthy fallback and packs relay prompt', ctx => {
  const { ls } = setupGlobals(ctx);
  cooldown.resetCooldowns();
  ctx.after(() => cooldown.resetCooldowns());

  let notified = 0;
  const unsub = cooldown.subscribeCooldown(() => notified++);
  ctx.after(unsub);

  const now = new Date(2026, 11, 21, 14, 5, 0).getTime();
  const entry = cooldown.markAdapterCooldown('desk', 'codex', undefined, '429', now);
  assert.equal(entry.until, now + cooldown.DEFAULT_COOLDOWN_MS);
  assert.equal(notified, 1);
  assert.equal(cooldown.isAdapterCooling('desk', 'codex', now + 1000), true);
  assert.equal(cooldown.formatCooldownTime(entry.until), '14:20');

  // Auto-cleans expired cooldown entries
  assert.equal(cooldown.getAdapterCooldown('desk', 'codex', entry.until), undefined);
  assert.equal(cooldown.isAdapterCooling('desk', 'codex', entry.until), false);

  // Rate limit detection without false positives
  assert.equal(cooldown.isRateLimitError({ status: 429, message: 'Too Many Requests' }), true);
  assert.equal(cooldown.isRateLimitError({ status: 500, code: 'rate_limited' }), true);
  assert.equal(cooldown.isRateLimitError('HTTP 429 rate limit exceeded'), true);
  assert.equal(cooldown.isRateLimitError('额度已用完，请稍后再试'), true);
  for (const ok of [null, undefined, 'Syntax error on line 429', { status: 404, code: 'not_found' }, 'agent offline', 'timeout']) {
    assert.equal(cooldown.isRateLimitError(ok), false, String(ok));
  }

  // extractRetryAtMs handles retry_at (seconds), retry_after_s, nested ApiError.data, and ignores past/invalid values
  assert.equal(cooldown.extractRetryAtMs({ retry_at: (now + 45_000) / 1000 }, now), now + 45_000);
  assert.equal(cooldown.extractRetryAtMs({ retry_at: (now - 5_000) / 1000, retry_after_s: 30 }, now), undefined);
  assert.equal(cooldown.extractRetryAtMs({ retry_after_s: 90 }, now), now + 90_000);
  assert.equal(cooldown.extractRetryAtMs({ data: { retry_after_s: 120 } }, now), now + 120_000);
  assert.equal(cooldown.extractRetryAtMs({ data: { retry_at: (now + 60_000) / 1000 } }, now), now + 60_000);
  assert.equal(cooldown.extractRetryAtMs({ retry_after_s: 0 }, now), undefined);
  assert.equal(cooldown.extractRetryAtMs(null, now), undefined);

  // localStorage auto-switch toggle
  assert.equal(cooldown.getAutoSwitchOn429(), false);
  cooldown.setAutoSwitchOn429(true);
  assert.equal(ls.get('hyperade-auto-switch-429'), 'true');
  assert.equal(cooldown.getAutoSwitchOn429(), true);
  cooldown.setAutoSwitchOn429(false);
  assert.equal(cooldown.getAutoSwitchOn429(), false);

  // Healthy fallback selection
  const node = {
    id: 'desk',
    online: true,
    adapters: [
      { id: 'codex', online: true, probe_status: 'ready' },
      { id: 'offline-bot', online: false, probe_status: 'ready' },
      { id: 'broken-bot', online: true, probe_status: 'needs_login' },
      { id: 'claude-code', online: true, probe_status: 'ready' },
      { id: 'agy-acp', online: true, probe_status: 'ready' },
    ],
  };
  cooldown.markAdapterCooldown('desk', 'claude-code', now + 60_000, undefined, now);
  assert.equal(cooldown.pickHealthyFallbackAdapter(node, 'codex', now)?.id, 'agy-acp');
  // Falls back to another online adapter if all are cooling
  cooldown.markAdapterCooldown('desk', 'agy-acp', now + 60_000, undefined, now);
  assert.equal(cooldown.pickHealthyFallbackAdapter(node, 'codex', now)?.id, 'claude-code');
  assert.equal(cooldown.pickHealthyFallbackAdapter({ ...node, online: false }, 'codex', now), undefined);

  // Relay prompt packs last 4 messages (deduped) + current prompt with truncation
  const msgs = [
    { role: 'user', text: 'first message' },
    { role: 'assistant', text: 'second reply' },
    { role: 'user', text: 'third message' },
    { role: 'assistant', text: 'A'.repeat(500) },
    { role: 'user', text: 'finish login fix' },
  ];
  const prompt = cooldown.buildRelayPrompt('finish login fix', msgs, 'Codex');
  assert.ok(prompt.includes('Codex'));
  assert.ok(prompt.includes('finish login fix'));
  assert.ok(prompt.includes('third message'));
  assert.ok(prompt.includes('…'));
  assert.ok(!prompt.includes('A'.repeat(420)));
});

test('parseVerifyArgv supports plain shell commands with quotes and JSON arrays, and VerifyModal merges save+run', async ctx => {
  await i18n.withScope('commander', Promise.resolve());
  await i18n.withScope('modals', Promise.resolve());
  await i18n.setLocale('zh-CN');

  assert.deepEqual(parseVerifyArgv('pytest -q'), ['pytest', '-q']);
  assert.deepEqual(parseVerifyArgv('npm run "test unit"'), ['npm', 'run', 'test unit']);
  assert.deepEqual(parseVerifyArgv("python -c 'print(1 + 2)'"), ['python', '-c', 'print(1 + 2)']);
  assert.deepEqual(parseVerifyArgv('.\\scripts\\run.py -v'), ['.\\scripts\\run.py', '-v']);
  assert.deepEqual(parseVerifyArgv('["pytest", "-q"]'), ['pytest', '-q']);
  assert.deepEqual(parseVerifyArgv('   '), []);
  for (const bad of ['npm run "unclosed', "python 'unclosed", 'pytest ""', '["ok", " "]', '[]', '[123]']) {
    assert.equal(parseVerifyArgv(bad), null, bad);
  }

  setupGlobals(ctx);
  const calls = [];
  ctx.mock.method(globalThis, 'fetch', async (url, init = {}) => {
    const body = init.body ? JSON.parse(init.body) : undefined;
    calls.push([String(url), init.method ?? 'GET', body]);
    if (String(url).endsWith('/verify')) {
      return Response.json({
        exit_code: 0, timed_out: false, duration_ms: 42, output_tail: 'passed',
        next_step: 'verified_green', repair_prompt: null, round_idx: 0, max_rounds: 2,
      });
    }
    return Response.json({
      workspace_id: 'w1',
      profile: body ? { argv: body.argv, timeout_s: body.timeout_s } : null,
    });
  });

  const { default: VerifyModal } = await import(await moduleUrl('views/VerifyModal.tsx', {
    ...jsx, 'preact/hooks': hooks, '../api': apiUrl, '../commanderOpsApi': opsUrl,
    '../ui': data('export const Modal = "dialog", Notice = "notice";'),
  }));
  const results = [];
  const paint = mount(ctx, () => VerifyModal({
    target: { node: 'desk', adapter: 'codex' }, workspaceId: 'w1', threadId: 't1',
    roundIdx: 0, circuitBroken: false, canSendRepair: true,
    onSyncState() {}, onResult: r => results.push(r), onSendRepair() {}, onReset() {}, close() {},
  }));
  await flush();

  const inputs = () => find(paint(), 'input');
  const saveAndRun = () => find(paint(), 'button').find(b => b.children === i18n.t('verifySaveAndRun'));
  assert.equal(saveAndRun().disabled, true);
  act(() => inputs()[0].onInput({ currentTarget: { value: 'npm run "test unit"' } }));
  assert.equal(saveAndRun().disabled, false);

  // One click saves then immediately runs verify
  await act(async () => { await saveAndRun().onClick(); });
  assert.deepEqual(calls.slice(-2), [
    ['/api/verify-profiles', 'PUT', { workspace_id: 'w1', argv: ['npm', 'run', 'test unit'], timeout_s: 120 }],
    ['/api/nodes/desk/agents/codex/verify', 'POST', { workspace_id: 'w1', thread_id: 't1', round_idx: 0, max_rounds: 2 }],
  ]);
  assert.equal(results.at(-1).next_step, 'verified_green');
});

test('HandoffModal auto-prepares and applies in one click after editing text', async ctx => {
  await i18n.withScope('commander', Promise.resolve());
  await i18n.setLocale('zh-CN');
  setupGlobals(ctx);
  const calls = [];
  const handoff = {
    handoff_id: 'h1', repo_ref: { branch: 'main', base_commit: '1234567' },
    patch_sha256: null, patch_bytes: 0, done_items: ['done'], next_step: 'updated step',
    open_questions: [], constraints: [],
  };
  ctx.mock.method(globalThis, 'fetch', async (url, init = {}) => {
    const body = init.body ? JSON.parse(init.body) : undefined;
    calls.push([String(url), init.method ?? 'GET', body]);
    if (String(url).includes('/handoff/prepare')) return Response.json({ handoff: { ...handoff, next_step: body.next_step }, patch: null, warnings: [] });
    if (String(url).includes('/handoff/apply')) return Response.json({ workspace_id: 'w2', thread_id: 't2', warnings: [] });
    if (String(url).includes('/workspaces')) return Response.json([{ id: 'w1', name: 'Repo' }]);
    return Response.json({});
  });

  const stateMod = data(`
    const state = {
      epoch: 1, demo: false, mesh: { self: { id: 'desk' } },
      nodes: [{ id: 'desk', name: 'Desk', online: true, adapters: [{ id: 'codex', online: true }, { id: 'claude-code', online: true }] }],
    };
    export const useStore = f => f(state), getState = () => state, beginWrite = () => () => {};
  `);
  const handoffApiUrl = await moduleUrl('handoffApi.ts', {
    './api': apiUrl, './splitHelpers': await moduleUrl('splitHelpers.ts'),
  });
  const routeApiUrl = await moduleUrl('routeApi.ts', { './api': apiUrl, './types': typesUrl });
  const { default: HandoffModal } = await import(await moduleUrl('views/HandoffModal.tsx', {
    ...jsx, 'preact/hooks': hooks, '../api': apiUrl, '../handoffApi': handoffApiUrl,
    '../routeApi': routeApiUrl, '../state': stateMod, '../types': typesUrl,
    '../ui': data('export const Modal = "dialog", Notice = "notice";'),
  }));

  const done = [];
  const paint = mount(ctx, () => HandoffModal({
    source: { paneId: 'primary', nodeId: 'desk', adapterId: 'codex', threadId: 't1', workspaceId: 'w1', title: 'Task' },
    epoch: 1, close() {}, onComplete: r => done.push(r),
  }));
  await flush();

  // Edit next_step -> confirm button stays enabled
  const nextStepBox = find(paint(), 'textarea')[1];
  act(() => nextStepBox.onInput({ currentTarget: { value: 'finish release notes' } }));
  const confirmBtn = find(paint(), 'button').find(b => b.type === 'submit');
  assert.equal(confirmBtn.disabled, false);

  // Single submit triggers prepare then apply
  await act(async () => { await find(paint(), 'form')[0].onSubmit({ preventDefault() {} }); });
  await flush();
  const postPaths = calls.filter(([, m]) => m === 'POST').map(([u]) => u);
  assert.deepEqual(postPaths.slice(-2), ['/api/handoff/prepare', '/api/handoff/apply']);
  assert.equal(done.length, 1);
  assert.equal(done[0].threadId, 't2');
});

test('PolicySelector, UsageBadge and zh-CN dictionaries use plain language without jargon or empty N/A spam', async ctx => {
  await i18n.withScope('commander', Promise.resolve());
  await i18n.withScope('board', Promise.resolve());
  await i18n.withScope('drop', Promise.resolve());
  await i18n.setLocale('zh-CN');

  const { PolicySelector } = await import(await moduleUrl('views/PolicySelector.tsx', {
    ...jsx, '../../../protocol/ts': await moduleUrl('../../protocol/ts/index.ts'),
  }));
  const enforced = text(PolicySelector({
    value: 'full_access', onChange() {}, canFullAccess: true, inWorktree: true,
    policySupport: { default: 'enforced', read_only: 'enforced', workspace_auto: 'enforced', full_access: 'enforced' },
  }));
  assert.ok(enforced.includes('严格只读'));
  assert.ok(enforced.includes('完全权限'));
  assert.doesNotMatch(enforced, /ENFORCED|FULL ACCESS/);

  const soft = text(PolicySelector({
    value: 'default', onChange() {}, canFullAccess: false, inWorktree: false,
    policySupport: { default: 'enforced', read_only: 'prompt_only' },
  }));
  assert.ok(soft.includes('软限制'));
  assert.doesNotMatch(soft, /PROMPT-ONLY/);

  // UsageBadge omits N/A when no real usage data
  const emptyStore = data('export const useStore = f => f({ mesh: null, demo: true, usage: new Map(), selection: {} }), getState = () => ({}), getCommanderBusy = () => "", selectCommander = () => {};');
  const { default: UsageBadge } = await import(await moduleUrl('views/UsageBadge.tsx', {
    ...jsx, 'preact/hooks': hooks, 'preact/compat': data('export const lazy = () => "div", Suspense = ({ children }) => children;'),
    '../icons': data('export const Activity = "i";'), '../state': emptyStore,
    '../ui': data('export const Modal = "dialog";'),
  }));
  const badgePaint = mount(ctx, () => UsageBadge({}));
  const badgeText = text(badgePaint());
  assert.ok(!badgeText.includes('N/A'));

  // Plain-language checks across zh-CN dictionaries + preserved compatibility keys
  const [cmdZh, boardZh, dropZh, shellZh] = await Promise.all([
    read('i18n/commander/zh-CN.ts'),
    read('i18n/board/zh-CN.ts'),
    read('i18n/drop/zh-CN.ts'),
    read('i18n/shell/zh-CN.ts'),
  ]);
  for (const [name, src] of [['commander', cmdZh], ['board', boardZh], ['drop', dropZh], ['shell', shellZh]]) {
    assert.doesNotMatch(src, /独立 Worktree|PATCH BAY|中轴接驳|供血|Second Look|Fan-out|\b(?:KiB|MiB|GiB)\b/, name);
  }
  assert.equal(i18n.t('engine'), '引擎');
  assert.equal(i18n.t('searchAllNodes'), '所有节点');
  assert.equal(i18n.t('footer'), 'Hyper ADE　·　v1.4.0');
  assert.equal(i18n.t('rooms'), '蜂群（测试中）');
  assert.equal(i18n.t('roomsShort'), '蜂群');
  assert.equal(i18n.t('startHub'), '开始');
});

test('DropView hides idle meters and empty queue, shows them when active, and uses MB/s on mobile', async ctx => {
  await i18n.withScope('drop', Promise.resolve());
  await i18n.setLocale('zh-CN');
  setupGlobals(ctx);

  const dropSrc = await read('views/DropView.tsx');
  assert.doesNotMatch(dropSrc, /MiB\/s/);

  const stateMod = data(`
    export const state = {
      nodes: [{ id: 'desk', name: 'Desk', online: true, drop_enabled: true, adapters: [] }],
      mesh: { self: { id: 'desk' }, can_check_update: true },
      dropNode: 'desk', theme: {}, epoch: 1, recovery: 0, demo: false, switching: false, hubOffline: false,
      queue: [],
    };
    export const useStore = f => f(state), getState = () => state, selectCommander = () => {}, selectDrop = () => {};
    export const nodeIsOnline = () => true, nodeAvailability = () => 'online';
  `);
  const { state } = await import(stateMod);
  const { default: DropView } = await import(await moduleUrl('views/DropView.tsx', {
    ...jsx, 'preact/hooks': hooks, 'preact/compat': compat,
    '../api': apiUrl, '../types': typesUrl, '../state': stateMod,
    '../uiCore': stub('Notice', 'export const themeAsset = () => "";'),
    '../draftStore': await moduleUrl('draftStore.ts'),
    '../kit': data('export const useMedia = () => false;'),
    '../fleetSeats': stub('formatTtl', 'export const isEphemeralNode = () => false, transportBadge = () => "LAN";'),
    '../icons': stub('Activity Send ShieldCheck X'),
    '../IconsExtra': stub('ArrowLeftRight Cloud Cpu Monitor Radio'),
    '../openIcons': stub('Archive ArrowUp ChevronRight FileText Files Film FolderOpen ImageIcon Music RefreshCw Search UploadCloud'),
    '../RefreshButton': data('export const RefreshButton = "button";'),
    '../SegmentedSwitch': stub('SegmentedSwitch'),
    '../hud': data('export const nodeRtt = () => 1;'),
    '../handoff': data('export const queueHandoff = () => {};'),
    '../routeApi': stub('dropDownloadPath handoffDrop notifyDropShare readClips readOutbox revokeShare shareDrop sendClip deleteClip filesFromDrop', `
      export const MAX_MEDIA_SIZE = 25 * 1024 * 1024;
      export const clipTooLarge = () => false;
      export const readRecent = async () => ({ files: [] });
    `),
    '../drop': stub('cancel clearFinished enqueue jobMessage resume', `
      import { state } from '${stateMod}';
      export const getQueue = () => state.queue, subscribe = () => () => {}, isRemoteDrop = () => false;
      export const watchDropList = (_, set) => { set([]); return () => {}; };
      export const watchDropUpdates = () => () => {};
      export const liveClips = items => items ?? [];
      export const dropWrite = (_, fn) => fn();
    `),
  }, src => src.replace(/import '[^']+\.css';/g, '')));

  // Idle: no .read-meters, no .job-bin
  const paint = mount(ctx, () => DropView());
  await flush();
  assert.equal(find(paint(), 'div').some(p => p.class === 'read-meters'), false);
  assert.equal(find(paint(), 'div').some(p => p.class === 'job-bin'), false);
  assert.ok(find(paint(), 'section').some(p => typeof p.class === 'string' && p.class.includes('readiness is-idle')));

  // Active transfer: renders .read-meters and .job-bin
  state.queue = [{ id: 'j1', node: 'desk', nodeName: 'Desk', name: 'demo.zip', sent: 1024, size: 4096, speed: 12.5, stage: 'sending' }];
  paint();
  assert.equal(find(paint(), 'div').some(p => p.class === 'read-meters'), true);
  assert.equal(find(paint(), 'div').some(p => p.class === 'job-bin'), true);
});

test('TopologyView, DesktopBoard and UnitCards remove visual noise while keeping footer and ready/unready probe logic', async () => {
  const [topo, board, cards] = await Promise.all([
    read('views/TopologyView.tsx'),
    read('DesktopBoard.tsx'),
    read('UnitCards.tsx'),
  ]);

  // TopologyView: no LiveClock or GET RTT, footer intact
  assert.doesNotMatch(topo, /LiveClock|getRtt|nodeRtt/);
  assert.match(topo, /<footer class="page-foot">[\s\S]*t\('footer'\)/);

  // DesktopBoard: no fake barcode, no LEDs, no duplicate commander/drop links, GB instead of GiB
  assert.doesNotMatch(board, /className="barcode"|className="chan-leds"|href="#commander"|href="#drop"|\bGiB\b/);
  assert.match(board, /kind="patch_bay_item"/);
  assert.match(board, /onClick=\{onPair\}/);

  // UnitCards: hides probe button when ready & online, shows when unready/offline
  assert.match(cards, /offline \|\| agent\.probe_status !== 'ready'/);
});

test('CommanderView declutters header & sidebar, unblocks non-Git send, adds self-heal and 429 relay UI', async () => {
  const cmd = await read('views/CommanderView.tsx');
  const opsCss = await read('ops.css');

  // Header core 3 + single-layer more tools popover
  assert.match(cmd, /class="war-mini-btn cmd-more-trigger"/);
  assert.match(cmd, /class="cmd-more-menu" role="menu"/);

  // Sidebar: no CMD // tag, plain New chat, merged search with local/all scope, single-host hides machine row, prominent empty new project
  assert.doesNotMatch(cmd, /t\('cmdTag'\)/);
  assert.match(cmd, /<span>\{t\('cmdNewChat'\)\}<\/span>/);
  assert.match(cmd, /class="cmd-search-scope"[\s\S]*t\('cmdSearchLocal'\)[\s\S]*t\('cmdSearchAll'\)/);
  assert.match(cmd, /\(roster\.length > 1 \|\| computeOnly\.length > 0\) && <div class="cmd-switch-group cmd-host-row">/);
  assert.match(cmd, /workspaces\.length === 0 && capabilities\.workspaces[\s\S]*cmd-empty-new-proj/);

  // Non-Git unblock & self-healing buttons
  assert.match(cmd, /showIsolation = !demo && !thread && \(!!draftTree \|\| !!\(repo && repo\.git\)\)/);
  assert.match(cmd, /t\('cmdDisableIsolation'\)/);
  assert.match(cmd, /t\('cmdGoSettings'\)/);
  assert.match(cmd, /t\('cmdReconnect'\)/);
  assert.match(cmd, /t\('cmdFallbackDefaultDir'\)/);

  // 429 cooling tag (not disabling button), amber rate card, relay banner, zero left accent border
  assert.match(cmd, /class="cmd-cool-tag"/);
  assert.match(cmd, /class="cmd-rate-card"/);
  assert.match(cmd, /t\('cmdRateLimitTitle'/);
  assert.match(cmd, /t\('cmdRateRelayBtn'/);
  assert.match(cmd, /t\('cmdRateAutoSwitch'\)/);
  assert.match(cmd, /class="cmd-relay-banner"/);
  assert.match(cmd, /extractRetryAtMs\(error\)/);
  assert.match(cmd, /markAdapterCooldown\(target\.node, target\.adapter, live\.retryAtMs\)/);
  assert.match(cmd, /pendingRelayRef\.current = undefined/);
  assert.match(cmd, /workspaceList === undefined/);
  assert.match(opsCss, /\.cmd-rate-card\s*\{/);
  assert.doesNotMatch(opsCss, /border-(?:left|inline-start)\s*:/i);
});

test('state.ts turn.failed propagates retry_at and retry_after_s to adapter cooldown', async ctx => {
  setupGlobals(ctx);
  cooldown.resetCooldowns();
  ctx.after(() => cooldown.resetCooldowns());

  const stateMod = await import(await moduleUrl('state.ts', {
    './api': apiUrl,
    './types': typesUrl,
    './cooldown': cooldownUrl,
  }, src => src + '\nexport { applyEvent, applyMesh };'));

  stateMod.applyMesh({
    demo: false,
    self: { id: 'desk', name: 'Desk', adapters: [{ id: 'codex', online: true }] },
    nodes: [{ id: 'desk', name: 'Desk', online: true, adapters: [{ id: 'codex', online: true }] }],
  });

  const target = { node: 'desk', adapter: 'codex' };
  const key = stateMod.threadKey(target, 't-429');
  const retryAtSec = Math.floor(Date.now() / 1000) + 180;
  stateMod.applyEvent({
    seq: 1, ts: new Date().toISOString(), node_id: 'desk', adapter_id: 'codex', thread_id: 't-429',
    type: 'turn.failed',
    payload: { code: 'rate_limited', error: 'HTTP 429', retry_after_s: 180, retry_at: retryAtSec },
  }, false, target, 't-429', key);

  const live = stateMod.getThreadState(stateMod.getState(), key);
  assert.equal(live.retryAtMs, retryAtSec * 1000);
  assert.equal(cooldown.getAdapterCooldown('desk', 'codex')?.until, retryAtSec * 1000);
});
