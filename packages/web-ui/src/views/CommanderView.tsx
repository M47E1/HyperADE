import { t as tx, rich as richScope, useScope } from '../i18n/commander';
import { lazy, memo, Suspense } from 'preact/compat';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { errorText, MAX_MEDIA_SIZE, turnConflict } from '../api';
import { answerApproval, createWorkspace, MAX_MEDIA_COUNT, readAgent, readModels, readThreads, readWorkspaces, startTurn, uploadMedia } from '../commanderApi';
import { subscribeHandoffs, takeHandoffs } from '../handoff';
import { Sparkles, Square, X } from '../icons';
import { ArrowLeft, ArrowUp, ChevronDown, ChevronRight, Clock, FolderKanban, Paperclip, Plus, RefreshCw, Search } from '../IconsExtra';
import { Art } from '../Art';
import { ExtensionHost } from '../extensions';
import { formatTtl, isEphemeralNode, transportBadge } from '../fleetSeats';
import { SegmentedSwitch } from '../SegmentedSwitch';
import { RefreshButton } from '../RefreshButton';
import '../ops.css';
import '../replyReader.css';
import { beginWrite, controlSelectedTurn, dismissApproval, eventVersion, getListRevision, getState, getThreadState, nodeIsOnline, observeThreadList, observedRunning, refreshThread, saveReceipt, selectCommander, threadKey, useStore, visibleMessages } from '../state';
import { agentDisplay, spriteFamily } from '../types';
import type { Selection } from '../state';
import type { AgentHealth, AgentTarget, Approval, ApprovalDecision, MediaReceipt, MeshAdapter, Message, ModelCatalog, ThreadsPage, Workspace } from '../types';
import { Notice } from '../ui';
import { Artifacts, useArtifactPreview } from '../ReplyArtifacts';
import { ReplyReader } from '../ReplyReader';

const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
const GitDiffModal = lazy(() => import('./GitDiffModal'));
const PairModal = lazy(() => import('./PairModal'));
const ColabModal = lazy(() => import('./ColabModal'));
const AgentManagerModal = lazy(() => import('./AgentManagerModal'));
const sameSelection = (a: Selection, b: Selection) => a.node === b.node && a.adapter === b.adapter && a.thread === b.thread && a.workspace === b.workspace;
const modelKey = ({ node, adapter }: AgentTarget) => `hyperade:model:${node}:${adapter}`;
type ModelChoice = { model: string; effort: string };
const modelFallback = new Map<string, ModelChoice>();

function readChoice(key: string): ModelChoice {
  try {
    const stored = JSON.parse(localStorage.getItem(key) ?? 'null');
    if (typeof stored?.model === 'string' && typeof stored.effort === 'string') return stored;
  } catch { /* Storage can be unavailable. */ }
  return modelFallback.get(key) ?? { model: '', effort: '' };
}

function relativeTime(iso?: string) {
  if (!iso) return '';
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return '';
  const m = Math.max(0, (Date.now() - ts) / 60000);
  return m < 1 ? tx('cmd.timeJustNow') : m < 60 ? tx('cmd.timeMinutesAgo', { n: Math.floor(m) }) : m < 1440 ? tx('cmd.timeHoursAgo', { n: Math.floor(m / 60) }) : tx('cmd.timeDaysAgo', { n: Math.floor(m / 1440) });
}

const shortAdapter = (id: string, displayName?: string) =>
  id === 'agy-acp' ? 'Agy' : id === 'claude-code' ? 'Claude' : id === 'codex' ? 'Codex' : id === 'dsh' ? 'DSH' : agentDisplay(id, displayName);

const attachmentSize = (bytes: number) => bytes >= 2 ** 20 ? `${(bytes / 2 ** 20).toFixed(1)} MiB`
  : bytes >= 1024 ? `${(bytes / 1024).toFixed(1)} KiB` : `${bytes} B`;

const MessageRow = memo(({ role, text, target, author, preview, streaming }: Pick<Message, 'role' | 'text'> & {
  target: AgentTarget; author: string; streaming: boolean; preview: (url: string, label: string) => void;
}) => <article data-role={role}>
  {role === 'assistant' && <Art family={target.adapter} expression={streaming ? 'focus' : undefined} className="msg-ava-pop"/>}
  <div class="msg-body"><span class="message-author">{author}</span>
    {role === 'assistant' ? <ReplyReader text={text} node={target.node} preview={preview} streaming={streaming}/> : <div class="prose-line">{text}</div>}</div>
</article>);

