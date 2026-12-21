import { language, t, type Key, type Locale, withScope } from '../i18n';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { errorText, writeTheme } from '../api';
import { uploadTheme } from '../routeApi';
import { CheckIcon, Files, Search, UploadIcon } from '../openIcons';
import { searchSettings } from './settingsSearch';
import { isNative } from '../native';
import { getState, mutateTheme, useStore } from '../state';
import { commercial, presets, settingsSectionFromHash, spriteFamily, spriteUrl } from '../types';
import type { Preset, SettingsSection, SpriteMood, ThemeConfig, ThemeUploadKind } from '../types';
import type { SetupActions } from '../App';
import { NodeIcon, Notice, PageHeading, themeAsset } from '../ui';
import { Emblem } from '../hud';
import { Smartphone } from '../IconsExtra';
import { SetupPanel } from './SetupPanel';
import { NotifyPanel } from './NotifyPanel';
import { ComposerSettings, DesktopPreferences } from './DesktopPreferences';
import { autoCheckUpdates, saveAutoCheckUpdates } from '../updatePreferences';
import './theme.css';

const QrModal = lazy(() => withScope('modals', import('./QrModal')));
const SshModal = lazy(() => withScope('modals', import('./SshModal')));
const ComputeModal = lazy(() => withScope('modals', import('./ComputeModal')));
const ExtensionsHub = lazy(() => import('./ExtensionsHub'));
const LicenseModal = lazy(() => import('./LicenseModal'));
const choices = Object.keys(presets) as Preset[];
const accept = 'image/png,image/jpeg,image/webp';
const mcpConfigs = {
  portable: JSON.stringify({
    mcpServers: { hyperade: { command: 'python3', args: ['hyperade.py', 'mcp'] } },
  }, null, 2),
  source: JSON.stringify({
    mcpServers: { hyperade: { command: 'python3', args: ['scripts/hyperade.py', 'mcp'] } },
  }, null, 2),
} as const;
type McpMode = keyof typeof mcpConfigs;

function PortraitImage({ src }: { src: string }) {
  const [status, setStatus] = useState<'pending' | 'loaded' | 'failed'>('pending');
  return <>{status !== 'loaded' && <Emblem/>}{status !== 'failed' && <img src={src} alt="" decoding="async"
    hidden={status !== 'loaded'} onLoad={() => setStatus('loaded')} onError={() => setStatus('failed')}/>}</>;
}

function Portrait({ theme }: { theme: ThemeConfig }) {
  const { sprite_enabled, sprite_model, sprite_mood } = theme;
  const src = spriteUrl(sprite_enabled, sprite_model, sprite_mood === 'idle' ? 'smile' : sprite_mood);
  return <span class="portrait preview-bust" style={{ '--unit': spriteFamily(sprite_model)[1] }} aria-hidden="true">
    {src ? <PortraitImage key={src} src={src}/> : <Emblem/>}
  </span>;
}

