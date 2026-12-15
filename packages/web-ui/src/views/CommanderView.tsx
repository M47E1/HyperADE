import { useEffect, useMemo, useRef, useState } from 'preact/hooks';
import { answerApproval, controlTurn, errorText, readAgent, readThread, readThreads, readWorkspaces, startTurn } from '../api';
import { AgentIcon, SendIcon, StopIcon } from '../icons';
import { agentLabel, beginWrite, dismissApproval, getState, getThreadState, saveDetail, saveReceipt, selectCommander, threadKey, useStore } from '../state';
import type { LiveThread, Selection } from '../state';
import type { AgentHealth, AgentTarget, Approval, ApprovalDecision, MeshAdapter, Message, ThreadsPage, Workspace } from '../types';
import { Notice, PageHeading } from '../ui';
import { Artifacts, Markdown, useArtifactPreview } from './Markdown';

const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
const sameSelection = (a: Selection, b: Selection) => a.node === b.node && a.adapter === b.adapter && a.thread === b.thread && a.workspace === b.workspace;

function visibleMessages(live: LiveThread): Message[] {
  const rows = [...(live.detail?.messages ?? [])];
  let lastUser = rows.length - 1;
  while (lastUser >= 0 && rows[lastUser].role !== 'user') lastUser--;
  const needsPrompt = Boolean(live.prompt && live.prompt !== rows[lastUser]?.text);
  if (needsPrompt && live.prompt) rows.push({ role: 'user', text: live.prompt });
  let from = needsPrompt ? rows.length : lastUser + 1;
  for (const message of live.messages) {
    const index = rows.findIndex((row, i) => i >= from && row.role === 'assistant' && (row.id === message.id ||
      (row.text && (row.text.startsWith(message.text) || message.text.startsWith(row.text)))));
    if (index < 0) { rows.push({ ...message, role: 'assistant' }); from = rows.length; }
    else {
      if (message.text.length > rows[index].text.length) rows[index] = { ...rows[index], text: message.text };
      from = index + 1;
    }
  }
  return rows;
}

function ApprovalCard({ approval, busy, answer }: { approval: Approval; busy: boolean; answer: (decision: ApprovalDecision) => void }) {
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
      <button type="button" class="primary" disabled={busy} onClick={() => answer('accept')}>仅批准本次</button>
      <button type="button" disabled={busy} onClick={() => answer('decline')}>拒绝</button>
    </div>}
  </form>;
}

