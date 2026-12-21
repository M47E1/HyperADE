import { lazy, Suspense } from 'preact/compat';
import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { isMobileClient, pushTarget } from '../App';
import { ApiError, errorText, watchEvents } from '../api';
import { t } from '../i18n';
import { readSession, saveSession } from '../draftStore';
import {
  addSeat, archiveRoom, createRoom, createTask, deleteRoom, isPromptOnly, listChronicle, listMessages, listRooms, pageSize,
  pauseRoom, readRoom, removeSeat, resumeRoom, roomFilters, sendMessage, tiers, updateSeat,
  type ChronicleEvent, type ChroniclePage, type MessagePage, type Room, type RoomDetail, type RoomFilter, type RoomMessage,
  type RoomSeat, type RoomSnapshot, type RoomTask, type Tier,
} from '../roomApi';
import { beginWrite, getState, markRoomsUnavailable, selectCommander, useStore } from '../state';
import { Notice } from '../uiCore';
import './room.css';

const RoomCreateModal = lazy(() => import('./RoomCreateModal'));
const AddSeatForm = lazy(() => import('./RoomCreateModal').then(m => ({ default: m.AddSeatForm })));
const RoomMap = lazy(() => import('./RoomMap'));
const RoomChronicle = lazy(() => import('./RoomChronicle'));
const panes = ['feed', 'map', 'chronicle'] as const;

function useSaved<T>(key: string, initial: T) {
  const [value, set] = useState(() => readSession<T>(key) ?? initial);
  return [value, (next: T) => {
    saveSession(key, next === initial ? undefined : next);
    set(next);
  }] as const;
}

type Actions = { disabled: boolean; write: (operation: () => Promise<unknown>, handled?: (err: unknown) => boolean) => Promise<boolean> };
type Feed = { messages: RoomMessage[]; more: boolean };
type Chronicle = { events?: ChronicleEvent[]; before?: string | number; loading: boolean };
type RoomAccess = { epoch: number; recovery: number; onForbidden?: typeof markRoomsUnavailable };

export function mergeMessages(previous: RoomMessage[], incoming: RoomMessage[]) {
  const byId = new Map(previous.map(row => [row.id, row]));
  for (const row of incoming) byId.set(row.id, row);
  return [...byId.values()].sort((a, b) => a.id - b.id);
}

export function mergePage(previous: Feed, page: MessagePage, older = false): Feed {
  const rows = mergeMessages([], page.messages);
  const more = !!rows.length && (page.has_more ?? rows.length === pageSize);
  if (older) return { messages: mergeMessages(previous.messages, rows), more };
  // Never silently splice across a gap after a long disconnect. Page back from the new head instead.
  if (!previous.messages.length || !rows.length || (rows[0].id > previous.messages.at(-1)!.id && more)) {
    return { messages: rows, more };
  }
  return {
    messages: mergeMessages(previous.messages, rows),
    more: previous.messages[0].id < rows[0].id ? previous.more : more,
  };
}

function mergeChronicle(previous: Chronicle, data: ChroniclePage, older: boolean): Chronicle {
  const { events, has_more, next_before, next_cursor } = data;
  const last = events.at(-1);
  const cursor = next_before ?? next_cursor ??
    (has_more ? last?.ts ?? last?.created_at ?? last?.updated_at ?? last?.id : undefined);
  const blank = typeof cursor === 'string' && !cursor.trim();
  const before = has_more === false || blank || (older && cursor === previous.before) ? undefined : cursor;
  const page = { events, before, loading: false };
  if (!previous.events?.length || (!older && before === undefined)) return page;

  // Keep loaded history across overlapping head refreshes, but do not splice across a gap.
  const [head, tail] = older ? [previous.events, events] : [events, previous.events];
  const key = (e: ChronicleEvent) => JSON.stringify([e.type ?? e.kind, e.id ?? e.event_id ?? e]);
  const seen = new Set(head.map(key));
  const extra = tail.filter(e => !seen.has(key(e)));
  if (!older && (!extra.length || extra.length === tail.length)) return page;
  return { events: head.concat(extra), before: older ? before : previous.before, loading: false };
}

export const isBlindPhase = (phase: Room['phase']) => phase === 'blind_collect';
export const seatSnapshots = (seat: RoomSeat, snapshots: RoomSnapshot[]) =>
  snapshots.filter(row => row.room_id === seat.room_id && row.seat_id === seat.id);

