import { language, t, type Key } from '../i18n';
import zh from '../i18n/room/zh-CN';
import type { ChronicleEvent, RoomDetail, RoomMessage } from '../roomApi';

const eventLabels = {
  approval: 'roomApproval', handoff: 'roomHandoff', task: 'roomEventTask', worktree: 'roomWorktree',
  message: 'roomEventMessage', room: 'roomEventRoom', seat: 'roomEventSeat',
} as const satisfies Record<string, Key>;
const messageKinds: RoomMessage['kind'][] = ['user', 'peer', 'question', 'answer', 'review', 'system'];

export interface ChronicleMilestone {
  id: string;
  ts: number;
  kind: keyof typeof eventLabels | 'question' | 'answer' | 'review' | 'system';
  labels: Key[];
  text: string;
}

export interface ChronicleCluster {
  id: string;
  startSec: number;
  endSec: number;
  milestones: ChronicleMilestone[];
  defaultCollapsed: boolean;
}

const valid = ({ ts }: ChronicleMilestone) => Number.isFinite(ts) && ts >= 0 && ts < 8_640_000_000_000;
const byTime = (a: ChronicleMilestone, b: ChronicleMilestone) =>
  a.ts - b.ts || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);

// Match the recorded event, independently of the viewer's current language.
function systemTopic(message: RoomMessage) {
  const text = [message.root_id, message.head_line, message.body].join(' ');
  if (/approv(?:al|e|ing)/i.test(text) || text.includes(zh.roomApproval)) return 'roomApproval';
  if (/hand[-_ ]?(?:off|over)/i.test(text) || text.includes(zh.roomHandoff)) return 'roomHandoff';
}

function seatRoute(names: Map<string, string>, from?: string | string[] | null, to?: string | null) {
  const name = (id?: string | null) => id == null ? undefined : names.get(id) ?? id;
  const source = Array.isArray(from)
    ? from.filter(id => typeof id === 'string' && id.trim()).map(name).join(', ') || undefined
    : name(from);
  return [source, name(to)].filter(value => value != null).join(' → ');
}

function eventKind(value?: string): keyof typeof eventLabels | undefined {
  if (value === 'decision' || value === 'decision_item' || value === 'decision_items') return 'approval';
  if (typeof value === 'string' && Object.hasOwn(eventLabels, value)) return value as keyof typeof eventLabels;
}

function projectEvent(event: ChronicleEvent, names: Map<string, string>): ChronicleMilestone | undefined {
  // The wire type identifies the stream; kind can be a subtype such as review or question.
  const kind = eventKind(event.type) ?? eventKind(event.kind);
  const ts = event.ts ?? event.created_at ?? event.updated_at;
  if (!kind || ts == null) return;
  const from = event.from_seat_ids ?? event.from_seat_id ?? (event.seat_id === event.to_seat_id ? null : event.seat_id);
  const route = seatRoute(names, from, event.to_seat_id);
  const summary = [event.summary, event.title, event.result_summary, event.head_line, event.body, event.worktree_branch]
    .find(value => typeof value === 'string' && value.trim());
  const title = typeof event.title === 'string' ? event.title.trim() : '';
  const text = [route, title !== summary?.trim() && title, summary, event.status].filter(Boolean).join(' · ');
  const source = kind === 'message' ? event.message_id : kind === 'task' ? event.task_id : undefined;
  const key = String(source ?? event.id ?? event.event_id ?? event.decision_id ?? event.handoff_id ?? [ts, text].join(':'));
  const id = key.startsWith(kind + ':') ? key : kind + ':' + key;
  const subtype = kind === 'message' && messageKinds.find(value => value === event.kind);
  return { id, ts, kind, labels: [subtype ? `roomMessage_${subtype}` : eventLabels[kind]], text };
}