export default function ThemeView({ onAddCompute, onOpenColab, onAddPeripheral, onOpenPair, onReopenOnboarding }: Partial<SetupActions>) {
  const settingsNav: ReadonlyArray<readonly [SettingsSection, string]> = [
    ['general', t('navGeneral')],
    ['appearance', t('navAppearance')],
    ['compute', t('navCompute')],
    ['agents', t('navAgents')],
    ['extensions', t('navExtensions')],
  ];
  const sectionAliases: Record<SettingsSection, string> = {
    general: t('general'),
    agents: t('agentSettings'),
    compute: t('computeSettings'),
    extensions: t('extensionSettings'),
    appearance: t('appearance'),
  };
  const theme = useStore(state => state.theme);
  const nodes = useStore(state => state.nodes);
  const demo = useStore(state => state.demo);
  const offline = useStore(state => state.hubOffline);
  const ready = useStore(state => Boolean(state.mesh)) && !offline;
  const localSetup = useStore(state => state.mesh?.local_setup === true);
  const switching = useStore(state => state.switching);
  const canCheckUpdate = useStore(state => state.mesh?.can_check_update === true);
  const readError = useStore(state => state.themeError);
  const epoch = useStore(state => state.epoch);
  const [selected, setSelected] = useState('');
  const [wall, setWall] = useState<Preset | 'global'>('global');
  const [busy, setBusy] = useState(false);
  const [qrOpen, setQrOpen] = useState(false);
  const [sshOpen, setSshOpen] = useState(false);
  const [licenseOpen, setLicenseOpen] = useState(false);
  const [computeNode, setComputeNode] = useState('');
  const [hash, setHash] = useState(location.hash);
  const section = settingsSectionFromHash(hash);
  const content = useRef<HTMLDivElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const pendingTarget = useRef<{ section: SettingsSection; targetId: string } | null>(null);
  const flashTimer = useRef<number>();
  const [jumpTick] = useState(0);
  const [query, setQuery] = useState('');
  const [expandAdvanced, setExpandAdvanced] = useState(false);
  const [feedback, setFeedback] = useState<{ section: SettingsSection; key?: Key; message?: string; error?: boolean }>();
  const [autoUpdate, setAutoUpdate] = useState(autoCheckUpdates);
  const [updateSaved, setUpdateSaved] = useState<boolean>();
  const [mcpMode, setMcpMode] = useState<McpMode>('portable');
  const [mcpCopy, setMcpCopy] = useState('');
  const mcpCopySeq = useRef(0);
  const mcpModeRef = useRef<McpMode>(mcpMode);
  mcpModeRef.current = mcpMode;
  const mcpConfig = mcpConfigs[mcpMode];
  const node = nodes.find(item => item.id === selected) ?? nodes[0];
  const disabled = !ready || switching || busy;
  const canAdd = ready && localSetup && !demo && !switching;
  const computeNodes = nodes.filter(item => item.compute || (item.kind === 'ephemeral' && item.capabilities?.compute));
  const wallpaper = themeAsset(wall === 'global' ? theme.wallpaper_url : theme.wallpapers?.[wall]);
  const searching = Boolean(query.trim());
  function isSearchEntryVisible(id: string) {
    switch (id) {
      case 'desktop-prefs': return isNative();
      case 'updates': return canCheckUpdate;
      case 'onboarding': return Boolean(canAdd && onReopenOnboarding);
      case 'composer-stt': return canAdd;
      case 'pair-hosts': return Boolean(canAdd && onOpenPair);
      case 'ssh-hosts': return canAdd;
      case 'compute-colab': return Boolean((canAdd && (onAddCompute || onOpenColab)) || computeNodes.length > 0);
      case 'compute-peripheral': return Boolean((canAdd && onAddPeripheral) || computeNodes.length > 0);
      case 'extensions-dirs': return localSetup || demo;
      default: return true;
    }
  }
  const hits = searching ? searchSettings(query, language).filter(item => isSearchEntryVisible(item.id)) : [];
  const hitIds = new Set(hits.map(item => item.id));

  function clearSearch() {
    setQuery('');
    searchInput.current?.focus();
  }

  function resetSection() {
    if (pendingTarget.current) return;
    const panel = content.current;
    if (!panel) return;
    const heading = panel.querySelector<HTMLElement>('h2,h3') ?? panel;
    heading.tabIndex = -1;
    heading.focus({ preventScroll: true });
    panel.scrollTop = 0;
    const main = panel.closest('main');
    if (main) main.scrollTop = 0;
  }

  useLayoutEffect(resetSection, [hash]);
  useEffect(() => {
    const sync = () => setHash(location.hash);
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== '/' || event.ctrlKey || event.metaKey || event.altKey) return;
      const active = document.activeElement as HTMLElement | null;
      if (active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA' || active.tagName === 'SELECT' || active.isContentEditable)) return;
      event.preventDefault();
      searchInput.current?.focus();
    };
    window.addEventListener('hashchange', sync);
    window.addEventListener('settings-reset', resetSection);
    window.addEventListener('keydown', onKey);
    return () => {
      mcpCopySeq.current += 1;
      if (flashTimer.current) clearTimeout(flashTimer.current);
      window.removeEventListener('hashchange', sync);
      window.removeEventListener('settings-reset', resetSection);
      window.removeEventListener('keydown', onKey);
    };
  }, []);

  useEffect(() => {
    const target = pendingTarget.current;
    if (!target || target.section !== section) return;
    pendingTarget.current = null;
    let raf = 0;
    const locate = (tries: number) => {
      const root = content.current;
      if (!root) return;
      let el = root.querySelector<HTMLElement>(`[data-setting-id="${target.targetId}"]`);
      if (el && el.offsetHeight === 0 && el.children.length === 0) {
        el = root.querySelector<HTMLElement>('.panel') ?? root;
      }
      if (!el && tries > 0) {
        raf = requestAnimationFrame(() => locate(tries - 1));
        return;
      }
      if (!el) return;
      el.scrollIntoView({ block: 'center', behavior: 'smooth' });
      el.classList.remove('setting-target-flash');
      void el.offsetWidth;
      el.classList.add('setting-target-flash');
      if (flashTimer.current) clearTimeout(flashTimer.current);
      flashTimer.current = window.setTimeout(() => el?.classList.remove('setting-target-flash'), 1600);
    };
    raf = requestAnimationFrame(() => locate(2));
    return () => cancelAnimationFrame(raf);
  }, [section, jumpTick]);

  useEffect(() => {
    setSshOpen(false);
    setFeedback(undefined);
  }, [canAdd, epoch]);

  async function change(operation: () => Promise<Partial<ThemeConfig>>, message: Key) {
    if (disabled) return;
    setBusy(true);
    setFeedback({ section, key: section === 'general' ? 'savingSettings' : 'savingTheme' });
    try {
      await mutateTheme(epoch, operation);
      if (getState().epoch === epoch) setFeedback({ section, key: message });
    } catch (error) {
      if (getState().epoch === epoch) setFeedback({ section, error: true, message: errorText(error) });
    } finally { setBusy(false); }
  }

  function save(patch: Partial<ThemeConfig>) {
    void change(() => writeTheme(patch), section === 'general' ? 'savedSettings' : 'savedTheme');
  }

  async function copyMcp() {
    const mode = mcpMode;
    const seq = ++mcpCopySeq.current;
    try {
      await navigator.clipboard.writeText(mcpConfig);
      if (mcpModeRef.current === mode && mcpCopySeq.current === seq) setMcpCopy(t('mcpCopied'));
    } catch {
      if (mcpModeRef.current === mode && mcpCopySeq.current === seq) setMcpCopy(t('mcpManual'));
    }
  }

  function upload(kind: ThemeUploadKind, file: File, nodeId?: string) {
    void change(async () => {
      if (kind === 'node_icon' && !nodeId) throw new Error(t('pickNode'));
      const value = await uploadTheme(kind, file, nodeId);
      if (value.ok !== true || !value.theme || !themeAsset(value.url)) throw new Error(t('uploadError'));
      return value.theme;
    }, 'uploaded');
  }

  function renderDeviceConnections(filter?: Set<string>) {
    const showPair = (!filter || filter.has('pair-hosts')) && canAdd && onOpenPair;
    const showQr = !filter || filter.has('qr-access');
    const showSsh = (!filter || filter.has('ssh-hosts')) && canAdd;
    if (!showPair && !showQr && !showSsh) return null;
    return <section class="panel settings-group">
      <header class="settings-group-head">
        <h2>{t('devicesAndConnections')}</h2>
      </header>
      <div class="settings-list">
        {showPair && <div class="setting-row" data-setting-id="pair-hosts">
          <div class="setting-row-meta">
            <strong class="setting-row-title">{t('pairHosts')}</strong>
            <small class="setting-row-desc">{t('pairHostsDesc')}</small>
          </div>
          <div class="setting-row-ctrl">
            <button type="button" onClick={onOpenPair}>{t('pairHosts')}</button>
          </div>
        </div>}
        {showQr && <div class="setting-row" data-setting-id="qr-access">
          <div class="setting-row-meta">
            <strong class="setting-row-title">{t('phone')}</strong>
            <small class="setting-row-desc">{t('qrAccessDesc')}</small>
          </div>
          <div class="setting-row-ctrl">
            <button type="button" onClick={() => setQrOpen(true)}><Smartphone size={14}/>{t('phone')}</button>
          </div>
        </div>}
        {showSsh && <div class="setting-row" data-setting-id="ssh-hosts">
          <div class="setting-row-meta">
            <strong class="setting-row-title">{t('manageSsh')}</strong>
            <small class="setting-row-desc">{t('sshHostsDesc')}</small>
          </div>
          <div class="setting-row-ctrl">
            <button type="button" onClick={() => setSshOpen(true)}>{t('manageSsh')}</button>
          </div>
        </div>}
      </div>
    </section>;
  }

  return <section class="theme-page stack" aria-label={t('settingsCenter')}>
    <PageHeading index={t('setupTag')} title={t('settings')}>{t('settingsHint')}</PageHeading>
    <div class="settings-top-tools stack">
      <div class="settings-search">
        <div class="settings-search-box">
          <Search size={15}/>
          <input ref={searchInput} type="search" value={query} aria-label={t('settingsSearchLabel')}
            placeholder={t('settingsSearchPlaceholder')}
            onInput={event => setQuery(event.currentTarget.value)}
            onKeyDown={event => {
              if (event.key === 'Escape') {
                event.preventDefault();
                setQuery('');
              }
            }}/>
          {query ? <button type="button" class="settings-search-clear" aria-label={t('settingsSearchClear')}
            onClick={clearSearch}>×</button>
            : <kbd class="settings-search-kbd" aria-hidden="true">/</kbd>}
        </div>
      </div>
    </div>
    <div class="settings-shell">
      <nav class="settings-sidebar" aria-label={t('sections')}>
        {settingsNav.map(([id, label]) => <a key={id} href={`#settings/${id}`}
          data-section-alias={sectionAliases[id]}
          aria-current={!searching && section === id ? 'page' : undefined}
          onClick={() => { if (query) setQuery(''); }}>{label}</a>)}
      </nav>
      <div ref={content} class="settings-content stack">
    {!offline && (searching || section === 'general' || section === 'appearance') && readError && <Notice error>{readError}</Notice>}
    {!offline && feedback && (searching || feedback.section === section) && <Notice error={!!feedback.error}>
      {feedback.key ? t(feedback.key) : feedback.message}
    </Notice>}
    {!searching && section === 'general' && <>
      {renderCoreCard()}
      <div data-setting-id="desktop">{isNative() && <DesktopPreferences/>}</div>
      <div data-setting-id="notify"><NotifyPanel demo={demo} ready={ready}/></div>
      <details class="settings-advanced" open={expandAdvanced}
        onToggle={event => setExpandAdvanced(event.currentTarget.open)}>
        <summary>{t('developerAdvanced')}</summary>
        <div class="settings-advanced-body stack">
          <div data-setting-id="composer">{canAdd && <ComposerSettings key={epoch}/>}</div>
          {renderMcpPanel()}
        </div>
      </details>
    </>}
    {!searching && section === 'appearance' && <>
      {renderPresetsPanel()}
      <div class="split-grid">
        {renderSpritesPanel()}
        {renderCustomImagesPanel()}
      </div>
    </>}
    {!searching && section === 'compute' && <>
      {renderDeviceConnections()}
      {renderComputePanel()}
    </>}
    {!searching && section === 'agents' && <div class="stack" data-setting-id="agents">{localSetup || demo
      ? <SetupPanel key="agents" section="agents" ready={ready} demo={demo}/>
      : <Notice>{t('localOnlyHint')}</Notice>}</div>}
    {!searching && section === 'extensions' && <>
      <div data-setting-id="extensions-dirs">{(localSetup || demo) && <SetupPanel key="extensions" section="extensions" ready={ready} demo={demo}/>}</div>
      <div data-setting-id="extensions-hub"><Suspense fallback={null}>
        <ExtensionsHub ready={ready} localSetup={localSetup} demo={demo} epoch={epoch}/>
      </Suspense></div>
    </>}
    {searching && renderSearchResults()}
      </div>
    </div>
    {qrOpen && <Suspense fallback={null}><QrModal close={() => setQrOpen(false)}/></Suspense>}
    {canAdd && sshOpen && <Suspense fallback={null}><SshModal close={() => setSshOpen(false)}
      onNotice={message => setFeedback({ section: 'compute', message })}/></Suspense>}
    {computeNode && <Suspense fallback={null}><ComputeModal nodeId={computeNode} close={() => setComputeNode('')}/></Suspense>}
    {licenseOpen && <Suspense fallback={null}><LicenseModal close={() => setLicenseOpen(false)}/></Suspense>}
  </section>;

  function renderCoreCard(filter?: Set<string>) {
    const showLanguage = !filter || filter.has('language');
    const showStartTab = !filter || filter.has('start-tab');
    const showUpdates = (!filter || filter.has('updates')) && canCheckUpdate;
    const showOnboarding = (!filter || filter.has('onboarding')) && canAdd && onReopenOnboarding;
    if (!showLanguage && !showStartTab && !showUpdates && !showOnboarding) return null;
    return <section class="panel settings-group" data-setting-id="general">
      <header class="settings-group-head row spread wrap">
        <h2>{t('corePreferences')}</h2>
        <small class="muted">{demo ? t('demoSession') : ready ? t('gatewayConnected') : t('gatewayWaiting')}</small>
      </header>
      <div class="settings-list">
        {showLanguage && <div class="setting-row" data-setting-id="language">
          <label class="setting-row-meta" for="setting-language">
            <strong class="setting-row-title">{t('language')}</strong>
            <small class="setting-row-desc">{t('languageDesc')}</small>
          </label>
          <div class="setting-row-ctrl">
            <select id="setting-language" disabled={disabled} value={theme.locale}
              onChange={event => save({ locale: event.currentTarget.value as Locale })}>
              <option value="auto">{t('auto')}</option>
              <option value="en">{t('english')}</option>
              <option value="zh-CN">{t('chinese')}</option>
            </select>
          </div>
        </div>}
        {showStartTab && <div class="setting-row" data-setting-id="start-tab">
          <label class="setting-row-meta" for="setting-start-tab">
            <strong class="setting-row-title">{t('startTab')}</strong>
            <small class="setting-row-desc">{t('startTabDesc')}</small>
          </label>
          <div class="setting-row-ctrl">
            <select id="setting-start-tab" disabled={disabled} value={theme.start_tab}
              onChange={event => save({ start_tab: event.currentTarget.value as ThemeConfig['start_tab'] })}>
              <option value="auto">{t('autoHome')}</option>
              <option value="topology">{t('topology')}</option>
              <option value="commander">{t('commander')}</option>
            </select>
          </div>
        </div>}
        {showUpdates && <div class="setting-row" data-setting-id="updates">
          <label class="setting-row-meta" for="setting-auto-updates">
            <strong class="setting-row-title">{t('updates')}</strong>
            <small class="setting-row-desc">{t('updateHint')}</small>
          </label>
          <div class="setting-row-ctrl">
            <button type="button" class="settings-quiet-btn"
              onClick={() => window.dispatchEvent(new CustomEvent('hyperade:open-update'))}>
              {t('checkUpdateNow')}
            </button>
            <input id="setting-auto-updates" type="checkbox" class="ios-switch" aria-label={t('autoUpdates')}
              checked={autoUpdate} onChange={event => {
                const next = event.currentTarget.checked;
                const saved = saveAutoCheckUpdates(next);
                if (saved) setAutoUpdate(next);
                else event.currentTarget.checked = autoUpdate;
                setUpdateSaved(saved);
              }}/>
          </div>
        </div>}
        {showOnboarding && <div class="setting-row" data-setting-id="onboarding">
          <div class="setting-row-meta">
            <strong class="setting-row-title">{t('onboardingTitle')}</strong>
            <small class="setting-row-desc">{t('onboardingDesc')}</small>
          </div>
          <div class="setting-row-ctrl">
            {canAdd && onReopenOnboarding && <button type="button" onClick={onReopenOnboarding}>{t('reopenOnboarding')}</button>}
          </div>
        </div>}
      </div>
      {showUpdates && updateSaved !== undefined && <div class="settings-group-foot">
        <Notice error={!updateSaved}>{t(updateSaved ? 'savedSettings' : 'storageError')}</Notice>
      </div>}
    </section>;
  }

  function renderMcpPanel() {
    return <section class="panel stack" data-setting-id="mcp">
      <h2>{t('mcpTitle')}</h2>
      <p class="muted">{t('mcpHint')}</p>
      <div class="row wrap" role="group" aria-label={t('mcpModeLabel')}>
        {(['portable', 'source'] as const).map(mode => <button type="button" key={mode} class="pill"
          aria-pressed={mcpMode === mode} onClick={() => { mcpCopySeq.current += 1; mcpModeRef.current = mode; setMcpMode(mode); setMcpCopy(''); }}>
          {t(mode === 'portable' ? 'mcpPortable' : 'mcpSource')}
        </button>)}
      </div>
      <pre class="mcp-config">{mcpConfig}</pre>
      <div class="row wrap">
        <button type="button" onClick={() => void copyMcp()}><Files size={14}/>{t('mcpCopy')}</button>
        {mcpCopy && <small role="status" class="muted">{mcpCopy}</small>}
      </div>
      <small class="muted">{t('mcpCwdNote')}</small>
      <small class="muted">{t('mcpSpawnNote')}</small>
    </section>;
  }

  function renderComputePanel() {
    return <section class="panel stack" data-setting-id="compute">
      <h2>{t('computeSettings')}</h2>
      <p class="muted">{t('computeSetup')}</p>
      <div class="row wrap">
        {canAdd && onAddCompute && <button type="button" class="primary" onClick={onAddCompute}>{t('addCompute')}</button>}
        {canAdd && onOpenColab && <button type="button" onClick={onOpenColab}>{t('addColab')}</button>}
        {canAdd && onAddPeripheral && <button type="button" onClick={onAddPeripheral}>{t('addPlugin')}</button>}
      </div>
      {!computeNodes.length && <p class="muted">{t('noCompute')}</p>}
      {computeNodes.map(item => <div class="peer-row row spread wrap" key={item.id}>
        <div><strong>{item.name}</strong><br/><small>{item.compute?.model_id ?? t('computeNode')}</small></div>
        {item.kind === 'ephemeral' && item.capabilities?.compute === true &&
          <button type="button" onClick={() => setComputeNode(item.id)}>{t('bind')}</button>}
      </div>)}
    </section>;
  }

  function renderPresetsPanel() {
    return <section class="panel stack" data-setting-id="presets">
      <h2>{t('presets')}</h2>
      <div class="preset-grid">
        {choices.map(id => {
          const choice = presets[id];
          return <button type="button" key={id} class="preset-card" aria-pressed={theme.preset === id}
            disabled={disabled} onClick={() => save({ preset: id })}>
            <span class={`swatch ${id}`} style={{ '--swatch-bg': choice.bg }} aria-hidden="true"><i/><i/><i/></span>
            <span class="row spread"><strong>{t(choice.label)}</strong>{theme.preset === id && <CheckIcon/>}</span>
            <small>{id.toUpperCase()} {t('presetTag')}</small>
          </button>;
        })}
      </div>
    </section>;
  }

  function renderSpritesPanel() {
    return <section class="panel stack" data-setting-id="sprites">
      <h2>{t('spritesTitle')}</h2>
      {commercial ? <Notice>{t('commercial')}</Notice> : <>
      <div class="sprite-preview"><Portrait theme={theme}/></div>
      <p class="muted">
        {t('standardPortraits')}
        <button type="button" class="settings-link-btn" onClick={() => setLicenseOpen(true)}>{t('license')}</button>
      </p>
      <div class="settings-list">
        <label class="setting-row">
          <span class="setting-row-meta">
            <strong class="setting-row-title">{t('showPortrait')}</strong>
            <small class="setting-row-desc">{t('showPortraitDesc')}</small>
          </span>
          <span class="setting-row-ctrl">
            <input type="checkbox" class="ios-switch" checked={theme.sprite_enabled} disabled={disabled}
              onChange={event => save({ sprite_enabled: event.currentTarget.checked })}/>
          </span>
        </label>
        <div class="setting-row">
          <label class="setting-row-meta" for="setting-sprite-mood">
            <strong class="setting-row-title">{t('status')}</strong>
            <small class="setting-row-desc">{t('spriteMoodDesc')}</small>
          </label>
          <div class="setting-row-ctrl">
            <select id="setting-sprite-mood" disabled={disabled} value={theme.sprite_mood}
              onChange={event => save({ sprite_mood: event.currentTarget.value as SpriteMood })}>
              <option value="idle">{t('rest')}</option>
              <option value="focus">{t('focus')}</option>
              <option value="happy">{t('happy')}</option>
            </select>
          </div>
        </div>
      </div>
      </>}
    </section>;
  }

  function renderCustomImagesPanel() {
    return <section class="panel stack" data-setting-id="custom-images">
      <h2>{t('customImages')}</h2>
      <p class="muted">{t('imageHint')}</p>
      <label class="field"><span>{t('wallScope')}</span><select disabled={disabled} value={wall}
        onChange={event => setWall(event.currentTarget.value as Preset | 'global')}>
        <option value="global">{t('global')}</option>
        {choices.map(id => <option key={id} value={id}>{t(presets[id].label)}</option>)}
      </select></label>
      <div class="wallpaper-preview" style={wallpaper ? { '--art': `url("${wallpaper}")` } : undefined}/>
      <div class="row wrap">
        <label class={`file-button ${disabled ? 'file-disabled' : ''}`}><UploadIcon/>{t('uploadWall')}
          <input type="file" accept={accept} disabled={disabled} onChange={event => {
            const input = event.currentTarget;
            const file = input.files?.[0]; if (file) upload(wall === 'global' ? 'wallpaper' : `wallpaper_${wall}`, file); input.value = '';
          }}/>
        </label>
        <button type="button" disabled={disabled || !wallpaper} onClick={() =>
          save(wall === 'global' ? { wallpaper_url: null } : { wallpapers: { [wall]: null } })}>{t('clearWall')}</button>
      </div>
      <small>{t('wallHint')}</small>
      <label class="field"><span>{t('iconNode')}</span><select value={node?.id ?? ''} disabled={disabled || !node} onChange={event => setSelected(event.currentTarget.value)}>
        {!node && <option value="">{t('noNodes')}</option>}
        {nodes.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
      </select></label>
      <div class="row wrap">
        <NodeIcon src={node ? theme.node_icons?.[node.id] ?? node.icon : undefined}/>
        <label class={`file-button ${disabled || !node ? 'file-disabled' : ''}`}><UploadIcon/>{t('uploadIcon')}
          <input type="file" accept={accept} disabled={disabled || !node} onChange={event => {
            const input = event.currentTarget;
            const file = input.files?.[0]; if (file && node) upload('node_icon', file, node.id); input.value = '';
          }}/>
        </label>
        <button type="button" disabled={disabled || !node || !theme.node_icons?.[node.id]} onClick={() => {
          if (!node) return;
          void change(async () => {
            const icons = { ...getState().theme.node_icons };
            delete icons[node.id];
            const next = await writeTheme({ node_icons: icons });
            if (next.node_icons?.[node.id]) throw new Error(t('discoveredIcon'));
            return next;
          }, 'iconCleared');
        }}>{t('clearIcon')}</button>
      </div>
    </section>;
  }

  function renderSearchResults() {
    if (!hits.length) {
      return <div class="panel settings-search-empty-card row spread wrap" role="status">
        <p class="muted">{t('settingsSearchEmpty')}</p>
        <button type="button" class="settings-quiet-btn" onClick={clearSearch}>{t('settingsSearchClear')}</button>
      </div>;
    }
    const showAdvGeneral = hitIds.has('composer-stt') || hitIds.has('mcp');
    const showAgents = hitIds.has('agents-rescan') || hitIds.has('agents-wsl')
      || hitIds.has('agents-firewall') || hitIds.has('agents-acp');
    const showCompute = hitIds.has('compute-colab') || hitIds.has('compute-peripheral');
    return <div class="settings-live-results stack" aria-label={t('settingsSearchResults')}>
      <div class="settings-search-bar row spread wrap" role="status">
        <span class="muted">{t('settingsSearchMatched', { count: hits.length })}</span>
        <button type="button" class="settings-quiet-btn" onClick={clearSearch}>{t('settingsSearchClear')}</button>
      </div>
      {renderCoreCard(hitIds)}
      {hitIds.has('desktop-prefs') && isNative() && <div data-setting-id="desktop"><DesktopPreferences/></div>}
      {hitIds.has('notify') && <div data-setting-id="notify"><NotifyPanel demo={demo} ready={ready}/></div>}
      {showAdvGeneral && <details class="settings-advanced" open>
        <summary>{t('developerAdvanced')}</summary>
        <div class="settings-advanced-body stack">
          {hitIds.has('composer-stt') && <div data-setting-id="composer">{canAdd && <ComposerSettings key={epoch}/>}</div>}
          {hitIds.has('mcp') && renderMcpPanel()}
        </div>
      </details>}
      {renderDeviceConnections(hitIds)}
      {showCompute && renderComputePanel()}
      {showAgents && <div class="stack" data-setting-id="agents">{localSetup || demo
        ? <SetupPanel key="agents-search" section="agents" ready={ready} demo={demo} expandAdvanced={hitIds.has('agents-acp')}/>
        : <Notice>{t('localOnlyHint')}</Notice>}</div>}
      {hitIds.has('appearance-presets') && renderPresetsPanel()}
      {hitIds.has('appearance-sprites') && renderSpritesPanel()}
      {hitIds.has('appearance-images') && renderCustomImagesPanel()}
      {hitIds.has('extensions-dirs') && <div data-setting-id="extensions-dirs">
        {(localSetup || demo) && <SetupPanel key="ext-search" section="extensions" ready={ready} demo={demo}/>}
      </div>}
      {hitIds.has('extensions-hub') && <div data-setting-id="extensions-hub">
        <Suspense fallback={null}><ExtensionsHub ready={ready} localSetup={localSetup} demo={demo} epoch={epoch}/></Suspense>
      </div>}
    </div>;
  }
}
