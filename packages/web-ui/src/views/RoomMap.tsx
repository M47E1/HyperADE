import { useId, useState } from 'preact/hooks';
import { t } from '../i18n';
import type { RoomDetail, RoomMessage, RoomSeat } from '../roomApi';

const links = {
  question: { ink: 'var(--accent-ink)', dash: '7 4' },
  answer: { ink: 'var(--mint-ink)', dash: 'none' },
  review: { ink: 'var(--second-ink)', dash: '2 3' },
  peer: { ink: 'var(--muted)', dash: '9 3 2 3' },
};
const dots = { idle: 'var(--mint-ink)', busy: 'var(--second-ink)', waiting: 'var(--accent-ink)', dormant: 'var(--muted)' };
const halfWidth = 78, halfHeight = 28;
type CurrentSeat = RoomSeat & { status: keyof typeof dots };
type Link = { from: string; to: string; kind: keyof typeof links; ts: number; id: number };

export function layoutRoomMap({ room, seats }: RoomDetail, messages: RoomMessage[]) {
  const blind = room.phase === 'blind_collect';
  const current = seats.filter((s): s is CurrentSeat => s.room_id === room.id && s.status !== 'removed')
    .sort((a, b) => Number(b.id === room.lead_seat_id) - Number(a.id === room.lead_seat_id) || a.id.localeCompare(b.id, 'en'));
  const n = current.length;
  // Grow both radii so even diagonal neighbors leave room for a shaft and arrowhead.
  const rx = n < 2 ? 0 : Math.max(132, n * 42);
  const ry = n < 3 ? 0 : Math.max(90, n * 21);
  const cx = rx + halfWidth + 12, cy = ry + halfHeight + 12;
  const nodes = current.map(({ id, nickname, status }, i) => {
    const angle = (n === 2 ? Math.PI : -Math.PI / 2) + 2 * Math.PI * i / n;
    return { id, nickname, status, lead: id === room.lead_seat_id,
      x: Math.round(cx + rx * Math.cos(angle)), y: Math.round(cy + ry * Math.sin(angle)) };
  });
  const byId = new Map(nodes.map(node => [node.id, node]));
  const latest = new Map<string, Link>();
  if (!blind) {
    for (const { room_id, from_seat_id: from, to_seat_id: to, kind, created_at: ts, id } of messages) {
      if (room_id !== room.id || !from || !to || from === to || !byId.has(from) || !byId.has(to)) continue;
      if (kind !== 'question' && kind !== 'answer' && kind !== 'review' && kind !== 'peer') continue;
      if (!Number.isFinite(ts) || ts < 0) continue;
      const key = from + ':' + to;
      const prev = latest.get(key);
      if (!prev || ts > prev.ts || (ts === prev.ts && id > prev.id)) latest.set(key, { from, to, kind, ts, id });
    }
  }
  const edges = [...latest.values()].sort((a, b) => a.id - b.id).map(edge => {
    const a = byId.get(edge.from)!, b = byId.get(edge.to)!;
    const dx = b.x - a.x, dy = b.y - a.y;
    // Clip to the padded cards and separate the two directions of a conversation.
    const trim = 1 / Math.max(Math.abs(dx) / (halfWidth + 9), Math.abs(dy) / (halfHeight + 9));
    const offset = latest.has(edge.to + ':' + edge.from) ? 6 / Math.hypot(dx, dy) : 0;
    return { ...edge, route: `@${a.nickname} → @${b.nickname}`,
      x1: a.x + dx * trim - dy * offset, y1: a.y + dy * trim + dx * offset,
      x2: b.x - dx * trim - dy * offset, y2: b.y - dy * trim + dx * offset };
  });
  return { nodes, edges, blind, width: cx * 2, viewBox: `0 0 ${cx * 2} ${cy * 2}` };
}