export function extractMilestones({ room, seats, tasks }: RoomDetail, messages: RoomMessage[],
  events?: ChronicleEvent[]): ChronicleMilestone[] {
  // A snapshot tells us the current status at last update, not when each transition happened.
  const rows: ChronicleMilestone[] = [{
    id: 'room:' + room.id, ts: room.updated_at, kind: 'room', text: room.title,
    labels: [`roomStatus_${room.status}`, `roomPhase_${room.phase}`],
  }];
  const names = new Map<string, string>();
  for (const seat of seats) {
    if (seat.room_id !== room.id) continue;
    names.set(seat.id, '@' + seat.nickname);
    const branch = seat.worktree_branch?.trim();
    if (branch && seat.last_activity_at != null) {
      rows.push({ id: 'worktree:' + seat.id, ts: seat.last_activity_at, kind: 'worktree',
        labels: ['roomWorktree'], text: `@${seat.nickname} · ${branch}` });
    }
  }
  for (const task of tasks) {
    if (task.room_id !== room.id || (task.kind !== 'review' && !['doing', 'need', 'done', 'cancelled'].includes(task.status))) continue;
    rows.push({ id: 'task:' + task.id, ts: task.updated_at, kind: 'task', text: task.title,
      labels: [`roomKind_${task.kind}`, `roomTask_${task.status}`] });
  }
  for (const message of messages) {
    const { room_id, kind, from_seat_id: from, to_seat_id: to } = message;
    if (room_id !== room.id || (kind !== 'question' && kind !== 'answer' && kind !== 'review' && kind !== 'system')) continue;
    const labels: Key[] = [`roomMessage_${kind}`];
    if (kind === 'system') {
      const topic = systemTopic(message);
      if (!topic) continue;
      labels.push(topic);
    }
    const route = seatRoute(names, from, to);
    const headline = message.head_line?.trim() || message.body.trim().slice(0, 200);
    rows.push({ id: 'message:' + message.id, ts: message.created_at, kind, labels,
      text: ['#' + message.id, route, headline].filter(Boolean).join(' · ') });
  }
  if (!events?.length) return rows.filter(valid).sort(byTime);
  // A recorded milestone supersedes its snapshot or feed copy, never a different kind with the same ID.
  const milestones = new Map<string, ChronicleMilestone>();
  for (const event of events) {
    if (!event || (event.room_id != null && event.room_id !== room.id)) continue;
    const row = projectEvent(event, names);
    if (row && valid(row) && row.ts > (milestones.get(row.id)?.ts ?? -1)) milestones.set(row.id, row);
  }
  for (const row of rows) if (valid(row) && !milestones.has(row.id)) milestones.set(row.id, row);
  return [...milestones.values()].sort(byTime);
}

export function clusterChronicle(milestones: ChronicleMilestone[], nowSec: number): ChronicleCluster[] {
  const clusters: ChronicleCluster[] = [];
  for (const row of milestones.filter(valid).sort(byTime)) {
    const startSec = Math.floor(row.ts / 300) * 300;
    let cluster = clusters.at(-1);
    if (!cluster || cluster.startSec !== startSec) {
      const endSec = startSec + 300;
      cluster = { id: String(startSec), startSec, endSec, milestones: [], defaultCollapsed: nowSec - endSec > 1800 };
      clusters.push(cluster);
    }
    cluster.milestones.push(row);
  }
  return clusters.reverse(); // Newest window first; read each conversation in chronological order.
}

export default function RoomChronicle({ detail, messages, events, hasMore, loading, onLoadMore, expanded, onExpand }: {
  detail: RoomDetail; messages: RoomMessage[]; expanded: Record<string, boolean>;
  events?: ChronicleEvent[]; hasMore?: boolean; loading?: boolean; onLoadMore?: () => void;
  onExpand: (id: string, open: boolean) => void;
}) {
  const clusters = clusterChronicle(extractMilestones(detail, messages, events), Date.now() / 1000);
  const date = new Intl.DateTimeFormat(language, { dateStyle: 'medium', timeStyle: 'short' });
  const time = new Intl.DateTimeFormat(language, { timeStyle: 'short' });
  const clock = new Intl.DateTimeFormat(language, { timeStyle: 'medium' });
  return <section class="panel stack" aria-label={t('roomPane_chronicle')} aria-busy={loading}>
    <p class="muted">{t('roomChronicleHint')}</p>
    {!clusters.length && !loading && <p class="muted">{t('roomChronicleEmpty')}</p>}
    {clusters.map(cluster => {
      const open = expanded[cluster.id] ?? !cluster.defaultCollapsed;
      return <div class="room-tile stack" key={cluster.id}>
        <button type="button" class="row spread wrap" aria-expanded={open} onClick={() => onExpand(cluster.id, !open)}>
          <span><span aria-hidden="true">{open ? '▾' : '▸'}</span> {date.format(cluster.startSec * 1000)} – {time.format(cluster.endSec * 1000)}</span>
          <span class="room-badge">{t('roomMilestoneCount', { count: cluster.milestones.length })}</span>
        </button>
        {open && <ol class="stack">{cluster.milestones.map(row => <li key={row.id} class="row wrap">
          <time class="room-count">{clock.format(row.ts * 1000)}</time>
          {row.labels.map(label => <span key={label} class="room-badge">{t(label)}</span>)}
          <span dir="auto">{row.text}</span>
        </li>)}</ol>}
      </div>;
    })}
    {hasMore ? <button type="button" disabled={loading} onClick={onLoadMore}>
      {t(loading ? 'readingData' : 'roomEarlierEvents')}
    </button> : loading && <p class="muted" role="status">{t('readingData')}</p>}
  </section>;
}
