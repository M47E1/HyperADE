import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';
import test from 'node:test';
import ts from 'typescript';
import postcss from 'postcss';
import { h, options, render } from 'preact';
import { act } from 'preact/test-utils';
import { apiUrl, i18n, kitUrl, moduleUrl, typesUrl } from './load.mjs';

const { requestExtension, writeTheme } = await import(apiUrl);
const { lazyView, useSyncExternalStore } = await import(kitUrl);
const preact = import.meta.resolve('preact');
const hooks = import.meta.resolve('preact/hooks');
const jsx = import.meta.resolve('preact/jsx-runtime');
const loadState = name => moduleUrl('state.ts', {
  './api': apiUrl, './types': typesUrl,
}, source => source + '\n// ' + name).then(url => import(url));
const runEffect = () => new Promise(resolve => setImmediate(resolve));
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
};
const liveNodes = [
  { id: 'local', name: 'Workstation', online: true, drop_enabled: true, adapters: ['codex'] },
  { id: 'peer', name: 'Laptop', drop_enabled: true, adapters: [{ id: 'codex', online: true }] },
];
const mesh = (nodes = liveNodes, demo = false) => Response.json({ self: { id: 'local' }, nodes, demo_mode: demo });
const setLocation = (t, hash = '') => {
  globalThis.location = { hash, origin: 'https://unit.test' };
  t.after(() => { delete globalThis.location; });
};

test('the PWA manifest uses browser session credentials', async () => {
  const html = await readFile(new URL('../index.html', import.meta.url), 'utf8');
  const link = html.match(/<link\b[^>]*\brel="manifest"[^>]*>/)?.[0] ?? '';
  assert.match(link, /\shref="\/manifest\.webmanifest"/);
  assert.match(link, /\scrossorigin="use-credentials"/);
});

// Render hook-only probes with Preact itself; no DOM nodes are created.
function probeRoot(t) {
  const root = {};
  globalThis.document = {};
  t.after(() => { render(null, root); delete globalThis.document; });
  return node => act(() => render(node, root));
}

test('the store rechecks on subscribe, follows selector changes and unsubscribes', t => {
  const mount = probeRoot(t);
  const state = { a: 0, b: 10 }, values = [], listeners = new Set();
  const subscribe = fn => {
    state.a = 1; // Change between reading the first snapshot and attaching the listener.
    listeners.add(fn);
    return () => listeners.delete(fn);
  };
  function Probe({ field }) {
    values.push(useSyncExternalStore(subscribe, () => state[field]));
    return null;
  }
  const notify = () => act(() => listeners.forEach(fn => fn()));
  mount(h(Probe, { field: 'a' }));
  assert.deepEqual(values, [0, 1]);
  notify();
  state.a = 2; notify();
  mount(h(Probe, { field: 'b' }));
  state.a = 3; notify();
  state.b = 11; notify();
  assert.deepEqual(values, [0, 1, 2, 10, 11]);
  mount(null);
  assert.equal(listeners.size, 0);
});

test('a lazy view keeps the current fallback until it can render the latest props', async t => {
  const mount = probeRoot(t), pending = deferred(), seen = [];
  const Lazy = lazyView(() => pending.promise, ({ label }) => { seen.push('loading ' + label); return null; });
  mount(h(Lazy, { label: 'one' }));
  mount(h(Lazy, { label: 'two' }));
  await act(async () => {
    pending.resolve(({ label }) => { seen.push(label); return null; });
    await runEffect();
  });
  assert.deepEqual(seen, ['loading one', 'loading two', 'two']);
});

test('a failed lazy view retries automatically when the connection comes back online', async t => {
  const prevWindow = globalThis.window;
  globalThis.window = new EventTarget();
  t.after(() => {
    if (prevWindow === undefined) delete globalThis.window;
    else globalThis.window = prevWindow;
  });
  const mount = probeRoot(t), seen = [];
  retryButton(t);
  let calls = 0;
  const Lazy = lazyView(() => {
    calls += 1;
    return calls === 1 ? Promise.reject(new TypeError('Failed to fetch')) : Promise.resolve(({ label }) => { seen.push(label); return null; });
  });
  mount(h(Lazy, { label: 'recovered' }));
  await act(runEffect);
  assert.equal(calls, 1);
  assert.deepEqual(seen, []);
  await act(async () => {
    window.dispatchEvent(new Event('online'));
    await runEffect();
  });
  await act(runEffect);
  assert.equal(calls, 2);
  assert.deepEqual(seen, ['recovered']);
});

async function chunkFailure(t, initial) {
  setLocation(t, '#drop');
  const mount = probeRoot(t), root = new EventTarget(), stored = new Map(), messages = [];
  const previous = options.vnode;
  const storage = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage');
  globalThis.window = root;
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: {
    getItem: key => stored.get(key), setItem: (key, value) => stored.set(key, value),
  } });
  location.reload = t.mock.fn();
  options.vnode = node => {
    previous?.(node);
    if (node.type === 'div' && node.props.role) {
      messages.push(node.props);
      node.type = () => null;
    }
  };
  t.after(() => {
    options.vnode = previous;
    delete globalThis.window;
    if (storage) Object.defineProperty(globalThis, 'sessionStorage', storage);
    else delete globalThis.sessionStorage;
  });
  const state = await loadState(t.name);
  const fetch = t.mock.method(globalThis, 'fetch', async () => Response.json({ web_build_id: initial }));
  await state.refreshMesh();
  fetch.mock.resetCalls();
  const loader = t.mock.fn(async () => { throw new TypeError('Failed to fetch dynamically imported module'); });
  const Lazy = lazyView(loader);
  const fail = async () => {
    mount(null);
    mount(h(Lazy));
    await act(runEffect);
  };
  return { state, fail, fetch, loader, stored, messages, mount };
}

test('a stale lazy chunk probes mesh once, keeps #drop and reloads only once per new build', async t => {
  const { fail, fetch, stored, messages } = await chunkFailure(t, 'old');
  fetch.mock.mockImplementation(async () => Response.json({ web_build_id: 'new' }));
  await fail();
  assert.equal(fetch.mock.calls[0].arguments[0], '/api/mesh/state');
  assert.equal(location.reload.mock.callCount(), 1);
  assert.equal(location.hash, '#drop');
  assert.equal(stored.get('hyperade.reloaded_build'), 'new');
  assert.deepEqual(messages, []);
  await fail();
  assert.equal(fetch.mock.callCount(), 1);
  assert.equal(location.reload.mock.callCount(), 1);
  const { role, children } = messages.at(-1);
  assert.equal(role, 'alert');
  assert.equal(children[0], i18n.t('moduleError'));
  assert.equal(children.at(-1).props.children, i18n.t('retry'));
});

test('leaving a failed tab cancels the reload even when its shared mesh read finishes later', async t => {
  const { fail, fetch, mount, stored } = await chunkFailure(t, 'old');
  const pending = deferred();
  fetch.mock.mockImplementation(() => pending.promise);
  await fail();
  assert.equal(fetch.mock.callCount(), 1);
  mount(null);
  pending.resolve(Response.json({ web_build_id: 'new' }));
  await act(runEffect);
  assert.equal(stored.size, 0);
  assert.equal(location.reload.mock.callCount(), 0);
});