export function mentionOptions(seats: RoomSeat[], beforeCaret: string) {
  const match = /(?:^|[^\w@-])@([a-z0-9-]*)$/i.exec(beforeCaret);
  if (!match) return [];
  const query = match[1].toLowerCase();
  return seats.filter(seat => seat.status !== 'removed' && seat.status !== 'dormant' && seat.nickname.startsWith(query));
}

function nickname(seats: RoomSeat[], id: string) {
  const seat = seats.find(row => row.id === id);
  return seat ? '@' + seat.nickname : id;
}

export function watchRoom(id: string, refresh: () => void) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  function schedule() {
    timer ??= setTimeout(() => { timer = undefined; refresh(); }, 60);
  }
  // The shell only forwards Drop frames to deferred listeners. Scope this stream to the selected room's lifetime.
  const close = watchEvents(({ type, payload }) => {
    if ((type === 'room.updated' || type === 'room.paused') && payload.room_id === id) schedule();
  }, () => {}, async () => { schedule(); }, getState().mesh?.event_cursor);
  return () => { clearTimeout(timer); close(); };
}

async function roomRead<T>(controller: AbortController, request: (signal: AbortSignal) => Promise<T>,
  { epoch, recovery, onForbidden = markRoomsUnavailable }: RoomAccess = getState()) {
  try {
    return await request(controller.signal);
  } catch (err) {
    if (!controller.signal.aborted && err instanceof ApiError && err.status === 403 && !canWriteRooms(getState())) {
      controller.abort();
      onForbidden(epoch, recovery);
    }
    throw err;
  }
}

export function observeRoom(id: string, receive: (detail: RoomDetail, page: MessagePage) => void,
  fail: (err: unknown) => void, access?: RoomAccess) {
  const controller = new AbortController();
  const { signal } = controller;
  const messages = (before?: number) => roomRead(controller, s => listMessages(id, before, s), access);
  let loading = false, queued = false;
  // A busy stream must not keep cancelling a slow snapshot. Fold all updates during one read into one follow-up.
  async function refresh() {
    if (signal.aborted) return;
    if (loading) { queued = true; return; }
    loading = true;
    do {
      queued = false;
      try {
        const [detail, page] = await Promise.all([roomRead(controller, s => readRoom(id, s), access), messages()]);
        if (!signal.aborted) receive(detail, page);
      } catch (err) { if (!signal.aborted) fail(err); }
    } while (queued && !signal.aborted);
    loading = false;
  }
  // A forbidden read (including pagination) stops the stream, queued refresh and sibling reads together.
  signal.addEventListener('abort', watchRoom(id, refresh), { once: true });
  return { refresh, messages, signal, stop() { controller.abort(); } };
}

function RoomHeader({ room, disabled, write, leave, onRoom }: Actions & {
  room: Room; leave: () => void; onRoom: (room: Room) => void;
}) {
  const [reset, setReset] = useState(true);
  const { id, title, epoch, status, phase } = room;
  return <header class="panel stack">
    <div class="row wrap spread">
      <div><h2>{title}</h2><small class="muted">{t('roomId', { id })}</small></div>
      <div class="row wrap">
        <span class="room-badge">{t(`roomMode_${room.mode}`)}</span>
        <span class="room-badge" data-state={status}>{t(`roomStatus_${status}`)}</span>
        <span class="room-count">{t('roomTurns', { used: room.unassisted_turns, max: room.max_turns })}</span>
      </div>
    </div>
    {isBlindPhase(phase) && <p class="room-banner" role="status">{t('roomBlind')}</p>}
    {phase === 'synthesizing' && <p class="room-banner" role="status">{t('roomSynthesis')}</p>}
    <div class="row wrap">
      {status === 'active' && <button disabled={disabled} onClick={() => void write(async () => onRoom((await pauseRoom(id, epoch)).room))}>{t('roomPause')}</button>}
      {status === 'paused' && <>
        <button class="primary" disabled={disabled} onClick={() => void write(async () => onRoom((await resumeRoom(id, epoch, reset)).room))}>{t('roomResume')}</button>
        <label class="row"><input type="checkbox" disabled={disabled} checked={reset}
          onChange={e => setReset(e.currentTarget.checked)}/>{t('roomReset')}</label>
      </>}
      {status !== 'archived' && <button disabled={disabled} onClick={() => {
        if (window.confirm(t('roomArchiveConfirm', { title }))) void write(async () => { await archiveRoom(id); leave(); });
      }}>{t('roomArchive')}</button>}
      <button class="room-danger" disabled={disabled} onClick={() => {
        if (window.confirm(t('roomDeleteConfirm', { title }))) void write(async () => { await deleteRoom(id); leave(); });
      }}>{t('roomDelete')}</button>
    </div>
  </header>;
}

