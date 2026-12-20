import { useEffect, useState } from 'preact/hooks';
import { errorText } from '../api';
import { t } from '../i18n';
import { isPromptOnly, tiers, type RoomInput, type RoomSeat, type SeatInput, type Tier } from '../roomApi';
import { readWorkspaces } from '../routeApi';
import { getState, useStore } from '../state';
import { agentDisplay, type MeshState, type Workspace } from '../types';
import { Modal, Notice } from '../ui';

export function clampTurns(raw: string) {
  const value = Number(raw);
  return raw.trim() && Number.isFinite(value) ? Math.max(1, Math.min(200, Math.trunc(value))) : 60;
}

const blankSeat = (): SeatInput => ({ node_id: '', adapter_id: '', workspace_id: '', permission_tier: 'ask' });
const isLocalSeat = (mesh: MeshState | undefined, seat: SeatInput) =>
  mesh?.local_setup === true && seat.node_id === mesh.self?.id;

function confirmFullAccess(seats: SeatInput[]) {
  const grants = seats.filter(seat => seat.permission_tier === 'full_access');
  if (!grants.length) return true;
  const { mesh } = getState();
  if (!grants.every(seat => isLocalSeat(mesh, seat))) return false;
  const targets = grants.map(seat => seat.nickname ? '@' + seat.nickname : seat.adapter_id + '/' + seat.node_id);
  return window.confirm(t('roomFullSeatsConfirm', { targets: targets.join('\n') }));
}

function SeatFields({ seat, change, bindingOnly }: {
  seat: SeatInput; change: (seat: SeatInput) => void; bindingOnly?: boolean;
}) {
  const nodes = useStore(s => s.nodes).filter(node => node.adapters.length);
  const mesh = useStore(s => s.mesh);
  const { node_id: node, adapter_id: adapter, workspace_id } = seat;
  const agents = nodes.find(item => item.id === node)?.adapters ?? [];
  const local = isLocalSeat(mesh, seat);
  const [workspaces, setWorkspaces] = useState<Workspace[]>();
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    if (!node || !adapter) return;
    const controller = new AbortController();
    const { signal } = controller;
    setError('');
    void readWorkspaces({ node, adapter }, signal).then(rows => {
      if (!signal.aborted) setWorkspaces(rows);
    }).catch(err => { if (!signal.aborted) setError(errorText(err)); });
    return () => controller.abort();
  }, [node, adapter, retry]);

  return <div class="stack">
    <div class="room-fields">
      <label class="field"><span>{t('roomNode')}</span>
        <select required value={node} onChange={e => {
          setWorkspaces(undefined);
          change({ ...seat, node_id: e.currentTarget.value, adapter_id: '', workspace_id: '', permission_tier: 'ask' });
        }}>
          <option value="">{t('select')}</option>
          {nodes.map(item => <option key={item.id} value={item.id} disabled={item.online === false}>{item.name} · {item.id}</option>)}
        </select>
      </label>
      <label class="field"><span>{t('roomAdapter')}</span>
        <select required value={adapter} onChange={e => {
          setWorkspaces(undefined);
          change({ ...seat, adapter_id: e.currentTarget.value, workspace_id: '' });
        }}>
          <option value="">{t('select')}</option>
          {agents.map(agent => <option key={agent.id} value={agent.id} disabled={agent.online === false}>
            {agentDisplay(agent.id, agent.display_name)}
          </option>)}
        </select>
      </label>
      <label class="field"><span>{t('roomWorkspace')}</span>
        <select required value={workspace_id} onChange={e => change({ ...seat, workspace_id: e.currentTarget.value })}>
          <option value="">{t(!adapter || error ? 'select' : !workspaces ? 'readingData' : workspaces.length ? 'select' : 'roomNoWorkspaces')}</option>
          {workspaces?.map(w => <option key={w.id} value={w.id}>{w.name} · {w.id}</option>)}
        </select>
      </label>
      <label class="field"><span>{t('roomTier')}</span>
        <select value={seat.permission_tier} onChange={e => change({ ...seat, permission_tier: e.currentTarget.value as Tier })}>
          {tiers.map(tier => <option key={tier} value={tier} disabled={tier === 'full_access' && !local}>
            {t(`roomTier_${tier}`)}
          </option>)}
        </select>
      </label>
      {!bindingOnly && <>
        <label class="field"><span>{t('roomNickname')}</span>
          <input value={seat.nickname ?? ''} maxLength={32} pattern="[a-z0-9][a-z0-9\x2d]{0,31}" title={t('roomNicknameHint')}
            onInput={e => change({ ...seat, nickname: e.currentTarget.value || undefined })}/>
        </label>
        <label class="row"><input type="checkbox" checked={!!seat.is_starter}
          onChange={e => change({ ...seat, is_starter: e.currentTarget.checked })}/>{t('roomStarter')}</label>
      </>}
    </div>
    {!nodes.length && <Notice>{t('noAgents')}</Notice>}
    {adapter && error && <Notice error>{error} <button type="button" onClick={() => setRetry(x => x + 1)}>{t('retry')}</button></Notice>}
    {isPromptOnly(seat.permission_tier) && <p class="room-banner" role="status">{t('roomPromptOnlyWarning')}</p>}
    {(seat.permission_tier === 'full_access' || !local) && <small class="muted">{t('roomFullLocal')}</small>}
  </div>;
}

