import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import { apiUrl, i18n, moduleUrl, routeApiUrl, typesUrl } from './load.mjs';

const noCss = src => src.replace(/^import '.*\.css';/gm, '');
const dataMod = src => 'data:text/javascript;base64,' + Buffer.from(src).toString('base64');

class FakeElement {
  childNodes = [];
  events = {};
  style = {};
  value = '';
  disabled = false;
  files = [];
  onclick = null;
  oninput = null;
  onchange = null;
  onsubmit = null;
  constructor(name, data) {
    this.nodeType = name ? 1 : 3;
    this.localName = name;
    this.data = data;
  }
  get firstChild() { return this.childNodes[0] ?? null; }
  get nextSibling() {
    const siblings = this.parentNode?.childNodes;
    return siblings?.[siblings.indexOf(this) + 1] ?? null;
  }
  get textContent() { return this.data ?? this.childNodes.map(n => n.textContent).join(''); }
  appendChild(child) { this.insertBefore(child, null); }
  insertBefore(child, before) {
    if (child === before) return;
    child.parentNode?.removeChild(child);
    this.childNodes.splice(before ? this.childNodes.indexOf(before) : this.childNodes.length, 0, child);
    child.parentNode = this;
  }
  removeChild(child) {
    const idx = this.childNodes.indexOf(child);
    if (idx >= 0) this.childNodes.splice(idx, 1);
    child.parentNode = null;
  }
  setAttribute(key, value) { this[key] = value; }
  removeAttribute(key) { delete this[key]; }
  addEventListener(type, listener) { this.events[type] = listener; }
  removeEventListener(type) { delete this.events[type]; }
  click() {
    if (this.disabled) return;
    this.events.click?.call(this, { type: 'click', currentTarget: this, target: this, preventDefault() {} });
  }
  fire(type, extra = {}) {
    this.events[type]?.call(this, { type, currentTarget: this, target: this, preventDefault() {}, ...extra });
  }
  all(predicate) {
    const match = typeof predicate === 'string'
      ? this.localName === predicate
      : typeof predicate === 'function' ? predicate(this) : false;
    return [...(match ? [this] : []), ...this.childNodes.flatMap(n => n.all(predicate))];
  }
}

function setupGlobals(ctx) {
  const prev = {
    document: globalThis.document,
    window: globalThis.window,
    location: globalThis.location,
    localStorage: globalThis.localStorage,
  };
  const mounted = [];
  const win = new EventTarget();
  const storage = new Map();
  globalThis.window = win;
  globalThis.location = { origin: 'http://localhost', hash: '#topology' };
  globalThis.localStorage = {
    getItem: k => storage.get(k) ?? null,
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: k => storage.delete(k),
  };
  globalThis.document = {
    createElement: name => new FakeElement(name),
    createElementNS: (_, name) => new FakeElement(name),
    createTextNode: data => new FakeElement(null, data),
  };
  ctx.after(() => {
    try {
      for (const root of mounted.splice(0)) act(() => render(null, root));
    } finally {
      for (const [key, value] of Object.entries(prev)) {
        if (value === undefined) delete globalThis[key];
        else globalThis[key] = value;
      }
    }
  });
  const mount = vnode => {
    const root = new FakeElement('div');
    mounted.push(root);
    act(() => render(vnode, root));
    return root;
  };
  return { win, storage, mount };
}

