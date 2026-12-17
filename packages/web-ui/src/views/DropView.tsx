import { t as tx, useScope } from '../i18n/drop';
import { useSyncExternalStore } from 'preact/compat';
import { useEffect, useRef, useState } from 'preact/hooks';
import type { CSSProperties } from '../kit';
import { errorText, MAX_MEDIA_SIZE } from '../api';
import { filesFromDrop, handoffDrop, readRecent } from '../dropApi';
import { queueHandoff } from '../handoff';
import { cancel, clearFinished, enqueue, getQueue, resume, stageLabel, subscribe } from '../drop';
import { getState, nodeAvailability, nodeIsOnline, selectCommander, selectDrop, useStore } from '../state';
import { formatTtl, isEphemeralNode, transportBadge } from '../fleetSeats';
import type { DropRecent } from '../types';
import { Notice, themeAsset } from '../ui';
import { useMedia } from '../kit';
import { Activity, Send, ShieldCheck, X } from '../icons';
import { Archive, ArrowLeftRight, ArrowUp, CheckCircle2, ChevronRight, Cloud, Cpu, FileText, Files, Film, FolderOpen, ImageIcon, Monitor, Music, Radio, RefreshCw, Search, UploadCloud } from '../IconsExtra';
import { RefreshButton } from '../RefreshButton';
import { SegmentedSwitch } from '../SegmentedSwitch';
import { nodeRtt } from '../hud';
import { DropClips, DropOutbox, DropShareFeedback, useDropShares } from './DropExchange';
import '../ops.css';
import '../replyReader.css';

function splitSize(bytes: number): [string, string] {
  let u = 0, v = Math.max(0, bytes);
  while (v >= 1024 && u < 4) { v /= 1024; u++; }
  return [String(+v.toFixed(u > 2 ? 2 : u > 0 ? 1 : 0)), ['B', 'KB', 'MB', 'GB', 'TB'][u]];
}
const formatSize = (bytes: number) => splitSize(bytes).join(' ');

function FileMark({ name }: { name: string }) {
  const ext = (name.includes('.') ? name.split('.').pop() || '' : '').toLowerCase();
  if (['zip', 'rar', '7z', 'gz', 'tar'].includes(ext)) return <span class="f-mark" style={{ '--mark': '#c593ff' } as CSSProperties}><Archive size={17}/></span>;
  if (['wav', 'flac', 'mp3', 'm4a', 'ogg'].includes(ext)) return <span class="f-mark" style={{ '--mark': '#ff8ac4' } as CSSProperties}><Music size={17}/></span>;
  if (['png', 'webp', 'jpg', 'jpeg', 'gif', 'svg', 'psd'].includes(ext)) return <span class="f-mark" style={{ '--mark': '#75d4ff' } as CSSProperties}><ImageIcon size={17}/></span>;
  if (['mp4', 'mov', 'webm', 'mkv'].includes(ext)) return <span class="f-mark" style={{ '--mark': '#fdaf85' } as CSSProperties}><Film size={17}/></span>;
  if (['pdf', 'docx', 'doc', 'xlsx', 'csv', 'json', 'md', 'txt'].includes(ext)) return <span class="f-mark" style={{ '--mark': '#88acff' } as CSSProperties}><FileText size={17}/></span>;
  return <span class="f-mark" style={{ '--mark': '#bfb0dc' } as CSSProperties}><Files size={17}/></span>;
}

function DeviceGlyph({ src, remote, cloud }: { src?: string | null; remote?: boolean; cloud?: boolean }) {
  const url = themeAsset(src);
  const [failed, setFailed] = useState('');
  const Glyph = cloud ? Cloud : remote ? Monitor : Cpu;
  return <span>{url && failed !== url ? <img class="node-image" src={url} alt="" onError={() => setFailed(url)}/> : <Glyph size={22}/>}</span>;
}

export function airlockLabel(name?: string) {
  const chars = Array.from(name?.trim() || '—');
  if (chars.length <= 14) return chars.join('');
  const words = chars.join('').split(/\s+/);
  let compact = '';
  for (const word of words) {
    const next = compact ? compact + ' ' + word : word;
    if (Array.from(next).length > 13) break;
    compact = next;
  }
  return (compact || chars.slice(0, 13).join('')) + '…';
}

