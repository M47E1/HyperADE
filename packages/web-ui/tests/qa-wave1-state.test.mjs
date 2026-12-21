import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { apiUrl, i18n, moduleUrl, typesUrl } from './load.mjs';

const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const cmd = await read('views/CommanderView.tsx');
const room = await read('views/RoomView.tsx');
const drop = await read('views/DropView.tsx');
const between = (src, start, end) => {
  const i = src.indexOf(start), j = src.indexOf(end, i);
  assert.ok(i >= 0 && j > i, start);
  return src.slice(i, j);
};
const storage = new Map();
Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
  getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value),
  removeItem: key => storage.delete(key),
} });
const storeUrl = await moduleUrl('draftStore.ts');
const store = await import(storeUrl);
const reload = () => import(storeUrl + '#' + storage.size);
const dest = { node: 'desk', adapter: 'codex', workspace: 'repo', thread: 't' };
const scope = (w = '', t = '', pane = 'primary', n = 'desk', a = 'codex') => JSON.stringify([pane, n, a, t, w]);
const media = media_id => ({ media_id, name: 'same.png' });

test('QA-041 folder picker cannot send plain files, empty picks or stale confirmations', async () => {
  const { summarizeFolder } = await import(await moduleUrl('views/DropView.tsx', {}, src =>
    'export ' + between(src, 'function summarizeFolder(', 'export default function DropView')));
  const node = { id: 'a', name: 'A' };
  const file = { name: 'x', size: 3 };
  assert.equal(summarizeFolder(node, []), undefined);
  assert.equal(summarizeFolder(node, [file]), undefined);
  const files = ['目录/x', '目录/sub/x', '目录/y'].map(webkitRelativePath =>
    ({ ...file, webkitRelativePath, name: webkitRelativePath.split('/').at(-1) }));
  assert.deepEqual(summarizeFolder(node, files), {
    nodeId: 'a', nodeName: 'A', folderLabel: '目录', files, totalBytes: 9, duplicateCount: 1,
  });
  assert.match(drop, /webkitdirectory: true, directory: true/);
  assert.match(drop, /'webkitdirectory' in HTMLInputElement.prototype/);
  assert.doesNotMatch(between(drop, '<input ref={folderInput}', '<button class="drop-pad"'), /pickFiles|enqueue|\badd\(/);
  assert.match(drop, /pendingFolder.nodeId !== selected[^]*?add\(pendingFolder.files\)/);
  assert.match(drop, /pickFiles\(e.currentTarget.files\)/);
  assert.match(drop, /filesFromDrop\(e.dataTransfer\)/);
});

test('QA-025/063 selection survives failed probes, but not removal or a mode change', async ctx => {
  globalThis.location = { hash: '', origin: 'https://unit.test' };
  ctx.after(() => delete globalThis.location);
  const s = await import(await moduleUrl('state.ts', { './api': apiUrl, './types': typesUrl },
    src => src + '\nexport { applyMesh, recoverThreads };'));
  const peer = { id: 'peer', adapters: ['agy-acp'] };
  assert.equal(s.getState().selectionPicked, false);
  s.selectCommander(dest);
  for (const probe_status of ['error', 'needs_login', 'not_installed', 'ready']) {
    s.applyMesh({ nodes: [peer, { id: 'desk', online: false, adapters: [{ id: 'codex', online: false, probe_status }] }] });
    assert.equal(s.getState().selection, dest);
    assert.ok(s.getState().selectionPicked);
  }
  s.applyMesh({ nodes: [{ id: 'desk', adapters: [{ id: 'other', probe_status: 'error' }] }, peer] });
  assert.deepEqual(s.getState().selection, { node: 'peer', adapter: 'agy-acp', workspace: '', thread: '' });
  s.selectCommander(dest);
  s.applyMesh({ nodes: [peer] });
  assert.deepEqual(s.getState().selection, { node: 'peer', adapter: 'agy-acp', workspace: '', thread: '' });
  s.applyMesh({ nodes: [peer], demo: true });
  assert.equal(s.getState().selectionPicked, false);
  const artifacts = [{ kind: 'img', url: '/preview' }];
  s.getState().threads.set('done', { artifacts, running: false, approvals: [] });
  await s.recoverThreads(new AbortController().signal);
  assert.deepEqual(s.getState().threads.get('done').artifacts, artifacts);
});

test('QA-063 restore only a real target, never save transient intent or cross modes', async () => {
  store.saveSelection(false, { ...dest, intent: 'diff' });
  assert.deepEqual((await reload()).readSavedSelection(false), dest);
  assert.equal(store.readSavedSelection(true), undefined);
  store.saveSelection(false, undefined);
  assert.equal(store.readSavedSelection(false), undefined);
  assert.match(cmd, /!selectionPicked[^]*?readSavedSelection[^]*?selectCommander\(saved\)[^]*?cmdRestoreMissing/);
});

test('QA-019 drafts preserve exact text, isolate dimensions, survive reload and storage denial', async () => {
  const text = '  你好\n  @a\t';
  store.saveDraft(false, scope(), text);
  const fresh = await reload();
  assert.equal(fresh.readDraft(false, scope()), text);
  assert.equal(fresh.readDraft(true, scope()), '');
  for (const other of [scope('w'), scope('', 't'), scope('', '', 'right'), scope('', '', 'primary', 'x'), scope('', '', 'primary', 'desk', 'agy-acp')])
    assert.equal(fresh.readDraft(false, other), '');
  const old = globalThis.sessionStorage;
  try {
    delete globalThis.sessionStorage;
    store.saveDraft(true, scope(), text);
    assert.equal(store.readDraft(true, scope()), text);
    for (let i = 0; i < 200; i++) store.saveDraft(true, scope('w' + i), String(i));
    assert.equal(store.readDraft(true, scope()), '');
    assert.equal(store.readDraft(true, scope('w199')), '199');
  } finally { Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: old }); }
});

