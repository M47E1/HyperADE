import type { ComponentChildren } from 'preact';
import { withScope } from './i18n';
import { lazy } from './kit';

export const PairModal = lazy(() => withScope('modals', import('./views/PairModal')));
export const ColabModal = lazy(() => withScope('modals', import('./views/ColabModal')));
export const DecisionInbox = lazy(() => withScope('modals', import('./views/DecisionInbox')));

export function Notice({ children, error = false }: { children: ComponentChildren; error?: boolean }) {
  return <p class={error ? 'notice danger' : 'notice'} role={error ? 'alert' : 'status'}>{children}</p>;
}

export function themeAsset(raw?: string | null): string | undefined {
  return raw && /^\/(?:theme-custom\/|(?:api\/)?theme\/(?:[a-z0-9_-]+\/)*)[a-z0-9_.-]+\.(?:png|jpe?g|webp)$/i.test(raw) ? raw : undefined;
}
