import type { RefObject } from 'preact';
import { useEffect, useId, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { composerToken, deleteTemplate, filterTemplates, insertSuggestion, readFiles, readStt, readTemplates,
  saveStt, saveTemplate, type SttConfig, type Template, type Token } from '../composerApi';
import { t, withScope } from '../i18n';
import type { AgentTarget } from '../types';
import { Modal, Notice } from '../ui';

type Props = {
  input: RefObject<HTMLTextAreaElement>; target: AgentTarget; workspace: string; local: boolean;
  draft: string; caret: number; choose(text: string): void; close(): void;
};

export default function ComposerSuggest(props: Props) {
  const token = composerToken(props.draft, props.caret);
  if (!token) return null;
  const key = token.type === '@' ? JSON.stringify([props.workspace, token.query]) : '/';
  return <Choices key={key} {...props} token={token}/>;
}

type Choice = { label: string; value: string };

function Choices({ input, target, workspace, draft, token, choose, close, local }: Props & { token: Token }) {
  const [templates, setTemplates] = useState<Template[]>();
  const [files, setFiles] = useState<{ files: string[]; truncated: boolean }>();
  const [editing, setEditing] = useState(false);
  const [failed, setFailed] = useState(false);
  const [index, setIndex] = useState(0);
  const selected = useRef<HTMLButtonElement>(null);
  const listId = useId();
  const slash = token.type === '/';
  const query = slash ? '' : token.query;

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const fail = () => { if (!signal.aborted) setFailed(true); };
    if (slash) readTemplates(signal).then(rows => { if (!signal.aborted) setTemplates(rows); }).catch(fail);
    const timer = !slash && workspace ? setTimeout(() => {
      readFiles(target, workspace, query, signal).then(rows => { if (!signal.aborted) setFiles(rows); }).catch(fail);
    }, 120) : undefined;
    return () => { clearTimeout(timer); controller.abort(); };
  }, [target.node, target.adapter, workspace, slash, query]);

  const rows: Choice[] = slash
    ? filterTemplates(templates ?? [], token.query).map(row => ({ label: '/' + row.trigger + ' · ' + row.label, value: row.body }))
    : (files?.files ?? []).map(value => ({ label: value, value }));
  const current = Math.min(index, rows.length - 1);
  const pick = (item: Choice) => {
    const el = input.current;
    if (!el || el.disabled || el.value !== draft || el.selectionStart !== token.end || el.selectionEnd !== token.end) return;
    const result = insertSuggestion(draft, token, item.value);
    choose(result.text);
    requestAnimationFrame(() => {
      if (el.isConnected && el.value === result.text) {
        el.focus();
        el.setSelectionRange(result.caret, result.caret);
      }
    });
  };

  useEffect(() => setIndex(0), [token.query]);
  useEffect(() => { selected.current?.scrollIntoView({ block: 'nearest' }); }, [current]);
  // Release the old key owner synchronously when a provider takes over this token.
  useLayoutEffect(() => {
    const el = input.current;
    if (!el || editing) return;
    const keydown = (e: KeyboardEvent) => {
      if (el.disabled || el.value !== draft || e.isComposing || e.keyCode === 229 || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey || e.defaultPrevented) return;
      if (e.key === 'Escape') close();
      else if (!rows.length || el.selectionStart !== token.end || el.selectionEnd !== token.end) return;
      else if (e.key === 'Enter') pick(rows[current]);
      else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        setIndex((current + (e.key === 'ArrowDown' ? 1 : -1) + rows.length) % rows.length);
      } else return;
      e.preventDefault();
      e.stopPropagation();
    };
    el.addEventListener('keydown', keydown);
    if (rows.length) {
      el.setAttribute('aria-controls', listId);
      el.setAttribute('aria-activedescendant', listId + '-' + current);
    }
    return () => {
      el.removeEventListener('keydown', keydown);
      el.removeAttribute('aria-controls');
      el.removeAttribute('aria-activedescendant');
    };
  });

  const title = slash ? t('suggestTemplates') : t('suggestFiles');
  const status = failed ? t('suggestFailed') : !slash && !workspace ? t('suggestWorkspace')
    : !(slash ? templates : files) ? t('readingData') : !rows.length ? t('suggestEmpty') : '';
  return <div class="cmd-ctx-pop" style={{ flex: '1 1 240px', minWidth: 0 }}>
    <div class="row spread">
      <strong>{title}</strong>
      {files?.truncated && <small class="muted">{t('suggestNarrow')}</small>}
      {slash && local && <button type="button" class="war-mini-btn" onClick={async () => {
        await withScope('settings', Promise.resolve());
        setEditing(true);
      }}>{t('suggestManage')}</button>}
    </div>
    {status && <small class="muted" role="status">{status}</small>}
    <div class="cmd-ctx-suggest" id={listId} role="listbox" aria-label={title}
      style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)', overflowY: 'auto', maxHeight: 'min(22vh, 168px)' }}>
      {rows.map((row, i) => <button type="button" role="option" id={listId + '-' + i} key={row.label}
        tabIndex={-1} aria-selected={current === i} ref={current === i ? selected : undefined}
        style={{ minHeight: 30, overflowWrap: 'anywhere', textAlign: 'start', justifyContent: 'start',
          background: i === current ? 'color-mix(in srgb, var(--accent) 28%, var(--card))' : undefined }}
        onMouseDown={e => e.preventDefault()} onClick={() => pick(row)}>{row.label}</button>)}
    </div>
    {local && editing && <ComposerPreferences close={close}/>}
  </div>;
}

