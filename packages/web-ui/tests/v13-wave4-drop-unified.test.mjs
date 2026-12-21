import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { h, render } from 'preact';
import { act } from 'preact/test-utils';
import { apiUrl, i18n, moduleUrl, typesUrl } from './load.mjs';

await i18n.withScope('drop', Promise.resolve());
await i18n.setLocale('zh-CN');
const { t } = i18n;

const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const stub = (names, code = '') => data(names.split(' ').map(name => `export const ${name}='${name}';`).join('') + code);

const stateUrl = data(`
  export const state = {}, calls = { sendClip: [], deleteClip: [], enqueue: [], dropped: [] };
  export const useStore = f => f(state), getState = () => state, subscribeState = () => () => {};
  export const selectCommander = () => {}, selectDrop = () => {};
  export const nodeIsOnline = n => n.online !== false, nodeAvailability = () => 'online';
`);
const { state, calls } = await import(stateUrl);

const ui = stub('Notice', 'export const themeAsset = () => "";');
const {
  default: DropView,
  filterDropClips,
  formatClipFileName,
  buildClipTextFile,
  resolveUnifiedPaste,
} = await import(await moduleUrl('views/DropView.tsx', {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
  'preact/hooks': import.meta.resolve('preact/hooks'),
  'preact/compat': import.meta.resolve('preact/compat'),
  '../api': apiUrl,
  '../types': typesUrl,
  '../state': stateUrl,
  '../uiCore': ui,
  '../draftStore': await moduleUrl('draftStore.ts'),
  '../kit': data(`import { state } from '${stateUrl}'; export const useMedia = () => Boolean(state.mobile);`),
  '../fleetSeats': stub('formatTtl', 'export const isEphemeralNode = () => false, transportBadge = () => "LAN";'),
  '../icons': stub('Activity Send ShieldCheck X'),
  '../IconsExtra': stub('ArrowLeftRight Cloud Cpu Monitor Radio'),
  '../openIcons': stub('Archive ArrowUp ChevronRight FileText Files Film FolderOpen ImageIcon Music RefreshCw Search UploadCloud'),
  '../RefreshButton': data("export const RefreshButton = 'button';"),
  '../SegmentedSwitch': stub('SegmentedSwitch'),
  '../hud': data('export const nodeRtt = () => 1;'),
  '../handoff': data('export const queueHandoff = () => {};'),
  '../routeApi': stub('dropDownloadPath handoffDrop notifyDropShare readClips readOutbox revokeShare shareDrop', `
    import { state, calls } from '${stateUrl}';
    export const MAX_MEDIA_SIZE = 25 * 1024 * 1024;
    export const clipTooLarge = text => new TextEncoder().encode(text).length > 64 * 1024;
    export const readRecent = async () => ({ files: state.recentFiles ?? [] });
    export const sendClip = async text => {
      calls.sendClip.push(text);
      const now = Math.floor(Date.now() / 1000);
      const clip = { id: 'clip-' + calls.sendClip.length, text, created_at: now, expires_at: now + 300 };
      state.clips = [clip, ...(state.clips ?? [])];
      return clip;
    };
    export const deleteClip = async id => {
      calls.deleteClip.push(id);
      state.clips = (state.clips ?? []).filter(c => c.id !== id);
      return { ok: true };
    };
    export const filesFromDrop = async dt => {
      calls.dropped.push(dt);
      return state.dropFiles ?? [];
    };
  `),
  '../drop': stub('cancel clearFinished jobMessage resume', `
    import { state, calls } from '${stateUrl}';
    const queue = [];
    export const getQueue = () => queue, subscribe = () => () => {}, isRemoteDrop = () => false;
    export const enqueue = (node, nodeName, files, epoch, opts) => calls.enqueue.push({ node, nodeName, files, epoch, opts });
    export const watchDropList = (_, set) => { set(state.clips ?? []); return () => {}; };
    export const watchDropUpdates = (_, __, cb) => { state.updateClips = cb; return () => {}; };
    export const liveClips = items => (items ?? []).filter(x => x.expires_at * 1000 > Date.now());
    export const dropWrite = (_, fn) => fn();
  `),
}, src => src.replace(/import '[^']+\.css';/g, '')));

const nodes = v => Array.isArray(v) ? v.flatMap(nodes) : v?.props ? [v, ...nodes(v.props.children)] : [];
const findAll = (v, type) => nodes(v).filter(n => n.type === type);
const props = (v, type) => findAll(v, type).map(n => n.props);
const text = v => Array.isArray(v) ? v.map(text).join('') : v?.props ? text(v.props.children) : typeof v === 'string' ? v : '';
const fireInput = (el, value) => (el.onInput ?? el.oninput)({ currentTarget: { value } });
const flush = () => act(async () => { await setImmediate(); });

const roots = new Set();
function mount(fn) {
  const root = {};
  roots.add(root);
  let tree;
  function Probe() { tree = fn(); return null; }
  return () => { act(() => render(h(Probe), root)); return tree; };
}

let copiedTexts = [];

test.beforeEach(ctx => {
  copiedTexts = [];
  for (const key of Object.keys(state)) delete state[key];
  calls.sendClip.length = 0;
  calls.deleteClip.length = 0;
  calls.enqueue.length = 0;
  calls.dropped.length = 0;
  const node = { id: 'desk', name: 'Desk', online: true, drop_enabled: true, adapters: [] };
  Object.assign(state, {
    nodes: [node],
    mesh: { self: node, can_check_update: true },
    dropNode: node.id,
    theme: {},
    epoch: 1,
    recovery: 0,
    demo: false,
    switching: false,
    hubOffline: false,
    mobile: false,
    clips: [],
    recentFiles: [],
    dropFiles: [],
  });

  const globals = {
    window: new EventTarget(),
    document: Object.assign(new EventTarget(), { activeElement: null }),
    navigator: { clipboard: { writeText: async value => { copiedTexts.push(value); } } },
    location: new URL('https://unit.test/#drop'),
  };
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

test('inline compose sends on Enter, ignores Shift+Enter / IME / blank, clears and shows feedback', async () => {
  const show = mount(DropView);
  show();
  await flush();

  const textarea = () => props(show(), 'textarea').find(p => p.class === 'drop-inline-input');
  const sendBtn = () => props(show(), 'button').find(p => p.class === 'drop-inline-send');
  const type = value => act(() => fireInput(textarea(), value));

  assert.equal(sendBtn().disabled, true);
  type('   \n  ');
  assert.equal(sendBtn().disabled, true);
  let prevented = false;
  await act(async () => {
    textarea().onKeyDown({ key: 'Enter', shiftKey: false, isComposing: false, preventDefault() { prevented = true; } });
  });
  assert.equal(prevented, true);
  assert.deepEqual(calls.sendClip, []);

  type('https://example.com/demo');
  assert.equal(sendBtn().disabled, false);

  // Shift+Enter inserts newline without sending
  prevented = false;
  await act(async () => {
    textarea().onKeyDown({ key: 'Enter', shiftKey: true, isComposing: false, preventDefault() { prevented = true; } });
  });
  assert.equal(prevented, false);
  assert.deepEqual(calls.sendClip, []);

  // IME composition Enter does not send
  await act(async () => {
    textarea().onKeyDown({ key: 'Enter', shiftKey: false, isComposing: true, preventDefault() { prevented = true; } });
  });
  assert.equal(prevented, false);
  assert.deepEqual(calls.sendClip, []);

  // Enter sends clip, clears input, shows sent feedback, prepends read item to unified log
  await act(async () => {
    textarea().onKeyDown({ key: 'Enter', shiftKey: false, isComposing: false, preventDefault() { prevented = true; } });
  });
  await flush();
  assert.equal(prevented, true);
  assert.deepEqual(calls.sendClip, ['https://example.com/demo']);
  assert.equal(textarea().value, '');
  assert.equal(sendBtn()['data-sent'], true);
  assert.ok(text(sendBtn().children).includes(t('clipSent')));

  const clipRows = props(show(), 'li').filter(p => typeof p.class === 'string' && p.class.includes('drop-clip-row'));
  assert.equal(clipRows.length, 1);
  assert.equal(clipRows[0]['data-unread'], false);
  assert.equal(props(show(), 'pre')[0].children, 'https://example.com/demo');
});

test('window Ctrl+V paste routes files to enqueue, text to inline compose with focus, and skips editable targets', async () => {
  const shot = new File(['png-bytes'], 'screenshot.png', { type: 'image/png' });
  const shotFromItems = new File(['jpg-bytes'], 'capture.jpg', { type: 'image/jpeg' });

  // Pure helper checks
  assert.deepEqual(
    resolveUnifiedPaste({ files: [shot], items: [], getData: () => '' }, { tagName: 'INPUT' }, null, { disabled: false, canSend: true }),
    { kind: 'ignore' },
  );
  assert.deepEqual(
    resolveUnifiedPaste({ files: [shot], items: [], getData: () => '' }, null, { tagName: 'TEXTAREA' }, { disabled: false, canSend: true }),
    { kind: 'ignore' },
  );
  assert.deepEqual(
    resolveUnifiedPaste({ files: [shot], items: [], getData: () => '' }, { isContentEditable: true }, null, { disabled: false, canSend: true }),
    { kind: 'ignore' },
  );
  assert.deepEqual(
    resolveUnifiedPaste({ files: [], items: [{ kind: 'file', getAsFile: () => shotFromItems }], getData: () => '' }, null, null, { disabled: false, canSend: true }),
    { kind: 'files', files: [shotFromItems] },
  );

  const show = mount(DropView);
  show();
  await flush();
  let focused = 0;
  const textareaNode = () => findAll(show(), 'textarea').find(n => n.props.class === 'drop-inline-input');
  textareaNode().ref.current = { focus() { focused++; }, style: {} };

  // 1. Editable activeElement -> ignored
  document.activeElement = { tagName: 'TEXTAREA' };
  let prevented = false;
  act(() => {
    const ev = Object.assign(new Event('paste'), {
      clipboardData: { files: [shot], items: [], getData: () => 'ignored' },
      preventDefault() { prevented = true; },
    });
    window.dispatchEvent(ev);
  });
  assert.equal(prevented, false);
  assert.equal(calls.enqueue.length, 0);
  assert.equal(textareaNode().props.value, '');

  // 2. Non-editable + file paste -> immediate enqueue
  document.activeElement = null;
  act(() => {
    const ev = Object.assign(new Event('paste'), {
      clipboardData: { files: [shot], items: [], getData: () => '' },
      preventDefault() { prevented = true; },
    });
    window.dispatchEvent(ev);
  });
  assert.equal(prevented, true);
  assert.equal(calls.enqueue.length, 1);
  assert.deepEqual(calls.enqueue[0].files, [shot]);

  // 3. Non-editable + text paste -> fills inline input & focuses, does NOT blind-send
  prevented = false;
  act(() => {
    const ev = Object.assign(new Event('paste'), {
      clipboardData: { files: [], items: [], getData: type => type === 'text/plain' ? 'secret-snippet-review-first' : '' },
      preventDefault() { prevented = true; },
    });
    window.dispatchEvent(ev);
  });
  assert.equal(prevented, true);
  assert.equal(textareaNode().props.value, 'secret-snippet-review-first');
  assert.equal(focused, 1);
  assert.deepEqual(calls.sendClip, []);

  // 4. Open <dialog open> modal -> paste is completely ignored (no silent upload or focus steal)
  document.querySelector = sel => (sel === 'dialog[open]' ? {} : null);
  prevented = false;
  act(() => {
    const ev = Object.assign(new Event('paste'), {
      clipboardData: { files: [shot], items: [], getData: () => 'modal-text' },
      preventDefault() { prevented = true; },
    });
    window.dispatchEvent(ev);
  });
  assert.equal(prevented, false);
  assert.equal(calls.enqueue.length, 1);
  assert.equal(textareaNode().props.value, 'secret-snippet-review-first');
  assert.equal(focused, 1);
  document.querySelector = () => null;

  // 5. Clipboard has files but receiver is offline (!canSend) -> surfaces pickReceiver error and does NOT fall back to text/plain
  assert.deepEqual(
    resolveUnifiedPaste({ files: [shot], items: [], getData: () => 'screenshot.png' }, null, null, { disabled: false, canSend: false }),
    { kind: 'error', key: 'pickReceiver' },
  );
  state.nodes[0].online = false;
  show();
  prevented = false;
  act(() => {
    const ev = Object.assign(new Event('paste'), {
      clipboardData: { files: [shot], items: [], getData: type => type === 'text/plain' ? 'screenshot.png' : '' },
      preventDefault() { prevented = true; },
    });
    window.dispatchEvent(ev);
  });
  assert.equal(prevented, true);
  assert.equal(calls.enqueue.length, 1);
  assert.equal(textareaNode().props.value, 'secret-snippet-review-first');
  assert.ok(text(show()).includes(t('pickReceiver')));
});

test('dropping plain text into unified drop zone populates inline compose and focuses without nothingFound error', async () => {
  const show = mount(DropView);
  show();
  await flush();
  let focused = 0;
  const textareaNode = () => findAll(show(), 'textarea').find(n => n.props.class === 'drop-inline-input');
  textareaNode().ref.current = { focus() { focused++; }, style: {} };
  const unified = () => props(show(), 'div').find(p => p.class === 'drop-zone-unified');

  // Drop plain text (no files)
  state.dropFiles = [];
  await act(async () => {
    unified().onDrop({
      preventDefault() {},
      dataTransfer: { getData: type => type === 'text/plain' ? 'https://hyperade.dev/drop' : '' },
    });
    await setImmediate();
  });
  assert.equal(textareaNode().props.value, 'https://hyperade.dev/drop');
  assert.equal(focused, 1);
  assert.ok(!text(show()).includes(t('nothingFound')));

  // Drop empty payload -> reports nothingFound
  await act(async () => {
    unified().onDrop({
      preventDefault() {},
      dataTransfer: { getData: () => '   ' },
    });
    await setImmediate();
  });
  assert.ok(text(show()).includes(t('nothingFound')));
});

test('text over 64 KiB offers one-click conversion to clip-YYYYMMDD-HHmmss.txt and streams via add([file])', async () => {
  const stamp = new Date(2026, 11, 21, 9, 5, 7);
  assert.equal(formatClipFileName(stamp), 'clip-20261221-090507.txt');
  const huge = '  第一行\n' + 'A'.repeat(66 * 1024) + '\n末尾保留  ';
  const built = buildClipTextFile(huge, stamp);
  assert.equal(built.name, 'clip-20261221-090507.txt');
  assert.match(built.type, /^text\/plain/);
  assert.equal(await built.text(), huge);

  const show = mount(DropView);
  show();
  await flush();
  const textarea = () => props(show(), 'textarea').find(p => p.class === 'drop-inline-input');
  const sendBtn = () => props(show(), 'button').find(p => p.class === 'drop-inline-send');
  const asFileBtn = () => props(show(), 'button').find(p => typeof p.class === 'string' && p.class.includes('drop-clip-as-file'));

  act(() => fireInput(textarea(), huge));
  assert.equal(sendBtn().disabled, true);
  assert.ok(asFileBtn(), 'expected send-as-txt fallback button');
  assert.equal(asFileBtn().disabled, false);

  act(() => asFileBtn().onClick());
  assert.equal(calls.enqueue.length, 1);
  assert.equal(calls.enqueue[0].files.length, 1);
  const uploaded = calls.enqueue[0].files[0];
  assert.match(uploaded.name, /^clip-\d{8}-\d{6}\.txt$/);
  assert.equal(await uploaded.text(), huge);
  assert.equal(textarea().value, '');
  assert.equal(sendBtn()['data-sent'], true);

  // When receiver is offline (!canSend), fallback button is disabled and shows pickReceiver guidance
  state.nodes[0].online = false;
  act(() => fireInput(textarea(), huge));
  assert.equal(asFileBtn().disabled, true);
  assert.ok(text(show()).includes(t('pickReceiver')));
});

test('right record stream unifies files and clips with zero drawer, zero empty footprint, unified search, copy/delete and mobile parity', async () => {
  const nowSec = Math.floor(Date.now() / 1000);
  state.recentFiles = [{ name: 'report-alpha.pdf', size: 1280, mtime: nowSec }];
  state.clips = [];

  // Pure filter helper checks
  assert.deepEqual(
    filterDropClips([
      { id: '1', text: 'Alpha Link', created_at: nowSec, expires_at: nowSec + 60 },
      { id: '2', text: 'Beta Note', created_at: nowSec, expires_at: nowSec + 60 },
      { id: '3', text: 'Alpha Expired', created_at: nowSec, expires_at: 1 },
    ], 'ALPHA', nowSec * 1000).map(c => c.id),
    ['1'],
  );

  // Desktop: 0 clips -> 0 details & 0 clip rows
  const show = mount(DropView);
  show();
  await flush();
  assert.equal(props(show(), 'details').length, 0);
  assert.equal(props(show(), 'li').filter(p => typeof p.class === 'string' && p.class.includes('drop-clip-row')).length, 0);
  assert.ok(text(show()).includes('report-alpha.pdf'));

  // Populate clips + test unified search across both clips and files
  state.clips = [
    { id: 'c1', text: 'deploy token alpha-42', created_at: nowSec, expires_at: nowSec + 300 },
    { id: 'c2', text: 'unrelated memo', created_at: nowSec, expires_at: nowSec + 300 },
  ];
  act(() => { state.updateClips(); });
  await flush();
  assert.equal(props(show(), 'li').filter(p => typeof p.class === 'string' && p.class.includes('drop-clip-row')).length, 2);

  // Open search and filter by 'alpha' -> matches 1 clip + 1 file
  props(show(), 'button').find(p => p.class === 'query-go').onClick();
  const searchInput = () => props(show(), 'input').find(p => p.placeholder === t('searchFile'));
  act(() => fireInput(searchInput(), 'alpha'));
  const clipRows = () => props(show(), 'li').filter(p => typeof p.class === 'string' && p.class.includes('drop-clip-row'));
  assert.equal(clipRows().length, 1);
  assert.equal(props(show(), 'pre')[0].children, 'deploy token alpha-42');
  assert.ok(text(show()).includes('report-alpha.pdf'));

  // Copy marks read & copies exact text
  const copyBtn = props(show(), 'button').find(p => typeof p.class === 'string' && p.class.includes('drop-clip-copy'));
  act(() => copyBtn.onClick());
  await flush();
  assert.deepEqual(copiedTexts, ['deploy token alpha-42']);
  assert.equal(clipRows()[0]['data-unread'], false);

  // Delete requires confirmation
  let confirmed = false;
  window.confirm = msg => { assert.equal(msg, t('clipDeleteConfirm')); return confirmed; };
  const delBtn = () => props(show(), 'button').find(p => p['aria-label'] === t('clipDelete'));
  await act(async () => { delBtn().onClick(); });
  assert.deepEqual(calls.deleteClip, []);
  confirmed = true;
  await act(async () => { delBtn().onClick(); });
  await flush();
  assert.deepEqual(calls.deleteClip, ['c1']);

  // Mobile parity: unified card + unified transfer-files list + zero details
  state.mobile = true;
  state.clips = [{ id: 'm1', text: 'mobile quick text', created_at: nowSec, expires_at: nowSec + 300 }];
  act(() => { state.updateClips(); });
  await flush();
  assert.equal(props(show(), 'details').length, 0);
  assert.ok(props(show(), 'div').some(p => p.class === 'mobile-drop-unified'));
  assert.ok(props(show(), 'div').some(p => p.class === 'drop-inline-compose'));
  assert.equal(props(show(), 'ul').filter(p => p.class === 'transfer-files').length, 1);
  assert.equal(props(show(), 'pre')[0].children, 'mobile quick text');

  // Keyboard Enter/Space expand on clip row marks item as read via toggleClipExpand
  assert.equal(props(show(), 'li').find(p => typeof p.class === 'string' && p.class.includes('drop-clip-row'))['data-unread'], true);
  act(() => {
    props(show(), 'pre')[0].onKeyDown({ key: 'Enter', preventDefault() {} });
  });
  const expandedMobileRow = props(show(), 'li').find(p => typeof p.class === 'string' && p.class.includes('drop-clip-row'));
  assert.equal(expandedMobileRow['data-expanded'], true);
  assert.equal(expandedMobileRow['data-unread'], false);
});

test('ops.css .drop-inline-err uses global semantic error token var(--bad) instead of var(--out)', () => {
  const css = readFileSync(new URL('../src/ops.css', import.meta.url), 'utf8');
  const match = css.match(/\.drop-inline-err\s*\{[^}]*\}/);
  assert.ok(match, 'expected .drop-inline-err rule in ops.css');
  assert.match(match[0], /color:\s*var\(--bad\b/);
  assert.doesNotMatch(match[0], /var\(--out\)/);
});
