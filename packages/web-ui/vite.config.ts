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
    rollupOptions: {
      output: {
        // The top bar and unit cards ship on every topology layout. Compress their
        // static dependencies together, excluding the reply helpers re-exported by state.
        manualChunks(id) {
          if (id.endsWith('/src/replyText.ts')) return 'replyText';
          if (/\/src\/(App|UnitCards)\.tsx$/.test(id)) return 'shell';
        },
      },
    },
  },
});
