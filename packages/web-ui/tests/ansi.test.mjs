import assert from 'node:assert/strict';
import { readFile, readdir } from 'node:fs/promises';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { apiUrl, i18n, moduleUrl, routeApiUrl } from './load.mjs';

const read = name => readFile(new URL('../src/' + name, import.meta.url), 'utf8');
const ansiUrl = await moduleUrl('ansi.ts');
const { createAnsiBuffer } = await import(ansiUrl);
const opsUrl = await moduleUrl('commanderOpsApi.ts', { './api': apiUrl, './routeApi': routeApiUrl });
const parse = (...chunks) => {
  const buffer = createAnsiBuffer();
  for (const chunk of chunks) buffer.push(chunk);
  return buffer;
};

test('SGR attributes carry across chunks and lines, turn off independently and reset', () => {
  const buffer = parse('\x1b', '[1;4;', '7;31;104mone\n', 'two\x1b[22;24;27m3\x1b[39;49m4\x1b[1;7m5\x1b[0m6\x1b[4m7\x1b[m8');
  const [[one], [two, three, four, five, six, seven, eight]] = buffer.snapshot();
  const colors = { fg: one.fg, bg: one.bg };
  assert.deepEqual(one, { text: 'one', ...colors, bold: true, underline: true, inverse: true });
  assert.deepEqual(two, { ...one, text: 'two' });
  assert.deepEqual(three, { text: '3', ...colors });
  assert.deepEqual(four, { text: '4' });
  assert.deepEqual(five, { text: '5', bold: true, inverse: true });
  assert.deepEqual(six, { text: '6' });
  assert.deepEqual(seven, { text: '7', underline: true });
  assert.deepEqual(eight, { text: '8' });
  assert.equal(buffer.toPlainText(), 'one\ntwo345678');
});

