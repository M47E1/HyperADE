
import { Minus, Square, X } from './icons';
import type { MouseEvent } from './kit';
const bridge = (window as Window & { chrome?: { webview?: { postMessage: (message: string) => void } } }).chrome?.webview;
export const native = typeof bridge?.postMessage === 'function';
export const post = (action: string) => { if (native) bridge!.postMessage(action); };
export const isNative = () => native;

let pendingPicker: Promise<string | null> | undefined;
export function pickExecutable(): Promise<string | null> {
  if (!native) return Promise.resolve(null);
  return pendingPicker ??= new Promise<string | null>(resolve => {
    const receive = (event: Event) => {
      const { ok, path } = (event as CustomEvent).detail ?? {};
      resolve(ok && typeof path === 'string' ? path : null);
    };
    window.addEventListener('hyperade:picked-file', receive, { once: true });
    try { post('pick_executable'); }
    catch { window.removeEventListener('hyperade:picked-file', receive); resolve(null); }
  }).finally(() => { pendingPicker = undefined; });
}
export const createDesktopShortcut = () => post('create_shortcut');
export function titleMouse(event: MouseEvent, action: 'drag' | 'maximize') {
  if (native && event.button === 0 && !(event.target as Element).closest('button,a,input,select,textarea,[contenteditable]')) post(action);
}
export function WindowControls() {
  return native ? <div class="window-controls" aria-label="窗口控制">
    <button type="button" title="最小化" aria-label="最小化窗口" onClick={() => post('minimize')}><Minus/></button>
    <button type="button" title="最大化或还原" aria-label="最大化或还原窗口" onClick={() => post('maximize')}><Square/></button>
    <button type="button" class="window-close" title="关闭窗口" aria-label="关闭窗口" onClick={() => post('close')}><X/></button>
  </div> : null;
}