async function loadMorningBriefHarness() {
  const jsx = import.meta.resolve('preact/jsx-runtime');
  const hooks = import.meta.resolve('preact/hooks');
  const iconsUrl = await moduleUrl('icons.tsx', { 'preact/jsx-runtime': jsx });
  const uiUrl = dataMod('export const Modal = "dialog", Notice = "aside";');

  const stateUrl = dataMod(`
    const listeners = new Set();
    export const state = {
      epoch: 7,
      recovery: 0,
      pendingApprovals: 0,
      inboxCount: 0,
      mesh: { self: { id: 'host-local', name: '主力电脑' }, local_setup: true },
      nodes: [
        {
          id: 'host-local',
          name: '主力电脑',
          online: true,
          transport: 'loopback',
          drop_enabled: true,
          adapters: [
            { id: 'codex', online: true, probe_status: 'ready' },
            { id: 'agy-acp', online: true, probe_status: 'ready' },
            { id: 'claude-code', online: true, probe_status: 'ready' },
          ],
        },
        {
          id: 'peer-gpu',
          name: '工作室服务器',
          online: true,
          transport: 'lan',
          drop_enabled: true,
          adapters: [{ id: 'codex', online: true, probe_status: 'ready' }],
        },
      ],
    };
    export const selections = [];
    export const inboxCounts = [];
    export const getState = () => state;
    export const useStore = selector => selector(state);
    export const nodeIsOnline = n => n?.online === true;
    export const selectCommander = sel => selections.push(sel);
    export const setInboxPending = n => { state.inboxCount = n; inboxCounts.push(n); };
    export const notify = () => listeners.forEach(fn => fn());
  `);

  const dropUrl = dataMod(`
    export const enqueued = [];
    export const isRemoteDrop = (node, mesh) => mesh?.local_setup === false || node.id !== mesh?.self?.id;
    export const enqueue = (node, nodeName, files, epoch, options) => {
      enqueued.push({ node, nodeName, files, epoch, options });
    };
  `);

  const extUrl = dataMod(`
    export const staged = [];
    export const stageExtensionPrompt = (epoch, prompt) => {
      staged.push({ epoch, prompt });
    };
  `);

  const routeStubUrl = dataMod(`
    export const clips = [];
    export const clipTooLarge = text => new TextEncoder().encode(text).length > 64 * 1024;
    export const sendClip = async text => {
      clips.push(text);
      return { id: 'clip-1', text, expires_at: Math.floor(Date.now() / 1000) + 3600 };
    };
  `);

  const inboxUrl = await moduleUrl('views/DecisionInbox.tsx', {
    'preact/jsx-runtime': jsx,
    'preact/hooks': hooks,
    '../api': apiUrl,
    '../ui': uiUrl,
  }, noCss);

  const briefUrl = await moduleUrl('views/MorningBrief.tsx', {
    'preact/jsx-runtime': jsx,
    'preact/hooks': hooks,
    '../api': apiUrl,
    '../drop': dropUrl,
    '../extensionsApi': extUrl,
    '../icons': iconsUrl,
    '../routeApi': routeStubUrl,
    '../state': stateUrl,
    '../types': typesUrl,
    '../uiCore': uiUrl,
    './DecisionInbox': inboxUrl,
  }, noCss);

  const [mod, stateMod, dropMod, extMod, routeMod] = await Promise.all([
    import(briefUrl),
    import(stateUrl),
    import(dropUrl),
    import(extUrl),
    import(routeStubUrl),
  ]);
  return { mod, stateMod, dropMod, extMod, routeMod };
}

async function flush(times = 3) {
  for (let i = 0; i < times; i++) {
    await act(async () => { await setImmediate(); });
  }
}