test('16 foreground/background colors match their indexed entries; the cube and gray ramp use bounded values', () => {
  const colors = new Set();
  for (let n = 0; n < 256; n++) {
    const [[span]] = parse('\x1b[38;5;' + n + ';48;5;' + n + 'mx').snapshot();
    assert.match(span.fg, /^(?:#[0-9a-f]{6}|rgb\(\d+,\d+,\d+\))$/i);
    assert.equal(span.bg, span.fg);
    colors.add(span.fg);
    if (n < 16) {
      const fg = n < 8 ? n + 30 : n + 82;
      assert.deepEqual(parse('\x1b[' + fg + ';' + (fg + 10) + 'mx').snapshot(), [[span]]);
    }
  }
  assert.equal(colors.size, 256);
  assert.deepEqual(parse('\x1b[38;5;196;48;5;232mx').snapshot(), [[{ text: 'x', fg: 'rgb(255,0,0)', bg: 'rgb(8,8,8)' }]]);
  assert.deepEqual(parse('\x1b[38;5;999;48;2;1;4;7mx').snapshot(), [[{ text: 'x' }]]);
});

test('carriage return overwrites cells, keeps suffix styles and preserves a final line break', () => {
  const buffer = parse('\x1b[1mhello\x1b[0m\r', 'Hi');
  assert.deepEqual(buffer.snapshot(), [[{ text: 'Hi' }, { text: 'llo', bold: true }]]);
  buffer.push('\r\nabc\bX\x1b[2DY\r\n');
  assert.equal(buffer.toPlainText(), 'Hillo\naYX\n');
  assert.equal(parse('a\u{1f600}b\b\bX').toPlainText(), 'aXb');
  assert.equal(parse('A\x1b[2CB').toPlainText(), 'A  B');
});

test('erase-line modes preserve the cursor; clear-screen and reset discard old lines', () => {
  for (const code of ['K', '0K']) assert.equal(parse('abcde\rxy\x1b[' + code).toPlainText(), 'xy');
  assert.equal(parse('abcde\r\x1b[C\x1b[1K').toPlainText(), '  cde');
  assert.equal(parse('abcde\x1b[2K').toPlainText(), '');
  for (const code of ['J', '0J', '2J', '3J', 'H']) assert.equal(parse('a\nb\x1b[' + code + 'c').toPlainText(), 'c');
  const buffer = parse('\x1b[1ma\x1b]title');
  buffer.erase();
  buffer.push('tail\x07b');
  assert.deepEqual(buffer.snapshot(), [[{ text: 'b', bold: true }]]);
  buffer.push('\x1b[3');
  buffer.clear();
  buffer.push('1m');
  assert.deepEqual(buffer.snapshot(), [[{ text: '1m' }]]);
});

test('unknown controls and string payloads never become output, including split ST and 8-bit controls', () => {
  const hidden = '\x1b]0;title\x07\x1b]8;;https://example.invalid\x1b\\\x1bPz\x07data\x1b\\' +
    '\x1bXhidden\x1b\\\x1b^private\x1b\\\x1b_secret\x1b\\\x9dmore\x9c\x90dcs\x9c' +
    '\x1b[?25l\x1b[123;42z\x1b(0\x1b#8\x1b7\x1b8\x9b?25h';
  assert.equal(parse('a', ...hidden, 'b').toPlainText(), 'ab');
  const literal = '<script>alert("x")</script> & <img src=x>';
  assert.deepEqual(parse('\x1b]0;' + literal + '\x07', literal).snapshot(), [[{ text: literal }]]);
});

test('unterminated strings and CSI have bounded carry; row width, style runs and history stay bounded', () => {
  for (const start of ['\x1b]', '\x1bP', '\x1b[']) {
    assert.equal(parse('ok', start + '1'.repeat(3000), '2'.repeat(3000), 'next').toPlainText(), 'oknext');
  }
  assert.equal(parse('\x1b]' + 'x'.repeat(9000) + '\nsecret\x07next').toPlainText(), 'next');
  assert.equal(parse('\x1bP' + 'x'.repeat(4096) + '\x1b', '\\next').toPlainText(), 'next');
  assert.equal(parse('a'.repeat(6000) + '\nB').toPlainText(), 'a'.repeat(4096) + '\nB');
  assert.equal(parse('\x1b[999999999CX\rY').toPlainText(), 'Y');
  const stripe = '\x1b[31mx\x1b[32my'.repeat(2000);
  const striped = parse((stripe + '\n').repeat(10));
  assert.equal(striped.snapshot().flat().length, 32000);
  assert.equal(striped.toPlainText(), ('xy'.repeat(2000) + '\n').repeat(8));
  const history = Array.from({ length: 2400 }, (_, n) => String(n));
  const buffer = parse(history.join('\n'));
  assert.equal(buffer.snapshot().length, 2000);
  assert.equal(buffer.toPlainText(), history.slice(-2000).join('\n'));
});

test('terminal is a local desktop action only, with no eager import, markup sink or accent rail', async () => {
  const view = await read('views/CommanderView.tsx');
  const drawer = await read('views/TerminalDrawer.tsx');
  const css = await read('views/terminal.css');
  assert.match(view, /lazy\(\(\) => import\('\.\/TerminalDrawer'\)\)/);
  assert.match(view, /canOpenTerminal && <button/);
  assert.match(view, /canOpenTerminal && terminalScope === terminalTarget && <Suspense/);
  assert.match(drawer, /from '\.\.\/ansi'/);
  for (const file of await readdir(new URL('../src/', import.meta.url), { recursive: true })) {
    if (!/\.tsx?$/.test(file) || file.endsWith('TerminalDrawer.tsx')) continue;
    assert.doesNotMatch(await read(file), /from\s*['"][^'"]*\/(?:ansi|TerminalDrawer)(?:\.tsx?)?['"]/);
  }
  const sources = [view, drawer, css, await read('ansi.ts'), await read('commanderOpsApi.ts')].join('\n');
  assert.doesNotMatch(sources, /innerHTML|dangerouslySetInnerHTML|xterm|\p{Script=Han}/iu);
  assert.doesNotMatch(sources, /border-?(?:left|inline-?start)|box-?shadow[^;{}]*inset\s+[1-9]/i);
  for (const [, rule] of css.matchAll(/\{([^{}]*)\}/g)) {
    if (/position:\s*(absolute|fixed)/.test(rule)) assert.doesNotMatch(rule, /(?:width|inline-size):\s*[1-8]px/);
  }
  const { allowed } = await import(await moduleUrl('views/CommanderView.tsx', {}, src =>
    'export function allowed({mesh, node, demo, switching, mobile, activeWorkspace, tab}) {' +
    src.slice(src.indexOf('const localDesktop ='), src.indexOf('const terminalTarget =')) + 'return canOpenTerminal; }'));
  const mesh = { can_check_update: true, can_open_workspace: true, local_setup: true, self: { id: 'self' } };
  const node = { id: 'self', transport: 'loopback' };
  const desktop = { mesh, node, tab: 'commander', activeWorkspace: { id: 'repo' } };
  assert.equal(allowed(desktop), true);
  for (const patch of [{ demo: true }, { mobile: true }, { switching: true }, { activeWorkspace: undefined },
    { activeWorkspace: { id: '' } },
    { mesh: { ...mesh, local_setup: false } }, { mesh: { ...mesh, can_check_update: false } },
    { mesh: { ...mesh, can_open_workspace: false } }, { node: { ...node, id: 'remote' } },
    { node: { ...node, transport: 'ssh' } }]) assert.equal(allowed({ ...desktop, ...patch }), false);
});

test('Commander dictionaries agree on keys and all placeholders, including terminal exit', async () => {
  const dictionary = async locale => (await import(await moduleUrl('i18n/commander/' + locale + '.ts'))).default;
  const en = await dictionary('en'), zh = await dictionary('zh-CN');
  assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort());
  assert.match(en.terminalExit, /\{code\}/);
  const placeholders = text => (text.match(/\{\w+\}/g) ?? []).sort();
  for (const key of Object.keys(en)) assert.deepEqual(placeholders(en[key]), placeholders(zh[key]), key);
});

// Run the drawer's mount/cleanup and event handlers with deterministic Web APIs, no real shell.
const code = source => 'data:text/javascript;base64,' + Buffer.from(source).toString('base64');
const hooks = code(`
  let slots, cursor;
  export let layouts;
  export function reset() { slots = []; }
  export function render(fn) { cursor = 0; layouts = []; return fn(); }
  export const useRef = current => slots[cursor++] ??= { current };
  export function useState(initial) {
    const i = cursor++;
    if (!(i in slots)) slots[i] = typeof initial === "function" ? initial() : initial;
    return [slots[i], next => { slots[i] = next; }];
  }
  export const useLayoutEffect = fn => layouts.push(fn), useEffect = () => {};
`);
const ui = await import(hooks);
const { default: Drawer } = await import(await moduleUrl('views/TerminalDrawer.tsx', {
  'preact/hooks': hooks, 'preact/compat': code('export const memo = fn => fn;'),
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
  '../ansi': ansiUrl, '../commanderOpsApi': opsUrl,
}, source => source.replace("import './terminal.css';", '')));
const base = '/api/nodes/desk%201/terminals';
const path = base + '/t%2F1';
const created = () => Response.json({ terminal_id: 't/1', cwd_name: 'repo', cols: 100, rows: 24, created_at: '2026-01-01T00:00:00Z' }, { status: 201 });

function mount(ctx, { create = created, input } = {}) {
  ctx.mock.timers.enable({ apis: ['setTimeout'] });
  const requests = [], streams = [], copies = [];
  let observer;
  class Stream extends EventTarget {
    constructor(url) { super(); this.url = url; streams.push(this); }
    emit(type, frame) { this.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(frame) })); }
    data(offset, bytes) { this.emit('data', { offset, data_b64: Buffer.from(bytes).toString('base64') }); }
    close() { this.closed = true; }
  }
  class Observer {
    constructor(fn) { this.resize = fn; observer = this; }
    observe() {}
    disconnect() { this.closed = true; }
  }
  for (const [key, value] of Object.entries({
    window: globalThis, document: {}, HTMLElement: class {}, EventSource: Stream, ResizeObserver: Observer,
    location: { origin: 'http://localhost' }, navigator: { clipboard: { writeText: text => copies.push(text) } },
    requestAnimationFrame: fn => setTimeout(fn, 1), cancelAnimationFrame: clearTimeout,
  })) {
    const old = Object.getOwnPropertyDescriptor(globalThis, key);
    Object.defineProperty(globalThis, key, { configurable: true, value });
    ctx.after(() => old ? Object.defineProperty(globalThis, key, old) : delete globalThis[key]);
  }
  ctx.mock.method(globalThis, 'fetch', async (url, init) => {
    requests.push([url, init.method, init.body && JSON.parse(init.body)]);
    if (url === base) return create();
    if (url === path + '/input' && input) return input();
    return Response.json({ ok: true });
  });
  ui.reset();
  const render = () => {
    const panel = ui.render(() => Drawer({ node: 'desk 1', workspace: 'repo', close: () => cleanup(), onNotice: assert.fail }));
    const [header, notice, screen, editor] = panel.props.children;
    const [, , status, clear, copy, close] = header.props.children;
    const [cell, lines] = screen.props.children;
    return { panel, status: status.props.children, notice, screen, cell, lines, editor: editor.props,
      clear: clear.props.onClick, copy: copy.props.onClick, close: close.props.onClick };
  };
  const first = render();
  first.panel.ref.current = { showModal() {}, close() {} };
  const screen = first.screen.ref.current = { clientWidth: 800, clientHeight: 480 };
  first.cell.ref.current = { getBoundingClientRect: () => ({ width: 8, height: 20 }) };
  const cleanup = ui.layouts[0]();
  const tick = async ms => { ctx.mock.timers.tick(ms); await setImmediate(); };
  return { render, requests, streams, copies, tick, screen, get observer() { return observer; } };
}

