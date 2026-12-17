import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import test from 'node:test';
import { apiUrl, moduleUrl, scopeUrls } from './load.mjs';

const code = source => 'data:text/javascript,' + encodeURIComponent(source);
const dropApiUrl = await moduleUrl('dropApi.ts', { './api': apiUrl });
const api = await import(dropApiUrl);
const entry = 'https://example.test:8443';
const node = 'desk/remote';
const id = 'ab'.repeat(16);
const outbox = '/api/nodes/desk%2Fremote/drop/outbox';
const path = `/api/nodes/desk%2Fremote/drop/download/${id}`;
const expires_at = Date.now() / 1000 + 86400;
const item = { share_id: id, name: 'copy.txt', source: 'drop', mime: 'text/plain', size: 5, created_at: 1, expires_at, previewable: true };
const clip = { id: 'clip+01', text: 'notes\nhttps://example.test/', target_node: node, created_at: 1, expires_at };

const hooks = code(`
  let active;
  export function createHarness() {
    const slots = [];
    return {
      render(component) {
        const effects = [];
        active = { slots, effects, cursor: 0 };
        const value = component();
        active = undefined;
        for (const run of effects) run();
        return value;
      },
      dispose() { for (const slot of slots) slot.cleanup?.(); },
    };
  }
  export function useState(initial) {
    const { slots, cursor } = active;
    active.cursor++;
    const slot = slots[cursor] ??= { value: typeof initial === 'function' ? initial() : initial };
    return [slot.value, update => { slot.value = typeof update === 'function' ? update(slot.value) : update; }];
  }
  export function useEffect(effect, deps) {
    const { slots, cursor, effects } = active;
    active.cursor++;
    const slot = slots[cursor] ??= {};
    if (slot.deps?.length === deps.length && deps.every((value, i) => Object.is(slot.deps[i], value))) return;
    effects.push(() => { slot.cleanup?.(); slot.deps = deps; slot.cleanup = effect(); });
  }
`);
const { createHarness } = await import(hooks);
const { DropClips, DropOutbox, useDropShares } = await import(await moduleUrl('views/DropExchange.tsx', {
  'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'), 'preact/compat': import.meta.resolve('preact/compat'),
  'preact/hooks': hooks, '../dropApi': dropApiUrl, '../i18n': code('export const useLocale = () => "en";'),
  '../ui': code('export const Notice = ({ children }) => children;'),
  '../state': code(`export const beginWrite = () => () => {}; export const getState = () => ({ dropNode: ${JSON.stringify(node)} });`),
  './DropShareQrModal': code('export default () => null;'),
}));
const propsOf = (vnode, tag) => Array.isArray(vnode) ? vnode.flatMap(child => propsOf(child, tag))
  : !vnode?.props ? [] : [...(vnode.type === tag ? [vnode.props] : []), ...propsOf(vnode.props.children, tag)];
const renderedText = vnode => Array.isArray(vnode) ? vnode.map(renderedText).join(' ')
  : typeof vnode === 'string' ? vnode : vnode?.props ? renderedText(vnode.props.children) : '';
const settle = () => new Promise(resolve => setImmediate(resolve));
function useClips(t) {
  const harness = createHarness();
  t.after(harness.dispose);
  const render = (demo = false) => harness.render(() => DropClips({ epoch: 1, demo, switching: false }));
  const toggle = open => render().props.onToggle({ currentTarget: { open } });
  toggle(true);
  function input(value) {
    const { onInput, oninput } = propsOf(render(), 'textarea')[0];
    (onInput ?? oninput)({ currentTarget: { value } });
    return render();
  }
  return { render, toggle, input };
}

function mockApi(t, handler) {
  const saved = Object.getOwnPropertyDescriptor(globalThis, 'location');
  Object.defineProperty(globalThis, 'location', { configurable: true, value: {
    origin: entry, href: entry + '/?ticket=synthetic-ticket&nonce=synthetic-nonce#session-secret',
  } });
  t.after(() => saved ? Object.defineProperty(globalThis, 'location', saved) : delete globalThis.location);
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    const body = init.headers.get('Content-Type') === 'application/json' ? JSON.parse(init.body) : init.body;
    calls.push([init.method ?? 'GET', url, body]);
    assert.equal(init.credentials, 'same-origin');
    const result = await handler(url, init);
    return result instanceof Response ? result : Response.json(result);
  });
  return calls;
}

