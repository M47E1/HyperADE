import type { ComponentChildren } from 'preact';

export function Notice({ children, error = false }: { children: ComponentChildren; error?: boolean }) {
  return <p class={error ? 'notice danger' : 'notice'} role={error ? 'alert' : 'status'}>{children}</p>;
}

export function themeAsset(raw?: string | null): string | undefined {
  return raw && /^\/(?:theme-custom\/|(?:api\/)?theme\/(?:[a-z0-9_-]+\/)*)[a-z0-9_.-]+\.(?:png|jpe?g|webp)$/i.test(raw) ? raw : undefined;
}