test('stream resumes at the byte cursor across a split UTF-8 character, drops stale state and stops on exit', async ctx => {
  const f = mount(ctx);
  await setImmediate();
  assert.deepEqual(f.requests, [[base, 'POST', { workspace_id: 'repo', cols: 100, rows: 24 }]]);
  const first = f.streams[0];
  assert.equal(first.url, path + '/stream?since=0');
  first.onopen();
  assert.equal(f.render().editor.disabled, false);
  const text = '\u4f60\u597d <script>0</script>';
  const bytes = Buffer.from(text);
  first.data(1, bytes.subarray(0, 1));
  first.onerror();
  assert.ok(first.closed);
  await f.tick(500);
  const second = f.streams[1];
  assert.equal(second.url, path + '/stream?since=1');
  second.onopen();
  first.emit('exit', { offset: 1, code: 9 });
  second.data(bytes.length, bytes.subarray(1));
  await f.tick(1);
  const [line] = f.render().lines;
  const [span] = line.type(line.props).props.children;
  assert.equal(span.type, 'span');
  assert.equal(span.props.children, text);
  await f.render().copy();
  assert.deepEqual(f.copies, [text]);
  f.render().clear();
  await f.render().copy();
  assert.equal(f.copies.at(-1), '');
  assert.equal(f.requests.length, 1);
  second.data(bytes.length + 4, [0x1b, 0x5d, 0x78, 0xe4]);
  second.emit('dropped', { offset: 500 });
  second.data(502, 'ok');
  assert.equal(f.render().notice.props.children[0].props.children, i18n.t('terminalDropped'));
  second.emit('exit', { offset: 502, code: 0 });
  await f.tick(1);
  await f.render().copy();
  assert.equal(f.copies.at(-1), 'ok');
  assert.equal(f.render().status, i18n.t('terminalExit', { code: 0 }));
  assert.ok(f.render().editor.disabled && second.closed && f.observer.closed);
  f.render().close();
  assert.deepEqual(f.requests.at(-1), [path, 'DELETE', undefined]);
});

