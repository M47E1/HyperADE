import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, moduleUrl } from './load.mjs';

const code = source => 'data:text/javascript;base64,' + Buffer.from(source).toString('base64');
const read = file => readFile(new URL('../src/' + file, import.meta.url), 'utf8');
const url = await moduleUrl('composerApi.ts', { './api': apiUrl });
const { composerToken, insertSuggestion, filterTemplates, readFiles, saveStt, deleteTemplate } = await import(url);
const token = text => composerToken(text, text.length);

test('file token at the caret preserves adjacent text; email and overlong queries are ignored', () => {
  assert.equal(token('user@example.com'), undefined);
  assert.equal(token('@' + '字'.repeat(201)), undefined);
  assert.equal(token('search @').query, '');
  assert.equal(token('search @src/F').query, 'src/F');
  const draft = 'check @src now';
  const match = composerToken(draft, 10);
  assert.deepEqual(insertSuggestion(draft, match, 'src/a b.ts'), { text: 'check @src/a b.ts now', caret: 17 });
  assert.deepEqual(insertSuggestion('@t', token('@t'), 'test.py'), { text: '@test.py ', caret: 9 });
  assert.equal(token('@rag question'), undefined);
});

test('templates only match a line prefix and replace that token, not the surrounding prompt', () => {
  const rows = ['review', 'tests', 'review_more'].map(trigger => ({ trigger }));
  assert.equal(token('not /rev'), undefined);
  assert.equal(token('/review args'), undefined);
  assert.equal(filterTemplates(rows, token('/').query).length, 3);
  const draft = 'first\n/ReV';
  const match = token(draft);
  assert.deepEqual(filterTemplates(rows, match.query), [rows[0], rows[2]]);
  assert.deepEqual(insertSuggestion(draft, match, 'review\nthis'), { text: 'first\nreview\nthis', caret: 17 });
});

test('relative file queries, key clearing and bodyless POST deletion use the existing API transport', async ctx => {
  const calls = [];
  globalThis.location = { origin: 'http://localhost' };
  ctx.after(() => { delete globalThis.location; });
  ctx.mock.method(globalThis, 'fetch', async (path, init) => {
    calls.push([path, init]);
    return Response.json({ files: ['src/test.ts'], truncated: false });
  });
  const signal = new AbortController().signal;
  const result = await readFiles({ node: 'local', adapter: 'codex' }, 'a&b', 'S+字', signal);
  assert.deepEqual(result.files, ['src/test.ts']);
  assert.equal(calls[0][0], '/api/nodes/local/agents/codex/files?workspace_id=a%26b&q=S%2B%E5%AD%97&limit=40');
  assert.equal(calls[0][1].signal, signal);
  await saveStt({ enabled: true, has_api_key: true }, null);
  assert.deepEqual(JSON.parse(calls[1][1].body), { enabled: true, api_key: null });
  await deleteTemplate('abc');
  assert.equal(calls[2][0], '/api/templates/abc/delete');
  assert.equal(calls[2][1].method, 'POST');
  assert.equal(calls[2][1].body, undefined);
});

test('keyboard suggestions ignore IME and submit shortcuts; arrows wrap, Enter inserts, Escape dismisses', async ctx => {
  const hooks = code(`
    let cursor, slots = [];
    export function render(fn) { cursor = 0; return fn(); }
    export const useId = () => 'id', useRef = current => ({ current });
    export function useState(value) {
      const i = cursor++;
      if (!(i in slots)) slots[i] = value;
      return [slots[i], next => { slots[i] = next; }];
    }
    export function useEffect(fn, deps) {
      const i = cursor++, old = slots[i];
      if (deps && old && deps.every((d,j) => old.deps[j] === d)) return;
      old?.clean?.();
      slots[i] = { deps, clean: fn() };
    }
    export const useLayoutEffect = useEffect;
  `);
  const { render } = await import(hooks);
  const ui = await import(await moduleUrl('views/ComposerSuggest.tsx', {
    'preact/hooks': hooks, 'preact/compat': import.meta.resolve('preact/compat'),
    'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
    '../composerApi': await moduleUrl('composerApi.ts', { './api': code(`
      export const post=()=>{}, segment=x=>x, agentPath=()=>'', apiFetch=async()=>({templates:[
        {trigger:'review',body:'first'},{trigger:'tests',body:'second'}
      ]});
    `) }),
    '../ui': code('export const Modal="dialog", Notice="notice";'),
  }));
  let listener, picked, hidden = false;
  const el = { value: '/', selectionStart: 1, selectionEnd: 1, setAttribute() {}, removeAttribute() {},
    addEventListener(kind, fn) { assert.equal(kind, 'keydown'); listener = fn; }, removeEventListener() {} };
  const vnode = ui.default({ input: { current: el }, draft: '/', caret: 1, target: {}, workspace: 'w',
    choose: text => { picked = text; }, close: () => { hidden = true; } });
  const paint = () => render(() => vnode.type(vnode.props));
  paint();
  await setImmediate();
  paint();
  globalThis.requestAnimationFrame = () => {};
  ctx.after(() => { delete globalThis.requestAnimationFrame; });
  const press = (key, extra) => {
    let blocked = false;
    listener({ key, ...extra, preventDefault() { blocked = true; }, stopPropagation() {} });
    paint();
    return blocked;
  };
  assert.equal(press('Enter', { isComposing: true }), false);
  assert.equal(press('Enter', { ctrlKey: true }), false);
  assert.equal(press('ArrowUp'), true);
  assert.equal(press('Enter'), true);
  assert.equal(picked, 'second');
  press('ArrowDown');
  press('Enter');
  assert.equal(picked, 'first');
  assert.equal(press('Escape'), true);
  assert.ok(hidden);
});

