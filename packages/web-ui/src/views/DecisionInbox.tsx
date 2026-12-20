import { useEffect, useRef, useState } from 'preact/hooks';
import { ApiError, apiFetch, errorText, post, segment } from '../api';
import { t, type Key } from '../i18n';
import { Modal, Notice } from '../ui';
import './decisionInbox.css';

interface AnswerField {
  isSecret?: boolean;
  secret?: boolean;
  type?: string;
}

function answerType(field: AnswerField) {
  return field.isSecret || field.secret || field.type === 'password' ? 'password' : 'text';
}

export interface DecisionQuestionOption extends AnswerField {
  id: string;
  question?: string;
  header?: string;
  isOther?: boolean;
  options?: { label: string; description?: string }[];
}

export interface DecisionChoiceOption {
  optionId: string;
  name?: string;
  kind?: string;
}

export interface DecisionItem extends AnswerField {
  id: string;
  source: 'adapter' | 'mcp' | 'room';
  kind: 'approval' | 'question';
  node_id: string;
  adapter_id: string;
  thread_id: string;
  epoch: number;
  request_id: string;
  title: string;
  summary: string;
  options_json: string;
  options?: unknown[];
  risk_level: string;
  filtered: boolean;
  status: string;
  reason: string;
  created_at: number;
  settled_at: number | string;
}

export interface InboxResponse {
  items: DecisionItem[];
  pending_count: number;
}

export interface ResolveDecisionResponse {
  ok: boolean;
  id?: string;
  status: string;
  already_settled?: boolean;
  reason_forwarded?: boolean;
  error?: string;
}

export type DecisionAction = 'accept' | 'decline' | 'cancel' | 'answer';

const SOURCE_KEYS: Record<DecisionItem['source'], Key> = {
  adapter: 'inboxSourceAdapter',
  mcp: 'inboxSourceMcp',
  room: 'inboxSourceRoom',
};

const RISK_KEYS: Record<string, Key> = {
  low: 'inboxRiskLow',
  normal: 'inboxRiskNormal',
  medium: 'inboxRiskMedium',
  high: 'inboxRiskHigh',
  critical: 'inboxRiskCritical',
};

export function riskBadgeClass(risk: string): string {
  if (risk === 'high' || risk === 'critical') return 'badge danger';
  if (risk === 'medium') return 'badge warning';
  return 'badge';
}

export function questionPrompts(item: DecisionItem): DecisionQuestionOption[] {
  const list = Array.isArray(item.options) ? item.options : [];
  return list.filter((entry): entry is DecisionQuestionOption =>
    Boolean(entry && typeof entry === 'object' && typeof (entry as DecisionQuestionOption).id === 'string' &&
      (entry as DecisionQuestionOption).id));
}

export function safeChoiceOptions(item: DecisionItem): DecisionChoiceOption[] {
  const list = Array.isArray(item.options) ? item.options : [];
  const ids = new Set<string>();
  const choices: DecisionChoiceOption[] = [];
  for (const entry of list) {
    if (!entry || typeof entry !== 'object') continue;
    const option = entry as DecisionChoiceOption;
    if (typeof option.optionId !== 'string' || !option.optionId.trim()) continue;
    if (ids.has(option.optionId)) return []; // An ambiguous ID must never grant permission.
    ids.add(option.optionId);
    if (option.kind != null && (typeof option.kind !== 'string'
      || ['allow_always', 'allow_forever', 'always'].includes(option.kind.trim().toLowerCase()))) continue;
    choices.push(option);
  }
  return choices;
}

function questionOptions(q: DecisionQuestionOption) {
  return !q.isOther && answerType(q) !== 'password' && Array.isArray(q.options)
    ? q.options.filter(option => typeof option?.label === 'string' && option.label.trim()) : [];
}

const emptyAnswers: Record<string, string> = Object.create(null);

function answerFor(answers: Record<string, string>, id: string) {
  const value = Object.hasOwn(answers, id) ? answers[id] : undefined;
  return typeof value === 'string' ? value : '';
}

export function buildAnswerPayload(
  item: DecisionItem,
  freeText: string,
  answersById: Record<string, string>,
): string | Record<string, { answers: string[] }> | undefined {
  const questions = questionPrompts(item);
  if (questions.length > 0) {
    const entries: [string, { answers: string[] }][] = [];
    for (const question of questions) {
      const { id } = question;
      const raw = answerFor(answersById, id);
      const options = questionOptions(question);
      const value = options.length ? options.find(option => option.label === raw)?.label : raw.trim();
      if (!value) return undefined;
      entries.push([id, { answers: [value] }]);
    }
    return Object.fromEntries(entries);
  }
  const trimmed = freeText.trim();
  return trimmed ? trimmed : undefined;
}

