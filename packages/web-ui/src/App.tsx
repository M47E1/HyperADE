import { Component } from 'preact';
import type { ComponentChildren } from 'preact';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState } from 'preact/hooks';
import { errorText, requestExtension, writeTheme } from './api';
import { ExtensionHost, extensionSlots } from './extensions';
import { ExtensionPlaceholder } from './ExtensionPlaceholder';
import { Emblem } from './hud';
import { useMedia } from './kit';
import { native, titleMouse, WindowControls, post } from './native';
import { Activity, ChatIcon, Check, CmdIcon, FeedIcon, Send, TopoIcon } from './icons';
import { PaletteIcon } from './openIcons';
import { changeDemo, connectEvents, getState, jumpToApproval, mutateTheme, refreshExtensions, refreshMesh, refreshTheme,
  syncTab, useStore, waitingElsewhere } from './state';
import { presets, wallpaperFor } from './types';
import type { CoreTab, Preset, Tab } from './types';
import { Notice, themeAsset } from './ui';

type NavSlot = ReturnType<typeof extensionSlots>[number];
const routes = {
  topology: { label: '多机拓扑图', short: '拓扑', icon: TopoIcon, view: lazy(() => import('./views/TopologyView')) },
  commander: { label: '总指挥', short: '总指挥', icon: CmdIcon, view: lazy(() => import('./views/CommanderView')) },
  drop: { label: '文件传输口', short: '传文件', icon: Send, view: lazy(() => import('./views/DropView')) },
  theme: { label: '主题外观', icon: PaletteIcon, view: lazy(() => import('./views/ThemeView')) },
};

class ViewBoundary extends Component<{ children: ComponentChildren }, { failed?: boolean }> {
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed ? <div class="panel stack">
      <Notice error>页面未能加载。重新载入后可重试；未发送的输入不会保留。</Notice>
      <button type="button" onClick={() => location.reload()}>重新载入</button>
    </div> : this.props.children;
  }
}

export function shellMode(tab: Tab) {
  if (tab === 'topology') return ' is-topology';
  if (tab === 'commander') return ' is-commander is-ops';
  return tab === 'drop' ? ' is-ops' : '';
}

function navSlotIcon(icon?: string) {
  if (icon === 'chat' || icon === 'desk' || icon === 'bot') return <ChatIcon/>;
  if (icon === 'feed' || icon === 'news' || icon === 'brief') return <FeedIcon/>;
  if (icon === 'ops' || icon === 'telemetry') return <Activity/>;
  return <Emblem/>;
}

function ExtensionTabBadge({ extId, endpoint }: { extId: string; endpoint: string }) {
  const [count, setCount] = useState(0);
  useEffect(() => {
    let alive = true;
    const poll = () => {
      if (getState().demo) return;
      void requestExtension<{ count?: number; unread?: number } | number>(extId, endpoint)
        .then(res => {
          if (!alive) return;
          const n = typeof res === 'number' ? res
            : res && typeof res === 'object' && !(res instanceof ArrayBuffer) ? (res.unread ?? res.count ?? 0) : 0;
          setCount(Number.isFinite(n) && n > 0 ? Math.floor(n) : 0);
        }).catch(() => {});
    };
    poll();
    const id = setInterval(poll, 25_000);
    window.addEventListener('focus', poll);
    window.addEventListener('hyperade-badge-refresh', poll);
    return () => { alive = false; clearInterval(id); window.removeEventListener('focus', poll); window.removeEventListener('hyperade-badge-refresh', poll); };
  }, [extId, endpoint]);
  return count > 0 ? <b class="nav-count" aria-label={count + ' 条未读'}>{count}</b> : null;
}

export function navLayout(slots: readonly NavSlot[], compact: boolean) {
  const reserved = [...slots, ...Array<null>(Math.max(0, 2 - slots.length)).fill(null)];
  return compact
    ? ['topology', reserved[0], 'commander', reserved[1], 'drop', ...reserved.slice(2)] as const
    : ['topology', 'commander', ...reserved, 'drop'] as const;
}

