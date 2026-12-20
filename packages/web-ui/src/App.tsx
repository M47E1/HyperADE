import { t, setLocale, language, withScope, type Key } from './i18n';
import { Component } from 'preact';
import type { ComponentChildren, ComponentType } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';
import { errorText, requestExtension, writeTheme } from './api';
import { ExtensionHost, extensionSlots } from './extensions';
import { Emblem } from './hud';
import { lazy, useMedia } from './kit';
import { native, titleMouse, WindowControls, post } from './native';
import { Activity, ChatIcon, CmdIcon, FeedIcon, Send, TopoIcon } from './icons';
import { connectEvents, getState, jumpToApproval, mutateTheme, refreshExtensions, refreshMesh, refreshTheme,
  selectCommander, syncTab, useStore, waitingElsewhere } from './state';
import { presets, tabFromHash, wallpaperFor } from './types';
import type { Tab, ThemeConfig } from './types';
import { ColabModal, DecisionInbox, Notice, PairModal, themeAsset } from './uiCore';
import { clearOnboardingCompleted, hasCompletedOnboarding, loadOnboardingProgress, markOnboardingCompleted,
  saveOnboardingProgress } from './onboarding';
import './style.css';
import './controls.css';
import './shellActions.css';
import TopbarTools from './views/TopbarTools';

type NavSlot = ReturnType<typeof extensionSlots>[number];
type RoomTab = 'rooms' | 'automations';

function page(label: Key, short: Key, icon: ComponentType<{ active?: boolean }>,
  load: () => Promise<{ default: ComponentType<SetupActions> }>) {
  return { label, short, icon, view: lazy(load, () => <Notice>{t('loading', { page: t(label) })}</Notice>) };
}

const routes = {
  topology: page('topology', 'map', TopoIcon, () => import('./views/TopologyView')),
  commander: page('commander', 'commander', CmdIcon, () => withScope('commander', import('./views/CommanderView'))),
  rooms: page('rooms', 'rooms', ChatIcon, () => withScope('room', import('./views/RoomView'))),
  automations: page('automations', 'autoShort', Activity, () => withScope('room', import('./views/AutomationsView'))),
  drop: page('drop', 'files', Send, () => withScope('drop', import('./views/DropView'))),
  theme: page('settings', 'settings', Emblem, () => withScope('settings', import('./views/ThemeView'))),
} as const;
const OnboardingModal = lazy(() => withScope('modals', import('./views/OnboardingModal')));
const AddComputeModal = lazy(() => withScope('modals', import('./views/AddComputeModal')));
const SshModal = lazy(() => withScope('modals', import('./views/SshModal')));
const HubConnection = lazy(() => import('./views/HubConnection'));
const CommandPalette = lazy(() => withScope('commander', import('./views/CommandPalette')));

function notifyCount(pending_count: number) {
  window.dispatchEvent(new CustomEvent('inbox.updated', { detail: { pending_count } }));
}

export function pushTarget(hash: unknown) {
  if (hash === '#inbox') return 'inbox';
  if (typeof hash !== 'string') return;
  const match = /^#commander\?node=([a-z0-9][a-z0-9_-]{0,31})&adapter=([a-z0-9][a-z0-9_-]{0,31})&thread=([A-Za-z0-9][A-Za-z0-9_-]{0,47})$/.exec(hash);
  const sensitive = /ticket|token|authorization|cookie|password|passwd|passphrase|secret|key|bearer|session[_-]?id|\b(?:sk-|gh[pousr]_|eyJ)[\w-]+|[0-9a-f]{32}/i;
  if (!match || match.slice(1).some(id => sensitive.test(id))) return;
  return { node: match[1], adapter: match[2], thread: match[3], workspace: '' };
}

export interface SetupActions {
  onNotice: (message: string) => void;
  onAddCompute: () => void;
  onAddPeripheral: () => void;
  onOpenColab: () => void;
  onOpenPair: () => void;
  onReopenOnboarding?: () => void;
}