test('outbox uses contract methods and builds a credential-free native download URL', async t => {
  const calls = mockApi(t, (_url, init) => init.method === 'DELETE' ? new Response(null, { status: 204 })
    : init.method === 'POST' ? Response.json(item, { status: 201 }) : { items: [item] });
  assert.deepEqual(await api.readDropOutbox(node), { items: [item] });
  assert.deepEqual(await api.shareDropFile(node, { source: 'drop', name: item.name }), item);
  await api.shareDropFile(node, { source: 'outbox', name: item.name, ttl_seconds: 3600 });
  await api.revokeDropShare(node, id);
  assert.equal(api.dropDownloadPath(node, id), path);
  assert.equal(api.dropDownloadUrl(node, id), entry + path);
  const url = new URL(api.dropDownloadUrl(node, id + '?#'));
  assert.equal(url.origin, entry);
  assert.equal(url.pathname, path + '%3F%23');
  assert.equal(url.search + url.hash + url.username + url.password, '');
  assert.doesNotMatch(url.href, /ticket|nonce|session|secret/i);
  assert.throws(() => api.dropDownloadPath(node, '..'));
  assert.deepEqual(calls, [['GET', outbox, undefined], ['POST', outbox + '/share', { source: 'drop', name: item.name }],
    ['POST', outbox + '/share', { source: 'outbox', name: item.name, ttl_seconds: 3600 }],
    ['DELETE', outbox + '/' + id, undefined]]);
});

test('clips list, add, and delete; byte cap is UTF-8 and checked before fetch', async t => {
  const calls = mockApi(t, (_url, init) => init.method === 'DELETE' ? new Response(null, { status: 204 })
    : init.method === 'POST' ? Response.json(clip, { status: 201 }) : { items: [clip] });
  const endpoint = '/api/drop/clips';
  const exact = '🧪'.repeat(api.MAX_CLIP_BYTES / 4);
  assert.equal(api.clipBytes(exact), 65536);
  assert.deepEqual(await api.readDropClips(), { items: [clip] });
  assert.deepEqual(await api.addDropClip({ text: clip.text, target_node: node }), clip);
  await api.addDropClip({ text: exact });
  await assert.rejects(api.addDropClip({ text: exact + 'x' }), /64 KiB/);
  await assert.rejects(api.addDropClip({ text: ' \n' }), /64 KiB/);
  await api.deleteDropClip(clip.id);
  assert.deepEqual(calls, [['GET', endpoint, undefined], ['POST', endpoint, { text: clip.text, target_node: node }],
    ['POST', endpoint, { text: exact }], ['DELETE', endpoint + '/clip%2B01', undefined]]);
});

test('auto-share uses the final filename, preserves the receipt after share failure, and never shares in demo', async t => {
  const originalAny = Object.getOwnPropertyDescriptor(AbortSignal, 'any');
  Object.defineProperty(AbortSignal, 'any', { configurable: true, value: undefined });
  t.after(() => Object.defineProperty(AbortSignal, 'any', originalAny));
  const stateUrl = code(`
    const state = { epoch: 1, demo: false };
    export const getState = () => state;
    export const subscribeState = () => {};
    export let settle;
    export const beginWrite = () => () => settle();
    export const waitForUpload = () => new Promise(resolve => settle = resolve);
  `);
  const state = await import(stateUrl);
  const queue = await import(await moduleUrl('drop.ts', { './dropApi': dropApiUrl, './api': apiUrl, './state': stateUrl }));
  const file = new File(['abcde'], 'original.txt');
  const receipt = { ok: true, node_id: node, name: 'original.txt', saved_name: 'copy.txt', size: 5, saved_at: 1 };
  const calls = mockApi(t, url => {
    if (url.endsWith('/init')) return { session_id: id, node_id: node, size: 5, name: file.name, chunk_size: 8 };
    if (url.endsWith('/chunk')) return { ok: true, session_id: id, size: 5, received: 5 };
    if (url.endsWith('/finish')) return receipt;
    assert.equal(url, outbox + '/share');
    return new Response(null, { status: 503 });
  });
  const first = state.waitForUpload();
  queue.enqueue(node, node, [file], 1, true);
  await first;
  assert.deepEqual(calls.at(-1), ['POST', outbox + '/share', { source: 'drop', name: receipt.saved_name }]);
  const row = queue.getQueue()[0];
  assert.equal(row.stage, 'done');
  assert.deepEqual(row.receipt, receipt);
  assert.equal(row.shareState, 'failed');
  state.getState().demo = true;
  const second = state.waitForUpload();
  queue.enqueue(node, node, [file], 1, true);
  await second;
  assert.equal(queue.getQueue()[1].stage, 'done');
  assert.equal(calls.filter(([, url]) => url.endsWith('/outbox/share')).length, 1);
});

