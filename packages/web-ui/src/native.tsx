
import { Minus, Square, X } from './icons';
import type { MouseEvent } from './kit';
const bridge = (window as Window & { chrome?: { webview?: { postMessage: (message: string) => void } } }).chrome?.webview;
export const native = typeof bridge?.postMessage === 'function';
export const post = (action: string) => { if (native) bridge!.postMessage(action); };
export const isNative = () => native;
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