function AirlockArt({ source, target, ephemeral }: { source?: string; target?: string; ephemeral?: boolean }) {
  const hl = ephemeral ? '#ffba6b' : 'var(--accent)';
  const out = ephemeral ? '#ffba6b' : 'var(--in)';
  return <svg className="airlock-svg" width={310} height={172} viewBox="0 0 310 172" fill="none" aria-hidden="true">
    <path d="M28 24H268L284 40V148H44L28 132Z" stroke="var(--hair)" strokeWidth="1" opacity=".55"/>
    <path d="M22 38V20H40M290 134V152H272" stroke={hl} strokeWidth="1.6" opacity=".85"/>
    <path d="M56 154H254M76 150V158M116 151V157M155 148V160M194 151V157M234 150V158" stroke="var(--cad)" strokeWidth="1.1" opacity=".5"/>
    <g className="al-ring">
      <circle cx="155" cy="86" r="54" stroke="var(--cad)" strokeWidth="1.1" strokeDasharray="18 8 4 8" opacity=".65"/>
      <circle cx="155" cy="86" r="42" stroke={hl} strokeWidth="1.4" strokeDasharray="48 18 10 18" opacity=".8"/>
    </g>
    <path d="M125 56H179L189 66V116H135L125 106Z" fill={`color-mix(in srgb,${hl} 13%,var(--panel))`} stroke={hl} strokeWidth="1.4"/>
    <path d="M135 64H174L181 71V108H142L135 101Z" stroke="var(--second)" strokeWidth="1" opacity=".65"/>
    <g className="al-pulse">
      <path d="M155 62L169 76H160V98H150V76H141Z" fill={hl}/>
      <path d="M143 105H167" stroke={out} strokeWidth="2.2"/>
    </g>
    <path d="M46 86H106M204 86H264" stroke={out} strokeWidth="1.2" strokeDasharray="3 4" opacity=".72"/>
    <polygon points="106,82 110,86 106,90 102,86" fill={hl}/>
    <polygon points="204,82 208,86 204,90 200,86" fill={out}/>
    <text x="45" y="78" fill="var(--muted)" fontSize="8.5" fontFamily="var(--mono)" letterSpacing=".15">{airlockLabel(source)}</text>
    <text x="265" y="78" fill={ephemeral ? '#ffba6b' : 'var(--muted)'} fontSize="8.5" fontFamily="var(--mono)" letterSpacing=".15" textAnchor="end">{airlockLabel(target)}</text>
  </svg>;
}

function RateSpark({ values }: { values: number[] }) {
  const max = Math.max(1, ...values);
  const step = 120 / Math.max(1, values.length - 1);
  const pts = values.map((v, i) => `${(i * step).toFixed(1)},${(38 - (v / max) * 32).toFixed(1)}`).join(' ');
  const area = `0,40 ${pts} 120,40`;
  return <svg className="mini-rate" viewBox="0 0 120 40" preserveAspectRatio="none" aria-hidden="true">
    <polygon points={area} fill="color-mix(in srgb,var(--mint-ink) 16%,transparent)"/>
    <polyline points={pts} fill="none" stroke="var(--mint-ink)" strokeWidth="1.7" strokeLinejoin="round"/>
  </svg>;
}

type RecordMode = 'sent' | 'directory';
type RecordTab = RecordMode | 'outbox';
type FileRecord = { id: string; name: string; size: number; time: number; node?: string };
export function dropRecordRows(mode: RecordMode, sent: FileRecord[], directory: FileRecord[], query: string) {
  const filter = query.trim().toLocaleLowerCase();
  return (mode === 'sent' ? sent : directory).filter(row => row.name.toLocaleLowerCase().includes(filter))
    .sort((a, b) => b.time - a.time);
}

