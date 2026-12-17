import { t, useLocale } from './i18n';
import { Component } from 'preact';
import type { ComponentChildren } from 'preact';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useRef, useState } from 'preact/hooks';
import { errorText, requestExtension, writeTheme } from './api';
import { ExtensionHost, extensionSlots } from './extensions';
import { Emblem } from './hud';
import { useMedia } from './kit';
import { native, titleMouse, WindowControls, post } from './native';
import { Activity, ChatIcon, CmdIcon, FeedIcon, Send, TopoIcon } from './icons';
import { connectEvents, getState, jumpToApproval, mutateTheme, refreshExtensions, refreshMesh, refreshTheme,
  syncTab, useStore, waitingElsewhere } from './state';
import { presets, wallpaperFor } from './types';
import type { CoreTab, Preset, Tab } from './types';
import { Notice, themeAsset } from './ui';
import { hasCompletedOnboarding, markOnboardingCompleted } from './onboarding';
import './shellActions.css';

type NavSlot = ReturnType<typeof extensionSlots>[number];
const routes = {
  topology: { label: 'nav.topology', short: 'nav.topologyShort', icon: TopoIcon, view: lazy(() => import('./views/TopologyView')) },
  commander: { label: 'nav.commander', short: 'nav.commanderShort', icon: CmdIcon, view: lazy(() => import('./views/CommanderView')) },
  drop: { label: 'nav.drop', short: 'nav.dropShort', icon: Send, view: lazy(() => import('./views/DropView')) },
  theme: { label: 'nav.settings', short: 'nav.settingsShort', icon: Emblem, view: lazy(() => import('./views/ThemeView')) },
} as const;
const OnboardingModal = lazy(() => import('./views/OnboardingModal'));
const AddComputeModal = lazy(() => import('./views/AddComputeModal'));
const ColabModal = lazy(() => import('./views/ColabModal'));
const PairModal = lazy(() => import('./views/PairModal'));
const HubConnection = lazy(() => import('./views/HubConnection'));
const TopbarTools = lazy(() => import('./views/TopbarTools'));

export interface SetupActions {
  onAddCompute: () => void;
  onAddPeripheral: () => void;
  onOpenColab: () => void;
  onOpenPair: () => void;
}

class ViewBoundary extends Component<{ children: ComponentChildren }, { failed?: boolean }> {
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed ? <div class="panel stack">
      <Notice error>{t('common.pageLoadFailed')}</Notice>
      <button type="button" onClick={() => location.reload()}>{t('common.reload')}</button>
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
  return count > 0 ? <b class="nav-count" aria-label={t('nav.unreadAria', { count })}>{count}</b> : null;
}

export function navLayout(slots: readonly NavSlot[], compact: boolean) {
  return compact
    ? ['topology', ...slots.slice(0, 1), 'commander', ...slots.slice(1, 2), 'drop', ...slots.slice(2)] as const
    : ['topology', 'commander', ...slots, 'drop'] as const;
}