export default function App() {
  const mobile = useMedia('(max-width:890px)');
  const tab = useStore(state => state.tab);
  const theme = useStore(state => state.theme);
  const ready = useStore(state => Boolean(state.mesh));
  const demo = useStore(state => state.demo);
  const connection = useStore(state => state.connection);
  const switching = useStore(state => state.switching);
  const epoch = useStore(state => state.epoch);
  const writes = useStore(state => state.writes);
  const meshError = useStore(state => state.meshError);
  const modeError = useStore(state => state.modeError);
  const pending = useStore(state => state.pendingApprovals);
  const extensions = useStore(state => state.extensions);
  const waiting = useStore(waitingElsewhere);
  const [themeBusy, setThemeBusy] = useState(false);
  const [themeError, setThemeError] = useState('');
  const preset = Object.hasOwn(presets, theme.preset) ? theme.preset : 'dark';
  const wallpaper = themeAsset(wallpaperFor(theme, preset));
  const Active = Object.hasOwn(routes, tab) ? routes[tab as CoreTab].view : undefined;
  const navSlots = !demo && !switching && extensions.length ? extensionSlots(extensions, { kind: 'nav_tab' }) : [];

  async function chooseTheme(next: Preset) {
    if (themeBusy || switching || !ready) return;
    setThemeBusy(true); setThemeError('');
    try {
      await mutateTheme(epoch, () => writeTheme({ preset: next }));
    } catch (error) { setThemeError(errorText(error)); }
    finally { setThemeBusy(false); }
  }

  useEffect(() => {
    const abort = new AbortController();
    const refresh = () => void refreshMesh(abort.signal);
    const sync = () => {
      if (!location.hash || location.hash === '#mesh' || (getState().demo && location.hash.startsWith('#ext/'))) {
        history.replaceState(history.state, '', '#topology');
      }
      syncTab();
    };
    sync(); refresh();
    const timer = setInterval(refresh, 20_000);
    const wake = () => { if (!getState().mesh) refresh(); };
    const visible = () => { if (document.visibilityState === 'visible') wake(); };
    addEventListener('hashchange', sync);
    window.addEventListener('online', wake);
    document.addEventListener('visibilitychange', visible);
    return () => {
      abort.abort(); clearInterval(timer); removeEventListener('hashchange', sync);
      window.removeEventListener('online', wake); document.removeEventListener('visibilitychange', visible);
    };
  }, []);
  useEffect(() => {
    if (!ready || switching) return;
    const abort = new AbortController();
    const close = connectEvents(epoch);
    void refreshTheme(abort.signal);
    if (!demo) void refreshExtensions(abort.signal);
    return () => { abort.abort(); close(); };
  }, [ready, switching, epoch, demo]);
  useEffect(() => {
    if (!demo || !location.hash.startsWith('#ext/')) return;
    history.replaceState(history.state, '', '#topology');
    syncTab();
  }, [demo]);
  useEffect(() => {
    if (connection !== 'live' || !getState().extensionsError) return;
    const abort = new AbortController();
    void refreshExtensions(abort.signal);
    return () => abort.abort();
  }, [connection]);
  useEffect(() => { document.title = pending ? `(${pending} 待审批) HyperADE` : 'HyperADE'; }, [pending]);
  useEffect(() => {
    document.documentElement.dataset.theme = preset;
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', presets[preset].bg);
    post(preset === 'light' ? 'theme:light' : 'theme:dark');
  }, [preset]);


  useEffect(() => {
    const style = document.documentElement.style;
    if (wallpaper) style.setProperty('--art', 'url("' + wallpaper + '")');
    else style.removeProperty('--art');
    return () => style.removeProperty('--art');
  }, [wallpaper]);
  useEffect(() => {
    const viewport = window.visualViewport;
    if (!mobile || !viewport) return;
    const root = document.documentElement;
    const size = () => {
      const focused = document.activeElement?.matches?.('input,textarea,[contenteditable]') ?? false;
      root.classList.toggle('is-vv-kbd', focused && window.innerHeight - viewport.height > 140);
      root.style.setProperty('--vv-h', viewport.height + 'px');
      root.style.setProperty('--vv-top', viewport.offsetTop + 'px');
    };
    viewport.addEventListener('resize', size); viewport.addEventListener('scroll', size); size();
    return () => { viewport.removeEventListener('resize', size); viewport.removeEventListener('scroll', size);
      root.classList.remove('is-vv-kbd'); root.style.removeProperty('--vv-h'); root.style.removeProperty('--vv-top'); };
  }, [mobile]);

  const nav = (compact = false) => {
    const items = navLayout(navSlots, compact);
    return <nav class={compact ? 'mobile-tabs' : undefined}
      style={compact ? { '--tab-count': items.length } : undefined} aria-label="主页面">
      {items.map((item, index) => {
        if (!item) return <ExtensionPlaceholder key={'empty-' + index} variant={compact ? 'mobile' : 'nav'}/>;
        if (typeof item !== 'string') {
          const { key, ext, slot } = item;
          return <button type="button" key={key} aria-current={key === tab ? 'page' : undefined}
            onClick={() => { location.hash = '#' + key; }}>
            <span class="nav-ico">{navSlotIcon(slot.icon)}</span><span>{compact ? (slot.short_label || slot.label || ext.name) : (slot.label || ext.name)}</span>
            {slot.badge_endpoint && <ExtensionTabBadge extId={ext.id} endpoint={slot.badge_endpoint}/>}
          </button>;
        }
        const id = item;
        const { label, short, icon: Icon } = routes[id];
        return <button type="button" key={id} class={compact && id === 'commander' ? 'is-center-cmd' : undefined}
          aria-label={label} aria-current={tab === id ? 'page' : undefined} onClick={() => { location.hash = '#' + id; }}>
          <span class="nav-ico"><Icon/></span><span>{compact ? short : label}</span>
          {id === 'commander' && pending > 0 && <b class="nav-count" aria-label={pending + ' 项待审批'}>{pending}</b>}
        </button>;
      })}
    </nav>;
  };

  return <div class={'app' + shellMode(tab)
    + (mobile ? ' is-mobile' : '') + (native ? ' desktop-shell' : '')} data-wallpaper={Boolean(wallpaper)}>
    <a href="#main" class="skip-link" onClick={event => { event.preventDefault(); document.getElementById('main')?.focus(); }}>跳到正文</a>
    <header class={native ? 'top native-top' : 'top'} onMouseDown={e => titleMouse(e, 'drag')} onDblClick={e => titleMouse(e, 'maximize')}>
      <a class="brand" href="#topology"><img src="/pick.svg" alt=""/><b>Hyper<span>ADE</span></b><small>v0.3.5</small></a>
      {!mobile && nav()}
      <div class="top-right">
        <div class="theme-switch" role="group" aria-label="主题预设">
          {(Object.keys(presets) as Preset[]).map(id => <button key={id} type="button" class={'theme-dot ' + id}
            aria-label={presets[id].label} title={presets[id].label} aria-pressed={id === preset} disabled={!ready || switching || themeBusy}
            onClick={() => void chooseTheme(id)}>{preset === id && <Check size={10}/>}</button>)}
        </div>
        <a class="appearance-button" href="#theme" title="外观与扩展" aria-label="外观与扩展" aria-current={tab === 'theme' ? 'page' : undefined}><PaletteIcon/></a>
        <button type="button" class="demo-toggle" aria-pressed={demo} disabled={!ready || switching || writes > 0}
          onClick={() => void changeDemo()}>LIVE DEMO <b>{switching ? '…' : demo ? 'ON' : 'OFF'}</b></button>
      </div>
      <WindowControls/>
    </header>
    <main id="main" tabIndex={-1}>
        {waiting && !switching && <button class="approval-jump" type="button" onClick={() => jumpToApproval(waiting)}>另有会话待审批 · 前往查看</button>}
        {(modeError || themeError) && <Notice error>{modeError || themeError}</Notice>}
        {meshError && <div class="row wrap"><Notice error>{meshError}</Notice><button type="button" onClick={() => void refreshMesh()}>重新连接</button></div>}
        {switching ? <Notice>正在切换模式…</Notice> : <ViewBoundary key={`${tab}:${epoch}`}>
          {Active ? <Suspense fallback={<Notice>正在加载 {routes[tab as CoreTab].label}…</Notice>}><Active/></Suspense>
            : navSlots.some(slot => slot.key === tab) ? <ExtensionHost kind="nav_tab" tab={tab} extensions={extensions}/>
            : <Notice>扩展标签页暂不可用。<a href="#topology">返回拓扑</a></Notice>}
        </ViewBoundary>}
    </main>
    {mobile && nav(true)}
  </div>;
}
