import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';

const args = process.argv.slice(2);
if (args.some(arg => arg !== '--commercial')) {
  console.error('Usage: npm run build -- [--commercial]');
  process.exit(2);
}
const require = createRequire(import.meta.url);
const env = { ...process.env };
if (args.includes('--commercial')) env.HYPERADE_COMMERCIAL = '1';
for (const [tool, flags] of [['typescript/bin/tsc', ['--noEmit']], ['vite/bin/vite.js', ['build', '--configLoader', 'runner']]]) {
  const path = tool.startsWith('vite/') ? new URL('../node_modules/' + tool, import.meta.url) : require.resolve(tool);
  const result = spawnSync(process.execPath, [path instanceof URL ? fileURLToPath(path) : path, ...flags], { env, stdio: 'inherit' });
  if (result.error) throw result.error;
  if (result.status !== 0) process.exit(result.status ?? 1);
}
