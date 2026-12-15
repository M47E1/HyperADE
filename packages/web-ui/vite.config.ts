import { defineConfig } from 'vite';
import { commercial, skipSprites } from './scripts/commercial.mjs';

export default defineConfig({
  define: { __COMMERCIAL__: JSON.stringify(commercial) },
  ...(commercial ? { publicDir: false, plugins: [skipSprites] } : {}),
  build: {
    target: 'es2022',
    modulePreload: { polyfill: false },
    outDir: 'dist',
    emptyOutDir: true,
    manifest: true,
  },
});
