import { useEffect, useRef, useState } from 'preact/hooks';
import { errorText } from '../api';
import { language, t, type Key } from '../i18n';
import {
  AUTOMATION_MIN_TIMEOUT_S, createAutomation, deleteAutomation, listAutomations, listRooms, listRuns, runAutomation,
  updateAutomation, webhookPath,
  type Automation, type AutomationInput, type AutomationRun, type AutomationSchedule, type Room,
} from '../roomApi';
import { readNotifyConfig, readWorkspaces } from '../routeApi';
import { beginWrite, getState, useStore, type KnownNode } from '../state';
import { agentDisplay, type MeshState, type Workspace } from '../types';
import { Modal, Notice } from '../ui';
import './room.css';

const DEFAULT_AGENT_KEY = 'hyperade-default-agent';
const WEBPUSH_ID_KEY = 'hyperade.webpush.id';
const TIME_RE = /^(?:[01]\d|2[0-3]):[0-5]\d$/;
const TIME_PRESETS = [
  ['09:00', 'autoTime_0900'],
  ['12:30', 'autoTime_1230'],
  ['15:00', 'autoTime_1500'],
  ['18:00', 'autoTime_1800'],
  ['22:00', 'autoTime_2200'],
] as const;
const DAY_INTERVAL_PRESETS = [2, 3, 5, 7, 14] as const;
const LOOP_PRESETS = [
  [1800, 'autoLoop30m'],
  [3600, 'autoLoop1h'],
  [14400, 'autoLoop4h'],
  [21600, 'autoLoop6h'],
  [43200, 'autoLoop12h'],
] as const;
const ISO_DAYS = [1, 2, 3, 4, 5, 6, 7] as const;

export interface AutomationPreset {
  id: string;
  labelKey: Key;
  name: string;
  mode: AutomationSchedule['mode'];
  time?: string;
  days?: number[];
  webhook_mode?: Automation['webhook_mode'];
  target_kind: Automation['target_kind'];
  inject_memory?: boolean;
  prompt_template: string;
}

export function automationPresets(): AutomationPreset[] {
  return [
    {
      id: 'daily-audit',
      labelKey: 'autoTplDailyAudit',
      name: t('autoTplDailyAudit'),
      mode: 'daily',
      time: '09:00',
      target_kind: 'thread',
      inject_memory: true,
      prompt_template: t('autoTplDailyAuditPrompt'),
    },
    {
      id: 'weekday-brief',
      labelKey: 'autoTplWeekdayBrief',
      name: t('autoTplWeekdayBrief'),
      mode: 'weekdays',
      time: '09:00',
      days: [1, 2, 3, 4, 5],
      target_kind: 'thread',
      inject_memory: true,
      prompt_template: t('autoTplWeekdayBriefPrompt'),
    },
    {
      id: 'github-sec',
      labelKey: 'autoTplGithubSec',
      name: t('autoTplGithubSec'),
      mode: 'webhook',
      webhook_mode: 'github',
      target_kind: 'thread',
      inject_memory: true,
      prompt_template: t('autoTplGithubSecPrompt'),
    },
  ];
}

function readStorage(key: string): string {
  try {
    return typeof localStorage !== 'undefined' ? (localStorage.getItem(key) ?? '') : '';
  } catch {
    return '';
  }
}

export function pickLocalNode(nodes: KnownNode[], mesh?: MeshState): KnownNode | undefined {
  return nodes.find(node => node.id === mesh?.self?.id)
    ?? nodes.find(node => node.transport === 'loopback')
    ?? nodes[0];
}

export function pickDefaultAdapter(nodes: KnownNode[], mesh?: MeshState): string {
  const localNode = pickLocalNode(nodes, mesh);
  const adapters = localNode?.adapters ?? [];
  if (!adapters.length) return '';
  const preferred = readStorage(DEFAULT_AGENT_KEY).trim();
  if (preferred && adapters.some(a => a.id === preferred && a.online !== false)) return preferred;
  return adapters.find(a => a.online !== false)?.id ?? adapters[0].id;
}

export function hasSyncMobileCapability(mesh?: MeshState, nodes: KnownNode[] = []): boolean {
  if (mesh && 'reachable_from_phone' in mesh && (mesh as { reachable_from_phone?: boolean }).reachable_from_phone === true) {
    return true;
  }
  if (nodes.some(node => node.online === true && node.id !== mesh?.self?.id && (node.kind === 'endpoint' || node.icon === 'mobile'))) {
    return true;
  }
  return /^psub-[a-f0-9]{32}$/.test(readStorage(WEBPUSH_ID_KEY));
}

function timestamp(seconds: number | null) {
  return seconds == null ? t('roomNA') : new Date(seconds * 1000).toLocaleString(language);
}

function formatInterval(seconds: number | null): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds <= 0) return t('autoEvery', { seconds: t('roomNA') });
  if (seconds % 86400 === 0) return t('autoEveryDaysSimple', { count: seconds / 86400 });
  if (seconds % 3600 === 0) return t('autoEveryHours', { count: seconds / 3600 });
  if (seconds % 60 === 0) return t('autoEveryMinutes', { count: seconds / 60 });
  return t('autoEvery', { seconds });
}