function SeatCard({ seat, snapshots, disabled, write }: Actions & { seat: RoomSeat; snapshots: RoomSnapshot[] }) {
  const [rebinding, setRebinding] = useState(false);
  const { node_id: node, adapter_id: adapter, room_id: id, thread_id: thread, workspace_id: workspace,
    nickname: name, permission_tier: tier, status, worktree_branch: branch } = seat;
  const canGrant = (s: ReturnType<typeof getState>) => canWriteRooms(s) && s.mesh?.self?.id === node;
  const local = useStore(canGrant);
  const present = useStore(s => s.nodes.some(n => n.id === node && n.adapters.some(a => a.id === adapter)));
  const checkout = seat.worktree_workspace_id;
  const canDiff = present && typeof checkout === 'string' && !!checkout.trim() && checkout !== workspace;
  const hash = thread && '#commander?' + new URLSearchParams({ node, adapter, thread });
  const asleep = status === 'dormant';
  const afreshDisabled = disabled || asleep || status === 'busy' || status === 'waiting';
  const change = (fields: Parameters<typeof updateSeat>[2]) =>
    write(() => updateSeat(id, seat.id, { ...fields, expected_seat_epoch: seat.epoch }));

  return <article class="room-tile stack">
    <div class="row wrap">
      <strong>@{name}</strong>
      <span class="room-badge" data-state={status}>{t(`roomSeat_${status}`)}</span>
      <span class="room-badge" data-state={tier}>{t(`roomTier_${tier}`)}</span>
    </div>
    {isPromptOnly(tier) && <p class="room-banner" role="status">{t('roomPromptOnlyWarning')}</p>}
    <small class="muted">{node} / {adapter} · {workspace}</small>
    <div class="row wrap">
      <code>{branch ?? t('roomNA')}</code>
      {seat.worktree_task_id && <button disabled={!canDiff} onClick={() => {
        if (!canDiff) return;
        // Commander gives a thread's workspace precedence over the selected checkout.
        selectCommander({ node, adapter, thread: '', workspace: checkout, intent: 'diff' });
        location.hash = '#commander';
      }}>{t('roomDiff')}</button>}
      {hash && present && pushTarget(hash) ? <a class="room-link" href={hash}>{t('roomCommander')}</a> :
        <button disabled={!present || !thread} onClick={() => {
          if (!thread) return;
          selectCommander({ node, adapter, thread, workspace, intent: 'chat' });
          location.hash = '#commander';
        }}>{t('roomCommander')}</button>}
    </div>
    {snapshots.map(row => <section class="room-preview" key={row.stream_key}>
      <small>{t('roomOutput')}{(row.truncated || row.meta?.truncated) && ' · ' + t('roomTruncated')}</small>
      <pre tabIndex={0}>{row.text_buf}</pre>
    </section>)}
    {status !== 'removed' && <div class="row wrap">
      <select aria-label={t('roomSeatTier', { name })} value={tier} disabled={disabled}
        onChange={e => {
          const next = e.currentTarget.value as Tier;
          e.currentTarget.value = tier;
          if (next !== 'full_access' || (canGrant(getState()) && window.confirm(t('roomFullConfirm', { name })))) {
            void change({ permission_tier: next });
          }
        }}>
        {tiers.map(value => <option key={value} value={value} disabled={!local && value === 'full_access'}>
          {t(`roomTier_${value}`)}
        </option>)}
      </select>
      <button disabled={disabled} onClick={() => void change({ action: asleep ? 'wake' : 'dormant' })}>
        {t(asleep ? 'roomWake' : 'roomSleep')}
      </button>
      <button disabled={disabled || asleep} onClick={() => void change({ action: 'stop', pause_room: false })}>
        {t('roomStop')}
      </button>
      <button disabled={afreshDisabled} onClick={() => {
        if (!afreshDisabled && window.confirm(t('roomAfreshConfirm', { name }))) void change({ action: 'afresh' });
      }}>{t('roomAfresh')}</button>
      <button disabled={disabled} aria-expanded={rebinding} onClick={() => setRebinding(!rebinding)}>
        {t('roomRebind')}
      </button>
      <button class="room-danger" disabled={disabled} onClick={() => {
        if (window.confirm(t('roomRemoveConfirm', { name }))) void write(() => removeSeat(id, seat.id));
      }}>{t('remove')}</button>
    </div>}
    {rebinding && status !== 'removed' && <Suspense fallback={<Notice>{t('readingData')}</Notice>}>
      <AddSeatForm key={seat.epoch} rebind={seat} disabled={disabled} close={() => setRebinding(false)}
        submit={async ({ node_id, adapter_id, workspace_id, permission_tier }) => {
          if (await change({ action: 'rebind', node_id, adapter_id, workspace_id, permission_tier })) setRebinding(false);
        }}/>
    </Suspense>}
  </article>;
}

