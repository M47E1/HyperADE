import { useMemo, useState } from 'preact/hooks';
import { dropQr } from '../dropQr';
import { t } from '../i18n';
import { dropShareUrl } from '../routeApi';
import { Modal, Notice } from '../ui';

export default function DropShareQrModal({ node, id, copy, close }: {
  node: string; id: string; copy: (text: string) => Promise<void>; close: () => void;
}) {
  const url = dropShareUrl(node, id);
  const qr = useMemo(() => dropQr(url), [url]);
  const [status, setStatus] = useState<'copyingLink' | 'dropLinkCopied' | 'dropCopyFailed'>();
  async function copyLink() {
    setStatus('copyingLink');
    try { await copy(url); setStatus('dropLinkCopied'); }
    catch { setStatus('dropCopyFailed'); }
  }
  return <Modal title={t('dropQrTitle')} close={close}>
    <div class="stack drop-share-qr">
      {qr ? <svg role="img" aria-label={t('dropQrTitle')} viewBox={`0 0 ${qr.size} ${qr.size}`}
        width={qr.size * 5} shape-rendering="crispEdges">
        <rect width="100%" height="100%" fill="#fff"/>
        <path d={qr.path} fill="#000"/>
      </svg> : <Notice>{t('dropQrTooLong')}</Notice>}
      <input aria-label={t('dropLink')} readOnly value={url} onFocus={e => e.currentTarget.select()}/>
      <div class="row wrap">
        <button type="button" disabled={status === 'copyingLink'} onClick={() => void copyLink()}>{t('dropCopyLink')}</button>
        {status && <small role={status === 'dropCopyFailed' ? 'alert' : 'status'}>{t(status)}</small>}
      </div>
      <p class="muted">{t('dropQrHint')}</p>
    </div>
  </Modal>;
}
