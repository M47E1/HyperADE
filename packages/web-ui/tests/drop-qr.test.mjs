import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import test from 'node:test';
import { dropQr } from '../src/dropQr.ts';

test('SVG runs reproduce level M QR matrices, including four quiet modules on each side', () => {
  // Reference: packages/qr-svg encode_matrix at v6, v8 and v15 with mask 0.
  for (const [count, size, expected] of [
    [1, 41, '459b0742d201b2a1b01a0cea80b31ce71d2ff9b84f908f7f81f5a038fe6bdff6'],
    [35, 49, '5b7dfc7b8b5e6b8bfbdaef8e76fc43ed5e05ddc6ddf40680b7c93bdc2e845545'],
    [62, 77, '37fd93aa05ba2b0f0c7db2e72ed0e47b85a21692a24bc105168a0e7086f357b3'],
  ]) {
    const url = 'https://' + 'a'.repeat(count) + '.files.example.test/api/nodes/desktop/drop/download/' + 'ab'.repeat(16);
    const qr = dropQr(url);
    assert.equal(qr.size, size + 8);
    const cells = new Uint8Array(size * size);
    for (const [, start, row, width, end] of qr.path.matchAll(/M(\d+) (\d+)h(\d+)v1H(\d+)z/g)) {
      assert.equal(start, end);
      const x = start - 4, y = row - 4;
      assert.ok(x >= 0 && x + Number(width) <= size && y >= 0 && y < size);
      cells.fill(1, y * size + x, y * size + x + Number(width));
    }
    assert.equal(createHash('sha256').update(cells).digest('hex'), expected);
  }
  assert.equal(dropQr('x'.repeat(413)), undefined);
});