function Seats({ detail, disabled, write }: Actions & { detail: RoomDetail }) {
  const [adding, setAdding] = useState(false);
  const { room, seats, active_snapshots } = detail;
  const add = <button class={seats.length ? undefined : 'primary'} disabled={disabled}
    onClick={() => setAdding(true)}>{t('roomAddSeat')}</button>;
  return <details class="panel room-fold" open>
    <summary>{t('roomSeats')} <span class="room-count">{seats.length}</span></summary>
    <div class="stack">
      {seats.map(seat => <SeatCard key={seat.id} seat={seat} snapshots={seatSnapshots(seat, active_snapshots)}
        disabled={disabled} write={write}/>)}
      {adding ? <Suspense fallback={<Notice>{t('readingData')}</Notice>}>
        <AddSeatForm disabled={disabled} close={() => setAdding(false)} submit={async seat => {
          if (await write(() => addSeat(room.id, seat))) setAdding(false);
        }}/>
      </Suspense> : seats.length ? add : <div class="room-tile room-start stack">
        <strong>{t('roomGetStarted')}</strong>
        <ol>
          <li>{t('roomFirstSeat')}</li>
          <li>{t('roomFirstTask')}</li>
        </ol>
        {add}
      </div>}
    </div>
  </details>;
}

const emptyTask = { adding: false, title: '', description: '', kind: 'work' as RoomTask['kind'], needs: [] as string[] };

function Tasks({ detail, disabled, write }: Actions & { detail: RoomDetail }) {
  const { room, tasks, seats } = detail;
  const [form, setForm] = useSaved('task:' + room.id, emptyTask);
  return <details class="panel room-fold" open>
    <summary>{t('roomTasks')} <span class="room-count">{tasks.filter(row => row.status === 'done').length} / {tasks.length}</span></summary>
    <div class="stack">
      {(['doing', 'need', 'open', 'done', 'cancelled'] as const).map(status =>
        tasks.filter(task => task.status === status).map(task =>
          <article class="room-tile stack" key={task.id}>
            <div class="row wrap">
              <span class="room-badge" data-state={status}>{t(`roomTask_${status}`)}</span>
              <span class="room-badge">{t(`roomKind_${task.kind}`)}</span>
              <strong>{task.title}</strong>
            </div>
            {task.description && <p>{task.description}</p>}
            <small class="muted">{task.owner_seat_id ? nickname(seats, task.owner_seat_id) : t('roomUnassigned')}</small>
            {!!task.needs.length && <p>{t('roomNeeds')}: {task.needs.map(id => tasks.find(row => row.id === id)?.title ?? id).join(' · ')}</p>}
            {task.result_summary && <p class="room-copy">{task.result_summary}</p>}
          </article>))}
      {!tasks.length && <p class="muted">{t('roomNoTasks')}</p>}
      {form.adding ? <form onSubmit={async e => {
        e.preventDefault();
        const title = form.title.trim();
        if (title && await write(() => createTask(room.id, {
          title, description: form.description, kind: form.kind, needs: form.needs,
        }))) setForm(emptyTask);
      }}>
        <fieldset class="room-form stack" disabled={disabled}>
          <label class="field"><span>{t('roomTaskTitle')}</span>
            <input name="title" required pattern=".*\S.*" maxLength={200} value={form.title}
              onInput={e => setForm({ ...form, title: e.currentTarget.value })}/>
          </label>
          <label class="field"><span>{t('roomDescription')}</span><textarea name="description" rows={2} value={form.description}
            onInput={e => setForm({ ...form, description: e.currentTarget.value })}/></label>
          <label class="field"><span>{t('roomTaskKind')}</span>
            <select name="kind" value={form.kind} onChange={e => setForm({ ...form, kind: e.currentTarget.value as RoomTask['kind'] })}>
              <option value="work">{t('roomKind_work')}</option>
              <option value="review">{t('roomKind_review')}</option>
            </select>
          </label>
          {!!tasks.length && <fieldset class="room-form stack">
            <legend>{t('roomNeeds')}</legend>
            {tasks.map(task => <label key={task.id} class="row">
              <input type="checkbox" name="needs" value={task.id} checked={form.needs.includes(task.id)}
                onChange={e => setForm({ ...form, needs: e.currentTarget.checked
                  ? [...form.needs, task.id] : form.needs.filter(id => id !== task.id) })}/>{task.title}
            </label>)}
          </fieldset>}
          <div class="row wrap">
            <button type="submit" class="primary">{t('roomAddTask')}</button>
            <button type="button" onClick={() => setForm(emptyTask)}>{t('cancel')}</button>
          </div>
        </fieldset>
      </form> : <button disabled={disabled} onClick={() => setForm({ ...form, adding: true })}>{t('roomAddTask')}</button>}
    </div>
  </details>;
}