export function formatSchedule(rule: Automation): string {
  const sched = rule.schedule;
  if (sched) {
    const time = sched.time || '09:00';
    if (sched.mode === 'daily') return t('autoSchedDaily', { time });
    if (sched.mode === 'every_days') return t('autoSchedEveryDays', { days: sched.every_days ?? 2, time });
    if (sched.mode === 'weekdays') {
      const sorted = [...new Set(sched.days ?? [])].filter(d => d >= 1 && d <= 7).sort((a, b) => a - b);
      const key = sorted.join(',');
      if (key === '1,2,3,4,5') return t('autoSchedWorkdays', { time });
      if (key === '6,7') return t('autoSchedWeekends', { time });
      const labels = sorted.map(d => t(`autoDayShort_${d}` as Key)).join(t('autoDaySep'));
      return labels ? t('autoSchedWeekdays', { days: labels, time }) : t('autoSchedDaily', { time });
    }
    if (sched.mode === 'interval_only') return formatInterval(rule.interval_s);
    if (sched.mode === 'webhook') {
      return rule.webhook_mode === 'github' ? t('autoWebhookGithub') : t('autoWebhookCustom');
    }
  }
  if (rule.trigger_kind === 'webhook') {
    return rule.webhook_mode === 'github' ? t('autoWebhookGithub') : t('autoWebhookCustom');
  }
  return formatInterval(rule.interval_s);
}

function shortWorkspace(raw: string): string {
  const trimmed = raw.replace(/[\\/]+$/, '');
  const parts = trimmed.split(/[\\/]/).filter(Boolean);
  return parts.at(-1) ?? raw;
}

export function formatTarget(rule: Automation, nodes: KnownNode[], roomTitles: Record<string, string>): string {
  if (rule.target_kind === 'room') {
    const roomId = typeof rule.target?.room_id === 'string' ? rule.target.room_id : '';
    const title = roomId ? roomTitles[roomId] : '';
    return title ? `${t('autoTarget_room')} · ${title}` : (roomId ? `${t('autoTarget_room')} · ${roomId}` : t('autoTarget_room'));
  }
  const nodeId = typeof rule.target?.node_id === 'string' ? rule.target.node_id : '';
  const adapterId = typeof rule.target?.adapter_id === 'string' ? rule.target.adapter_id : '';
  const workspaceId = typeof rule.target?.workspace_id === 'string' ? rule.target.workspace_id : '';
  const matchedNode = nodes.find(n => n.id === nodeId) ?? nodes[0];
  const matchedAdapter = matchedNode?.adapters.find(a => a.id === adapterId);
  const agentLabel = adapterId ? agentDisplay(adapterId, matchedAdapter?.display_name) : t('autoTarget_thread');
  return workspaceId ? `${agentLabel} · ${shortWorkspace(workspaceId)}` : agentLabel;
}

export function formatNotifyBadge(schedule?: AutomationSchedule): string {
  const desktop = schedule ? schedule.notify_desktop : true;
  const mobile = schedule ? schedule.notify_mobile : false;
  if (desktop && mobile) return t('autoBadgeNotifyBoth');
  if (desktop) return t('autoBadgeNotifyDesktop');
  if (mobile) return t('autoBadgeNotifyMobile');
  return t('autoBadgeNotifySilent');
}

function Receiver({ id, mode }: { id?: string; mode: Automation['webhook_mode'] }) {
  return <div class="room-receiver stack">
    {id ? <label class="field"><span>{t('autoEndpoint')}</span>
      <input readOnly value={webhookPath(id)} onFocus={e => e.currentTarget.select()}/>
    </label> : <small>{t('autoEndpointAfter')}</small>}
    <small>{t(mode === 'github' ? 'autoHeadersGithub' : 'autoHeadersV2')}</small>
  </div>;
}

function History({ id, revision }: { id: string; revision: number }) {
  const [open, setOpen] = useState(false);
  const [runs, setRuns] = useState<AutomationRun[]>();
  const [error, setError] = useState('');
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    const { signal } = controller;
    setError('');
    void listRuns(id, signal).then(result => {
      if (!signal.aborted) setRuns(result.runs);
    }).catch(err => { if (!signal.aborted) setError(errorText(err)); });
    return () => controller.abort();
  }, [id, open, revision]);
  return <details class="room-fold" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>{t('autoRuns')}</summary>
    {open && <div class="stack">
      {error && <Notice error>{error}</Notice>}
      {!error && !runs?.length && <p class="muted">{t(runs ? 'autoNoRuns' : 'readingData')}</p>}
      {runs?.map(run => <article key={run.run_id} class="room-tile stack">
        <div class="row wrap">
          <span class="room-badge" data-state={run.status}>{t(`autoRun_${run.status}`)}</span>
          {run.digest?.fallback_from && <span class="room-badge">
            {t('autoRunFallbackNote', {
              from: agentDisplay(run.digest.fallback_from),
              to: agentDisplay(run.digest.target_adapter || ''),
            })}
          </span>}
          <small>{timestamp(run.started_at)} → {timestamp(run.finished_at)}</small>
        </div>
        {run.summary && <p class="room-copy">{run.summary}</p>}
        {run.digest?.excerpt && <p class="muted auto-run-excerpt"
          style="display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;margin:0">
          {run.digest.excerpt}
        </p>}
      </article>)}
    </div>}
  </details>;
}

const limits = [
  ['cooldown_s', 0], ['max_concurrent', 1], ['max_runs_per_hour', 1], ['timeout_s', AUTOMATION_MIN_TIMEOUT_S],
] as const;

type TopFreq = 'daily' | 'every_days' | 'weekdays' | 'advanced';
const toTopFreq = (mode: AutomationSchedule['mode']): TopFreq =>
  mode === 'interval_only' || mode === 'webhook' ? 'advanced' : mode;

