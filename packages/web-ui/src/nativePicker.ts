import { native, post } from './native';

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