function seatError(err: unknown, body: string, seats: RoomSeat[]) {
  if (!(err instanceof ApiError && err.code === 'seat_not_found') && !errorText(err).includes('seat_not_found')) return '';
  const active = seats.filter(s => s.status !== 'removed' && s.status !== 'dormant');
  if (!active.length) return t('roomNoActiveSeats');
  for (const [, name] of body.toLowerCase().matchAll(/(?<![a-z0-9_@])@([a-z0-9][a-z0-9-]{0,31})(?![a-z0-9-])/g)) {
    if (!active.some(s => s.nickname === name)) return t('roomUnknownSeat', { seat: '@' + name });
  }
  return t('roomCheckSeat');
}

function MessageFeed({ detail, feed, older, paging, offline, hidden, disabled, write }: Actions & {
  detail: RoomDetail; feed: Feed; older: () => void; paging: boolean; offline: boolean; hidden: boolean;
}) {
  const { seats, room } = detail;
  const [body, saveBody] = useSaved('message:' + room.id, '');
  const [mentionError, setMentionError] = useState('');
  const setBody = (value: string) => { saveBody(value); setMentionError(''); };
  useEffect(() => setMentionError(''), [hidden]);
  const [caret, setCaret] = useState(0);
  const input = useRef<HTMLTextAreaElement>(null);
  const log = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const options = mentionOptions(seats, body.slice(0, caret));
  const canSend = !disabled && room.status === 'active';
  useLayoutEffect(() => {
    if (!hidden && pinned.current && log.current) log.current.scrollTop = log.current.scrollHeight;
  }, [hidden, feed.messages.at(-1)?.id]);

  function mention(name: string) {
    const field = input.current;
    if (!field || !canSend) return;
    const prefix = body.slice(0, body.lastIndexOf('@', caret - 1)) + '@' + name + (/\s/.test(body.charAt(caret)) ? '' : ' ');
    const next = prefix + body.slice(caret);
    setBody(next);
    setCaret(prefix.length);
    field.value = next;
    field.focus();
    field.setSelectionRange(prefix.length, prefix.length);
  }

  return <section class="panel stack room-feed" hidden={hidden} aria-label={t('roomMessages')}>
    <div class="row spread wrap">
      <h3>{t('roomMessages')}</h3>
      {feed.more && <button type="button" disabled={paging || offline} onClick={older}>{t(paging ? 'readingData' : 'roomEarlier')}</button>}
    </div>
    <div class="room-log stack" role="log" tabIndex={0} ref={log} onScroll={({ currentTarget: el }) => {
      pinned.current = el.scrollHeight - el.clientHeight - el.scrollTop < 24;
    }}>
      {!feed.messages.length && <p class="muted">{t('roomEmptyFeed')}</p>}
      {feed.messages.map(row => <article key={row.id} class="room-message" data-kind={row.kind}>
        <div class="row wrap">
          <span class="room-badge">{t(`roomMessage_${row.kind}`)}</span>
          <strong>{row.from_seat_id ? nickname(seats, row.from_seat_id) : t(row.kind === 'user' ? 'roomMessage_user' : 'roomMessage_system')}
            {' → '}{row.to_seat_id ? nickname(seats, row.to_seat_id) : t('roomEveryone')}</strong>
          <small>#{row.id} · {t('roomLength', { count: row.char_len })}</small>
          {row.reply_to_msg_id != null && <small>{t('roomReply', { id: row.reply_to_msg_id })}</small>}
        </div>
        <p class="room-copy" dir="auto">{row.body}</p>
      </article>)}
    </div>
    <form class="stack" onSubmit={async e => {
      e.preventDefault();
      if (canSend && body.trim() && await write(() => sendMessage(room.id, body, room.epoch), err => {
        const message = seatError(err, body, seats);
        setMentionError(message);
        return !!message;
      })) {
        pinned.current = true;
        setBody(''); setCaret(0);
      }
    }}>
      {mentionError && <span role="alert">{mentionError}</span>}
      <div class="row">
        <textarea rows={2} ref={input} disabled={!canSend} value={body} aria-label={t('roomCompose')} placeholder={t('roomCompose')}
          onInput={e => { setBody(e.currentTarget.value); setCaret(e.currentTarget.selectionStart); }}
          onSelect={e => setCaret(e.currentTarget.selectionStart)}
          onClick={e => setCaret(e.currentTarget.selectionStart)} onKeyUp={e => setCaret(e.currentTarget.selectionStart)}/>
        <button class="primary" type="submit" disabled={!canSend || !body.trim()}>{t('send')}</button>
      </div>
      {canSend && !!options.length && <div class="row wrap" role="group" aria-label={t('roomMention')}>
        {options.map(seat => <button key={seat.id} type="button" onClick={() => mention(seat.nickname)}>@{seat.nickname}</button>)}
      </div>}
    </form>
  </section>;
}