const blank = { id: '', label: '', trigger: '', body: '' };
type EditorState = { dirty: boolean; busy: boolean };
type EditorProps = { report?: (state: EditorState) => void };

function TemplateEditor({ report }: EditorProps) {
  const [rows, setRows] = useState<Template[]>();
  const [item, setItem] = useState(blank);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const savedSnapshot = rows?.find(row => row.id === item.id) ?? blank;
  const dirty = item.trigger !== savedSnapshot.trigger || item.label !== savedSnapshot.label || item.body !== savedSnapshot.body;
  const [failed, setFailed] = useState(false);
  useLayoutEffect(() => { report?.({ dirty, busy }); }, [report, dirty, busy]);
  useEffect(() => {
    const controller = new AbortController();
    readTemplates(controller.signal).then(setRows).catch(() => setFailed(true));
    return () => controller.abort();
  }, []);
  async function edit(remove = false) {
    if (!rows || busy || (remove && !window.confirm(t('templateConfirm', { trigger: item.trigger })))) return;
    setBusy(true); setFailed(false); setMessage('');
    try {
      if (remove) {
        await deleteTemplate(item.id);
        setRows(rows.filter(row => row.id !== item.id));
        setItem(blank);
      } else {
        const saved = await saveTemplate(item);
        setRows(item.id ? rows.map(row => row.id === item.id ? saved : row) : [...rows, saved]);
        setItem(saved);
      }
      setMessage(t('composerSaved'));
    } catch { setFailed(true); }
    finally { setBusy(false); }
  }
  function update(field: 'trigger' | 'label' | 'body', value: string) {
    setMessage('');
    setFailed(false);
    setItem({ ...item, [field]: value });
  }
  const bytes = new TextEncoder().encode(item.body).length;
  const invalid = bytes > 8192 || !item.body.trim() || !item.label.trim() || !/^[a-z0-9_-]{1,32}$/.test(item.trigger)
    || rows?.some(row => row.id !== item.id && row.trigger === item.trigger) || !item.id && rows?.length === 50;
  return <fieldset class="stack" disabled={busy || !rows}>
    <legend>{t('templateTitle')}</legend>
    <select aria-label={t('templateTitle')} value={item.id} onChange={e => {
      if (dirty && !window.confirm(t('templateDiscard'))) {
        e.currentTarget.value = item.id;
        return;
      }
      setItem(rows?.find(row => row.id === e.currentTarget.value) ?? blank); setMessage(''); setFailed(false);
    }}>
      <option value="">{t('templateNew')}</option>
      {rows?.map(row => <option key={row.id} value={row.id}>/{row.trigger} · {row.label}</option>)}
    </select>
    <label class="field">{t('templateTrigger')}<input value={item.trigger} maxLength={32}
      onInput={e => update('trigger', e.currentTarget.value)}/></label>
    <label class="field">{t('templateLabel')}<input value={item.label} maxLength={128}
      onInput={e => update('label', e.currentTarget.value)}/></label>
    <label class="field">{t('templateBody', { bytes })}<textarea value={item.body} rows={5} aria-invalid={bytes > 8192}
      onInput={e => update('body', e.currentTarget.value)}/></label>
    <div class="row wrap">
      <button type="button" class="primary" disabled={invalid} title={busy || !rows ? t('cmdBusy') : invalid ? t('cmdTemplateInvalid') : undefined}
        onClick={() => edit()}>{t('composerSave')}</button>
      {item.id && <button type="button" title={busy ? t('cmdBusy') : undefined} onClick={() => edit(true)}>{t('remove')}</button>}
    </div>
    {failed && <Notice error>{t('composerSaveFailed')}</Notice>}
    <small role="status">{dirty ? t('templateUnsaved') : message}</small>
  </fieldset>;
}