export default function DropView() {
  useScope();
  const mobile = useMedia('(max-width:890px)');
  const nodes = useStore(state => state.nodes);
  const selected = useStore(state => state.dropNode);
  const epoch = useStore(state => state.epoch);
  const self = useStore(state => state.mesh?.self?.id);
  const icons = useStore(state => state.theme.node_icons);
  const demo = useStore(state => state.demo);
  const switching = useStore(state => state.switching);
  const jobs = useSyncExternalStore(subscribe, getQueue);
  const source = (demo ? nodes[0] : nodes.find(row => row.id === self)) ?? nodes[0];
  const dropNodes = nodes.filter(row => row.drop_enabled);
  const node = dropNodes.find(row => row.id === selected);
  const canSend = Boolean(node && node.online !== false);
  const done = jobs.filter(row => row.node === selected && row.receipt).length;
  const autoShares = jobs.filter(row => row.node === selected && row.shareState === 'shared').length;
  const fileInput = useRef<HTMLInputElement>(null);
  const folderInput = useRef<HTMLInputElement>(null);
  const [error, setError] = useState('');
  const [drag, setDrag] = useState(false);
  const [loadedRecent, setRecent] = useState<{ node: string; data: DropRecent }>();
  const recent = loadedRecent?.node === selected ? loadedRecent?.data : undefined;
  const [recentError, setRecentError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [recordMode, setRecordMode] = useState<RecordTab>('directory');
  const [autoShareScope, setAutoShareScope] = useState('');
  const shareScope = JSON.stringify([epoch, selected]);
  const shares = useDropShares(selected, epoch, canSend, demo, switching, refresh, autoShares);
  const alsoShare = shares.writable && autoShareScope === shareScope;
  const [query, setQuery] = useState('');
  const [searchOpen, setSearchOpen] = useState(false);
  const [openRow, setOpenRow] = useState<string | null>(null);
  const [handoffTarget, setHandoffTarget] = useState('');
  const [handoffBusy, setHandoffBusy] = useState('');
  const [rates, setRates] = useState<number[]>(() => Array(16).fill(0));
  const sending = jobs.find(row => row.stage === 'sending');
  const speed = sending?.speed ?? 0;
  useEffect(() => { setRates(Array(16).fill(0)); }, [epoch]);
  useEffect(() => { setRates(rows => [...rows.slice(-15), speed]); }, [sending?.id, sending?.sent, speed]);

  const delivered = jobs.flatMap(row => row.receipt ? [{ id: `receipt/${row.id}`, name: row.receipt.name,
    size: row.receipt.size, time: row.receipt.saved_at, node: row.nodeName, nodeId: row.node }] : []);
  const directory = (recent?.files ?? []).map(file => ({ ...file, id: `file/${selected}/${file.name}`, time: file.mtime, node: node?.name, nodeId: selected }));
  const receipts = recordMode === 'outbox' ? [] : dropRecordRows(recordMode, delivered, directory, mobile ? '' : query) as (typeof delivered[number])[];
  const agentNodes = nodes.filter(row => row.online !== false && row.adapters.some(a => a.online !== false && a.capabilities?.media !== false));
  const chosenTarget = agentNodes.find(row => row.id === handoffTarget) ?? agentNodes.find(row => row.id === selected) ?? agentNodes[0];
  const chosenAdapter = chosenTarget?.adapters.find(a => a.online !== false && a.capabilities?.media !== false);

  async function sendToCommander(row: typeof delivered[number]) {
    const srcId = row.nodeId || selected;
    if (!srcId || !chosenTarget || !chosenAdapter || handoffBusy) return;
    setHandoffBusy(row.id); setError('');
    try {
      const saved = await handoffDrop({ source_node_id: srcId, target_node_id: chosenTarget.id, filename: row.name });
      queueHandoff({ targetNode: saved.target_node_id, targetAdapter: chosenAdapter.id, media_id: saved.media_id, name: saved.name, size: saved.size, mime: saved.mime, mode: saved.mode });
      selectCommander({ node: chosenTarget.id, adapter: chosenAdapter.id, workspace: '', thread: '' });
      location.hash = '#commander';
    } catch (err) { setError(errorText(err)); }
    finally { setHandoffBusy(''); }
  }

  useEffect(() => {
    setRecent(undefined);
    setRecentError('');
    if (!selected) return;
    const abort = new AbortController();
    void readRecent(selected, abort.signal).then(rows => { if (!abort.signal.aborted) setRecent({ node: selected, data: rows }); })
      .catch(error => { if (!abort.signal.aborted) setRecentError(errorText(error)); });
    return () => abort.abort();
  }, [selected, epoch, done, refresh]);

  function add(files: File[]) {
    if (!node || !canSend) throw new Error(tx('drop.errSelectOnlineNode'));
    const available = getState().nodes.some(row => row.id === node.id && row.online !== false && row.drop_enabled);
    if (!available) throw new Error(tx('drop.errNodeUnavailable'));
    enqueue(node.id, node.name, files, epoch, alsoShare);
  }

  function pickFiles(files: FileList | null) {
    setError('');
    try { add(Array.from(files ?? [])); } catch (error) { setError(errorText(error)); }
  }

  const targetCloud = isEphemeralNode(node);
  const targetBadge = node ? transportBadge(node, source?.id === node.id) : 'TS';
  const route = demo ? 'P2P · SIM'
    : source?.id === node?.id && node ? tx('drop.localDirect')
    : targetCloud ? ('COLAB REVERSE' + (node?.ephemeral?.expires_at ? ' · ' + formatTtl(node.ephemeral.expires_at) : ''))
    : node ? nodeAvailability(node) + ' · RTT ' + nodeRtt(node.rtt_ms) : tx('drop.waitingTarget');
  const sentTotal = jobs.reduce((sum, job) => sum + job.sent, 0);
  const [sentNum, sentUnit] = splitSize(sentTotal);
  const recvFiles = recent?.files ?? [];
  const recvBytes = recvFiles.reduce((sum, file) => sum + file.size, 0);
  const [recvNum, recvUnit] = splitSize(recvBytes);
  const shareToggle = <div class="drop-exchange-stack drop-share-option">
    <label class="row"><input type="checkbox" checked={alsoShare} disabled={!shares.writable}
      onChange={event => setAutoShareScope(event.currentTarget.checked ? shareScope : '')}/>{tx('drop.alsoShare')}</label>
    {!shares.writable && <small class="muted">{tx(demo ? 'drop.demoWritesDisabled' : shares.loading ? 'drop.outboxLoading'
      : shares.unsupported ? 'drop.outboxUnsupported' : canSend ? 'drop.outboxUnavailable' : 'drop.shareNeedsNode')}</small>}
  </div>;
  const recordTabs = <div class="log-tabs drop-record-tabs" role="group" aria-label={tx('drop.filterSourceAria')}>
    <button type="button" aria-pressed={recordMode === 'sent'} onClick={() => setRecordMode('sent')}>
      {mobile ? tx('drop.tabSentCount', { count: delivered.length }) : tx('drop.tabSent')}</button>
    <button type="button" aria-pressed={recordMode === 'directory'} onClick={() => setRecordMode('directory')}>
      {mobile ? tx('drop.tabDirCount', { count: recvFiles.length }) : tx('drop.tabDirectory')}</button>
    <button type="button" aria-pressed={recordMode === 'outbox'} onClick={() => setRecordMode('outbox')}>{tx('drop.tabOutbox')}</button>
  </div>;
  const outbox = <DropOutbox key={shareScope} node={selected} shares={shares} online={canSend} demo={demo}
    query={mobile ? '' : query} formatSize={formatSize}/>;
  const clips = <DropClips key={epoch} epoch={epoch} demo={demo} switching={switching}/>;
  const shareFile = (name: string) => <button type="button" class="drop-share-file"
    disabled={!shares.writable || shares.busy} onClick={() => void shares.share(name)}>{tx('drop.shareToOutbox')}</button>;

  if (mobile) {
    const activeJob = jobs.find(j => j.stage === 'sending' || j.stage === 'queued');
    const failedJobs = jobs.filter(j => j.stage === 'failed');
    const clearable = jobs.some(row => !row.resumeSessionId && row.shareState !== 'pending' && ['done', 'failed', 'cancelled'].includes(row.stage));
    const pct = activeJob ? Math.round((activeJob.sent / Math.max(1, activeJob.size)) * 100) : 0;
    const mobileRows = receipts;
    return <section class="desk-surface channel-surface transfer-surface war-deck mobile-drop-deck" aria-label={tx('drop.surfaceAria')}>
      <div class={'desk-title war-banner' + (activeJob ? ' is-active' : '')} style={{ '--unit': '#5cd2ff' } as CSSProperties}>
        <Send className="war-banner-art" size={34}/>
        <div class="war-banner-copy">
          <small><Radio size={11}/> {tx('drop.bannerLabel')}</small>
          <h2><Send size={17}/>{tx('drop.mobileTitle')}</h2>
        </div>
      </div>
      <p class="muted drop-policy">{tx('drop.sharePolicy')}</p>
      <div class="drop-controls">
        {dropNodes.length > 0 && (dropNodes.length <= 2 ? <SegmentedSwitch kind="host" label={tx('drop.targetDeviceAria')} count={dropNodes.length}
          active={Math.max(0, dropNodes.findIndex(r => r.id === selected))}>
          {dropNodes.map(row => <button key={row.id} type="button" disabled={Boolean(activeJob)} aria-pressed={row.id === selected}
            data-online={nodeIsOnline(row)} onClick={() => { selectDrop(row.id); setError(''); }}><i aria-hidden="true"/>{row.name}</button>)}
        </SegmentedSwitch> : <div class="drop-pill-strip" role="group" aria-label={tx('drop.targetDeviceAria')}>
          {dropNodes.map(row => {
            const cloud = isEphemeralNode(row);
            return <button key={row.id} type="button" disabled={Boolean(activeJob)} aria-pressed={row.id === selected}
              class={cloud ? 'is-cloud' : undefined} data-online={nodeIsOnline(row)}
              onClick={() => { selectDrop(row.id); setError(''); }}>
              <i aria-hidden="true"/>{row.name}<small>{transportBadge(row, source?.id === row.id)}</small>
            </button>;
          })}
        </div>)}
        <span class="drop-cap-tag"><ShieldCheck size={12}/>{tx('drop.streamCapTag')}</span>
      </div>
      {shareToggle}
      <input ref={fileInput} type="file" hidden multiple disabled={!canSend} onChange={e => { pickFiles(e.currentTarget.files); e.currentTarget.value = ''; }}/>
      <button type="button" class={'drop-zone' + (activeJob ? ' is-busy' : '')} disabled={!canSend || Boolean(activeJob)}
        onClick={() => fileInput.current?.click()}>
        <UploadCloud size={30}/>
        <strong>{activeJob ? tx('drop.sendingPct', { pct }) : tx('drop.tapToSend', { node: node?.name ?? tx('drop.targetNodeFallback') })}</strong>
        <small>{activeJob ? `${activeJob.name} · ${activeJob.speed.toFixed(1)} MiB/s` : tx('drop.mobileSubHint')}</small>
        {activeJob && <span class="drop-bar"><i style={{ width: pct + '%' }}/></span>}
      </button>
      {activeJob && <button type="button" class="war-mini-btn" aria-label={tx('drop.cancelTransfer', { name: activeJob.name })}
        onClick={() => void cancel(activeJob, epoch).catch(err => setError(errorText(err)))}>{tx('drop.cancel')}</button>}
      {!!failedJobs.length && <div class="mobile-drop-queue" role="region" aria-label={tx('drop.failedQueueAria')}>
        {failedJobs.map(row => {
          const rowPct = Math.min(100, Math.round((row.sent / Math.max(1, row.size)) * 100));
          const canResume = Boolean(row.resumeSessionId) && dropNodes.some(n => n.id === row.node && n.online !== false);
          return <article key={row.id} class="mobile-drop-job">
            <div class="mobile-drop-job-head">
              <FileMark name={row.receipt?.name || row.name}/>
              <div class="mobile-drop-job-copy">
                <strong>{row.receipt?.name || row.name}</strong>
                <small>{rowPct}% · {formatSize(row.sent)} / {formatSize(row.size)} · {row.message || stageLabel(row.stage)}</small>
              </div>
            </div>
            <div class="mobile-drop-job-ops">
              {row.resumeSessionId && <button type="button" class="war-mini-btn" disabled={!canResume}
                onClick={() => { try { setError(''); resume(row, epoch); } catch (err) { setError(errorText(err)); } }}>{tx('drop.resumeTransfer')}</button>}
              <button type="button" class="war-mini-btn"
                onClick={() => void cancel(row, epoch).catch(err => setError(errorText(err)))}>{row.resumeSessionId ? tx('drop.cancelResume') : tx('drop.remove')}</button>
            </div>
          </article>;
        })}
        {clearable && <button type="button" class="war-mini-btn" onClick={clearFinished}>{tx('drop.clearFinishedMobile')}</button>}
      </div>}
      {error && <p class="drop-err" role="alert">{error}</p>}
      {jobs.filter(row => row.shareState === 'failed').map(row => <Notice key={row.id}>{tx('drop.autoShareFailed', { name: row.receipt?.name ?? row.name })}</Notice>)}
      <div class="drop-receipts">
        <div class="war-side-head">
          {recordTabs}
          {recordMode !== 'sent' && <RefreshButton disabled={!selected} onClick={() => setRefresh(v => v + 1)}><RefreshCw size={12}/></RefreshButton>}
        </div>
        <DropShareFeedback shares={shares}/>
        {recordMode === 'directory' && agentNodes.length > 1 && <div class="mobile-handoff-bar">
          <small>{tx('drop.handoffTarget')}</small>
          <select aria-label={tx('drop.handoffTargetAria')} value={chosenTarget?.id ?? ''} onChange={e => setHandoffTarget(e.currentTarget.value)}>
            {agentNodes.map(r => <option key={r.id} value={r.id}>{r.name}</option>)}
          </select>
        </div>}
        {recordMode === 'outbox' ? outbox : mobileRows.length ? <ul class="transfer-files drop-mobile-files">{mobileRows.map(r => <li key={r.id}>
          <FileMark name={r.name}/>
          <div><strong>{r.name}</strong><small>{formatSize(r.size)} · {r.node || node?.name || '—'} · {new Date(r.time * 1000).toLocaleTimeString('zh-CN')}</small></div>
          {recordMode === 'directory' && <div class="drop-exchange-actions row wrap">
            {shareFile(r.name)}
            {chosenTarget && r.size <= MAX_MEDIA_SIZE && <button type="button" class="war-mini-btn" disabled={Boolean(handoffBusy)}
              onClick={() => void sendToCommander(r)}>{handoffBusy === r.id ? tx('drop.handoffBusy') : tx('drop.sendToCommander')}</button>}
          </div>}
        </li>)}</ul> : <div class="drop-empty"><Files size={26}/><span>{recordMode === 'directory' && recentError ? recentError : recordMode === 'directory' && selected && !recent ? tx('drop.loadingDir') : tx('drop.mobileEmptyHint')}</span></div>}
        {recordMode === 'directory' && recent?.truncated && <Notice>{tx('drop.recentTruncated')}</Notice>}
      </div>
      {clips}
    </section>;
  }

  return <section class="freight" aria-label={tx('drop.surfaceAria')}>
    <section class="readiness">
      <div class="read-link">
        <div class="read-device">
          <DeviceGlyph src={source && (icons?.[source.id] ?? source.icon)}/>
          <div><b>{source?.name ?? tx('drop.currentTerminal')}</b><small>{tx('drop.localHost')}</small></div>
        </div>
        <div class="read-route">
          <b>{source?.id === node?.id && node ? 'LOCAL' : targetBadge === 'COLAB' ? 'COLAB' : targetBadge === 'LAN' ? 'LAN Direct' : 'Tailscale'}</b>
          <div class="peer-line"><i/><ArrowLeftRight size={16}/><i/></div>
          <small><i style={{ background: targetCloud ? '#ffba6b' : canSend ? 'var(--mint-ink)' : 'var(--subtle)' }}/>{route}</small>
        </div>
        <div class={'read-device sink' + (targetCloud ? ' is-cloud' : '')}>
          <DeviceGlyph src={node && (icons?.[node.id] ?? node.icon)} remote cloud={targetCloud}/>
          <div><b>{node?.name ?? '—'}</b><small title={targetCloud ? '/content/hyperade-drop/' : undefined}>{targetCloud ? tx('drop.colabTempDir') : canSend ? tx('drop.peerOnline') : tx('drop.targetNodeFallback')}</small></div>
        </div>
      </div>
      <div class="read-meters">
        <div class="read-metric out">
          <small><ArrowUp size={13}/>{tx('drop.statSent')}</small>
          <strong>{sentNum} <em>{sentUnit}</em></strong>
        </div>
        <div class="read-metric in">
          <small><FolderOpen size={13}/>{tx('drop.tabDirCount', { count: recvFiles.length })}</small>
          <strong>{recent ? <>{recvNum} <em>{recvUnit}</em></> : '—'}</strong>
        </div>
        <div class="read-metric instant">
          <div>
            <small><Activity size={13}/>{tx('drop.statSpeed')}</small>
            <strong>{speed.toFixed(1)} <em>MB/s</em></strong>
          </div>
          <RateSpark values={rates}/>
        </div>
      </div>
    </section>

    <div class="freight-work">
      <section class="shipment" aria-label={tx('drop.sendFiles')}>
        <div class="freight-title">
          <h2>{tx('drop.mobileTitle')}</h2>
          {dropNodes.length <= 2 && <div class="freight-target-bar" role="group" aria-label={tx('drop.receiverNodesAria')}>
            {dropNodes.map(row => {
              const cloud = isEphemeralNode(row);
              const badge = transportBadge(row, source?.id === row.id);
              return <button key={row.id} type="button" class={cloud ? 'is-cloud' : undefined}
                aria-pressed={row.id === selected}
                onClick={() => { selectDrop(row.id); setError(''); }}>
                <i class={'t-dot' + (row.online === false ? ' off' : cloud ? ' cloud' : '')}/>
                → {row.name}<small>{badge}</small>{row.online === false ? tx('drop.offlineSuffix') : ''}
              </button>;
            })}
            {!dropNodes.length && <small>{tx('drop.noReceiverNodes')}</small>}
          </div>}
          <i/>
          <div class="airlock-ops">
            <span class="drop-engine"><i style={{ background: canSend ? 'var(--mint-ink)' : 'var(--subtle)' }}/>{canSend ? tx('drop.streamReady') : tx('drop.waitingConnect')}</span>
            <button type="button" class="airlock-btn" disabled={!canSend} onClick={() => folderInput.current?.click()}><FolderOpen size={11}/>{tx('drop.pickFolder')}</button>
          </div>
        </div>
        <p class="muted drop-policy">{tx('drop.sharePolicy')}</p>
        {dropNodes.length >= 3 && <div class="freight-target-bar is-row" role="group" aria-label={tx('drop.receiverNodesAria')}>
          {dropNodes.map(row => {
            const cloud = isEphemeralNode(row);
            const badge = transportBadge(row, source?.id === row.id);
            return <button key={row.id} type="button" class={cloud ? 'is-cloud' : undefined}
              aria-pressed={row.id === selected}
              onClick={() => { selectDrop(row.id); setError(''); }}>
              <i class={'t-dot' + (row.online === false ? ' off' : cloud ? ' cloud' : '')}/>
              → {row.name}<small>{badge}</small>{row.online === false ? tx('drop.offlineSuffix') : ''}
            </button>;
          })}
        </div>}

        {error && <Notice error>{error}</Notice>}
        {shareToggle}
        <div class="send-deck">
          <input ref={fileInput} type="file" multiple hidden disabled={!canSend} onChange={e => { pickFiles(e.currentTarget.files); e.currentTarget.value = ''; }}/>
          <input ref={folderInput} type="file" {...{ webkitdirectory: '' }} multiple hidden disabled={!canSend} onChange={e => { pickFiles(e.currentTarget.files); e.currentTarget.value = ''; }}/>
          <button class="drop-pad" type="button" disabled={!canSend} onClick={() => fileInput.current?.click()} data-drag={drag}
            onDragOver={e => { e.preventDefault(); if (e.dataTransfer) e.dataTransfer.dropEffect = canSend ? 'copy' : 'none'; if (canSend) setDrag(true); }}
            onDragLeave={e => { if (!(e.relatedTarget instanceof Node) || !e.currentTarget.contains(e.relatedTarget)) setDrag(false); }}
            onDrop={e => {
              e.preventDefault(); setDrag(false); setError('');
              if (!e.dataTransfer || !canSend) return;
              void filesFromDrop(e.dataTransfer).then(files => { if (!files.length) throw new Error(tx('drop.errNoFiles')); add(files); })
                .catch(err => setError(errorText(err)));
            }}>
            <svg class="dash-cut" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
              <rect x=".5" y="1" width="99" height="98" fill="none" stroke="currentColor" strokeWidth="1.2" strokeDasharray="6 6" vectorEffect="non-scaling-stroke"/>
            </svg>
            <AirlockArt source={source?.name} target={node?.name} ephemeral={targetCloud}/>
            <strong>{!canSend ? tx('drop.waitingStreamReady') : drag ? tx('drop.releaseToSend', { node: node?.name ?? tx('drop.targetNodeFallback') }) : tx('drop.dropZonePrompt')}</strong>
            <span>{drag ? tx('drop.dragSubHint') : targetCloud ? tx('drop.sendToColabHint', { node: node?.name ?? 'Colab' }) : tx('drop.sendToNodeHint', { node: node?.name ?? tx('drop.targetNodeFallback') })}</span>
            <span class="drop-cap-pill"><b>{tx('drop.streamLabel')}</b>{tx('drop.streamLimitHint')}</span>
            <b><FolderOpen size={16}/>{tx('drop.pickFiles')}</b>
          </button>

          <div class="job-bin" data-empty={!jobs.length}>
            <div class="jobs-head">
              <Activity size={14}/>
              <strong>{tx('drop.queueTitle')}</strong>
              <b>{jobs.length}</b>
              {jobs.some(row => !row.resumeSessionId && row.shareState !== 'pending' && ['done', 'failed', 'cancelled'].includes(row.stage))
                ? <button type="button" class="airlock-btn" onClick={clearFinished}>{tx('drop.clearCompleted')}</button>
                : <span>{jobs.length ? tx('drop.queueActiveHint') : tx('drop.queueIdleHint')}</span>}
            </div>
            {!!jobs.length && <div class="job-stack stack" role="region" aria-label={tx('drop.jobsRegionAria')} tabIndex={0}>
              {jobs.map(row => {
                const pct = Math.min(100, Math.round((row.sent / Math.max(1, row.size)) * 100));
                return <article class="transit-job" key={row.id}>
                  <div class="job-cap">
                    <FileMark name={row.receipt?.name || row.name}/>
                    <strong title={row.receipt?.name || row.name}>{row.receipt?.name || row.name}</strong>
                    <span class="job-node-tag">→ {row.nodeName}</span>
                    {row.stage === 'failed' && row.resumeSessionId && <button type="button" aria-label={tx('drop.resumeTransfer')} title={tx('drop.resumeTransfer')}
                      disabled={!dropNodes.some(n => n.id === row.node && n.online !== false)}
                      onClick={() => { try { resume(row, epoch); } catch (err) { setError(errorText(err)); } }}><RefreshCw size={13}/></button>}
                    {(row.stage === 'sending' || row.stage === 'queued' || (row.stage === 'failed' && row.resumeSessionId)) &&
                      <button type="button" aria-label={tx('drop.cancelTransfer', { name: row.name })} title={tx('drop.cancel')}
                        onClick={() => void cancel(row, epoch).catch(err => setError(errorText(err)))}><X size={13}/></button>}
                  </div>
                  <div class="line-meter"><i style={{ width: pct + '%' }}/></div>
                  <div class="job-status">
                    <b>{pct}%</b>
                    <span>{formatSize(row.sent)} / {formatSize(row.size)}</span>
                    <small>{row.stage === 'sending' ? `${row.speed.toFixed(1)} MB/s` : row.message || stageLabel(row.stage)}</small>
                  </div>
                  {row.shareState === 'failed' && <Notice>{tx('drop.autoShareFailed', { name: row.receipt?.name ?? row.name })}</Notice>}
                </article>;
              })}
            </div>}
          </div>
        </div>
      </section>

      <section class="flight-log" aria-label={tx('drop.historyAria')}>
        <div class="freight-title drop-history-head">
          <h2>{tx('drop.historyTitle')}</h2>
          <i/>
          {recordTabs}
          {searchOpen
            ? <div class="file-search"><Search size={13}/><input autoFocus value={query} onInput={e => setQuery(e.currentTarget.value)} placeholder={tx('drop.searchPlaceholder')}/><button type="button" aria-label={tx('drop.closeSearch')} onClick={() => { setQuery(''); setSearchOpen(false); }}><X size={13}/></button></div>
            : <button type="button" class="query-go" aria-label={tx('drop.searchHistoryAria')} onClick={() => setSearchOpen(true)}><Search size={14}/></button>}
          <RefreshButton disabled={!selected} onClick={() => setRefresh(v => v + 1)}><RefreshCw size={13}/></RefreshButton>
        </div>

        <DropShareFeedback shares={shares}/>
        {recordMode === 'outbox' ? outbox : <div class="log-box">
          <div class="log-grid log-columns">
            <span>{tx('drop.colFileName')}</span><span>{tx('drop.colSize')}</span><span>{tx('drop.colDirection')}</span><span>{tx('drop.colStatus')}</span><span>{tx('drop.colTime')}</span><span/>
          </div>
          <ul class="log-scroll">
            {receipts.length ? receipts.map(row => {
              const open = openRow === row.id;
              const t = new Date(row.time * 1000);
              const hhmm = `${String(t.getHours()).padStart(2, '0')}:${String(t.getMinutes()).padStart(2, '0')}`;
              const which = recordMode === 'sent' ? 'out' : 'in';
              return <li key={row.id} class="log-row" data-which={which} data-open={open}>
                <button type="button" class="log-grid log-target" aria-expanded={open} onClick={() => setOpenRow(open ? null : row.id)}>
                  <span class="filename"><FileMark name={row.name}/><strong title={row.name}>{row.name}</strong></span>
                  <span class="f-size">{formatSize(row.size)}</span>
                  <span class="f-way"><ArrowUp size={13}/>{which === 'out' ? '→ ' + airlockLabel(row.node) : tx('drop.tabReceived')}</span>
                  <span class="f-state" data-state="done"><i/>{tx('drop.statusDone')}</span>
                  <time>{hhmm}</time>
                  <ChevronRight size={13}/>
                </button>
                {recordMode === 'directory' && <div class="drop-directory-share">{shareFile(row.name)}</div>}
                {open && <div class="log-more">
                  <span><strong>{tx('drop.nodeLabel')}</strong>{row.node || node?.name || '—'}</span>
                  {recordMode === 'directory' && agentNodes.length > 1 && <select aria-label={tx('drop.handoffTargetAria')}
                    value={chosenTarget?.id ?? ''} onChange={e => setHandoffTarget(e.currentTarget.value)}>
                    {agentNodes.map(r => <option key={r.id} value={r.id}>{r.name}</option>)}
                  </select>}
                  {recordMode === 'directory' && chosenTarget && row.size <= MAX_MEDIA_SIZE && <button type="button" disabled={Boolean(handoffBusy)}
                    onClick={() => void sendToCommander(row)}>{handoffBusy === row.id ? tx('drop.handoffBusy') : tx('drop.sendToCommander')}</button>}
                </div>}
              </li>;
            }) : <li class="log-empty"><Files size={18}/><span>{recordMode === 'directory' && recentError ? recentError : recordMode === 'directory' && selected && !recent ? tx('drop.loadingDir') : tx('drop.emptyHistory')}</span></li>}
          </ul>
          {recordMode === 'directory' && recent?.truncated && <Notice>{tx('drop.recentTruncated')}</Notice>}
        </div>}
      </section>
    </div>
    {clips}
  </section>;
}
