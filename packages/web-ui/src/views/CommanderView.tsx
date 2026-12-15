import { lazy, memo, Suspense } from 'preact/compat';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { answerApproval, createWorkspace, errorText, MAX_MEDIA_COUNT, MAX_MEDIA_SIZE, readAgent, readModels, readThreads, readWorkspaces, startTurn, turnConflict, uploadMedia } from '../api';
import { subscribeHandoffs, takeHandoffs } from '../handoff';
import { AgentIcon, SendIcon, StopIcon } from '../openIcons';
import { Art } from '../Art';
import { SegmentedSwitch } from '../SegmentedSwitch';
import { RefreshButton } from '../RefreshButton';
import { RefreshCw } from '../IconsExtra';
import '../ops.css';
import '../replyReader.css';
import { beginWrite, controlSelectedTurn, dismissApproval, eventVersion, getListRevision, getState, getThreadState, refreshThread, saveReceipt, selectCommander, threadKey, useStore, visibleMessages } from '../state';
import { agentDisplay, spriteFamily } from '../types';
import type { Selection } from '../state';
import type { AgentHealth, AgentTarget, Approval, ApprovalDecision, MediaReceipt, MeshAdapter, Message, ModelCatalog, ThreadsPage, Workspace } from '../types';
import { Notice } from '../ui';
import { SegDigits } from './SegDigits';
import { nodeIsOnline, observeThreadList, observedRunning, telemetry } from '../state';
import { Artifacts, useArtifactPreview } from '../ReplyArtifacts';
import { ReplyReader } from '../ReplyReader';

const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
const GitDiffModal = lazy(() => import('./GitDiffModal'));
const sameSelection = (a: Selection, b: Selection) => a.node === b.node && a.adapter === b.adapter && a.thread === b.thread && a.workspace === b.workspace;
const modelKey = ({ node, adapter }: AgentTarget) => `hyperade:model:${node}:${adapter}`;
type ModelChoice = { model: string; effort: string };
const modelFallback = new Map<string, ModelChoice>();
const quickPrompts = ['继续', '总结改动', '跑测试', '查原因'];

function readChoice(key: string): ModelChoice {
  try {
    const stored = JSON.parse(localStorage.getItem(key) ?? 'null');
    if (typeof stored?.model === 'string' && typeof stored.effort === 'string') return stored;
  } catch { /* Storage can be unavailable. */ }
  return modelFallback.get(key) ?? { model: '', effort: '' };
}

const attachmentSize = (bytes: number) => bytes >= 2 ** 20 ? `${(bytes / 2 ** 20).toFixed(1)} MiB`
  : bytes >= 1024 ? `${(bytes / 1024).toFixed(1)} KiB` : `${bytes} B`;

const MessageRow = memo(({ role, text, target, label, preview, streaming }: Pick<Message, 'role' | 'text'> & {
  target: AgentTarget; label: string; streaming: boolean; preview: (url: string, label: string) => void;
}) => <article data-role={role}>
  {role === 'assistant' && <Art family={target.adapter} expression={streaming ? 'focus' : undefined} className="msg-ava-pop"/>}
  <div class="msg-body"><span class="message-author">{role === 'user' ? '你' : role === 'system' ? '系统' : label}</span>
    {role === 'assistant' ? <ReplyReader text={text} node={target.node} preview={preview} streaming={streaming}/> : <div class="prose-line">{text}</div>}</div>
</article>);

