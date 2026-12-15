import { Component } from 'preact';
import type { ComponentChildren } from 'preact';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState } from 'preact/hooks';
import { errorText, writeTheme } from './api';
import { ExtensionHost, extensionSlots } from './extensions';
import { Emblem, nodeRtt } from './hud';
import { PaletteIcon, RadarIcon, TerminalIcon, UploadIcon } from './icons';
import { changeDemo, connectEvents, getState, jumpToApproval, mutateTheme, refreshExtensions, refreshMesh, refreshTheme,
  syncTab, telemetry, useStore, waitingElsewhere } from './state';
import { presets, tabs, wallpaperFor } from './types';
import type { CoreTab, Preset } from './types';
import { Notice, themeAsset } from './ui';

const webview = (window as Window & { chrome?: { webview?: { postMessage(message: string): void } } }).chrome?.webview;
const windowActions = [['minimize', '最小化', '−'], ['maximize', '最大化或还原', '□'], ['close', '关闭', '×']] as const;
const routes = {
  topology: { label: '拓扑大屏', icon: RadarIcon, view: lazy(() => import('./views/TopologyView')) },
  commander: { label: '总指挥', icon: TerminalIcon, view: lazy(() => import('./views/CommanderView')) },
  drop: { label: '文件投递', icon: UploadIcon, view: lazy(() => import('./views/DropView')) },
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

function Statusline() {
  const [clock, setClock] = useState(() => new Date());
  const online = useStore(state => telemetry(state).online);
  const running = useStore(state => telemetry(state).running);
  const pending = useStore(state => state.pendingApprovals);
  const demo = useStore(state => state.demo);
  const hubRtt = useStore(state => state.hubRtt);
  const connection = useStore(state => state.connection);
  useEffect(() => {
    const timer = setInterval(() => setClock(new Date()), 1000);
    return () => clearInterval(timer);
  }, []);
  return <div class="statusline">
    <div><span class="sig-bars" aria-hidden="true"><i/><i/><i/><i/></span><b>{demo ? 'LIVE DEMO · SIM' : 'MESH TELEMETRY'}</b></div>
    <span class="mission-pill">{online} 在线 · {running} 已观测运行 · {pending} 待审批</span>
    <div><time>{clock.toLocaleTimeString('zh-CN', { hour12: false })}</time>
      <span>{connection === 'live' ? '已连接' : connection === 'offline' ? '重连中' : '连接中'}</span>
      <span>{demo ? 'SIM' : `HUB RTT ${nodeRtt(connection === 'offline' ? undefined : hubRtt)}`}</span></div>
  </div>;
}

export default function App() {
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
    webview?.postMessage(preset === 'light' ? 'theme:light' : 'theme:dark');
  }, [preset]);

  return <div class={webview ? 'shell desktop-shell' : 'shell'} style={wallpaper ? { '--art': `url("${wallpaper}")` } : undefined}>
    <a href="#main" class="skip-link" onClick={event => { event.preventDefault(); document.getElementById('main')?.focus(); }}>跳到正文</a>
    <header class="top">
      <a class="brand" href="#topology"><Emblem/><b>Hyper <span>ADE</span></b></a>
      <nav class="navigation" aria-label="主导航">
        {tabs.map(id => {
          const { label, icon: Icon } = routes[id];
          return <a key={id} href={`#${id}`} aria-current={id === tab ? 'page' : undefined}><Icon/><span>{label}</span>
            {id === 'commander' && pending > 0 && <small class="nav-count" aria-label={`${pending} 项待审批`}>{pending}</small>}</a>;
        })}
        {navSlots.map(({ key, ext, slot }) => <a key={key} href={`#${key}`} aria-current={key === tab ? 'page' : undefined}>
          <Emblem/><span>{slot.label || ext.name}</span></a>)}
      </nav>
      <div class="top-right">
        <div class="theme-switch" role="group" aria-label="主题预设">
          {(Object.keys(presets) as Preset[]).map(id => <button key={id} type="button" class={`theme-dot ${id}`}
            aria-label={presets[id].label} title={presets[id].label} aria-pressed={id === preset} disabled={!ready || switching || themeBusy}
            onClick={() => void chooseTheme(id)}/>)}
        </div>
        <button type="button" class="demo-toggle" aria-pressed={demo} disabled={!ready || switching || writes > 0}
          onClick={() => void changeDemo()}>LIVE DEMO <b>{switching ? '…' : demo ? 'ON' : 'OFF'}</b></button>
        {webview && <div class="window-controls" role="group" aria-label="窗口控制">
          <span class="window-grip" title="拖动窗口" aria-hidden="true" onPointerDown={event => {
            if (event.button === 0) { event.preventDefault(); webview.postMessage('drag'); }
          }}>⠿</span>
          {windowActions.map(([action, label, icon]) => <button key={action} type="button" title={label} aria-label={label}
            onClick={() => webview.postMessage(action)}>{icon}</button>)}
        </div>}
      </div>
    </header>
    <div class="shell-body">
      {tab === 'topology' && <section class="mast"><div class="mast-ruler" aria-hidden="true"/><div>
        <div class="eyebrow"><span>///</span> CONTROL ROOM</div>
        <h1>Hyper<span>ADE</span> 作战控制室</h1>
        <p>多节点协同 <span>·</span> MESH COMMAND &amp; RELAY</p>
      </div><div class="edition"><small>OPEN CORE</small><b>03</b><small>WARROOM HUD</small></div></section>}
      <Statusline/>
      <main id="main" tabIndex={-1} class="main-area">
        {waiting && !switching && <button class="approval-jump" type="button" onClick={() => jumpToApproval(waiting)}>另有会话待审批 · 前往查看</button>}
        {(modeError || themeError) && <Notice error>{modeError || themeError}</Notice>}
        {meshError && <div class="row wrap"><Notice error>{meshError}</Notice><button type="button" onClick={() => void refreshMesh()}>重新连接</button></div>}
        {switching ? <Notice>正在切换模式…</Notice> : <ViewBoundary key={`${tab}:${epoch}`}>
          {Active ? <Suspense fallback={<Notice>正在加载 {routes[tab as CoreTab].label}…</Notice>}><Active/></Suspense>
            : navSlots.some(slot => slot.key === tab) ? <ExtensionHost kind="nav_tab" tab={tab} extensions={extensions}/>
            : <Notice>扩展标签页暂不可用。<a href="#topology">返回拓扑</a></Notice>}
        </ViewBoundary>}
      </main>
    </div>
  </div>;
}
