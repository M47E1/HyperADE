import { t } from './i18n';
import { Component } from 'preact';
import type { ComponentChildren } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';
import { extensionAsset, requestExtension } from './api';
import type { ExtensionResponse } from './api';
import * as store from './state';
import type { AdapterId, ExtensionEntry, ExtensionSlot, MeshNode, NodeComputeInfo, NodeKind, SlotKind } from './types';

export type ExtLink = { from: string; to: string; color: string; live: boolean; rail?: boolean; offset?: number };
const extLinkMap = new Map<string, ExtLink[]>();
const linkListeners = new Set<() => void>();
const notifyLinkSubs = () => linkListeners.forEach(fn => fn());
export const getExtLinks = () => [...extLinkMap.values()].flat();
export function subscribeExtLinks(fn: () => void) { linkListeners.add(fn); return () => { linkListeners.delete(fn); }; }
function setExtLinks(key: string, links: ExtLink[]) {
  if (links.length) extLinkMap.set(key, links.slice(0, 12));
  else extLinkMap.delete(key);
  notifyLinkSubs();
  window.dispatchEvent(new Event('hud-layout'));
}

type ExtensionAPI = {
  extId: string;
  nodeId?: string;
  adapterId?: AdapterId;
  nodeKind?: NodeKind;
  online?: boolean;
  compute?: NodeComputeInfo;
  node?: MeshNode;
  mesh: ReturnType<typeof store.getState>['mesh'];
  theme: ReturnType<typeof store.getState>['theme'];
  fetchExt: <T = unknown>(path: string, init?: RequestInit) => Promise<ExtensionResponse<T>>;
  fetchNodeExt: <T = unknown>(nodeId: string, path: string, init?: RequestInit) => Promise<ExtensionResponse<T>>;
  setLinks: (links: ExtLink[]) => void;
  notifyBadges: () => void;
  notifyLayout: () => void;
};
type ExtensionModule = { mount(slot: ExtensionSlot, container: HTMLElement, api: ExtensionAPI): (() => void) | void };
interface Placement { key: string; ext: ExtensionEntry; slot: ExtensionSlot; entry: string; style?: string }
type Outlet = {
  kind: SlotKind;
  local?: boolean;
  nodeKind?: NodeKind;
  adapterId?: AdapterId;
  position?: ExtensionSlot['position'];
  tab?: string;
};

const extensionModeAllowed = () => !store.getState().demo && !store.getState().switching;
let revision = '';

// One listener for the shared stream, including updates while no slot is mounted.
function extensionsUpdated(payload: unknown) {
  const { reason, version } = (payload ?? {}) as { reason?: unknown; version?: unknown };
  if (!extensionModeAllowed() || typeof reason !== 'string' || !reason) return;
  if (typeof version === 'string' ? !version.trim() || version.length > 128
    : typeof version !== 'number' || !Number.isSafeInteger(version) || version < 0) return;
  const next = String(version);
  if (next === revision) return;
  revision = next;
  if (reason !== 'ui.reload') void store.refreshExtensions();
}
store.deferredListeners?.add((event: { type: string; node_id?: unknown; adapter_id?: unknown; payload?: unknown }) => {
  if (event.type === 'extensions.updated' && event.node_id === 'hub' && event.adapter_id === 'system') extensionsUpdated(event.payload);
});
globalThis.window?.addEventListener('extensions.updated', event => extensionsUpdated((event as CustomEvent).detail));

export function extensionSlots(extensions: ExtensionEntry[], outlet: Outlet): Placement[] {
  const placements: Placement[] = [];
  for (const ext of extensions) {
    if (!ext?.ui || ext.status === 'error' || !Array.isArray(ext.ui.slots)) continue;
    const moduleUrl = extensionAsset(ext.id, ext.ui.entry, 'module');
    const styleUrl = extensionAsset(ext.id, ext.ui.style, 'style');
    if (!moduleUrl || (ext.ui.style !== undefined && !styleUrl)) continue;
    // Validate the manifest paths first. Only the host may add a cache key.
    const params = new URLSearchParams();
    if (revision) params.set('v', revision);
    const manifest = ext.sha256 || ext.version;
    if (manifest) params.set('rev', manifest);
    const suffix = revision || manifest ? '?' + params : '';
    const entry = moduleUrl + suffix;
    const style = styleUrl && styleUrl + suffix;
    ext.ui.slots.forEach((slot, i) => {
      const key = `ext/${ext.id}/${i}`;
      if (slot?.kind !== outlet.kind || (outlet.tab && outlet.tab !== key)) return;
      if (outlet.local !== undefined && slot.node_scope && slot.node_scope !== 'all' &&
        slot.node_scope !== (outlet.local ? 'local' : 'remote')) return;
      if (slot.node_kind && slot.node_kind !== 'all' && outlet.nodeKind !== slot.node_kind) return;
      if (Array.isArray(slot.adapter_scope) && slot.adapter_scope.length > 0 &&
        (!outlet.adapterId || !slot.adapter_scope.includes(outlet.adapterId))) return;
      if (outlet.position && (slot.position ?? 'after_agents') !== outlet.position) return;
      placements.push({ key, ext, slot, entry, style });
    });
  }
  return placements.sort((a, b) => (a.slot.order ?? 0) - (b.slot.order ?? 0));
}