test('QA-019/037 migrate only pending Drop IDs once, deduplicate and respect capacity', () => {
  const src = scope(), dst = scope('repo');
  store.saveMedia(1, src, [media('manual'), media('a'), media('b'), media('c')]);
  store.markHandoffs(1, src, [media('a'), media('b'), media('b'), media('c')]);
  store.saveMedia(1, dst, [media('a'), media('existing')]);
  assert.deepEqual(store.readMedia(2, src), []);
  assert.deepEqual(store.readMedia(1, scope('', '', 'pane')), []);
  store.moveHandoffs(1, src, dst, 3);
  assert.deepEqual(store.readMedia(1, dst).map(m => m.media_id), ['a', 'existing', 'b']);
  assert.deepEqual(store.readMedia(1, src), [media('manual')]);
  store.moveHandoffs(1, src, scope('other'), 4);
  assert.deepEqual(store.readMedia(1, scope('other')), []);
  assert.ok(!JSON.stringify([...storage]).includes('same.png'));
  assert.match(cmd, /prevScope[^]*?moveHandoffs/);
  assert.match(cmd, /if \(!delivered\)[^]*?saveDraft/);
});

test('QA-058/019 focused extra consumes sidebar actions, preserving the primary and sending panes', async () => {
  const { run } = await import(await moduleUrl('views/CommanderView.tsx', {}, src =>
    'export function run(focusedExtra, sidebarLocked, sidebarTarget, selection, onUpdatePane, selectCommander, choose) {' +
    'const target=selection, isPaneSending=()=>false, getState=()=>({}), getCommanderBusy=()=>false;' +
    between(src, 'const pickThread =', '// The Hub excludes') + 'return pickThread; }'));
  const calls = [], primary = () => assert.fail('rewrote primary');
  const pane = { paneId: 'r', nodeId: 'peer', adapterId: 'other', workspaceId: '' };
  const side = { node: 'peer', adapter: 'other' };
  const pick = locked => run(pane, locked, side, dest, (...args) => calls.push(args), primary, primary);
  pick(true)('bad');
  pick(false)('history');
  pick(false)('', 'repo');
  pick(false)('', '', { node: 'next', adapter: 'new' });
  assert.deepEqual(calls.map(([id, p]) => [id, p.nodeId, p.adapterId, p.threadId, p.workspaceId]), [
    ['r', 'peer', 'other', 'history', ''], ['r', 'peer', 'other', '', 'repo'], ['r', 'next', 'new', '', ''],
  ]);
  assert.doesNotMatch(between(cmd, '<aside class="cmd-index"', '</aside>'), /selectCommander\(/);
  assert.match(cmd, /<SplitAgentPane key=/);
  assert.match(cmd, /!expected && !sendingPanesRef.current.has/);
});

test('QA-076/026 unbound and unready block actual send, not draft editing', async () => {
  const { gate } = await import(await moduleUrl('views/CommanderView.tsx', {}, src =>
    'export function gate(thread, demo, live, running, capabilities, workspaces, activeWorkspaceId, activeWorkspace, boundWorkspace) {' +
    'const workspaceList=workspaces;' + between(src, 'const unbound =', 'const [repo,') + 'return unbound; }'));
  const normal = ['t', false, { detail: {} }, false, { workspaces: true }, [], '', undefined, ''];
  assert.equal(gate(...normal), true);
  assert.equal(gate(...normal.with(6, 'orphan')), true);
  assert.equal(gate(...normal.with(6, 'orphan').with(4, {})), false);
  assert.equal(gate(...normal.with(6, 'repo').with(7, { id: 'repo' })), false);
  assert.equal(gate(...normal.with(6, 'stale').with(5, [{}])), true);
  for (const [i, v] of [[0, ''], [1, true], [2, {}], [3, true], [4, {}], [8, 'picked']])
    assert.equal(!!gate(...normal.with(i, v)), false);
  assert.match(cmd, /const ready = [^;]*!unbound[^;]*!readiness/);
  assert.match(cmd, /const workspace = thread \? (?:\()?boundWorkspace/);
  assert.match(cmd, /health\?\.probe_status \?\? agent\?\.probe_status/);
  assert.match(cmd, /refreshMeshAfterWrite\(\)/);
  assert.match(cmd, /data-online=\{!unavailable && !readiness\}/);
});

test('QA-026 split panes keep failed adapters visible but offline without mutating primary or demo', async () => {
  const { project } = await import(await moduleUrl('views/CommanderView.tsx', {}, src => `
    export function project(roster, demo) {
      const useMemo = fn => fn(), isSplit = true;
      ${between(src, 'const splitRoster =', 'const focusedExtra =')}
      return splitRoster;
    }`));
  const adapters = ['needs_login', 'error', 'not_installed', 'ready', 'unverified', undefined]
    .map((probe_status, id) => ({ id, probe_status, online: true }));
  const roster = [{ id: 'desk', adapters }];
  const [node] = project(roster, false);
  assert.deepEqual(node.adapters.map(a => a.online), [false, false, false, true, true, true]);
  assert.ok(adapters.every(a => a.online));
  assert.equal(project(roster, true), roster);
  assert.match(between(cmd, '<SplitAgentPane key=', 'initialLocal={getPaneLocal'), /nodes=\{splitRoster\}/);
});

test('QA-073 path and parent preview distinguish equal project names', () => {
  const dialog = between(cmd, '<dialog ref={projectDialog}', '</dialog>');
  assert.match(dialog, /node.name.*label/);
  assert.match(dialog, /title=\{row.path\}/);
  assert.match(dialog, /<small>.*parentPath/);
  assert.match(cmd, /title=\{w.path\}/);
});

test('QA-070/074 cache is per epoch and target; no fake zero or offline on read failure', () => {
  const page = { threads: [{ id: 't' }] };
  store.cachePage(3, dest, page);
  assert.equal(store.readPage(3, dest), page);
  assert.equal(store.readPage(4, dest), undefined);
  assert.equal(store.readPage(3, { ...dest, adapter: 'other' }), undefined);
  assert.match(cmd, /const unavailable = offline \|\| \(agent\?\.online \?\? health\?\.online\) === false;/);
  assert.match(cmd, /!sidebarPage && [^?]+\? '—'/);
  assert.match(cmd, /timed_out/);
  assert.match(cmd, /node_transport_failed/);
});

test('QA-013/033 room state and both drafts survive remount without leaking between rooms', async () => {
  const task = { adding: true, title: ' t ', description: ' a\n', kind: 'review', needs: ['x'] };
  for (const [key, value] of [['filter', 'paused'], ['selected', 'r'], ['pane:r', 'map'], ['task:r', task], ['message:r', ' @dev ']]) {
    store.saveSession(key, value);
    assert.deepEqual((await import(storeUrl + '#' + key)).readSession(key), value);
  }
  assert.equal(store.readSession('task:other'), undefined);
  store.saveSession('task:r', undefined);
  assert.equal(store.readSession('task:r'), undefined);
  assert.match(room, /roomSelectionChanged/);
  assert.match(room, /name="needs"[^>]*checked=/);
});

test('QA-032 filter changes retain open room; QA-050 mention errors stay local', async () => {
  const { seatError } = await import(await moduleUrl('views/RoomView.tsx', { '../api': apiUrl }, src =>
    "import { t } from '../i18n'; import { ApiError, errorText } from '../api'; export " +
    between(src, 'function seatError(', 'function MessageFeed(')));
  await i18n.withScope('room', Promise.resolve());
  const { ApiError } = await import(apiUrl);
  const err = new ApiError(404, 'missing', 'seat_not_found');
  const seats = [{ nickname: 'dev', status: 'idle' }, { nickname: 'old', status: 'removed' }];
  assert.match(seatError(err, 'a@b.com @dev @old', seats), /@old/);
  assert.match(seatError(err, '@-note @DEV @@ignored @MISSING', seats), /@missing/);
  assert.match(seatError(err, '@' + 'a'.repeat(33) + ' @ok', seats), /@ok/);
  assert.ok(seatError(new Error('seat_not_found'), '@x', []));
  assert.ok(!seatError(new Error('timed_out'), '@x', seats));
  assert.match(room, /roomMovedOutOfFilter/);
  assert.match(room, /status !== 'all' && room.status !== status/);
  assert.match(room, /onRoom\(\(await /);
});

test('QA-038 clip seen IDs survive navigation, expire by count and stay mode-local', async () => {
  store.markSeen(false, Array.from({ length: 500 }, (_, i) => String(i)));
  const seen = (await import(storeUrl + '#clips')).seenClips(false);
  assert.ok(seen.has('499') && !seen.has('0'));
  assert.ok(!store.seenClips(true).has('499'));
  assert.match(drop, /if \(open\) markSeen/);
  assert.match(drop, /markSeen\(demo, \[clip.id\]\)/);
});

test('QA-053 porcelain status matrix; QA-054 demo keeps artifacts in detail only', async () => {
  const { fileMatchesScope } = await import(await moduleUrl('views/GitDiffModal.tsx', {}, src =>
    between(src, 'export function fileMatchesScope(', 'function FileActions(')));
  for (const [xy, expected] of [['??', [true, false, true]], [' M', [true, false, true]], ['R ', [true, true, false]], ['MM', [true, true, true]]]) {
    const file = { index_status: xy[0], worktree_status: xy[1] };
    assert.deepEqual(['all', 'staged', 'unstaged'].map(scope => fileMatchesScope(file, scope, true)), expected);
    assert.equal(fileMatchesScope(file, 'all', false), xy !== '??');
  }
  const demo = await read('../../hub-gateway/hyperade_hub_gateway/demo.py');
  assert.match(demo, /scope == "staged" or/);
  assert.match(demo, /setdefault\("artifacts", \[\]\)/);
  assert.match(demo, /not in \("messages", "artifacts"\)/);
  assert.match(demo, /deepcopy\(self.threads\[thread\]\)/);
});

test('QA-019 split draft follows manual switches only; redirects and in-flight updates do not remount', async () => {
  const { setup } = await import(await moduleUrl('views/CommanderView.tsx', deps, src => `
    import { readDraft, saveDraft } from '../draftStore';
    export function setup(first) {
      const useCallback = fn => fn, demo = false, primaryPaneIdRef = { current: 'primary' };
      const paneLocalRef = { current: new Map() }, visibleExtrasRef = { current: [first] };
      const setExtraPanes = fn => visibleExtrasRef.current = fn(visibleExtrasRef.current);
      const sendingPanesRef = { current: new Set() };
      ${between(src, 'const paneScope =', 'const handleClosePane =')}
      ${between(src, 'const handlePaneLocal =', 'const handlePaneStatus =')}
      ${between(src, 'const getPaneLocal =', 'const getPrimaryPaneId =')}
      return { switchTo: handleUpdatePane, edit: handlePaneLocal, get: getPaneLocal,
        current: () => visibleExtrasRef.current[0], sending: sendingPanesRef.current };
    }`));
  const id = 'right';
  const pane = setup({ paneId: id, nodeId: 'desk', adapterId: 'codex', threadId: 't', workspaceId: '' });
  pane.edit(id, { draft: '  original\n', retry: { id: 1 } });
  pane.switchTo(id, { workspaceId: 'listed' });
  assert.equal(pane.current().revision, undefined);
  assert.equal(pane.get(id).draft, '  original\n');
  pane.switchTo(id, { threadId: '' });
  assert.deepEqual(pane.get(id), { draft: '' });
  pane.edit(id, { draft: 'new' });
  pane.switchTo(id, { threadId: 't', workspaceId: '' });
  assert.deepEqual(pane.get(id), { draft: '  original\n' });
  assert.equal(pane.current().revision, 2);
  pane.switchTo(id, { threadId: 'canonical' }, pane.current());
  pane.sending.add(id);
  pane.switchTo(id, { threadId: 'receipt' });
  assert.equal(pane.current().revision, 2);
});

test('QA-053 switching scope drops incompatible paths before reading, not checkpoint selections', async () => {
  const { resolve } = await import(await moduleUrl('views/GitDiffModal.tsx', {}, src => `
    ${between(src, 'export function fileMatchesScope(', 'function FileActions(')}
    export function resolve(summary, filePath, scope, untracked, history = false, change) {
      const setPath = value => filePath = value, setScope = () => {}, setUntracked = () => {};
      ${between(src, 'const entries = filePath', 'const [primary, setPrimary]')}
      if (change !== undefined) {
        if (typeof change === 'string') changeScope(change);
        else toggleUntracked(change);
        return filePath;
      }
      return path;
    }`));
  const name = 'new.txt';
  const summary = { files: [{ path: name, index_status: '?', worktree_status: '?' }] };
  assert.equal(resolve(summary, name, 'all', true), name);
  assert.equal(resolve(summary, name, 'all', false), name);
  assert.equal(resolve(summary, name, 'staged', true), undefined);
  assert.equal(resolve(summary, name, 'unstaged', false), name);
  assert.equal(resolve(summary, name, 'staged', true, true), name);
  assert.equal(resolve(summary, name, 'all', true, false, 'staged'), undefined);
  assert.equal(resolve(summary, name, 'all', true, false, false), undefined);
  assert.equal(resolve(summary, name, 'all', true, false, 'unstaged'), name);
  assert.equal(resolve(summary, name, 'all', false, false, 'unstaged'), undefined);
  const deleted = { path: name, index_status: 'D', worktree_status: ' ' };
  for (const files of [[...summary.files, deleted], [deleted, ...summary.files]]) {
    assert.equal(resolve({ files }, name, 'staged', false), name);
    assert.equal(resolve({ files }, name, 'all', true, false, 'staged'), name);
    assert.equal(resolve({ files }, name, 'all', true, false, false), name);
    assert.equal(resolve({ files }, name, 'staged', true, false, 'unstaged'), name);
    assert.equal(resolve({ files }, name, 'unstaged', true, false, false), undefined);
  }
  const diff = await read('views/GitDiffModal.tsx');
  assert.match(diff, /readGitDiff\(target, \{ workspace_id: workspaceId, scope, path, include_untracked: scope !== 'staged' && untracked \}/);
  summary.files[0].index_status = ' ';
  assert.equal(resolve(summary, name, 'staged', true), undefined);
  summary.files[0].index_status = 'A';
  assert.equal(resolve(summary, name, 'staged', false), name);
  assert.equal(resolve({ files: [], truncated: false }, name, 'all', true), undefined);
  assert.equal(resolve({ files: [], truncated: true }, name, 'all', true), name);
});

const data = code => 'data:text/javascript;base64,' + Buffer.from(code).toString('base64');
const hooks = data(`
  let slots, index;
  export function mount(view) {
    const state = [];
    return (...args) => { slots = state; index = 0; return view(...args); };
  }
  export function useState(initial) {
    const slot = slots[index++] ??= { value: typeof initial === 'function' ? initial() : initial };
    return [slot.value, next => { slot.value = typeof next === 'function' ? next(slot.value) : next; }];
  }
  export const useRef = current => useState({ current })[0];
  export function useMemo(fn, deps) {
    const slot = useRef({});
    if (!slot.current.deps || deps.some((v, i) => v !== slot.current.deps[i])) slot.current = { deps, value: fn() };
    return slot.current.value;
  }
  export function useEffect(fn, deps) {
    const i = index++, old = slots[i];
    if (old && deps.every((value, j) => value === old.deps[j])) return;
    old?.cleanup?.();
    slots[i] = { deps, cleanup: fn() };
  }
  export const useLayoutEffect = useEffect;
`);
const { mount } = await import(hooks);
const flush = () => new Promise(resolve => setImmediate(resolve));
const deps = { 'preact/hooks': hooks, '../api': apiUrl, '../draftStore': storeUrl };

test('QA-076 only the unbound banner binds; normal creation starts blank and stale scopes do nothing', async () => {
  const { create } = await import(await moduleUrl('views/CommanderView.tsx', {}, src => `
    export async function create(bind, stale) {
      const projectIntent = {}, projectDialog = {}, projectForm = {}, thread = 'existing', unbound = bind;
      const target = { node: 'desk', adapter: 'codex' }, blocked = false, busyForTarget = () => false;
      const noop = () => {}, setParent = noop, setProjectError = noop, setWorkspaces = noop, refreshWorkspaces = noop;
      let result, pending, scope = 'first';
      const act = (_, op) => pending = op(), isCurrent = () => scope === 'first';
      const FormData = Map, createWorkspace = async () => ({id: 'created'});
      const setBinding = value => result = value, selectCommander = setBinding;
      ${between(src, 'function openProject(', 'async function addFiles(')}
      openProject(bind);
      newProject([['name', 'test']]);
      if (stale) scope = 'other';
      await pending;
      return result;
    }`));
  assert.deepEqual(await create(false), { ...dest, workspace: 'created', thread: '' });
  assert.deepEqual(await create(true), { scope: 'first', id: 'created' });
  assert.equal(await create(true, true), undefined);
  assert.equal(cmd.match(/openProject\(true\)/g).length, 1);
  assert.match(cmd, /\{unbound && <div[^]*?openProject\(true\)/);
});

test('QA-026 local retry probes once, read-only refreshes only, new mesh supersedes stale health and probe', async () => {
  const setup = data(`export const calls = []; export async function probeAgent(target) {
    calls.push(target); if (target.fail) throw Error('failed'); return {probe_status:'ready'};
  }`);
  const { calls } = await import(setup);
  const { retry, status } = await import(await moduleUrl('views/CommanderView.tsx', {}, src => `
    export function status(agent, health, mesh, freshProbe, primaryTargetKey = 'desk', demo = false) {
      ${between(src, 'const meshStatus =', 'const readiness =')}
      return probeStatus;
    }
    export async function retry(mesh, target, probing = false) {
      const demo = false, primaryTargetKey = 'desk', getState = () => ({mesh}), isCurrent = () => true;
      const log = [], setProbing = value => probing = value, setFreshProbe = value => log.push(value);
      const setActionError = e => { if (e) log.push(e); }, errorText = e => e.message;
      const refreshMeshAfterWrite = async () => log.push('mesh'), setProbeTick = fn => log.push(fn(0));
      ${between(src, 'async function retryProbe()', 'function openProject(').replace("'./setupApi'", JSON.stringify(setup))}
      await retryProbe();
      return [probing, ...log];
    }`));
  const mesh = { local_setup: true }, agent = { probe_status: 'error' }, health = { probe_status: 'needs_login' };
  assert.deepEqual(await retry({}, dest), [false, 'mesh', 1]);
  assert.deepEqual(await retry(mesh, dest, true), [true]);
  const [busy, fresh, ...log] = await retry(mesh, dest);
  assert.equal(busy, false);
  assert.deepEqual(log, ['mesh', 1]);
  assert.deepEqual(calls, [dest]);
  assert.equal(status(agent, health, mesh, fresh), 'ready');
  assert.equal(status(agent, health, mesh, fresh, 'peer'), 'error');
  assert.equal(status(agent, health, { ...mesh }, fresh), 'error');
  assert.equal(status({ probe_status: 'unverified' }, health, mesh), 'needs_login');
  assert.deepEqual(await retry(mesh, { fail: true }), [false, 'failed']);
});

test('QA-019 promoted draft survives reload; an earlier send clears the remounted composer only', async () => {
  const key = scope('project', '', 'primary', 'next');
  const pane = scope('project', '', 'split', 'next');
  const { promote, review, composer } = await import(await moduleUrl('views/CommanderView.tsx', deps, src => `
    import { useState, useMemo, useLayoutEffect, useRef } from 'preact/hooks';
    import { saveDraft, readDraft, saveMedia, readMedia, subscribeDrafts } from '../draftStore';
    export function composer(primaryPaneId, selection = { workspace: 'project', thread: '' }, promotedState) {
      const target = { node: 'next', adapter: 'codex' };
      const epoch = 12, demo = false;
      ${between(src, 'const thread = selection.thread;', 'const [binding,')}
      ${between(src, 'type MediaState =', 'const [mediaError,')}
      const mountedPane = useRef(primaryPaneId), prevScopeRef = useRef();
      const lastPromoteSeq = {}, pendingExtPrompt = {}, stagedDraftRef = {};
      useLayoutEffect(() => {
        ${between(src, 'const blank = JSON.stringify(', 'setMediaError(overflow')}
        if (promotedState) {
          ${between(src, 'lastPromoteSeq.current = promotedState.seq;', 'retryId.current = promotedState.retry;')}
        }
      }, [scope]);
      ${between(src, 'const attachments = media?', 'const attachedContexts =')}
      function receipt(delivered, running = false) {
        const isCurrent = () => false;
        ${between(src.slice(src.indexOf('} else choose(id);')), 'if (!delivered)', 'delivered?.();')}
      }
      return { draft, attachments, receipt };
    }
    export function promote(first, paneScope) {
      const latestState = { demo: false }, nextWorkspace = first.workspaceId, nextThread = first.threadId || '', promoted = undefined;
      ${between(src, 'const promotedDraft =', 'paneLocalRef.current.delete(primaryPaneIdRef.current)')}
    }
    export function review(draft, prompt) {
      const review = { prompt }, extPrompt = '', setActionError = () => {};
      const setDraft = fn => draft = typeof fn === 'function' ? fn(draft) : fn;
      ${between(src, 'if (review?.prompt)', 'clearContexts();')}
      return draft;
    }`));
  store.saveDraft(false, pane, ' keep ');
  promote({ nodeId: 'next', adapterId: 'codex', workspaceId: 'project' }, () => pane);
  assert.equal((await import(storeUrl + '#promotion')).readDraft(false, key), ' keep ');
  assert.equal(review(' keep ', ''), ' keep ');
  assert.equal(review(' keep ', 'review'), ' keep \n\nreview');
  store.saveMedia(12, key, [media('a')]);
  const { receipt } = mount(composer)('split');
  const remount = mount(composer);
  remount('primary');
  receipt(true);
  assert.equal(remount('primary').draft, ' keep ');
  assert.deepEqual(remount('primary').attachments, [media('a')]);
  receipt(false, true);
  assert.equal(remount('primary').draft, '');
  assert.deepEqual(remount('primary').attachments, [media('a')]);
  store.saveDraft(false, key, 'normal send');
  receipt(false);
  assert.equal(remount('primary').draft, '');
  assert.deepEqual(remount('primary').attachments, []);
  assert.equal(store.readDraft(false, pane), ' keep ');
  const history = scope('', 'sent', 'primary', 'next');
  store.saveDraft(false, history, 'saved');
  store.saveMedia(12, history, [media('kept')]);
  promote({ nodeId: 'next', adapterId: 'codex', threadId: 'sent', workspaceId: '' }, () => 'empty');
  const open = workspace => remount('other', { thread: 'sent', workspace }, { draft: '', seq: 1 });
  open('project');
  assert.equal(open('project').draft, 'saved');
  open('');
  assert.deepEqual(open('').attachments, [media('kept')]);
  assert.equal(open('').draft, 'saved');
});

test('QA-041 confirmation rechecks live epoch, receiver and connectivity before dispatch', async () => {
  const { confirm } = await import(await moduleUrl('views/DropView.tsx', {}, src => `
    export function confirm(state, pendingFolder, add) {
      const epoch = 4, selected = 'desk', getState = () => state;
      const t = key => key, setError = () => {}, setPendingFolder = next => pendingFolder = next;
      ${between(src, 'function confirmFolder()', 'const targetCloud =')}
      confirmFolder();
      return pendingFolder;
    }`));
  const calls = [], add = files => calls.push(files);
  const receiver = { id: 'desk', drop_enabled: true };
  const state = { epoch: 4, dropNode: 'desk', nodes: [receiver] };
  const folder = { nodeId: 'desk', files: ['a', 'b'] };
  for (const bad of [{ epoch: 5 }, { dropNode: 'peer' }, { nodes: [{ ...receiver, online: false }] },
    { nodes: [{ ...receiver, online: true, drop_enabled: false }] }])
    confirm({ ...state, ...bad }, folder, add);
  confirm(state, { ...folder, nodeId: 'peer' }, add);
  assert.deepEqual(calls, []);
  assert.equal(confirm(state, folder, add), undefined);
  receiver.online = true;
  assert.equal(confirm(state, folder, add), undefined);
  assert.deepEqual(calls, [folder.files, folder.files]);
  assert.match(drop, /disabled=\{!canSend \|\| pendingFolder.nodeId !== selected\}/);
});

test('QA-063 fresh view restores an offline target before fallback can write, missing target is consumed once', async () => {
  const { restore } = await import(await moduleUrl('views/CommanderView.tsx', deps, src => `
    import { useState, useLayoutEffect } from 'preact/hooks';
    import { readSavedSelection, saveSelection } from '../draftStore';
    export function restore(nodes, selection, picked, selectCommander) {
      const demo = false, useStore = fn => fn({selectionPicked: picked});
      ${between(src, 'const [restoreMissing', 'const mru = useStore')}
      return restoreMissing;
    }`));
  const fallback = { ...dest, node: 'other', thread: '' };
  const nodes = [{ id: dest.node, online: false, adapters: [{ id: 'codex', probe_status: 'error' }] }];
  const picked = [], view = mount(restore);
  store.saveSelection(false, dest);
  view([], fallback, false, v => picked.push(v));
  view(nodes, fallback, false, v => picked.push(v));
  assert.deepEqual(picked, [dest]);
  assert.deepEqual(store.readSavedSelection(false), dest);
  const stale = mount(restore);
  stale([{ ...nodes[0], adapters: [] }], fallback, false, assert.fail);
  assert.equal(stale(nodes, fallback, false, assert.fail), true);
  assert.equal(store.readSavedSelection(false), undefined);
  stale(nodes, fallback, true, assert.fail);
  assert.deepEqual(store.readSavedSelection(false), fallback);
});

test('QA-070/074 failure, retry and pagination use the same cached index without inventing a zero', async () => {
  const ui = await import(await moduleUrl('views/CommanderView.tsx', deps, src => `
    import { useState, useEffect, useRef } from 'preact/hooks';
    import { readPage, cachePage } from '../draftStore';
    import { ApiError, errorText } from '../api';
    import { t } from '../i18n';
    const useStore = fn => fn({}), getListRevision = () => 1, observeThreadList = () => {}, eventVersion = () => 1;
    export const results = [];
    async function readThreads() {
      const next = results.shift();
      if (typeof next === 'string') throw new ApiError(503, 'raw', next);
      return next;
    }
    ${between(src, 'const readError =', 'function matchingSplitStatus')}
    export { useThreadList, readHint };`));
  const view = mount(ui.useThreadList);
  const first = { threads: [{ id: 'one' }], next_cursor: '2' };
  ui.results.push('timed_out', first, 'node_transport_failed', { threads: [{ id: 'one' }, { id: 'two' }] });
  for (const [tick, error, page] of [[0, 'timed_out'], [1, '', first], [2, 'node_transport_failed', first]]) {
    view(dest, 21, 0, tick);
    await flush();
    const list = view(dest, 21, 0, tick);
    assert.equal(list.error, error);
    if (error) assert.notEqual(ui.readHint(error), error);
    assert.equal(list.page, page);
  }
  await view(dest, 21, 0, 2).loadMore();
  assert.deepEqual(view(dest, 21, 0, 2).page.threads, [{ id: 'one' }, { id: 'two' }]);
  ui.results.push('timed_out');
  const revisit = mount(ui.useThreadList);
  revisit(dest, 21, 0, 0);
  await flush();
  assert.equal(revisit(dest, 21, 0, 0).page.threads.length, 2);
});

const find = (tree, type) => Array.isArray(tree) ? tree.flatMap(n => find(n, type)) : !tree?.props ? []
  : [...(tree.type === type ? [tree.props] : []), ...find(tree.props.children, type)];
const button = (tree, key) => find(tree, 'button').find(p => p.children === i18n.t(key));

test('QA-013/032/033/050 room switches, pause, filter jump, task cancellation and local mention recovery', async () => {
  const stubs = data(`
    export const isMobileClient = () => false, pushTarget = null, Notice = 'notice';
    export const getState = () => ({ mesh: { local_setup: true, can_check_update: true } });
    export const useStore = fn => fn(getState()), beginWrite = () => () => {}, markRoomsUnavailable = null, selectCommander = null;
  `);
  const api = data(`
    export const roomFilters = ['active','paused','archived','all'];
    export const rows = [{id:'one',status:'active'}, {id:'two',status:'active'}];
    export let reads = 0;
    export const listRooms = async status => { reads++; return {rooms:rows.filter(r => r.status === status || status === 'all')}; };
    export const pauseRoom = async id => {
      const room = rows.find(r => r.id === id); room.status = 'paused'; return { room };
    };
    export const sendMessage = async () => { throw Error('seat_not_found'); };
    export const createTask = async () => ({});
    export const addSeat=null, archiveRoom=null, createRoom=null, deleteRoom=null, isPromptOnly=null, listChronicle=null,
      listMessages=null, pageSize=10, readRoom=null, removeSeat=null, resumeRoom=null, tiers=[], updateSeat=null;
  `);
  const ui = await import(await moduleUrl('views/RoomView.tsx', {
    ...deps, '../roomApi': api, '../state': stubs, '../App': stubs, '../uiCore': stubs,
    'preact/compat': data('export const lazy = () => "lazy", Suspense = "div";'), 'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
  }, src => src.replace("import './room.css';", '').replace('= observeRoom(id,', '= capture(id,') +
    '\nexport let fail; function capture(id, receive, reject) { fail = reject; return { refresh() {}, stop() {} }; }' +
    '\nexport { RoomPanel, RoomHeader, MessageFeed, Tasks };'));
  const { rows } = await import(api);
  store.saveSession('filter', undefined);
  store.saveSession('selected', 'gone');
  const home = mount(ui.default);
  home(); await flush();
  const choices = () => find(home(), 'button').filter(p => p.class === 'room-choice');
  const panel = () => find(home(), ui.RoomPanel)[0];
  assert.ok(button(home(), 'dismiss'));
  button(home(), 'dismiss').onClick();
  choices()[1].onClick();
  assert.equal(panel().id, 'two');
  assert.equal((await import(api)).reads, 1);
  const detail = { room: rows[1], tasks: [], seats: [{ nickname: 'a', status: 'idle' }] };
  const renderFeed = mount(ui.MessageFeed);
  const feed = hidden => renderFeed({ ...panel(), detail, feed: { messages: [] }, hidden });
  const edit = value => find(feed(false), 'textarea')[0].onInput({ currentTarget: { value, selectionStart: value.length } });
  const submit = tree => find(tree, 'form')[0].onSubmit({ preventDefault() {} });
  edit(' @bad ');
  await submit(feed(false));
  assert.match(find(feed(false), 'span').find(p => p.role === 'alert').children, /@bad/);
  assert.equal(find(home(), 'notice').length, 0);
  edit(' @bad2 ');
  assert.ok(!find(feed(false), 'span').some(p => p.role === 'alert'));
  await submit(feed(false));
  feed(true); feed(false);
  assert.ok(!find(feed(false), 'span').some(p => p.role === 'alert'));
  const tasks = mount(ui.Tasks);
  const form = () => tasks({ ...panel(), detail });
  button(form(), 'roomAddTask').onClick();
  find(form(), 'input')[0].onInput({ currentTarget: { value: '  review  ' } });
  const restored = mount(ui.Tasks)({ ...panel(), detail });
  assert.equal(find(restored, 'input')[0].value, '  review  ');
  button(restored, 'cancel').onClick();
  assert.ok(button(mount(ui.Tasks)({ ...panel(), detail }), 'roomAddTask'));
  const header = mount(ui.RoomHeader)({ ...panel(), room: rows[1] });
  button(header, 'roomPause').onClick();
  await flush();
  assert.equal(panel().id, 'two');
  assert.equal(choices().length, 1);
  await flush();
  const beforeResume = (await import(api)).reads;
  rows[1].status = 'active';
  panel().onRoom(rows[1]);
  assert.equal(choices().length, 2);
  assert.equal(panel().id, 'two');
  assert.equal(find(home(), 'notice').length, 0);
  await flush();
  assert.equal((await import(api)).reads, beforeResume + 1);
  panel().onRoom(rows[1]);
  assert.equal(choices().length, 2);
  assert.equal((await import(api)).reads, beforeResume + 1);
  button(mount(ui.RoomHeader)({ ...panel(), room: rows[1] }), 'roomPause').onClick();
  await flush();
  assert.equal(choices().length, 1);
  button(find(home(), 'notice')[0].children, 'roomFilter_paused').onClick();
  home(); await flush();
  assert.equal(panel().id, 'two');
  const remount = mount(ui.default);
  remount(); await flush();
  assert.equal(find(remount(), ui.RoomPanel)[0].id, 'two');
  assert.equal(String(button(remount(), 'roomFilter_paused')['aria-pressed']), 'true');
  assert.equal(store.readSession('message:two'), ' @bad2 ');
  const { ApiError } = await import(apiUrl);
  for (const code of [404, 410]) {
    store.saveSession('filter', 'active');
    store.saveSession('selected', 'two');
    store.saveSession('moved', 'paused');
    const active = mount(ui.default);
    active(); await flush();
    const current = () => find(active(), ui.RoomPanel)[0];
    mount(ui.RoomPanel)(current());
    ui.fail(new ApiError(503, 'temporary'));
    assert.equal(current().id, 'two');
    ui.fail(new ApiError(code, 'gone'));
    assert.equal(current(), undefined);
    assert.equal(store.readSession('moved'), undefined);
    await flush();
    assert.equal(current().id, 'one');
    assert.ok(button(active(), 'dismiss'));
  }
});