function AgentPane({ target, selection, epoch, offline, agent }: {
  target: AgentTarget; selection: Selection; epoch: number; offline: boolean; agent?: MeshAdapter;
}) {
  const key = threadKey(target, selection.thread);
  const live = useStore(state => getThreadState(state, key));
  const connection = useStore(state => state.connection);
  const [page, setPage] = useState<ThreadsPage>();
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [health, setHealth] = useState<AgentHealth>();
  const [listError, setListError] = useState('');
  const [workspaceError, setWorkspaceError] = useState('');
  const [detailError, setDetailError] = useState('');
  const [actionError, setActionError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(false);
  const [more, setMore] = useState(false);
  const [draft, setDraft] = useState('');
  const [busy, setBusy] = useState('');
  const lock = useRef(false);
  const moreRead = useRef<AbortController>();
  const retryId = useRef<{ context: string; id: string }>();
  const feed = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const artifact = useArtifactPreview(target.node);
  const rows = useMemo(() => visibleMessages(live), [live]);
  const thread = selection.thread;

  useEffect(() => {
    const abort = new AbortController();
    const signal = abort.signal;
    setWorkspaceError('');
    void readWorkspaces(target, signal).then(value => { if (!signal.aborted) setWorkspaces(value); })
      .catch(error => { if (!signal.aborted) setWorkspaceError(errorText(error)); });
    void readAgent(target, signal).then(value => { if (!signal.aborted) setHealth(value); }).catch(() => {});
    return () => { abort.abort(); moreRead.current?.abort(); };
  }, [refresh, connection === 'live']);

  useEffect(() => {
    const abort = new AbortController();
    const signal = abort.signal;
    setListError('');
    void readThreads(target, signal).then(value => { if (!signal.aborted) setPage(value); })
      .catch(error => { if (!signal.aborted) setListError(errorText(error)); });
    return () => { abort.abort(); moreRead.current?.abort(); };
  }, [refresh, connection === 'live', live.revision]);

  useEffect(() => {
    pinned.current = true;
    setActionError('');
    setDraft('');
    retryId.current = undefined;
  }, [thread, selection.workspace]);

  useEffect(() => {
    setDetailError('');
    if (!thread) { setLoading(false); return; }
    const abort = new AbortController();
    const signal = abort.signal;
    const since = getThreadState(getState(), key).seq;
    setLoading(true);
    void readThread(target, thread, signal).then(detail => {
      if (!signal.aborted) saveDetail(key, detail, since, epoch);
    }).catch(error => { if (!signal.aborted) setDetailError(errorText(error)); })
      .finally(() => { if (!signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [key, live.revision, refresh, connection === 'live']);

  useEffect(() => { if (pinned.current && feed.current) feed.current.scrollTop = feed.current.scrollHeight; }, [rows, live.approvals]);

  async function loadMore() {
    if (page?.next_cursor == null || more) return;
    const abort = new AbortController();
    moreRead.current = abort;
    setMore(true);
    try {
      const result = await readThreads(target, abort.signal, page.next_cursor);
      if (!abort.signal.aborted) setPage({ ...result, threads: [...page.threads, ...result.threads.filter(row => !page.threads.some(old => old.id === row.id))] });
    } catch (error) { if (!abort.signal.aborted) setListError(errorText(error)); }
    finally { setMore(false); }
  }

  async function act(kind: string, operation: () => Promise<void>) {
    if (lock.current) return;
    lock.current = true;
    setBusy(kind);
    setActionError('');
    let end: (() => void) | undefined;
    try { end = beginWrite(epoch); await operation(); }
    catch (error) { if (sameSelection(getState().selection, selection)) setActionError(errorText(error)); }
    finally { end?.(); lock.current = false; setBusy(''); }
  }

  const listed = page?.threads.filter(row => !selection.workspace || row.workspace_id === selection.workspace);
  const listedThread = page?.threads.find(row => row.id === thread);
  const running = Boolean(thread && (live.running ?? listedThread?.running));
  const steer = running && (health?.capabilities?.steer ?? agent?.capabilities?.steer ?? target.adapter === 'codex');
  const unavailable = offline || (agent?.online ?? health?.online) === false;
  const blocked = Boolean(busy) || unavailable;
  const choose = (next: string) => { if (next !== thread) selectCommander({ ...selection, thread: next }); };

  function send() {
    if (blocked || !draft.trim() || (running && !steer) || (thread && !live.detail && !running)) return;
    const prompt = draft;
    pinned.current = true;
    void act(running ? 'steer' : 'send', async () => {
      if (running) {
        await controlTurn(target, thread, 'steer', prompt);
      } else {
        const context = JSON.stringify([selection, prompt]);
        if (retryId.current?.context !== context) retryId.current = { context, id: newId() };
        const request = retryId.current.id;
        let since = -1;
        for (const row of getState().threads.values()) since = Math.max(since, row.seq);
        const receipt = await startTurn(target, { prompt, thread_id: thread || undefined,
          workspace_id: (thread ? live.detail?.workspace_id : selection.workspace) || undefined, request_id: request });
        if (!receipt?.thread_id) throw new Error('未收到有效的发送回执，重试将沿用同一请求编号。');
        if (getState().epoch !== epoch) return;
        const id = saveReceipt(target, receipt, prompt, request, since);
        if (sameSelection(getState().selection, selection)) choose(id);
      }
      if (sameSelection(getState().selection, selection)) { retryId.current = undefined; setDraft(''); }
    });
  }

  return <>
    <div class="commander-layout">
      <aside class="panel history stack">
        <label class="field"><span>工作区</span>
          <select value={selection.workspace} disabled={Boolean(busy)} onChange={event => selectCommander({ ...selection, workspace: event.currentTarget.value, thread: '' })}>
            <option value="">全部 / 默认工作区</option>
            {workspaces.map(workspace => <option key={workspace.id} value={workspace.id}>{workspace.name}</option>)}
          </select>
        </label>
        {workspaceError && <Notice error>{workspaceError}</Notice>}
        <details open class="thread-group">
          <summary>会话</summary>
          <div class="row spread history-tools">
            <button type="button" disabled={Boolean(busy)} onClick={() => choose('')} class={!thread ? 'selected' : ''}>新会话</button>
            <button type="button" onClick={() => setRefresh(value => value + 1)}>刷新</button>
          </div>
          {listError ? <Notice error>{listError}</Notice> : !page ? <p class="muted">正在读取会话…</p> : null}
          <div class="thread-list">
            {listed?.map(row => <button key={row.id} type="button" disabled={Boolean(busy)} aria-current={row.id === thread ? 'true' : undefined} onClick={() => choose(row.id)}>
              <strong>{row.title || '未命名会话'}</strong>
              {row.preview && <small>{row.preview}</small>}
            </button>)}
            {listed?.length === 0 && <p class="muted">这个工作区还没有会话。</p>}
          </div>
          {page?.next_cursor != null && <button type="button" disabled={more} onClick={() => void loadMore()}>{more ? '加载中…' : '加载更多'}</button>}
        </details>
      </aside>
      <section class="panel conversation" aria-label="消息区">
        <header class="row spread conversation-header"><h2>{live.detail?.title || listedThread?.title || (thread ? '会话详情' : '新会话')}</h2>
          <span class="badge"><i class={running && !unavailable ? 'dot online' : 'dot'}/>{unavailable ? '代理离线' : running ? '运行中' : '待命'}</span>
        </header>
        <div class="feed stack" ref={feed} onScroll={event => {
          const box = event.currentTarget;
          pinned.current = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
        }}>
          {detailError && <Notice error>{detailError}</Notice>}
          {loading && !live.detail && <Notice>正在读取消息…</Notice>}
          {!rows.length && !loading && !detailError && <div class="empty">{thread ? '还没有消息。' : '输入第一条指令，开启会话。'}</div>}
          {rows.map((row, index) => <article class={`message ${row.role === 'user' ? 'user-message' : ''}`} key={index}>
            <span class="message-author">{row.role === 'user' ? '你' : row.role === 'system' ? '系统' : agentLabel[target.adapter]}</span>
            {row.role === 'assistant' ? <Markdown text={row.text} node={target.node} preview={artifact.open}/> : <div class="prose-line">{row.text}</div>}
          </article>)}
          <Artifacts artifacts={[...new Map([...(live.detail?.artifacts ?? []), ...live.artifacts].map(row => [row.url, row])).values()]} node={target.node} preview={artifact.open}/>
          {live.approvals.map(approval => <ApprovalCard key={approval.request_id} approval={approval} busy={blocked} answer={decision => void act('approval', async () => {
            await answerApproval(target, thread, approval.request_id, decision);
            dismissApproval(key, approval.request_id, epoch);
          })}/>)}
          {live.error && <Notice error>{live.error}</Notice>}
        </div>
        <form class="composer stack" onSubmit={event => { event.preventDefault(); send(); }}>
          {actionError && <Notice error>{actionError}</Notice>}
          <textarea rows={3} value={draft} aria-label="输入指令" placeholder={running ? (steer ? '补充本轮指令…' : '当前代理不支持中途引导') : '输入指令…'}
            disabled={blocked || (running && !steer)} onInput={event => setDraft(event.currentTarget.value)}
            onKeyDown={event => { if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.isComposing) { event.preventDefault(); send(); } }}/>
          <div class="row spread wrap"><small class="muted">Ctrl / ⌘ + Enter 发送</small>
            <div class="row wrap">
              {running && <button type="button" disabled={blocked} onClick={() => void act('stop', () => controlTurn(target, thread, 'stop'))}><StopIcon/>停止</button>}
              <button type="submit" class="primary" disabled={blocked || !draft.trim() || (running && !steer) || Boolean(thread && !live.detail && !running)}><SendIcon/>{busy === 'send' || busy === 'steer' ? '发送中…' : running ? '中途引导' : '发送'}</button>
            </div>
          </div>
        </form>
      </section>
    </div>
    {artifact.modal}
  </>;
}

export default function CommanderView() {
  const nodes = useStore(state => state.nodes);
  const selection = useStore(state => state.selection);
  const epoch = useStore(state => state.epoch);
  const node = nodes.find(row => row.id === selection.node);
  const adapter = selection.adapter;
  const agent = node?.adapters.find(entry => entry.id === adapter);
  return <section class="page stack">
    <PageHeading index="01 · COMMANDER" title="指挥台">在同一个会话面板里切换节点与代理，查看实时回复和审批。</PageHeading>
    <div class="panel switches stack">
      <div class="row wrap" role="group" aria-label="节点"><span class="muted group-label">节点</span>
        {nodes.filter(row => row.adapters.length).map(row => <button key={row.id} type="button" class="pill" aria-pressed={row.id === node?.id}
          onClick={() => {
            if (row.id === node?.id) return;
            const next = row.adapters.find(entry => entry.id === adapter && entry.online !== false)
              ?? row.adapters.find(entry => entry.online !== false) ?? row.adapters[0];
            selectCommander({ node: row.id, adapter: next.id, workspace: '', thread: '' });
          }}>
          <i class={row.online ? 'dot online' : 'dot'}/>{row.name}
        </button>)}
        {!node && <span class="muted">还没有可用的代理节点。</span>}
      </div>
      {node && <div class="row wrap" role="group" aria-label="代理"><span class="muted group-label">代理</span>
        {node.adapters.map(({ id, online }) => <button key={id} type="button" class="pill" aria-pressed={id === adapter} onClick={() => { if (id !== adapter) selectCommander({ ...selection, adapter: id, workspace: '', thread: '' }); }}><AgentIcon id={id}/>{agentLabel[id]}{online === false ? ' · 离线' : ''}</button>)}
      </div>}
    </div>
    {node && adapter ? <AgentPane key={JSON.stringify([node.id, adapter, epoch])} target={{ node: node.id, adapter }} selection={selection} epoch={epoch} offline={node.online === false} agent={agent}/>
      : <div class="empty panel">请先在 <a href="#mesh">节点组网</a> 中配对至少一个启用代理的节点。</div>}
  </section>;
}