function RoomPanel({ id, revision, disabled, offline, write, onRoom, gone, leave, epoch, recovery, onForbidden }: Actions & RoomAccess & {
  id: string; revision: number; offline: boolean; onRoom: (room: Room) => void; gone: () => void; leave: () => void;
}) {
  const [detail, setDetail] = useState<RoomDetail>();
  const [feed, setFeed] = useState<Feed>({ messages: [], more: false });
  const [pane, setPane] = useSaved<typeof panes[number]>('pane:' + id, 'feed');
  const receive = useRef(onRoom);
  receive.current = onRoom;
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [error, setError] = useState('');
  const [paging, setPaging] = useState(false);
  const [chronicle, setChronicle] = useState<Chronicle>({ loading: false });
  const observer = useRef<ReturnType<typeof observeRoom>>();
  const chronicleRequest = useRef<AbortController>();
  const reload = () => { void observer.current?.refresh(); };

  useEffect(() => {
    if (offline) { setError(''); return; }
    setPaging(false);
    const current = observer.current = observeRoom(id, (next, rows) => {
      if (next.room.status === 'deleted') { receive.current(next.room); return; }
      setError('');
      setDetail(next);
      receive.current(next.room);
      setFeed(previous => mergePage(previous, rows));
    }, err => {
      setError(errorText(err));
      if (err instanceof ApiError && (err.status === 404 || err.status === 410)) gone();
    }, { epoch, recovery, onForbidden });
    return current.stop;
  }, [id, epoch, recovery, onForbidden, offline]);
  useEffect(reload, [id, revision, epoch, recovery]);

  async function loadChronicle(before?: string | number) {
    const current = observer.current;
    if (!current || current.signal.aborted) return;
    chronicleRequest.current?.abort();
    const controller = chronicleRequest.current = new AbortController();
    const signal = AbortSignal.any([current.signal, controller.signal]);
    setChronicle(prev => ({ ...prev, loading: true }));
    try {
      const page = await listChronicle(id, { before }, signal);
      if (!signal.aborted) setChronicle(prev => mergeChronicle(prev, page, before !== undefined));
    } catch {
      // Older hubs may not expose the optional history endpoint. The snapshot and feed still work.
      if (!signal.aborted) setChronicle({ loading: false });
    }
  }

  // Both coalesced SSE reads and revision reloads publish a fresh detail, even if the room epoch is unchanged.
  useEffect(() => {
    if (pane !== 'chronicle' || detail?.room.id !== id) return;
    void loadChronicle();
    return () => chronicleRequest.current?.abort();
  }, [id, pane, detail]);

  async function older() {
    const before = feed.messages[0]?.id;
    const current = observer.current;
    if (!before || paging || !current || current.signal.aborted) return;
    const { signal } = current;
    setPaging(true);
    try {
      const rows = await current.messages(before);
      if (!signal.aborted) {
        setError('');
        setFeed(prev => prev.messages[0]?.id === before ? mergePage(prev, rows, true) : prev);
      }
    } catch (err) { if (!signal.aborted) setError(errorText(err)); }
    finally { if (!signal.aborted) setPaging(false); }
  }

  const locked = disabled || detail?.room.status === 'archived';
  return <div class="stack room-panel">
    {!offline && error && <Notice error>{error} <button onClick={reload}>{t('retry')}</button></Notice>}
    {!detail ? !offline && !error && <Notice>{t('readingData')}</Notice> : <>
      <div class="room-overview stack">
        <RoomHeader room={detail.room} disabled={disabled} write={write} leave={leave} onRoom={room => {
          setDetail({ ...detail, room });
          onRoom(room);
        }}/>
        <div class="room-cards">
          <Seats detail={detail} disabled={locked} write={write}/>
          <Tasks detail={detail} disabled={locked} write={write}/>
        </div>
      </div>
      <div class="row wrap" role="group" aria-label={t('roomViews')}>
        {panes.map(name => <button key={name} type="button" aria-pressed={pane === name}
          onClick={() => setPane(name)}>{t(`roomPane_${name}`)}</button>)}
      </div>
      {/* Keep the draft and scroll position for the lifetime of this room. */}
      <MessageFeed detail={detail} offline={offline} disabled={locked} write={write} feed={feed}
        older={older} paging={paging} hidden={pane !== 'feed'}/>
      {pane !== 'feed' && <Suspense fallback={<Notice>{t('readingData')}</Notice>}>
        {pane === 'map' ? <RoomMap detail={detail} messages={feed.messages}/> :
          <RoomChronicle detail={detail} messages={feed.messages} expanded={expanded}
            events={chronicle.events} hasMore={chronicle.before !== undefined} loading={chronicle.loading}
            onLoadMore={() => {
              if (!chronicle.loading && chronicle.before !== undefined) void loadChronicle(chronicle.before);
            }}
            onExpand={(key, open) => setExpanded(prev => ({ ...prev, [key]: open }))}/>}
      </Suspense>}
    </>}
  </div>;
}