type FormProps<T> = { disabled: boolean; submit: (value: T) => void; close: () => void };

export function AddSeatForm({ disabled, submit, close, rebind }: FormProps<SeatInput> & { rebind?: RoomSeat }) {
  const [seat, change] = useState<SeatInput>(rebind ?? blankSeat);
  return <form onSubmit={e => {
    e.preventDefault();
    if (!disabled && seat.workspace_id && confirmFullAccess([seat])) submit(seat);
  }}>
    <fieldset class="room-form stack" disabled={disabled}>
      <SeatFields seat={seat} change={change} bindingOnly={!!rebind}/>
      <div class="row wrap">
        <button type="submit" class="primary" disabled={!seat.workspace_id}>{t(rebind ? 'roomSaveBinding' : 'roomAddSeat')}</button>
        <button type="button" onClick={close}>{t('cancel')}</button>
      </div>
    </fieldset>
  </form>;
}

export default function RoomCreateModal({ disabled, submit, close, error }: FormProps<RoomInput> & { error: string }) {
  const [title, setTitle] = useState('');
  const [mode, setMode] = useState<RoomInput['mode']>('divide');
  const [max, setMax] = useState('60');
  const [rows, setRows] = useState<{ key: number; seat: SeatInput }[]>([]);
  const valid = title.trim() && rows.every(row => row.seat.workspace_id);

  return <Modal title={t('roomCreate')} close={close} busy={disabled}>
    <form class="room-ui" onSubmit={e => {
      e.preventDefault();
      if (!valid || disabled) return;
      const seats = rows.map(row => row.seat);
      if (confirmFullAccess(seats)) submit({ title: title.trim(), mode, max_turns: clampTurns(max), seats });
    }}>
      <fieldset class="room-form stack" disabled={disabled}>
        <label class="field"><span>{t('roomTitle')}</span>
          <input required maxLength={200} value={title} onInput={e => setTitle(e.currentTarget.value)}/>
        </label>
        <div class="room-fields">
          <label class="field"><span>{t('roomMode')}</span>
            <select value={mode} onChange={e => setMode(e.currentTarget.value as RoomInput['mode'])}>
              <option value="divide">{t('roomMode_divide')}</option>
              <option value="independent">{t('roomMode_independent')}</option>
            </select>
          </label>
          <label class="field"><span>{t('roomMaxTurns')}</span>
            <input type="number" step="any" value={max} onInput={e => setMax(e.currentTarget.value)}
              onBlur={() => setMax(String(clampTurns(max)))}/>
          </label>
        </div>
        {rows.map(({ key, seat }, index) => <section class="room-tile stack" key={key}>
          <div class="row spread">
            <strong>{t('roomInitialSeat', { number: index + 1 })}</strong>
            <button type="button" onClick={() => setRows(rows.filter(r => r.key !== key))}>{t('remove')}</button>
          </div>
          <SeatFields seat={seat} change={next => setRows(rows.map(r => r.key === key ? { key, seat: next } : r))}/>
        </section>)}
        <button type="button" onClick={() => setRows([...rows, { key: (rows.at(-1)?.key ?? 0) + 1, seat: blankSeat() }])}>
          {t('roomAddSeat')}
        </button>
        {error && <Notice error>{error}</Notice>}
        <div class="row wrap">
          <button class="primary" type="submit" disabled={!valid}>{t('roomCreate')}</button>
          <button type="button" onClick={close}>{t('cancel')}</button>
        </div>
      </fieldset>
    </form>
  </Modal>;
}