export function DecisionItemCard({
  item, busy, reason, freeAnswer, answersById, note, canCancel = item.source !== 'mcp', choice = '', onChoice,
  onReason, onFreeAnswer, onQuestionAnswer, onSubmit,
}: {
  item: DecisionItem;
  busy: boolean;
  reason: string;
  freeAnswer: string;
  answersById: Record<string, string>;
  note?: string;
  canCancel?: boolean;
  choice?: string;
  onChoice?: (value: string) => void;
  onReason: (value: string) => void;
  onFreeAnswer: (value: string) => void;
  onQuestionAnswer: (id: string, value: string) => void;
  onSubmit: (decision: DecisionAction, explicitAnswer?: string | Record<string, unknown>) => void;
}) {
  const filtered = Boolean(item.filtered);
  const questions = item.kind === 'question' ? questionPrompts(item) : [];
  const choices = item.kind === 'approval' && !filtered ? safeChoiceOptions(item) : [];
  const answerPayload = item.kind === 'question' && !filtered
    ? buildAnswerPayload(item, freeAnswer, answersById)
    : undefined;
  const riskKey = RISK_KEYS[item.risk_level] ?? 'inboxRiskNormal';
  const selected = choices.find(option => option.optionId === choice);
  const danger = filtered || item.risk_level === 'high' || item.risk_level === 'critical';
  const busyHint = busy ? t('readingData') : undefined;
  const blocked = filtered ? t('inboxFilteredWarning') : busyHint;

  return <article class={filtered ? 'inbox-card inbox-card-filtered stack' : 'inbox-card stack'}
    style={danger ? { background: 'color-mix(in srgb, var(--danger, #dc2626) 12%, var(--card))' } : undefined}>
    <div class="row wrap">
      <span class="badge">{t(SOURCE_KEYS[item.source] ?? 'inboxSourceAdapter')}</span>
      <span class="badge">{t(item.kind === 'question' ? 'inboxKindQuestion' : 'inboxKindApproval')}</span>
      <span class={riskBadgeClass(item.risk_level)}>{t(riskKey)}</span>
      {filtered && <span class="badge danger">{t('inboxFiltered')}</span>}
    </div>
    <strong>{item.title || 'N/A'}</strong>
    <span class="inbox-meta">{item.node_id} · {item.adapter_id}</span>
    <p class="inbox-summary">{item.summary || 'N/A'}</p>
    {filtered && <Notice error>{t('inboxFilteredWarning')}</Notice>}
    <div class="stack inbox-inputs">
      {item.kind === 'question' && !filtered && (questions.length > 0 ? questions.map(q => {
        const options = questionOptions(q);
        const value = answerFor(answersById, q.id);
        return <label class="field" key={q.id}>
          <span>{q.question || q.header || q.id}</span>
          {options.length ? <select disabled={busy} value={value} onChange={e => onQuestionAnswer(q.id, e.currentTarget.value)}>
            <option value="" disabled>{t('select')}</option>
            {options.map(o => <option key={o.label} value={o.label}>{o.label}{typeof o.description === 'string' && o.description ? ' — ' + o.description : ''}</option>)}
          </select> : <input type={answerType(q)} autoComplete="off" disabled={busy} value={value}
            placeholder={t('inboxAnswerPlaceholder')}
            onInput={event => onQuestionAnswer(q.id, event.currentTarget.value)}/>}
        </label>;
      }) : <input type={answerType(item)} autoComplete="off" disabled={busy}
        value={freeAnswer}
        placeholder={t('inboxAnswerPlaceholder')}
        onInput={event => onFreeAnswer(event.currentTarget.value)}/>)}
      <input type="text" autoComplete="off" maxLength={1000} disabled={busy}
        value={reason}
        placeholder={t('inboxReasonPlaceholder')}
        onInput={event => onReason(event.currentTarget.value)}/>
    </div>
    {note && <Notice>{note}</Notice>}
    <div class="row wrap inbox-actions">
      {item.kind === 'question' ?
        <button type="button" class="primary" disabled={busy || filtered || !answerPayload}
          title={blocked || (!answerPayload ? t('inboxAnswerPlaceholder') : undefined)}
          onClick={() => { if (!busy && !filtered && answerPayload) onSubmit('answer', answerPayload); }}>
          {t('inboxAnswer')}
        </button>
        : !filtered && item.options?.length ? choices.length > 0 && <>
          <select aria-label={t('inboxKindApproval')} disabled={busy} value={selected?.optionId ?? ''} style={{ maxWidth: '100%' }}
            onChange={e => onChoice?.(e.currentTarget.value)}>
            <option disabled value="">{t('select')}</option>
            {choices.map(opt => <option key={opt.optionId} value={opt.optionId}>
              {typeof opt.name === 'string' && opt.name.trim() ? opt.name : opt.optionId}
            </option>)}
          </select>
          <button type="button" class="primary" disabled={busy || !selected} title={busyHint || (!selected ? t('select') : undefined)}
            onClick={() => { if (!busy && selected) onSubmit('answer', { optionId: selected.optionId }); }}>{t('inboxAnswer')}</button>
        </> : <button type="button" class="primary" disabled={busy || filtered} title={blocked}
          onClick={() => { if (!busy && !filtered) onSubmit('accept'); }}>
          {t('inboxAccept')}
        </button>}
      <button type="button" disabled={busy} title={busyHint} onClick={() => !busy && onSubmit('decline')}>{t('inboxDecline')}</button>
      {canCancel && <button type="button" disabled={busy} title={busyHint} onClick={() => !busy && onSubmit('cancel')}>{t('inboxCancel')}</button>}
    </div>
  </article>;
}