test('16 ms batching handles terminal keys and IME once; pasted UTF-8 chunks stay ordered and independently decodable', async ctx => {
  const first = Promise.withResolvers();
  const f = mount(ctx, { input: () => f.requests.length === 2 ? first.promise : Response.json({ ok: true }) });
  await setImmediate();
  f.streams[0].onopen();
  const editor = f.render().editor;
  const currentTarget = { value: 'a' };
  editor.onInput({ currentTarget });
  editor.onCompositionStart();
  editor.onKeyDown({ key: 'Enter', preventDefault: assert.fail });
  editor.onInput({ currentTarget: { value: 'ni' }, isComposing: true });
  editor.onCompositionEnd({ data: '\u4f60', currentTarget });
  editor.onInput({ currentTarget, inputType: 'insertFromComposition' });
  for (const key of ['c', 'd', 'l', 'Enter', 'Backspace', 'Tab', 'Escape', 'ArrowUp', 'ArrowDown', 'ArrowRight', 'ArrowLeft', 'Home', 'End']) {
    editor.onKeyDown({ key, ctrlKey: key.length === 1, preventDefault() {} });
  }
  await f.tick(15);
  assert.equal(f.requests.length, 1);
  await f.tick(1);
  const paste = 'x'.repeat(16383) + '\u{1f600}' + '\u4e2d'.repeat(6000);
  editor.onPaste({ preventDefault() {}, clipboardData: { getData: () => paste } });
  await f.tick(16);
  assert.equal(f.requests.length, 2);
  first.resolve(Response.json({ ok: true }));
  await setImmediate();
  const chunks = f.requests.slice(1).map(([url, method, data]) => {
    assert.deepEqual([url, method], [path + '/input', 'POST']);
    const bytes = Buffer.from(data.data_b64, 'base64');
    assert.ok(bytes.length <= 16 * 1024);
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  });
  assert.equal(chunks[0], 'a\u4f60\x03\x04\x0c\r\x7f\t\x1b\x1b[A\x1b[B\x1b[C\x1b[D\x1b[H\x1b[F');
  assert.equal(chunks.slice(1).join(''), paste);
  f.render().close();
});

