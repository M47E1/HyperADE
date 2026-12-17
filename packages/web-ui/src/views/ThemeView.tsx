import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState } from 'preact/hooks';
import { errorText, uploadTheme, writeTheme } from '../api';
import { AgentIcon, CheckIcon, UploadIcon } from '../openIcons';
import { isNative } from '../native';
import { getState, mutateTheme, refreshExtensions, useStore } from '../state';
import { commercial, presets, settingsSectionFromHash, spriteFamily, spriteModels } from '../types';
import type { Preset, SettingsSection, SpriteMood, ThemeConfig, ThemeUploadKind } from '../types';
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
const settingsNav: ReadonlyArray<readonly [SettingsSection, string]> = [
  ['general', '常规与系统'], ['agents', 'Agent 与 ACP'], ['compute', '算力与外设'],
  ['extensions', '扩展与插件'], ['appearance', '外观与主题'],
];

const choices = Object.keys(presets) as Preset[];
const accept = 'image/png,image/jpeg,image/webp';

export default function ThemeView({ onAddCompute, onOpenColab, onAddPeripheral, onOpenPair }: Partial<SetupActions>) {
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
  const disabled = !ready || busy;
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
    void change(() => writeTheme(patch), '主题已保存。');
  }

  function upload(kind: ThemeUploadKind, file: File, nodeId?: string) {
    void change(async () => {
      if (kind === 'node_icon' && !nodeId) throw new Error('请先选择节点。');
      const value = await uploadTheme(kind, file, nodeId);
      if (value.ok !== true || !value.theme || !themeAsset(value.url)) throw new Error('网关未确认图片上传成功。');
      return value.theme;
    }, '自定义图片已上传。');
  }

  return <section class="theme-page stack" aria-label="设置中心">
    <PageHeading index="LOCAL SETUP / SYSTEM" title="设置">管理本机接入、设备和外观。</PageHeading>
    <div class="settings-shell">
      <nav class="settings-sidebar" aria-label="设置分区">
        {settingsNav.map(([id, label]) => <a key={id} href={`#settings/${id}`} aria-current={section === id ? 'page' : undefined}>{label}</a>)}
      </nav>
      <div class="settings-content stack">
    {section === 'general' && <>
      <section class="panel stack">
        <h2>常规与系统</h2>
        <p class="muted">{demo ? '当前为示范会话。' : ready ? '已连接本机网关。' : '正在等待本机网关连接。'}</p>
        <div class="row wrap">
        <button type="button" onClick={() => setQrOpen(true)}><Smartphone size={14}/>手机扫码接入</button>
          {canAdd && onOpenPair && <button type="button" onClick={onOpenPair}>跨机配对</button>}
        </div>
      </section>
      {isNative() && <DesktopPreferences/>}
      {canCheckUpdate && <section class="panel stack">
        <h2>版本更新</h2>
        <label class="row toggle-label"><input type="checkbox" checked={autoUpdate} onChange={event => {
          const next = event.currentTarget.checked;
          const saved = saveAutoCheckUpdates(next);
          if (saved) setAutoUpdate(next);
          else event.currentTarget.checked = autoUpdate;
          setUpdatePreferenceError(!saved);
        }}/>启动后自动检查新版本</label>
        <small class="muted">默认关闭。只请求 GitHub 的公开版本信息，不发送账号、设备指纹或使用统计。</small>
        {updatePreferenceError && <Notice error>当前浏览器无法保存此设置。</Notice>}
      </section>}
      <NotifyPanel demo={demo} ready={ready}/>
    </>}
    {section === 'agents' && (localSetup || demo
      ? <SetupPanel key="agents" section="agents" ready={ready} demo={demo}/>
      : <Notice>请在网关所在电脑上打开 HyperADE 管理本机 Agent。</Notice>)}
    {section === 'compute' && <section class="panel stack">
      <h2>算力与外设</h2>
      <p class="muted">不需要先添加电脑。可直接接入 Colab，或通过可信插件添加算力与外设。</p>
      <div class="row wrap">
        {canAdd && onAddCompute && <button type="button" class="primary" onClick={onAddCompute}>添加算力槽位</button>}
        {canAdd && onOpenColab && <button type="button" onClick={onOpenColab}>接入 Colab 临时算力</button>}
        {canAdd && onAddPeripheral && <button type="button" onClick={onAddPeripheral}>添加外设或插件</button>}
      </div>
      {!computeNodes.length && <p class="muted">暂无已连接的算力节点。</p>}
      {computeNodes.map(item => <div class="peer-row row spread wrap" key={item.id}>
        <div><strong>{item.name}</strong><br/><small>{item.compute?.model_id ?? '算力节点'}</small></div>
        {item.kind === 'ephemeral' && item.capabilities?.compute === true &&
          <button type="button" onClick={() => setComputeNode(item.id)}>代理 / 绑定</button>}
      </div>)}
    </section>}
    {section === 'appearance' && <>
    {readError && <Notice error>{readError}</Notice>}
    {error && <Notice error>{error}</Notice>}
    {notice && <Notice>{notice}</Notice>}
    {busy && <Notice>正在保存外观设置…</Notice>}
    <section class="panel stack">
      <h2>作战室预设</h2>
      <div class="preset-grid">
        {choices.map(id => {
          const choice = presets[id];
          return <button type="button" key={id} class="preset-card" aria-pressed={theme.preset === id}
            disabled={disabled} onClick={() => save({ preset: id })}>
            <span class={`swatch ${id}`} style={{ '--swatch-bg': choice.bg, '--swatch-card': choice.card,
              '--swatch-accent': choice.accent, '--swatch-second': choice.second }} aria-hidden="true"><i/><i/><i/></span>
            <span class="row spread"><strong>{choice.label}</strong>{theme.preset === id && <CheckIcon/>}</span>
            <small>{id.toUpperCase()} / WARROOM HUD</small>
          </button>;
        })}
      </div>
    </section>
    <div class="split-grid">
      <section class="panel stack">
        <h2>AI 角色立绘</h2>
        {commercial ? <Notice>当前为商用构建，不包含角色立绘，统一使用几何纹章。</Notice> : <>
        <div class="sprite-preview"><Portrait className="preview-bust"/></div>
        <p class="muted">标准构建的立绘仅供非商业用途。<a href="/theme/sprites/LICENSE.md">授权与署名</a></p>
        <label class="row toggle-label"><input type="checkbox" checked={theme.sprite_enabled} disabled={disabled || commercial}
          onChange={event => save({ sprite_enabled: event.currentTarget.checked })}/>显示伙伴</label>
        <div class="row wrap" role="group" aria-label="角色">
          {spriteModels.map(id => <button type="button" key={id} class="pill" aria-pressed={theme.sprite_model === id}
            disabled={disabled} onClick={() => save({ sprite_model: id })}><AgentIcon id={id}/>{spriteFamily(id)[0].toUpperCase()}</button>)}
        </div>
        <label class="field"><span>状态</span><select disabled={disabled} value={theme.sprite_mood}
          onChange={event => save({ sprite_mood: event.currentTarget.value as SpriteMood })}>
          <option value="idle">待机</option><option value="focus">专注</option><option value="happy">开心</option>
        </select></label>
        </>}
      </section>
      <section class="panel stack">
        <h2>自定义图片</h2>
        <p class="muted">仅选择你有权使用的 PNG、JPEG 或 WebP 文件。选择后会上传到当前网关。</p>
        <label class="field"><span>壁纸范围</span><select disabled={disabled} value={wall}
          onChange={event => setWall(event.currentTarget.value as Preset | 'global')}>
          <option value="global">全局壁纸</option>
          {choices.map(id => <option key={id} value={id}>{presets[id].label}</option>)}
        </select></label>
        <div class="wallpaper-preview" style={wallpaper ? { '--art': `url("${wallpaper}")` } : undefined}/>
        <div class="row wrap">
          <label class={`file-button ${disabled ? 'file-disabled' : ''}`}><UploadIcon/>上传壁纸
            <input type="file" accept={accept} disabled={disabled} onChange={event => {
              const input = event.currentTarget;
              const file = input.files?.[0]; if (file) upload(wall === 'global' ? 'wallpaper' : `wallpaper_${wall}`, file); input.value = '';
            }}/>
          </label>
          <button type="button" disabled={disabled || !wallpaper} onClick={() =>
            save(wall === 'global' ? { wallpaper_url: null } : { wallpapers: { [wall]: null } })}>清除壁纸</button>
        </div>
        <small>清除专属壁纸后使用全局壁纸；两者都未设置时显示主题渐变。</small>
        <label class="field"><span>图标所属节点</span><select value={node?.id ?? ''} disabled={disabled || !node} onChange={event => setSelected(event.currentTarget.value)}>
          {!node && <option value="">暂无节点</option>}
          {nodes.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select></label>
        <div class="row wrap">
          <NodeIcon src={node ? theme.node_icons?.[node.id] ?? node.icon : undefined}/>
          <label class={`file-button ${disabled || !node ? 'file-disabled' : ''}`}><UploadIcon/>上传节点图标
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
              if (next.node_icons?.[node.id]) throw new Error('该图标由网关自动发现，不能从外观页清除。');
              return next;
            }, '已清除自定义节点图标。');
          }}>清除节点图标</button>
        </div>
      </section>
    </div>
    </>}
    {section === 'extensions' && <>
    {(localSetup || demo) && <SetupPanel key="extensions" section="extensions" ready={ready} demo={demo}/>}
    <section class="panel stack">
      <header class="row spread wrap"><h2>扩展 API v1</h2>{!demo && <RefreshButton disabled={extensionsLoading || !ready}
        onClick={() => void refreshExtensions()}><RefreshCw size={13}/>{extensionsLoading ? '读取中…' : '重新读取'}</RefreshButton>}</header>
      {demo ? <Notice>示范会话不加载真实扩展。</Notice> : <>
        {extensionsError && <Notice error>{extensionsError}</Notice>}
        {extensions.length ? <div class="extension-table"><table><thead><tr><th>扩展</th><th>目标 / 插槽</th><th>状态</th></tr></thead>
          <tbody>{extensions.map((ext,index) => <tr key={ext.id + '/' + index}>
            <td><strong>{ext.name}</strong><br/><small>{ext.id} · {ext.version || '—'}</small></td>
            <td>{ext.target} · {ext.ui?.slots?.length ?? 0}</td>
            <td><span class={'badge ' + (ext.status === 'error' ? 'danger' : 'good')}>{ext.status === 'error' ? '加载失败' : '已启用'}</span>
              {ext.status === 'error' && ext.error && <code>{ext.error}</code>}</td>
          </tr>)}</tbody></table></div> : !extensionsLoading && !extensionsError && <p class="muted">未加载外部扩展 — 零额外开销</p>}
      </>}
    </section>
    </>}
      </div>
    </div>
    {qrOpen && <Suspense fallback={null}><QrModal close={() => setQrOpen(false)}/></Suspense>}
    {computeNode && <Suspense fallback={null}><ComputeModal nodeId={computeNode} close={() => setComputeNode('')}/></Suspense>}
  </section>;
}