test('a disconnected Hub waits without probing or showing a chunk error, then retries online', async t => {
  const { state, fail, fetch, loader, messages } = await chunkFailure(t, 'same');
  state.setHubStatus('restarting');
  await fail();
  assert.equal(fetch.mock.callCount(), 0);
  assert.ok(messages.length && messages.every(m => m.role === 'status' && m.children === i18n.t('waitingHub')));
  await act(async () => {
    state.setHubStatus('connected');
    window.dispatchEvent(new Event('online'));
    await runEffect();
  });
  await act(runEffect);
  assert.equal(loader.mock.callCount(), 2);
  assert.equal(messages.filter(m => m.role === 'alert').length, 1);
  assert.equal(fetch.mock.callCount(), 1);
  assert.equal(location.reload.mock.callCount(), 0);
  assert.equal(messages.at(-1).children[0], i18n.t('moduleError'));
});

test('legacy Hub compares module entries and refuses an unguarded reload', async t => {
  const { state, fetch, stored } = await chunkFailure(t);
  const script = src => selector => selector === 'script[type="module"][src^="/assets/"]'
    ? { getAttribute: key => key === 'src' && src } : null;
  document.querySelector = script('/assets/a.js');
  globalThis.DOMParser = class {
    parseFromString(html) { return { querySelector: script(html.match(/src="([^"]+)"/)?.[1]) }; }
  };
  t.after(() => { delete globalThis.DOMParser; });
  let src = '/assets/a.js';
  fetch.mock.mockImplementation(async path => path === '/'
    ? new Response(`<script type="module" crossorigin src="${src}"></script>`)
    : Response.json({ web_build_id: 'upgraded' }));
  await state.refreshMesh(); // A reconnect may already have fetched the upgraded Hub.
  assert.equal(await state.maybeReloadForBuildUpdate(), false);
  src = '/assets/b.js';
  const save = sessionStorage.setItem;
  sessionStorage.setItem = () => { throw Error('blocked'); };
  assert.equal(await state.maybeReloadForBuildUpdate(), false);
  sessionStorage.setItem = save;
  assert.equal(await state.maybeReloadForBuildUpdate(), true);
  assert.equal(stored.get('hyperade.reloaded_build'), 'upgraded');
  assert.equal(await state.maybeReloadForBuildUpdate(), false);
  assert.equal(location.reload.mock.callCount(), 1);
});

// Capture the real alert and button without requiring a DOM or a ViewBoundary.
function retryButton(t) {
  const previous = options.vnode;
  let alert;
  options.vnode = node => {
    previous?.(node);
    if (node.type === 'div' && node.props.role === 'alert') {
      alert = node.props.children;
      node.type = () => null;
    }
  };
  t.after(() => { options.vnode = previous; });
  return async () => {
    assert.equal(alert?.[0], i18n.t('moduleError'));
    const button = alert.find(node => node.type === 'button');
    assert.equal(button.props.children, i18n.t('retry'));
    alert = undefined;
    act(() => button.props.onClick());
    await act(runEffect);
  };
}

// Exercise the actual minified helper exported by the same build as the budget
// test. A fresh shell per probe gives each scenario its own Vite URL cache.
async function preloadProbe(t) {
  const { output, manifest } = await builtUI();
  setLocation(t);
  const mount = probeRoot(t), retry = retryButton(t);
  const links = [], replacements = [], capture = [];
  globalThis.window = new EventTarget();
  globalThis.HTMLLinkElement = class extends EventTarget {
    constructor(rel, path) { super(); this.rel = rel; this.path = path; }
    get href() { return new URL(this.path, location.origin).href; }
    set href(path) { this.path = path; }
    setAttribute(name, value) { this[name] = value; }
    cloneNode() { return Object.assign(new HTMLLinkElement(), this); }
    replaceWith(link) {
      const index = links.indexOf(this);
      assert.notEqual(index, -1);
      links[index] = link;
      replacements.push(link);
    }
  };
  t.after(() => { delete globalThis.HTMLLinkElement; delete globalThis.window; });
  Object.assign(document, {
    head: { appendChild: link => links.push(link) },
    createElement: () => new HTMLLinkElement(),
    getElementsByTagName: () => links,
    querySelector(selector) {
      if (selector === 'meta[property=csp-nonce]') return { nonce: 'unit-nonce' };
      return links.find(link => selector === `link[href="${link.path}"]` + (link.rel === 'stylesheet' ? '[rel="stylesheet"]' : ''));
    },
    addEventListener(type, handle, useCapture) {
      if (type === 'error' && useCapture) capture.push(handle);
    },
  });
  const signal = (link, type) => act(async () => {
    if (type === 'error') capture.forEach(handle => handle({ target: link }));
    link.dispatchEvent(new Event(type));
    await runEffect();
  });
  const id = '#' + encodeURIComponent(t.name);
  const kit = await import(kitUrl + id);
  const shell = [...output.keys()].find(file => /^assets\/shell-.*\.js$/.test(file));
  const exports = await import('data:text/javascript;base64,' + Buffer.from(output.get(shell)).toString('base64') + id);
  const preload = Object.values(exports).find(fn => typeof fn === 'function' && fn.toString().includes('vite:preloadError'));
  assert.ok(preload, 'the deployed shell must export the Vite preload helper');
  // room and replyReader are CSS dependencies of shared chunks, not the view itself.
  const css = view => {
    const chunk = manifest['src/' + view + '.tsx'];
    const styles = [chunk, ...chunk.imports.map(key => manifest[key])]
      .filter(dep => dep.file !== shell).flatMap(dep => dep.css ?? []);
    assert.equal(styles.length, 1, view);
    return styles[0];
  };
  return { kit, preload, css, links, replacements, signal, mount, retry };
}

test('a lazy view cannot cache JS until a repeatedly failed stylesheet reloads in place', async t => {
  const { kit, preload, css, links, replacements, signal, mount, retry } = await preloadProbe(t);
  const mobile = css('MobileHome');
  const foreign = new HTMLLinkElement('stylesheet', 'https://other.test/' + mobile);
  const ext = new HTMLLinkElement('stylesheet', '/api/ext-assets/demo/ui/a.css');
  const js = new HTMLLinkElement('modulepreload', '/assets/other.js');
  links.push(foreign, js);
  await signal(foreign, 'error');
  await signal(js, 'error');
  let calls = 0, renders = 0;
  const View = () => { renders++; return null; };
  const Lazy = kit.lazyView(() => {
    calls++;
    return preload(() => Promise.resolve(View), [mobile]);
  });
  mount(h(Lazy));
  const first = links[2];
  first.media = 'screen';
  links.push(ext);
  await signal(ext, 'error');
  await signal(first, 'error');
  await retry();
  assert.equal(calls, 2);
  assert.equal(renders, 0);
  assert.deepEqual(replacements.map(link => link.href), [location.origin + '/' + mobile]);
  await signal(replacements[0], 'error');
  assert.equal(renders, 0);
  await retry();
  assert.equal(replacements.length, 2);
  for (const link of replacements) {
    assert.equal(link.href, first.href);
    assert.equal(link.rel, 'stylesheet');
    assert.equal(link.crossOrigin, '');
    assert.equal(link.nonce, 'unit-nonce');
    assert.equal(link.media, 'screen');
  }
  assert.deepEqual(links, [foreign, js, replacements[1], ext]);
  mount(null);
  mount(h(Lazy));
  await act(runEffect);
  assert.equal(renders, 0);
  await signal(replacements[1], 'load');
  assert.equal(renders, 1);
  mount(null);
  mount(h(Lazy));
  assert.equal(renders, 2);
  assert.equal(calls, 3);
});

test('persistent DesktopCloud CSS failure cannot block or be retried by DecisionInbox', async t => {
  const { kit, preload, css, links, replacements, signal, mount, retry } = await preloadProbe(t);
  const Cloud = kit.lazyView(() => preload(async () => () => null, [css('DesktopCloud')]));
  mount(h(Cloud));
  await signal(links[0], 'error');
  await retry();
  await signal(links[0], 'error');
  const failed = links[0];
  let renders = 0;
  const Inbox = kit.lazy(() => preload(async () => ({ default: () => { renders++; return null; } }),
    [css('views/DecisionInbox')]));
  mount(h(Inbox));
  assert.equal(links[1].path, '/' + css('views/DecisionInbox'));
  await signal(links[1], 'load');
  assert.equal(renders, 1);
  assert.equal(links[0], failed);
  assert.equal(links.length, 2);
  assert.equal(replacements.length, 1);
});

for (const [a, b] of [
  ['DesktopCloud', 'DesktopCloud'],
  ['views/ColabModal', 'views/ComputeModal'],
  ['views/ComputeModal', 'views/SshModal'],
  ['views/CommandPalette', 'views/GlobalSearchModal'],
  ['views/RoomView', 'views/AutomationsView'],
  ['views/DropView', 'views/HandoffModal'],
]) {
  test(`a pending ${a} preload gates ${b} even when its JS arrives first, including on retry`, async t => {
    const { kit, preload, css, links, replacements, signal, mount, retry } = await preloadProbe(t);
    assert.equal(css(a), css(b));
    const first = assert.rejects(preload(async () => null, [css(a)]), /Unable to preload CSS/);
    const js = deferred();
    let renders = 0, calls = 0;
    const Lazy = kit.lazyView(() => {
      calls++;
      return preload(() => js.promise, [css(b)]);
    });
    mount(h(Lazy));
    js.resolve(() => { renders++; return null; });
    await act(runEffect);
    assert.equal(links.length, 1);
    assert.equal(renders, 0);
    await signal(links[0], 'error');
    await first;
    assert.equal(renders, 0);
    await retry();
    let sharedReady = false;
    const shared = preload(async () => { sharedReady = true; }, [css(a)]);
    await act(runEffect);
    assert.equal(sharedReady, false);
    assert.equal(replacements.length, 1);
    assert.equal(calls, 2);
    assert.equal(renders, 0);
    await signal(links[0], 'load');
    await shared;
    assert.equal(sharedReady, true);
    assert.equal(renders, 1);
    mount(null);
    mount(h(Lazy));
    assert.equal(renders, 2);
    assert.equal(calls, 2);
  });
}

test('a lazy modal outside a view boundary can still retry an ordinary JS failure in place', async t => {
  const { kit, preload, css, links, replacements, signal, mount, retry } = await preloadProbe(t);
  const cloud = assert.rejects(preload(async () => null, [css('DesktopCloud')]), /Unable to preload CSS/);
  const failed = links[0];
  await signal(failed, 'error');
  await cloud;
  let calls = 0, renders = 0;
  const Modal = kit.lazy(() => preload(async () => {
    if (++calls === 1) throw new TypeError('Failed to fetch dynamically imported module');
    return { default: () => { renders++; return null; } };
  }, ['assets/modal.js']));
  mount(h(Modal));
  await act(runEffect);
  assert.equal(renders, 0);
  await retry();
  assert.equal(calls, 2);
  assert.equal(renders, 1);
  assert.equal(links[0], failed);
  assert.equal(replacements.length, 0);
});

test('node presence ignores cached adapter health; Drop defaults to a remote and preserves an explicit local choice', async t => {
  setLocation(t);
  const state = await loadState('review: presence');
  let simulated = false;
  let onlyLocal = false;
  t.mock.method(globalThis, 'fetch', async path => {
    assert.equal(path, '/api/mesh/state');
    return mesh(simulated ? liveNodes.map(row => ({ ...row, id: 'sim-' + row.id, online: true }))
      : onlyLocal ? liveNodes.slice(0, 1) : liveNodes, simulated);
  });
  await state.refreshMesh();
  const peer = state.getState().nodes[1];
  assert.equal(state.nodeIsOnline(peer), false);
  assert.equal(state.nodeAvailability(peer), '状态未知');
  assert.equal(state.nodeAvailability({ ...peer, online: false }), '离线');
  assert.equal(state.telemetry(state.getState()).online, 1);
  assert.equal(state.getState().dropNode, 'peer');
  state.selectDrop('local');
  await state.refreshMesh();
  assert.equal(state.getState().dropNode, 'local');
  onlyLocal = true;
  await state.refreshMesh();
  assert.equal(state.getState().dropNode, 'local');
  simulated = true;
  await state.refreshMesh();
  assert.equal(state.getState().dropNode, 'sim-peer');
});

test('extension listing can retry a failed read, ignores delayed live responses in demo, and demo cannot mount a cached slot', async t => {
  setLocation(t, '#ext/demo/0');
  const state = await loadState('review: extension mode');
  const host = await import(await moduleUrl('extensions.tsx', {
    './api': apiUrl, './state': await moduleUrl('state.ts', {
      './api': apiUrl, './types': typesUrl,
    }, source => source + '\n// review: extension mode'),
    'preact': preact, 'preact/hooks': hooks, 'preact/jsx-runtime': jsx,
  }));
  const cached = [{ id: 'demo', status: 'active', ui: { entry: '/api/ext-assets/demo/ui/a.js', slots: [{ kind: 'nav_tab' }] } }];
  const late = deferred();
  let demo = false;
  let reads = 0;
  t.mock.method(globalThis, 'fetch', async path => {
    if (path === '/api/mesh/state') return mesh(liveNodes, demo);
    assert.equal(path, '/api/extensions');
    if (++reads === 1) return Response.json({ error: 'fixture_failed' }, { status: 502 });
    if (reads === 2) return Response.json(cached);
    return late.promise;
  });
  await state.refreshMesh();
  assert.equal(state.getState().tab, 'ext/demo/0');
  await state.refreshExtensions();
  assert.equal(state.getState().extensionsError, 'fixture_failed');
  await state.refreshExtensions();
  assert.equal(state.getState().extensionsError, '');
  assert.equal(state.getState().extensions.length, 1);
  assert.notEqual(host.ExtensionHost({ kind: 'nav_tab', extensions: cached }), null);
  assert.equal(host.ExtensionHost({ kind: 'nav_tab', extensions: [{ ...cached[0], status: 'error' }] }), null);
  const pending = state.refreshExtensions();
  demo = true;
  await state.refreshMesh();
  assert.equal(state.getState().tab, 'topology');
  assert.equal(host.ExtensionHost({ kind: 'nav_tab', extensions: cached }), null);
  late.resolve(Response.json(cached));
  await pending;
  await state.refreshExtensions();
  assert.equal(reads, 3);
  assert.deepEqual(state.getState().extensions, []);
});

test('hub and node extension responses decode by status and MIME without weakening scoped requests', async t => {
  setLocation(t);
  const replies = [
    Response.json({ ok: true }), new Response('notice', { headers: { 'Content-Type': 'text/plain; charset=UTF-8' } }),
    new Response(Uint8Array.of(0, 128, 255), { status: 202, headers: { 'Content-Type': 'application/octet-stream' } }),
    new Response(null, { status: 204 }), new Response(null, { status: 205 }),
    new Response('{"ok":2}', { headers: { 'Content-Type': 'application/problem+json' } }),
  ];
  const paths = [];
  t.mock.method(globalThis, 'fetch', async (path, request) => {
    assert.equal(request.credentials, 'same-origin');
    paths.push(path);
    return replies.shift();
  });
  assert.deepEqual(await requestExtension('demo', 'json'), { ok: true });
  assert.equal(await requestExtension('demo', 'text', {}, 'peer'), 'notice');
  assert.deepEqual([...new Uint8Array(await requestExtension('demo', 'raw', {}, 'peer'))], [0, 128, 255]);
  assert.equal(await requestExtension('demo', 'empty'), undefined);
  assert.equal(await requestExtension('demo', 'reset', {}, 'peer'), undefined);
  assert.deepEqual(await requestExtension('demo', 'structured'), { ok: 2 });
  assert.equal(paths[2], '/api/nodes/peer/ext/demo/raw');
});

test('theme saves and uploads share a FIFO, reject stale reads and keep going after a write error', async t => {
  setLocation(t);
  const state = await loadState('review: theme');
  const lateRead = deferred();
  const upload = deferred();
  const writes = [];
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    if (path === '/api/mesh/state') return mesh();
    assert.equal(path, '/api/theme');
    if (init.method !== 'POST') return lateRead.promise;
    const patch = JSON.parse(init.body);
    writes.push(patch.preset);
    return Response.json(patch);
  });
  await state.refreshMesh();
  const epoch = state.getState().epoch;
  const stale = state.refreshTheme();
  const first = state.mutateTheme(epoch, async () => { writes.push('upload'); return upload.promise; });
  const bad = state.mutateTheme(epoch, async () => { writes.push('failed'); throw Error('failure'); });
  const rejected = assert.rejects(bad, /failure/);
  const last = state.mutateTheme(epoch, () => writeTheme({ preset: 'geek' }));
  await runEffect();
  assert.deepEqual(writes, ['upload']);
  assert.equal(state.getState().writes, 3);
  lateRead.resolve(Response.json({ preset: 'light' }));
  await stale;
  assert.equal(state.getState().theme.preset, 'dark');
  upload.resolve({ wallpapers: { dark: '/theme-custom/new.png' } });
  await Promise.all([first, rejected, last]);
  assert.deepEqual(writes, ['upload', 'failed', 'geek']);
  assert.equal(state.getState().theme.preset, 'geek');
  assert.equal(state.getState().theme.wallpapers.dark, '/theme-custom/new.png');
  assert.equal(state.getState().writes, 0);
});

