import { t } from './i18n';
import { Component } from 'preact';
import type { ComponentChildren } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';
import { extensionAsset, requestExtension } from './api';
import type { ExtensionResponse } from './api';
import { getState } from './state';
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
  mesh: ReturnType<typeof getState>['mesh'];
  theme: ReturnType<typeof getState>['theme'];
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

export function extensionSlots(extensions: ExtensionEntry[], outlet: Outlet): Placement[] {
  const placements: Placement[] = [];
  for (const ext of extensions) {
    if (!ext?.ui || ext.status === 'error' || !Array.isArray(ext.ui.slots)) continue;
    const entry = extensionAsset(ext.id, ext.ui.entry, 'module');
    const style = extensionAsset(ext.id, ext.ui.style, 'style');
    if (!entry || (ext.ui.style !== undefined && !style)) continue;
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

const modules = new Map<string, Promise<ExtensionModule>>();
const styles = new Map<string, { link: HTMLLinkElement; count: number }>();

function loadModule(url: string) {
  let result = modules.get(url);
  if (!result) {
    result = import(/* @vite-ignore */ url);
    modules.set(url, result!);
  }
  return result!;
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
    return this.state.failed ? <small class="notice danger" role="status">{t('ext.loadFailed', { name: this.props.name })}</small> : this.props.children;
  }
}

function MountedSlot({ placement, nodeId, adapterId, nodeKind }: {
  placement: Placement; nodeId?: string; adapterId?: AdapterId; nodeKind?: NodeKind;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const [failure, setFailure] = useState<Error>();
  const { ext, entry, style, slot } = placement;
  useEffect(() => {
    if (!extensionModeAllowed()) return;
    const container = ref.current!;
    let disposed = false;
    let cleanup: (() => void) | void;
    let release: (() => void) | undefined;
    const lifetime = new AbortController();
    const withinLifetime = (init?: RequestInit) => {
      if (!extensionModeAllowed() || lifetime.signal.aborted) throw new Error(t('ext.modeDisallowed'));
      return { ...init, signal: init?.signal ? AbortSignal.any([init.signal, lifetime.signal]) : lifetime.signal };
    };
    const linkKey = `${placement.key}:${nodeId ?? ''}:${adapterId ?? ''}`;
    const findNode = () => nodeId ? getState().nodes.find(row => row.id === nodeId) : undefined;
    const api: ExtensionAPI = {
      extId: ext.id, nodeId, adapterId,
      get node() { return findNode(); },
      get nodeKind() { return nodeKind ?? findNode()?.kind ?? 'host'; },
      get online() { return findNode()?.online; },
      get compute() { return findNode()?.compute; },
      get mesh() { return getState().mesh; },
      get theme() { return getState().theme; },
      fetchExt: async (path, init) => requestExtension(ext.id, path, withinLifetime(init)),
      fetchNodeExt: async (id, path, init) => requestExtension(ext.id, path, withinLifetime(init), id),
      setLinks: links => { if (!disposed && Array.isArray(links)) setExtLinks(linkKey, links); },
      notifyBadges: () => window.dispatchEvent(new Event('hyperade-badge-refresh')),
      notifyLayout: () => window.dispatchEvent(new Event('hud-layout')),
    };
    void loadModule(entry).then(mod => {
      if (disposed || !extensionModeAllowed()) return;
      if (typeof mod.mount !== 'function') throw new Error(t('ext.missingMount'));
      if (style) release = retainStyle(style);
      cleanup = mod.mount(slot, container, api);
    }).catch(error => {
      if (!disposed) setFailure(error instanceof Error ? error : new Error(t('ext.mountFailed')));
    });
    return () => {
      disposed = true;
      lifetime.abort();
      setExtLinks(linkKey, []);
      try { if (typeof cleanup === 'function') cleanup(); }
      catch (error) { console.warn(t('ext.cleanupFailed'), ext.id, error); }
      finally { release?.(); container.replaceChildren(); }
    };
  }, [entry, style, slot, ext.id, nodeId, adapterId, nodeKind]);
  if (failure) throw failure;
  return <div class="extension-slot" data-extension={ext.id} data-slot={slot.kind} ref={ref}/>;
}

const extensionModeAllowed = () => !getState().demo && !getState().switching;

export function ExtensionHost({ extensions, nodeId, ...outlet }:
  Outlet & { extensions: ExtensionEntry[]; nodeId?: string }) {
  if (!extensions.length || !extensionModeAllowed()) return null;
  const placements = extensionSlots(extensions, outlet);
  if (!placements.length) return null;
  return <>{placements.map(placement => <SlotBoundary key={`${placement.key}:${placement.entry}:${nodeId ?? ''}:${outlet.adapterId ?? ''}`} name={placement.ext.name}>
    <MountedSlot placement={placement} nodeId={nodeId} adapterId={outlet.adapterId} nodeKind={outlet.nodeKind}/>
  </SlotBoundary>)}</>;
}
