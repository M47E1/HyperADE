import { useEffect, useRef, useState } from 'preact/hooks';
import { extErrorText, readExtensionConfig, saveExtensionConfig, type ExtensionConfigResponse } from '../extensionsApi';
import { t } from '../i18n';
import { getState } from '../state';
import type { ExtensionConfigField, ExtensionConfigOption, ExtensionEntry } from '../types';
import { Modal, Notice } from '../ui';

export interface ConfigFormProps {
  ext: ExtensionEntry;
  epoch: number;
  localSetup: boolean;
  demo: boolean;
  close: () => void;
  onSaved: (result?: { saved: ExtensionConfigResponse; secretConfigured: Record<string, boolean>; clearedSecrets: string[] }) => void;
}

type FormValues = Record<string, string | boolean | undefined>;

function optionValue(opt: ExtensionConfigOption): string {
  return typeof opt === 'string' ? opt : opt.value;
}

function optionLabel(opt: ExtensionConfigOption): string {
  return typeof opt === 'string' ? opt : opt.label;
}

const addressKeys = new Set(['url', 'uri', 'endpoint', 'host', 'origin', 'server', 'address', 'backend']);

function serviceUrl(value: unknown) {
  if (typeof value !== 'string' || /[\s\\\x00-\x1f\x7f\x85]/.test(value)) return;
  const address = /^(?:(https?):)?\/\/([^/?#]+)/i.exec(value);
  if (!address || address[2].includes('@')) return;
  const authority = /^(\[[^\[\]]+\]|[^\[\]:]+)(?::(\d*))?$/.exec(address[2]);
  if (!authority) return;
  const [, host, rawPort] = authority;
  const port = rawPort ? Number(rawPort) : null;
  if (port !== null && (port === 0 || port > 65535)) return;
  const bracketed = host.startsWith('[');
  const name = bracketed ? host.slice(1, -1) : host;
  if (/[/?#@:]/.test(name.replaceAll(':', '').normalize('NFKC'))) return;
  let hostname: string;
  // Check IPvFuture's lowercase 'v' before case folding. Only IPv6 goes through WHATWG URL.
  if (bracketed && !/^v[0-9a-fA-F]+\..+$/.test(name)) {
    const ipv6 = /^([0-9a-fA-F:.]+)(%[^%]+)?$/.exec(name);
    if (!ipv6 || !ipv6[1].includes(':')) return;
    try {
      hostname = new URL('http://[' + ipv6[1] + ']').hostname.slice(1, -1) + (ipv6[2] ?? '');
    } catch { return; }
  } else {
    // urlsplit preserves everything from the first '%' onward, even outside IPv6 zone IDs.
    hostname = name.replace(/^[^%]+/, prefix => prefix.toLowerCase());
  }
  const scheme = address[1]?.toLowerCase();
  return scheme ? [scheme, hostname, port ?? (scheme === 'https' ? 443 : 80)] : ['//', hostname, port];
}

// save_config overlays submitted non-secret keys; omitted optional fields retain their saved values.
function normalValues(
  schema: readonly ExtensionConfigField[], values: Record<string, unknown>, base: Record<string, unknown> = {},
) {
  const normal = { ...base };
  for (const { key, type } of schema) {
    if (type !== 'secret' && Object.hasOwn(values, key)) normal[key] = values[key];
  }
  return normal;
}

// Compare the same per-field bindings as the hub, including added/removed services and mixed selectors.
function serviceOrigins(schema: readonly ExtensionConfigField[], values: Record<string, unknown>) {
  const origins: Record<string, unknown> = {};
  for (const field of schema) {
    const { key, type } = field;
    const addressString = type === 'string' && addressKeys.has(key.slice(key.lastIndexOf('_') + 1));
    if (type !== 'url' && type !== 'select' && !addressString) continue;
    const value = values[key] ?? field.default;
    const origin = serviceUrl(value);
    if (type === 'url' || origin || serviceUrl(field.default) || field.options?.some(opt => serviceUrl(optionValue(opt)))) {
      origins[key] = origin ?? ['opaque', value ?? null];
    }
  }
  return JSON.stringify(origins);
}

function configuredFlag(value: unknown) {
  if (value && typeof value === 'object' && 'configured' in value && typeof value.configured === 'boolean') {
    return value.configured;
  }
}

function fieldValue(field: ExtensionConfigField, value: unknown) {
  if (field.type === 'boolean') {
    return typeof value === 'boolean' ? value : typeof field.default === 'boolean' ? field.default : undefined;
  }
  if (field.type === 'number') return typeof value === 'number' && Number.isFinite(value) ? String(value) : '';
  return typeof value === 'string' ? value : '';
}

function initialFormState(schema: readonly ExtensionConfigField[], rawValues: Record<string, unknown>) {
  const values: FormValues = {};
  const secretConfigured: Record<string, boolean> = {};
  for (const field of schema) {
    const { key } = field;
    if (field.type === 'secret') {
      values[key] = '';
      secretConfigured[key] = configuredFlag(rawValues[key]) === true;
    } else {
      values[key] = fieldValue(field, Object.hasOwn(rawValues, key) ? rawValues[key] : field.default);
    }
  }
  return { values, secretConfigured };
}

export function buildConfigPayload(
  schema: readonly ExtensionConfigField[],
  values: Readonly<FormValues>,
  secretConfigured: Readonly<Record<string, boolean>>,
  secretClear: Readonly<Record<string, boolean>>,
): { payload: Record<string, unknown>; errors: Record<string, string> } {
  const payload: Record<string, unknown> = {};
  const errors: Record<string, string> = {};
  for (const field of schema) {
    const { key, type, required } = field;
    if (type === 'secret') {
      const raw = typeof values[key] === 'string' ? values[key] : '';
      const clearing = secretClear[key] === true;
      const configured = secretConfigured[key] === true;
      if (clearing) {
        if (required) errors[key] = t('extCfgRequired');
        else payload[key] = null;
      } else if (raw !== '') {
        payload[key] = raw;
      } else if (required && !configured) {
        errors[key] = t('extCfgRequired');
      }
      continue;
    }
    if (type === 'boolean') {
      if (typeof values[key] === 'boolean') payload[key] = values[key];
      else if (required) errors[key] = t('extCfgRequired');
      continue;
    }
    const raw = typeof values[key] === 'string' ? values[key] : '';
    if (type === 'number') {
      const trimmed = raw.trim();
      if (trimmed === '') {
        if (required) errors[key] = t('extCfgRequired');
      } else {
        const num = Number(trimmed);
        if (!Number.isFinite(num)) errors[key] = t('extCfgNumberInvalid');
        else payload[key] = num;
      }
    } else if (type === 'url') {
      const trimmed = raw.trim();
      if (trimmed === '') {
        if (required) errors[key] = t('extCfgRequired');
      } else if (trimmed.startsWith('//') || !serviceUrl(trimmed)) {
        errors[key] = t('extCfgUrlInvalid');
      } else {
        payload[key] = trimmed;
      }
    } else if (type === 'select') {
      if (raw === '') {
        if (required) errors[key] = t('extCfgRequired');
      } else if (!(field.options ?? []).some(opt => optionValue(opt) === raw)) {
        errors[key] = t('extCfgSelectInvalid');
      } else {
        payload[key] = raw;
      }
    } else {
      if (required && !raw.trim()) errors[key] = t('extCfgRequired');
      else payload[key] = raw;
    }
  }
  return { payload, errors };
}

export function ExtensionConfigForm({ ext, epoch, localSetup, demo, close, onSaved }: ConfigFormProps) {
  const [schema, setSchema] = useState<ExtensionConfigField[]>(() => ext.config_schema ?? []);
  const [values, setValues] = useState<FormValues>(() =>
    initialFormState(ext.config_schema ?? [], {}).values,
  );
  const [secretConfigured, setSecretConfigured] = useState<Record<string, boolean>>({});
  const [secretClear, setSecretClear] = useState<Record<string, boolean>>({});
  const savedNormal = useRef<Record<string, unknown>>({});
  const { payload, errors } = buildConfigPayload(schema, values, secretConfigured, secretClear);
  const effective = normalValues(schema, payload, savedNormal.current);
  const originChanged = serviceOrigins(schema, savedNormal.current) !== serviceOrigins(schema, effective);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [loadError, setLoadError] = useState('');
  const [saveError, setSaveError] = useState('');
  const [reloadTick, setReloadTick] = useState(0);
  const mountedRef = useRef(true);
  const initialEpochRef = useRef(epoch);
  const saveAbortRef = useRef<AbortController>();
  const readSeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      saveAbortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    if (epoch !== initialEpochRef.current || demo || !localSetup) {
      saveAbortRef.current?.abort();
      close();
    }
  }, [epoch, demo, localSetup, close]);

  useEffect(() => {
    if (demo || !localSetup) return;
    const abort = new AbortController();
    const seq = ++readSeqRef.current;
    const startEpoch = epoch;
    setLoading(true);
    setLoadError('');
    setSaveError('');
    setFieldErrors({});
    void readExtensionConfig(ext.id, abort.signal)
      .then(res => {
        const state = getState();
        if (abort.signal.aborted || !mountedRef.current || readSeqRef.current !== seq ||
          state.epoch !== startEpoch || state.demo || state.mesh?.local_setup !== true) return;
        const nextSchema = Array.isArray(res?.schema) ? res.schema : (ext.config_schema ?? []);
        const raw = res?.values && typeof res.values === 'object' ? res.values : {};
        const init = initialFormState(nextSchema, raw);
        savedNormal.current = normalValues(nextSchema, raw);
        setSchema(nextSchema);
        setValues(init.values);
        setSecretConfigured(init.secretConfigured);
        setSecretClear({});
      })
      .catch(err => {
        const state = getState();
        if (abort.signal.aborted || !mountedRef.current || readSeqRef.current !== seq ||
          state.epoch !== startEpoch || state.demo) return;
        setLoadError(extErrorText(err));
      })
      .finally(() => {
        if (mountedRef.current && readSeqRef.current === seq) setLoading(false);
      });
    return () => {
      abort.abort();
      readSeqRef.current++;
    };
  }, [ext.id, epoch, demo, localSetup, reloadTick]);

  function setValue(key: string, next: string | boolean) {
    setValues(prev => ({ ...prev, [key]: next }));
    setFieldErrors(prev => {
      if (!prev[key]) return prev;
      const copy = { ...prev };
      delete copy[key];
      return copy;
    });
  }

  async function submit() {
    if (saving || loading || demo || !localSetup) return;
    setFieldErrors(errors);
    if (Object.keys(errors).length > 0) return;
    const startEpoch = epoch;
    const abort = new AbortController();
    saveAbortRef.current?.abort();
    saveAbortRef.current = abort;
    setSaving(true);
    setSaveError('');
    try {
      const saved = await saveExtensionConfig(ext.id, payload, abort.signal);
      const state = getState();
      if (abort.signal.aborted || !mountedRef.current || state.epoch !== startEpoch ||
        state.demo || state.mesh?.local_setup !== true) return;
      const returned = saved?.values ?? {};
      const nextValues = { ...values };
      const nextSecretConfigured = { ...secretConfigured };
      const nextClear = { ...secretClear };
      const clearedSecrets: string[] = [];
      for (const field of schema) {
        const { key } = field;
        if (!Object.hasOwn(returned, key)) continue;
        if (field.type !== 'secret') {
          nextValues[key] = fieldValue(field, returned[key]);
          continue;
        }
        const configured = configuredFlag(returned[key]);
        if (configured === undefined) continue;
        if (secretConfigured[key] && !secretClear[key] && !configured) clearedSecrets.push(key);
        nextSecretConfigured[key] = configured;
        nextClear[key] = false;
        nextValues[key] = '';
      }
      savedNormal.current = normalValues(schema, returned, effective);
      setValues(nextValues);
      setSecretConfigured(nextSecretConfigured);
      setSecretClear(nextClear);
      onSaved({ saved, secretConfigured: nextSecretConfigured, clearedSecrets });
    } catch (err) {
      const state = getState();
      if (!abort.signal.aborted && mountedRef.current && state.epoch === startEpoch && !state.demo) {
        setSaveError(extErrorText(err));
      }
    } finally {
      if (saveAbortRef.current === abort) saveAbortRef.current = undefined;
      if (mountedRef.current) setSaving(false);
    }
  }

  return <Modal title={t('extCfgTitle', { name: ext.name })} close={close} busy={saving}>
    {loading ? <p class="muted" role="status">{t('extCfgLoading')}</p> : loadError ? <div class="stack">
      <Notice error>{loadError}</Notice>
      <div class="row wrap">
        <button type="button" onClick={() => setReloadTick(n => n + 1)}>{t('retry')}</button>
        <button type="button" onClick={close}>{t('close')}</button>
      </div>
    </div> : <form class="ext-config-form" noValidate onSubmit={event => { event.preventDefault(); void submit(); }}>
      {saveError && <Notice error>{saveError}</Notice>}
      {schema.map(field => {
        const err = fieldErrors[field.key];
        const labelText = field.required ? `${field.label} *` : field.label;
        if (field.type === 'boolean') {
          const value = values[field.key];
          return <div class="field" key={field.key}>
            <label class="row toggle-label">
              <input type="checkbox" checked={value === true} disabled={saving}
                aria-checked={value === undefined ? 'mixed' : value === true}
                ref={el => { if (el) el.indeterminate = value === undefined; }}
                onChange={e => setValue(field.key, e.currentTarget.checked)}/>
              <span>{labelText}</span>
            </label>
            {field.description && <small class="ext-field-hint">{field.description}</small>}
            {err && <small class="ext-field-err" role="alert">{err}</small>}
          </div>;
        }
        if (field.type === 'secret') {
          const configured = secretConfigured[field.key] === true;
          const clearing = secretClear[field.key] === true;
          const warn = configured && originChanged && !clearing;
          const placeholder = clearing || warn ? t('extCfgWillClear') : configured ? t('extCfgConfigured') : '';
          return <div class="field" key={field.key}>
            <label class="field">
              <span>{labelText}</span>
              <div class="ext-secret-row">
                <input type="password" autoComplete="off" value={String(values[field.key] ?? '')}
                  placeholder={placeholder} disabled={saving}
                  onInput={e => {
                    const next = e.currentTarget.value;
                    setValue(field.key, next);
                    if (next !== '') setSecretClear(prev => ({ ...prev, [field.key]: false }));
                  }}/>
                {configured && <button type="button" disabled={saving} onClick={() => {
                  const next = !clearing;
                  setSecretClear(prev => ({ ...prev, [field.key]: next }));
                  if (next) setValue(field.key, '');
                }}>{clearing ? t('extCfgUndoClear') : t('clear')}</button>}
              </div>
            </label>
            {clearing && <small class="ext-field-hint" role="status">{t('extCfgWillClear')}</small>}
            {warn && <small class="ext-field-hint" role="status">{t('extCfgOriginChanged')}</small>}
            {field.description && <small class="ext-field-hint">{field.description}</small>}
            {err && <small class="ext-field-err" role="alert">{err}</small>}
          </div>;
        }
        if (field.type === 'select') {
          const options = field.options ?? [];
          return <div class="field" key={field.key}>
            <label class="field">
              <span>{labelText}</span>
              <select value={String(values[field.key] ?? '')} disabled={saving}
                onChange={e => setValue(field.key, e.currentTarget.value)}>
                <option value="">{t('select')}</option>
                {options.map(opt => {
                  const v = optionValue(opt);
                  return <option key={v} value={v}>{optionLabel(opt)}</option>;
                })}
              </select>
            </label>
            {field.description && <small class="ext-field-hint">{field.description}</small>}
            {err && <small class="ext-field-err" role="alert">{err}</small>}
          </div>;
        }
        const inputType = field.type === 'url' ? 'url' : field.type === 'number' ? 'number' : 'text';
        return <div class="field" key={field.key}>
          <label class="field">
            <span>{labelText}</span>
            <input type={inputType} step={field.type === 'number' ? 'any' : undefined}
              value={String(values[field.key] ?? '')} disabled={saving}
              onInput={e => setValue(field.key, e.currentTarget.value)}/>
          </label>
          {field.description && <small class="ext-field-hint">{field.description}</small>}
          {err && <small class="ext-field-err" role="alert">{err}</small>}
        </div>;
      })}
      <div class="row wrap">
        <button type="submit" class="primary" disabled={saving || !localSetup || demo}>
          {saving ? t('extCfgSaving') : t('extCfgSave')}
        </button>
        <button type="button" disabled={saving} onClick={close}>{t('cancel')}</button>
      </div>
    </form>}
  </Modal>;
}

export default ExtensionConfigForm;