test('observed running deduplicates by agent and reconciles snapshots without ignoring newer lifecycle status', async t => {
  setLocation(t);
  const state = await loadState('review: observed running');
  t.mock.method(globalThis, 'fetch', async () => mesh());
  await state.refreshMesh();
  const epoch = state.getState().epoch;
  const local = { node: 'local', adapter: 'codex' };
  const peer = { node: 'peer', adapter: 'codex' };
  const row = (id, running) => ({ id, title: id, running });
  const count = () => state.telemetry(state.getState()).running;
  const observe = (target, rows, mark = state.eventVersion()) => state.observeThreadList(target, rows, mark, epoch);
  assert.equal(count(), 0);
  observe(local, [row('one', true), row('two', true)]);
  observe(peer, [row('three', true)]);
  assert.equal(count(), 2);
  const oldRead = state.eventVersion();
  const key = state.threadKey(local, 'one');
  state.saveDetail(key, { ...row('one', false), messages: [] }, state.eventVersion(), epoch);
  observe(local, [row('one', true), row('two', false)], oldRead);
  assert.equal(count(), 1);
  const beforeStart = state.eventVersion();
  state.saveReceipt(local, { thread_id: 'one', status: 'running' }, 'hello', 'request', beforeStart);
  observe(local, [row('one', false)], beforeStart);
  assert.equal(count(), 2);
  observe(local, [row('one', false)]);
  assert.equal(count(), 1);
});