test('demo disables new writes; copy and native downloads remain available', async t => {
  assert.deepEqual(api.dropWriteAvailability(true, false, true), { clips: false, outbox: false });
  assert.deepEqual(api.dropWriteAvailability(false, true, true), { clips: false, outbox: false });
  assert.deepEqual(api.dropWriteAvailability(false, false, false), { clips: true, outbox: false });
  assert.deepEqual(api.dropWriteAvailability(false, false, true), { clips: true, outbox: true });

  mockApi(t, () => ({ items: [clip] }));
  const relay = useClips(t);
  relay.input('draft');
  await settle();
  assert.equal(propsOf(relay.render(true), 'textarea')[0].disabled, true);
  assert.deepEqual(propsOf(relay.render(true), 'button').map(p => [p.children, Boolean(p.disabled)]),
    [['Send clip', true], ['Copy', false], ['Delete', true]]);
  assert.deepEqual(propsOf(relay.render(), 'button').map(p => [p.children, Boolean(p.disabled)]),
    [['Send clip', false], ['Copy', false], ['Delete', false]]);
  const harness = createHarness();
  t.after(harness.dispose);
  const demoOutbox = harness.render(() => DropOutbox({
    node, shares: { items: [item], writable: false }, online: true, demo: true, query: '', formatSize: String,
  }));
  const [download] = propsOf(demoOutbox, 'a');
  assert.equal(download.href, path);
  assert.equal(download.download, item.name);
  assert.deepEqual(propsOf(demoOutbox, 'button').map(p => [p.children, Boolean(p.disabled)]),
    [['QR Code', false], ['Push to Phone', true], ['Revoke', true]]);
});

test('relay keeps the entire input and blocks oversized ASCII and multibyte pastes', async t => {
  const calls = mockApi(t, () => ({ items: [] }));
  const relay = useClips(t);
  relay.render();
  await settle();
  assert.equal(Object.hasOwn(propsOf(relay.render(), 'textarea')[0], 'maxLength'), false);
  for (const pasted of ['x'.repeat(65_537), '🧪'.repeat(16_385)]) {
    const view = relay.input(pasted);
    const [textarea] = propsOf(view, 'textarea');
    assert.equal(textarea.value, pasted);
    assert.equal(textarea['aria-invalid'], true);
    assert.equal(propsOf(view, 'button').find(button => button.type === 'submit').disabled, true);
    assert.match(renderedText(view), /Enter text up to 64 KiB in UTF-8/);
    propsOf(view, 'form')[0].onSubmit({ preventDefault() {} });
  }
  await settle();
  assert.deepEqual(calls, [['GET', '/api/drop/clips', undefined]]);
});

test('clip timer prunes the earliest item and a stale Copy click cannot copy at expiry', async t => {
  const now = 1_800_000_000_000;
  t.mock.timers.enable({ apis: ['Date', 'setTimeout'], now });
  const first = { ...clip, id: 'first', text: 'first clip', expires_at: now / 1000 + 1 };
  const second = { ...clip, id: 'second', text: 'second clip', expires_at: now / 1000 + 5 };
  mockApi(t, () => ({ items: [first, second] }));
  const clipboard = t.mock.fn(async () => {});
  const navigator = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: { clipboard: { writeText: clipboard } } });
  t.after(() => Object.defineProperty(globalThis, 'navigator', navigator));
  const relay = useClips(t);
  relay.render();
  await settle();
  let view = relay.render();
  const [staleCopy] = propsOf(view, 'button').filter(button => button.children === 'Copy');
  staleCopy.onClick();
  assert.equal(clipboard.mock.callCount(), 1);
  assert.equal(clipboard.mock.calls[0].arguments[0], first.text);
  t.mock.timers.tick(1_000);
  // Move the clock back without running timers: a render-only filter could not
  // hide the first item here. The expiry callback must have removed it.
  t.mock.timers.setTime(now);
  view = relay.render();
  assert.deepEqual(propsOf(view, 'pre').map(p => p.children), [second.text]);
  t.mock.timers.setTime(now + 1_000);
  staleCopy.onClick();
  assert.equal(clipboard.mock.callCount(), 1);
  t.mock.timers.tick(4_000);
  assert.deepEqual(propsOf(relay.render(), 'pre'), []);
  assert.match(renderedText(relay.render()), /No unexpired clips/);
});

