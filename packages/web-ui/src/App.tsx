import { Component } from 'preact';
import type { ComponentChildren } from 'preact';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useMemo, useState } from 'preact/hooks';
import { ChipIcon, PaletteIcon, RadarIcon, SparkIcon, TerminalIcon, UploadIcon } from './icons';
import { changeDemo, connectEvents, getState, jumpToApproval, refreshMesh, refreshTheme, syncTab, tabs, useStore, waitingElsewhere } from './state';
import { Notice, themeAsset } from './ui';
import type { SpriteModel, SpriteMood } from './types';

const spritePrefix: Record<SpriteModel, string> = { codex: 'gpt', 'agy-acp': 'gemini', 'claude-code': 'claude' };
const spriteSuffix: Record<SpriteMood, string> = { idle: 'smile', focus: 'focus', happy: 'happy' };
const webview = (window as Window & { chrome?: { webview?: { postMessage(message: string): void } } }).chrome?.webview;
const windowActions = [['minimize', '最小化', '−'], ['maximize', '最大化或还原', '□'], ['close', '关闭', '×']] as const;

const routes = {
  commander: { label: '指挥台', icon: TerminalIcon, view: lazy(() => import('./views/CommanderView')) },
  drop: { label: '文件投递', icon: UploadIcon, view: lazy(() => import('./views/DropView')) },
  mesh: { label: '节点组网', icon: RadarIcon, view: lazy(() => import('./views/MeshView')) },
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

function Sprite({ src }: { src: string }) {
  const [loaded, setLoaded] = useState(false);
  return <img class="companion" src={src} alt="" hidden={!loaded} onLoad={() => setLoaded(true)} onError={() => setLoaded(false)}/>;
}

export default function App() {
  const tab = useStore(state => state.tab);
  const theme = useStore(state => state.theme);
  const ready = useStore(state => Boolean(state.mesh));
  const nodes = useStore(state => state.nodes);
  const online = useMemo(() => nodes.filter(node => node.online === true).length, [nodes]);
  const connection = useStore(state => state.connection);
  const demo = useStore(state => state.demo);
  const switching = useStore(state => state.switching);
  const epoch = useStore(state => state.epoch);
  const writes = useStore(state => state.writes);
  const meshError = useStore(state => state.meshError);
  const modeError = useStore(state => state.modeError);
  const pending = useStore(state => state.pendingApprovals);
  const waiting = useStore(waitingElsewhere);
  const [light, setLight] = useState<boolean | undefined>();
  const preset = light === undefined ? theme.preset : light ? 'daylight' : theme.preset === 'slate' ? 'slate' : 'obsidian';
  const wallpaper = themeAsset(theme.wallpaper_url);
  const sprite = theme.sprite_enabled && Object.hasOwn(spritePrefix, theme.sprite_model) && Object.hasOwn(spriteSuffix, theme.sprite_mood)
    ? `/theme/sprites/${spritePrefix[theme.sprite_model]}_${spriteSuffix[theme.sprite_mood]}.webp` : '';
  const Active = routes[tab].view;

  useEffect(() => {
    const abort = new AbortController();
    const refresh = () => void refreshMesh(abort.signal);
    refresh();
    const timer = setInterval(refresh, 20_000);
    const wake = () => { if (!getState().mesh) refresh(); };
    const visible = () => { if (document.visibilityState === 'visible') wake(); };
    addEventListener('hashchange', syncTab);
    window.addEventListener('online', wake);
    document.addEventListener('visibilitychange', visible);
    return () => {
      abort.abort(); clearInterval(timer); removeEventListener('hashchange', syncTab);
      window.removeEventListener('online', wake); document.removeEventListener('visibilitychange', visible);
    };
  }, []);
  useEffect(() => {
    if (!ready || switching) return;
    const abort = new AbortController();
    const close = connectEvents(epoch);
    void refreshTheme(abort.signal);
    return () => { abort.abort(); close(); };
  }, [ready, switching, epoch]);
  useEffect(() => { setLight(undefined); }, [theme.preset, epoch]);
  useEffect(() => { document.title = pending ? `(${pending} 待审批) HyperADE` : 'HyperADE'; }, [pending]);
  useEffect(() => {
    document.documentElement.dataset.preset = preset;
    document.querySelector('meta[name="theme-color"]')?.setAttribute('content', preset === 'daylight' ? '#edf3f6' : '#111621');
    webview?.postMessage(preset === 'daylight' ? 'theme:light' : 'theme:dark');
  }, [preset]);

  return <div class="shell" style={wallpaper ? { '--wallpaper': `url(${wallpaper})` } : undefined}>
    <a href="#main" class="skip-link" onClick={event => { event.preventDefault(); document.getElementById('main')?.focus(); }}>跳到正文</a>
    <header class={webview ? 'topbar desktop-topbar' : 'topbar'}>
      <a class="brand" href="#commander"><span class="brand-icon"><ChipIcon/></span><span>HyperADE</span></a>
      <div class="top-status">
        <span class="badge"><i class={ready && connection === 'live' ? 'dot online' : 'dot'}/>{!ready && meshError ? '网关不可达' : connection === 'live' && !switching ? '已连接' : connection === 'offline' ? '重连中' : '连接中'}</span>
        <span class="online-count">{online} 在线</span>
      </div>
      <div class="top-actions">
        <button type="button" class="demo-toggle" aria-pressed={demo} disabled={!ready || switching || writes > 0} onClick={() => void changeDemo()}>
          <SparkIcon/><span>LIVE DEMO</span><span class="demo-value">{switching ? '…' : demo ? 'ON' : 'OFF'}</span>
        </button>
        <button type="button" class="icon-button" title="切换亮暗模式" aria-label="浅色模式" aria-pressed={preset === 'daylight'} onClick={() => setLight(preset !== 'daylight')}><PaletteIcon/></button>
      </div>
      {webview && <div class="window-controls" role="group" aria-label="窗口控制">
        <span class="window-grip" title="拖动窗口" aria-hidden="true" onPointerDown={event => {
          if (event.button === 0) { event.preventDefault(); webview.postMessage('drag'); }
        }}>⠿</span>
        {windowActions.map(([action, label, icon]) => <button key={action} type="button" title={label} aria-label={label}
          onClick={() => webview.postMessage(action)}>{icon}</button>)}
      </div>}
    </header>
    <nav class="navigation" aria-label="主导航">
      <span class="eyebrow nav-label">CONTROL ROOM</span>
      {tabs.map(tabId => {
        const { label, icon: TabIcon } = routes[tabId];
        return <a key={tabId} href={`#${tabId}`} aria-current={tabId === tab ? 'page' : undefined}><TabIcon/><span>{label}</span>
          {tabId === 'commander' && pending > 0 && <small class="badge approval-count" aria-label={`${pending} 项待审批`}>{pending}</small>}</a>;
      })}
      <span class="nav-foot">HYPERADE / CONSOLE</span>
    </nav>
    <main id="main" tabIndex={-1} class="main-area">
      {demo && !switching && <div class="demo-banner"><SparkIcon/>当前为 LIVE DEMO 模式</div>}
      {waiting && !switching && <button class="approval-jump" type="button" onClick={() => jumpToApproval(waiting)}>另有会话待审批 · 前往查看</button>}
      {modeError && <Notice error>{modeError}</Notice>}
      {meshError && <div class="row wrap"><Notice error>{meshError}</Notice><button type="button" onClick={() => void refreshMesh()}>重新连接</button></div>}
      {switching ? <Notice>正在切换模式…</Notice> : <ViewBoundary key={`${tab}:${epoch}`}>
        <Suspense fallback={<Notice>正在加载 {routes[tab].label}…</Notice>}><Active/></Suspense>
      </ViewBoundary>}
    </main>
    {sprite && <Sprite key={sprite} src={sprite}/>}
  </div>;
}