export function ApprovalCard({ approval, busy, answer, confirm }: { approval: Approval; busy: boolean; confirm?: boolean; answer: (decision: ApprovalDecision) => void }) {
  const input = approval.method === 'item/tool/requestUserInput' || Boolean(approval.questions?.length);
  const command = Array.isArray(approval.command) ? approval.command.join(' ') : approval.command;
  const title = input ? tx('cmd.approvalQuestion') : approval.method === 'item/commandExecution/requestApproval' ? tx('cmd.approvalCommand')
    : approval.method === 'item/fileChange/requestApproval' ? tx('cmd.approvalFileChange') : tx('cmd.approvalRequest');
  return <form class="approval stack" onSubmit={event => {
    event.preventDefault();
    if (!input || !approval.questions?.length) return;
    const values = new FormData(event.currentTarget);
    answer(Object.fromEntries(approval.questions.map(q => [q.id, { answers: [String(values.get(q.id) ?? '')] }])));
  }}>
    <div class="row wrap"><span class="badge warning">{tx('cmd.approvalPending')}</span><strong>{title}</strong></div>
    {typeof approval.summary === 'string' && <p>{approval.summary}</p>}
    {approval.reason && <p>{approval.reason}</p>}
    {approval.message && <p>{approval.message}</p>}
    {command && <pre><code>{command}</code></pre>}
    {approval.cwd && <p class="muted">{tx('cmd.approvalCwd', { cwd: approval.cwd })}</p>}
    {approval.grantRoot && <p class="muted">{tx('cmd.approvalGrantRoot', { root: approval.grantRoot })}</p>}
    {input ? <>
      {approval.questions?.map(question => <label class="field" key={question.id}>
        <span>{question.question || question.header || question.id}</span>
        {question.options?.length && !question.isOther ? <select name={question.id} required defaultValue="" disabled={busy}>
          <option value="" disabled>{tx('cmd.selectPlaceholder')}</option>
          {question.options.map(option => <option key={option.label} value={option.label}>{option.label}{option.description ? ` — ${option.description}` : ''}</option>)}
        </select> : <input required name={question.id} type={question.isSecret ? 'password' : 'text'} disabled={busy}
          autoComplete="off" placeholder={question.options?.map(option => option.label).join(' / ')}/>}
      </label>)}
      <button type="submit" class="primary" disabled={busy || !approval.questions?.length}>{tx('cmd.submitAnswer')}</button>
    </> : <div class="row wrap">
      {Array.isArray(approval.options) && approval.options.length ? approval.options.map(option =>
        typeof option?.optionId === 'string' && option.optionId && <button type="button" key={option.optionId}
          class={option.kind === 'allow_once' ? 'primary' : undefined} disabled={busy}
          onClick={() => answer({ optionId: option.optionId })}>{typeof option.name === 'string' && option.name ? option.name : option.optionId}</button>) : <>
        <button type="button" class="primary" disabled={busy} onClick={() => answer('accept')}>{confirm ? tx('cmd.confirmYes') : tx('cmd.approveOnce')}</button>
        <button type="button" disabled={busy} onClick={() => answer('decline')}>{confirm ? tx('cmd.confirmNo') : tx('cmd.decline')}</button>
      </>}
    </div>}
  </form>;
}