export function ApprovalCard({ approval, busy, answer, confirm }: { approval: Approval; busy: boolean; confirm?: boolean; answer: (decision: ApprovalDecision) => void }) {
  const input = approval.method === 'item/tool/requestUserInput' || Boolean(approval.questions?.length);
  const command = Array.isArray(approval.command) ? approval.command.join(' ') : approval.command;
  const title = input ? '代理询问' : approval.method === 'item/commandExecution/requestApproval' ? '执行命令'
    : approval.method === 'item/fileChange/requestApproval' ? '修改文件' : '审批请求';
  return <form class="approval stack" onSubmit={event => {
    event.preventDefault();
    if (!input || !approval.questions?.length) return;
    const values = new FormData(event.currentTarget);
    answer(Object.fromEntries(approval.questions.map(q => [q.id, { answers: [String(values.get(q.id) ?? '')] }])));
  }}>
    <div class="row wrap"><span class="badge warning">等待你的决定</span><strong>{title}</strong></div>
    {typeof approval.summary === 'string' && <p>{approval.summary}</p>}
    {approval.reason && <p>{approval.reason}</p>}
    {approval.message && <p>{approval.message}</p>}
    {command && <pre><code>{command}</code></pre>}
    {approval.cwd && <p class="muted">工作目录：{approval.cwd}</p>}
    {approval.grantRoot && <p class="muted">请求范围：{approval.grantRoot}</p>}
    {input ? <>
      {approval.questions?.map(question => <label class="field" key={question.id}>
        <span>{question.question || question.header || question.id}</span>
        {question.options?.length && !question.isOther ? <select name={question.id} required defaultValue="" disabled={busy}>
          <option value="" disabled>请选择</option>
          {question.options.map(option => <option key={option.label} value={option.label}>{option.label}{option.description ? ` — ${option.description}` : ''}</option>)}
        </select> : <input required name={question.id} type={question.isSecret ? 'password' : 'text'} disabled={busy}
          autoComplete="off" placeholder={question.options?.map(option => option.label).join(' / ')}/>}
      </label>)}
      <button type="submit" class="primary" disabled={busy || !approval.questions?.length}>提交回答</button>
    </> : <div class="row wrap">
      {Array.isArray(approval.options) && approval.options.length ? approval.options.map(option =>
        typeof option?.optionId === 'string' && option.optionId && <button type="button" key={option.optionId}
          class={option.kind === 'allow_once' ? 'primary' : undefined} disabled={busy}
          onClick={() => answer({ optionId: option.optionId })}>{typeof option.name === 'string' && option.name ? option.name : option.optionId}</button>) : <>
        <button type="button" class="primary" disabled={busy} onClick={() => answer('accept')}>{confirm ? '是' : '仅批准本次'}</button>
        <button type="button" disabled={busy} onClick={() => answer('decline')}>{confirm ? '否' : '拒绝'}</button>
      </>}
    </div>}
  </form>;
}