// Both launchers share the Hub snapshot and write lock, never their answer drafts.
type Snapshot = { items: DecisionItem[]; count?: number; loading: boolean; stale: boolean; error: string; busyId: string | null };
const emptyInbox: Snapshot = { items: [], loading: true, stale: true, error: '', busyId: null };
const subscribers = new Map<(value: Snapshot) => void, number>();
let inbox = emptyInbox;
let readSeq = 0;
let sessionAbort: AbortController | undefined;
let resolving: DecisionItem | undefined;

function publish(patch: Partial<Snapshot>) {
  inbox = { ...inbox, ...patch };
  for (const notify of subscribers.keys()) notify(inbox);
}

function validCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}

function inboxUpdated(event: Event) {
  const count = (event as CustomEvent<{ pending_count?: unknown }>).detail?.pending_count;
  if (validCount(count) && count !== inbox.count) publish({ count });
  // A replacement decision can leave the count unchanged.
  reloadInbox();
}

function reloadInbox() {
  if (!subscribers.size) return;
  const seq = ++readSeq;
  publish({ loading: true, stale: true, error: '' });
  // Coalesce this turn's invalidations. Supersede earlier reads without aborting the session.
  queueMicrotask(async () => {
    if (seq !== readSeq || !sessionAbort || sessionAbort.signal.aborted) return;
    const isCurrent = () => seq === readSeq && subscribers.size > 0 && !sessionAbort?.signal.aborted;
    try {
      const limit = Math.max(...subscribers.values());
      const res = await apiFetch<InboxResponse>(`/api/inbox?status=pending&limit=${limit}`, { signal: sessionAbort.signal });
      if (!isCurrent()) return;
      const items = new Map<string, DecisionItem>();
      if (Array.isArray(res.items)) for (const row of res.items) {
        if (row?.id && (!row.status || row.status === 'pending')) items.set(row.id, row);
      }
      const count = validCount(res.pending_count) ? res.pending_count : items.size;
      publish({ items: [...items.values()], count, loading: false, stale: false });
    } catch (err) {
      if (isCurrent()) publish({ error: errorText(err), loading: false });
    }
  });
}

function subscribeInbox(notify: (value: Snapshot) => void, limit: number) {
  const previous = Math.max(0, ...subscribers.values());
  subscribers.set(notify, limit);
  if (subscribers.size === 1) {
    sessionAbort = new AbortController();
    window.addEventListener('inbox.updated', inboxUpdated);
    reloadInbox();
  } else if (limit > previous && (inbox.loading || inbox.items.length === previous)) reloadInbox();
  else notify(inbox);
  return () => {
    subscribers.delete(notify);
    if (subscribers.size) return;
    window.removeEventListener('inbox.updated', inboxUpdated);
    sessionAbort?.abort();
    sessionAbort = undefined;
    readSeq++;
    resolving = undefined;
    inbox = emptyInbox;
  };
}

type InboxProps = {
  revision?: number;
  localSetup?: boolean;
  onCount: (count: number) => void;
};

