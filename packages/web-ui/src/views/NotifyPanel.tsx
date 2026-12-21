import { t, type Key } from '../i18n';
import { useEffect, useState } from 'preact/hooks';
import {
  buildNotifyAgentPrompt, copyAgentText, parseNotifyAgentConfig, readClipboardText,
} from '../agentReady';
import { errorText } from '../api';
import { readNotifyConfig, testNotify, writeNotifyConfig } from '../routeApi';
import type { NotifyChannelType, NotifyConfig, NotifyEventType } from '../types';
import { Notice } from '../ui';
import { disablePush, enablePush, preparePush, pushError, pushSupport, type PushState } from '../webpush';

function WebPushSettings({ active }: { active: boolean }) {
  const [browser, setBrowser] = useState<PushState>();
  const [status, setStatus] = useState<Key>();
  const [busy, setBusy] = useState(false);
  const [attempt, retry] = useState(0);

  useEffect(() => {
    setBrowser(undefined);
    const unsupported = pushSupport();
    setStatus(unsupported);
    if (!active || unsupported) return;
    const abort = new AbortController();
    void preparePush(abort.signal).then(value => {
      if (!abort.signal.aborted) setBrowser(value);
    }).catch(error => { if (!abort.signal.aborted) setStatus(pushError(error)); });
    return () => abort.abort();
  }, [active, attempt]);

  async function toggle() {
    if (!active || busy || !browser) return;
    setBusy(true);
    setStatus(undefined);
    try {
      if (browser.id) {
        await disablePush(browser);
        setBrowser({ ...browser, id: undefined });
      } else {
        const id = await enablePush(browser);
        if (id) setBrowser({ ...browser, id });
        else setStatus(pushSupport() ?? 'pushPermission');
      }
    } catch (error) { setStatus(pushError(error)); }
    finally { setBusy(false); }
  }

  const blocked = status === 'pushDenied' || status === 'pushCrypto' || status === 'pushUnsupported' || status === 'pushInsecure';
  return <section class="stack">
    <div class="row spread wrap">
      <h3>{t('webPush')}</h3>
      {browser && !blocked && <button type="button" role="switch" aria-checked={!!browser.id}
        aria-label={t('webPush')} disabled={!active || busy} onClick={() => void toggle()}>
        {t(browser.id ? 'pushDisable' : 'pushEnable')}
      </button>}
      {active && !browser && status === 'pushFailed' && <button type="button"
        onClick={() => retry(attempt + 1)}>{t('pushRetry')}</button>}
    </div>
    <p class="muted">{t('pushHint')}</p>
    {active && <div role="status" aria-live="polite">
      {t(status ?? (!browser || busy ? 'pushChecking' : browser.id ? 'pushOn' : 'pushOff'))}
    </div>}
  </section>;
}