function canWriteRooms({ mesh, demo, switching }: ReturnType<typeof getState>) {
  return !demo && !switching && mesh?.local_setup === true && mesh.can_check_update === true;
}

export default function RoomView() {
  const offline = useStore(s => s.hubOffline);
  const demo = useStore(s => s.demo);
  const ready = useStore(s => !!s.mesh && !s.switching);
  const recovery = useStore(s => s.recovery);
  const epoch = useStore(s => s.epoch);
  const mobile = isMobileClient();
  const unavailable = useStore(s => s.roomsUnavailable && s.mesh?.can_check_update !== true);
  const writable = useStore(canWriteRooms);
  const canRead = ready && !demo && !mobile && !unavailable;
  const [status, setStatus] = useSaved<RoomFilter>('filter', 'active');
  const [rooms, setRooms] = useState<Room[]>();
  const [selected, setSelected] = useSaved('selected', '');
  const [moved, setMoved] = useSaved<RoomFilter | undefined>('moved', undefined);
  const latest = useRef({ selected, moved });
  latest.current = { selected, moved };
  const [missing, setMissing] = useState(false);
  function select(id: string) {
    setSelected(id);
    setMoved(undefined);
  }
  const [creating, setCreating] = useState(false);
  const [busy, setBusy] = useState(false);
  const [listError, setListError] = useState('');
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [revision, setRevision] = useState(0);
  const disabled = offline || !canRead || !writable || busy;
  const id = selected;
  const reload = () => setRefresh(n => n + 1);

  useEffect(() => {
    if (!canRead) { setRooms(undefined); return; }
    if (offline) { setListError(''); setError(''); return; }
    const controller = new AbortController();
    const { signal } = controller;
    setListError('');
    void roomRead(controller, s => listRooms(status, s)).then(result => {
      if (signal.aborted) return;
      const { selected, moved } = latest.current;
      const rows = result.rooms.filter(row => row.status !== 'deleted' && (status === 'all' || row.status === status));
      setRooms(rows);
      if (!moved && !rows.some(row => row.id === selected)) {
        if (selected) setMissing(true);
        select(rows[0]?.id ?? '');
      }
    }).catch(err => {
      if (!signal.aborted) setListError(errorText(err));
    });
    return () => controller.abort();
  }, [status, canRead, writable, refresh, epoch, recovery, offline]);

  function gone() {
    select('');
    setMissing(true);
    reload();
  }

  function onRoom(room: Room) {
    if (room.status === 'deleted') return gone();
    if (status !== 'all' && room.status !== status) {
      if (moved === room.status) return;
      setMoved(room.status);
      setRooms(rows => rows?.filter(row => row.id !== room.id));
      reload();
    } else {
      const rows = [...(rooms ?? [])];
      const index = rows.findIndex(row => row.id === room.id);
      if (latest.current.moved !== undefined || index < 0) reload();
      rows[index < 0 ? rows.length : index] = room;
      setMoved(undefined);
      setRooms(rows);
    }
  }

  const write: Actions['write'] = async (operation, handled) => {
    if (disabled || getState().hubOffline || !canWriteRooms(getState())) return false;
    let end;
    setBusy(true); setError('');
    try {
      end = beginWrite(epoch);
      await operation();
      setRevision(n => n + 1);
      return true;
    } catch (err) {
      if (!handled?.(err)) setError(errorText(err));
      if (err instanceof ApiError && err.status === 409) setRevision(n => n + 1);
      return false;
    } finally { end?.(); setBusy(false); }
  };

  return <section class="room-ui room-layout" aria-label={t('rooms')}>
    <aside class="panel stack">
      <div class="row wrap spread">
        <h1>{t('rooms')}</h1>
        <button disabled={offline || busy || !canRead} onClick={reload}>{t('roomRefresh')}</button>
      </div>
      <div class="row wrap" role="group" aria-label={t('status')}>
        {roomFilters.map(filter => <button key={filter} disabled={offline || busy || !canRead} aria-pressed={filter === status}
          onClick={() => {
            if (filter === status) return;
            select(''); setRooms(undefined); setError(''); setStatus(filter);
          }}>{t(`roomFilter_${filter}`)}</button>)}
      </div>
      <button class="primary" disabled={disabled} onClick={() => { setError(''); setCreating(true); }}>{t('roomCreate')}</button>
      {!offline && listError && <Notice error>{listError}</Notice>}
      {canRead && rooms && <div class="room-list stack">
        {rooms.map(row => <button key={row.id} class="room-choice" disabled={busy || offline} aria-current={id === row.id ? 'true' : undefined}
          onClick={() => { select(row.id); setError(''); }}>
          <strong>{row.title}</strong>
          <span class="room-badge" data-state={row.status}>{t(`roomStatus_${row.status}`)}</span>
        </button>)}
      </div>}
    </aside>
    {!canRead ? <Notice>{t(demo ? 'roomDemo' : mobile ? 'roomDesktopOnly' : unavailable ? 'roomUnavailable' : 'readingData')}</Notice> : <div class="stack">
      {!writable && <Notice>{t('roomReadOnly')}</Notice>}
      {!offline && error && !creating && <Notice error>{error}</Notice>}
      {missing && <Notice>{t('roomSelectionChanged')} <button onClick={() => setMissing(false)}>{t('dismiss')}</button></Notice>}
      {moved && <Notice>{t('roomMovedOutOfFilter')} <button disabled={busy || offline} onClick={() => {
        setStatus(moved); setMoved(undefined); setRooms(undefined);
      }}>{t(`roomFilter_${moved}`)}</button></Notice>}
      {id ? <RoomPanel key={id} id={id} offline={offline} disabled={disabled} write={write} revision={revision + refresh}
        epoch={epoch} recovery={recovery} onForbidden={markRoomsUnavailable}
        onRoom={onRoom} gone={gone}
        leave={() => { setRooms(rows => rows?.filter(row => row.id !== id)); select(''); reload(); }}/>
        : !offline && !listError && <Notice>{t(rooms ? 'roomNoRooms' : 'readingData')}</Notice>}
    </div>}
    {creating && canRead && writable && <Suspense fallback={<Notice>{t('readingData')}</Notice>}>
      <RoomCreateModal disabled={disabled} error={offline ? '' : error} close={() => { setCreating(false); setError(''); }}
        submit={input => void write(async () => {
          const { room } = await createRoom(input);
          setCreating(false); setStatus('active'); select(room.id);
          setRooms([room]); reload();
        })}/>
    </Suspense>}
  </section>;
}
