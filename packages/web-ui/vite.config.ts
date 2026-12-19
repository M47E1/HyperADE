import { defineConfig, type Plugin } from 'vite';
import { commercial, skipSprites } from './scripts/commercial.mjs';

// Vite 6 marks CSS as seen before it loads. Keep its URL resolution, link
// attributes and preloadError handling, but share readiness by dependency URL.
const preloadId = '\0vite/preload-helper.js';
const shareStyles: Plugin = {
  name: 'share-css-preloads',
  apply: 'build',
  transform(code, id) {
    if (id !== preloadId) return;
    // Fail closed if a Vite upgrade changes the two patch sites or cache marker.
    const hit = 'if (dep in seen) return;';
    const wait = 'return new Promise((res, rej) => {';
    const markers = [hit, 'seen[dep] = true;', 'document.head.appendChild(link);', wait];
    if (!markers.every(part => code.split(part).length === 2)) {
      this.error('Vite preload helper changed; review CSS sharing and retries.');
    }
    // A failed link keeps its cascade position until this URL is requested again.
    return code
      .replace(hit, 'if (dep in seen) return seen[dep] === true ? undefined : seen[dep]();')
      .replace(wait, 'return shareStyle(dep, link, (link, res, rej) => {') + `
function shareStyle(dep, link, listen) {
  let pending, failed;
  function load() {
    return pending ??= new Promise((resolve, reject) => {
      const next = failed ? failed.cloneNode() : link;
      listen(next, () => { seen[dep] = true; resolve(); }, error => {
        failed = next;
        pending = undefined;
        reject(error);
      });
      if (failed) failed.replaceWith(next);
    });
  }
  seen[dep] = load;
  return load();
}`;
  },
  generateBundle() {
    if (!this.getModuleInfo(preloadId)) this.error('Missing Vite preload helper; review CSS preloading.');
  },
};

export default defineConfig({
  define: { __COMMERCIAL__: JSON.stringify(commercial) },
  plugins: [shareStyles, commercial && skipSprites],
  ...(commercial ? { publicDir: false } : {}),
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