export function NotifyPanel({ demo, ready }: { demo: boolean; ready: boolean }) {
  const EVENTS: [NotifyEventType, string][] = [
    ['turn.approval_required', t('waitApproval')],
    ['turn.completed', t('turnDone')],
    ['turn.failed', t('turnError')],
    ['node.online', t('nodeOnline')],
    ['node.offline', t('nodeOffline')],
    ['ephemeral.expiring', t('expiring')],
  ];
  const TYPES: [NotifyChannelType, string][] = [
    ['feishu', t('feishu')], ['dingtalk', t('dingtalk')], ['wecom', t('wecom')],
    ['telegram', 'Telegram'], ['bark', 'Bark (iOS)'], ['ntfy', 'ntfy'], ['webhook', t('webhook')],
  ];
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
  const [addTouched, setAddTouched] = useState(false);
  const [addOpen, setAddOpen] = useState(false);
  const [pasteOpen, setPasteOpen] = useState(false);
  const [pasteRaw, setPasteRaw] = useState('');

  useEffect(() => {
    if (!ready) return;
    const abort = new AbortController();
    void readNotifyConfig(abort.signal).then(res => { if (!abort.signal.aborted) setCfg(res); })
      .catch(err => { if (!abort.signal.aborted) setError(errorText(err)); });
    return () => abort.abort();
  }, [ready, demo]);

  const disabled = !ready || demo || busy;
  const showAddForm = cfg ? (addTouched ? addOpen : cfg.channels.length === 0) : false;

  async function save(patch: Record<string, unknown>, okText: string): Promise<NotifyConfig | null> {
    if (disabled) return null;
    setBusy(true); setError(''); setNotice('');
    try {
      const next = await writeNotifyConfig(patch);
      setCfg(next);
      setNotice(okText);
      return next;
    } catch (err) { setError(errorText(err)); return null; }
    finally { setBusy(false); }
  }

  async function runTest(channelId?: string) {
    if (disabled) return;
    setBusy(true); setError(''); setNotice('');
    try {
      const res = await testNotify(channelId);
      setNotice(res.ok ? t('testSent', { sent: res.sent }) : t('testPartial', { sent: res.sent, failed: res.failed }));
    } catch (err) { setError(errorText(err)); }
    finally { setBusy(false); }
  }

  async function copyNotifyPrompt() {
    setError('');
    const ok = await copyAgentText(buildNotifyAgentPrompt(type));
    setNotice(t(ok ? 'arNotifyPromptCopied' : 'manualCmd'));
  }

  function applyPastedNotify(raw: string) {
    const parsed = parseNotifyAgentConfig(raw, type);
    if (!parsed.ok) {
      setError(t(parsed.errorKey));
      setNotice('');
      return;
    }
    const { values } = parsed;
    setType(values.type);
    setLabel(values.label);
    setEndpoint(values.endpoint);
    setSecret(values.secret);
    setExtra(values.extra);
    setAllowHttp(values.allowHttp);
    setError('');
    setPasteOpen(false);
    setPasteRaw('');
    setNotice(t('arNotifyFilled', { type: values.type }));
  }

  async function pasteNotifyConfig() {
    setError('');
    const clip = await readClipboardText();
    if (clip) {
      applyPastedNotify(clip);
    } else {
      setPasteOpen(true);
      setNotice(t('arNotifyPastePrompt'));
    }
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
    void save({ add_channel: { label: label.trim() || type, config } }, t('addedChannel'))
      .then(next => {
        if (next) {
          setLabel(''); setEndpoint(''); setSecret(''); setExtra(''); setAllowHttp(false);
          setPasteOpen(false); setPasteRaw('');
          setAddTouched(true); setAddOpen(false);
        }
      });
  }

  return <section class="panel stack">
    <h2>{t('notifications')}</h2>
    <p class="muted">{t('notifyHint')}</p>
    {cfg && <div class="settings-list">
      <label class="setting-row">
        <span class="setting-row-meta">
          <strong class="setting-row-title">{t('enableNotify')}</strong>
          <small class="setting-row-desc">{t('enableNotifyDesc')}</small>
        </span>
        <span class="setting-row-ctrl">
          <input type="checkbox" class="ios-switch" checked={cfg.enabled} disabled={disabled}
            onChange={e => void save({ enabled: e.currentTarget.checked }, e.currentTarget.checked ? t('enabledNotify') : t('pausedNotify'))}/>
        </span>
      </label>
    </div>}
    {demo && <Notice>{t('notifyDemo')}</Notice>}
    <WebPushSettings active={ready && !demo}/>
    {error && <Notice error>{error}</Notice>}
    {notice && <Notice>{notice}</Notice>}
    {cfg && <>
      <div class="row wrap" role="group" aria-label={t('events')}>
        {EVENTS.map(([id, name]) => {
          const on = cfg.events.includes(id);
          return <button key={id} type="button" class="pill" aria-pressed={on} disabled={disabled}
            onClick={() => void save({ events: on ? cfg.events.filter(x => x !== id) : [...cfg.events, id] }, t('updatedEvents'))}>{name}</button>;
        })}
      </div>
      {cfg.channels.length ? <div class="stack">
        {cfg.channels.map(ch => <div key={ch.id} class="peer-row row spread wrap">
          <div><strong>{ch.label || ch.id}</strong><br/>
            <small>{String(ch.config.type || ch.config.channel || 'channel')} {t('hidden')}</small></div>
          <div class="row wrap">
            <button type="button" disabled={disabled} onClick={() => void runTest(ch.id)}>{t('sendTest')}</button>
            <button type="button" disabled={disabled} onClick={() => {
              if (window.confirm(t('channelRemoveConfirm', { name: ch.label || ch.id }))) {
                void save({ remove_channel_id: ch.id }, t('channelRemoved')).then(next => {
                  if (next && next.channels.length === 0) { setAddTouched(false); setAddOpen(false); }
                });
              }
            }}>{t('remove')}</button>
          </div>
        </div>)}
      </div> : <p class="muted">{t('noChannels')}</p>}
      {!showAddForm ? <div class="row wrap">
        <button type="button" disabled={disabled} onClick={() => { setAddTouched(true); setAddOpen(true); }}>
          {t('arNotifyAddToggle')}
        </button>
      </div> : <form class="stack" onSubmit={addChannel}>
        <div class="row wrap">
          <button type="button" disabled={disabled} onClick={() => void copyNotifyPrompt()}>{t('arNotifyCopyPrompt')}</button>
          <button type="button" disabled={disabled} onClick={() => void pasteNotifyConfig()}>{t('arNotifyPasteFill')}</button>
          {cfg.channels.length > 0 && <button type="button" disabled={disabled}
            onClick={() => { setAddTouched(true); setAddOpen(false); setPasteOpen(false); setPasteRaw(''); }}>
            {t('arNotifyAddCollapse')}
          </button>}
        </div>
        {pasteOpen && <div class="panel stack">
          <textarea rows={4} value={pasteRaw} disabled={disabled} placeholder={t('arNotifyPastePlaceholder')}
            onInput={e => setPasteRaw(e.currentTarget.value)}/>
          <div class="row wrap">
            <button type="button" class="primary" disabled={disabled || !pasteRaw.trim()}
              onClick={() => applyPastedNotify(pasteRaw)}>{t('arNotifyPasteApply')}</button>
            <button type="button" disabled={disabled}
              onClick={() => { setPasteOpen(false); setPasteRaw(''); }}>{t('arNotifyPasteCancel')}</button>
          </div>
        </div>}
        <div class="split-grid">
          <label class="field"><span>{t('channelType')}</span><select value={type} disabled={disabled}
            onChange={e => {
              setType(e.currentTarget.value as NotifyChannelType);
              setEndpoint(''); setSecret(''); setExtra(''); setAllowHttp(false);
            }}>
            {TYPES.map(([id, name]) => <option key={id} value={id}>{name}</option>)}
          </select></label>
          <label class="field"><span>{t('alias')}</span><input type="text" value={label} disabled={disabled} placeholder={t('aliasHint')}
            onInput={e => setLabel(e.currentTarget.value)}/></label>
        </div>
        <label class="field"><span>{type === 'telegram' ? t('apiBase') : type === 'bark' || type === 'ntfy' ? t('serverUrl') : t('hookUrl')}</span>
          <input type="url" required={type !== 'telegram'} value={endpoint} disabled={disabled}
            placeholder={type === 'ntfy' ? 'https://ntfy.sh' : 'https://...'}
            onInput={e => setEndpoint(e.currentTarget.value)}/></label>
        <div class="split-grid">
          {type !== 'wecom' && <label class="field"><span>{type === 'telegram' ? t('botToken') : type === 'bark' ? t('deviceKey') : type === 'ntfy' ? t('bearer') : t('secret')}</span>
            <input type="password" required={type === 'telegram' || type === 'bark'} value={secret} disabled={disabled}
              autoComplete="off" onInput={e => setSecret(e.currentTarget.value)}/></label>}
          {(type === 'telegram' || type === 'ntfy') && <label class="field"><span>{type === 'telegram' ? t('chatId') : t('topic')}</span>
            <input type="text" required value={extra} disabled={disabled} onInput={e => setExtra(e.currentTarget.value)}/></label>}
        </div>
        <div class="setting-row setting-row-compact">
          <label class="setting-row-meta" for="notify-allow-http">
            <strong class="setting-row-title">{t('privateHttp')}</strong>
            <small class="setting-row-desc">{t('privateHttpDesc')}</small>
          </label>
          <span class="setting-row-ctrl">
            <input id="notify-allow-http" type="checkbox" class="ios-switch" checked={allowHttp} disabled={disabled}
              onChange={e => setAllowHttp(e.currentTarget.checked)}/>
            <button type="submit" class="primary" disabled={disabled}>{t('addChannel')}</button>
          </span>
        </div>
      </form>}
    </>}
  </section>;
}