function viewFunctions(file, names) {
  return moduleUrl(file, {}, source => {
    const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    return tree.statements.filter(node => names.includes(node.name?.text)).map(node => node.getText(tree)).join('\n');
  }).then(url => import(url));
}

test('Drop separates receipts from the target directory even for the same file, with whole or abbreviated Airlock labels', async () => {
  const { airlockLabel, dropRecordRows } = await viewFunctions('views/DropView.tsx', ['airlockLabel', 'dropRecordRows']);
  const sent = [{ id: 'receipt/1', name: 'Report.pdf', size: 2, time: 4 }];
  const directory = [{ id: 'file/Report.pdf', name: 'Report.pdf', size: 2, time: 4 }];
  assert.deepEqual(dropRecordRows('sent', sent, directory, ' REPORT '), sent);
  assert.deepEqual(dropRecordRows('directory', sent, directory, ''), directory);
  assert.deepEqual(dropRecordRows('directory', sent, directory, 'absent'), []);
  assert.equal(airlockLabel('Workstation'), 'Workstation');
  assert.equal(airlockLabel('Laptop'), 'Laptop');
  assert.equal(airlockLabel('Long Workstation Space'), 'Long…');
  assert.match(airlockLabel('SeveralUnspacedCharacters'), /…$/);
});

