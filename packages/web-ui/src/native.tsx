import { t } from './i18n';

import { Minus, Square, X } from './icons';
import type { MouseEvent } from './kit';
const bridge = typeof window !== 'undefined'
  ? (window as Window & { chrome?: { webview?: { postMessage: (message: string) => void } } }).chrome?.webview
  : undefined;
export const native = typeof bridge?.postMessage === 'function';
export const post = (action: string) => { if (native) bridge!.postMessage(action); };
export const isNative = () => native;
export const createDesktopShortcut = () => post('create_shortcut');

export function reloadWindow() {
  if ((location.hash === '#topology' && !document.querySelector('dialog[open]')) ||
      window.confirm(t('reloadWindowConfirm'))) location.reload();
}

export function titleMouse(event: MouseEvent, action: 'drag' | 'maximize') {
  if (native && event.button === 0 && !(event.target as Element).closest('button,a,input,select,textarea,[contenteditable]')) post(action);
}
export function WindowControls() {
  return native ? <div class="window-controls" aria-label={t('windows')}>
    <button type="button" title={t('minimize')} aria-label={t('minimizeWindow')} onClick={() => post('minimize')}><Minus/></button>
    <button type="button" title={t('maximize')} aria-label={t('maximizeWindow')} onClick={() => post('maximize')}><Square/></button>
    <button type="button" class="window-close" title={t('closeWindow')} aria-label={t('closeWindow')} onClick={() => post('close')}><X/></button>
  </div> : null;
}
