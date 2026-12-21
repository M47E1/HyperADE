import { t, setLocale, language, withScope, type Key } from './i18n';
import { Component } from 'preact';
import type { ComponentChildren, ComponentType } from 'preact';
import { useEffect, useState } from 'preact/hooks';
import { errorText, writeTheme } from './api';
import { ExtensionHost, extensionSlots } from './extensions';
import { Emblem } from './hud';
import { lazy, lazyView, useMedia } from './kit';
import { native, titleMouse, WindowControls, post, reloadWindow } from './native';
import { Activity, ChatIcon, CmdIcon, SearchIcon, Send, TopoIcon } from './icons';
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
import { useTopbarTools } from './views/TopbarTools';

type NavSlot = ReturnType<typeof extensionSlots>[number];
type RoomTab = 'rooms' | 'automations';

function page(label: Key, short: Key, icon: ComponentType<{ active?: boolean }>,
  load: () => Promise<{ default: ComponentType<SetupActions> }>) {
  return { label, short, icon, view: lazy(load, () => <Notice>{t('loading', { page: t(label) })}</Notice>) };
}

const routes = {
  topology: page('topology', 'map', TopoIcon, () => import('./views/TopologyView')),
  commander: page('commander', 'commander', CmdIcon, () => withScope('commander', import('./views/CommanderView'))),
  rooms: page('rooms', 'roomsShort', ChatIcon, () => withScope('room', import('./views/RoomView'))),
  automations: page('automations', 'autoShort', Activity, () => withScope('room', import('./views/AutomationsView'))),
  drop: page('drop', 'files', Send, () => withScope('drop', import('./views/DropView'))),
  theme: page('settings', 'settings', Emblem, () => withScope('settings', import('./views/ThemeView'))),
} as const;
const OnboardingModal = lazy(() => withScope('modals', import('./views/OnboardingModal')));
const AddHubModal = lazy(() => withScope('modals', import('./views/AddHubModal')));
const AddComputeModal = lazy(() => withScope('modals', import('./views/AddComputeModal')));
const SshModal = lazy(() => withScope('modals', import('./views/SshModal')));
const QrModal = lazy(() => withScope('modals', import('./views/QrModal')));
const hubTools = () => import('./views/HubConnection');
const HubConnection = lazy(hubTools);
const ExtensionTab = lazyView(() => hubTools().then(m => m.ExtensionTab));

const UpdateModal = lazy(() => withScope('modals', import('./views/UpdateModal')));

export function pushTarget(hash: unknown) {
  if (hash === '#inbox') return 'inbox';
  if (typeof hash !== 'string') return;
  const match = /^#commander\?node=([a-z0-9][a-z0-9_-]{0,31})&adapter=([a-z0-9][a-z0-9_-]{0,31})&thread=([A-Za-z0-9][A-Za-z0-9_-]{0,47})$/.exec(hash);
  const sensitive = /ticket|token|authorization|cookie|password|passwd|passphrase|secret|key|bearer|session[_-]?id|\b(?:sk-|gh[pousr]_|eyJ)[\w-]+|[0-9a-f]{32}/i;
  if (!match || match.slice(1).some(id => sensitive.test(id))) return;
  return { node: match[1], adapter: match[2], thread: match[3], workspace: '' };
}

const safeTargetId = (value: unknown, max: number) =>
  typeof value === 'string' && value.length <= max && /^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$/.test(value);

export function automationTargetHash(detail: Record<string, unknown> | undefined): string {
  if (!detail || typeof detail !== 'object') return '#automations';
  const kind = detail.target_kind ?? detail.target_type ?? detail.targetType ?? detail.kind;
  const node = detail.node_id ?? detail.node;
  const adapter = detail.adapter_id ?? detail.adapter;
  const thread = detail.thread_id ?? detail.thread;
  if (kind === 'thread' && safeTargetId(node, 32) && safeTargetId(adapter, 32) && safeTargetId(thread, 48)) {
    const candidate = `#commander?node=${node}&adapter=${adapter}&thread=${thread}`;
    if (pushTarget(candidate)) return candidate;
  }
  if (kind === 'room') return '#rooms';
  return '#automations';
}

