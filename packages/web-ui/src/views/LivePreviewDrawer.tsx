import { useState } from 'preact/hooks';
import { isLoopbackHost, slotPorts } from '../commanderOpsApi';
import { t } from '../i18n';
import { Modal } from '../ui';
import './livePreview.css';

export { isLoopbackHost, slotPorts };

export function buildSlotPreviewUrl(portBase: number, port: number, rawPath = ''): string | null {
  if (!slotPorts(portBase).includes(port)) return null;
  const path = rawPath.trim() || '/';
  let decoded: string;
  try { decoded = decodeURIComponent(rawPath); } catch { return null; }
  for (const value of [rawPath, decoded]) {
    const clean = value.trim();
    if (/[\\\u0000-\u001f\u007f]/.test(value) || clean.includes('://') || clean.startsWith('//') ||
        /^[a-z][a-z\d+.-]*:/i.test(clean) || /^\/?[^/?#]*@/.test(clean) ||
        clean.split(/[/?#]/).includes('..')) return null;
  }
  const url = new URL(path.startsWith('/') ? path : '/' + path, 'http://127.0.0.1:' + port);
  return url.protocol === 'http:' && url.hostname === '127.0.0.1' && Number(url.port) === port ? url.href : null;
}

export default function LivePreviewDrawer({ portBase, close, onSendToThread }: {
  portBase: number; close: () => void; onSendToThread?: (text: string) => void;
}) {
  const [port, setPort] = useState(portBase);
  const [path, setPath] = useState('/');
  const [reload, setReload] = useState(0);
  const [note, setNote] = useState('');
  const previewUrl = buildSlotPreviewUrl(portBase, port, path);

  return <Modal title={t('slotPreviewTitle')} close={close} dirty={!!note || path !== '/' || port !== portBase}>
    <div class="stack slot-preview">
      <div class="row wrap">
        <label class="field">{t('slotPreviewPort')}
          <select value={port} onChange={e => setPort(Number(e.currentTarget.value))}>
            {slotPorts(portBase).map(p => <option key={p} value={p}>{p}</option>)}
          </select>
        </label>
        <label class="field">{t('slotPreviewPath')}
          <input value={path} onInput={e => setPath(e.currentTarget.value)}/>
        </label>
        <button type="button" disabled={!previewUrl} onClick={() => setReload(n => n + 1)}>{t('slotPreviewReload')}</button>
      </div>
      {previewUrl ? <>
        <code>{previewUrl}</code>
        <iframe key={reload} src={previewUrl} sandbox="allow-scripts allow-forms allow-same-origin"
          referrerPolicy="no-referrer" title={t('slotPreviewTitle')}/>
      </> : <span role="alert">{t('slotPreviewInvalid')}</span>}
      <label class="field">{t('slotPreviewNote')}
        <input value={note} onInput={e => setNote(e.currentTarget.value)}/>
      </label>
      <button type="button" class="primary" disabled={!previewUrl || !onSendToThread} onClick={() => {
        if (!previewUrl || !onSendToThread) return;
        onSendToThread([previewUrl, note.trim()].filter(Boolean).join('\n'));
        close();
      }}>{t('slotPreviewSend')}</button>
    </div>
  </Modal>;
}