test('Section 1 (等你拍板): 0-footprint when empty; renders and settles approve/reject via DecisionInbox', async ctx => {
  await i18n.setLocale('zh-CN');
  const { mount } = setupGlobals(ctx);
  const { mod, stateMod } = await loadMorningBriefHarness();

  let pendingItems = [];
  const calls = [];
  ctx.mock.method(globalThis, 'fetch', async (url, init = {}) => {
    calls.push([url, init.method ?? 'GET', init.body ? JSON.parse(init.body) : undefined]);
    if (String(url).startsWith('/api/inbox?')) {
      return Response.json({ items: pendingItems, pending_count: pendingItems.length });
    }
    if (String(url).includes('/resolve')) {
      pendingItems = pendingItems.filter(item => !String(url).includes(item.id));
      return Response.json({ ok: true, status: 'settled' });
    }
    if (String(url).startsWith('/api/automations/brief')) {
      return Response.json({ rules_count: 0, hours: 24, runs: [] });
    }
    return Response.json({});
  });

  // Case A: 0 pending -> Section 1 completely hidden (0 footprint)
  const emptyRoot = mount(h(mod.default, { localSetup: true, demo: false }));
  await flush();
  assert.equal(emptyRoot.all(n => n['data-mb-section'] === 'pending').length, 0);
  act(() => render(null, emptyRoot));

  // Case B: 2 pending approvals -> renders plain language machine/agent names + approve/reject buttons
  pendingItems = [
    {
      id: 'dec-1',
      source: 'adapter',
      kind: 'approval',
      node_id: 'host-local',
      adapter_id: 'codex',
      thread_id: 'thr-1',
      epoch: 7,
      request_id: 'req-1',
      title: '运行数据库迁移脚本',
      summary: '即将执行 python manage.py migrate',
      options_json: '[]',
      risk_level: 'high',
      filtered: false,
      status: 'pending',
      reason: '',
      created_at: 1700000000,
      settled_at: '',
    },
    {
      id: 'dec-2',
      source: 'adapter',
      kind: 'approval',
      node_id: 'peer-gpu',
      adapter_id: 'claude-code',
      thread_id: 'thr-2',
      epoch: 7,
      request_id: 'req-2',
      title: '删除临时缓存目录',
      summary: '清理 /tmp/cache',
      options_json: '[]',
      risk_level: 'medium',
      filtered: false,
      status: 'pending',
      reason: '',
      created_at: 1700000010,
      settled_at: '',
    },
  ];

  const root = mount(h(mod.default, { localSetup: true, demo: false }));
  await flush();
  const pendingSec = root.all(n => n['data-mb-section'] === 'pending');
  assert.equal(pendingSec.length, 1);
  assert.match(pendingSec[0].textContent, /等你拍板/);
  assert.match(pendingSec[0].textContent, /主力电脑 · Codex/);
  assert.match(pendingSec[0].textContent, /工作室服务器 · Claude Code/);

  const approveBtns = pendingSec[0].all('button').filter(b => b.textContent === '批准继续');
  assert.equal(approveBtns.length, 2);

  // Click approve on first decision -> sends accept & slides out
  await act(async () => { approveBtns[0].click(); });
  await flush();
  const resolve1 = calls.find(c => c[0] === '/api/inbox/dec-1/resolve');
  assert.ok(resolve1, 'must post resolve for dec-1');
  assert.deepEqual(resolve1[2], { decision: 'accept' });
  assert.equal(root.all(n => n['data-decision-id'] === 'dec-1').length, 0);
  assert.equal(root.all(n => n['data-decision-id'] === 'dec-2').length, 1);

  // Click reject on second decision -> sends decline & Section 1 disappears completely
  const rejectBtn = root.all('button').find(b => b.textContent === '驳回');
  assert.ok(rejectBtn);
  await act(async () => { rejectBtn.click(); });
  await flush();
  const resolve2 = calls.find(c => c[0] === '/api/inbox/dec-2/resolve');
  assert.ok(resolve2);
  assert.deepEqual(resolve2[2], { decision: 'decline' });
  assert.equal(root.all(n => n['data-mb-section'] === 'pending').length, 0);
  assert.equal(stateMod.state.inboxCount, 0);
  act(() => render(null, root));

  // Case C: filtered approval delegates to DecisionItemCard with accept disabled
  pendingItems = [{
    id: 'dec-filtered',
    source: 'adapter',
    kind: 'approval',
    node_id: 'host-local',
    adapter_id: 'codex',
    thread_id: 'thr-3',
    epoch: 7,
    request_id: 'req-3',
    title: '包含疑似凭据的审批',
    summary: '[redacted]',
    options_json: '[]',
    risk_level: 'critical',
    filtered: true,
    status: 'pending',
    reason: '',
    created_at: 1700000020,
    settled_at: '',
  }];
  const filteredRoot = mount(h(mod.default, { localSetup: true, demo: false }));
  await flush();
  const filteredAccept = filteredRoot.all('button').find(b => b.textContent === '同意');
  assert.ok(filteredAccept && filteredAccept.disabled === true, 'filtered item must disable accept');
  assert.equal(filteredRoot.all('button').filter(b => b.textContent === '批准继续').length, 0);
});