export function isAllowedNavigateHash(hash: unknown): hash is string {
  if (typeof hash !== 'string' || !hash.startsWith('#')) return false;
  if (['#topology', '#commander', '#rooms', '#automations', '#drop', '#inbox', '#theme', '#settings'].includes(hash)) return true;
  if (/^#settings\/(?:general|agents|compute|extensions|appearance)$/.test(hash)) return true;
  if (/^#ext\/[a-z0-9][a-z0-9_-]{0,31}\/\d+$/.test(hash)) return true;
  return Boolean(pushTarget(hash));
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
  if (tab === 'rooms') return ' is-rooms';
  return tab === 'drop' ? ' is-ops' : '';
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

type NavPage = 'topology' | 'commander' | 'drop' | NavSlot | RoomTab;
export function navLayout(slots: readonly (NavSlot | RoomTab)[], compact: boolean): readonly (NavPage | null)[];
// Keep this overload last: CommandPalette uses ReturnType<typeof navLayout> for pages only.
export function navLayout(slots: readonly (NavSlot | RoomTab)[], compact: true): readonly NavPage[];
export function navLayout(slots: readonly (NavSlot | RoomTab)[], compact: boolean): readonly (NavPage | null)[] {
  return compact
    ? ['topology', ...slots.slice(0, 1), 'commander', ...slots.slice(1, 2), 'drop', ...slots.slice(2)]
    : ['topology', 'commander', ...slots, 'drop', null];
}

export function homeHash(hash: string, start: ThemeConfig['start_tab'], nodeCount: number) {
  if (hash && hash !== '#') return hash;
  return start === 'commander' || (start === 'auto' && nodeCount === 1) ? '#commander' : '#topology';
}

export default function App() {
  const mobile = useMedia('(max-width:890px)');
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
  const offline = useStore(state => state.hubOffline);
  const meshError = useStore(state => (!native || state.hubStatus === 'connected') && state.meshError);
  const failure = meshError !== false && (offline ? t('hubLost') : meshError);
  const modeError = useStore(state => state.modeError);
  const pending = useStore(state => state.pendingApprovals);
  const extensions = useStore(state => state.extensions);
  const waiting = useStore(waitingElsewhere);
  const [themeBusy, setThemeBusy] = useState(false);
  const [themeError, setThemeError] = useState('');
  useEffect(() => setThemeError(''), [tab, offline]);
  const [opening, setOpening] = useState(!location.hash || location.hash === '#');
  const [inbox, setInbox] = useState(false);
  const [dialog, setDialog] = useState<'add' | 'compute' | 'colab' | 'pair' | 'ssh' | 'qr'>();
  const [focusSearch, setFocusSearch] = useState(false);
  const [notice, setNotice] = useState('');
  const [autoNotice, setAutoNotice] = useState<{ text: string; hash: string; error?: boolean }>();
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
  const openSettings = () => {
    pauseOnboarding();
    if (location.hash === '#settings') window.dispatchEvent(new Event('settings-reset'));
    else location.hash = '#settings';
  };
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
  const openStartHub = (search: boolean) => { setFocusSearch(search); setDialog('add'); };
  const closeDialog = () => { setDialog(undefined); setFocusSearch(false); };
  const preset = Object.hasOwn(presets, theme.preset) ? theme.preset : 'dark';
  const wallpaper = themeAsset(wallpaperFor(theme, preset));
  const Active = Object.hasOwn(routes, tab) ? routes[tab as keyof typeof routes].view : undefined;
  const navSlots = !demo && !switching && extensions.length ? extensionSlots(extensions, { kind: 'nav_tab' }) : [];

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return;
      const modifier = (event.ctrlKey || event.metaKey) && !event.altKey;
      const key = modifier && !event.shiftKey && event.key.toLowerCase();
      if ((event.key === 'F5' || key === 'r') && native) {
        event.preventDefault();
        if (!event.repeat) reloadWindow();
        return;
      }
      const settingsShortcut = modifier && event.key === ',';
      const modal = document.querySelector('dialog[open]');
      if (modal && !(settingsShortcut && modal.querySelector('.onboarding'))) return;
      if (key === 'k') {
        event.preventDefault();
        openStartHub(true);
      } else if (settingsShortcut) {
        event.preventDefault();
        openSettings();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [onboarded]);

  useEffect(() => {
    if (!canAdd) setDialog(current => current === 'add' ? current : undefined);
  }, [canAdd]);
  useEffect(() => {
    setDialog(undefined);
    setFocusSearch(false);
  }, [epoch]);

  useEffect(() => {
    const onNavigateHash = (event: Event) => {
      const hash = (event as CustomEvent).detail?.hash;
      if (isAllowedNavigateHash(hash)) location.hash = hash;
    };
    const onAutomationFinished = (event: Event) => {
      const detail = (event as CustomEvent).detail as Record<string, unknown> | undefined;
      if (!detail || detail.notify_desktop === false) return;
      try { if (localStorage.getItem('hyperade-desktop-notify') === '0') return; } catch { /* default enabled */ }
      const name = typeof detail.auto_name === 'string' && detail.auto_name.trim()
        ? detail.auto_name.trim()
        : typeof detail.name === 'string' && detail.name.trim() ? detail.name.trim() : t('automations');
      const ok = detail.status === 'ok';
      const title = t(ok ? 'autoNotifyDoneTitle' : 'autoNotifyFailTitle', { name });
      const body = typeof detail.summary === 'string' && detail.summary.trim()
        ? detail.summary.trim().slice(0, 140)
        : typeof detail.error === 'string' && detail.error.trim()
          ? detail.error.trim().slice(0, 140)
          : t(ok ? 'autoNotifyDoneBody' : 'autoNotifyFailBody');
      const hash = automationTargetHash(detail);
      if (native) {
        post('desktop_notify:' + JSON.stringify({ title, body, error: !ok, hash }));
      } else {
        if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
          try {
            const note = new Notification(title, { body });
            note.onclick = () => { window.focus?.(); location.hash = hash; note.close(); };
          } catch { /* Browser may disallow Notification constructor. */ }
        }
        setAutoNotice({ text: title, hash, error: !ok });
      }
    };
    window.addEventListener('hyperade:navigate-hash', onNavigateHash);
    window.addEventListener('automation.run_finished', onAutomationFinished);
    return () => {
      window.removeEventListener('hyperade:navigate-hash', onNavigateHash);
      window.removeEventListener('automation.run_finished', onAutomationFinished);
    };
  }, []);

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
    const wake = () => {
      const state = getState();
      if (!state.mesh || state.meshError || state.themeError) refresh();
      if (state.mesh && !state.demo && state.extensionsError) void refreshExtensions(abort.signal);
    };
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
    if (demo) { setNotice(''); setAutoNotice(undefined); }
  }, [demo]);
  useEffect(() => {
    if (connection !== 'live') return;
    const abort = new AbortController();
    if (getState().themeError) void refreshTheme(abort.signal);
    if (getState().extensionsError) void refreshExtensions(abort.signal);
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

  const { buttons, update, inboxReady, setInboxCount } = useTopbarTools({
    preset, mobile, disabled: !ready || offline || switching || themeBusy, inSettings: tab === 'theme', openSettings, chooseTheme, setInbox,
  });
  const compact = mobile;
  const tabs = roomNavTabs(compact, { mobileClient: isMobileClient(), ready, demo, canCheck, roomsUnavailable });
  const items = navLayout([...tabs, ...navSlots], compact);
  const nav = (
    <nav class={compact ? 'mobile-tabs' : undefined}
      style={compact ? { '--tab-count': items.length } : undefined} aria-label={t('mainNav')}>
      {items.map(item => {
        if (item === null) return <a class="nav-empty-slot" href={demo ? '#settings' : '#settings/extensions'}
          title={t('extensionSlot')} aria-label={t('extensionSlot')}>
          <svg viewBox="0 0 84 30" stroke="currentColor" fill="none" aria-hidden="true">
            <path stroke-dasharray="4 3" stroke-width="1.25" d="M7 1H83V23L77 29H1V7Z"/>
            <path stroke-width="1.8" stroke-linecap="round" d="M16 15h8m-4-4v8"/>
          </svg>
          <span>{t('extSlotLabel')}</span>
        </a>;
        if (typeof item !== 'string') return <ExtensionTab key={item.key} item={item} compact={compact} active={item.key === tab}/>;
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
      <a class="brand" href="#topology"><img src="/pick.svg" alt=""/><b>Hyper <span>ADE</span></b><small>v1.3.0</small></a>
      {!mobile && nav}
      <div class="top-right">
        <div class="add-menu-wrap">
          <button type="button" class="primary start-hub-btn" aria-haspopup="dialog" aria-keyshortcuts="Control+k Meta+k"
            title={t('startHubTooltip')} onClick={() => openStartHub(false)}>
            <SearchIcon size={15}/><span>{t('startHub')}</span>
          </button>
        </div>
        {buttons}
      </div>
      <WindowControls/>
    </header>
    {native && <HubConnection/>}
    <main key={tab} id="main" tabIndex={-1}>
        {canAdd && !onboarded && onboardingPaused && !dialog && !inbox && <div class="onboarding-banner row spread wrap">
          <strong role="status">{t('onboardingPaused', { step: onboardingStep + 1 })}</strong>
          <div class="row wrap">
            <button type="button" class="primary" onClick={() => setOnboardingPaused(false)}>{t('resumeOnboarding')}</button>
            <button type="button" class="ghost" onClick={finishOnboarding}>{t('dismissOnboarding')}</button>
          </div>
        </div>}
        {waiting && !switching && <button class="approval-jump" type="button" onClick={() => jumpToApproval(waiting)}>{t('waiting')}</button>}
        {!offline && (modeError || themeError) && <Notice error>{modeError || themeError}</Notice>}
        {notice && !demo && <Notice>{notice} <button type="button" class="chip" onClick={() => setNotice('')}>{t('close')}</button></Notice>}
        {autoNotice && !demo && <Notice error={autoNotice.error}>{autoNotice.text} <a href={autoNotice.hash} onClick={() => setAutoNotice(undefined)}>{t('autoNotifyOpen')}</a> <button type="button" class="chip" onClick={() => setAutoNotice(undefined)}>{t('close')}</button></Notice>}
        {failure && <div class="row wrap"><Notice error>{failure}</Notice><button type="button" onClick={() => void refreshMesh()}>{t('reconnect')}</button></div>}
        {switching ? <Notice>{t('switching')}</Notice> : opening ? null : <ViewBoundary key={`${tab}:${epoch}`}>
          {Active ? <Active {...setupActions}/>
            : navSlots.some(slot => slot.key === tab) ? <ExtensionHost kind="nav_tab" tab={tab} extensions={extensions}/>
            : <Notice>{t('tabUnavailable')}<a href="#topology">{t('backMap')}</a></Notice>}
        </ViewBoundary>}
    </main>
    {mobile && nav}
    {!mobile && tab !== 'topology' && <span class="app-version-badge" aria-label={t('footer')}>{t('footer')}</span>}
    {update && <UpdateModal {...update}/>}
    {inbox && inboxReady &&
      <DecisionInbox revision={pending} localSetup={localSetup} onCount={setInboxCount} close={() => setInbox(false)}/>}
    {dialog === 'add' && !switching && <AddHubModal close={closeDialog} canAdd={canAdd} focusSearch={focusSearch}
      disabled={!ready || offline || switching || themeBusy} chooseTheme={chooseTheme}
      setup={canAdd ? setupActions : undefined} slots={items.filter(item => item !== null)}
      onOpenPair={setupActions.onOpenPair} onOpenQr={() => setDialog('qr')} onOpenSsh={() => setDialog('ssh')}
      onOpenColab={setupActions.onOpenColab} onAddCompute={setupActions.onAddCompute}
      onAddPeripheral={openExtensionSetup}/>}
    {canAdd && <>
      {!onboarded && <OnboardingModal open={!onboardingPaused && !dialog && !inbox} onComplete={finishOnboarding} onPause={pauseOnboarding}
        step={onboardingStep} onStepChange={step => setProgress({ step, paused: false })} disabled={themeBusy} chooseTheme={chooseTheme}
        onAddCompute={setupActions.onAddCompute} onOpenPair={setupActions.onOpenPair}/>}
      {dialog === 'compute' && <AddComputeModal close={closeDialog} onOpenColab={setupActions.onOpenColab}
        onLoadPlugin={openExtensionSetup}/>}
      {dialog === 'pair' && <PairModal close={closeDialog} onNotice={setNotice} onOpenColab={setupActions.onOpenColab}/>}
      {dialog === 'colab' && <ColabModal close={closeDialog} onNotice={setNotice}/>}
      {dialog === 'ssh' && <SshModal close={closeDialog} onNotice={setNotice}/>}
      {dialog === 'qr' && <QrModal close={closeDialog}/>}
    </>}
  </div>;
}
