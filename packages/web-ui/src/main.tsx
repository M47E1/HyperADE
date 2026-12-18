import { render } from 'preact';
import App, { pushTarget } from './App';
import { setLocale } from './i18n';
import { refreshMesh } from './state';

const root = document.getElementById('app');
if (root && window.isSecureContext && navigator.serviceWorker) {
  navigator.serviceWorker.addEventListener('message', async event => {
    if (event.origin !== location.origin || event.data?.type !== 'hyperade.push') return;
    const hash = event.data.hash;
    // Recheck the owner session after waking a suspended window. Never use notification data as credentials.
    if (pushTarget(hash) && await refreshMesh()) location.hash = hash;
  });
}
if (root) void setLocale('auto').then(() => render(<App/>, root));
