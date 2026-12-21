import { t, type Key, type Locale, withScope } from '../i18n';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { errorText, writeTheme } from '../api';
import { uploadTheme } from '../routeApi';
import { CheckIcon, Files, UploadIcon } from '../openIcons';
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
    ['general', t('general')], ['agents', t('agentSettings')], ['compute', t('computeSettings')],
    ['extensions', t('extensionSettings')], ['appearance', t('appearance')],
  ];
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
  const [computeNode, setComputeNode] = useState('');
  const [hash, setHash] = useState(location.hash);
  const section = settingsSectionFromHash(hash);
  const content = useRef<HTMLDivElement>(null);
  const [feedback, setFeedback] = useState<{ section: SettingsSection; key?: Key; message?: string; error?: boolean }>();
  const [autoUpdate, setAutoUpdate] = useState(autoCheckUpdates);
  const [updateSaved, setUpdateSaved] = useState<boolean>();
  const [mcpMode, setMcpMode] = useState<McpMode>('portable');
  const [mcpCopy, setMcpCopy] = useState('');
  const mcpCopySeq = useRef(0);
  const mcpModeRef = useRef<McpMode>(mcpMode);
  mcpModeRef.current = mcpMode;
  const mcpConfig = mcpConfigs[mcpMode];
  const node = nodes.find(node => node.id === selected) ?? nodes[0];
  const disabled = !ready || switching || busy;
  const canAdd = ready && localSetup && !demo && !switching;
  const computeNodes = nodes.filter(node => node.compute || (node.kind === 'ephemeral' && node.capabilities?.compute));
  const wallpaper = themeAsset(wall === 'global' ? theme.wallpaper_url : theme.wallpapers?.[wall]);

  function resetSection() {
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
    window.addEventListener('hashchange', sync);
    window.addEventListener('settings-reset', resetSection);
    return () => {
      mcpCopySeq.current += 1;
      window.removeEventListener('hashchange', sync);
      window.removeEventListener('settings-reset', resetSection);
    };
  }, []);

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

  return <section class="theme-page stack" aria-label={t('settingsCenter')}>
    <PageHeading index={t('setupTag')} title={t('settings')}>{t('settingsHint')}</PageHeading>
    <div class="settings-shell">
      <nav class="settings-sidebar" aria-label={t('sections')}>
        {settingsNav.map(([id, label]) => <a key={id} href={`#settings/${id}`} aria-current={section === id ? 'page' : undefined}>{label}</a>)}
      </nav>
      <div ref={content} class="settings-content stack">
    {!offline && (section === 'general' || section === 'appearance') && readError && <Notice error>{readError}</Notice>}
    {!offline && feedback?.section === section && <Notice error={!!feedback.error}>{feedback.key ? t(feedback.key) : feedback.message}</Notice>}
    {section === 'general' && <>
      <section class="panel stack">
        <h2>{t('general')}</h2>
        <label class="field"><span>{t('language')}</span><select disabled={disabled} value={theme.locale}
          onChange={event => save({ locale: event.currentTarget.value as Locale })}>
          <option value="auto">{t('auto')}</option>
          <option value="en">{t('english')}</option>
          <option value="zh-CN">{t('chinese')}</option>
        </select></label>
        <label class="field"><span>{t('startTab')}</span><select disabled={disabled} value={theme.start_tab}
          onChange={event => save({ start_tab: event.currentTarget.value as ThemeConfig['start_tab'] })}>
          <option value="auto">{t('autoHome')}</option>
          <option value="topology">{t('topology')}</option>
          <option value="commander">{t('commander')}</option>
        </select></label>
        <p class="muted">{demo ? t('demoSession') : ready ? t('gatewayConnected') : t('gatewayWaiting')}</p>
        <div class="row wrap">
          <button type="button" onClick={() => setQrOpen(true)}><Smartphone size={14}/>{t('phone')}</button>
          {canAdd && onOpenPair && <button type="button" onClick={onOpenPair}>{t('pairHosts')}</button>}
          {canAdd && <button type="button" onClick={() => setSshOpen(true)}>{t('manageSsh')}</button>}
          {canAdd && onReopenOnboarding && <button type="button" onClick={onReopenOnboarding}>{t('reopenOnboarding')}</button>}
        </div>
      </section>
      {canAdd && <ComposerSettings key={epoch}/>}
      {isNative() && <DesktopPreferences/>}
      {canCheckUpdate && <section class="panel stack">
        <h2>{t('updates')}</h2>
        <label class="row toggle-label"><input type="checkbox" checked={autoUpdate} onChange={event => {
          const next = event.currentTarget.checked;
          const saved = saveAutoCheckUpdates(next);
          if (saved) setAutoUpdate(next);
          else event.currentTarget.checked = autoUpdate;
          setUpdateSaved(saved);
        }}/>{t('autoUpdates')}</label>
        <small class="muted">{t('updateHint')}</small>
        {updateSaved !== undefined && <Notice error={!updateSaved}>{t(updateSaved ? 'savedSettings' : 'storageError')}</Notice>}
      </section>}
      <NotifyPanel demo={demo} ready={ready}/>
      <section class="panel stack">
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
      </section>
    </>}
    {section === 'agents' && (localSetup || demo
      ? <SetupPanel key="agents" section="agents" ready={ready} demo={demo}/>
      : <Notice>{t('localOnlyHint')}</Notice>)}
    {section === 'compute' && <section class="panel stack">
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
    </section>}
    {section === 'appearance' && <>
    <section class="panel stack">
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
    </section>
    <div class="split-grid">
      <section class="panel stack">
        <h2>{t('spritesTitle')}</h2>
        {commercial ? <Notice>{t('commercial')}</Notice> : <>
        <div class="sprite-preview"><Portrait theme={theme}/></div>
        <p class="muted">{t('standardPortraits')}<a href="/theme/sprites/LICENSE.md">{t('license')}</a></p>
        <label class="row toggle-label"><input type="checkbox" checked={theme.sprite_enabled} disabled={disabled}
          onChange={event => save({ sprite_enabled: event.currentTarget.checked })}/>{t('showPortrait')}</label>
        <label class="field"><span>{t('status')}</span><select disabled={disabled} value={theme.sprite_mood}
          onChange={event => save({ sprite_mood: event.currentTarget.value as SpriteMood })}>
          <option value="idle">{t('rest')}</option><option value="focus">{t('focus')}</option><option value="happy">{t('happy')}</option>
        </select></label>
        </>}
      </section>
      <section class="panel stack">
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
      </section>
    </div>
    </>}
    {section === 'extensions' && <>
    {(localSetup || demo) && <SetupPanel key="extensions" section="extensions" ready={ready} demo={demo}/>}
    <Suspense fallback={null}>
      <ExtensionsHub ready={ready} localSetup={localSetup} demo={demo} epoch={epoch}/>
    </Suspense>
    </>}
      </div>
    </div>
    {qrOpen && <Suspense fallback={null}><QrModal close={() => setQrOpen(false)}/></Suspense>}
    {canAdd && sshOpen && <Suspense fallback={null}><SshModal close={() => setSshOpen(false)}
      onNotice={message => setFeedback({ section: 'general', message })}/></Suspense>}
    {computeNode && <Suspense fallback={null}><ComputeModal nodeId={computeNode} close={() => setComputeNode('')}/></Suspense>}
  </section>;
}