test('Section 2 (今日自动化晨报): pins failures on top, auto-fix excludes failed adapter, shows fallback note & empty guide', async ctx => {
  await i18n.setLocale('zh-CN');
  const { mount } = setupGlobals(ctx);
  const { mod, stateMod, extMod } = await loadMorningBriefHarness();

  const tsOk = Math.floor(new Date(2026, 11, 21, 9, 5).getTime() / 1000);
  const tsFail = Math.floor(new Date(2026, 11, 21, 8, 30).getTime() / 1000);

  let briefPayload = {
    rules_count: 2,
    hours: 24,
    runs: [
      {
        run_id: 'run-ok',
        auto_id: 'auto-daily',
        auto_name: '早 9 点仓库巡检',
        status: 'ok',
        started_at: tsOk - 60,
        finished_at: tsOk,
        summary: '巡检完成',
        target_kind: 'thread',
        target: { node_id: 'host-local', adapter_id: 'agy-acp', thread_id: 'thr-ok-1' },
        digest: {
          excerpt: '过去 24 小时共合并 4 个 PR，单测全绿，无阻塞项。',
          target_adapter: 'agy-acp',
          node_id: 'host-local',
          thread_id: 'thr-ok-1',
          fallback_from: 'codex',
        },
      },
      {
        run_id: 'run-fail',
        auto_id: 'auto-sec',
        auto_name: '夜间安全扫描',
        status: 'failed',
        started_at: tsFail - 30,
        finished_at: tsFail,
        summary: '依赖审计命令退出码 1',
        target_kind: 'thread',
        target: { node_id: 'host-local', adapter_id: 'codex', thread_id: 'thr-fail-1' },
        digest: {
          excerpt: '检测到 1 个高危 CVE，自动补丁脚本在安装阶段失败。',
          target_adapter: 'codex',
          node_id: 'host-local',
          thread_id: 'thr-fail-1',
          error_code: 'exit_1',
        },
      },
    ],
  };

  let briefStatus = 200;
  ctx.mock.method(globalThis, 'fetch', async url => {
    if (String(url).startsWith('/api/inbox?')) return Response.json({ items: [], pending_count: 0 });
    if (String(url).startsWith('/api/automations/brief')) {
      if (briefStatus === 404) return new Response(JSON.stringify({ error: 'not_found' }), { status: 404 });
      return Response.json(briefPayload);
    }
    return Response.json({});
  });

  const root = mount(h(mod.default, { localSetup: true, demo: false }));
  await flush();

  const runCards = root.all(n => n.localName === 'article' && n['data-run-status']);
  assert.equal(runCards.length, 2);
  // Failed item must be pinned first!
  assert.equal(runCards[0]['data-run-status'], 'failed');
  assert.equal(runCards[1]['data-run-status'], 'ok');
  assert.match(runCards[0].textContent, /夜间安全扫描/);
  assert.match(runCards[1].textContent, /早 9 点仓库巡检 · 已完成/);
  assert.match(runCards[1].textContent, /注：Codex 冷却中，已由 Antigravity 自动代跑完成/);
  assert.match(runCards[1].textContent, /过去 24 小时共合并 4 个 PR/);

  // Click "让它自动修" -> stages prompt and chooses healthy adapter EXCLUDING failed 'codex'
  const fixBtn = runCards[0].all('button').find(b => b.textContent === '让它自动修');
  assert.ok(fixBtn);
  fixBtn.click();
  assert.equal(extMod.staged.length, 1);
  assert.equal(extMod.staged[0].epoch, 7);
  assert.match(extMod.staged[0].prompt, /夜间安全扫描/);
  assert.match(extMod.staged[0].prompt, /exit_1/);
  assert.equal(stateMod.selections.at(-1).node, 'host-local');
  assert.equal(stateMod.selections.at(-1).adapter, 'agy-acp');
  assert.equal(location.hash, '#commander');

  // Click "追发一句指示" -> opens target thread directly
  location.hash = '#topology';
  const followBtn = runCards[0].all('button').find(b => b.textContent === '追发一句指示');
  assert.ok(followBtn);
  followBtn.click();
  assert.deepEqual(stateMod.selections.at(-1), {
    node: 'host-local',
    adapter: 'codex',
    workspace: '',
    thread: 'thr-fail-1',
    intent: 'chat',
  });
  assert.equal(location.hash, '#commander');

  // Click "查看全文" on ok run -> opens ok thread
  location.hash = '#topology';
  const viewBtn = runCards[1].all('button').find(b => b.textContent === '查看全文');
  assert.ok(viewBtn);
  viewBtn.click();
  assert.equal(stateMod.selections.at(-1).thread, 'thr-ok-1');
  assert.equal(location.hash, '#commander');

  // 0 rules state -> gentle guidance + #automations link
  act(() => render(null, root));
  briefPayload = { rules_count: 0, hours: 24, runs: [] };
  const emptyRoot = mount(h(mod.default, { localSetup: true, demo: false }));
  await flush();
  const emptyBox = emptyRoot.all(n => n['data-mb-empty'] === 'no-rules');
  assert.equal(emptyBox.length, 1);
  assert.match(emptyBox[0].textContent, /设置早 9 点每日自动化后，每天醒来在此一屏查看结论/);
  assert.ok(emptyBox[0].all('a').some(a => a.href === '#automations'));
  act(() => render(null, emptyRoot));

  // 404 graceful degradation -> does not crash or show red error banner
  briefStatus = 404;
  const fallbackRoot = mount(h(mod.default, { localSetup: true, demo: false }));
  await flush();
  assert.equal(fallbackRoot.all(n => n['data-mb-empty'] === 'no-rules').length, 1);
});

