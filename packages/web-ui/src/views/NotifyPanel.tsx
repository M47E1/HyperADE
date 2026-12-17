import { t as tx } from '../i18n/settings';
import { useEffect, useState } from 'preact/hooks';
import { errorText } from '../api';
import { readNotifyConfig, testNotify, writeNotifyConfig } from '../preferencesApi';
import type { NotifyChannelType, NotifyConfig, NotifyEventType } from '../types';
import { Notice } from '../ui';

const eventOptions = (): [NotifyEventType, string][] => [
  ['turn.approval_required', tx('notify.eventApprovalRequired')],
  ['turn.completed', tx('notify.eventTurnCompleted')],
  ['turn.failed', tx('notify.eventTurnFailed')],
  ['node.online', tx('notify.eventNodeOnline')],
  ['node.offline', tx('notify.eventNodeOffline')],
  ['ephemeral.expiring', tx('notify.eventEphemeralExpiring')],
];
const channelOptions = (): [NotifyChannelType, string][] => [
  ['feishu', tx('notify.channelFeishu')], ['dingtalk', tx('notify.channelDingtalk')], ['wecom', tx('notify.channelWecom')],
  ['telegram', tx('notify.channelTelegram')], ['bark', tx('notify.channelBark')], ['ntfy', tx('notify.channelNtfy')], ['webhook', tx('notify.channelWebhook')],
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
      setNotice(res.ok ? tx('notify.testSent', { sent: res.sent }) : tx('notify.testPartial', { sent: res.sent, failed: res.failed }));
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
    void save({ add_channel: { label: label.trim() || type, config } }, tx('notify.channelAdded'))
      .then(ok => { if (ok) { setLabel(''); setEndpoint(''); setSecret(''); setExtra(''); setAllowHttp(false); } });
  }

  return <section class="panel stack">
    <div class="row spread wrap">
      <h2>{tx('notify.title')}</h2>
      {cfg && <label class="row"><input type="checkbox" checked={cfg.enabled} disabled={disabled}
        onChange={e => void save({ enabled: e.currentTarget.checked }, e.currentTarget.checked ? tx('notify.enabledNotice') : tx('notify.pausedNotice'))}/>{tx('notify.enableLabel')}</label>}
    </div>
    <p class="muted">{tx('notify.subtitle')}</p>
    {demo && <Notice>{tx('notify.demoDisabled')}</Notice>}
    {error && <Notice error>{error}</Notice>}
    {notice && <Notice>{notice}</Notice>}
    {cfg && <>
      <div class="row wrap" role="group" aria-label={tx('notify.triggerEventsAria')}>
        {eventOptions().map(([id, name]) => {
          const on = cfg.events.includes(id);
          return <button key={id} type="button" class="pill" aria-pressed={on} disabled={disabled}
            onClick={() => void save({ events: on ? cfg.events.filter(x => x !== id) : [...cfg.events, id] }, tx('notify.eventsUpdated'))}>{name}</button>;
        })}
      </div>
      {cfg.channels.length ? <div class="stack">
        {cfg.channels.map(ch => <div key={ch.id} class="peer-row row spread wrap">
          <div><strong>{ch.label || ch.id}</strong><br/>
            <small>{tx('notify.redactedMeta', { type: String(ch.config.type || ch.config.channel || 'channel') })}</small></div>
          <div class="row wrap">
            <button type="button" disabled={disabled} onClick={() => void runTest(ch.id)}>{tx('notify.sendTest')}</button>
            <button type="button" disabled={disabled} onClick={() => void save({ remove_channel_id: ch.id }, tx('notify.channelRemoved'))}>{tx('notify.remove')}</button>
          </div>
        </div>)}
      </div> : <p class="muted">{tx('notify.emptyChannels')}</p>}
      <form class="stack" onSubmit={addChannel}>
        <div class="split-grid">
          <label class="field"><span>{tx('notify.channelType')}</span><select value={type} disabled={disabled}
            onChange={e => {
              setType(e.currentTarget.value as NotifyChannelType);
              setEndpoint(''); setSecret(''); setExtra(''); setAllowHttp(false);
            }}>
            {channelOptions().map(([id, name]) => <option key={id} value={id}>{name}</option>)}
          </select></label>
          <label class="field"><span>{tx('notify.remarkLabel')}</span><input type="text" value={label} disabled={disabled} placeholder={tx('notify.remarkPlaceholder')}
            onInput={e => setLabel(e.currentTarget.value)}/></label>
        </div>
        <label class="field"><span>{type === 'telegram' ? tx('notify.apiBaseOptional') : type === 'bark' || type === 'ntfy' ? tx('notify.serverUrl') : tx('notify.webhookUrl')}</span>
          <input type="url" required={type !== 'telegram'} value={endpoint} disabled={disabled}
            placeholder={type === 'ntfy' ? 'https://ntfy.sh' : 'https://...'}
            onInput={e => setEndpoint(e.currentTarget.value)}/></label>
        <div class="split-grid">
          {type !== 'wecom' && <label class="field"><span>{type === 'telegram' ? tx('notify.botToken') : type === 'bark' ? tx('notify.deviceKey') : type === 'ntfy' ? tx('notify.bearerTokenOptional') : tx('notify.signingSecretOptional')}</span>
            <input type="password" required={type === 'telegram' || type === 'bark'} value={secret} disabled={disabled}
              autoComplete="off" onInput={e => setSecret(e.currentTarget.value)}/></label>}
          {(type === 'telegram' || type === 'ntfy') && <label class="field"><span>{type === 'telegram' ? 'Chat ID' : 'Topic'}</span>
            <input type="text" required value={extra} disabled={disabled} onInput={e => setExtra(e.currentTarget.value)}/></label>}
        </div>
        <div class="row spread wrap">
          <label class="row"><input type="checkbox" checked={allowHttp} disabled={disabled}
            onChange={e => setAllowHttp(e.currentTarget.checked)}/>{tx('notify.allowPrivateHttp')}</label>
          <button type="submit" class="primary" disabled={disabled}>{tx('notify.addChannel')}</button>
        </div>
      </form>
    </>}
  </section>;
}