function AgentPane({ target, selection, epoch, offline, agent, node, roster, computeOnly, onAddNode, onManage }: {
  target: AgentTarget; selection: Selection; epoch: number; offline: boolean; agent?: MeshAdapter;
  node: ReturnType<typeof getState>['nodes'][number];
  roster: ReturnType<typeof getState>['nodes'];
  computeOnly: ReturnType<typeof getState>['nodes'];
  onAddNode: () => void;
  onManage: () => void;
}) {
  const key = threadKey(target, selection.thread);
  const live = useStore(state => getThreadState(state, key));
  const knownRunning = useStore(state => observedRunning(state, key));
  const demo = useStore(state => state.demo);
  const extensions = useStore(state => state.extensions);
  const allThreads = useStore(state => state.threads);
  const pendingCount = useStore(state => state.pendingApprovals);
  const recovery = useStore(state => state.recovery);
  const listRevision = useStore(state => getListRevision(state, target));
  const [page, setPage] = useState<ThreadsPage>();
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [health, setHealth] = useState<AgentHealth>();
  const [catalog, setCatalog] = useState<ModelCatalog>();
  const [choice, setChoice] = useState(() => readChoice(modelKey(target)));
  const [modelError, setModelError] = useState('');
  const [modelRefresh, setModelRefresh] = useState(0);
  const [projectError, setProjectError] = useState('');
  const [listError, setListError] = useState('');
  const [workspaceError, setWorkspaceError] = useState('');
  const [detailError, setDetailError] = useState('');
  const [actionError, setActionError] = useState('');
  const [listRefresh, setListRefresh] = useState(0);
  const [detailRefresh, setDetailRefresh] = useState(0);
  const [loading, setLoading] = useState(false);
  const [more, setMore] = useState(false);
  const [draft, setDraft] = useState('');
  const [showChat, setShowChat] = useState(Boolean(selection.thread));
  const [byProject, setByProject] = useState(false);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [searchOpen, setSearchOpen] = useState(false);
  const [search, setSearch] = useState('');
  useEffect(() => { if (selection.thread) setShowChat(true); }, [selection.thread]);
  const [busy, setBusy] = useState('');
  const [media, setMedia] = useState<{ scope: string; rows: MediaReceipt[] }>();
  const [mediaError, setMediaError] = useState('');
  const [uploadScope, setUploadScope] = useState('');
  const [diffOpen, setDiffOpen] = useState(false);
  const lock = useRef(false);
  const moreRead = useRef<AbortController>();
  const workspaceRead = useRef<AbortController>();
  const batch = useRef<{ scope: string; abort: AbortController }>();
  const retryId = useRef<{ context: string; id: string; seq?: number }>();
  const projectDialog = useRef<HTMLDialogElement>(null);
  const projectForm = useRef<HTMLFormElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const switches = useRef<HTMLDivElement>(null);
  const feed = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const artifact = useArtifactPreview(target.node);
  const history = live.detail?.messages;
  const rows = useMemo(() => visibleMessages(history, live.prompt, live.messages), [history, live.prompt, live.messages]);
  const artifacts = useMemo(() => [...new Map([...(live.detail?.artifacts ?? []), ...live.artifacts].map(row => [row.url, row])).values()],
    [live.detail?.artifacts, live.artifacts]);
  const thread = selection.thread;
  const scope = JSON.stringify([thread, selection.workspace]);
  const attachments = media?.scope === scope ? media.rows : [];
  const uploading = uploadScope === scope;
  const capabilities = { ...agent?.capabilities, ...health?.capabilities };
  const supportsModels = capabilities.models === true;
  const label = agentDisplay(target.adapter, agent?.display_name);
  const accent = spriteFamily(target.adapter)[1];
  useEffect(() => {
    // Keep the selection in view when a narrow sidebar has to scroll its pills.
    switches.current?.querySelectorAll('.cmd-pill-strip').forEach(strip => {
      const active = strip.querySelector('[aria-pressed=true]');
      if (!active) return;
      const item = active.getBoundingClientRect();
      const track = strip.getBoundingClientRect();
      strip.scrollLeft += item.left < track.left ? item.left - track.left : Math.max(0, item.right - track.right);
    });
  }, [target.node, target.adapter, roster.length, node.adapters.length]);
  const model = supportsModels && catalog?.models.some(row => row.id === choice.model) ? choice.model : '';
  const efforts = supportsModels ? catalog?.models.find(row => row.id === (model || catalog.default_model))?.efforts ?? [] : [];
  const effort = efforts.includes(choice.effort) ? choice.effort : '';
  const isCurrent = () => {
    const state = getState();
    return state.tab === 'commander' && state.epoch === epoch && sameSelection(state.selection, selection);
  };

  function refreshWorkspaces() {
    workspaceRead.current?.abort();
    const { signal } = workspaceRead.current = new AbortController();
    setWorkspaceError('');
    void readWorkspaces(target, signal).then(value => { if (!signal.aborted) setWorkspaces(value); })
      .catch(error => { if (!signal.aborted) setWorkspaceError(errorText(error)); });
  }

  useEffect(() => {
    const abort = new AbortController();
    const signal = abort.signal;
    refreshWorkspaces();
    void readAgent(target, signal).then(value => { if (!signal.aborted) setHealth(value); }).catch(() => {});
    return () => { abort.abort(); workspaceRead.current?.abort(); };
  }, [recovery]);

  useEffect(() => {
    if (!supportsModels) return;
    const abort = new AbortController();
    setModelError('');
    void readModels(target, abort.signal).then(value => { if (!abort.signal.aborted) setCatalog(value); })
      .catch(error => { if (!abort.signal.aborted) setModelError(errorText(error)); });
    return () => abort.abort();
  }, [supportsModels, recovery, modelRefresh]);

  useEffect(() => {
    const abort = new AbortController();
    const signal = abort.signal;
    setListError('');
    const readAt = eventVersion();
    void readThreads(target, signal).then(value => {
      if (!signal.aborted) {
        setPage(value);
        observeThreadList(target, value.threads, readAt, epoch);
      }
    })
      .catch(error => { if (!signal.aborted) setListError(errorText(error)); });
    return () => { abort.abort(); moreRead.current?.abort(); };
  }, [listRefresh, recovery, listRevision]);

  useEffect(() => {
    pinned.current = true;
    setActionError('');
    setDraft('');
    setMedia(undefined);
    setMediaError('');
    retryId.current = undefined;
    return () => {
      if (batch.current?.scope === scope) batch.current.abort.abort();
    };
  }, [scope]);

  useEffect(() => {
    setDetailError('');
    if (!thread) { setLoading(false); return; }
    const abort = new AbortController();
    const signal = abort.signal;
    setLoading(true);
    void refreshThread(target, thread, epoch, signal).catch(error => { if (!signal.aborted) setDetailError(errorText(error)); })
      .finally(() => { if (!signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [key, live.revision, detailRefresh]);

  useEffect(() => { if (pinned.current && feed.current) feed.current.scrollTop = feed.current.scrollHeight; }, [rows, live.approvals]);

  async function loadMore() {
    if (page?.next_cursor == null || more) return;
    const abort = new AbortController();
    moreRead.current = abort;
    setMore(true);
    const readAt = eventVersion();
    try {
      const result = await readThreads(target, abort.signal, page.next_cursor);
      if (!abort.signal.aborted) {
        setPage({ ...result, threads: [...page.threads, ...result.threads.filter(row => !page.threads.some(old => old.id === row.id))] });
        observeThreadList(target, result.threads, readAt, epoch, true);
      }
    } catch (error) { if (!abort.signal.aborted) setListError(errorText(error)); }
    finally { setMore(false); }
  }

  async function act(kind: string, operation: () => Promise<void>, reportError = setActionError) {
    if (lock.current) return;
    lock.current = true;
    setBusy(kind);
    setActionError('');
    let end: (() => void) | undefined;
    try { end = beginWrite(epoch); await operation(); }
    catch (error) {
      if (isCurrent()) {
        const conflict = (kind === 'send' || kind === 'steer' || kind === 'stop') && turnConflict(error);
        reportError(conflict || errorText(error));
        if (conflict) {
          if (kind === 'send') retryId.current = undefined;
          await syncAfterControl();
        }
      }
    }
    finally { end?.(); lock.current = false; setBusy(''); }
  }

  const wsName = (id?: string | null) => workspaces.find(w => w.id === id)?.name || '';
  const listed = useMemo(() => page?.threads.filter(row => (!selection.workspace || row.workspace_id === selection.workspace) &&
    `${row.title} ${row.preview ?? ''} ${wsName(row.workspace_id)}`.toLocaleLowerCase().includes(search.trim().toLocaleLowerCase())),
    [page, selection.workspace, search, workspaces]);
  const groups = useMemo(() => {
    const map = new Map<string, NonNullable<typeof listed>>();
    for (const row of listed ?? []) {
      const id = byProject ? row.workspace_id ?? '' : '';
      let group = map.get(id);
      if (!group) map.set(id, group = []);
      group.push(row);
    }
    return [...map];
  }, [listed, byProject]);
  const listedThread = useMemo(() => page?.threads.find(row => row.id === thread), [page, thread]);
  const running = Boolean(thread && knownRunning);
  const steer = running && capabilities.steer === true;
  const restart = steer && (health?.steer_mode ?? agent?.steer_mode) === 'restart';
  const unavailable = offline || (agent?.online ?? health?.online) === false;
  const blocked = Boolean(busy) || unavailable;
  const canControl = running && !blocked && Boolean(live.detail);
  const choose = (next: string, ws = selection.workspace) => {
    setShowChat(true);
    if (next !== thread || ws !== selection.workspace) selectCommander({ ...selection, workspace: ws, thread: next });
  };
  const canAttach = capabilities.media === true && !running && !blocked && !uploading;
  const canSend = !blocked && Boolean(draft.trim()) && (running ? steer && canControl : !uploading && (!thread || Boolean(live.detail)));
  const activeWorkspaceId = thread
    ? (live.detail?.workspace_id || '')
    : (selection.workspace || (workspaces.length === 1 ? workspaces[0].id : ''));
  const activeWorkspaceName = wsName(activeWorkspaceId);

  useEffect(() => {
    const consume = () => {
      const incoming = takeHandoffs(target.node, target.adapter);
      if (!incoming.length) return;
      setShowChat(true);
      setMedia(old => {
        const base = old?.scope === scope ? old.rows : [];
        const merged = [...base, ...incoming.filter(item => !base.some(b => b.media_id === item.media_id))];
        if (merged.length > MAX_MEDIA_COUNT) setMediaError(tx('cmd.errMediaLimitTrimmed', { max: MAX_MEDIA_COUNT }));
        return { scope, rows: merged.slice(0, MAX_MEDIA_COUNT) };
      });
    };
    consume();
    return subscribeHandoffs(consume);
  }, [target.node, target.adapter, scope]);

  function expectedSeq() {
    const latest = getThreadState(getState(), key);
    return latest.detail?.turn_seq ?? latest.turnSeq;
  }

  async function syncAfterControl() {
    if (!thread) return;
    try { await refreshThread(target, thread, epoch, AbortSignal.timeout(10_000)); }
    catch (error) { if (isCurrent()) setDetailError(tx('cmd.errSyncDetail', { error: errorText(error) })); }
  }

  function setModelChoice(next: ModelChoice) {
    setChoice(next);
    const storageKey = modelKey(target);
    modelFallback.set(storageKey, next);
    try { localStorage.setItem(storageKey, JSON.stringify(next)); }
    catch { /* Keep the in-memory choice. */ }
  }

  function openProject() {
    setProjectError('');
    projectForm.current?.reset();
    projectDialog.current?.showModal();
  }

  function newProject(form: HTMLFormElement) {
    if (blocked || lock.current || !isCurrent()) return;
    const values = new FormData(form);
    const name = String(values.get('name') ?? '');
    if (!name.trim()) { setProjectError(tx('cmd.errProjectNameRequired')); return; }
    const parent_id = String(values.get('parent') ?? '') || undefined;
    setProjectError('');
    void act('project', async () => {
      const workspace = await createWorkspace(target, { name, parent_id, git_init: values.has('gitInit') });
      if (!workspace?.id) throw new Error(tx('cmd.errInvalidProjectReceipt'));
      if (!isCurrent()) return;
      setWorkspaces(rows => [...rows.filter(row => row.id !== workspace.id), workspace]);
      refreshWorkspaces();
      projectDialog.current?.close();
      selectCommander({ ...selection, workspace: workspace.id, thread: '' });
    }, setProjectError);
  }

  async function addFiles(files: File[]) {
    if (!files.length || !canAttach || lock.current || batch.current?.scope === scope || !isCurrent()) return;
    if (attachments.length + files.length > MAX_MEDIA_COUNT) { setMediaError(tx('cmd.errMediaMaxCount', { max: MAX_MEDIA_COUNT })); return; }
    if (files.some(file => file.size > MAX_MEDIA_SIZE)) { setMediaError(tx('cmd.errMediaMaxSize')); return; }
    const abort = new AbortController();
    batch.current?.abort.abort();
    const upload = batch.current = { scope, abort };
    setUploadScope(scope);
    setMediaError('');
    let end: (() => void) | undefined;
    let name = '';
    try {
      end = beginWrite(epoch);
      for (const file of files) {
        if (!isCurrent() || abort.signal.aborted) break;
        name = file.name;
        const result = await uploadMedia(target.node, file, abort.signal);
        if (!isCurrent() || abort.signal.aborted) break;
        setMedia(old => ({ scope, rows: [...(old?.scope === scope ? old.rows : []), { ...result, name: file.name }] }));
      }
    } catch (error) {
      if (!abort.signal.aborted && isCurrent()) setMediaError(name ? `${name}：${errorText(error)}` : errorText(error));
    } finally {
      end?.();
      if (batch.current === upload) { batch.current = undefined; setUploadScope(''); }
    }
  }

  function send() {
    if (!canSend || !isCurrent() || (!running && batch.current?.scope === scope)) return;
    const prompt = draft;
    pinned.current = true;
    void act(running ? 'steer' : 'send', async () => {
      if (running) {
        await controlSelectedTurn(target, thread, 'steer', prompt);
        await syncAfterControl();
      } else {
        const media_ids = attachments.map(row => row.media_id);
        const body = { prompt, thread_id: thread || undefined,
          workspace_id: (thread ? live.detail?.workspace_id : selection.workspace) || undefined,
          model: model || undefined, effort: effort || undefined, media_ids: media_ids.length ? media_ids : undefined };
        const context = JSON.stringify(body);
        if (retryId.current?.context !== context) retryId.current = { context, id: newId(), seq: thread ? expectedSeq() : undefined };
        const { id: request, seq } = retryId.current;
        const readAt = eventVersion();
        const receipt = await startTurn(target, { ...body, request_id: request, expected_turn_seq: seq });
        if (!receipt?.thread_id) throw new Error(tx('cmd.errInvalidSendReceipt'));
        if (getState().epoch !== epoch) return;
        const id = saveReceipt(target, receipt, prompt, request, readAt);
        if (supportsModels && modelRefresh === 0) setModelRefresh(1);
        if (isCurrent()) {
          setMedia(undefined);
          setMediaError('');
          choose(id);
        }
      }
      if (isCurrent()) { retryId.current = undefined; setDraft(''); }
    });
  }

  const renderThreadRow = (row: NonNullable<typeof listed>[number]) => {
    const projectTag = !byProject ? wsName(row.workspace_id) : '';
    return <button key={row.id} type="button" class="cmd-row" disabled={Boolean(busy)}
      aria-current={row.id === thread ? 'true' : undefined} onClick={() => choose(row.id)}>
      <span class="cmd-row-top">
        <strong>{row.title || tx('cmd.untitledThread')}</strong>
        {row.running && <small class="cmd-row-running"><i aria-hidden="true"/>{tx('cmd.statusRunning')}</small>}
        <small>{relativeTime(row.updated_at)}</small>
      </span>
      <span class="cmd-row-sub">
        {projectTag && <em class="cmd-proj-tag">{projectTag}</em>}
        <span class="cmd-row-preview">{row.preview || tx('cmd.openToView')}</span>
      </span>
    </button>;
  };

  return <>
    <div class={showChat ? 'commander war-deck chat-open' : 'commander war-deck'}
      data-chat={showChat ? 'true' : 'false'} style={{ '--unit': accent }}>
      <aside class="cmd-index">
        <div class={'cmd-hero' + (running || thread ? ' is-active' : '')}>
          <Art family={target.adapter} expression={running ? 'full' : undefined} className="cmd-hero-art"/>
          <div class="cmd-hero-copy">
            <small>CMD // {target.adapter.toUpperCase()}</small>
            <strong title={node.name + ' · ' + label}>{node.name} · {shortAdapter(target.adapter, agent?.display_name)}</strong>
          </div>
          <div class="cmd-quota">
            {!demo && <ExtensionHost kind="commander_hero_widget" nodeId={node.id} nodeKind={node.kind ?? 'host'} adapterId={target.adapter} extensions={extensions}/>}
            {isEphemeralNode(node) && <span class="cmd-ephem-badge">
              {node.compute?.vram_total_mb ? `${Math.round(((node.compute.vram_used_mb ?? 0) / node.compute.vram_total_mb) * 100)}% VRAM` : 'GPU'}
              {node.ephemeral?.expires_at ? ' · ' + formatTtl(node.ephemeral.expires_at) : ''}
            </span>}
            <RefreshButton className="cmd-icon-btn" aria-label={tx('cmd.refreshThreads')} title={tx('cmd.refreshThreadsTitle')}
              onClick={() => setListRefresh(v => v + 1)}><RefreshCw size={15}/></RefreshButton>
          </div>
        </div>
        <header class="cmd-heading">
          <div class="cmd-switches" ref={switches}>
            <div class="cmd-switch-group">
              <span class="cmd-switch-label" aria-hidden="true">{tx('cmd.engine')}</span>
              {node.adapters.length <= 3 ? <SegmentedSwitch kind="engine" label={tx('cmd.commandEngine')} accent={accent}
                active={Math.max(0, node.adapters.findIndex(entry => entry.id === target.adapter))} count={node.adapters.length}>
                {node.adapters.map(({ id, display_name }) => {
                  const name = shortAdapter(id, display_name);
                  return <button key={id} type="button" aria-pressed={id === target.adapter} title={name}
                    onClick={() => { if (id !== target.adapter) selectCommander({ ...selection, adapter: id, workspace: '', thread: '' }); }}>
                    <span>{name}</span>
                  </button>;
                })}
              </SegmentedSwitch> : <div class="cmd-pill-strip is-engine" role="group" aria-label={tx('cmd.commandEngine')}>
                {node.adapters.map(({ id, display_name, online }) => <button key={id} type="button"
                  data-online={online !== false} aria-pressed={id === target.adapter}
                  onClick={() => { if (id !== target.adapter) selectCommander({ ...selection, adapter: id, workspace: '', thread: '' }); }}>
                  <i aria-hidden="true"/>{shortAdapter(id, display_name)}
                </button>)}
              </div>}
              <button type="button" class="cmd-slot-add" disabled={demo || offline} onClick={onManage}>+ Agent</button>
            </div>
            <div class="cmd-switch-group cmd-host-row">
              <span class="cmd-switch-label" aria-hidden="true">{tx('cmd.host')}</span>
              {roster.length === 1 ? <span class="cmd-host-single" aria-current="true" data-online={nodeIsOnline(node)} title={node.name}>
                <i aria-hidden="true"/><span>{node.name}</span>
              </span> : roster.length === 2 ? <SegmentedSwitch kind="host" label={tx('cmd.commandHost')}
                active={Math.max(0, roster.indexOf(node))} count={roster.length}>
                {roster.map(row => <button key={row.id} type="button" data-online={nodeIsOnline(row)} aria-pressed={row.id === node.id}
                  onClick={() => {
                    if (row.id === node.id) return;
                    const next = row.adapters.find(entry => entry.id === target.adapter && entry.online !== false)
                      ?? row.adapters.find(entry => entry.online !== false) ?? row.adapters[0];
                    selectCommander({ node: row.id, adapter: next.id, workspace: '', thread: '' });
                  }} title={row.name}><i aria-hidden="true"/><span>{row.name}</span></button>)}
              </SegmentedSwitch> : <div class="cmd-pill-strip is-host" role="group" aria-label={tx('cmd.commandHost')}>
                {roster.map(row => {
                  const hasAlert = [...allThreads.entries()].some(([k, t]) => !t.redirect && t.approvals.length > 0 && k.startsWith(`["${row.id}",`));
                  return <button key={row.id} type="button" data-online={nodeIsOnline(row)} aria-pressed={row.id === node.id}
                    onClick={() => {
                      if (row.id === node.id) return;
                      const next = row.adapters.find(entry => entry.id === target.adapter && entry.online !== false)
                        ?? row.adapters.find(entry => entry.online !== false) ?? row.adapters[0];
                      selectCommander({ node: row.id, adapter: next.id, workspace: '', thread: '' });
                    }}>
                    <i aria-hidden="true"/>{row.name}
                    {hasAlert && <b class="cmd-pill-alert" aria-label={tx('cmd.pendingApproval')}/>}
                  </button>;
                })}
                {computeOnly.map(row => <span key={row.id} class="cmd-compute-tag" title={tx('cmd.computeOnlyTitle', { name: row.name })}>
                  {tx('cmd.computeOnlyTag', { name: row.name })}
                </span>)}
              </div>}
              <button type="button" class="cmd-slot-add cmd-add-host" title={tx('cmd.addHostTitle')} aria-label={tx('cmd.addHostAria')}
                disabled={demo} onClick={onAddNode}><Plus size={12}/>{roster.length === 1 ? tx('cmd.addDevice') : tx('cmd.addShort')}</button>
            </div>
          </div>
        </header>
        <div class={'cmd-actions' + (searchOpen ? ' is-searching' : '')}>
          {!searchOpen
            ? <button type="button" class="cmd-new" disabled={Boolean(busy)} onClick={() => choose('')}><Plus size={15}/><span>{tx('cmd.newThreadPrompt')}</span></button>
            : <div class="cmd-search-wrap"><Search size={14} aria-hidden="true"/><input ref={searchInput} class="cmd-search" type="search"
                aria-label={tx('cmd.searchThreads')} placeholder={tx('cmd.searchPlaceholder')} value={search}
                onInput={e => setSearch(e.currentTarget.value)}
                onKeyDown={e => { if (e.key === 'Escape') { setSearchOpen(false); setSearch(''); } }}/></div>}
          <button type="button" class="cmd-find" aria-expanded={searchOpen} aria-label={searchOpen ? tx('cmd.closeSearch') : tx('cmd.searchThreads')}
            onClick={() => { const next = !searchOpen; setSearchOpen(next); setSearch(''); if (next) requestAnimationFrame(() => searchInput.current?.focus()); }}>
            {searchOpen ? <X size={16}/> : <Search size={16}/>}
          </button>
        </div>
        <div class="cmd-viewbar" role="group" aria-label={tx('cmd.groupByAria')}>
          <button type="button" aria-pressed={!byProject} onClick={() => setByProject(false)}><Clock size={12}/>{tx('cmd.groupRecent')}</button>
          <button type="button" aria-pressed={byProject} onClick={() => setByProject(true)}><FolderKanban size={12}/>{tx('cmd.groupByProject')}</button>
          {pendingCount > 0 && <span class="cmd-row-alert">{tx('cmd.pendingCount', { count: pendingCount })}</span>}
          <small>{tx('cmd.threadCount', { count: listed?.length ?? 0 })}</small>
        </div>
        {workspaceError && <p class="cmd-live-err" role="status">{workspaceError}</p>}
        {listError && <p class="cmd-live-err" role="status">{listError}</p>}
        <div class="cmd-threads">
          {!page && !listError && <p class="cmd-empty-list">{tx('cmd.loadingThreads')}</p>}
          {page && listed?.length === 0 && <p class="cmd-empty-list">{search ? tx('cmd.emptySearch') : unavailable ? tx('cmd.nodeOffline', { node: node.name, label }) : tx('cmd.emptyThreads')}</p>}
          {!byProject ? (listed ?? []).map(renderThreadRow) : groups.map(([gid, group]) => {
            const title = wsName(gid) || (gid ? tx('cmd.otherProject') : tx('cmd.defaultWorkspace'));
            const isClosed = Boolean(collapsed[gid]);
            return <div key={gid || '_default'} class="cmd-group">
              <div class="cmd-group-head">
                <button type="button" class="cmd-group-toggle" aria-expanded={!isClosed}
                  onClick={() => setCollapsed(c => ({ ...c, [gid]: !c[gid] }))}>
                  {isClosed ? <ChevronRight size={13}/> : <ChevronDown size={13}/>}
                  <strong>{title}</strong>
                  <span>{group.length}</span>
                </button>
                <button type="button" class="cmd-group-new" aria-label={tx('cmd.newThreadInGroup', { title })} title={tx('cmd.newThreadInGroup', { title })}
                  disabled={Boolean(busy)} onClick={() => choose('', gid)}><Plus size={14}/></button>
              </div>
              {!isClosed && <div class="cmd-group-list">{group.map(renderThreadRow)}</div>}
            </div>;
          })}
          {byProject && capabilities.workspaces && <button type="button" class="war-mini-btn cmd-more-btn" disabled={blocked} onClick={openProject}><Plus size={12}/>{tx('cmd.newProject')}</button>}
          {page?.next_cursor != null && <button type="button" class="war-mini-btn cmd-more-btn" disabled={more} onClick={() => void loadMore()}>{more ? tx('cmd.loadingMore') : tx('cmd.loadMoreThreads')}</button>}
        </div>
      </aside>
      <article class="cmd-chat" aria-label={tx('cmd.messageArea')}
        onDragOver={event => {
          if (!event.dataTransfer?.types.includes('Files')) return;
          event.preventDefault();
          event.dataTransfer.dropEffect = canAttach ? 'copy' : 'none';
        }}
        onDrop={event => {
          const files = Array.from(event.dataTransfer?.files ?? []);
          if (!files.length) return;
          event.preventDefault();
          void addFiles(files);
        }}>
        <header class="conversation-header">
          <button class="cmd-back" type="button" aria-label={tx('cmd.backToList')} onClick={() => setShowChat(false)}><ArrowLeft size={17}/></button>
          <div class="cmd-chat-title">
            <h3>{live.detail?.title || listedThread?.title || (thread ? tx('cmd.threadDetail') : tx('cmd.newThreadHeader', { node: node.name, label }))}</h3>
            <small>{node.name} · {label}{activeWorkspaceName ? ' · ' + activeWorkspaceName : ''}{demo ? ' · ' + tx('cmd.demoTag') : ''}</small>
          </div>
          {activeWorkspaceId && <button type="button" class="war-mini-btn" aria-pressed={diffOpen} onClick={() => setDiffOpen(true)}>{tx('cmd.gitChanges')}</button>}
          <span class="cmd-badge" data-online={!unavailable}>{unavailable ? tx('cmd.statusOffline') : running ? tx('cmd.statusRunning') : (health?.online ?? agent?.online) === true ? tx('cmd.statusOnline') : tx('cmd.statusUnknown')}</span>
        </header>
        <div class="cmd-turns" ref={feed} onScroll={event => {
          const box = event.currentTarget;
          pinned.current = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
        }}>
          {detailError && <div class="cmd-alert"><span role="alert">{detailError}</span>
            <button type="button" onClick={() => setDetailRefresh(v => v + 1)}><RefreshCw size={13}/></button>
          </div>}
          {loading && !live.detail && <p class="cmd-caption">{tx('cmd.loadingMessages')}</p>}
          {!rows.length && !loading && !detailError && <div class="cmd-empty war-empty">
            <Art family={target.adapter} expression="full" className="war-watermark"/>
            <Sparkles size={22}/>
            <h3>{tx('cmd.newThreadPrompt')}</h3>
            <p>{tx(capabilities.media ? 'cmd.welcomeWithMedia' : 'cmd.welcomeNoMedia', { node: node.name, label })}</p>
            {!thread && <label class="cmd-project">
              <FolderKanban size={16}/><span>{tx('cmd.existingProject')}</span>
              <select aria-label={tx('cmd.selectProjectAria')} value={selection.workspace} disabled={Boolean(busy)}
                onChange={e => selectCommander({ ...selection, workspace: e.currentTarget.value, thread: '' })}>
                <option value="">{workspaces.length ? tx('cmd.defaultWorkspace') : tx('cmd.defaultWorkspaceEmpty')}</option>
                {workspaces.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
              </select>
              {capabilities.workspaces && <button type="button" class="cmd-icon-btn" title={tx('cmd.newProject')} aria-label={tx('cmd.newProject')}
                disabled={blocked} onClick={openProject}><Plus size={15}/></button>}
            </label>}
            {supportsModels && catalog && !thread && <>
              {efforts.length > 0 && <div class="cmd-effort" role="group" aria-label={tx('cmd.thinkingEffort')}>
                {efforts.map(level => <button key={level} type="button" aria-pressed={(effort || catalog.models.find(r => r.id === (model || catalog.default_model))?.default_effort) === level}
                  disabled={blocked || running} onClick={() => setModelChoice({ model, effort: level })}>{level}</button>)}
              </div>}
              {catalog.models.length > 1 && <label class="cmd-project cmd-model-pick">
                <span>{tx('cmd.model')}</span>
                <select aria-label={tx('cmd.model')} value={model} disabled={blocked || running} onChange={e => {
                  const next = e.currentTarget.value;
                  const nextEfforts = catalog.models.find(row => row.id === (next || catalog.default_model))?.efforts;
                  setModelChoice({ model: next, effort: nextEfforts?.includes(effort) ? effort : '' });
                }}>
                  <option value="">{tx('cmd.defaultModel')}</option>
                  {catalog.models.map(row => <option key={row.id} value={row.id}>{row.label}</option>)}
                </select>
              </label>}
            </>}
          </div>}
          {rows.map((row, index) => <MessageRow key={key + ':' + index} streaming={running && index === rows.length - 1}
            role={row.role} text={row.text} target={target} preview={artifact.open}
            author={row.role === 'user' ? tx('cmd.roleUser') : row.role === 'system' ? tx('cmd.roleSystem') : label}/>)}
          <Artifacts artifacts={artifacts} node={target.node} preview={artifact.open}/>
          {live.approvals.map(approval => <ApprovalCard key={approval.request_id} approval={approval} busy={blocked}
            confirm={target.adapter === 'pi-rpc'} answer={decision => void act('approval', async () => {
              await answerApproval(target, thread, approval.request_id, decision);
              dismissApproval(key, approval.request_id, epoch);
            })}/>)}
          {live.error && <div class="cmd-alert"><span role="alert">{live.error}</span></div>}
        </div>
        <div class="cmd-dock">
          {(actionError || mediaError) && <div class="cmd-alert">
            <span role="alert">{actionError || mediaError}</span>
            <button type="button" aria-label={tx('cmd.dismissNotice')} onClick={() => { setActionError(''); setMediaError(''); }}><X size={14}/></button>
          </div>}
          {modelError && supportsModels && <small class="cmd-effort-hint" role="status">{tx('cmd.errLoadModels', { error: modelError })}</small>}
          {attachments.length > 0 && <div class="cmd-staged" role="group" aria-label={tx('cmd.stagedAttachments')}>
            {attachments.map(row => <span key={row.media_id} class="cmd-staged-chip" title={row.name}>
              <em>{row.name}</em><small>{attachmentSize(row.size)}</small>
              <button type="button" disabled={Boolean(busy)} aria-label={tx('cmd.removeAttachment', { name: row.name })}
                onClick={() => setMedia(old => old?.scope === scope ? { scope, rows: old.rows.filter(item => item.media_id !== row.media_id) } : old)}>
                <X size={12}/>
              </button>
            </span>)}
          </div>}
          <form onSubmit={event => { event.preventDefault(); send(); }}>
            {capabilities.media && <label class="cmd-attach" title={uploading ? tx('cmd.uploading') : tx('cmd.addAttachmentTitle')}>
              <Paperclip size={18}/>
              <input type="file" multiple disabled={!canAttach} onChange={event => {
                const files = Array.from(event.currentTarget.files ?? []);
                event.currentTarget.value = '';
                void addFiles(files);
              }}/>
            </label>}
            <div class="cmd-input-wrap">
              <div class="cmd-input-mirror" aria-hidden="true">{(draft || ' ') + (draft.endsWith('\n') ? ' ' : '')}</div>
              <textarea rows={1} value={draft} aria-label={tx('cmd.inputAria')}
                placeholder={running ? (steer ? tx('cmd.steerPlaceholder') : tx('cmd.steerUnsupported')) : tx('cmd.inputPlaceholder', { node: node.name, label })}
                aria-describedby={restart ? 'steer-restart-hint' : undefined}
                disabled={blocked || (running && !steer)} onInput={event => setDraft(event.currentTarget.value)}
                onPaste={event => {
                  if (!canAttach || !event.clipboardData) return;
                  const images = Array.from(event.clipboardData.files).filter(file => file.type.startsWith('image/'));
                  if (!images.length) return;
                  if (!event.clipboardData.getData('text/plain')) event.preventDefault();
                  void addFiles(images);
                }}
                onKeyDown={event => { if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.isComposing) { event.preventDefault(); send(); } }}/>
            </div>
            <div class="compose-actions row">
              {running && <button type="button" class="cmd-stop" aria-label={tx('cmd.stopTurnAria')} title={tx('cmd.stop')} disabled={!canControl} onClick={() => {
                if (canControl && isCurrent()) void act('stop', async () => {
                  await controlSelectedTurn(target, thread, 'stop');
                  await syncAfterControl();
                });
              }}><Square size={15}/></button>}
              <button type="submit" aria-label={running ? tx('cmd.steer') : tx('cmd.send')} title={running ? tx('cmd.steer') : tx('cmd.send')} disabled={!canSend}>
                <ArrowUp size={18}/>
              </button>
            </div>
          </form>
          {restart && <small id="steer-restart-hint" class="cmd-effort-hint">{tx('cmd.steerRestartHint')}</small>}
        </div>
      </article>
    </div>
    <dialog ref={projectDialog} class="project-dialog" aria-labelledby="new-project-title"
      onCancel={event => { if (lock.current) event.preventDefault(); }}>
      <form ref={projectForm} class="stack" onSubmit={event => {
        event.preventDefault();
        newProject(event.currentTarget);
      }}>
        <h2 id="new-project-title">{tx('cmd.newProject')}</h2>
        <label class="field"><span>{tx('cmd.projectName')}</span><input name="name" autoFocus required disabled={Boolean(busy)}/></label>
        <label class="field"><span>{tx('cmd.parentWorkspace')}</span>
          <select name="parent" disabled={Boolean(busy)}>
            <option value="">{tx('cmd.parentWorkspaceDefault')}</option>
            {workspaces.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}
          </select>
        </label>
        <label class="row toggle-label"><input type="checkbox" name="gitInit" disabled={Boolean(busy)}/>{tx('cmd.initGitRepo')}</label>
        {projectError && <Notice error>{projectError}</Notice>}
        <div class="row wrap">
          <button type="button" disabled={Boolean(busy)} onClick={() => projectDialog.current?.close()}>{tx('cmd.cancel')}</button>
          <button type="submit" class="primary" disabled={blocked}>{busy === 'project' ? tx('cmd.creating') : tx('cmd.createProject')}</button>
        </div>
      </form>
    </dialog>
    {diffOpen && activeWorkspaceId && <Suspense fallback={null}>
      <GitDiffModal target={target} workspaceId={activeWorkspaceId}
        workspaceName={activeWorkspaceName} close={() => setDiffOpen(false)}/>
    </Suspense>}
    {artifact.modal}
  </>;
}

export default function CommanderView() {
  useScope();
  const nodes = useStore(state => state.nodes);
  const selection = useStore(state => state.selection);
  const mru = useStore(state => state.fleetSeats?.mru);
  const epoch = useStore(state => state.epoch);
  const [pairOpen, setPairOpen] = useState(false);
  const [colabOpen, setColabOpen] = useState(false);
  const [agentNode, setAgentNode] = useState('');
  const [pairNotice, setPairNotice] = useState('');
  const node = nodes.find(row => row.id === selection.node);
  const adapter = selection.adapter;
  const target = useMemo(() => adapter ? { node: selection.node, adapter } : undefined, [selection.node, adapter]);
  const agent = node?.adapters.find(entry => entry.id === adapter);
  const rawRoster = nodes.filter(row => row.adapters.length);
  const roster = rawRoster.length >= 3 && mru?.length
    ? [...rawRoster].sort((a, b) => {
        const ia = mru.indexOf(a.id), ib = mru.indexOf(b.id);
        return (ia < 0 ? 999 : ia) - (ib < 0 ? 999 : ib);
      })
    : rawRoster;
  const computeOnly = nodes.filter(row => !row.adapters.length && (row.capabilities?.compute || Boolean(row.compute) || isEphemeralNode(row)));
  return <section class="page commander-page">
    {pairNotice && <Notice>{pairNotice}</Notice>}
    {node && target ? <AgentPane key={JSON.stringify([node.id, adapter, epoch])} target={target} selection={selection}
        epoch={epoch} offline={node.online === false} agent={agent} node={node} roster={roster} computeOnly={computeOnly}
        onAddNode={() => setPairOpen(true)} onManage={() => setAgentNode(node.id)}/>
      : <div class="empty panel"><button type="button" onClick={() => setAgentNode(nodes[0]?.id ?? 'local')}>+ Agent</button>{richScope('cmd.onboardingHint', { agentsLink: <a href="#settings/agents">{tx('cmd.onboardingAgentsLink')}</a>, topologyLink: <a href="#topology">{tx('cmd.onboardingTopologyLink')}</a> })}</div>}
    {pairOpen && <Suspense fallback={null}><PairModal close={() => setPairOpen(false)} onNotice={setPairNotice}
      onOpenColab={() => { setPairOpen(false); setColabOpen(true); }}/></Suspense>}
    {colabOpen && <Suspense fallback={null}><ColabModal close={() => setColabOpen(false)} onNotice={setPairNotice}/></Suspense>}
    {agentNode && <Suspense fallback={null}><AgentManagerModal nodeId={agentNode} close={() => setAgentNode('')}/></Suspense>}
  </section>;
}
