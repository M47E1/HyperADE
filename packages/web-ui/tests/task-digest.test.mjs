import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { apiUrl, i18n, moduleUrl } from './load.mjs';

test('task digest loads only in the live usage dialog and renders three read-only sections', async () => {
  const read = name => readFile(new URL('../src/views/' + name + '.tsx', import.meta.url), 'utf8');
  const badge = await read('UsageBadge'), source = await read('TaskDigest');
  assert.match(badge, /lazy\(\(\) => withScope\('modals', import\('\.\/TaskDigest'\)/);
  assert.match(badge, /!state\.demo && !state\.mesh\?\.demo_mode && !state\.switching/);
  assert.match(badge, /open && <Modal[\s\S]*live && <Suspense[\s\S]*<TaskDigest/);
  assert.match(source, /apiFetch<Digest>\('\/api\/tasks\/digest', \{ signal: abort\.signal \}\)/);
  assert.match(source, /generated_at: number/);
  assert.doesNotMatch(badge + source, /innerHTML|border-(?:left|inline-start)|borderLeft|borderInlineStart|inset\s+\d+px\s+0/i);
  const { DigestSections } = await import(await moduleUrl('views/TaskDigest.tsx', {
    'preact/jsx-runtime': import.meta.resolve('preact/jsx-runtime'),
    'preact/hooks': import.meta.resolve('preact/hooks'), '../api': apiUrl,
  }));
  await i18n.setLocale('en');
  const task = { node_id: 'local', adapter_id: 'codex', thread_id: 'fallback', updated_at: 1 };
  const digest = {
    generated_at: 2, progress: [{ ...task, id: 1, title: '<b>Done</b>', state: 'DONE' }],
    stuck: [{ ...task, id: 2, title: 'N/A', state: 'RUNNING' }], waiting: [],
  };
  const [, sections] = DigestSections({ digest }).props.children;
  assert.deepEqual(sections.map(s => s.key), ['progress', 'stuck', 'waiting']);
  const items = section => section.props.children[1].props.children;
  assert.equal(items(sections[0])[0].props.children[0], '<b>Done</b>');
  assert.equal(items(sections[1])[0].props.children[0], 'fallback');
  assert.equal(items(sections[2]), i18n.t('digestEmpty'));
});