test('uncertain input is never retried, including a recoverable 401; close cancels pending work', async ctx => {
  const { installSessionRecovery } = await import(apiUrl);
  let recoveries = 0;
  ctx.after(installSessionRecovery(async () => { recoveries++; return true; }));
  const f = mount(ctx, { input: () => Response.json({ error: 'authentication_required' }, { status: 401 }) });
  await setImmediate();
  const stream = f.streams[0];
  stream.onopen();
  f.render().editor.onInput({ currentTarget: { value: 'a'.repeat(20000) + '\r' } });
  await f.tick(16);
  assert.equal(recoveries, 0);
  assert.equal(f.requests.length, 2);
  assert.equal(f.render().notice.props.children[1].props.children, i18n.t('terminalInputFailed'));
  f.render().editor.onInput({ currentTarget: { value: 'x' } });
  f.screen.clientWidth = 200;
  f.observer.resize();
  stream.onerror();
  f.render().close();
  await f.tick(20000);
  assert.equal(f.requests.length, 3);
  assert.deepEqual(f.requests.at(-1), [path, 'DELETE', undefined]);
  assert.equal(f.streams.length, 1);
  assert.ok(stream.closed && f.observer.closed);
});

test('a timeout discards both a long paste tail and later keystrokes queued behind it', async ctx => {
  const response = Promise.withResolvers();
  const f = mount(ctx, { input: () => response.promise });
  await setImmediate();
  f.streams[0].onopen();
  const editor = f.render().editor;
  editor.onPaste({ preventDefault() {}, clipboardData: { getData: () => 'a'.repeat(20000) } });
  await f.tick(16);
  editor.onKeyDown({ key: 'Enter', preventDefault() {} });
  await f.tick(16);
  response.reject(new DOMException('timeout', 'TimeoutError'));
  await setImmediate();
  await f.tick(30000);
  assert.equal(f.requests.filter(([url]) => url.endsWith('/input')).length, 1);
  f.render().close();
});

test('clipboard denial falls back to a transient plain-text field inside the dialog', async ctx => {
  const f = mount(ctx);
  await setImmediate();
  const panel = f.render().panel.ref.current;
  const field = { select() { this.selected = true; }, remove() { this.removed = true; } };
  panel.open = true;
  panel.append = element => { panel.field = element; };
  navigator.clipboard.writeText = async () => { throw new Error('denied'); };
  document.createElement = tag => tag === 'textarea' ? field : undefined;
  document.execCommand = command => command === 'copy' && panel.field?.selected;
  const raw = '\x1b[7mhello\x1b[m\n';
  f.streams[0].data(raw.length, raw);
  await f.render().copy();
  assert.equal(field.value, 'hello\n');
  assert.ok(field.selected && field.removed);
  f.render().close();
});

test('resize waits for 150 ms of quiet, clamps cells and skips unchanged sizes; retries are finite', async ctx => {
  const f = mount(ctx);
  await setImmediate();
  f.observer.resize();
  await f.tick(150);
  f.screen.clientWidth = 400;
  f.observer.resize();
  await f.tick(120);
  Object.assign(f.screen, { clientWidth: 4, clientHeight: 9000 });
  f.observer.resize();
  await f.tick(149);
  assert.equal(f.requests.length, 1);
  await f.tick(1);
  assert.deepEqual(f.requests.at(-1), [path + '/resize', 'POST', { cols: 20, rows: 100 }]);
  f.observer.resize();
  await f.tick(150);
  assert.equal(f.requests.length, 2);
  Object.assign(f.screen, { clientWidth: 9000, clientHeight: 4 });
  f.observer.resize();
  await f.tick(150);
  assert.deepEqual(f.requests.at(-1), [path + '/resize', 'POST', { cols: 300, rows: 5 }]);
  for (let i = 0; i < 6; i++) {
    f.streams[i].onopen();
    f.streams[i].onerror();
    await f.tick(10000);
  }
  assert.equal(f.streams.length, 6);
  assert.ok(f.render().editor.disabled && f.observer.closed);
  f.render().close();
});

test('closing before creation finishes deletes the late terminal without opening a stream', async ctx => {
  const response = Promise.withResolvers();
  const f = mount(ctx, { create: () => response.promise });
  f.render().close();
  response.resolve(created());
  await setImmediate();
  assert.equal(f.streams.length, 0);
  assert.deepEqual(f.requests.slice(1), [[path, 'DELETE', undefined]]);
});
