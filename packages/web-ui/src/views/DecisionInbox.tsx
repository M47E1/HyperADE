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
  return list.filter((entry): entry is DecisionChoiceOption =>
    Boolean(entry && typeof entry === 'object' && typeof (entry as DecisionChoiceOption).optionId === 'string' &&
      (entry as DecisionChoiceOption).optionId &&
      !['allow_always', 'allow_forever', 'always'].includes((entry as DecisionChoiceOption).kind ?? '')));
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
    for (const { id } of questions) {
      const value = answerFor(answersById, id).trim();
      if (!value) return undefined;
      entries.push([id, { answers: [value] }]);
    }
    return Object.fromEntries(entries);
  }
  const trimmed = freeText.trim();
  return trimmed ? trimmed : undefined;
}

export function DecisionItemCard({
  item, busy, reason, freeAnswer, answersById, note, canCancel = true,
  onReason, onFreeAnswer, onQuestionAnswer, onSubmit,
}: {
  item: DecisionItem;
  busy: boolean;
  reason: string;
  freeAnswer: string;
  answersById: Record<string, string>;
  note?: string;
  canCancel?: boolean;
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

  return <article class={filtered ? 'inbox-card inbox-card-filtered stack' : 'inbox-card stack'}>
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
      {item.kind === 'question' && !filtered && (questions.length > 0 ? questions.map(q =>
        <label class="field" key={q.id}>
          <span>{q.question || q.header || q.id}</span>
          <input type={answerType(q)} autoComplete="off" disabled={busy}
            value={answerFor(answersById, q.id)}
            placeholder={t('inboxAnswerPlaceholder')}
            onInput={event => onQuestionAnswer(q.id, event.currentTarget.value)}/>
        </label>
      ) : <input type={answerType(item)} autoComplete="off" disabled={busy}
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
          onClick={() => { if (!filtered && answerPayload) onSubmit('answer', answerPayload); }}>
          {t('inboxAnswer')}
        </button>
        : !filtered && item.options?.length ? choices.map(opt => <button type="button" key={opt.optionId}
          class={opt.kind === 'allow_once' ? 'primary' : undefined} disabled={busy}
          onClick={() => onSubmit('answer', { optionId: opt.optionId })}>
          {opt.name && opt.name.trim() ? opt.name : opt.optionId}
        </button>) : <button type="button" class="primary" disabled={busy || filtered}
          onClick={() => { if (!filtered) onSubmit('accept'); }}>
          {t('inboxAccept')}
        </button>}
      <button type="button" disabled={busy} onClick={() => onSubmit('decline')}>{t('inboxDecline')}</button>
      {canCancel && <button type="button" disabled={busy} onClick={() => onSubmit('cancel')}>{t('inboxCancel')}</button>}
    </div>
  </article>;
}

export default function DecisionInbox({ revision, onCount, close, localSetup = false }: {
  revision: number;
  localSetup?: boolean;
  onCount: (count: number) => void;
  close: () => void;
}) {
  const localSetupRef = useRef(localSetup);
  localSetupRef.current = localSetup;
  const [items, setItems] = useState<DecisionItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [busyId, setBusyId] = useState<string | null>(null);
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const [freeAnswers, setFreeAnswers] = useState<Record<string, string>>({});
  const [questionAnswers, setQuestionAnswers] = useState(() => new Map<string, Record<string, string>>());
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [localRev, setLocalRev] = useState(0);

  useEffect(() => {
    const abort = new AbortController();
    setLoading(true);
    setError('');
    void (async () => {
      try {
        const res = await apiFetch<InboxResponse>('/api/inbox?status=pending&limit=50', { signal: abort.signal });
        if (!abort.signal.aborted) {
          setItems(Array.isArray(res.items) ? res.items : []);
          onCount(typeof res.pending_count === 'number' ? res.pending_count : 0);
        }
      } catch (err) {
        if (!abort.signal.aborted) setError(errorText(err));
      } finally {
        if (!abort.signal.aborted) setLoading(false);
      }
    })();
    return () => abort.abort();
  }, [revision, localRev, onCount]);

  async function submit(item: DecisionItem, decision: DecisionAction, explicitAnswer?: string | Record<string, unknown>) {
    if (busyId !== null || (item.source === 'mcp' && decision === 'cancel' && !localSetupRef.current)) return;
    if (item.filtered && (decision === 'accept' || decision === 'answer')) return;
    const trimmedReason = (reasons[item.id] ?? '').trim();
    const payload: Record<string, unknown> = { decision };
    if (trimmedReason) payload.reason = trimmedReason;
    if (explicitAnswer !== undefined) payload.answer = explicitAnswer;
    setBusyId(item.id);
    setError('');
    try {
      const res = await post<ResolveDecisionResponse>(`/api/inbox/${segment(item.id)}/resolve`, payload);
      if (res.already_settled) {
        setNotes(prev => ({ ...prev, [item.id]: t('inboxAlreadySettled', { status: res.status }) }));
      } else if (trimmedReason && res.reason_forwarded === false) {
        setNotes(prev => ({ ...prev, [item.id]: t('inboxReasonSavedLocally') }));
      }
      setLocalRev(rev => rev + 1);
    } catch (err) {
      if (err instanceof ApiError && err.code === 'needs_reconcile') {
        setNotes(prev => ({ ...prev, [item.id]: t('inboxNeedsReconcile') }));
        setLocalRev(rev => rev + 1);
      } else {
        setError(errorText(err));
      }
    } finally {
      setBusyId(null);
    }
  }

  return <Modal title={t('inboxTitle')} close={close} busy={busyId !== null}>
    <div class="stack">
      <div class="row spread wrap">
        <span class="muted">{items.length > 0 ? t('inboxPending', { count: items.length }) : ''}</span>
        <button type="button" disabled={loading || busyId !== null}
          onClick={() => setLocalRev(rev => rev + 1)}>{t('refresh')}</button>
      </div>
      {error && <Notice error>{error}</Notice>}
      {loading && items.length === 0 && <Notice>{t('readingData')}</Notice>}
      {!loading && items.length === 0 && !error && <Notice>{t('inboxEmpty')}</Notice>}
      {items.length > 0 && <div class="stack inbox-list">
        {items.map(item => <DecisionItemCard key={item.id} item={item} busy={busyId === item.id}
          canCancel={item.source !== 'mcp' || localSetup}
          reason={reasons[item.id] ?? ''}
          freeAnswer={freeAnswers[item.id] ?? ''}
          answersById={questionAnswers.get(item.id) ?? emptyAnswers}
          note={notes[item.id]}
          onReason={value => setReasons(prev => ({ ...prev, [item.id]: value }))}
          onFreeAnswer={value => setFreeAnswers(prev => ({ ...prev, [item.id]: value }))}
          onQuestionAnswer={(qid, value) => setQuestionAnswers(prev => {
            const answers: Record<string, string> = Object.assign(Object.create(null), prev.get(item.id));
            answers[qid] = value;
            return new Map(prev).set(item.id, answers);
          })}
          onSubmit={(decision, answer) => void submit(item, decision, answer)}/>)}
      </div>}
    </div>
  </Modal>;
}
