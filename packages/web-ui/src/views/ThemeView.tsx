import { t as tx, useScope } from '../i18n/settings';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState } from 'preact/hooks';
import { errorText, writeTheme } from '../api';
import { uploadTheme } from '../preferencesApi';
import { t } from '../i18n';
import { AgentIcon, CheckIcon, UploadIcon } from '../openIcons';
import { isNative } from '../native';
import { getState, mutateTheme, refreshExtensions, useStore } from '../state';
import { commercial, presets, settingsSectionFromHash, spriteFamily, spriteModels } from '../types';
import type { LocalePref, Preset, SettingsSection, SpriteMood, ThemeConfig, ThemeUploadKind } from '../types';
import type { SetupActions } from '../App';
import { NodeIcon, Notice, PageHeading, themeAsset } from '../ui';
import { Portrait } from '../hud';
import { RefreshButton } from '../RefreshButton';
import { RefreshCw, Smartphone } from '../IconsExtra';
import { SetupPanel } from './SetupPanel';
import { NotifyPanel } from './NotifyPanel';
import { DesktopPreferences } from './DesktopPreferences';
import { autoCheckUpdates, saveAutoCheckUpdates } from '../updatePreferences';
import './theme.css';

const QrModal = lazy(() => import('./QrModal'));
const ComputeModal = lazy(() => import('./ComputeModal'));
const settingsNav = (): ReadonlyArray<readonly [SettingsSection, string]> => [
  ['general', tx('settings.tabGeneral')], ['agents', tx('settings.tabAgents')], ['compute', tx('settings.tabCompute')],
  ['extensions', tx('settings.tabExtensions')], ['appearance', tx('settings.tabAppearance')],
];

const choices = Object.keys(presets) as Preset[];
const accept = 'image/png,image/jpeg,image/webp';

