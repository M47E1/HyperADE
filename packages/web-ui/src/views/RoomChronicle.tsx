import { language, t, type Key } from '../i18n';
import zh from '../i18n/room/zh-CN';
import type { RoomDetail, RoomMessage } from '../roomApi';

export interface ChronicleMilestone {
  id: string;
  ts: number;
  kind: 'room' | 'task' | 'worktree' | 'question' | 'answer' | 'review' | 'system';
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

export function extractMilestones({ room, seats, tasks }: RoomDetail, messages: RoomMessage[]): ChronicleMilestone[] {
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
    const route = [from, to].filter(id => id != null).map(id => names.get(id) ?? id).join(' → ');
    const headline = message.head_line?.trim() || message.body.trim().slice(0, 200);
    rows.push({ id: 'message:' + message.id, ts: message.created_at, kind, labels,
      text: ['#' + message.id, route, headline].filter(Boolean).join(' · ') });
  }
  return rows.filter(valid).sort(byTime);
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

export default function RoomChronicle({ detail, messages, expanded, onExpand }: {
  detail: RoomDetail; messages: RoomMessage[]; expanded: Record<string, boolean>;
  onExpand: (id: string, open: boolean) => void;
}) {
  const clusters = clusterChronicle(extractMilestones(detail, messages), Date.now() / 1000);
  const date = new Intl.DateTimeFormat(language, { dateStyle: 'medium', timeStyle: 'short' });
  const time = new Intl.DateTimeFormat(language, { timeStyle: 'short' });
  const clock = new Intl.DateTimeFormat(language, { timeStyle: 'medium' });
  return <section class="panel stack" aria-label={t('roomPane_chronicle')}>
    <p class="muted">{t('roomChronicleHint')}</p>
    {!clusters.length && <p class="muted">{t('roomChronicleEmpty')}</p>}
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
  </section>;
}