class ViewBoundary extends Component<{ children: ComponentChildren }, { failed?: boolean }> {
  static getDerivedStateFromError() { return { failed: true }; }
  render() {
    return this.state.failed ? <div class="panel stack">
      <Notice error>{t('pageError')}</Notice>
      <button type="button" onClick={() => location.reload()}>{t('reload')}</button>
    </div> : this.props.children;
  }
}

export function viewTab(tab: Tab, hash: string): Tab | RoomTab {
  return hash === '#rooms' ? 'rooms' : hash === '#automations' ? 'automations' : tab;
}

export function shellMode(tab: Tab | RoomTab) {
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
  return count > 0 ? <b class="nav-count" aria-label={t('unread', { count })}>{count}</b> : null;
}

export function isMobileClient(client: { userAgentData?: { mobile?: boolean }; userAgent?: string } = navigator) {
  return client.userAgentData?.mobile === true || /Mobile|Android|iPhone|iPad/i.test(client.userAgent ?? '');
}

export function roomNavTabs(compact: boolean, opts: {
  mobileClient: boolean; ready: boolean; demo: boolean; canCheck: boolean; roomsUnavailable: boolean;
}): RoomTab[] {
  if (compact || opts.mobileClient) return [];
  if (opts.demo || opts.canCheck) return ['rooms', 'automations'];
  return opts.ready && !opts.roomsUnavailable ? ['rooms'] : [];
}

export function navLayout(slots: readonly (NavSlot | RoomTab)[], compact: boolean) {
  return compact
    ? ['topology', ...slots.slice(0, 1), 'commander', ...slots.slice(1, 2), 'drop', ...slots.slice(2)] as const
    : ['topology', 'commander', ...slots, 'drop'] as const;
}

export function homeHash(hash: string, start: ThemeConfig['start_tab'], nodeCount: number) {
  if (hash && hash !== '#') return hash;
  return start === 'commander' || (start === 'auto' && nodeCount === 1) ? '#commander' : '#topology';
}