test('non-local mode uses browser recognition without probing or posting to STT', async ctx => {
  let recognition, action, hint, inserted;
  globalThis.webkitSpeechRecognition = class {
    start() { recognition = this; }
    abort() {}
  };
  ctx.after(() => { delete globalThis.webkitSpeechRecognition; });
  const transport = ctx.mock.method(globalThis, 'fetch', () => { throw new Error('unexpected request'); });
  const { default: voice } = await import(await moduleUrl('voice.ts', {
    './composerApi': url,
    'preact/hooks': code('export const useRef=()=>({}), useState=v=>[v,()=>{}], useEffect=fn=>fn();'),
  }));
  voice({ local: false, error: assert.fail, insert: value => { inserted = value; },
    render(label, listening, pending, toggle) { hint = label; action = toggle; } });
  assert.match(hint, /浏览器或系统语音服务/);
  const task = action();
  recognition.onresult({ results: [[{ transcript: 'speech' }]] });
  await task;
  assert.equal(inserted, 'speech');
  assert.equal(transport.mock.callCount(), 0);
});

test('MediaRecorder releases the microphone on stop, overflow and cancellation', async ctx => {
  let recorder, stopped = 0, timer;
  const track = { stop: () => stopped++ };
  const device = { getUserMedia: async () => ({ getTracks: () => [track] }) };
  class Recorder {
    constructor() { recorder = this; }
    start() { this.state = 'recording'; }
    stop() { this.state = 'inactive'; queueMicrotask(() => this.onstop()); }
  }
  globalThis.MediaRecorder = Recorder;
  globalThis.window = { setTimeout(fn, ms) { timer = fn; assert.equal(ms, 60_000); } };
  Object.defineProperty(navigator, 'mediaDevices', { value: device, configurable: true });
  ctx.after(() => { delete navigator.mediaDevices; delete globalThis.MediaRecorder; delete globalThis.window; });
  const { record } = await import(await moduleUrl('voice.ts', {
    'preact': import.meta.resolve('preact'), 'preact/hooks': import.meta.resolve('preact/hooks'), './composerApi': url,
  }));
  for (const mode of ['timeout', 'oversize', 'cancel']) {
    const controller = new AbortController();
    const result = record('audio/webm', controller.signal, () => {});
    await setImmediate();
    if (mode === 'timeout') {
      recorder.ondataavailable({ data: new Blob(['abc']) });
      timer();
      assert.equal((await result).size, 3);
    } else {
      if (mode === 'oversize') recorder.ondataavailable({ data: { size: (10 << 20) + 1 } });
      else controller.abort();
      await assert.rejects(result);
    }
  }
  assert.equal(stopped, 3);
});

test('lazy input UI has no accent rail and English / Chinese keys and placeholders match', async () => {
  assert.match(await read('views/CommanderView.tsx'), /lazy\(\(\) => import\('\.\/ComposerSuggest'\)\)/);
  for (const file of ['views/ComposerSuggest.tsx', 'views/DesktopPreferences.tsx', 'views/CommanderView.tsx', 'voice.ts']) {
    assert.doesNotMatch(await read(file), /\bborder-?(?:left|inline-?start)\b|box-?shadow[^;]*inset\s+[1-9]\d*px\s+0/i);
  }
  for (const scope of ['commander', 'settings']) {
    const dictionary = async lang => (await import(await moduleUrl('i18n/' + scope + '/' + lang + '.ts'))).default;
    const en = await dictionary('en'), zh = await dictionary('zh-CN');
    assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort());
    const placeholders = text => (text.match(/\{\w+\}/g) ?? []).sort();
    for (const key of Object.keys(en)) assert.deepEqual(placeholders(en[key]), placeholders(zh[key]), key);
  }
});