function SpeechEditor({ report }: EditorProps) {
  const [config, setConfig] = useState<SttConfig>();
  const [saved, setSaved] = useState<SttConfig>();
  const [key, setKey] = useState<string | null>('');
  const [status, setStatus] = useState<'idle' | 'busy' | 'saved' | 'failed'>('idle');
  const busy = status === 'busy';
  const dirty = key !== '' || config?.enabled !== saved?.enabled || config?.base_url !== saved?.base_url
    || config?.model !== saved?.model || config?.allow_loopback !== saved?.allow_loopback;
  useLayoutEffect(() => { report?.({ dirty, busy }); }, [report, dirty, busy]);
  function load(next: SttConfig) {
    setSaved(next);
    setConfig(next);
    setKey('');
  }
  useEffect(() => {
    const controller = new AbortController();
    readStt(controller.signal).then(load).catch(() => setStatus('failed'));
    return () => controller.abort();
  }, []);
  if (!config) return status === 'failed' ? <Notice error>{t('composerSaveFailed')}</Notice> : null;
  return <fieldset class="stack" disabled={busy}>
    <legend>{t('sttTitle')}</legend>
    <p class="muted">{t('sttHint')}</p>
    <label class="row"><input type="checkbox" checked={config.enabled}
      onChange={e => setConfig({ ...config, enabled: e.currentTarget.checked })}/>{t('enabled')}</label>
    <label class="field">{t('sttUrl')}<input type="url" value={config.base_url} placeholder="https://example.com/v1"
      onInput={e => setConfig({ ...config, base_url: e.currentTarget.value })}/></label>
    <label class="field">{t('model')}<input value={config.model}
      onInput={e => setConfig({ ...config, model: e.currentTarget.value })}/></label>
    <label class="field">{t('sttKey')}<input type="password" autoComplete="new-password" value={key ?? ''} disabled={key === null}
      onInput={e => setKey(e.currentTarget.value)}/></label>
    {config.has_api_key && <>
      <small class="muted">{t('sttKeep')}</small>
      <label class="row"><input type="checkbox" checked={key === null}
        onChange={e => setKey(e.currentTarget.checked ? null : '')}/>{t('sttClear')}</label>
    </>}
    <label class="row"><input type="checkbox" checked={config.allow_loopback}
      onChange={e => setConfig({ ...config, allow_loopback: e.currentTarget.checked })}/>{t('sttLoopback')}</label>
    <button class="primary" type="button" title={busy ? t('cmdBusy') : undefined} onClick={async () => {
      setStatus('busy');
      try {
        load(await saveStt(config, key));
        setStatus('saved');
      } catch { setStatus('failed'); }
    }}>{t('composerSave')}</button>
    {status === 'failed' && <Notice error>{t('composerSaveFailed')}</Notice>}
    {status === 'saved' && !dirty && <small role="status">{t('composerSaved')}</small>}
  </fieldset>;
}

export function ComposerPreferences({ close }: { close?: () => void }) {
  const [templates, setTemplates] = useState<EditorState>({ dirty: false, busy: false });
  const [speech, setSpeech] = useState<EditorState>({ dirty: false, busy: false });
  const editors = <div class="stack">
    <TemplateEditor report={close && setTemplates}/>
    <SpeechEditor report={close && setSpeech}/>
  </div>;
  return close ? <Modal title={t('composerSettings')} busy={templates.busy || speech.busy}
    dirty={templates.dirty || speech.dirty} close={close}>{editors}</Modal> : editors;
}