export default function App() {
  const locale = useLocale();
  const mobile = useMedia('(max-width:890px)');
  const tab = useStore(state => state.tab);
  const theme = useStore(state => state.theme);
  const themeLoaded = useStore(state => state.themeLoaded);
  const ready = useStore(state => Boolean(state.mesh));
  const localSetup = useStore(state => state.mesh?.local_setup === true);
  const demo = useStore(state => state.demo);
  const connection = useStore(state => state.connection);
  const switching = useStore(state => state.switching);
  const epoch = useStore(state => state.epoch);
  const meshError = useStore(state => state.meshError);
  const modeError = useStore(state => state.modeError);
  const pending = useStore(state => state.pendingApprovals);
  const extensions = useStore(state => state.extensions);
  const waiting = useStore(waitingElsewhere);
  const [themeBusy, setThemeBusy] = useState(false);
  const [themeError, setThemeError] = useState('');
  const [addMenu, setAddMenu] = useState(false);
  const addMenuRef = useRef<HTMLDivElement>(null);
  const addTrigger = useRef<HTMLButtonElement>(null);
  const [dialog, setDialog] = useState<'compute' | 'colab' | 'pair'>();
  const [notice, setNotice] = useState('');
  const [onboarded, setOnboarded] = useState(hasCompletedOnboarding);
  const finishOnboarding = () => { markOnboardingCompleted(); setOnboarded(true); };
  const canAdd = ready && localSetup && !demo && !switching;
  const openSettings = () => { setAddMenu(false); location.hash = '#settings'; };
  const openExtensionSetup = () => {
    setDialog(undefined);
    location.hash = '#settings/extensions';
  };
  const setupActions: SetupActions = {
    onAddCompute: () => setDialog('compute'),
    onAddPeripheral: openExtensionSetup,
    onOpenColab: () => setDialog('colab'),
    onOpenPair: () => setDialog('pair'),
  };
  const closeDialog = () => setDialog(undefined);
  const preset = Object.hasOwn(presets, theme.preset) ? theme.preset : 'dark';
  const wallpaper = themeAsset(wallpaperFor(theme, preset));
  const Active = Object.hasOwn(routes, tab) ? routes[tab as CoreTab].view : undefined;
  const navSlots = !demo && !switching && extensions.length ? extensionSlots(extensions, { kind: 'nav_tab' }) : [];

  useEffect(() => {
    const onClickAway = (event: PointerEvent) => {
      if (event.target instanceof Node && !addMenuRef.current?.contains(event.target)) setAddMenu(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || document.querySelector('dialog[open]')) return;
      if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key === ',') {
        event.preventDefault();
        openSettings();
      } else if (event.key === 'Escape' && addMenu) {
        setAddMenu(false);
        addTrigger.current?.focus();
      }
    };
    if (addMenu) document.addEventListener('pointerdown', onClickAway);
    window.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', onClickAway);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [addMenu]);

  useEffect(() => {
    if (!canAdd) { setAddMenu(false); setDialog(undefined); }
  }, [canAdd, epoch]);

  async function chooseTheme(next: Preset) {
    if (themeBusy || switching || !ready || !themeLoaded) return;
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
  useEffect(() => { document.title = pending ? t('nav.titlePending', { count: pending }) : 'HyperADE'; }, [pending, locale]);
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
      style={compact ? { '--tab-count': items.length } : undefined} aria-label={t('nav.mainAria')}>
      {items.map(item => {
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
          aria-label={t(label)} aria-current={tab === id ? 'page' : undefined} onClick={() => { location.hash = '#' + id; }}>
          <span class="nav-ico"><Icon/></span><span>{t(compact ? short : label)}</span>
          {id === 'commander' && pending > 0 && <b class="nav-count" aria-label={t('nav.pendingApprovalAria', { count: pending })}>{pending}</b>}
        </button>;
      })}
    </nav>;
  };

  return <div class={'app' + shellMode(tab)
    + (mobile ? ' is-mobile' : '') + (native ? ' desktop-shell' : '')} data-wallpaper={Boolean(wallpaper)}>
    <a href="#main" class="skip-link" onClick={event => { event.preventDefault(); document.getElementById('main')?.focus(); }}>{t('nav.skipToMain')}</a>
    <header class={native ? 'top native-top' : 'top'} onMouseDown={e => titleMouse(e, 'drag')} onDblClick={e => titleMouse(e, 'maximize')}>
      <a class="brand" href="#topology"><img src="/pick.svg" alt=""/><b>Hyper<span>ADE</span></b><small>v0.4.1</small></a>
      {!mobile && nav()}
      <div class="top-right">
        {canAdd && <div class="add-menu-wrap" ref={addMenuRef}>
          <button ref={addTrigger} type="button" class="primary"
            aria-expanded={addMenu} aria-controls={addMenu ? 'shell-add-menu' : undefined}
            onClick={() => setAddMenu(value => !value)}>{t('nav.add')}</button>
          {addMenu && <div class="shell-add-menu" id="shell-add-menu" role="group" aria-label={t('nav.addMenuAria')}>
            {([
              [t('nav.addCompute'), setupActions.onAddCompute],
              [t('nav.addColab'), setupActions.onOpenColab],
              [t('nav.addPeripheral'), setupActions.onAddPeripheral],
              [t('nav.addPair'), setupActions.onOpenPair],
            ] as const).map(([label, action]) => <button key={label} type="button" onClick={() => {
              setAddMenu(false); addTrigger.current?.focus(); action();
            }}>{label}</button>)}
          </div>}
        </div>}
        <Suspense fallback={<button type="button" onClick={openSettings}>{t('nav.settings')}</button>}>
          <TopbarTools preset={preset} mobile={mobile} disabled={!ready || switching || themeBusy}
            inSettings={tab === 'theme'} openSettings={openSettings} chooseTheme={chooseTheme}/>
        </Suspense>
      </div>
      <WindowControls/>
    </header>
    {native && <Suspense fallback={null}><HubConnection/></Suspense>}
    <main id="main" tabIndex={-1}>
        {waiting && !switching && <button class="approval-jump" type="button" onClick={() => jumpToApproval(waiting)}>{t('nav.approvalJump')}</button>}
        {(modeError || themeError) && <Notice error>{modeError || themeError}</Notice>}
        {notice && !demo && <Notice>{notice}</Notice>}
        {meshError && <div class="row wrap"><Notice error>{meshError}</Notice><button type="button" onClick={() => void refreshMesh()}>{t('common.reconnect')}</button></div>}
        {switching ? <Notice>{t('common.switchingMode')}</Notice> : <ViewBoundary key={`${tab}:${epoch}`}>
          {Active ? <Suspense fallback={<Notice>{t('common.loadingView', { label: t(routes[tab as CoreTab].label) })}</Notice>}><Active {...setupActions}/></Suspense>
            : navSlots.some(slot => slot.key === tab) ? <ExtensionHost kind="nav_tab" tab={tab} extensions={extensions}/>
            : <Notice>{t('common.extTabUnavailable')}{' '}<a href="#topology">{t('common.backToTopology')}</a></Notice>}
        </ViewBoundary>}
    </main>
    {mobile && nav(true)}
    {canAdd && <Suspense fallback={null}>
      {!onboarded && <OnboardingModal open={!dialog} onComplete={finishOnboarding}
        onAddCompute={setupActions.onAddCompute} onOpenPair={setupActions.onOpenPair}/>}
      {dialog === 'compute' && <AddComputeModal close={closeDialog} onOpenColab={setupActions.onOpenColab}
        onLoadPlugin={() => { if (!onboarded) finishOnboarding(); openExtensionSetup(); }}/>}
      {dialog === 'pair' && <PairModal close={closeDialog} onNotice={setNotice} onOpenColab={setupActions.onOpenColab}/>}
      {dialog === 'colab' && <ColabModal close={closeDialog} onNotice={setNotice}/>}
    </Suspense>}
  </div>;
}