for (const status of [404, 501, 503, 'network']) {
  test(`clip and outbox reads handle ${status} and recover on refresh`, async t => {
    const originalAny = Object.getOwnPropertyDescriptor(AbortSignal, 'any');
    Object.defineProperty(AbortSignal, 'any', { configurable: true, value: undefined });
    t.after(() => Object.defineProperty(AbortSignal, 'any', originalAny));
    let failure;
    const calls = mockApi(t, (url, init) => {
      assert.ok(init.signal instanceof AbortSignal);
      if (failure === 'network') throw new TypeError('offline');
      if (failure) return new Response(null, { status: failure });
      return { items: [url === outbox ? item : clip] };
    });
    const relay = useClips(t);
    const sharesHarness = createHarness();
    const outboxHarness = createHarness();
    t.after(sharesHarness.dispose);
    t.after(outboxHarness.dispose);
    let refresh = 0;
    const readShares = () => sharesHarness.render(() => useDropShares(node, 1, true, false, false, refresh, 0));
    const renderOutbox = shares => outboxHarness.render(() => DropOutbox({
      node, shares, online: true, demo: false, query: '', formatSize: String,
    }));
    relay.input('draft');
    readShares();
    await settle();
    assert.equal(readShares().writable, true);
    assert.equal(propsOf(relay.render(), 'button').find(button => button.type === 'submit').disabled, false);

    failure = status;
    relay.toggle(false); relay.toggle(true); relay.render();
    refresh++; readShares();
    await settle();
    const unsupported = status === 404 || status === 501;
    const shares = readShares();
    assert.equal(shares.unsupported, unsupported);
    assert.equal(shares.failed, !unsupported);
    assert.equal(shares.writable, false);
    assert.match(renderedText(renderOutbox(shares)), unsupported ? /does not support Shared Outbox/ : /Shared Outbox is unavailable/);
    const failedClips = relay.render();
    assert.match(renderedText(failedClips), unsupported ? /does not support text and link relay/ : /Could not load recent clips/);
    assert.equal(propsOf(failedClips, 'button').find(button => button.type === 'submit').disabled, unsupported);
    await shares.share(item.name);
    await shares.revoke(item.share_id);
    if (unsupported) {
      assert.deepEqual(propsOf(renderOutbox(shares), 'a'), []);
      assert.deepEqual(propsOf(failedClips, 'pre'), []);
      propsOf(failedClips, 'form')[0].onSubmit({ preventDefault() {} });
    }
    assert.ok(calls.every(([method]) => method === 'GET'));

    failure = undefined;
    relay.toggle(false); relay.toggle(true); relay.render();
    refresh++; readShares();
    await settle();
    assert.equal(readShares().writable, true);
    assert.equal(propsOf(relay.render(), 'button').find(button => button.type === 'submit').disabled, false);
  });
}

test('Drop scope has exact English and Chinese keys and interpolation variables', async () => {
  const en = (await import(scopeUrls.drop.english)).default;
  const zh = (await import(scopeUrls.drop.chinese)).zhCN;
  assert.deepEqual(Object.keys(en).sort(), Object.keys(zh).sort());
  const vars = text => [...text.matchAll(/\{(\w+)\}/g)].map(m => m[1]).sort();
  for (const key of Object.keys(en)) assert.deepEqual(vars(en[key]), vars(zh[key]), key);
});

test('QR matrices match the existing Python encoder across single and multiple ECC blocks and version bands', async () => {
  const { dropQrMatrix } = await import(await moduleUrl('dropQr.ts'));
  const suffix = '/api/nodes/desk/drop/download/' + id;
  // Fixtures from hyperade_qr.encode_matrix, level M with public URL version range.
  for (const [value, width, digest] of [
    ['a', 21, '20c5121183b26a4b1c7b088fc94a60ac955699662e7d591e3e791a5456f6c87e'],
    ['https://example.test' + suffix, 37, 'a241f508cba5b1bd8dcb0327caa9cbd26ae15983c2e8969c171b111f8f0418b2'],
    ['https://' + 'x'.repeat(200) + '.test' + suffix, 65, '77cf215149940b40574f889e1066b990eeab712e3fb6933c1425e1f98d031fdc'],
    ['x'.repeat(504), 85, '98ff769e9a076bb38b07f50882feaacce224dadbff97cc6f145c897ef5af6c8d'],
  ]) {
    const matrix = dropQrMatrix(value);
    assert.equal(matrix.length, width);
    assert.equal(createHash('sha256').update(Buffer.from(matrix.flat())).digest('hex'), digest);
  }
  assert.equal(dropQrMatrix('x'.repeat(505)), undefined);
});