test('Section 3 (随手丢给电脑): drop mode calls sendClip / enqueue; agent mode stages prompt & jumps #commander', async ctx => {
  await i18n.setLocale('zh-CN');
  const { mount } = setupGlobals(ctx);
  const { mod, stateMod, dropMod, extMod, routeMod } = await loadMorningBriefHarness();

  ctx.mock.method(globalThis, 'fetch', async url => {
    if (String(url).startsWith('/api/inbox?')) return Response.json({ items: [], pending_count: 0 });
    if (String(url).startsWith('/api/automations/brief')) return Response.json({ rules_count: 0, hours: 24, runs: [] });
    return Response.json({});
  });

  const root = mount(h(mod.default, { localSetup: true, demo: false }));
  await flush();

  const dropSec = root.all(n => n['data-mb-section'] === 'drop')[0];
  assert.ok(dropSec);
  const textInput = dropSec.all('input').find(i => i.type === 'text');
  const fileInput = dropSec.all('input').find(i => i.type === 'file');
  const form = dropSec.all('form')[0];

  // Default mode: drop -> sendClip
  await act(async () => {
    textInput.value = '帮我记一下这个会议链接 https://example.test/doc';
    textInput.fire('input');
  });
  await act(async () => { form.fire('submit'); });
  await flush();
  assert.deepEqual(routeMod.clips, ['帮我记一下这个会议链接 https://example.test/doc']);
  assert.match(dropSec.textContent, /已投递到电脑剪贴板/);

  // Oversized text -> auto converts to .txt File and calls enqueue
  const bigText = 'A'.repeat(70 * 1024);
  await act(async () => {
    textInput.value = bigText;
    textInput.fire('input');
  });
  await act(async () => { form.fire('submit'); });
  await flush();
  assert.equal(dropMod.enqueued.length, 1);
  assert.equal(dropMod.enqueued[0].node, 'host-local');
  assert.match(dropMod.enqueued[0].files[0].name, /^clip-.*\.txt$/);

  // Pick image file -> calls enqueue directly
  const fakeImg = new File(['pngdata'], 'shot.png', { type: 'image/png' });
  await act(async () => {
    fileInput.files = [fakeImg];
    fileInput.fire('change');
  });
  assert.equal(dropMod.enqueued.length, 2);
  assert.equal(dropMod.enqueued[1].files[0].name, 'shot.png');
  assert.match(dropSec.textContent, /已加入传输队列：1 个文件/);

  // Switch mode to "直接派给主力助手" -> stageExtensionPrompt + selectCommander + #commander
  const agentModeBtn = dropSec.all('button').find(b => b.textContent === '直接派给主力助手');
  assert.ok(agentModeBtn);
  await act(async () => { agentModeBtn.click(); });
  await act(async () => {
    textInput.value = '把刚提交的 PR 补上边界单测';
    textInput.fire('input');
  });
  await act(async () => { form.fire('submit'); });
  assert.equal(extMod.staged.at(-1).epoch, 7);
  assert.equal(extMod.staged.at(-1).prompt, '把刚提交的 PR 补上边界单测');
  assert.equal(stateMod.selections.at(-1).node, 'host-local');
  assert.equal(stateMod.selections.at(-1).adapter, 'codex');
  assert.equal(location.hash, '#commander');
});