function RuleEditor({ rule, preset, disabled, error, save, close }: {
  rule?: Automation; preset?: AutomationPreset; disabled: boolean; error: string;
  save: (input: AutomationInput) => Promise<boolean>; close: () => void;
}) {
  const nodes = useStore(s => s.nodes);
  const mesh = useStore(s => s.mesh);
  const localNode = pickLocalNode(nodes, mesh);
  const defaultAdapter = pickDefaultAdapter(nodes, mesh);
  const origThread = rule?.target_kind === 'thread' ? rule.target : undefined;
  const origNodeId = typeof origThread?.node_id === 'string' ? origThread.node_id : '';
  const origAdapterId = typeof origThread?.adapter_id === 'string' ? origThread.adapter_id : '';
  const origWorkspaceId = typeof origThread?.workspace_id === 'string' ? origThread.workspace_id : '';
  const origThreadId = typeof origThread?.thread_id === 'string' ? origThread.thread_id : '';
  const origModel = typeof origThread?.model === 'string' ? origThread.model : '';
  const origEffort = typeof origThread?.effort === 'string' ? origThread.effort : '';

  const initialMode: AutomationSchedule['mode'] = rule?.schedule?.mode
    ?? (rule ? (rule.trigger_kind === 'webhook' ? 'webhook' : 'interval_only') : (preset?.mode ?? 'daily'));

  const [name, setName] = useState(rule?.name ?? preset?.name ?? '');
  const [enabled, setEnabled] = useState(rule ? rule.enabled : true);
  const [scheduleMode, setScheduleMode] = useState<AutomationSchedule['mode']>(initialMode);
  const [time, setTime] = useState(rule?.schedule?.time ?? preset?.time ?? '09:00');
  const [everyDays, setEveryDays] = useState(String(rule?.schedule?.every_days ?? 3));
  const anchorDate = rule?.schedule?.anchor_date;
  const [days, setDays] = useState<number[]>(() =>
    rule?.schedule?.days?.length ? [...rule.schedule.days].sort((a, b) => a - b) : (preset?.days ?? [1, 2, 3, 4, 5]),
  );
  const [interval, setIntervalValue] = useState(String(rule?.interval_s ?? 3600));
  const [webhookMode, setWebhookMode] = useState<'custom_v2' | 'github'>(
    rule?.webhook_mode ?? preset?.webhook_mode ?? 'github',
  );
  const [tunnel, setTunnel] = useState(rule?.allow_tunnel ?? false);

  const [kind, setKind] = useState<Automation['target_kind']>(rule?.target_kind ?? preset?.target_kind ?? 'thread');
  const [nodeId] = useState(() => origNodeId || localNode?.id || mesh?.self?.id || '');
  const [adapterId, setAdapterId] = useState(() => origAdapterId || (rule?.target_kind === 'thread' ? '' : defaultAdapter));
  const [workspaceId, setWorkspaceId] = useState(() => origWorkspaceId);
  const [injectMemory, setInjectMemory] = useState(() =>
    rule?.target_kind === 'thread' ? origThread?.inject_memory === true : (preset?.inject_memory ?? false),
  );
  const [memoryTouched, setMemoryTouched] = useState(false);
  const [fallbackOn429, setFallbackOn429] = useState<boolean>(() =>
    rule ? rule.schedule?.fallback_on_429 === true : true,
  );
  const [fallbackAdapterId, setFallbackAdapterId] = useState<string>(() =>
    typeof rule?.schedule?.fallback_adapter_id === 'string' ? rule.schedule.fallback_adapter_id : '',
  );
  const [roomId, setRoomId] = useState(() =>
    rule?.target_kind === 'room' && typeof rule.target?.room_id === 'string' ? rule.target.room_id : '',
  );

  const [workspaces, setWorkspaces] = useState<Workspace[]>();
  const [wsLoading, setWsLoading] = useState(false);
  const [rooms, setRooms] = useState<Room[]>();
  const [roomsLoading, setRoomsLoading] = useState(false);

  const [notifyDesktop, setNotifyDesktop] = useState(rule?.schedule ? rule.schedule.notify_desktop : true);
  const [notifyMobile, setNotifyMobile] = useState(rule?.schedule ? rule.schedule.notify_mobile : false);
  const syncMobile = hasSyncMobileCapability(mesh, nodes);
  const [configMobile, setConfigMobile] = useState(false);
  const [mobileProbing, setMobileProbing] = useState(() => !syncMobile);
  const mobileReady = syncMobile || configMobile;
  const preserveMobile = mobileProbing && rule?.schedule?.notify_mobile === true;

  const [prompt, setPrompt] = useState(rule?.prompt_template ?? preset?.prompt_template ?? '');
  const [values, setValues] = useState({
    cooldown_s: String(rule?.cooldown_s ?? 60), max_concurrent: String(rule?.max_concurrent ?? 1),
    max_runs_per_hour: String(rule?.max_runs_per_hour ?? 12), timeout_s: String(rule?.timeout_s ?? 600),
  });
  const secret = useRef<HTMLInputElement>(null);
  const [clear, setClear] = useState(false);

  const effectiveNodeId = nodeId || localNode?.id || mesh?.self?.id || '';
  const targetNode = nodes.find(n => n.id === effectiveNodeId) ?? localNode;
  const adapters = targetNode?.adapters ?? [];

  useEffect(() => {
    if (!adapterId && !origThreadId && defaultAdapter) setAdapterId(defaultAdapter);
  }, [adapterId, origThreadId, defaultAdapter]);

  useEffect(() => {
    if (syncMobile) {
      setMobileProbing(false);
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    setMobileProbing(true);
    void readNotifyConfig(signal).then(cfg => {
      if (!signal.aborted && cfg?.enabled === true && Array.isArray(cfg.channels) && cfg.channels.length > 0) {
        setConfigMobile(true);
      }
    }).catch(() => {}).finally(() => {
      if (!signal.aborted) setMobileProbing(false);
    });
    return () => controller.abort();
  }, [syncMobile]);

  useEffect(() => {
    if (kind !== 'thread' || !effectiveNodeId || !adapterId) {
      setWorkspaces(undefined);
      setWsLoading(false);
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    setWsLoading(true);
    setWorkspaces(undefined);
    void readWorkspaces({ node: effectiveNodeId, adapter: adapterId }, signal).then(rows => {
      if (!signal.aborted) setWorkspaces(rows);
    }).catch(() => {
      if (!signal.aborted) setWorkspaces([]);
    }).finally(() => {
      if (!signal.aborted) setWsLoading(false);
    });
    return () => controller.abort();
  }, [kind, effectiveNodeId, adapterId]);

  useEffect(() => {
    if (kind !== 'room') return;
    const controller = new AbortController();
    const { signal } = controller;
    setRoomsLoading(true);
    void listRooms('active', signal).then(res => {
      if (!signal.aborted) setRooms(res.rooms);
    }).catch(() => {
      if (!signal.aborted) setRooms([]);
    }).finally(() => {
      if (!signal.aborted) setRoomsLoading(false);
    });
    return () => controller.abort();
  }, [kind]);

  const webhook = scheduleMode === 'webhook';
  const topFreq = toTopFreq(scheduleMode);
  const timedMode = scheduleMode === 'daily' || scheduleMode === 'every_days' || scheduleMode === 'weekdays';
  const everyDaysNum = Number(everyDays);
  const validEveryDays = Number.isSafeInteger(everyDaysNum) && everyDaysNum >= 1 && everyDaysNum <= 365;
  const intervalNum = Number(interval);
  const validInterval = Number.isSafeInteger(intervalNum) && intervalNum >= 60;
  const validTime = TIME_RE.test(time);
  const validDays = days.length > 0 && days.every(d => Number.isInteger(d) && d >= 1 && d <= 7);
  const validSchedule = scheduleMode === 'daily' ? validTime
    : scheduleMode === 'every_days' ? (validTime && validEveryDays)
    : scheduleMode === 'weekdays' ? (validTime && validDays)
    : scheduleMode === 'interval_only' ? validInterval
    : true;

  const keepOrigThread = !!origThreadId && adapterId === origAdapterId && workspaceId === origWorkspaceId;
  const validTarget = kind === 'room'
    ? !!roomId.trim()
    : ((!!adapterId.trim() && !!workspaceId.trim()) || keepOrigThread);

  const timeout = Number(values.timeout_s);
  const validTimeout = Number.isSafeInteger(timeout) && timeout >= AUTOMATION_MIN_TIMEOUT_S;
  const canSave = !disabled && !!name.trim() && !!prompt.trim() && validSchedule && validTarget && validTimeout;

  function buildTarget(): Record<string, unknown> {
    if (kind === 'room') return { room_id: roomId.trim() };
    const next: Record<string, unknown> = {};
    if (origThread) {
      for (const [k, v] of Object.entries(origThread)) {
        if (!['node_id', 'adapter_id', 'workspace_id', 'thread_id', 'model', 'effort', 'inject_memory'].includes(k)) {
          next[k] = v;
        }
      }
    }
    if (effectiveNodeId && (origNodeId || adapterId.trim())) next.node_id = effectiveNodeId;
    if (adapterId.trim()) next.adapter_id = adapterId.trim();
    if (workspaceId.trim()) next.workspace_id = workspaceId.trim();
    if (keepOrigThread) next.thread_id = origThreadId;
    if (origModel) next.model = origModel;
    if (origEffort) next.effort = origEffort;
    if (injectMemory || memoryTouched || (origThread && 'inject_memory' in origThread)) {
      next.inject_memory = injectMemory;
    }
    return next;
  }

  function buildSchedule(): AutomationSchedule {
    const effectiveMobile = (mobileReady || preserveMobile) ? notifyMobile : false;
    const fbExtras: Partial<AutomationSchedule> = {};
    if (kind === 'thread') {
      fbExtras.fallback_on_429 = fallbackOn429;
      const chosenFallback = fallbackOn429 && fallbackAdapterId && fallbackAdapterId !== adapterId ? fallbackAdapterId : '';
      if (chosenFallback) {
        fbExtras.fallback_adapter_id = chosenFallback;
      } else if (rule?.schedule && 'fallback_adapter_id' in rule.schedule && rule.schedule.fallback_adapter_id) {
        fbExtras.fallback_adapter_id = null;
      }
    }
    if (scheduleMode === 'daily') {
      return { mode: 'daily', time, notify_desktop: notifyDesktop, notify_mobile: effectiveMobile, ...fbExtras };
    }
    if (scheduleMode === 'every_days') {
      return {
        mode: 'every_days', time, every_days: everyDaysNum,
        ...(anchorDate ? { anchor_date: anchorDate } : {}),
        notify_desktop: notifyDesktop, notify_mobile: effectiveMobile, ...fbExtras,
      };
    }
    if (scheduleMode === 'weekdays') {
      return {
        mode: 'weekdays', time, days: [...days].sort((a, b) => a - b),
        notify_desktop: notifyDesktop, notify_mobile: effectiveMobile, ...fbExtras,
      };
    }
    if (scheduleMode === 'interval_only') {
      return { mode: 'interval_only', notify_desktop: notifyDesktop, notify_mobile: effectiveMobile, ...fbExtras };
    }
    return { mode: 'webhook', notify_desktop: notifyDesktop, notify_mobile: effectiveMobile, ...fbExtras };
  }

  function toggleDay(day: number) {
    setDays(prev => prev.includes(day) ? prev.filter(d => d !== day) : [...prev, day].sort((a, b) => a - b));
  }

  function jumpToSettings(hash: string) {
    close();
    if (typeof location !== 'undefined') location.hash = hash;
  }

  const adapterMissing = !!adapterId && !adapters.some(a => a.id === adapterId);
  const fallbackAdapters = adapters.filter(a => a.id !== adapterId);
  const fallbackMissing = !!fallbackAdapterId && fallbackAdapterId !== adapterId
    && !fallbackAdapters.some(a => a.id === fallbackAdapterId);
  const workspaceList = workspaces ?? [];
  const workspaceMissing = !!workspaceId && !workspaceList.some(w => w.id === workspaceId);
  const roomList = rooms ?? [];
  const roomMissing = !!roomId && !roomList.some(r => r.id === roomId);

  return <Modal title={t(rule ? 'autoEdit' : 'autoCreate')} busy={disabled} close={close}>
    <form class="room-ui" onSubmit={async e => {
      e.preventDefault();
      if (!canSave) return;
      const field = secret.current;
      const schedule = buildSchedule();
      const interval_s = scheduleMode === 'webhook' ? null
        : scheduleMode === 'interval_only' ? intervalNum
        : scheduleMode === 'every_days' ? everyDaysNum * 86400
        : 86400;
      const saved = await save({
        name: name.trim(),
        enabled,
        trigger_kind: webhook ? 'webhook' : 'interval',
        interval_s,
        webhook_mode: webhook ? webhookMode : null,
        allow_tunnel: webhook && tunnel,
        target_kind: kind,
        target: buildTarget(),
        prompt_template: prompt,
        cooldown_s: Number(values.cooldown_s),
        max_concurrent: Number(values.max_concurrent),
        max_runs_per_hour: Number(values.max_runs_per_hour),
        timeout_s: timeout,
        schedule,
        secret: webhook ? (clear ? null : field?.value) : undefined,
      });
      if (saved && field) field.value = '';
    }}>
      <fieldset disabled={disabled} class="room-form stack">
        <div class="row spread wrap">
          <label class="field auto-grow"><span>{t('autoName')}</span>
            <input required value={name} placeholder={t('autoNamePlaceholder')} onInput={e => setName(e.currentTarget.value)}/>
          </label>
          <label class="row auto-enable-toggle">
            <input type="checkbox" role="switch" class="ios-switch" checked={enabled}
              onChange={e => setEnabled(e.currentTarget.checked)}/>
            <span>{t(enabled ? 'autoEnabled' : 'autoDisabled')}</span>
          </label>
        </div>

        <section class="room-tile stack">
          <strong>{t('autoSectionSchedule')}</strong>
          <div class="row wrap auto-seg" role="group" aria-label={t('autoSectionSchedule')}>
            {([
              ['daily', 'autoFreqDaily'],
              ['every_days', 'autoFreqEveryDays'],
              ['weekdays', 'autoFreqWeekdays'],
              ['advanced', 'autoFreqAdvanced'],
            ] as const).map(([key, labelKey]) => <button key={key} type="button" aria-pressed={topFreq === key}
              onClick={() => setScheduleMode(key === 'advanced' ? (webhook ? 'webhook' : 'interval_only') : key)}>
              {t(labelKey)}
            </button>)}
          </div>

          {scheduleMode === 'every_days' && <div class="stack">
            <div class="row wrap auto-pills">
              {DAY_INTERVAL_PRESETS.map(d => <button key={d} type="button" class="auto-pill"
                aria-pressed={everyDaysNum === d} onClick={() => setEveryDays(String(d))}>
                {t('autoEveryDaysUnit', { days: d })}
              </button>)}
            </div>
            <label class="field"><span>{t('autoEveryDaysLabel')}</span>
              <input type="number" required min={1} max={365} step={1} value={everyDays}
                onInput={e => setEveryDays(e.currentTarget.value)}/>
            </label>
          </div>}

          {scheduleMode === 'weekdays' && <div class="stack">
            <div class="row wrap auto-pills">
              <button type="button" class="auto-pill" aria-pressed={days.join(',') === '1,2,3,4,5'}
                onClick={() => setDays([1, 2, 3, 4, 5])}>{t('autoQuickWorkdays')}</button>
              <button type="button" class="auto-pill" aria-pressed={days.join(',') === '6,7'}
                onClick={() => setDays([6, 7])}>{t('autoQuickWeekends')}</button>
            </div>
            <div class="row wrap auto-day-grid" role="group" aria-label={t('autoFreqWeekdays')}>
              {ISO_DAYS.map(d => <button key={d} type="button" class="auto-pill" aria-pressed={days.includes(d)}
                onClick={() => toggleDay(d)}>{t(`autoDay_${d}` as Key)}</button>)}
            </div>
            {!validDays && <Notice error>{t('autoDayRequired')}</Notice>}
          </div>}

          {timedMode && <div class="stack">
            <div class="row wrap auto-time-row">
              <label class="field auto-time-field"><span>{t('autoTimeLabel')}</span>
                <input type="time" required value={time} onInput={e => setTime(e.currentTarget.value)}/>
              </label>
              <div class="row wrap auto-pills">
                {TIME_PRESETS.map(([value, labelKey]) => <button key={value} type="button" class="auto-pill"
                  aria-pressed={time === value} onClick={() => setTime(value)}>{t(labelKey)}</button>)}
              </div>
            </div>
          </div>}

          {topFreq === 'advanced' && <div class="stack">
            <div class="row wrap auto-seg" role="group" aria-label={t('autoTrigger')}>
              <button type="button" aria-pressed={scheduleMode === 'interval_only'}
                onClick={() => setScheduleMode('interval_only')}>{t('autoAdvLoop')}</button>
              <button type="button" aria-pressed={scheduleMode === 'webhook'}
                onClick={() => setScheduleMode('webhook')}>{t('autoAdvWebhook')}</button>
            </div>

            {scheduleMode === 'interval_only' && <div class="stack">
              <div class="row wrap auto-pills">
                {LOOP_PRESETS.map(([sec, labelKey]) => <button key={sec} type="button" class="auto-pill"
                  aria-pressed={intervalNum === sec} onClick={() => setIntervalValue(String(sec))}>{t(labelKey)}</button>)}
              </div>
              <label class="field"><span>{t('autoInterval')}</span>
                <input type="number" required min={60} step={1} value={interval}
                  onInput={e => setIntervalValue(e.currentTarget.value)}/>
              </label>
            </div>}

            {webhook && <div class="stack">
              <label class="field"><span>{t('autoMode')}</span>
                <select value={webhookMode} onChange={e => setWebhookMode(e.currentTarget.value as 'custom_v2' | 'github')}>
                  <option value="github">{t('autoMode_github')}</option>
                  <option value="custom_v2">{t('autoMode_custom_v2')}</option>
                </select>
              </label>
              <Receiver id={rule?.id} mode={webhookMode}/>
              <label class="row">
                <input type="checkbox" role="switch" class="ios-switch" checked={tunnel}
                  onChange={e => setTunnel(e.currentTarget.checked)}/>
                <span>{t('autoTunnel')}</span>
              </label>
              {tunnel && <p class="room-banner" role="alert">{t('autoTunnelRisk')}</p>}
              <label class="field"><span>{t('autoSecret')}</span>
                <input ref={secret} type="password" autoComplete="new-password" disabled={clear}
                  placeholder={rule ? t('autoKeep') : undefined}/>
              </label>
              {rule?.secret.configured && <label class="row">
                <input type="checkbox" checked={clear} onChange={e => setClear(e.currentTarget.checked)}/>
                <span>{t('autoClear')}</span>
              </label>}
            </div>}
          </div>}
        </section>

        <section class="room-tile stack">
          <strong>{t('autoSectionTarget')}</strong>
          <div class="row wrap auto-seg" role="group" aria-label={t('autoTargetKind')}>
            <button type="button" aria-pressed={kind === 'thread'} onClick={() => setKind('thread')}>
              {t('autoTarget_thread')}
            </button>
            <button type="button" aria-pressed={kind === 'room'} onClick={() => setKind('room')}>
              {t('autoTarget_room')}
            </button>
          </div>

          {kind === 'thread' ? <div class="stack">
            <div class="room-fields">
              <label class="field"><span>{t('autoPickAgent')}</span>
                <select value={adapterId} onChange={e => {
                  const next = e.currentTarget.value;
                  setAdapterId(next);
                  setWorkspaceId('');
                  if (fallbackAdapterId === next) setFallbackAdapterId('');
                }}>
                  <option value="">{t('select')}</option>
                  {adapterMissing && <option value={adapterId}>{agentDisplay(adapterId)}</option>}
                  {adapters.map(agent => <option key={agent.id} value={agent.id} disabled={agent.online === false}>
                    {agentDisplay(agent.id, agent.display_name)}
                  </option>)}
                </select>
              </label>
              <label class="field"><span>{t('autoPickWorkspace')}</span>
                {wsLoading ? <select disabled value=""><option value="">{t('autoLoadingWorkspaces')}</option></select>
                  : workspaceList.length > 0 || workspaceMissing ? <select value={workspaceId}
                    onChange={e => setWorkspaceId(e.currentTarget.value)}>
                    <option value="">{t('autoSelectWorkspace')}</option>
                    {workspaceMissing && <option value={workspaceId}>{workspaceId}</option>}
                    {workspaceList.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
                  </select> : <input value={workspaceId} placeholder={t('autoWorkspaceFallback')}
                    onInput={e => setWorkspaceId(e.currentTarget.value)}/>}
              </label>
            </div>
            {keepOrigThread && <small class="muted">{t('autoThreadKept', { id: origThreadId })}</small>}
            <div class="auto-notify-row">
              <label class="auto-notify-meta" for="auto-memory-switch">
                <strong>{t('autoMemory')}</strong>
                <small class="muted">{t('autoMemoryHint')}</small>
                <small class="muted">{t('autoMemoryExample')}</small>
              </label>
              <input id="auto-memory-switch" type="checkbox" role="switch" class="ios-switch" checked={injectMemory}
                onChange={e => { setMemoryTouched(true); setInjectMemory(e.currentTarget.checked); }}/>
            </div>
            <div class="auto-notify-row">
              <label class="auto-notify-meta" for="auto-fallback-429">
                <strong>{t('autoFallback429')}</strong>
                <small class="muted">{t('autoFallback429Hint')}</small>
              </label>
              <input id="auto-fallback-429" type="checkbox" role="switch" class="ios-switch" checked={fallbackOn429}
                onChange={e => setFallbackOn429(e.currentTarget.checked)}/>
            </div>
            {fallbackOn429 && <label class="field"><span>{t('autoFallbackAgent')}</span>
              <select id="auto-fallback-adapter" value={fallbackAdapterId}
                onChange={e => setFallbackAdapterId(e.currentTarget.value)}>
                <option value="">{t('autoFallbackAuto')}</option>
                {fallbackMissing && <option value={fallbackAdapterId}>{agentDisplay(fallbackAdapterId)}</option>}
                {fallbackAdapters.map(agent => <option key={agent.id} value={agent.id} disabled={agent.online === false}>
                  {agentDisplay(agent.id, agent.display_name)}
                </option>)}
              </select>
            </label>}
          </div> : <div class="stack">
            <label class="field"><span>{t('autoPickRoom')}</span>
              {roomsLoading ? <select disabled value=""><option value="">{t('autoLoadingRooms')}</option></select>
                : <select value={roomId} onChange={e => setRoomId(e.currentTarget.value)}>
                  <option value="">{t('select')}</option>
                  {roomMissing && <option value={roomId}>{roomId}</option>}
                  {roomList.map(r => <option key={r.id} value={r.id}>{r.title}</option>)}
                </select>}
            </label>
            {!roomsLoading && !roomList.length && !roomMissing && <small class="muted">{t('autoNoActiveRooms')}</small>}
          </div>}
        </section>

        <section class="room-tile stack auto-notify-card">
          <strong>{t('autoSectionNotify')}</strong>
          <div class="auto-notify-row">
            <label class="auto-notify-meta" for="auto-notify-desktop">
              <strong>{t('autoNotifyDesktop')}</strong>
              <small class="muted">{t('autoNotifyDesktopDesc')}</small>
            </label>
            <input id="auto-notify-desktop" type="checkbox" role="switch" class="ios-switch" checked={notifyDesktop}
              onChange={e => setNotifyDesktop(e.currentTarget.checked)}/>
          </div>
          <div class="auto-notify-row">
            <label class="auto-notify-meta" for="auto-notify-mobile">
              <strong>{t(mobileReady ? 'autoNotifyMobile' : 'autoNotifyMobileLocked')}</strong>
              {mobileReady ? <small class="muted">{t('autoNotifyMobileReadyDesc')}</small> : <div class="row wrap auto-notify-links">
                <button type="button" class="auto-link-btn" onClick={() => jumpToSettings('#settings/general')}>
                  {t('autoGoNotifyConfig')}
                </button>
                <button type="button" class="auto-link-btn" onClick={() => jumpToSettings('#settings/compute')}>
                  {t('autoGoMobileQr')}
                </button>
              </div>}
            </label>
            <input id="auto-notify-mobile" type="checkbox" role="switch" class="ios-switch"
              disabled={!mobileReady} checked={(mobileReady || preserveMobile) ? notifyMobile : false}
              onChange={e => setNotifyMobile(e.currentTarget.checked)}/>
          </div>
        </section>

        <label class="field"><span>{t('autoPrompt')}</span>
          <textarea rows={4} required value={prompt} placeholder={t('autoPromptPlaceholder')}
            onInput={e => setPrompt(e.currentTarget.value)}/>
        </label>

        <details class="room-fold">
          <summary>{t('autoAdvancedLimits')}</summary>
          <div class="room-fields">
            {limits.map(([key, min]) => <label key={key} class="field"><span>{t(`autoLimit_${key}`)}</span>
              <input type="number" required min={min} step={1} value={values[key]} aria-invalid={key === 'timeout_s' && !validTimeout}
                onInput={e => setValues({ ...values, [key]: e.currentTarget.value })}/>
            </label>)}
          </div>
        </details>
        {!validTimeout && <Notice error>{t('autoLimit_timeout_s')} ≥ {AUTOMATION_MIN_TIMEOUT_S}</Notice>}
        {error && <Notice error>{error}</Notice>}
        <div class="row wrap">
          <button class="primary" type="submit" disabled={!canSave}>{t('autoSave')}{disabled && '…'}</button>
          <button type="button" onClick={close}>{t('cancel')}</button>
        </div>
      </fieldset>
    </form>
  </Modal>;
}

type EditorState = { mode: 'new'; preset?: AutomationPreset } | { mode: 'edit'; rule: Automation };

export default function AutomationsView() {
  const demo = useStore(s => s.demo);
  const ready = useStore(s => !!s.mesh && !s.switching);
  const local = useStore(s => s.mesh?.can_check_update === true);
  const nodes = useStore(s => s.nodes);
  const epoch = useStore(s => s.epoch);
  const recovery = useStore(s => s.recovery);
  const [rules, setRules] = useState<Automation[]>();
  const [roomTitles, setRoomTitles] = useState<Record<string, string>>({});
  const [editor, setEditor] = useState<EditorState>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [runningId, setRunningId] = useState('');
  const [notice, setNotice] = useState('');
  const [revision, setRevision] = useState(0);
  const available = !demo && ready && local;
  const disabled = !available || busy;

  useEffect(() => {
    setRules(undefined); setRoomTitles({}); setEditor(undefined); setError(''); setNotice(''); setRunningId('');
  }, [epoch, available]);

  useEffect(() => {
    if (!available || busy || editor) return;
    const controller = new AbortController();
    const { signal } = controller;
    void listAutomations(signal).then(result => {
      if (signal.aborted) return;
      setRules(result.automations);
    }).catch(err => { if (!signal.aborted) setError(errorText(err)); });
    return () => controller.abort();
  }, [available, busy, editor, revision, recovery, epoch]);

  const hasNamedRoomRule = !!rules?.some(r => r.target_kind === 'room' && typeof r.target?.room_id === 'string' && r.target.room_id.trim());
  useEffect(() => {
    if (!available || !hasNamedRoomRule) return;
    const controller = new AbortController();
    const { signal } = controller;
    void listRooms('all', signal).then(result => {
      if (signal.aborted) return;
      const map: Record<string, string> = {};
      for (const row of result.rooms) map[row.id] = row.title;
      setRoomTitles(map);
    }).catch(() => {});
    return () => controller.abort();
  }, [available, hasNamedRoomRule, revision, epoch]);

  function isLive() {
    const state = getState();
    return state.epoch === epoch && !state.switching && !state.demo && state.mesh?.can_check_update === true;
  }

  async function write(
    operation: () => Promise<{ automation: Automation } | { removed: string }>,
    opts: { feedback?: string; silent?: boolean } = {},
  ) {
    if (disabled || !isLive()) return false;
    let end;
    setBusy(true); setError('');
    if (!opts.silent) setNotice('');
    try {
      end = beginWrite(epoch);
      const result = await operation();
      if (!isLive()) return false;
      setRules(rows => {
        if ('removed' in result) return rows?.filter(row => row.id !== result.removed);
        const saved = result.automation;
        return rows?.some(row => row.id === saved.id)
          ? rows.map(row => row.id === saved.id ? saved : row)
          : [saved, ...rows ?? []];
      });
      setEditor(undefined);
      if (!opts.silent && opts.feedback) setNotice(opts.feedback);
      setRevision(n => n + 1);
      return true;
    } catch (err) {
      setNotice('');
      if (isLive()) setError(errorText(err));
      return false;
    } finally { end?.(); setBusy(false); }
  }

  async function triggerRun(rule: Automation) {
    if (disabled || runningId || !isLive()) return;
    let end;
    setRunningId(rule.id); setError(''); setNotice('');
    try {
      end = beginWrite(epoch);
      await runAutomation(rule.id);
      if (!isLive()) return;
      setNotice(t('autoRunStarted', { name: rule.name }));
      setRevision(n => n + 1);
    } catch (err) {
      if (isLive()) setError(errorText(err));
    } finally { end?.(); setRunningId(''); }
  }

  const presets = automationPresets();

  return <section class="room-ui stack" aria-label={t('autoConsoleTitle')}>
    <header class="panel row spread wrap auto-header">
      <div class="stack auto-header-copy">
        <h1>{t('autoConsoleTitle')}</h1>
        <p class="muted auto-subtitle">{t('autoConsoleSubtitle')}</p>
      </div>
      <button class="primary" disabled={disabled} onClick={() => { setError(''); setNotice(''); setEditor({ mode: 'new' }); }}>
        {t('autoCreate')}
      </button>
    </header>
    {demo ? <Notice>{t('roomDemo')}</Notice> : !local ? <Notice>{t(ready ? 'autoLocalOnly' : 'readingData')}</Notice> : <>
      <div class="row wrap auto-templates" role="group" aria-label={t('autoTemplatesLabel')}>
        {presets.map(preset => <button key={preset.id} type="button" class="auto-template-pill" disabled={disabled}
          onClick={() => { setError(''); setNotice(''); setEditor({ mode: 'new', preset }); }}>
          + {t(preset.labelKey)}
        </button>)}
      </div>
      {error && !editor && <Notice error>{error}</Notice>}
      {!editor && notice && <small role="status">{notice}</small>}
      {!error && !rules?.length && <Notice>{t(rules ? 'autoEmpty' : 'readingData')}</Notice>}
      {rules?.map(rule => <article key={rule.id} class="panel stack">
        <div class="row wrap spread">
          <div class="stack auto-card-head">
            <div class="row wrap">
              <h2>{rule.name}</h2>
              <span class="room-badge">{formatSchedule(rule)}</span>
              <span class="room-badge">{formatTarget(rule, nodes, roomTitles)}</span>
              <span class="room-badge">{formatNotifyBadge(rule.schedule)}</span>
              {rule.target_kind === 'thread' && rule.target?.inject_memory === true &&
                <span class="room-badge">{t('autoMemoryBadge')}</span>}
              {rule.target_kind === 'thread' && rule.schedule?.fallback_on_429 === true &&
                <span class="room-badge">
                  {rule.schedule.fallback_adapter_id
                    ? t('autoFallbackBadgeNamed', { agent: agentDisplay(rule.schedule.fallback_adapter_id) })
                    : t('autoFallbackBadge')}
                </span>}
              {rule.trigger_kind === 'webhook' && <span class="room-badge" data-state={rule.secret.configured ? 'ok' : undefined}>
                {t(rule.secret.configured ? 'autoConfigured' : 'autoUnset')}
              </span>}
            </div>
            <div class="row wrap muted auto-card-meta">
              <span>{t('autoLast', { time: timestamp(rule.last_triggered_at) })}</span>
            </div>
          </div>
          <div class="row wrap">
            <button type="button" class="auto-run-btn" disabled={disabled || runningId === rule.id}
              onClick={() => void triggerRun(rule)}>
              ▶ {t(runningId === rule.id ? 'autoRunningNow' : 'autoRunNow')}
            </button>
            <label class="row"><input type="checkbox" role="switch" class="ios-switch"
              aria-label={t('autoToggle', { name: rule.name })}
              checked={rule.enabled} disabled={disabled} onChange={e => {
                const enabled = e.currentTarget.checked;
                e.currentTarget.checked = rule.enabled;
                void write(() => updateAutomation(rule.id, { enabled }), { silent: true });
              }}/></label>
            <button type="button" disabled={disabled} onClick={() => { setError(''); setNotice(''); setEditor({ mode: 'edit', rule }); }}>
              {t('autoEdit')}
            </button>
            <button type="button" class="room-danger" disabled={disabled} onClick={() => {
              if (window.confirm(t('autoDeleteConfirm', { name: rule.name }))) {
                void write(async () => { await deleteAutomation(rule.id); return { removed: rule.id }; }, { feedback: t('autoDeleted') });
              }
            }}>{t('roomDelete')}</button>
          </div>
        </div>
        {rule.trigger_kind === 'webhook' && <Receiver id={rule.id} mode={rule.webhook_mode}/>}
        {rule.allow_tunnel && <p class="room-banner">{t('autoTunnelRisk')}</p>}
        <History id={rule.id} revision={revision + recovery}/>
      </article>)}
      {editor && <RuleEditor
        rule={editor.mode === 'edit' ? editor.rule : undefined}
        preset={editor.mode === 'new' ? editor.preset : undefined}
        disabled={disabled} error={error}
        close={() => { setEditor(undefined); setError(''); }}
        save={data => write(
          () => editor.mode === 'new' ? createAutomation(data) : updateAutomation(editor.rule.id, data),
          { feedback: t('autoSaved') },
        )}/>}
    </>}
  </section>;
}