function AgentPane({ target, selection, epoch, offline, agent }: {
  target: AgentTarget; selection: Selection; epoch: number; offline: boolean; agent?: MeshAdapter;
}) {
  const key = threadKey(target, selection.thread);
  const live = useStore(state => getThreadState(state, key));
  const knownRunning = useStore(state => observedRunning(state, key));
  const demo = useStore(state => state.demo);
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
  const fileInput = useRef<HTMLInputElement>(null);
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

  const listed = useMemo(() => page?.threads.filter(row => (!selection.workspace || row.workspace_id === selection.workspace) &&
    `${row.title} ${row.preview ?? ''}`.toLocaleLowerCase().includes(search.trim().toLocaleLowerCase())),
    [page, selection.workspace, search]);
  const groups = useMemo(() => {
    const rows = new Map<string, NonNullable<typeof listed>>();
    for (const row of listed ?? []) {
      const id = byProject ? row.workspace_id ?? '' : '';
      let group = rows.get(id);
      if (!group) rows.set(id, group = []);
      group.push(row);
    }
    return [...rows];
  }, [listed, byProject]);
  const listedThread = useMemo(() => page?.threads.find(row => row.id === thread), [page, thread]);
  const running = Boolean(thread && knownRunning);
  const steer = running && capabilities.steer === true;
  const restart = steer && (health?.steer_mode ?? agent?.steer_mode) === 'restart';
  const unavailable = offline || (agent?.online ?? health?.online) === false;
  const blocked = Boolean(busy) || unavailable;
  const canControl = running && !blocked && Boolean(live.detail);
  const choose = (next: string) => { setShowChat(true); if (next !== thread) selectCommander({ ...selection, thread: next }); };
  const canAttach = capabilities.media === true && !running && !blocked && !uploading;
  const canSend = !blocked && Boolean(draft.trim()) && (running ? steer && canControl : !uploading && (!thread || Boolean(live.detail)));
  const activeWorkspaceId = thread
    ? (live.detail?.workspace_id || '')
    : (selection.workspace || (workspaces.length === 1 ? workspaces[0].id : ''));
  useEffect(() => {
    const consume = () => {
      const incoming = takeHandoffs(target.node, target.adapter);
      if (!incoming.length) return;
      setShowChat(true);
      setMedia(old => {
        const base = old?.scope === scope ? old.rows : [];
        const merged = [...base, ...incoming.filter(item => !base.some(b => b.media_id === item.media_id))];
        if (merged.length > MAX_MEDIA_COUNT) setMediaError(`每轮最多附带 ${MAX_MEDIA_COUNT} 个文件，超出部分未加入。`);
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
    catch (error) { if (isCurrent()) setDetailError(`未能同步最新会话：${errorText(error)}`); }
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
    if (!name.trim()) { setProjectError('请输入项目名称。'); return; }
    const parent_id = String(values.get('parent') ?? '') || undefined;
    setProjectError('');
    void act('project', async () => {
      const workspace = await createWorkspace(target, { name, parent_id, git_init: values.has('gitInit') });
      if (!workspace?.id) throw new Error('未收到有效的项目回执。');
      if (!isCurrent()) return;
      setWorkspaces(rows => [...rows.filter(row => row.id !== workspace.id), workspace]);
      refreshWorkspaces();
      projectDialog.current?.close();
      selectCommander({ ...selection, workspace: workspace.id, thread: '' });
    }, setProjectError);
  }

  async function addFiles(files: File[]) {
    if (!files.length || !canAttach || lock.current || batch.current?.scope === scope || !isCurrent()) return;
    if (attachments.length + files.length > MAX_MEDIA_COUNT) { setMediaError('每轮最多添加 8 个附件。'); return; }
    if (files.some(file => file.size > MAX_MEDIA_SIZE)) { setMediaError('单个附件不能超过 25 MiB。'); return; }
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
        if (!receipt?.thread_id) throw new Error('未收到有效的发送回执，重试将沿用同一请求编号。');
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

  return <>
    <div class={showChat ? 'commander war-deck chat-open' : 'commander war-deck'} data-chat={showChat ? 'true' : 'false'}>
      <aside class="panel history cmd-index stack">
        <div class={running ? 'cmd-hero is-active' : 'cmd-hero'}><Art family={target.adapter} expression={running ? 'full' : undefined} className="cmd-hero-art"/>
          <div class="cmd-hero-copy"><small>/// ACTIVE CHANNEL</small><strong>{label}</strong><span class="muted">{unavailable ? '代理离线' : '会话与项目'}</span></div></div>
        <div class="field"><label for="commander-workspace">工作区</label>
          <div class="row workspace-tools">
            <select id="commander-workspace" value={selection.workspace} disabled={Boolean(busy)} onChange={event => selectCommander({ ...selection, workspace: event.currentTarget.value, thread: '' })}>
              <option value="">全部 / 默认工作区</option>
              {workspaces.map(workspace => <option key={workspace.id} value={workspace.id}>{workspace.name}</option>)}
            </select>
            {capabilities.workspaces && <button type="button" disabled={blocked} onClick={openProject}>+ 新建项目</button>}
            {activeWorkspaceId && <button type="button" onClick={() => setDiffOpen(true)}>Git 变更</button>}
          </div>
        </div>
        {workspaceError && <Notice error>{workspaceError}</Notice>}
        <div class="thread-group stack">
          <div class="cmd-viewbar row wrap" role="group" aria-label="会话视图">
            <button type="button" aria-pressed={!byProject} onClick={() => setByProject(false)}>最近</button>
            <button type="button" aria-pressed={byProject} onClick={() => setByProject(true)}>按项目</button>
          </div>
          <input type="search" aria-label="筛选会话" placeholder="搜索会话…" value={search}
            onInput={event => setSearch(event.currentTarget.value)}/>
          <div class="row spread history-tools">
            <button type="button" disabled={Boolean(busy)} onClick={() => choose('')} class={!thread ? 'selected' : ''}>新会话</button>
            <RefreshButton onClick={() => setListRefresh(value => value + 1)}><RefreshCw size={13}/>刷新列表</RefreshButton>
          </div>
          {listError ? <Notice error>{listError}</Notice> : !page ? <p class="muted">正在读取会话…</p> : null}
          <div class="thread-list cmd-threads">
            {groups.map(([id, group]) => <div class="thread-rows" key={id}>
              {byProject && <h3>{workspaces.find(workspace => workspace.id === id)?.name || (id ? '其他项目' : '未归档')}</h3>}
              {group.map(row => <button key={row.id} type="button" disabled={Boolean(busy)} aria-current={row.id === thread ? 'true' : undefined} onClick={() => choose(row.id)}>
              <strong>{row.title || '未命名会话'}</strong>
              {row.preview && <small>{row.preview}</small>}
            </button>)}</div>)}
            {listed?.length === 0 && <p class="muted">没有匹配的会话。</p>}
          </div>
          {page?.next_cursor != null && <button type="button" disabled={more} onClick={() => void loadMore()}>{more ? '加载中…' : '加载更多'}</button>}
        </div>
      </aside>
      <section class="panel conversation cmd-chat" aria-label="消息区">
        <header class="row spread conversation-header"><button class="cmd-back" type="button" onClick={() => setShowChat(false)}>‹ 返回</button>
          <h2 class="cmd-chat-title">{live.detail?.title || listedThread?.title || (thread ? '会话详情' : '新会话')}</h2>
          {demo && <span class="badge chat-demo">LIVE DEMO</span>}
          <span class="badge"><i class={running && !unavailable ? 'dot online' : 'dot'}/>{unavailable ? '代理离线' : running ? '运行中' : (health?.online ?? agent?.online) === true ? '在线 · 待命' : '状态未知'}</span>
        </header>
        <div class="cmd-turns" ref={feed} onScroll={event => {
          const box = event.currentTarget;
          pinned.current = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
        }}>
          {detailError && <div class="row wrap"><Notice error>{detailError}</Notice>
            <button type="button" onClick={() => setDetailRefresh(value => value + 1)}>重试读取消息</button>
          </div>}
          {loading && !live.detail && <Notice>正在读取消息…</Notice>}
          {!rows.length && !loading && !detailError && <div class="empty">{thread ? '还没有消息。' : '输入第一条指令，开启会话。'}</div>}
          {rows.map((row, index) => <MessageRow key={key + ':' + index} streaming={running && index === rows.length - 1} role={row.role} text={row.text} target={target} label={label} preview={artifact.open}/>)}
          <Artifacts artifacts={artifacts} node={target.node} preview={artifact.open}/>
          {live.approvals.map(approval => <ApprovalCard key={approval.request_id} approval={approval} busy={blocked} confirm={target.adapter === 'pi-rpc'} answer={decision => void act('approval', async () => {
            await answerApproval(target, thread, approval.request_id, decision);
            dismissApproval(key, approval.request_id, epoch);
          })}/>)}
          {live.error && <Notice error>{live.error}</Notice>}
        </div>
        <div class="cmd-dock"><form class="composer stack" onSubmit={event => { event.preventDefault(); send(); }}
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
          <div class="compose-scroll stack">
          {actionError && <Notice error>{actionError}</Notice>}
          {mediaError && <Notice error>{mediaError}</Notice>}
          <div class="row wrap quick-prompts" role="group" aria-label="快捷短语">
            {quickPrompts.map(prompt => <button key={prompt} type="button" class="pill" disabled={blocked || (running && !steer)}
              onClick={() => setDraft(value => value.trim() ? `${value}${/\s$/.test(value) ? '' : '\n'}${prompt}` : prompt)}>{prompt}</button>)}
          </div>
          <div class="cmd-input-wrap"><div class="cmd-input-mirror" aria-hidden="true">{(draft || ' ') + (draft.endsWith('\n') ? ' ' : '')}</div><textarea rows={1} value={draft} aria-label="输入指令" placeholder={running ? (steer ? '补充本轮指令…' : '当前代理不支持中途引导') : '输入指令…'}
            aria-describedby={restart ? 'steer-restart-hint' : undefined}
            disabled={blocked || (running && !steer)} onInput={event => setDraft(event.currentTarget.value)}
            onPaste={event => {
              if (!canAttach || !event.clipboardData) return;
              const images = Array.from(event.clipboardData.files).filter(file => file.type.startsWith('image/'));
              if (!images.length) return;
              if (!event.clipboardData.getData('text/plain')) event.preventDefault();
              void addFiles(images);
            }}
            onKeyDown={event => { if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.isComposing) { event.preventDefault(); send(); } }}/></div>
          {!!attachments.length && <div class="row wrap" role="group" aria-label="已选附件">
            {attachments.map(row => <button key={row.media_id} type="button" class="pill attachment-pill"
              disabled={Boolean(busy)} title={row.name} aria-label={`移除附件 ${row.name}（${attachmentSize(row.size)}）`}
              onClick={() => setMedia(old => old?.scope === scope ? { scope, rows: old.rows.filter(item => item.media_id !== row.media_id) } : old)}>
              <span>{row.name}</span><small>{attachmentSize(row.size)}</small><span aria-hidden="true">×</span>
            </button>)}
          </div>}
          {modelError && supportsModels && <small class="muted" role="status">未能读取模型列表：{modelError}</small>}
          </div>
          <div class="row spread wrap compose-actions">
            <div class="row wrap composer-tools">
              {capabilities.media && <>
                <input ref={fileInput} type="file" multiple hidden onChange={event => {
                  const files = Array.from(event.currentTarget.files ?? []);
                  event.currentTarget.value = '';
                  void addFiles(files);
                }}/>
                <button type="button" disabled={!canAttach} onClick={() => fileInput.current?.click()}
                  title="也可拖放文件或粘贴图片">{uploading ? '上传中…' : '附件'}</button>
              </>}
              {supportsModels && catalog && <>
                <select aria-label="模型" value={model} disabled={blocked || running} onChange={event => {
                  const next = event.currentTarget.value;
                  const nextEfforts = catalog.models.find(row => row.id === (next || catalog.default_model))?.efforts;
                  setModelChoice({ model: next, effort: nextEfforts?.includes(effort) ? effort : '' });
                }}>
                  <option value="">默认模型</option>
                  {catalog.models.map(row => <option key={row.id} value={row.id}>{row.label}</option>)}
                </select>
                <select aria-label="思考力度" value={effort} disabled={blocked || running || !efforts.length}
                  onChange={event => setModelChoice({ model, effort: event.currentTarget.value })}>
                  <option value="">默认力度</option>
                  {efforts.map(level => <option key={level} value={level}>{level}</option>)}
                </select>
              </>}
            </div>
            <div class="row wrap">
              {running && <button type="button" disabled={!canControl} onClick={() => {
                if (canControl && isCurrent()) void act('stop', async () => {
                  await controlSelectedTurn(target, thread, 'stop');
                  await syncAfterControl();
                });
              }}><StopIcon/>停止</button>}
              <button type="submit" class="primary" disabled={!canSend}><SendIcon/>{busy === 'send' || busy === 'steer' ? '发送中…' : running ? '中途引导' : '发送'}</button>
            </div>
          </div>
          {restart ? <small id="steer-restart-hint">将中止本轮并携上下文续发</small> : <small>Ctrl / ⌘ + Enter 发送</small>}
        </form></div>
      </section>
    </div>
    <dialog ref={projectDialog} class="project-dialog" aria-labelledby="new-project-title"
      onCancel={event => { if (lock.current) event.preventDefault(); }}>
      <form ref={projectForm} class="stack" onSubmit={event => {
        event.preventDefault();
        newProject(event.currentTarget);
      }}>
        <h2 id="new-project-title">新建项目</h2>
        <label class="field"><span>项目名称</span><input name="name" autoFocus required disabled={Boolean(busy)}/></label>
        <label class="field"><span>父工作区（可选）</span>
          <select name="parent" disabled={Boolean(busy)}>
            <option value="">由节点选择默认父工作区</option>
            {workspaces.map(row => <option key={row.id} value={row.id}>{row.name}</option>)}
          </select>
        </label>
        <label class="row toggle-label"><input type="checkbox" name="gitInit" disabled={Boolean(busy)}/>初始化 Git 仓库</label>
        {projectError && <Notice error>{projectError}</Notice>}
        <div class="row wrap">
          <button type="button" disabled={Boolean(busy)} onClick={() => projectDialog.current?.close()}>取消</button>
          <button type="submit" class="primary" disabled={blocked}>{busy === 'project' ? '创建中…' : '创建项目'}</button>
        </div>
      </form>
    </dialog>
    {diffOpen && activeWorkspaceId && <Suspense fallback={null}>
      <GitDiffModal target={target} workspaceId={activeWorkspaceId}
        workspaceName={workspaces.find(w => w.id === activeWorkspaceId)?.name} close={() => setDiffOpen(false)}/>
    </Suspense>}
    {artifact.modal}
  </>;
}

export default function CommanderView() {
  const nodes = useStore(state => state.nodes);
  const selection = useStore(state => state.selection);
  const epoch = useStore(state => state.epoch);
  const online = useStore(state => telemetry(state).online);
  const running = useStore(state => telemetry(state).running);
  const pending = useStore(state => state.pendingApprovals);
  const node = nodes.find(row => row.id === selection.node);
  const adapter = selection.adapter;
  const target = useMemo(() => adapter ? { node: selection.node, adapter } : undefined, [selection.node, adapter]);
  const agent = node?.adapters.find(entry => entry.id === adapter);
  const roster = nodes.filter(row => row.adapters.length);
  return <section class="page commander-page stack">
    <header class="war-banner">
      {adapter && <Art family={adapter} className="war-banner-art"/>}
      <div class="war-banner-copy"><small>/// COMMANDER</small><h2>作战总指挥</h2></div>
      <div class="war-kpis">{([[online, '在线节点'], [running, '已观测运行'], [pending, '待审批']] as const).map(([value, label]) =>
        <span key={label} class={label === '待审批' && value > 0 ? 'is-hot' : undefined}><small>{label}</small><SegDigits value={value}/></span>)}</div>
    </header>
    <div class="switches stack">
      {!!roster.length && <div class="switch-row"><span class="eyebrow">节点</span><div class="switch-scroll">
        <SegmentedSwitch kind="host" label="节点" active={Math.max(0,roster.indexOf(node!))} count={roster.length}>
        {roster.map(row => <button key={row.id} type="button" data-online={nodeIsOnline(row)} aria-pressed={row.id === node?.id}
          onClick={() => {
            if (row.id === node?.id) return;
            const next = row.adapters.find(entry => entry.id === adapter && entry.online !== false)
              ?? row.adapters.find(entry => entry.online !== false) ?? row.adapters[0];
            selectCommander({ node: row.id, adapter: next.id, workspace: '', thread: '' });
          }}>
          <i class={nodeIsOnline(row) ? 'dot online' : 'dot'}/>{row.name}
        </button>)}
      </SegmentedSwitch></div></div>}
      {node && <div class="switch-row"><span class="eyebrow">代理</span><div class="switch-scroll">
        <SegmentedSwitch kind="engine" label="代理" accent={spriteFamily(adapter)[1]} active={Math.max(0,node.adapters.findIndex(entry => entry.id === adapter))} count={node.adapters.length}>
        {node.adapters.map(({ id, online, display_name }) => <button key={id} type="button" aria-pressed={id === adapter} onClick={() => { if (id !== adapter) selectCommander({ ...selection, adapter: id, workspace: '', thread: '' }); }}><AgentIcon id={id}/>{agentDisplay(id, display_name)}{online === false ? ' · 离线' : ''}</button>)}
      </SegmentedSwitch></div></div>}
    </div>
    {node && target ? <AgentPane key={JSON.stringify([node.id, adapter, epoch])} target={target} selection={selection} epoch={epoch} offline={node.online === false} agent={agent}/>
      : <div class="empty panel">请先在 <a href="#topology">拓扑大屏</a> 中配对至少一个启用代理的节点。</div>}
  </section>;
}