test('MorningBriefStrip: returns null when empty or in demo mode; expands and collapses when active', async ctx => {
  await i18n.setLocale('zh-CN');
  const { mount } = setupGlobals(ctx);
  const { mod } = await loadMorningBriefHarness();

  let briefRuns = [];
  let inboxItems = [];
  ctx.mock.method(globalThis, 'fetch', async url => {
    if (String(url).startsWith('/api/inbox?')) return Response.json({ items: inboxItems, pending_count: inboxItems.length });
    if (String(url).startsWith('/api/automations/brief')) return Response.json({ rules_count: 1, hours: 24, runs: briefRuns });
    return Response.json({});
  });

  // Demo mode -> null
  const demoRoot = mount(h(mod.MorningBriefStrip, { localSetup: true, demo: true }));
  await flush();
  assert.equal(demoRoot.childNodes.length, 0);
  act(() => render(null, demoRoot));

  // Empty (0 pending, 0 runs) -> null (0 footprint)
  const emptyRoot = mount(h(mod.MorningBriefStrip, { localSetup: true, demo: false }));
  await flush();
  assert.equal(emptyRoot.childNodes.length, 0);
  act(() => render(null, emptyRoot));

  // Active data -> renders single-line strip, expands & collapses
  inboxItems = [{
    id: 'dec-strip-1',
    source: 'adapter',
    kind: 'approval',
    node_id: 'host-local',
    adapter_id: 'codex',
    thread_id: 'thr-s1',
    epoch: 7,
    request_id: 'req-s1',
    title: '允许发布构建',
    summary: '执行 npm run build',
    options_json: '[]',
    risk_level: 'normal',
    filtered: false,
    status: 'pending',
    reason: '',
    created_at: 1700000100,
    settled_at: '',
  }];
  briefRuns = [
    {
      run_id: 'r-1', auto_id: 'a-1', auto_name: '晨间汇总', status: 'ok',
      started_at: 1700000000, finished_at: 1700000060, summary: '完成', target_kind: 'thread',
      digest: { excerpt: '一切正常', target_adapter: 'codex', node_id: 'host-local', thread_id: 'thr-1' },
    },
    {
      run_id: 'r-2', auto_id: 'a-2', auto_name: '备份检查', status: 'timeout',
      started_at: 1700000020, finished_at: 1700000080, summary: '超时', target_kind: 'thread',
      digest: { excerpt: '连接远端存储超时', target_adapter: 'codex', node_id: 'host-local', thread_id: 'thr-2' },
    },
  ];

  const activeRoot = mount(h(mod.MorningBriefStrip, { localSetup: true, demo: false }));
  await flush();
  const strip = activeRoot.all(n => n['data-view'] === 'morning-brief-strip');
  assert.equal(strip.length, 1);
  assert.match(strip[0].textContent, /1 项待拍板/);
  assert.match(strip[0].textContent, /1 条自动化已完成/);
  assert.match(strip[0].textContent, /1 条需关注/);
  assert.equal(strip[0].all(n => n['data-mb-section'] === 'pending').length, 0, 'collapsed by default');

  const toggleBtn = strip[0].all('button').find(b => b.textContent === '展开查看');
  assert.ok(toggleBtn);
  await act(async () => { toggleBtn.click(); });
  assert.equal(strip[0].all(n => n['data-mb-section'] === 'pending').length, 1);
  assert.equal(strip[0].all(n => n['data-mb-section'] === 'automations').length, 1);

  const collapseBtn = strip[0].all('button').find(b => b.textContent === '收起');
  assert.ok(collapseBtn);
  await act(async () => { collapseBtn.click(); });
  assert.equal(strip[0].all(n => n['data-mb-section'] === 'pending').length, 0);
});

test('MobileHome decluttering: mounts MorningBrief first, drops mobile-ios-card and duplicate nav buttons', async () => {
  const home = await readFile(new URL('../src/MobileHome.tsx', import.meta.url), 'utf8');
  assert.ok(home.indexOf('<MorningBrief ') > 0 && home.indexOf('<MorningBrief ') < home.indexOf('<MobileMesh '),
    'MorningBrief must render at the top of MobileHome before MobileMesh');
  assert.match(home, /lazyView\(.*import\('\.\/views\/MorningBrief'\)/);
  assert.doesNotMatch(home, /mobile-ios-card|mobile-ingress/);
  assert.doesNotMatch(home, /href="#commander"|href="#drop"/);
  assert.match(home, /className="mobile-patch-grid"/);
  assert.match(home, /t\('discover'\)/);
  assert.match(home, /<ExtensionHost kind="patch_bay_item"/);

  const css = await readFile(new URL('../src/views/morningBrief.css', import.meta.url), 'utf8');
  assert.doesNotMatch(css, /\bborder-(?:left|inline-start)\b/i);
  assert.doesNotMatch(css, /box-shadow\s*:[^;]*\binset\b/i);
});
