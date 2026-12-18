import { useEffect, useRef, useState } from 'preact/hooks';
import {
  buildAgentExtensionPrompt, EXTENSION_TEMPLATES, extErrorText, isReservedExtId, isValidExtId,
  MAX_API_DOC_CHARS, scaffoldExtension, scheduleExtensionsRefresh, stageExtensionPrompt,
  type ExtensionTemplate, type ScaffoldExtensionResponse,
} from '../extensionsApi';
import { t, type Key } from '../i18n';
import { getState, refreshExtensions, subscribeState } from '../state';
import { Modal, Notice } from '../ui';

const TEMPLATE_LABELS: Readonly<Record<ExtensionTemplate, Key>> = {
  rag: 'extBuildTplRag',
  feed: 'extBuildTplFeed',
  compute: 'extBuildTplCompute',
  api: 'extBuildTplApi',
};

export interface BuildWithAgentProps {
  inline?: boolean;
  ready: boolean;
  localSetup: boolean;
  demo: boolean;
  epoch: number;
  close?: () => void;
  onScaffolded?: (res: ScaffoldExtensionResponse) => void;
}

export function BuildWithAgentModal({
  inline = false, ready, localSetup, demo, epoch, close, onScaffolded,
}: BuildWithAgentProps) {
  const [template, setTemplate] = useState<ExtensionTemplate>('rag');
  const [id, setId] = useState('');
  const [goal, setGoal] = useState('');
  const [endpointUrl, setEndpointUrl] = useState('');
  const [apiDoc, setApiDoc] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [copyStatus, setCopyStatus] = useState('');
  const mountedRef = useRef(true);
  const abortRef = useRef<AbortController>();
  const inFlightEpochRef = useRef<number | null>(null);
  const initialEpochRef = useRef(epoch);

  function abortInFlight(reconcile: boolean) {
    abortRef.current?.abort();
    abortRef.current = undefined;
    const pendingEpoch = inFlightEpochRef.current;
    inFlightEpochRef.current = null;
    if (reconcile && pendingEpoch !== null) {
      scheduleExtensionsRefresh(pendingEpoch, getState, refreshExtensions, subscribeState);
    }
  }

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortInFlight(true);
    };
  }, []);

  useEffect(() => {
    abortInFlight(true);
    setError('');
    setCopyStatus('');
    if (!inline && close && (epoch !== initialEpochRef.current || demo || !localSetup)) {
      close();
    }
  }, [epoch, demo, localSetup, inline, close]);

  const trimmedId = id.trim();
  const trimmedGoal = goal.trim();
  const idError = !trimmedId ? ''
    : !isValidExtId(trimmedId) ? t('extBuildIdInvalid')
      : isReservedExtId(trimmedId) ? t('extBuildIdReserved') : '';
  const formValid = Boolean(trimmedId && !idError && trimmedGoal);
  const canGenerate = ready && localSetup && !demo && !busy && formValid;

  async function submit() {
    if (!canGenerate) return;
    const startEpoch = epoch;
    const abort = new AbortController();
    abortRef.current?.abort();
    abortRef.current = abort;
    inFlightEpochRef.current = startEpoch;
    setBusy(true);
    setError('');
    setCopyStatus('');
    try {
      const res = await scaffoldExtension(trimmedId, template, abort.signal);
      if (abortRef.current === abort) inFlightEpochRef.current = null;
      const state = getState();
      if (abort.signal.aborted || !mountedRef.current || state.epoch !== startEpoch ||
        state.demo || state.mesh?.local_setup !== true) return;
      const prompt = buildAgentExtensionPrompt({
        id: trimmedId,
        template,
        goal: trimmedGoal,
        endpointUrl: endpointUrl.trim() || undefined,
        apiDoc: apiDoc.trim() || undefined,
        scaffoldPath: res?.path,
        files: res?.files,
      });
      stageExtensionPrompt(startEpoch, prompt);
      if (onScaffolded) onScaffolded(res);
      else scheduleExtensionsRefresh(startEpoch, getState, refreshExtensions, subscribeState);
      if (!inline) close?.();
      location.hash = '#commander';
    } catch (err) {
      if (abortRef.current === abort && !abort.signal.aborted) inFlightEpochRef.current = null;
      const state = getState();
      if (!abort.signal.aborted && mountedRef.current && state.epoch === startEpoch && !state.demo) {
        setError(extErrorText(err));
      }
    } finally {
      if (abortRef.current === abort) abortRef.current = undefined;
      if (mountedRef.current) setBusy(false);
    }
  }

  async function copyPrompt() {
    if (!formValid) return;
    const prompt = buildAgentExtensionPrompt({
      id: trimmedId,
      template,
      goal: trimmedGoal,
      endpointUrl: endpointUrl.trim() || undefined,
      apiDoc: apiDoc.trim() || undefined,
    });
    try {
      await navigator.clipboard.writeText(prompt);
      if (mountedRef.current) setCopyStatus(t('extBuildCopied'));
    } catch {
      if (mountedRef.current) setCopyStatus(t('manualCmd'));
    }
  }

  const body = <form class="ext-build" noValidate onSubmit={event => { event.preventDefault(); void submit(); }}>
    <p class="ext-note">{t('extBuildHint')}</p>
    {!localSetup && !demo && <Notice>{t('extHubLocalOnly')}</Notice>}
    {error && <Notice error>{error}</Notice>}
    <label class="field">
      <span>{t('extBuildTemplate')}</span>
      <select value={template} disabled={busy}
        onChange={e => setTemplate(e.currentTarget.value as ExtensionTemplate)}>
        {EXTENSION_TEMPLATES.map(tpl => <option key={tpl} value={tpl}>{t(TEMPLATE_LABELS[tpl])}</option>)}
      </select>
    </label>
    <div class="field">
      <label class="field">
        <span>{t('extBuildId')} *</span>
        <input type="text" maxLength={32} value={id} disabled={busy} placeholder="my-docs-rag"
          aria-invalid={idError ? 'true' : undefined}
          onInput={e => setId(e.currentTarget.value)}/>
      </label>
      <small class="ext-field-hint">{t('extBuildIdHint')}</small>
      {idError && <small class="ext-field-err" role="alert">{idError}</small>}
    </div>
    <label class="field">
      <span>{t('extBuildGoal')} *</span>
      <textarea value={goal} disabled={busy} placeholder={t('extBuildGoalPlaceholder')}
        onInput={e => setGoal(e.currentTarget.value)}/>
    </label>
    <label class="field">
      <span>{t('extBuildEndpoint')}</span>
      <input type="url" value={endpointUrl} disabled={busy} placeholder="https://example.invalid/api"
        onInput={e => setEndpointUrl(e.currentTarget.value)}/>
    </label>
    <label class="field">
      <span>{t('extBuildApiDoc')}</span>
      <textarea class="ext-doc-input" maxLength={MAX_API_DOC_CHARS} value={apiDoc} disabled={busy}
        placeholder={t('extBuildApiDocPlaceholder')}
        onInput={e => setApiDoc(e.currentTarget.value)}/>
    </label>
    <div class="row wrap">
      <button type="submit" class="primary" disabled={!canGenerate}>
        {busy ? t('extBuildSubmitting') : t('extBuildSubmit')}
      </button>
      <button type="button" disabled={!formValid || busy} onClick={() => void copyPrompt()}>
        {t('extBuildCopy')}
      </button>
      {!inline && close && <button type="button" disabled={busy} onClick={close}>{t('cancel')}</button>}
    </div>
    {copyStatus && <small class="ext-field-hint" role="status">{copyStatus}</small>}
  </form>;

  return !inline && close
    ? <Modal title={t('extBuildTitle')} close={close} busy={busy}>{body}</Modal>
    : body;
}

export default BuildWithAgentModal;