test('ported PCB paths land on card and orb edges with 45-degree miters', async () => {
  const { beamGeo } = await viewFunctions('Effects.tsx', ['beamGeo']);
  const box = (left, top, width, height) => ({ left, right: left + width, top, bottom: top + height, height });
  const deck = box(100, 50, 1100, 550);
  const left = box(100, 70, 310, 100);
  const orb = box(540, 230, 130, 130);
  const right = box(830, 100, 340, 110);
  const leftPath = beamGeo({ from: 'agent-a', to: 'ts' }, left, orb, deck, false);
  const rightPath = beamGeo({ from: 'ts', to: 'agent-b' }, orb, right, deck, false);
  assert.deepEqual([leftPath.x, leftPath.tx, rightPath.x, rightPath.tx], [310, 440, 570, 730]);
  const returning = beamGeo({ from: 'agent-b', to: 'ts' }, right, orb, deck, false);
  assert.deepEqual([returning.x, returning.tx], [730, 570]);
  for (const beam of [leftPath, rightPath, returning]) {
    assert.ok(beam.d.startsWith('M ' + beam.x + ' ' + beam.y));
    assert.ok(beam.d.endsWith('H ' + beam.tx));
    let x = beam.x, y = beam.y, miters = 0;
    for (const [, command, a, b] of beam.d.matchAll(/([HLV]) (-?[\d.]+)(?: (-?[\d.]+))?/g)) {
      if (command === 'H') x = Number(a);
      if (command === 'V') y = Number(a);
      if (command === 'L') {
        assert.ok(Math.abs(Math.abs(Number(a) - x) - Math.abs(Number(b) - y)) < .11, beam.d);
        x = Number(a); y = Number(b); miters++;
      }
      assert.ok(x >= Math.min(beam.x, beam.tx) && x <= Math.max(beam.x, beam.tx), beam.d);
    }
    assert.ok(miters > 0);
  }
  // The mobile route mounts its separate constellation, never the PCB renderer.
  const topology = await readFile(new URL('../src/views/TopologyView.tsx', import.meta.url), 'utf8');
  assert.match(topology, /mobile \? <MobileHome [^>]+\/> : <div class="view-deck"/);
  assert.equal(topology.match(/import\(['"]\.\.\/DesktopCloud['"]\)/g)?.length, 1, 'no independent hover import');
});

test('ported CSS keeps portraits inside cards, bounded editor, center navigation and no accent borders', async () => {
  const load = name => readFile(new URL('../src/' + name, import.meta.url), 'utf8');
  const [style, ops, reader, topology] = await Promise.all(['style.css', 'ops.css', 'replyReader.css', 'views/TopologyView.tsx'].map(load));
  const css = postcss.parse(style + '\n' + ops + '\n' + reader);
  const styles = (selector, atRule) => {
    const found = {};
    css.walkRules(rule => {
      if (rule.selectors.includes(selector) && (!atRule || rule.parent.params === atRule))
        rule.walkDecls(({ prop, value }) => { found[prop] = value; });
    });
    return found;
  };
  assert.equal(styles('.strip .character').width, '22%');
  assert.equal(styles('.strip .character')['object-position'], 'center bottom');
  assert.equal(styles('.stage .character').width, '32%');
  assert.equal(styles('.stage .character').bottom, '0');
  assert.equal(styles('.stage .character').top, '0');
  assert.equal(styles('.beams')['pointer-events'], 'none');
  assert.equal(styles('.cmd-dock .cmd-input-wrap textarea')['max-height'], 'clamp(72px,22vh,180px)');
  assert.equal(styles('.cmd-dock .compose-actions').flex, 'none');
  assert.equal(styles('.desktop-shell:has(.war-deck[data-chat=true]) .top')['min-height'], '34px');
  assert.match(styles('.mobile-tabs')['grid-template-columns'], /var\(--tab-count,5\)/);
  const raised = styles('.mobile-tabs button.is-center-cmd .nav-ico');
  assert.equal(raised['border-radius'], '0');
  assert.equal(raised['clip-path'], 'var(--chamfer-8)');
  assert.equal(raised['margin-top'], '-12px');
  assert.match(styles('.mobile-tabs button.is-center-cmd').filter, /^drop-shadow\(/);
  assert.doesNotMatch(style + ops + reader, /\bborder-(?:left|inline-start)\b/i);
  assert.doesNotMatch(topology, /\b(?:ops|replyReader)\.css\b/);
});

const dataModule = source => 'data:text/javascript;base64,' + Buffer.from(source).toString('base64');

test('desktop keeps exactly one empty slot after Drop; mobile reserves none', async () => {
  const { navLayout } = await viewFunctions('App.tsx', ['navLayout']);
  const a = { key: 'ext/a/0' }, b = { key: 'ext/b/0' }, c = { key: 'ext/c/0' };
  for (const [slots, mobileExpected] of [
    [[], ['topology', 'commander', 'drop']],
    [[a], ['topology', a, 'commander', 'drop']],
    [[a, b], ['topology', a, 'commander', b, 'drop']],
    [[a, b, c], ['topology', a, 'commander', b, 'drop', c]],
  ]) {
    assert.deepEqual(navLayout(slots, false), ['topology', 'commander', ...slots, 'drop', null]);
    const mobile = navLayout(slots, true);
    assert.deepEqual(mobile, mobileExpected);
    assert.equal(mobile.length, 3 + slots.length);
  }
});

test('only the topbar has an empty slot; topology cards omit default cartridges', async () => {
  for (const file of ['App.tsx', 'DesktopBoard.tsx', 'DesktopCloud.tsx', 'MobileHome.tsx', 'MobileMesh.tsx', 'meshGraph.ts']) {
    const src = await readFile(new URL('../src/' + file, import.meta.url), 'utf8');
    assert.equal(src.match(/nav-empty-slot/g)?.length ?? 0, file === 'App.tsx' ? 1 : 0, file);
    assert.doesNotMatch(src, /ExtensionPlaceholder|\baddSlot\(|算力槽位 0\d|扩展频道 0\d/, file);
  }
  for (const file of ['style.css', 'controls.css', 'cloud.css']) {
    const css = await readFile(new URL('../src/' + file, import.meta.url), 'utf8');
    assert.doesNotMatch(css, /\.extension-placeholder|\.slot-(?:card|bar|patch|mobile|mini|dash)\b|\.cloud-slot\b/, file);
  }
});

test('AgentCard returns its flex card directly for both idle and running agents', async () => {
  const { AgentCard, MicroAgentCard } = await import(await moduleUrl('UnitCards.tsx', {
    './Effects': dataModule('export function Card() {}'),
    './types': typesUrl,
    './agentDescription': await moduleUrl('agentDescription.ts'),
    'preact/jsx-runtime': jsx,
  }, source => {
    const tree = ts.createSourceFile('UnitCards.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    const cards = tree.statements.filter(node => ['AgentCard', 'MicroAgentCard'].includes(node.name?.text));
    return "import { t } from './i18n'; import { Card } from './Effects'; import { agentDisplay, probeLabel, spriteFamily } from './types'; import { agentDescription } from './agentDescription';\n"
      + "const cardId = (node, agent) => node.id + '/' + agent.id, useStore = select => select({ theme: {} }), useState = value => [value, () => {}], openCommander = () => {}, ProbeButton = () => {}, ArrowUpRight = () => {};\n"
      + cards.map(card => card.getText(tree)).join('\n');
  }));
  for (const active of [false, true]) {
    const node = { id: 'local', name: 'Local node', online: true };
    const agent = { id: 'codex', online: true, probe_status: 'ready' };
    const card = AgentCard({ node, agent, active, code: 'A.01', demo: false, simulated: false });
    assert.equal(card.type.name, 'Card');
    assert.equal(card.props.id, 'local/codex');
    assert.equal(card.props.active, active);
    assert.equal(card.props.status, active ? '工作中' : '已连通');
    assert.equal(card.props.sub, 'OpenAI · 代码执行终端');
    assert.equal(card.props.extra.props['aria-label'], '编辑描述');
    const hasProbe = n => Array.isArray(n) ? n.some(hasProbe) : n?.type?.name === 'ProbeButton' || !!n?.props && hasProbe(n.props.children);
    for (const Card of [AgentCard, MicroAgentCard]) {
      assert.equal(hasProbe(Card({ node, agent, active, code: 'A.01', demo: false, canProbe: true })), false);
      const unready = { ...agent, probe_status: 'error' };
      for (const [demo, canProbe, expected] of [[false, undefined, true], [false, false, false], [false, true, true], [true, true, false]]) {
        assert.equal(hasProbe(Card({ node, agent: unready, active, code: 'A.01', demo, canProbe })), expected);
      }
    }
    for (const [probe_status, label] of [['needs_login', '待登录'], ['error', '启动异常'],
      ['not_installed', '未安装'], ['unverified', '检测中']]) {
      assert.equal(AgentCard({ node, agent: { ...agent, probe_status }, active, code: 'A.01', demo: false }).props.status, label);
    }
  }
});

async function layoutDeclarations(files) {
  const css = postcss.parse((await Promise.all(files.map(f => readFile(new URL('../src/' + f, import.meta.url), 'utf8')))).join('\n'));
  return (selector, media) => {
    const declarations = {};
    css.walkRules(rule => {
      if (rule.selectors.some(s => s.replace(/,\s+/g, ',') === selector) && (!media || rule.parent.params === media))
        rule.walkDecls(({ prop, value }) => { declarations[prop] = value; });
    });
    return declarations;
  };
}

test('stacked idle remote strips keep intrinsic subtitle height above after-agent slots', async () => {
  const declarations = await layoutDeclarations(['style.css', 'controls.css', 'board.css']);
  assert.equal(declarations('.is-topology .unit.strip')['min-height'], 'max-content');
  assert.equal(declarations('.is-topology .device-col .unit.strip')['min-height'], undefined);
  assert.equal(declarations('.is-topology .topology')['min-height'], 'min-content');
  assert.equal(declarations('.is-topology .topology')['grid-template-rows'], 'minmax(min-content,1fr)');
  assert.equal(declarations('.is-topology main')['overflow-y'], 'auto');
  const board = await readFile(new URL('../src/DesktopBoard.tsx', import.meta.url), 'utf8');
  assert.match(board, /\{renderAgents\(node, side[\s\S]+\{afterSlots\.length > 0 && <>[\s\S]+position="after_agents"/);
  assert.match(board, /position="after_agents"/);
});

test('desktop topology keeps the remaining Patch Bay rows content-sized', async () => {
  const declarations = await layoutDeclarations(['style.css', 'controls.css']);
  assert.equal(declarations('.is-topology .device-col>:not(.unit)').flex, 'none');
  const stack = declarations('.relay .classic-tools');
  // Flex boxes follow the flattened layout tree, not the wrapper DOM child count.
  assert.equal(stack.display, 'flex');
  assert.equal(stack['flex-direction'], 'column');
  assert.equal(stack['overflow-y'], 'auto');
  assert.equal(stack['min-height'], '0');
  assert.equal(declarations('.app .relay .classic-tools .transit-node').flex, '1 0 auto');
  assert.equal(declarations('.extension-slot:is([data-slot=topology_node_card],[data-slot=topology_header_widget],[data-slot=patch_bay_item],[data-slot=commander_hero_widget],[data-slot=fleet_compute_card])').display, 'contents');
  const text = declarations('.relay .classic-tools .transit-node :is(strong,small)');
  assert.deepEqual(text, { 'white-space': 'nowrap', overflow: 'hidden', 'text-overflow': 'ellipsis' });
});

test('Commander labels engine and machine separately and highlights all three machine controls', async () => {
  const src = await readFile(new URL('../src/views/CommanderView.tsx', import.meta.url), 'utf8');
  const declarations = await layoutDeclarations(['ops.css']);
  assert.match(src, /cmd-switch-label[^>]*>\{t\('engine'\)\}</);
  assert.match(src, /cmd-switch-label[^>]*>\{t\('machine'\)\}</);
  assert.equal(i18n.t('engine'), '引擎');
  assert.equal(i18n.t('machine'), '机器');
  assert.match(src, /cmd-host-single" aria-current="true" data-online=/);
  assert.match(src, /roster\.length === 2 \? <SegmentedSwitch kind="host"/);
  assert.match(src, /cmd-pill-strip is-host[\s\S]*aria-pressed=\{row\.id === node\.id\}/);
  assert.match(src, /cmd-add-host[\s\S]*?roster\.length === 1 \? t\('connectDevice'\)/);
  assert.equal(i18n.t('connectDevice'), '接入设备');
  assert.equal(declarations('.cmd-host-switch')['--thumb'], 'var(--host-fill)');
  assert.equal(declarations('.cmd-host-single').background, 'var(--host-fill)');
  assert.equal(declarations('.cmd-pill-strip.is-host button[aria-pressed=true]').background, 'var(--host-fill)');
  assert.equal(declarations('.cmd-hero-copy :is(small,strong)')['text-overflow'], 'ellipsis');
});

test('narrow Commander keeps the add shortcut outside the shrinkable engine track', async () => {
  const src = await readFile(new URL('../src/views/CommanderView.tsx', import.meta.url), 'utf8');
  const declarations = await layoutDeclarations(['ops.css']);
  assert.equal(declarations('.cmd-switches')['grid-template-columns'], 'minmax(0,1fr)');
  const engine = declarations('.cmd-engine-switch');
  assert.equal(engine['min-width'], '0');
  assert.equal(engine['grid-auto-columns'], 'minmax(0,1fr)');
  assert.equal(declarations('.cmd-engine-switch button')['min-width'], '0');
  assert.equal(declarations('.cmd-engine-switch button', '(min-width:891px) and (max-width:1050px)')['padding-inline'], '5px');
  assert.deepEqual(declarations('.cmd-engine-switch button > span'), {
    'white-space': 'nowrap', overflow: 'hidden', 'text-overflow': 'ellipsis',
  });
  assert.match(src, /<SegmentedSwitch kind="engine"[\s\S]*?title=\{name\}[\s\S]*?<span>\{name\}<\/span>[\s\S]*?<\/SegmentedSwitch>/);
  assert.match(src, /<\/SegmentedSwitch> : <div class="cmd-pill-strip is-engine"[\s\S]*?<\/div>\}\s*\{mesh\?\.local_setup === true && !demo && <button type="button" class="cmd-slot-add"[^>]+onClick=\{onManage\}/);
  assert.equal(declarations('.cmd-slot-add').flex, 'none');
  assert.equal(declarations('.cmd-slot-add')['min-width'], '26px');
});

test('short desktop topology reduces the local card stack without changing taller layouts', async () => {
  const declarations = await layoutDeclarations(['style.css', 'controls.css']);
  const col = '.is-topology .device-col';
  const short = '(min-width:891px) and (max-height:760px)';
  assert.equal(declarations(col, '(min-width:891px)').gap, 'clamp(5px,.75vh,9px)');
  assert.equal(declarations('.unit.strip', '(min-width:891px) and (max-height:960px)')['min-height'], '54px');
  assert.equal(declarations(col, short).gap, '4px');
  assert.equal(declarations(col + ' .section-label', short)['margin-top'], '0');
  assert.equal(declarations(col + ' .unit.strip', short)['min-height'], undefined);
  assert.equal(declarations(col + ' .strip .unit-copy', short)['padding-block'], '3px');
});

test('probe state is scoped to node and adapter, aborts on unmount and ignores late results', async t => {
  const calls = [];
  let fiber;
  globalThis.__reviewProbe = {
    useState(initial) {
      const frame = fiber, i = frame.cursor++;
      frame.values[i] ??= initial;
      return [frame.values[i], value => { frame.values[i] = value; }];
    },
    useRef() {
      const i = fiber.cursor++;
      return fiber.values[i] ??= { current: undefined };
    },
    useLayoutEffect(effect) { fiber.effect ??= effect; },
    probeAgent(target, signal) {
      const call = { ...deferred(), target, signal };
      calls.push(call);
      return call.promise;
    },
    errorText: error => String(error),
    ScanLine: () => null,
  };
  t.after(() => { delete globalThis.__reviewProbe; });
  // Keep the actual keyed component and callbacks; the harness supplies only hooks and the API.
  const probeUrl = dataModule('export const probeAgent = globalThis.__reviewProbe.probeAgent;');
  const { ProbeButton } = await import(await moduleUrl('UnitCards.tsx', { 'preact/jsx-runtime': jsx, './types': typesUrl }, source => {
    const tree = ts.createSourceFile('UnitCards.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    return "import { t } from './i18n'; import { probeLabel } from './types';\n"
      + 'const {useState,useRef,useLayoutEffect,errorText,ScanLine}=globalThis.__reviewProbe;\n'
      + tree.statements.filter(node => ['ProbeButton', 'AgentProbe'].includes(node.name?.text)).map(node => node.getText(tree)).join('\n')
        .replace("'./views/setupApi'", JSON.stringify(probeUrl));
  }));
  function render(target) {
    const keyed = ProbeButton({ target });
    if (fiber?.key !== keyed.key) {
      fiber?.cleanup?.();
      fiber = { key: keyed.key, values: [] };
    }
    fiber.cursor = 0;
    const [button, status] = keyed.type(keyed.props).props.children;
    fiber.cleanup ??= fiber.effect?.();
    return { busy: button.props.disabled, status: status?.props?.children, click: button.props.onClick };
  }
  const a = { node: 'local', adapter: 'codex' };
  const b = { node: 'local', adapter: 'agy-acp' };
  const c = { node: 'peer', adapter: 'agy-acp' };
  render(a).click();
  assert.equal(render(a).busy, true);
  await runEffect();
  const switched = render(b);
  assert.equal(calls[0].signal.aborted, true);
  assert.equal(switched.busy, false);
  switched.click();
  calls[0].resolve({ probe_status: 'error', message: '启动失败' }); // Transport may complete despite abort.
  await runEffect();
  assert.equal(render(b).busy, true);
  assert.equal(render(b).status, undefined);
  calls[1].resolve({ probe_status: 'ready', latency_ms: 120 });
  await runEffect();
  assert.equal(render(b).status, '已连通 · 120ms');
  assert.equal(render(c).status, undefined);
  render(c).click();
  await runEffect();
  calls[2].reject(new DOMException('cancelled', 'AbortError'));
  await runEffect();
  assert.equal(render(c).busy, false);
  assert.equal(render(c).status, undefined);
  render(c).click();
  await runEffect();
  fiber.cleanup();
  assert.equal(calls[3].signal.aborted, true);
});

test('explicit node or adapter offline vetoes stale running observations, including graph edges', async t => {
  setLocation(t);
  const stateUrl = await moduleUrl('state.ts', {
    './api': apiUrl, './types': typesUrl,
  }, source => source + '\n// review: offline topology');
  const state = await import(stateUrl);
  const fixtureStateUrl = dataModule('export * from ' + JSON.stringify(stateUrl) +
    '; import { getState } from ' + JSON.stringify(stateUrl) + '; export const useStore = select => select(getState());');
  const hudUrl = dataModule('export const nodeRtt = ms => ms == null ? "—" : ms + " ms";');
  const topologyUrl = await moduleUrl('topologyData.ts', { './state': fixtureStateUrl, './hud': hudUrl });
  const { useTopology } = await import(topologyUrl);
  const { meshGraph } = await import(await moduleUrl('meshGraph.ts', {
    './state': fixtureStateUrl, './types': typesUrl, './topologyData': topologyUrl,
  }));
  let offline = false;
  const fixture = [
    { id: 'local', name: 'Workstation', online: true, adapters: [{ id: 'codex', online: true }, { id: 'agy-acp', online: true }] },
    { id: 'peer', name: 'Laptop', online: true, adapters: [{ id: 'codex', online: true }, { id: 'claude-code', online: true }] },
  ];
  t.mock.method(globalThis, 'fetch', async () => mesh(offline ? [
    { ...fixture[0], online: false },
    { ...fixture[1], adapters: [{ id: 'codex', online: false }, fixture[1].adapters[1]] },
  ] : fixture));
  await state.refreshMesh();
  const keys = ['local', 'peer'].map(node => ({ node, adapter: 'codex' }));
  for (const target of keys) state.observeThreadList(target, [{ id: 'thread', title: 'fixture', running: true }],
    state.eventVersion(), state.getState().epoch);
  assert.equal(useTopology().observedCount, 2);
  offline = true;
  await state.refreshMesh();
  for (const target of keys) assert.equal(state.observedRunning(state.getState(), state.threadKey(target, 'thread')), true);
  const data = useTopology();
  assert.equal(data.observedCount, 0);
  assert.equal(data.nodes.find(n => n.id === 'peer').adapters.find(a => a.id === 'codex').online, false);
  for (const node of data.nodes) assert.equal(data.running(node, node.adapters[0]), false);
  for (const mobile of [false, true]) {
    const graph = meshGraph(data, mobile);
    assert.equal(graph.edges.filter(edge => edge.live).length, 0);
    const offlineCard = state.threadKey(keys[1], '');
    assert.equal(graph.by[offlineCard], undefined);
    assert.ok(graph.edges.every(edge => edge.a !== offlineCard && edge.b !== offlineCard));
    if (mobile) assert.deepEqual(graph.nodes.filter(n => n.agent).map(n => n.label), ['Codex', 'Agy', 'Claude']);
    else assert.ok(graph.nodes.filter(n => n.host).every(n => n.y >= 155 && n.y <= 185));
  }
});

test('only operational routes lock the shell; Commander and its mobile alerts stack in bounded flex columns', async () => {
  const { shellMode } = await viewFunctions('App.tsx', ['shellMode']);
  assert.equal(shellMode('theme'), '');
  assert.equal(shellMode('ext/example/0'), '');
  assert.equal(shellMode('topology'), ' is-topology');
  assert.equal(shellMode('commander'), ' is-commander is-ops');
  assert.equal(shellMode('drop'), ' is-ops');
  const load = f => readFile(new URL('../src/' + f, import.meta.url), 'utf8');
  const [app, style, ops, controls, drop] = await Promise.all(['App.tsx', 'style.css', 'ops.css', 'controls.css', 'views/DropView.tsx'].map(load));
  assert.match(app, /class=\{'app' \+ shellMode\(tab\)/);
  const css = postcss.parse([style, ops, controls].join('\n'));
  const property = (selector, prop) => {
    let value;
    css.walkRules(rule => {
      if (rule.selectors.includes(selector)) rule.walkDecls(prop, decl => { value = decl.value; });
    });
    return value;
  };
  assert.doesNotMatch(style, /main>:not\(\.commander\)/);
  for (const [prop, value] of Object.entries({ flex: '1', 'min-height': '0', display: 'flex', 'flex-direction': 'column' })) {
    assert.equal(property('.commander-page', prop), value);
  }
  assert.equal(property('.app.is-mobile.is-commander main', 'display'), 'flex');
  assert.equal(property('.app.is-mobile.is-commander main', 'flex-direction'), 'column');
  assert.equal(property('.is-topology main', 'overflow-y'), 'auto');
  assert.equal(property('.cmd-chat-title', 'text-overflow'), 'ellipsis');
  assert.equal(property('.cmd-dock .compose-actions button', 'white-space'), 'nowrap');
  assert.equal(property('.job-stack', 'overflow'), 'auto');
  assert.match(drop, /class="job-stack stack"[\s\S]*?\{jobs\.map/);
  assert.match(drop, /class="dash-cut" viewBox="0 0 100 100" preserveAspectRatio="none"/);
});

let productionBuild;
async function builtUI() {
  const { build } = await import('vite');
  const result = await (productionBuild ??= build({
    root: fileURLToPath(new URL('..', import.meta.url)),
    configLoader: 'runner',
    logLevel: 'silent',
    build: { write: false },
  }));
  const output = new Map(result.output.map(asset => [asset.fileName, asset.type === 'chunk' ? asset.code : asset.source]));
  const manifest = JSON.parse(output.get('.vite/manifest.json'));
  return { result, output, manifest };
}

test('desktop and mobile landing module graphs stay under the gzip budget without loading portrait ripples', async t => {
  const { result, output, manifest } = await builtUI();
  const entry = [...output.get('index.html').matchAll(/(?:src|href)="\/([^"]+\.(?:js|css))"/g)].map(match => match[1]);
  assert.ok(entry.some(file => file.endsWith('.js')) && entry.some(file => file.endsWith('.css')));
  const topology = 'src/views/TopologyView.tsx', board = 'src/DesktopBoard.tsx', cloud = 'src/DesktopCloud.tsx', mobileHome = 'src/MobileHome.tsx';
  assert.match(manifest[topology]?.file, /^assets\/TopologyView[-.]/);
  assert.ok(manifest['src/rippleCore.js']?.isDynamicEntry);
  function landing(routes) {
    const files = new Set(entry), visited = new Set();
    function visit(key) {
      if (visited.has(key)) return;
      visited.add(key);
      const chunk = manifest[key];
      assert.ok(chunk, key);
      for (const file of [chunk.file, ...(chunk.css ?? [])]) files.add(file);
      for (const key of chunk.imports ?? []) visit(key);
    }
    visit('index.html');
    visit(topology);
    routes.forEach(visit);
    return files;
  }
  const topbar = result.output.find(chunk => chunk.type === 'chunk' &&
    Object.keys(chunk.modules).some(id => id.endsWith('/src/views/TopbarTools.tsx')));
  assert.ok(topbar && landing([]).has(topbar.fileName), 'count the always-mounted top bar');
  const deferredChunks = result.output.filter(chunk => chunk.type === 'chunk' &&
    Object.keys(chunk.modules).some(id => /\/preact\/compat\/|\/src\/openIcons\.tsx$/.test(id.replaceAll('\\', '/'))));
  const dictionaries = Object.keys(manifest).filter(key => key.startsWith('src/i18n/'));
  for (const scope of ['shell', 'board', 'mesh', 'shared', 'commander', 'drop', 'settings', 'modals']) {
    for (const locale of ['en', 'zh-CN']) {
      const key = `src/i18n/${scope}/${locale}.ts`;
      assert.ok(manifest[key]?.isDynamicEntry, key + ' must stay lazy');
    }
  }
  const zh = 'src/i18n/zh-CN.ts';
  assert.ok(manifest[zh]?.isDynamicEntry, 'Chinese core must stay lazy');
  for (const locale of ['en', 'zh-CN']) {
    for (const [name, view, scope] of [
      ['Desktop Entry+TopologyView+DesktopBoard', board, 'board'],
      ['Desktop Cloud Entry+TopologyView+DesktopCloud+meshGraph', cloud, 'mesh'],
      ['Mobile Entry+TopologyView+MobileHome+meshGraph', mobileHome, 'mesh'],
    ]) {
      const strings = [`src/i18n/shell/${locale}.ts`, `src/i18n/${scope}/${locale}.ts`];
      if (locale === 'zh-CN') strings.push(zh);
      const files = landing([view, ...strings]);
      for (const chunk of deferredChunks) {
        assert.ok(!files.has(chunk.fileName), `${locale} ${name} must not load preact/compat or deferred icons: ${chunk.fileName}`);
      }
      assert.equal([...files].some(file => file.endsWith('.css') && output.get(file).includes('.mobile-patch-grid')),
        view === mobileHome, 'only the mobile landing should load the mobile patch bay');
      for (const key of dictionaries) assert.equal(files.has(manifest[key].file), strings.includes(key), key);
      if (scope === 'mesh') assert.ok([...files].some(file => /^assets\/meshGraph[-.]/.test(file)), 'count the shared graph dependency');
      for (const file of files) assert.doesNotMatch(file, /(?:rippleCore|ops|replyReader|replyText|setupApi|ThemeView|PairModal|QrModal)-/);
      const bytes = [...files].reduce((sum, file) => sum + gzipSync(output.get(file), { level: 6 }).length, 0);
      t.diagnostic(locale + ' ' + name + ' gzip (level 6): ' + bytes + ' bytes');
      if (bytes >= 61_440) {
        t.diagnostic(`WARN: ${locale} ${name}: ${bytes} gzip bytes; soft target < 61,440; hard budget < 76,800`);
      }
      assert.ok(bytes < 76_800, `${locale} ${name}: ${bytes} gzip bytes must be < 76,800`);
    }
  }
});