export default function ThemeView({ onAddCompute, onOpenColab, onAddPeripheral, onOpenPair }: Partial<SetupActions>) {
  useScope();
  const themeLoaded = useStore(s => s.themeLoaded);
  const theme = useStore(state => state.theme);
  const nodes = useStore(state => state.nodes);
  const extensions = useStore(state => state.extensions);
  const extensionsError = useStore(state => state.extensionsError);
  const extensionsLoading = useStore(state => state.extensionsLoading);
  const demo = useStore(state => state.demo);
  const ready = useStore(state => Boolean(state.mesh));
  const localSetup = useStore(state => state.mesh?.local_setup === true);
  const canCheckUpdate = useStore(state => state.mesh?.can_check_update === true);
  const readError = useStore(state => state.themeError);
  const epoch = useStore(state => state.epoch);
  const [selected, setSelected] = useState('');
  const [wall, setWall] = useState<Preset | 'global'>('global');
  const [busy, setBusy] = useState(false);
  const [qrOpen, setQrOpen] = useState(false);
  const [computeNode, setComputeNode] = useState('');
  const [section, setSection] = useState(() => settingsSectionFromHash(location.hash));
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [autoUpdate, setAutoUpdate] = useState(autoCheckUpdates);
  const [updatePreferenceError, setUpdatePreferenceError] = useState(false);
  const node = nodes.find(node => node.id === selected) ?? nodes[0];
  const disabled = !ready || busy || !themeLoaded;
  const canAdd = ready && localSetup && !demo;
  const computeNodes = nodes.filter(node => node.compute || (node.kind === 'ephemeral' && node.capabilities?.compute));
  const wallpaper = themeAsset(wall === 'global' ? theme.wallpaper_url : theme.wallpapers?.[wall]);

  useEffect(() => {
    const sync = () => setSection(settingsSectionFromHash(location.hash));
    window.addEventListener('hashchange', sync);
    return () => window.removeEventListener('hashchange', sync);
  }, []);

  async function change(operation: () => Promise<Partial<ThemeConfig>>, message: string) {
    if (disabled) return;
    setBusy(true); setNotice(''); setError('');
    try {
      await mutateTheme(epoch, operation);
      if (getState().epoch === epoch) setNotice(message);
    } catch (error) { setError(errorText(error)); }
    finally { setBusy(false); }
  }

  function save(patch: Partial<ThemeConfig>) {
    void change(() => writeTheme(patch), tx('settings.themeSaved'));
  }

  function upload(kind: ThemeUploadKind, file: File, nodeId?: string) {
    void change(async () => {
      if (kind === 'node_icon' && !nodeId) throw new Error(tx('settings.errSelectNodeFirst'));
      const value = await uploadTheme(kind, file, nodeId);
      if (value.ok !== true || !value.theme || !themeAsset(value.url)) throw new Error(tx('settings.errUploadUnconfirmed'));
      return value.theme;
    }, tx('settings.customImageUploaded'));
  }

  return <section class="theme-page stack" aria-label={tx('settings.pageAriaLabel')}>
    <PageHeading index="LOCAL SETUP / SYSTEM" title={tx('settings.pageHeadingTitle')}>{tx('settings.pageHeadingSubtitle')}</PageHeading>
    <div class="settings-shell">
      <nav class="settings-sidebar" aria-label={tx('settings.sidebarAriaLabel')}>
        {settingsNav().map(([id, label]) => <a key={id} href={`#settings/${id}`} aria-current={section === id ? 'page' : undefined}>{label}</a>)}
      </nav>
      <div class="settings-content stack">
    {section === 'general' && <>
      <section class="panel stack">
        <h2>{tx('settings.tabGeneral')}</h2>
        <p class="muted">{demo ? tx('settings.statusDemo') : ready ? tx('settings.statusConnected') : tx('settings.statusWaiting')}</p>
        <label class="field"><span>{t('settings.language')}</span><select disabled={disabled} value={theme.locale ?? 'auto'}
          onChange={event => save({ locale: event.currentTarget.value as LocalePref })}>
          <option value="auto">{t('settings.languageAuto')}</option>
          <option value="en">{t('settings.languageEn')}</option>
          <option value="zh-CN">{t('settings.languageZhCN')}</option>
        </select></label>
        {error && <Notice error>{error}</Notice>}
        {notice && <Notice>{notice}</Notice>}
        <div class="row wrap">
          <button type="button" onClick={() => setQrOpen(true)}><Smartphone size={14}/>{tx('settings.mobileQrConnect')}</button>
          {canAdd && onOpenPair && <button type="button" onClick={onOpenPair}>{tx('settings.crossMachinePair')}</button>}
        </div>
      </section>
      {isNative() && <DesktopPreferences/>}
      {canCheckUpdate && <section class="panel stack">
        <h2>{tx('settings.updatesTitle')}</h2>
        <label class="row toggle-label"><input type="checkbox" checked={autoUpdate} onChange={event => {
          const next = event.currentTarget.checked;
          const saved = saveAutoCheckUpdates(next);
          if (saved) setAutoUpdate(next);
          else event.currentTarget.checked = autoUpdate;
          setUpdatePreferenceError(!saved);
        }}/>{tx('settings.autoCheckUpdates')}</label>
        <small class="muted">{tx('settings.autoCheckUpdatesHint')}</small>
        {updatePreferenceError && <Notice error>{tx('settings.errBrowserSaveFailed')}</Notice>}
      </section>}
      <NotifyPanel demo={demo} ready={ready}/>
    </>}
    {section === 'agents' && (localSetup || demo
      ? <SetupPanel key="agents" section="agents" ready={ready} demo={demo}/>
      : <Notice>{tx('settings.localGatewayRequired')}</Notice>)}
    {section === 'compute' && <section class="panel stack">
      <h2>{tx('settings.tabCompute')}</h2>
      <p class="muted">{tx('settings.computeHint')}</p>
      <div class="row wrap">
        {canAdd && onAddCompute && <button type="button" class="primary" onClick={onAddCompute}>{tx('settings.addComputeSlot')}</button>}
        {canAdd && onOpenColab && <button type="button" onClick={onOpenColab}>{tx('settings.connectColab')}</button>}
        {canAdd && onAddPeripheral && <button type="button" onClick={onAddPeripheral}>{tx('settings.addPeripheralOrPlugin')}</button>}
      </div>
      {!computeNodes.length && <p class="muted">{tx('settings.noComputeNodes')}</p>}
      {computeNodes.map(item => <div class="peer-row row spread wrap" key={item.id}>
        <div><strong>{item.name}</strong><br/><small>{item.compute?.model_id ?? tx('settings.computeNodeFallback')}</small></div>
        {item.kind === 'ephemeral' && item.capabilities?.compute === true &&
          <button type="button" onClick={() => setComputeNode(item.id)}>{tx('settings.proxyOrBind')}</button>}
      </div>)}
    </section>}
    {section === 'appearance' && <>
    {readError && <Notice error>{readError}</Notice>}
    {error && <Notice error>{error}</Notice>}
    {notice && <Notice>{notice}</Notice>}
    {busy && <Notice>{tx('settings.savingAppearance')}</Notice>}
    <section class="panel stack">
      <h2>{tx('settings.warRoomPresets')}</h2>
      <div class="preset-grid">
        {choices.map(id => {
          const choice = presets[id];
          return <button type="button" key={id} class="preset-card" aria-pressed={theme.preset === id}
            disabled={disabled} onClick={() => save({ preset: id })}>
            <span class={`swatch ${id}`} style={{ '--swatch-bg': choice.bg, '--swatch-card': choice.card,
              '--swatch-accent': choice.accent, '--swatch-second': choice.second }} aria-hidden="true"><i/><i/><i/></span>
            <span class="row spread"><strong>{t(choice.label)}</strong>{theme.preset === id && <CheckIcon/>}</span>
            <small>{id.toUpperCase()} / WARROOM HUD</small>
          </button>;
        })}
      </div>
    </section>
    <div class="split-grid">
      <section class="panel stack">
        <h2>{tx('settings.aiSpriteTitle')}</h2>
        {commercial ? <Notice>{tx('settings.commercialSpriteNotice')}</Notice> : <>
        <div class="sprite-preview"><Portrait className="preview-bust"/></div>
        <p class="muted">{tx('settings.nonCommercialSpriteHint')}<a href="/theme/sprites/LICENSE.md">{tx('settings.licenseAndAttribution')}</a></p>
        <label class="row toggle-label"><input type="checkbox" checked={theme.sprite_enabled} disabled={disabled || commercial}
          onChange={event => save({ sprite_enabled: event.currentTarget.checked })}/>{tx('settings.showCompanion')}</label>
        <div class="row wrap" role="group" aria-label={tx('settings.characterAriaLabel')}>
          {spriteModels.map(id => <button type="button" key={id} class="pill" aria-pressed={theme.sprite_model === id}
            disabled={disabled} onClick={() => save({ sprite_model: id })}><AgentIcon id={id}/>{spriteFamily(id)[0].toUpperCase()}</button>)}
        </div>
        <label class="field"><span>{tx('settings.moodLabel')}</span><select disabled={disabled} value={theme.sprite_mood}
          onChange={event => save({ sprite_mood: event.currentTarget.value as SpriteMood })}>
          <option value="idle">{tx('settings.moodIdle')}</option><option value="focus">{tx('settings.moodFocus')}</option><option value="happy">{tx('settings.moodHappy')}</option>
        </select></label>
        </>}
      </section>
      <section class="panel stack">
        <h2>{tx('settings.customImagesTitle')}</h2>
        <p class="muted">{tx('settings.customImagesHint')}</p>
        <label class="field"><span>{tx('settings.wallpaperScope')}</span><select disabled={disabled} value={wall}
          onChange={event => setWall(event.currentTarget.value as Preset | 'global')}>
          <option value="global">{tx('settings.globalWallpaper')}</option>
          {choices.map(id => <option key={id} value={id}>{t(presets[id].label)}</option>)}
        </select></label>
        <div class="wallpaper-preview" style={wallpaper ? { '--art': `url("${wallpaper}")` } : undefined}/>
        <div class="row wrap">
          <label class={`file-button ${disabled ? 'file-disabled' : ''}`}><UploadIcon/>{tx('settings.uploadWallpaper')}<input type="file" accept={accept} disabled={disabled} onChange={event => {
              const input = event.currentTarget;
              const file = input.files?.[0]; if (file) upload(wall === 'global' ? 'wallpaper' : `wallpaper_${wall}`, file); input.value = '';
            }}/>
          </label>
          <button type="button" disabled={disabled || !wallpaper} onClick={() =>
            save(wall === 'global' ? { wallpaper_url: null } : { wallpapers: { [wall]: null } })}>{tx('settings.clearWallpaper')}</button>
        </div>
        <small>{tx('settings.clearWallpaperHint')}</small>
        <label class="field"><span>{tx('settings.iconTargetNode')}</span><select value={node?.id ?? ''} disabled={disabled || !node} onChange={event => setSelected(event.currentTarget.value)}>
          {!node && <option value="">{tx('settings.noNodes')}</option>}
          {nodes.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select></label>
        <div class="row wrap">
          <NodeIcon src={node ? theme.node_icons?.[node.id] ?? node.icon : undefined}/>
          <label class={`file-button ${disabled || !node ? 'file-disabled' : ''}`}><UploadIcon/>{tx('settings.uploadNodeIcon')}<input type="file" accept={accept} disabled={disabled || !node} onChange={event => {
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
              if (next.node_icons?.[node.id]) throw new Error(tx('settings.errAutoDiscoveredIcon'));
              return next;
            }, tx('settings.nodeIconCleared'));
          }}>{tx('settings.clearNodeIcon')}</button>
        </div>
      </section>
    </div>
    </>}
    {section === 'extensions' && <>
    {(localSetup || demo) && <SetupPanel key="extensions" section="extensions" ready={ready} demo={demo}/>}
    <section class="panel stack">
      <header class="row spread wrap"><h2>{tx('settings.extensionApiTitle')}</h2>{!demo && <RefreshButton disabled={extensionsLoading || !ready}
        onClick={() => void refreshExtensions()}><RefreshCw size={13}/>{extensionsLoading ? tx('settings.loading') : tx('settings.reload')}</RefreshButton>}</header>
      {demo ? <Notice>{tx('settings.demoNoExtensions')}</Notice> : <>
        {extensionsError && <Notice error>{extensionsError}</Notice>}
        {extensions.length ? <div class="extension-table"><table><thead><tr><th>{tx('settings.extColExtension')}</th><th>{tx('settings.extColTargetSlot')}</th><th>{tx('settings.extColStatus')}</th></tr></thead>
          <tbody>{extensions.map((ext,index) => <tr key={ext.id + '/' + index}>
            <td><strong>{ext.name}</strong><br/><small>{ext.id} · {ext.version || '—'}</small></td>
            <td>{ext.target} · {ext.ui?.slots?.length ?? 0}</td>
            <td><span class={'badge ' + (ext.status === 'error' ? 'danger' : 'good')}>{ext.status === 'error' ? tx('settings.extStatusError') : tx('settings.extStatusEnabled')}</span>
              {ext.status === 'error' && ext.error && <code>{ext.error}</code>}</td>
          </tr>)}</tbody></table></div> : !extensionsLoading && !extensionsError && <p class="muted">{tx('settings.noExternalExtensions')}</p>}
      </>}
    </section>
    </>}
      </div>
    </div>
    {qrOpen && <Suspense fallback={null}><QrModal close={() => setQrOpen(false)}/></Suspense>}
    {computeNode && <Suspense fallback={null}><ComputeModal nodeId={computeNode} close={() => setComputeNode('')}/></Suspense>}
  </section>;
}
