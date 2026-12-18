import { t } from '../i18n';
import './colab.css';
import { useEffect, useState } from '../kit';
import { apiFetch, errorText } from '../api';
import { isEphemeralNode } from '../fleetSeats';
import { refreshMesh, useStore } from '../state';
import type { ComputeBindResponse, ComputeSnippetResponse } from '../types';
import { Modal, Notice } from '../ui';

async function copyText(text: string, onDone: (ok: boolean) => void) {
  try {
    await navigator.clipboard.writeText(text);
    onDone(true);
  } catch {
    onDone(false);
  }
}

export default function ComputeModal({ nodeId, close }: { nodeId: string; close: () => void }) {
  const nodes = useStore(s => s.nodes);
  const hostNodes = nodes.filter(n => !isEphemeralNode(n) && (n.kind ?? 'host') === 'host');
  const [info, setInfo] = useState<ComputeSnippetResponse>();
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState('');
  const [error, setError] = useState('');
  const [copied, setCopied] = useState('');

  useEffect(() => {
    const abort = new AbortController();
    setLoading(true); setError('');
    void apiFetch<ComputeSnippetResponse>(`/api/compute/${encodeURIComponent(nodeId)}/snippet`, { signal: abort.signal })
      .then(res => { if (!abort.signal.aborted) setInfo(res); })
      .catch(err => { if (!abort.signal.aborted) setError(errorText(err)); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [nodeId]);

  async function toggleBind(consumerId: string, bound: boolean) {
    if (busyId) return;
    setBusyId(consumerId); setError('');
    try {
      const res = await apiFetch<ComputeBindResponse>(`/api/compute/${encodeURIComponent(nodeId)}/bind`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ consumer_node_id: consumerId, action: bound ? 'unbind' : 'bind' }),
      });
      setInfo(prev => prev ? { ...prev, bound_consumers: res.bound_consumers } : prev);
      void refreshMesh();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusyId('');
    }
  }

  const boundSet = new Set(info?.bound_consumers ?? []);
  return <Modal title={t('managedProxy', { name: info?.node_name ?? nodeId })} close={close} busy={Boolean(busyId)}>
    <div class="stack">
      <p class="muted">{t('credentialHint')} <code>/v1/models</code> {t('and')} <code>/v1/chat/completions</code>{t('revokeHint')}</p>
      {error && <Notice error>{error}</Notice>}
      {loading && <Notice>{t('readingCompute')}</Notice>}
      {info && <>
        <div class="ephem-meta-row">
          <span class={'ephem-badge' + (info.openai_proxy_ready ? ' ok' : '')}>
            {info.openai_proxy_ready ? t('proxyReady') : t('noInference')}
          </span>
          {info.model_id && <span>{t('modelTag')} {info.model_id}</span>}
        </div>
        {info.bind_hint && <Notice>{info.bind_hint}</Notice>}
        {info.openai_proxy_ready && info.base_url && info.compute_token && <div class="ephem-code-box">
          <div class="ephem-code-head">
            <span>{t('openaiCard')}</span>
          </div>
          <div class="ephem-kv-row">
            <small>OPENAI_BASE_URL</small>
            <code class="ephem-kv-val">{info.base_url}</code>
            <button type="button" onClick={() => void copyText(info.base_url, ok => setCopied(ok ? t('copiedBaseUrl') : t('copyManual')))}>{t('copyValue')}</button>
          </div>
          <div class="ephem-kv-row">
            <small>OPENAI_API_KEY</small>
            <code class="ephem-kv-val">{info.compute_token}</code>
            <button type="button" onClick={() => info.compute_token && void copyText(info.compute_token, ok => setCopied(ok ? t('copiedApiKey') : t('copyManual')))}>{t('copyValue')}</button>
          </div>
        </div>}
        {info.env_snippet && <div class="ephem-code-box">
          <div class="ephem-code-head">
            <span>{t('env')}</span>
            <button type="button" class="primary" onClick={() => void copyText(info.env_snippet, ok => setCopied(ok ? t('copiedEnv') : t('copyFailed')))}>{t('copyEnv')}</button>
          </div>
          <pre class="ephem-pre">{info.env_snippet}</pre>
        </div>}
        {info.curl_snippet && <div class="ephem-code-box">
          <div class="ephem-code-head">
            <span>{t('curlTest')}</span>
            <button type="button" onClick={() => void copyText(info.curl_snippet, ok => setCopied(ok ? t('copiedCurl') : t('copyFailed')))}>{t('copyCurl')}</button>
          </div>
          <pre class="ephem-pre">{info.curl_snippet}</pre>
        </div>}
        {copied && <Notice>{copied}</Notice>}
        {hostNodes.length > 0 && <div class="ephem-arch">
          <small class="ephem-subhead">{t('bindings')}</small>
          {hostNodes.map(host => {
            const bound = boundSet.has(host.id);
            return <div key={host.id} class="ephem-bind-row">
              <div>
                <strong>{host.name}</strong>
                <small>{host.id} · {bound ? t('bound') : t('unbound')}</small>
              </div>
              <button type="button" class={bound ? '' : 'primary'} disabled={Boolean(busyId)}
                onClick={() => void toggleBind(host.id, bound)}>
                {busyId === host.id ? t('processing') : bound ? t('unbind') : t('bindCompute')}
              </button>
            </div>;
          })}
        </div>}
      </>}
    </div>
  </Modal>;
}