export default function App() {
  const mobile = useMedia('(max-width:890px)');
  const showShortcut = useMedia(native ? '(min-width:1240px)' : '(min-width:1120px)');
  const tab = useStore(state => viewTab(state.tab, location.hash));
  const theme = useStore(state => state.theme);
  const [locale, setLanguage] = useState(language);
  useEffect(() => {
    const sync = () => void setLocale(theme.locale).then(setLanguage);
    sync();
    if (theme.locale !== 'auto') return;
    window.addEventListener('languagechange', sync);
    return () => window.removeEventListener('languagechange', sync);
  }, [theme.locale]);
  const ready = useStore(state => Boolean(state.mesh));
  const localSetup = useStore(state => state.mesh?.local_setup === true);
  const canCheck = useStore(state => state.mesh?.can_check_update === true);
  const roomsUnavailable = useStore(state => state.roomsUnavailable);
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
  const [opening, setOpening] = useState(!location.hash || location.hash === '#');
  const [palette, setPalette] = useState(false);
  const [inbox, setInbox] = useState(false);
  const [addMenu, setAddMenu] = useState(false);
  const addMenuRef = useRef<HTMLDivElement>(null);
  const addTrigger = useRef<HTMLButtonElement>(null);
  const [dialog, setDialog] = useState<'compute' | 'colab' | 'pair' | 'ssh'>();
  const [notice, setNotice] = useState('');
  const [onboarded, setOnboarded] = useState(hasCompletedOnboarding);
  const [progress, setProgress] = useState(() => loadOnboardingProgress(tab === 'theme'));
  const { step: onboardingStep, paused: onboardingPaused } = progress;
  const setOnboardingPaused = (paused: boolean) =>
    setProgress(current => current.paused === paused ? current : { ...current, paused });
  const pauseOnboarding = () => { if (!onboarded) setOnboardingPaused(true); };
  const finishOnboarding = () => { markOnboardingCompleted(); setOnboarded(true); };
  const reopenOnboarding = () => {
    clearOnboardingCompleted();
    setProgress({ step: 0, paused: false });
    setOnboarded(false);
  };
  useEffect(() => {
    saveOnboardingProgress(onboarded ? undefined : progress);
  }, [onboarded, progress]);

  // Pause on navigation, not while Settings is mounted: resume and reopen work there too.
  useEffect(() => {
    if (onboarded) return;
    const onHashChange = () => { if (tabFromHash(location.hash) === 'theme') setOnboardingPaused(true); };
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, [onboarded]);

  const canAdd = ready && localSetup && !demo && !switching;
  const openSettings = () => { setAddMenu(false); pauseOnboarding(); location.hash = '#settings'; };
  const openExtensionSetup = () => {
    pauseOnboarding();
    setDialog(undefined);
    location.hash = '#settings/extensions';
  };
  const setupActions: SetupActions = {
    onNotice: setNotice,
    onAddCompute: () => setDialog('compute'),
    onAddPeripheral: openExtensionSetup,
    onOpenColab: () => setDialog('colab'),
    onOpenPair: () => setDialog('pair'),
    onReopenOnboarding: reopenOnboarding,
  };
  const closeDialog = () => setDialog(undefined);
  const preset = Object.hasOwn(presets, theme.preset) ? theme.preset : 'dark';
  const wallpaper = themeAsset(wallpaperFor(theme, preset));
  const Active = Object.hasOwn(routes, tab) ? routes[tab as keyof typeof routes].view : undefined;
  const navSlots = !demo && !switching && extensions.length ? extensionSlots(extensions, { kind: 'nav_tab' }) : [];

  useEffect(() => {
    const onClickAway = (event: PointerEvent) => {
      if (event.target instanceof Node && !addMenuRef.current?.contains(event.target)) setAddMenu(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      const modifier = (event.ctrlKey || event.metaKey) && !event.altKey;
      const settingsShortcut = modifier && event.key === ',';
      const modal = document.querySelector('dialog[open]');
      if (event.defaultPrevented || (modal && !(settingsShortcut && modal.querySelector('.onboarding')))) return;
      if (modifier && !event.shiftKey && event.key.toLowerCase() === 'k') {
        event.preventDefault();
        setAddMenu(false);
        setPalette(true);
      } else if (settingsShortcut) {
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
  }, [addMenu, onboarded]);

  useEffect(() => {
    if (!canAdd) { setAddMenu(false); setDialog(undefined); }
  }, [canAdd, epoch]);

  async function chooseTheme(patch: Partial<ThemeConfig>) {
    if (themeBusy || switching || !ready) return;
    setThemeBusy(true); setThemeError('');
    try {
      await mutateTheme(epoch, () => writeTheme(patch));
    } catch (error) { setThemeError(errorText(error)); }
    finally { setThemeBusy(false); }
  }

  function syncRoute() {
    const { nodes, theme, demo, mesh, meshError, switching } = getState();
    const hash = location.hash;
    let next = hash === '#mesh' || (demo && hash.startsWith('#ext/'))
      ? '#topology' : homeHash(hash, theme.start_tab, nodes.length);
    if (hash === '#inbox' || hash.startsWith('#commander?')) {
      if (!mesh || meshError || switching) return;
      const target = pushTarget(hash);
      next = '#topology';
      if (!demo && target) {
        setInbox(target === 'inbox');
        if (target !== 'inbox' && nodes.some(node => node.id === target.node &&
            node.adapters.some(agent => agent.id === target.adapter))) {
          selectCommander({ ...target, intent: 'chat' });
          next = '#commander';
        }
      }
    }
    if (hash !== next) history.replaceState(history.state, '', next);
    syncTab();
    setOpening(false);
  }

  useEffect(() => {
    const abort = new AbortController();
    const refresh = () => {
      void refreshMesh(abort.signal);
      if (getState().themeError) void refreshTheme(abort.signal);
    };
    if (!opening) syncRoute();
    refresh();
    const timer = setInterval(refresh, 20_000);
    const wake = () => { if (!getState().mesh || getState().themeError) refresh(); };
    const visible = () => { if (document.visibilityState === 'visible') wake(); };
    addEventListener('hashchange', syncRoute);
    window.addEventListener('online', wake);
    document.addEventListener('visibilitychange', visible);
    return () => {
      abort.abort(); clearInterval(timer); removeEventListener('hashchange', syncRoute);
      window.removeEventListener('online', wake); document.removeEventListener('visibilitychange', visible);
    };
  }, []);
  useEffect(() => {
    if (!ready || switching) return;
    const abort = new AbortController();
    const close = connectEvents(epoch);
    void refreshTheme(abort.signal).then(() => { if (!abort.signal.aborted) syncRoute(); });
    if (!demo) void refreshExtensions(abort.signal);
    return () => { abort.abort(); close(); };
  }, [ready, switching, epoch, demo]);
  useEffect(() => {
    if (!opening) return;
    const fallback = setTimeout(syncRoute, 2000);
    return () => clearTimeout(fallback);
  }, [opening]);
  useEffect(() => {
    if (demo && location.hash.startsWith('#ext/')) syncRoute();
    if (demo) { setInbox(false); setNotice(''); }
  }, [demo]);
  useEffect(() => {
    if (connection !== 'live' || !getState().extensionsError) return;
    const abort = new AbortController();
    void refreshExtensions(abort.signal);
    return () => abort.abort();
  }, [connection]);
  useEffect(() => {
    document.documentElement.lang = locale;
    document.title = pending ? t('titlePending', { pending }) : 'HyperADE';
  }, [locale, pending]);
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

  const compact = mobile;
  const tabs = roomNavTabs(compact, { mobileClient: isMobileClient(), ready, demo, canCheck, roomsUnavailable });
  const items = navLayout([...tabs, ...navSlots], compact);
  const nav = (
    <nav class={compact ? 'mobile-tabs' : undefined}
      style={compact ? { '--tab-count': items.length } : undefined} aria-label={t('mainNav')}>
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
          {id === 'commander' && pending > 0 && <b class="nav-count" aria-label={t('approvalsPending', { pending })}>{pending}</b>}
        </button>;
      })}
    </nav>
  );

  return <div class={'app' + shellMode(tab)
    + (mobile ? ' is-mobile' : '') + (native ? ' desktop-shell' : '')} data-wallpaper={Boolean(wallpaper)}>
    <a href="#main" class="skip-link" onClick={event => { event.preventDefault(); document.getElementById('main')?.focus(); }}>{t('skip')}</a>
    <header class={native ? 'top native-top' : 'top'} onMouseDown={e => titleMouse(e, 'drag')} onDblClick={e => titleMouse(e, 'maximize')}>
      <a class="brand" href="#topology"><img src="/pick.svg" alt=""/><b>Hyper <span>ADE</span></b><small>v1.0.1</small></a>
      {!mobile && nav}
      <div class="top-right">
        {showShortcut && <button type="button" class="chip" aria-haspopup="dialog" aria-keyshortcuts="Control+k Meta+k"
          title={t('commandPalette')} aria-label={t('commandPalette')} onClick={() => setPalette(true)}>
          {t(navigator.platform.startsWith('Mac') ? 'commandKeyMac' : 'commandKey')}
        </button>}
        {canAdd && <div class="add-menu-wrap" ref={addMenuRef}>
          <button ref={addTrigger} type="button" class="primary"
            aria-expanded={addMenu} aria-controls={addMenu ? 'shell-add-menu' : undefined}
            onClick={() => setAddMenu(value => !value)}>{t('add')}</button>
          {addMenu && <div class="shell-add-menu" id="shell-add-menu" role="group" aria-label={t('addDevice')}>
            {([
              [t('addCompute'), setupActions.onAddCompute],
              [t('addColab'), setupActions.onOpenColab],
              [t('addSsh'), () => setDialog('ssh')],
              [t('addPlugin'), setupActions.onAddPeripheral],
              [t('pairHosts'), setupActions.onOpenPair],
            ] as const).map(([label, action]) => <button key={label} type="button" onClick={() => {
              setAddMenu(false); addTrigger.current?.focus(); action();
            }}>{label}</button>)}
          </div>}
        </div>}
        <TopbarTools preset={preset} mobile={mobile} disabled={!ready || switching || themeBusy}
          inSettings={tab === 'theme'} openSettings={openSettings} chooseTheme={chooseTheme}/>
      </div>
      <WindowControls/>
    </header>
    {native && <HubConnection/>}
    <main id="main" tabIndex={-1}>
        {canAdd && !onboarded && onboardingPaused && !dialog && !inbox && <div class="onboarding-banner row spread wrap">
          <strong role="status">{t('onboardingPaused', { step: onboardingStep + 1 })}</strong>
          <div class="row wrap">
            <button type="button" class="primary" onClick={() => setOnboardingPaused(false)}>{t('resumeOnboarding')}</button>
            <button type="button" class="ghost" onClick={finishOnboarding}>{t('dismissOnboarding')}</button>
          </div>
        </div>}
        {waiting && !switching && <button class="approval-jump" type="button" onClick={() => jumpToApproval(waiting)}>{t('waiting')}</button>}
        {(modeError || themeError) && <Notice error>{modeError || themeError}</Notice>}
        {notice && !demo && <Notice>{notice} <button type="button" class="chip" onClick={() => setNotice('')}>{t('close')}</button></Notice>}
        {meshError && <div class="row wrap"><Notice error>{meshError}</Notice><button type="button" onClick={() => void refreshMesh()}>{t('reconnect')}</button></div>}
        {switching ? <Notice>{t('switching')}</Notice> : opening ? null : <ViewBoundary key={`${tab}:${epoch}`}>
          {Active ? <Active {...setupActions}/>
            : navSlots.some(slot => slot.key === tab) ? <ExtensionHost kind="nav_tab" tab={tab} extensions={extensions}/>
            : <Notice>{t('tabUnavailable')}<a href="#topology">{t('backMap')}</a></Notice>}
        </ViewBoundary>}
    </main>
    {mobile && nav}
    {inbox && ready && !demo && !switching &&
      <DecisionInbox revision={pending} localSetup={localSetup} onCount={notifyCount} close={() => setInbox(false)}/>}
    {palette && !switching &&
      <CommandPalette close={() => setPalette(false)} chooseTheme={chooseTheme} disabled={!ready || themeBusy}
        setup={canAdd ? setupActions : undefined} slots={items}/>}
    {canAdd && <>
      {!onboarded && <OnboardingModal open={!onboardingPaused && !dialog && !inbox} onComplete={finishOnboarding} onPause={pauseOnboarding}
        step={onboardingStep} onStepChange={step => setProgress({ step, paused: false })} disabled={themeBusy} chooseTheme={chooseTheme}
        onAddCompute={setupActions.onAddCompute} onOpenPair={setupActions.onOpenPair}/>}
      {dialog === 'compute' && <AddComputeModal close={closeDialog} onOpenColab={setupActions.onOpenColab}
        onLoadPlugin={openExtensionSetup}/>}
      {dialog === 'pair' && <PairModal close={closeDialog} onNotice={setNotice} onOpenColab={setupActions.onOpenColab}/>}
      {dialog === 'colab' && <ColabModal close={closeDialog} onNotice={setNotice}/>}
      {dialog === 'ssh' && <SshModal close={closeDialog} onNotice={setNotice}/>}
    </>}
  </div>;
}
