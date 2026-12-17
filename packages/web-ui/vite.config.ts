import { defineConfig } from 'vite';
import { commercial, skipSprites } from './scripts/commercial.mjs';

export default defineConfig({
  define: { __COMMERCIAL__: JSON.stringify(commercial) },
  ...(commercial ? { publicDir: false, plugins: [skipSprites] } : {}),
  build: {
    target: 'es2022',
    modulePreload: {
      polyfill: false,
      resolveDependencies(_filename, deps, { hostId, hostType }) {
        // index.html already loads the entry and preloads icons. Topology's
        // static dependencies are also loaded before any of its lazy views.
        if (hostType !== 'js') return deps;
        const fromTopology = /^assets\/TopologyView-[\w-]+\.js$/.test(hostId);
        return deps.filter(dep => !/^assets\/(?:index|icons)-[\w-]+\.js$/.test(dep) &&
          !(fromTopology && /^assets\/(?:topology-shared|Art|IconsExtra)-[\w-]+\.js$/.test(dep)));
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