export function useDecisionInbox({ revision, onCount, localSetup = false, triage = false }: InboxProps & { triage?: boolean }) {
  const localSetupRef = useRef(localSetup);
  localSetupRef.current = localSetup;
  const [{ items, count, loading, stale, error, busyId }, setInbox] = useState(emptyInbox);
  const [choices, setChoices] = useState(() => new Map<string, string>());
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const [freeAnswers, setFreeAnswers] = useState<Record<string, string>>({});
  const [questionAnswers, setQuestionAnswers] = useState(() => new Map<string, Record<string, string>>());
  const [notes, setNotes] = useState<Record<string, string>>({});
  const lastRevision = useRef(revision);
  const lastCount = useRef<number>();
  useEffect(() => subscribeInbox(setInbox, triage ? 20 : 50), [triage]);
  useEffect(() => {
    if (lastRevision.current !== revision && !inbox.loading) reloadInbox();
    lastRevision.current = revision;
  }, [revision]);
  useEffect(() => {
    if (count == null || count !== inbox.count || lastCount.current === count) return;
    lastCount.current = count;
    onCount(count);
  }, [count, onCount]);

  async function submit(item: DecisionItem, decision: DecisionAction, explicitAnswer?: string | Record<string, unknown>) {
    if (resolving || inbox.loading || inbox.stale || !subscribers.has(setInbox) || !inbox.items.includes(item)) return;
    if (decision === 'cancel' && (triage || (item.source === 'mcp' && !localSetupRef.current))) return;
    if (item.filtered && (decision === 'accept' || decision === 'answer')) return;
    if (item.kind === 'approval' && item.options?.length) {
      if (decision === 'accept') return;
      if (decision === 'answer' && (!explicitAnswer || typeof explicitAnswer !== 'object'
          || !safeChoiceOptions(item).some(option => option.optionId === explicitAnswer.optionId))) return;
    }
    const trimmedReason = answerFor(reasons, item.id).trim();
    const payload: Record<string, unknown> = { decision };
    if (trimmedReason) payload.reason = trimmedReason;
    if (explicitAnswer !== undefined) payload.answer = explicitAnswer;
    resolving = item;
    publish({ busyId: item.id, error: '' });
    try {
      const res = await post<ResolveDecisionResponse>(`/api/inbox/${segment(item.id)}/resolve`, payload);
      if (resolving !== item) return;
      if (res.ok === false && !res.already_settled) throw new Error(res.error || t('inboxNeedsReconcile'));
      if (res.already_settled) {
        setNotes(prev => ({ ...prev, [item.id]: t('inboxAlreadySettled', { status: res.status }) }));
      } else if (trimmedReason && res.reason_forwarded === false) {
        setNotes(prev => ({ ...prev, [item.id]: t('inboxReasonSavedLocally') }));
      }
      window.dispatchEvent(new Event('inbox.updated'));
    } catch (err) {
      if (resolving !== item) return;
      if (err instanceof ApiError && err.code === 'needs_reconcile') {
        setNotes(prev => ({ ...prev, [item.id]: t('inboxNeedsReconcile') }));
        reloadInbox();
      } else {
        publish({ error: errorText(err) });
      }
    } finally {
      if (resolving === item) {
        resolving = undefined;
        publish({ busyId: null });
      }
    }
  }

  const card = (item: DecisionItem) => <DecisionItemCard key={item.id} item={item} busy={loading || stale || busyId !== null}
    canCancel={!triage && (item.source !== 'mcp' || localSetup)}
    choice={choices.get(item.id)} onChoice={value => setChoices(prev => new Map(prev).set(item.id, value))}
    reason={answerFor(reasons, item.id)}
    freeAnswer={answerFor(freeAnswers, item.id)}
    answersById={questionAnswers.get(item.id) ?? emptyAnswers}
    note={answerFor(notes, item.id)}
    onReason={value => setReasons(prev => ({ ...prev, [item.id]: value }))}
    onFreeAnswer={value => setFreeAnswers(prev => ({ ...prev, [item.id]: value }))}
    onQuestionAnswer={(qid, value) => setQuestionAnswers(prev => {
      const answers: Record<string, string> = Object.assign(Object.create(null), prev.get(item.id));
      answers[qid] = value;
      return new Map(prev).set(item.id, answers);
    })}
    onSubmit={(decision, answer) => void submit(item, decision, answer)}/>;
  const refreshing = loading || busyId !== null;
  const refresh = <button type="button" class="btn" disabled={refreshing}
    title={refreshing ? t('readingData') : undefined} onClick={reloadInbox}>{t('refresh')}</button>;
  return { items, count, loading, error, busyId, card, refresh };
}

export default function DecisionInbox({ close, ...props }: InboxProps & { close: () => void }) {
  const { items, count, loading, error, busyId, card, refresh } = useDecisionInbox(props);
  return <Modal title={t('inboxTitle')} close={close} busy={busyId !== null}>
    <div class="stack">
      <div class="row spread wrap">
        <span class="muted">{count ? t('inboxPending', { count }) : ''}</span>
        {refresh}
      </div>
      {error && <Notice error>{error}</Notice>}
      {loading && items.length === 0 && <Notice>{t('readingData')}</Notice>}
      {!loading && items.length === 0 && !error && <Notice>{t('inboxEmpty')}</Notice>}
      {items.length > 0 && <div class="stack inbox-list">{items.map(card)}</div>}
    </div>
  </Modal>;
}
