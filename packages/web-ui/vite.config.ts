import { defineConfig } from 'vite';
import { commercial, skipSprites } from './scripts/commercial.mjs';

export default defineConfig({
  define: { __COMMERCIAL__: JSON.stringify(commercial) },
  ...(commercial ? { publicDir: false, plugins: [skipSprites] } : {}),
  build: {
    target: 'es2022',
    modulePreload: {
      polyfill: false,
      resolveDependencies(_filename, deps, { hostType }) {
        // index.html already preloads the static icons chunk. Do not repeat
        // it in lazy imports' dependency arrays; keep the HTML preload.
        return hostType === 'js' ? deps.filter(dep => !/^assets\/icons-[\w-]+\.js$/.test(dep)) : deps;
      },
    },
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
