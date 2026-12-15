import { cpSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export const commercial = process.env.HYPERADE_COMMERCIAL === '1' || process.argv.includes('--commercial');
const publicDir = fileURLToPath(new URL('../public/', import.meta.url));
const sprites = resolve(publicDir, 'theme', 'sprites');

export const skipSprites = {
  name: 'commercial-public-assets',
  writeBundle({ dir }) {
    if (!dir) throw new Error('Expected a build output directory.');
    cpSync(publicDir, dir, { recursive: true, filter: path => resolve(path) !== sprites });
  },
};
