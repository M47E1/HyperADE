import { useState } from 'preact/hooks';
import { errorText, readTheme, uploadTheme, writeTheme } from '../api';
import { AgentIcon, CheckIcon, UploadIcon } from '../icons';
import { adapters, agentLabel, beginWrite, getState, setTheme, useStore } from '../state';
import type { Preset, SpriteModel, SpriteMood, ThemeConfig, ThemeUploadKind } from '../types';
import { NodeIcon, Notice, PageHeading, themeAsset } from '../ui';

const choices: { id: Preset; label: string; note: string }[] = [
  { id: 'obsidian', label: '黑曜', note: '低光环境 · 深色渐变' },
  { id: 'slate', label: '岩板', note: '低饱和 · 蓝灰渐变' },
  { id: 'daylight', label: '日光', note: '高亮环境 · 浅色渐变' },
];
const accept = 'image/png,image/jpeg,image/webp';

export default function ThemeView() {
  const theme = useStore(state => state.theme);
  const nodes = useStore(state => state.nodes);
  const ready = useStore(state => Boolean(state.mesh));
  const readError = useStore(state => state.themeError);
  const epoch = useStore(state => state.epoch);
  const [selected, setSelected] = useState('');
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const node = nodes.find(node => node.id === selected) ?? nodes[0];
  const disabled = !ready || busy;

  async function change(operation: () => Promise<Partial<ThemeConfig>>, message: string) {
    if (disabled) return;
    setBusy(true); setNotice(''); setError('');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      const result = await operation();
      if (getState().epoch === epoch) { setTheme(result); setNotice(message); }
    } catch (error) { setError(errorText(error)); }
    finally { end?.(); setBusy(false); }
  }

  function save(patch: Partial<ThemeConfig>) {
    void change(async () => ({ ...patch, ...await writeTheme(patch) }), '主题已保存。');
  }

  function upload(kind: ThemeUploadKind, file: File, nodeId?: string) {
    void change(async () => {
      if (kind === 'node_icon' && !nodeId) throw new Error('请先选择节点。');
      const value = await uploadTheme(kind, file, nodeId);
      if (!value || value.ok === false) throw new Error('网关未确认图片上传成功。');
      if (value.theme) return value.theme;
      if (value.url === undefined && value.ok === true) return readTheme();
      const url = themeAsset(value.url);
      if (!url) throw new Error('网关未返回可显示的主题图片地址。');
      return nodeId ? { node_icons: { ...getState().theme.node_icons, [nodeId]: url } } : { wallpaper_url: url };
    }, '自定义图片已上传。');
  }

  return <section class="page stack">
    <PageHeading index="04 · THEME" title="主题外观">用纯 CSS 渐变布置控制台，也可上传自己的壁纸和节点图标。</PageHeading>
    {readError && <Notice error>{readError}</Notice>}
    {error && <Notice error>{error}</Notice>}
    {notice && <Notice>{notice}</Notice>}
    {busy && <Notice>正在保存外观设置…</Notice>}
    <section class="panel stack">
      <h2>渐变预设</h2>
      <div class="preset-grid">
        {choices.map(choice => <button type="button" key={choice.id} class="preset-card" aria-pressed={theme.preset === choice.id}
          disabled={disabled} onClick={() => save({ preset: choice.id })}>
          <span class={`swatch ${choice.id}`} aria-hidden="true"/>
          <span class="row spread"><strong>{choice.label}</strong>{theme.preset === choice.id && <CheckIcon/>}</span>
          <small>{choice.note}</small>
        </button>)}
      </div>
    </section>
    <div class="split-grid">
      <section class="panel stack">
        <h2>像素伙伴</h2>
        <p class="muted">使用网关本地的可选资源包。没有对应图片时，伙伴自动隐藏。</p>
        <label class="row toggle-label"><input type="checkbox" checked={theme.sprite_enabled} disabled={disabled}
          onChange={event => save({ sprite_enabled: event.currentTarget.checked })}/>显示伙伴</label>
        <div class="row wrap" role="group" aria-label="角色">
          {adapters.map(id => <button type="button" key={id} class="pill" aria-pressed={theme.sprite_model === id}
            disabled={disabled} onClick={() => save({ sprite_model: id as SpriteModel })}><AgentIcon id={id}/>{agentLabel[id]}</button>)}
        </div>
        <label class="field"><span>状态</span><select disabled={disabled} value={theme.sprite_mood}
          onChange={event => save({ sprite_mood: event.currentTarget.value as SpriteMood })}>
          <option value="idle">待机</option><option value="focus">专注</option><option value="happy">开心</option>
        </select></label>
      </section>
      <section class="panel stack">
        <h2>自定义图片</h2>
        <p class="muted">仅选择你有权使用的 PNG、JPEG 或 WebP 文件。选择后会上传到当前网关。</p>
        <div class="row wrap">
          <label class={`file-button ${disabled ? 'file-disabled' : ''}`}><UploadIcon/>上传壁纸
            <input type="file" accept={accept} disabled={disabled} onChange={event => {
              const input = event.currentTarget;
              const file = input.files?.[0]; if (file) upload('wallpaper', file); input.value = '';
            }}/>
          </label>
          {theme.wallpaper_url && <button type="button" disabled={disabled} onClick={() => save({ wallpaper_url: null })}>恢复渐变</button>}
        </div>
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
        </div>
      </section>
    </div>
  </section>;
}
