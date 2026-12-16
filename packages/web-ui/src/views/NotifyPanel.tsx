import { useEffect, useState } from 'preact/hooks';
import { errorText, readNotifyConfig, testNotify, writeNotifyConfig } from '../api';
import type { NotifyChannelType, NotifyConfig, NotifyEventType } from '../types';
import { Notice } from '../ui';

const EVENTS: [NotifyEventType, string][] = [
  ['turn.approval_required', '等待审批'],
  ['turn.completed', '回合完成'],
  ['turn.failed', '回合失败'],
  ['node.online', '节点上线'],
  ['node.offline', '节点离线'],
  ['ephemeral.expiring', '临时云算力即将到期'],
];
const TYPES: [NotifyChannelType, string][] = [
  ['feishu', '飞书机器人'], ['dingtalk', '钉钉机器人'], ['wecom', '企业微信'],
  ['telegram', 'Telegram'], ['bark', 'Bark (iOS)'], ['ntfy', 'ntfy'], ['webhook', '自定义 Webhook'],
];

export function NotifyPanel({ demo, ready }: { demo: boolean; ready: boolean }) {
  const [cfg, setCfg] = useState<NotifyConfig>();
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [type, setType] = useState<NotifyChannelType>('feishu');
  const [label, setLabel] = useState('');
  const [endpoint, setEndpoint] = useState('');
  const [secret, setSecret] = useState('');
  const [extra, setExtra] = useState('');
  const [allowHttp, setAllowHttp] = useState(false);

  useEffect(() => {
    if (!ready) return;
    const abort = new AbortController();
    void readNotifyConfig(abort.signal).then(res => { if (!abort.signal.aborted) setCfg(res); })
      .catch(err => { if (!abort.signal.aborted) setError(errorText(err)); });
    return () => abort.abort();
  }, [ready, demo]);

  const disabled = !ready || demo || busy;

  async function save(patch: Record<string, unknown>, okText: string): Promise<boolean> {
    if (disabled) return false;
    setBusy(true); setError(''); setNotice('');
    try {
      setCfg(await writeNotifyConfig(patch));
      setNotice(okText);
      return true;
    } catch (err) { setError(errorText(err)); return false; }
    finally { setBusy(false); }
  }

  async function runTest(channelId?: string) {
    if (disabled) return;
    setBusy(true); setError(''); setNotice('');
    try {
      const res = await testNotify(channelId);
      setNotice(res.ok ? `测试推送已发送（成功 ${res.sent}）。` : `推送未全部成功（成功 ${res.sent} / 失败 ${res.failed}）。`);
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  function addChannel(event: Event) {
    event.preventDefault();
    const config: Record<string, unknown> = { type };
    if (allowHttp) config.allow_http = true;
    if (type === 'feishu' || type === 'dingtalk' || type === 'wecom') {
      config.webhook_url = endpoint.trim();
      if (secret.trim() && type !== 'wecom') config.secret = secret.trim();
    } else if (type === 'telegram') {
      if (endpoint.trim()) config.api_base = endpoint.trim();
      config.bot_token = secret.trim();
      config.chat_id = extra.trim();
    } else if (type === 'bark') {
      config.server_url = endpoint.trim();
      config.device_key = secret.trim();
    } else if (type === 'ntfy') {
      config.server_url = endpoint.trim();
      config.topic = extra.trim();
      if (secret.trim()) config.token = secret.trim();
    } else {
      config.url = endpoint.trim();
      if (secret.trim()) config.secret = secret.trim();
    }
    void save({ add_channel: { label: label.trim() || type, config } }, '已添加推送渠道（凭据保存于本地受限配置文件，接口读取自动脱敏）。')
      .then(ok => { if (ok) { setLabel(''); setEndpoint(''); setSecret(''); setExtra(''); setAllowHttp(false); } });
  }

  return <section class="panel stack">
    <div class="row spread wrap">
      <h2>多渠道推送通知</h2>
      {cfg && <label class="row"><input type="checkbox" checked={cfg.enabled} disabled={disabled}
        onChange={e => void save({ enabled: e.currentTarget.checked }, e.currentTarget.checked ? '已启用推送通知。' : '已暂停推送通知。')}/>启用通知</label>}
    </div>
    <p class="muted">支持飞书、钉钉、企业微信、Telegram、Bark、ntfy 与自定义 Webhook；读取接口自动脱敏，不回显令牌或完整地址。</p>
    {demo && <Notice>LIVE DEMO 下禁止修改或发送真实推送通知。</Notice>}
    {error && <Notice error>{error}</Notice>}
    {notice && <Notice>{notice}</Notice>}
    {cfg && <>
      <div class="row wrap" role="group" aria-label="触发事件">
        {EVENTS.map(([id, name]) => {
          const on = cfg.events.includes(id);
          return <button key={id} type="button" class="pill" aria-pressed={on} disabled={disabled}
            onClick={() => void save({ events: on ? cfg.events.filter(x => x !== id) : [...cfg.events, id] }, '已更新触发事件。')}>{name}</button>;
        })}
      </div>
      {cfg.channels.length ? <div class="stack">
        {cfg.channels.map(ch => <div key={ch.id} class="peer-row row spread wrap">
          <div><strong>{ch.label || ch.id}</strong><br/>
            <small>{String(ch.config.type || ch.config.channel || 'channel')} · 凭据与地址已脱敏</small></div>
          <div class="row wrap">
            <button type="button" disabled={disabled} onClick={() => void runTest(ch.id)}>发送测试</button>
            <button type="button" disabled={disabled} onClick={() => void save({ remove_channel_id: ch.id }, '已移除渠道。')}>移除</button>
          </div>
        </div>)}
      </div> : <p class="muted">尚未添加推送渠道。</p>}
      <form class="stack" onSubmit={addChannel}>
        <div class="split-grid">
          <label class="field"><span>渠道类型</span><select value={type} disabled={disabled}
            onChange={e => {
              setType(e.currentTarget.value as NotifyChannelType);
              setEndpoint(''); setSecret(''); setExtra(''); setAllowHttp(false);
            }}>
            {TYPES.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
          </select></label>
          <label class="field"><span>备注名</span><input type="text" value={label} disabled={disabled} placeholder="如：我的手机 Bark"
            onInput={e => setLabel(e.currentTarget.value)}/></label>
        </div>
        <label class="field"><span>{type === 'telegram' ? 'API Base（可选，默认官方）' : type === 'bark' || type === 'ntfy' ? 'Server URL' : 'Webhook URL'}</span>
          <input type="url" required={type !== 'telegram'} value={endpoint} disabled={disabled}
            placeholder={type === 'ntfy' ? 'https://ntfy.sh' : 'https://...'}
            onInput={e => setEndpoint(e.currentTarget.value)}/></label>
        <div class="split-grid">
          {type !== 'wecom' && <label class="field"><span>{type === 'telegram' ? 'Bot Token' : type === 'bark' ? 'Device Key' : type === 'ntfy' ? 'Bearer Token（可选）' : '签名 Secret（可选）'}</span>
            <input type="password" required={type === 'telegram' || type === 'bark'} value={secret} disabled={disabled}
              autoComplete="off" onInput={e => setSecret(e.currentTarget.value)}/></label>}
          {(type === 'telegram' || type === 'ntfy') && <label class="field"><span>{type === 'telegram' ? 'Chat ID' : 'Topic'}</span>
            <input type="text" required value={extra} disabled={disabled} onInput={e => setExtra(e.currentTarget.value)}/></label>}
        </div>
        <div class="row spread wrap">
          <label class="row"><input type="checkbox" checked={allowHttp} disabled={disabled}
            onChange={e => setAllowHttp(e.currentTarget.checked)}/>允许私网 HTTP（自建局域网服务）</label>
          <button type="submit" class="primary" disabled={disabled}>添加推送渠道</button>
        </div>
      </form>
    </>}
  </section>;
}
