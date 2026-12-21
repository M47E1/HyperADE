import assert from 'node:assert/strict';
import test from 'node:test';
import { readFile } from 'node:fs/promises';
import { moduleUrl } from './load.mjs';

test('automatic checks are off until opted in and fail closed when storage is blocked', async t => {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'localStorage', original);
    else delete globalThis.localStorage;
  });
  const data = new Map();
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: name => data.get(name), setItem: (name, value) => data.set(name, value),
  } });
  const { autoCheckUpdates, saveAutoCheckUpdates } = await import(await moduleUrl('updatePreferences.ts'));
  assert.equal(autoCheckUpdates(), false);
  assert.equal(saveAutoCheckUpdates(true), true);
  assert.equal(autoCheckUpdates(), true);
  assert.equal(saveAutoCheckUpdates(false), true);
  assert.equal(autoCheckUpdates(), false);
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, get() { throw new Error(); } });
  assert.equal(autoCheckUpdates(), false);
  assert.equal(saveAutoCheckUpdates(true), false);
});

test('update UI keeps release text inert and sends only a version to the native bridge', async () => {
  const read = name => readFile(new URL('../src/views/' + name, import.meta.url), 'utf8');
  const modal = await read('UpdateModal.tsx');
  assert.match(modal, /\{info\.release_notes\}/);
  assert.doesNotMatch(modal, /dangerouslySetInnerHTML|artifact_path|expected_sha256/);
  assert.match(modal, /post\('apply_update:' \+ info\?\.latest_version\)/);
  assert.match(modal, /native && update && !!info\.asset/);
  assert.match(modal, /source_dirty/);
  assert.match(modal, /setTimeout\(\(\) => stop\(t\('updateTimeout'\)\), 22_000\)/);
  const toolbar = await read('TopbarTools.tsx');
  assert.match(toolbar, /mesh\?\.can_check_update === true/);
  assert.match(toolbar, /if \(autoCheckUpdates\(\)\) void check\(\)/);
  assert.doesNotMatch(await read('update.css'), /border-(?:left|inline-start)/);
  assert.doesNotMatch(await read('updateModal.css'), /border-(?:left|inline-start)/);
});
