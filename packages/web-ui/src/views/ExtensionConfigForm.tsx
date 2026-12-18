import { useEffect, useRef, useState } from 'preact/hooks';
import { extErrorText, readExtensionConfig, saveExtensionConfig } from '../extensionsApi';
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
  onSaved: () => void;
}

function optionValue(opt: ExtensionConfigOption): string {
  return typeof opt === 'string' ? opt : opt.value;
}

function optionLabel(opt: ExtensionConfigOption): string {
  return typeof opt === 'string' ? opt : opt.label;
}

function isValidHttpUrl(raw: string): boolean {
  if (/[\s\\\x00-\x1f\x7f]/.test(raw)) return false;
  try {
    const parsed = new URL(raw);
    return (
      (parsed.protocol === 'http:' || parsed.protocol === 'https:') &&
      Boolean(parsed.hostname) &&
      parsed.username === '' &&
      parsed.password === '' &&
      parsed.port !== '0'
    );
  } catch {
    return false;
  }
}

function initialFormState(schema: readonly ExtensionConfigField[], rawValues: Record<string, unknown>) {
  const values: Record<string, string | boolean> = {};
  const secretConfigured: Record<string, boolean> = {};
  const hadInitial: Record<string, boolean> = {};
  for (const field of schema) {
    const has = Object.prototype.hasOwnProperty.call(rawValues, field.key);
    const val = has ? rawValues[field.key] : field.default;
    if (field.type === 'secret') {
      values[field.key] = '';
      secretConfigured[field.key] = Boolean(
        has && val && typeof val === 'object' && (val as { configured?: unknown }).configured === true,
      );
      continue;
    }
    hadInitial[field.key] = has;
    if (field.type === 'boolean') {
      values[field.key] = val === true;
    } else if (field.type === 'number') {
      values[field.key] = typeof val === 'number' && Number.isFinite(val) ? String(val) : '';
    } else {
      values[field.key] = typeof val === 'string' ? val : '';
    }
  }
  return { values, secretConfigured, hadInitial };
}

export function buildConfigPayload(
  schema: readonly ExtensionConfigField[],
  values: Readonly<Record<string, string | boolean>>,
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
      payload[key] = values[key] === true;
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
      } else if (!isValidHttpUrl(trimmed)) {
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
  const [values, setValues] = useState<Record<string, string | boolean>>(() =>
    initialFormState(ext.config_schema ?? [], {}).values,
  );
  const [secretConfigured, setSecretConfigured] = useState<Record<string, boolean>>({});
  const [secretClear, setSecretClear] = useState<Record<string, boolean>>({});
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
    const { payload, errors } = buildConfigPayload(schema, values, secretConfigured, secretClear);
    setFieldErrors(errors);
    if (Object.keys(errors).length > 0) return;
    const startEpoch = epoch;
    const abort = new AbortController();
    saveAbortRef.current?.abort();
    saveAbortRef.current = abort;
    setSaving(true);
    setSaveError('');
    try {
      await saveExtensionConfig(ext.id, payload, abort.signal);
      const state = getState();
      if (abort.signal.aborted || !mountedRef.current || state.epoch !== startEpoch ||
        state.demo || state.mesh?.local_setup !== true) return;
      onSaved();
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
          return <div class="field" key={field.key}>
            <label class="row toggle-label">
              <input type="checkbox" checked={values[field.key] === true} disabled={saving}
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
          const placeholder = clearing ? t('extCfgWillClear') : configured ? t('extCfgConfigured') : '';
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
