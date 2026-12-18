import { ApiError, apiFetch, post, segment } from './api';

const root = '/api/notify/webpush/';
const storageKey = 'hyperade.webpush.id';

export function pushSupport() {
  if (!window.isSecureContext) return 'pushInsecure';
  if (!navigator.serviceWorker || !window.PushManager || !window.Notification) return 'pushUnsupported';
  if (Notification.permission === 'denied') return 'pushDenied';
}

export function pushError(error: unknown) {
  if (error instanceof ApiError && error.status === 501 && error.code === 'optional_crypto_required') return 'pushCrypto';
  return pushSupport() ?? 'pushFailed';
}

function storedId() {
  try {
    const id = localStorage.getItem(storageKey);
    if (id && /^psub-[a-f0-9]{32}$/.test(id)) return id;
  } catch { /* Storage can be disabled. */ }
}

export async function preparePush(signal?: AbortSignal) {
  const { public_key } = await apiFetch<{ public_key: string }>(root + 'key', { signal });
  const bytes = atob(public_key.replace(/-/g, '+').replace(/_/g, '/') + '=');
  if (bytes.length !== 65 || bytes.charCodeAt(0) !== 4) throw new Error('Invalid VAPID key');
  const applicationServerKey = Uint8Array.from(bytes, c => c.charCodeAt(0));
  await navigator.serviceWorker.register('/sw.js', { scope: '/', updateViaCache: 'none' });
  const { pushManager } = await navigator.serviceWorker.ready;
  const current = await pushManager.getSubscription();
  return { pushManager, applicationServerKey, id: current ? storedId() : undefined };
}

export type PushState = Awaited<ReturnType<typeof preparePush>>;

export async function enablePush(state: PushState) {
  if (Notification.permission !== 'granted' && await Notification.requestPermission() !== 'granted') return;
  const previous = await state.pushManager.getSubscription();
  const subscription = previous ?? await state.pushManager.subscribe({
    userVisibleOnly: true, applicationServerKey: state.applicationServerKey,
  });
  try {
    const data = subscription.toJSON();
    const { subscription_id: id } = await post<{ subscription_id: string }>(root + 'subscribe', {
      endpoint: subscription.endpoint, keys: data.keys,
    });
    if (!/^psub-[a-f0-9]{32}$/.test(id)) throw new Error('Invalid subscription');
    try { localStorage.setItem(storageKey, id); } catch { /* Re-link by idempotent POST if needed. */ }
    return id;
  } catch (error) {
    if (!previous) await subscription.unsubscribe().catch(() => {});
    throw error;
  }
}

export async function disablePush(state: PushState) {
  if (!state.id) return;
  try {
    await apiFetch(root + 'subscribe/' + segment(state.id), { method: 'DELETE' });
  } catch (error) {
    if (!(error instanceof ApiError && error.status === 404)) throw error;
  }
  await (await state.pushManager.getSubscription())?.unsubscribe();
  try { localStorage.removeItem(storageKey); } catch { /* No persistent browser state. */ }
}
