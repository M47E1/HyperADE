import test from 'node:test';
import assert from 'node:assert/strict';
import { setImmediate as flush } from 'node:timers/promises';
import { mount } from '../../../modules/info-feed/ui/index.js';

class Element extends EventTarget {
  children = [];
  dataset = {};
  static styled = true;
  get scrollTop() { return this.top || 0; }
  set scrollTop(value) { this.top = Element.styled ? value : 0; }
  clientHeight = 100;
  offsetHeight = 40;
  append(...nodes) {
    for (const node of nodes) {
      node.offsetTop = this.children.length * node.offsetHeight;
      this.children.push(node);
    }
  }
  replaceChildren(...nodes) {
    this.scrollTop = 0;
    this.children = [];
    this.append(...nodes);
  }
  find(cls) {
    if (this.className?.split(' ').includes(cls)) return this;
    for (const child of this.children) {
      const found = child.find(cls);
      if (found) return found;
    }
  }
  click() { this.dispatchEvent(new Event('click')); }
}

globalThis.document = { createElement: () => new Element() };
const page = (first = 1) => ({
  configured: true, unread: 10,
  items: Array.from({ length: 10 }, (_, i) => ({ id: first + i, title: String(first + i) })),
});

test('refresh anchors the visible row; stale reads and disposed mutations cannot replace the restored view', async t => {
  const root = new Element();
  const initial = Promise.withResolvers();
  const pending = Promise.withResolvers();
  let badges = 0;
  const dispose = mount('nav_tab', root, {
    fetchExt: path => ({ items: initial.promise, refresh: page(0), read: pending.promise })[path],
    notifyBadges: () => badges++,
  });
  const list = root.find('hm-feed-list');
  const refresh = root.find('hm-feed-btn-primary');
  refresh.click();
  await flush();
  initial.resolve(page(10));
  await flush();
  assert.equal(list.children[0].dataset.id, '0');
  list.scrollTop = 87;
  root.find('hm-feed-hint').open = true;
  list.children[3].find('hm-feed-mark').click();
  await flush();
  dispose();

  const next = Promise.withResolvers();
  const close = mount('nav_tab', root, { fetchExt: () => next.promise });
  const restored = root.find('hm-feed-list');
  assert.equal(restored.scrollTop, 87);
  assert.equal(restored.children[2].dataset.id, '2');
  assert.equal(root.find('hm-feed-hint').open, true);
  pending.resolve();
  next.resolve(page(-1));
  await flush();
  assert.equal(restored.scrollTop, 127);
  assert.equal(restored.children[3].dataset.id, '2');
  assert.equal(badges, 1);
  close();

  // Simulate a cold stylesheet: the list cannot accept scrollTop until layout.
  let onLayout;
  Element.styled = false;
  globalThis.ResizeObserver = class {
    constructor(fn) { onLayout = fn; }
    observe() {}
    disconnect() { onLayout = null; }
  };
  globalThis.getComputedStyle = () => ({ overflowY: Element.styled ? 'auto' : 'visible' });
  t.after(() => {
    Element.styled = true;
    delete globalThis.ResizeObserver;
    delete globalThis.getComputedStyle;
  });
  const finish = mount('nav_tab', root, { fetchExt: () => page(-1) });
  await flush();
  onLayout();
  assert.equal(root.find('hm-feed-list').scrollTop, 0);
  Element.styled = true;
  onLayout();
  assert.equal(root.find('hm-feed-list').scrollTop, 127);
  assert.equal(onLayout, null);
  finish();
});

test('read mutations stay serialized and the final readback and manual refresh preserve scroll', async () => {
  const root = new Element();
  const first = Promise.withResolvers();
  const calls = [];
  let badges = 0;
  const close = mount('nav_tab', root, {
    fetchExt(path, init) {
      if (path === 'read') {
        calls.push(JSON.parse(init.body).id);
        return first.promise;
      }
      return path === 'refresh' ? page(0) : page();
    },
    notifyBadges: () => badges++,
  });
  await flush();
  const list = root.find('hm-feed-list');
  list.scrollTop = 173;
  for (const card of list.children.slice(4, 6)) card.find('hm-feed-mark').click();
  await flush();
  assert.deepEqual(calls, [5]);
  first.resolve();
  await flush();
  assert.deepEqual(calls, [5, 6]);
  assert.equal(list.scrollTop, 173);
  assert.equal(badges, 1);
  root.find('hm-feed-btn-primary').click();
  await flush();
  assert.equal(list.scrollTop, 213);
  assert.equal(badges, 2);
  close();
});
