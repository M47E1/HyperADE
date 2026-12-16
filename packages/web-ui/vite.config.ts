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
        // Keep lazy Cloud/Mobile dependencies out of the TopologyView façade.
        // The default route remains addressable by its source path in the manifest.
        onlyExplicitManualChunks: true,
        manualChunks(id) {
          if (/[/\\]src[/\\](?:Effects\.tsx|UnitCards\.tsx|topologyData\.ts|agentDescription\.ts)$/.test(id))
            return 'topology-shared';
        },
      },
    },
  },
});