const styles = new Map<string, { link: HTMLLinkElement; count: number }>();

function loadModule(url: string): Promise<ExtensionModule> {
  return import(/* @vite-ignore */ url);
}

function retainStyle(url: string) {
  let entry = styles.get(url);
  if (!entry) {
    const link = document.createElement('link');
    link.rel = 'stylesheet'; link.href = url;
    document.head.append(link);
    styles.set(url, entry = { link, count: 0 });
  }
  entry.count++;
  return () => {
    if (--entry.count === 0) { entry.link.remove(); styles.delete(url); }
  };
}

class SlotBoundary extends Component<{ name: string; children: ComponentChildren }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed ? <small class="notice danger" role="status">{t('extError', { name: this.props.name })}</small> : this.props.children;
  }
}

function MountedSlot({ placement, nodeId, adapterId, nodeKind }: {
  placement: Placement; nodeId?: string; adapterId?: AdapterId; nodeKind?: NodeKind;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const [failure, setFailure] = useState<Error>();
  const [loadFailed, setLoadFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const retry = () => { setLoadFailed(false); setAttempt(attempt + 1); };
  const { ext, entry, style, slot } = placement;
  useEffect(() => {
    if (!extensionModeAllowed()) return;
    const container = ref.current!;
    let cleanup: (() => void) | void;
    let release: (() => void) | undefined;
    const lifetime = new AbortController();
    const { signal } = lifetime;
    const withinLifetime = (init?: RequestInit) => {
      if (!extensionModeAllowed() || signal.aborted) throw new Error(t('realExt'));
      return { ...init, signal: init?.signal ? AbortSignal.any([init.signal, signal]) : signal };
    };
    const linkKey = `${placement.key}:${nodeId ?? ''}:${adapterId ?? ''}`;
    const findNode = () => nodeId ? store.getState().nodes.find(row => row.id === nodeId) : undefined;
    const api: ExtensionAPI = {
      extId: ext.id, nodeId, adapterId,
      get node() { return findNode(); },
      get nodeKind() { return nodeKind ?? findNode()?.kind ?? 'host'; },
      get online() { return findNode()?.online; },
      get compute() { return findNode()?.compute; },
      get mesh() { return store.getState().mesh; },
      get theme() { return store.getState().theme; },
      fetchExt: async (path, init) => requestExtension(ext.id, path, withinLifetime(init)),
      fetchNodeExt: async (id, path, init) => requestExtension(ext.id, path, withinLifetime(init), id),
      setLinks: links => { if (!signal.aborted && Array.isArray(links)) setExtLinks(linkKey, links); },
      notifyBadges: () => window.dispatchEvent(new Event('hyperade-badge-refresh')),
      notifyLayout: () => window.dispatchEvent(new Event('hud-layout')),
    };
    const url = attempt ? entry + (entry.includes('?') ? '&' : '?') + 'retry=' + attempt : entry;
    void loadModule(url).then(mod => {
      if (signal.aborted || !extensionModeAllowed()) return;
      if (typeof mod.mount !== 'function') throw new Error(t('noMount'));
      if (style) release = retainStyle(style);
      cleanup = mod.mount(slot, container, api);
    }, () => {
      if (signal.aborted) return;
      setLoadFailed(true);
      window.addEventListener('online', retry, { once: true, signal });
    }).catch(error => {
      if (!signal.aborted) setFailure(error instanceof Error ? error : new Error(t('mountFailed')));
    });
    return () => {
      lifetime.abort();
      setExtLinks(linkKey, []);
      try { if (typeof cleanup === 'function') cleanup(); }
      catch (error) { console.warn(t('cleanupFailed'), ext.id, error); }
      finally { release?.(); container.replaceChildren(); }
    };
  }, [attempt]);
  if (failure) throw failure;
  if (loadFailed) return <div class="notice danger row wrap" role="alert">
    {t('extError', { name: ext.name })} <button type="button" onClick={retry}>{t('retry')}</button>
  </div>;
  return <div class="extension-slot" data-extension={ext.id} data-slot={slot.kind} ref={ref}/>;
}

export function ExtensionHost({ extensions, nodeId, ...outlet }:
  Outlet & { extensions: ExtensionEntry[]; nodeId?: string }) {
  if (!extensions.length || !extensionModeAllowed()) return null;
  const placements = extensionSlots(extensions, outlet);
  if (!placements.length) return null;
  // A refreshed manifest can recreate identical slot objects. Only a changed identity resets the mount and its retries.
  return <>{placements.map(placement => <SlotBoundary name={placement.ext.name}
    key={JSON.stringify([placement.key, placement.entry, placement.style, placement.slot, nodeId, outlet.adapterId, outlet.nodeKind])}>
    <MountedSlot placement={placement} nodeId={nodeId} adapterId={outlet.adapterId} nodeKind={outlet.nodeKind}/>
  </SlotBoundary>)}</>;
}
