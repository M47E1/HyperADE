import assert from 'node:assert/strict';
import test from 'node:test';
import { apiUrl, i18n, moduleUrl, routeApiUrl } from './load.mjs';

const { formatUsageCapsule } = await import(await moduleUrl('commanderOpsApi.ts', {
  './api': apiUrl,
  './routeApi': routeApiUrl,
}));

const base = {
  turns_with_metrics: 1,
  has_tokens: false,
  has_input_tokens: false,
  has_output_tokens: false,
  total_input_tokens: 0,
  total_output_tokens: 0,
  total_duration_ms: 0,
  total_files_changed: 0,
  last_model: null,
  last_effort: null,
};

test('formatUsageCapsule renders N/A, single-sided tokens, and full counts in en and zh-CN', async t => {
  t.after(() => i18n.setLocale('en'));

  await i18n.setLocale('en');
  assert.equal(formatUsageCapsule(base), 'Tokens N/A');
  assert.equal(formatUsageCapsule({ ...base, total_duration_ms: 1500 }), 'Tokens N/A · 1.5s');
  assert.equal(
    formatUsageCapsule({ ...base, has_tokens: true, has_input_tokens: false, has_output_tokens: true, total_output_tokens: 120 }),
    'N/A / 120 tok',
  );
  assert.equal(
    formatUsageCapsule({ ...base, has_tokens: true, has_input_tokens: false, has_output_tokens: true, total_output_tokens: 0 }),
    'N/A / 0 tok',
  );
  assert.equal(
    formatUsageCapsule({ ...base, has_tokens: true, has_input_tokens: true, has_output_tokens: false, total_input_tokens: 1500, total_duration_ms: 500 }),
    '1.5k / N/A tok · 500ms',
  );
  assert.equal(
    formatUsageCapsule({ ...base, has_tokens: true, has_input_tokens: true, has_output_tokens: true, total_input_tokens: 1200, total_output_tokens: 12, total_duration_ms: 1500 }),
    '1.2k/12 tok · 1.5s',
  );
  assert.equal(
    formatUsageCapsule({ ...base, has_tokens: true, has_input_tokens: false, has_output_tokens: false }),
    'Tokens N/A',
  );
  // Backwards-compatible legacy summary without has_input_tokens / has_output_tokens
  assert.equal(
    formatUsageCapsule({ has_tokens: true, total_input_tokens: 400, total_output_tokens: 50, total_duration_ms: 0 }),
    '400/50 tok',
  );

  await i18n.setLocale('zh-CN');
  assert.equal(formatUsageCapsule(base), '词元 N/A');
  assert.equal(
    formatUsageCapsule({ ...base, has_tokens: true, has_input_tokens: false, has_output_tokens: true, total_output_tokens: 120 }),
    'N/A / 120 词元',
  );
  assert.equal(
    formatUsageCapsule({ ...base, has_tokens: true, has_input_tokens: true, has_output_tokens: false, total_input_tokens: 1500 }),
    '1.5k / N/A 词元',
  );
  assert.equal(
    formatUsageCapsule({ ...base, has_tokens: true, has_input_tokens: true, has_output_tokens: true, total_input_tokens: 1200, total_output_tokens: 12 }),
    '1.2k/12 词元',
  );
});