export default function RoomMap({ detail, messages }: { detail: RoomDetail; messages: RoomMessage[] }) {
  const instanceId = useId();
  const [selected, select] = useState('');
  const { nodes, edges, blind, width, viewBox } = layoutRoomMap(detail, messages);
  const seat = nodes.find(node => node.id === selected) ?? nodes[0];
  const kinds = [...new Set(edges.map(edge => edge.kind))];
  const arrow = (kind: Link['kind']) => `room-${instanceId}-${kind}`;
  const tasks = detail.tasks.filter(task => task.room_id === detail.room.id && task.owner_seat_id === seat?.id && task.status === 'doing');
  const snapshot = detail.active_snapshots.filter(row => row.room_id === detail.room.id && row.seat_id === seat?.id && row.text_buf.trim())
    .sort((a, b) => b.updated_at - a.updated_at)[0];
  const output = snapshot?.text_buf.trim();

  return <section class="panel stack" aria-label={t('roomPane_map')}>
    {blind && <p class="muted" role="status">{t('roomMapBlind')}</p>}
    {!seat ? <p class="muted">{t('roomNoSeats')}</p> : <>
      {!blind && <div class="row wrap">
        <span class="muted">{t(edges.length ? 'roomMapLinks' : 'roomMapNoLinks')}</span>
        {kinds.map(kind => <span key={kind} class="room-badge row" style={{ color: links[kind].ink }}>
          <svg width="26" height="10" aria-hidden="true">
            <path d="M0 5 H20" stroke="currentColor" stroke-width="2" stroke-dasharray={links[kind].dash}/>
            <path d="M18 1 L26 5 L18 9 Z" fill="currentColor"/>
          </svg>
          {t(`roomMessage_${kind}`)}
        </span>)}
      </div>}
      <div class="room-map" tabIndex={0}>
        <svg role="img" aria-label={t('roomMapLabel', { seats: nodes.length, links: edges.length })}
          viewBox={viewBox} width={width} style={{ minWidth: width * 0.8 }}>
          <defs>{kinds.map(kind => <marker key={kind} id={arrow(kind)} markerWidth="6" markerHeight="6"
            refX="6" refY="3" orient="auto">
            <path d="M0 0 L6 3 L0 6 Z" fill={links[kind].ink}/>
          </marker>)}</defs>
          {edges.map(({ id, kind, x1, y1, x2, y2, route }) =>
            <line key={id} x1={x1} y1={y1} x2={x2} y2={y2} stroke={links[kind].ink} stroke-width="2"
              stroke-dasharray={links[kind].dash} marker-end={`url(#${arrow(kind)})`}>
              <title>{route} · {t(`roomMessage_${kind}`)}</title>
            </line>)}
          {nodes.map(({ id, nickname, status, lead, x, y }) =>
            <g key={id} transform={`translate(${x} ${y})`} text-anchor="middle" onClick={() => select(id)}>
              <title>@{nickname}</title>
              <rect x={-halfWidth} y={-halfHeight} width={2 * halfWidth} height={2 * halfHeight} rx="12"
                fill={seat.id === id ? 'var(--room-hot)' : 'var(--card)'}/>
              <text y="-4" fill="var(--ink)">@{nickname.length > 14 ? nickname.slice(0, 13) + '…' : nickname}</text>
              <text y="16" fill="var(--muted)" font-size="12">
                <tspan fill={dots[status]}>● </tspan>{t(`roomSeat_${status}`)}{lead && ' · ' + t('roomLead')}
              </text>
            </g>)}
        </svg>
      </div>
      <ul class="sr-only">{edges.map(edge => <li key={edge.id}>{edge.route} · {t(`roomMessage_${edge.kind}`)}</li>)}</ul>
      <div class="row wrap" role="group" aria-label={t('roomSeats')}>
        {nodes.map(node => <button type="button" key={node.id} aria-pressed={seat.id === node.id} onClick={() => select(node.id)}>
          @{node.nickname}{node.lead && ' · ' + t('roomLead')}
          <span class="room-badge" data-state={node.status}>{t(`roomSeat_${node.status}`)}</span>
        </button>)}
      </div>
      <div class="room-tile stack" role="group" aria-label={'@' + seat.nickname}>
        {tasks.map(task => <p key={task.id}><span class="room-badge" data-state="doing">{t('roomTask_doing')}</span> {task.title}</p>)}
        {output && <p class="room-copy" dir="auto"><span class="room-badge">{t('roomOutput')}</span>{' '}
          {(output.length > 180 || snapshot.truncated || snapshot.meta?.truncated) && '…'}{output.slice(-180)}</p>}
        {!output && !tasks.length && <p class="muted">{t('roomMapIdle')}</p>}
      </div>
    </>}
  </section>;
}
