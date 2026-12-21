import { t, language, type Key } from '../i18n';
import { markSeen, seenClips } from '../draftStore';
import { lazy, Suspense, useSyncExternalStore } from 'preact/compat';
import { useEffect, useRef, useState } from 'preact/hooks';
import type { CSSProperties } from '../kit';
import { errorText } from '../api';
import {
  clipTooLarge, deleteClip, dropDownloadPath, filesFromDrop, handoffDrop, MAX_MEDIA_SIZE, notifyDropShare,
  readClips, readOutbox, readRecent, revokeShare, sendClip, shareDrop,
} from '../routeApi';
import { queueHandoff } from '../handoff';
import {
  cancel, clearFinished, dropWrite, enqueue, getQueue, isRemoteDrop, jobMessage, liveClips,
  resume, subscribe, watchDropList, watchDropUpdates,
} from '../drop';
import { getState, nodeAvailability, nodeIsOnline, selectCommander, selectDrop, useStore } from '../state';
import { formatTtl, isEphemeralNode, transportBadge } from '../fleetSeats';
import type { DropClip, DropRecent, DropShare, MeshNode } from '../types';
import { Notice, themeAsset } from '../uiCore';
import { useMedia } from '../kit';
import { Activity, Send, ShieldCheck, X } from '../icons';
import { ArrowLeftRight, Cloud, Cpu, Monitor, Radio } from '../IconsExtra';
import { Archive, ArrowUp, ChevronRight, FileText, Files, Film, FolderOpen, ImageIcon, Music, RefreshCw, Search, UploadCloud } from '../openIcons';
import { RefreshButton } from '../RefreshButton';
import { SegmentedSwitch } from '../SegmentedSwitch';
import { nodeRtt } from '../hud';
import '../ops.css';
import '../replyReader.css';

const DropShareQrModal = lazy(() => import('./DropShareQrModal'));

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
  const hl = ephemeral ? 'var(--warn)' : 'var(--accent)';
  const out = ephemeral ? 'var(--warn)' : 'var(--in)';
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
    <text x="265" y="78" fill={ephemeral ? 'var(--warn)' : 'var(--muted)'} fontSize="8.5" fontFamily="var(--mono)" letterSpacing=".15" textAnchor="end">{airlockLabel(target)}</text>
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

type RecordMode = 'sent' | 'directory' | 'outbox';
type FileRecord = { id: string; name: string; size: number; time: number; node?: string; nodeId: string };
const acceptsMedia = (a: { online?: boolean; capabilities?: { media?: boolean } }) => a.online !== false && a.capabilities?.media !== false;
export function dropRecordRows(mode: RecordMode, sent: FileRecord[], directory: FileRecord[], query: string) {
  if (mode === 'outbox') return [];
  const filter = query.trim().toLocaleLowerCase();
  return (mode === 'sent' ? sent : directory).filter(row => row.name.toLocaleLowerCase().includes(filter))
    .sort((a, b) => b.time - a.time);
}

async function copyText(text: string) {
  if (navigator.clipboard) return navigator.clipboard.writeText(text);
  // Direct HTTP entry on a private network may not expose the Clipboard API.
  const field = document.createElement('textarea');
  field.value = text;
  field.className = 'sr-only';
  document.body.appendChild(field);
  try {
    field.select();
    if (!document.execCommand('copy')) throw new Error(t('dropCopyFailed'));
  } finally { field.remove(); }
}

export function filterDropClips(items: DropClip[], query: string, now?: number) {
  const list = Array.isArray(items) ? items : [];
  const active = now === undefined ? liveClips(list) : list.filter(item => item.expires_at * 1000 > now);
  const filter = query.trim().toLocaleLowerCase();
  if (!filter) return active;
  return active.filter(item => item.text.toLocaleLowerCase().includes(filter));
}

export function formatClipFileName(date = new Date()) {
  const pad = (n: number) => String(n).padStart(2, '0');
  return `clip-${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}-${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}.txt`;
}

export function buildClipTextFile(text: string, date = new Date()) {
  return new File([text], formatClipFileName(date), { type: 'text/plain;charset=utf-8' });
}

function isEditableElement(el: unknown): boolean {
  if (!el || typeof el !== 'object') return false;
  const node = el as { tagName?: unknown; isContentEditable?: unknown; contentEditable?: unknown };
  const tag = typeof node.tagName === 'string' ? node.tagName.toUpperCase() : '';
  if (tag === 'INPUT' || tag === 'TEXTAREA') return true;
  return node.isContentEditable === true || node.contentEditable === 'true' || node.contentEditable === '';
}

export type UnifiedPasteResult =
  | { kind: 'ignore' }
  | { kind: 'files'; files: File[] }
  | { kind: 'text'; text: string }
  | { kind: 'error'; key: Key };

export function resolveUnifiedPaste(
  clipboardData: Pick<DataTransfer, 'files' | 'items' | 'getData'> | null | undefined,
  activeElement: unknown,
  target: unknown,
  { disabled, canSend }: { disabled: boolean; canSend: boolean },
): UnifiedPasteResult {
  if (disabled || !clipboardData) return { kind: 'ignore' };
  if (isEditableElement(activeElement) || isEditableElement(target)) return { kind: 'ignore' };
  let files = Array.from(clipboardData.files ?? []).filter(Boolean);
  if (!files.length && clipboardData.items) {
    files = Array.from(clipboardData.items)
      .filter(item => item?.kind === 'file')
      .map(item => item.getAsFile?.())
      .filter((file): file is File => Boolean(file));
  }
  if (files.length > 0) return canSend ? { kind: 'files', files } : { kind: 'error', key: 'pickReceiver' };
  const text = clipboardData.getData?.('text/plain') ?? '';
  if (text.trim()) return { kind: 'text', text };
  return { kind: 'ignore' };
}

type DropPanelProps = { epoch: number; disabled: boolean; revision: number };

function SharedOutbox({ node, query, revision, epoch, disabled, canPush, paired }: DropPanelProps & {
  node: string; query: string; canPush: boolean; paired: boolean;
}) {
  const [items, setItems] = useState<DropShare[]>();
  const [qr, setQr] = useState('');
  const [now, setNow] = useState(Date.now);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Key>();
  const [error, setError] = useState('');

  useEffect(() => {
    if (!node || disabled) return;
    return watchDropList(signal => readOutbox(node, signal), setItems, setError, paired);
  }, [node, disabled, revision, paired]);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 10_000);
    return () => clearInterval(timer);
  }, []);

  async function act(item: DropShare, action: 'push' | 'revoke') {
    if (disabled || busy || (action === 'push' && !canPush)) return;
    if (action === 'revoke' && item.source === 'outbox' && !window.confirm(t('dropRevokeConfirm', { name: item.name }))) return;
    setBusy(true); setNotice(undefined); setError('');
    try {
      if (action === 'revoke') {
        const result = await dropWrite(epoch, () => revokeShare(node, item.share_id));
        setItems(rows => rows?.filter(row => row.share_id !== item.share_id));
        setNotice(result.file_removed ? 'dropRevoked' : 'dropFileKept');
      } else {
        await dropWrite(epoch, () => notifyDropShare(node, item.share_id));
        setNotice('dropPushQueued');
      }
    } catch (err) {
      setError(errorText(err));
    } finally { setBusy(false); }
  }

  const filter = query.trim().toLocaleLowerCase();
  const rows = items?.filter(item => item.expires_at * 1000 > now && item.name.toLocaleLowerCase().includes(filter));
  return <>
    {!!rows?.length && <p class="drop-hint drop-push-hint">{t(canPush ? 'dropPushHint' : 'dropPushLocalOnly')}</p>}
    {!disabled && error && <Notice error>{error}</Notice>}
    {notice && <Notice>{t(notice)}</Notice>}
    <ul class="log-scroll drop-shares">
      {rows?.length ? rows.map(item => <li key={item.share_id} class="log-row">
        <div class="row">
          <FileMark name={item.name}/>
          <strong>{item.name}</strong>
          <small>{formatSize(item.size)}</small>
          <span class="badge">{formatTtl(new Date(item.expires_at * 1000).toISOString(), now)}</span>
        </div>
        <div class="row wrap">
          <a class="airlock-btn" href={dropDownloadPath(node, item.share_id)} download referrerPolicy="no-referrer">{t('dropDownload')}</a>
          <button type="button" class="airlock-btn" onClick={() => setQr(item.share_id)}>{t('dropQr')}</button>
          <button type="button" class="airlock-btn" disabled={busy || !canPush} onClick={() => void act(item, 'push')}>{t('dropPush')}</button>
          <button type="button" class="airlock-btn" disabled={busy} onClick={() => void act(item, 'revoke')}>{t('dropRevoke')}</button>
        </div>
      </li>) : !error && <li class="drop-empty">{items ? t('noRecords') : t('readingData')}</li>}
    </ul>
    {qr && rows?.some(item => item.share_id === qr) && <Suspense fallback={<Notice>{t('readingData')}</Notice>}>
      <DropShareQrModal key={qr} node={node} id={qr} copy={copyText} close={() => setQr('')}/>
    </Suspense>}
  </>;
}

function summarizeFolder(node: MeshNode, files: File[]) {
  const relative = files.find(file => file.webkitRelativePath?.includes('/'))?.webkitRelativePath;
  if (!relative) return;
  return {
    nodeId: node.id, nodeName: node.name, folderLabel: relative.split('/')[0], files,
    totalBytes: files.reduce((sum, file) => sum + file.size, 0),
    duplicateCount: files.length - new Set(files.map(file => file.name.toLowerCase())).size,
  };
}

export default function DropView() {
  const mobile = useMedia('(max-width:890px)');
  const nodes = useStore(state => state.nodes);
  const selected = useStore(state => state.dropNode);
  const epoch = useStore(state => state.epoch);
  const recovery = useStore(state => state.recovery);
  const mesh = useStore(state => state.mesh);
  const icons = useStore(state => state.theme.node_icons);
  const demo = useStore(state => state.demo);
  const switching = useStore(state => state.switching);
  const jobs = useSyncExternalStore(subscribe, getQueue);
  const source = (demo ? nodes[0] : nodes.find(row => row.id === mesh?.self?.id)) ?? nodes[0];
  const offline = useStore(state => state.hubOffline);
  const dropNodes = nodes.filter(row => row.drop_enabled).map(row => offline ? { ...row, online: false } : row);
  const node = dropNodes.find(row => row.id === selected);
  const disabled = demo || switching || offline;
  const canSend = !disabled && Boolean(node && node.online !== false);
  const remote = !!node && isRemoteDrop(node, mesh);
  const localDesktop = !mobile && mesh?.can_check_update === true;
  // B1-07 grants inbox access only on the primary desktop and its own embedded node.
  const canShare = localDesktop && canSend && !remote;
  const lastDone = jobs.filter(row => row.node === selected && row.receipt).length;
  const fileInput = useRef<HTMLInputElement>(null);
  const folderInput = useRef<HTMLInputElement>(null);
  const [pendingFolder, setPendingFolder] = useState<ReturnType<typeof summarizeFolder>>();
  useEffect(() => { setPendingFolder(undefined); }, [epoch, selected]);
  useEffect(() => {
    const el = folderInput.current;
    if (!el) return;
    el.webkitdirectory = true;
    el.setAttribute('webkitdirectory', '');
    el.setAttribute('directory', '');
  }, [mobile]);
  const [error, setError] = useState('');
  const [drag, setDrag] = useState(false);
  const [loadedRecent, setRecent] = useState<{ node: string; data: DropRecent }>();
  const recent = loadedRecent?.node === selected ? loadedRecent?.data : undefined;
  const [recentError, setRecentError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [outboxRevision, setOutboxRevision] = useState(0);
  const [shareUploads, setShareUploads] = useState(false);
  const [sharing, setSharing] = useState('');
  const [recordMode, setRecordMode] = useState<RecordMode>('directory');
  const [query, setQuery] = useState('');
  const [searchOpen, setSearchOpen] = useState(false);
  const [openRow, setOpenRow] = useState<string | null>(null);
  const [handoff, setHandoff] = useState<{ node: string; adapter?: string }>();
  const commander = useStore(state => state.selection);
  const [handoffBusy, setHandoffBusy] = useState('');
  const [rates, setRates] = useState<number[]>(() => Array(16).fill(0));
  const sending = jobs.find(row => row.stage === 'sending');
  const speed = sending?.speed ?? 0;
  useEffect(() => { setRates(Array(16).fill(0)); setHandoff(undefined); }, [epoch]);
  useEffect(() => { setRates(rows => [...rows.slice(-15), speed]); }, [sending?.id, sending?.sent, speed]);

  const delivered = jobs.flatMap(row => row.receipt ? [{ id: `receipt/${row.id}`, name: row.receipt.name,
    size: row.receipt.size, time: row.receipt.saved_at, node: row.nodeName, nodeId: row.node }] : []);
  const directory = (recent?.files ?? []).map(file => ({ ...file, id: `file/${selected}/${file.name}`, time: file.mtime, node: node?.name, nodeId: selected }));
  const receipts = dropRecordRows(recordMode, delivered, directory, query);
  const agentNodes = nodes.filter(row => row.online !== false).map(row => ({
    ...row, adapters: row.adapters.filter(acceptsMedia),
  })).filter(row => row.adapters.length);
  const chosenTarget = handoff ? agentNodes.find(row => row.id === handoff.node)
    : agentNodes.find(row => row.id === selected) ?? agentNodes[0];
  const engines = chosenTarget?.adapters ?? [];
  // Never silently reroute an explicit choice if an engine goes offline.
  const chosenAdapter = handoff?.adapter ? engines.find(a => a.id === handoff.adapter)
    : engines.length === 1 ? engines[0] : engines.find(a => chosenTarget?.id === commander?.node && a.id === commander?.adapter);
  const handoffDisabled = disabled || Boolean(handoffBusy);
  const handoffControls = recordMode === 'directory' && agentNodes.length > 0 && <>
    {(agentNodes.length > 1 || chosenTarget?.id !== selected) && <select aria-label={t('handoffNode')} value={chosenTarget?.id ?? ''}
      disabled={handoffDisabled} onChange={e => setHandoff({ node: e.currentTarget.value })}>
      {!chosenTarget && <option value="" disabled>{t('handoffNode')}</option>}
      {agentNodes.map(r => <option key={r.id} value={r.id}>{r.name}</option>)}
    </select>}
    {chosenTarget && <select aria-label={t('handoffEngine')} value={chosenAdapter?.id ?? ''}
      disabled={handoffDisabled} onChange={e => setHandoff({ node: chosenTarget.id, adapter: e.currentTarget.value })}>
      {!chosenAdapter && <option value="" disabled>{t('handoffEngine')}</option>}
      {engines.map(a => <option key={a.id} value={a.id}>{a.id}</option>)}
    </select>}
  </>;

  async function sendToCommander(row: FileRecord) {
    const srcId = row.nodeId || selected;
    if (handoffDisabled || !srcId || !chosenTarget || !chosenAdapter || row.size > MAX_MEDIA_SIZE) return;
    const available = () => getState().nodes.some(n => n.id === chosenTarget.id && n.online !== false &&
      n.adapters.some(a => a.id === chosenAdapter.id && acceptsMedia(a)));
    setHandoffBusy(row.id); setError('');
    try {
      if (!available()) throw new Error(t('unavailableReceiver'));
      const saved = await dropWrite(epoch, () => handoffDrop({ source_node_id: srcId, target_node_id: chosenTarget.id, filename: row.name }));
      if (saved.target_node_id !== chosenTarget.id || !available()) throw new Error(t('unavailableReceiver'));
      queueHandoff({ targetNode: saved.target_node_id, targetAdapter: chosenAdapter.id, media_id: saved.media_id, name: saved.name, size: saved.size, mime: saved.mime, mode: saved.mode });
      selectCommander({ node: chosenTarget.id, adapter: chosenAdapter.id, workspace: '', thread: '' });
      location.hash = '#commander';
    } catch (err) { setError(errorText(err)); }
    finally { setHandoffBusy(''); }
  }

  async function share(row: FileRecord) {
    if (!canShare || sharing) return;
    setSharing(row.id); setError('');
    try {
      await dropWrite(epoch, () => shareDrop(row.nodeId, row.name));
      if (getState().dropNode === row.nodeId && getState().epoch === epoch) {
        setRecordMode('outbox'); setQuery(''); setOutboxRevision(v => v + 1);
      }
    } catch (err) { setError(errorText(err)); }
    finally { setSharing(''); }
  }

  useEffect(() => {
    if (recordMode === 'outbox' && !disabled) {
      return watchDropUpdates('drop.outbox_updated', selected, () => setOutboxRevision(v => v + 1));
    }
  }, [selected, disabled, recordMode]);
  useEffect(() => { setShareUploads(false); }, [selected, canShare]);

  useEffect(() => {
    setRecentError('');
    if (offline) { setError(''); setDrag(false); return; }
    if (!selected) return;
    const abort = new AbortController();
    void readRecent(selected, abort.signal).then(rows => { if (!abort.signal.aborted) setRecent({ node: selected, data: rows }); })
      .catch(error => { if (!abort.signal.aborted) setRecentError(errorText(error)); });
    return () => abort.abort();
  }, [selected, lastDone, refresh, epoch, offline]);

  function add(files: File[]) {
    if (!node || !canSend || getState().hubOffline) throw new Error(t('pickReceiver'));
    const available = getState().nodes.some(row => row.id === node.id && row.online !== false && row.drop_enabled);
    if (!available) throw new Error(t('unavailableReceiver'));
    enqueue(node.id, node.name, files, epoch, { remote, share: canShare && shareUploads });
  }

  function pickFiles(files: FileList | null) {
    setError('');
    try { add(Array.from(files ?? [])); } catch (error) { setError(errorText(error)); }
  }

  function pickFolder() {
    setPendingFolder(undefined);
    if (typeof HTMLInputElement !== 'undefined' && 'webkitdirectory' in HTMLInputElement.prototype
        && Boolean(folderInput.current?.webkitdirectory)) folderInput.current?.click();
    else setError(t('folderPickerUnsupported'));
  }

  function confirmFolder() {
    const state = getState();
    if (state.hubOffline || !pendingFolder || pendingFolder.nodeId !== selected || state.dropNode !== selected
        || state.epoch !== epoch || !state.nodes.some(row => row.id === selected && row.online !== false && row.drop_enabled)) {
      setError(t('unavailableReceiver'));
      return;
    }
    try {
      add(pendingFolder.files);
      setPendingFolder(undefined);
    } catch (err) { setError(errorText(err)); }
  }

  const targetCloud = isEphemeralNode(node);
  const clipInputRef = useRef<HTMLTextAreaElement>(null);
  const [clipItems, setClipItems] = useState<DropClip[]>([]);
  const [clipText, setClipText] = useState('');
  const [clipBusy, setClipBusy] = useState(false);
  const [clipSent, setClipSent] = useState(false);
  const [clipCopied, setClipCopied] = useState('');
  const [clipError, setClipError] = useState('');
  const [clipRefresh, setClipRefresh] = useState(0);
  const [expandedClip, setExpandedClip] = useState<string | null>(null);
  const [, setSeenTick] = useState(0);
  const clipOverLimit = clipTooLarge(clipText);
  const seen = seenClips(demo);
  const visibleClips = recordMode === 'outbox' ? [] : filterDropClips(clipItems, mobile ? '' : query);
  const unreadClipKey = visibleClips.filter(item => !seen.has(item.id)).map(item => item.id).join('\0');

  useEffect(() => {
    setClipText(''); setClipError(''); setClipSent(false); setClipCopied(''); setExpandedClip(null);
  }, [epoch]);

  useEffect(() => {
    if (disabled) { setClipItems([]); return; }
    const stop = watchDropList(readClips, rows => setClipItems(Array.isArray(rows) ? rows : []), setClipError);
    const unsubscribe = watchDropUpdates('drop.clip_added', 'hub', id => {
      stop();
      if (id) setClipItems(rows => rows.filter(row => row.id !== id));
      setClipRefresh(v => v + 1);
    });
    return () => { unsubscribe(); stop(); };
  }, [disabled, epoch, recovery, clipRefresh]);

  useEffect(() => {
    if (!clipItems.length) return;
    const expires = Math.min(...clipItems.map(item => item.expires_at)) * 1000;
    const timer = setTimeout(() => setClipItems(liveClips), Math.max(0, Math.ceil(expires - Date.now())));
    return () => clearTimeout(timer);
  }, [clipItems]);

  useEffect(() => {
    if (disabled || !unreadClipKey) return;
    const ids = unreadClipKey.split('\0');
    const timer = setTimeout(() => {
      markSeen(demo, ids);
      setSeenTick(v => v + 1);
    }, 1200);
    return () => clearTimeout(timer);
  }, [demo, disabled, unreadClipKey]);

  useEffect(() => {
    if (!clipCopied) return;
    const timer = setTimeout(() => setClipCopied(''), 2000);
    return () => clearTimeout(timer);
  }, [clipCopied]);

  useEffect(() => {
    if (!clipSent) return;
    const timer = setTimeout(() => setClipSent(false), 1500);
    return () => clearTimeout(timer);
  }, [clipSent]);

  useEffect(() => {
    const el = clipInputRef.current;
    if (!el?.style) return;
    el.style.height = 'auto';
    if (clipText && el.scrollHeight > 0) el.style.height = `${Math.min(el.scrollHeight, 78)}px`;
  }, [clipText]);

  const pasteStateRef = useRef({ disabled, canSend, clipBusy, add });
  pasteStateRef.current = { disabled, canSend, clipBusy, add };
  useEffect(() => {
    const onPaste = (e: Event) => {
      if (typeof document !== 'undefined' && document.querySelector?.('dialog[open]')) return;
      const event = e as ClipboardEvent;
      const { disabled: isDisabled, canSend: canUpload, clipBusy: isClipBusy, add: enqueueFiles } = pasteStateRef.current;
      const result = resolveUnifiedPaste(
        event.clipboardData,
        typeof document !== 'undefined' ? document.activeElement : null,
        event.target,
        { disabled: isDisabled, canSend: canUpload },
      );
      if (result.kind === 'files') {
        event.preventDefault();
        setError('');
        try { enqueueFiles(result.files); } catch (err) { setError(errorText(err)); }
      } else if (result.kind === 'error') {
        event.preventDefault();
        setError(t(result.key));
      } else if (result.kind === 'text') {
        if (isClipBusy) return;
        event.preventDefault();
        setClipText(result.text);
        setClipError('');
        clipInputRef.current?.focus();
      }
    };
    window.addEventListener('paste', onPaste);
    return () => window.removeEventListener('paste', onPaste);
  }, []);

  async function sendInlineClip() {
    if (disabled || clipBusy || !clipText.trim() || clipOverLimit) return;
    setClipBusy(true); setClipError('');
    try {
      const clip = await dropWrite(epoch, () => sendClip(clipText));
      markSeen(demo, [clip.id]);
      setClipItems(rows => [clip, ...rows.filter(row => row.id !== clip.id)].slice(0, 10));
      setClipText('');
      setClipSent(true);
      setClipRefresh(v => v + 1);
    } catch (err) { setClipError(errorText(err)); }
    finally { setClipBusy(false); }
  }

  function sendClipAsFile() {
    if (!canSend || !clipText) return;
    setError(''); setClipError('');
    try {
      const file = buildClipTextFile(clipText);
      add([file]);
      setClipText('');
      setClipSent(true);
    } catch (err) { setError(errorText(err)); }
  }

  async function removeClip(id: string) {
    if (disabled || clipBusy) return;
    if (!window.confirm(t('clipDeleteConfirm'))) return;
    setClipBusy(true); setClipError('');
    try {
      await dropWrite(epoch, () => deleteClip(id));
      setClipItems(rows => rows.filter(row => row.id !== id));
      setClipRefresh(v => v + 1);
    } catch (err) { setClipError(errorText(err)); }
    finally { setClipBusy(false); }
  }

  function copyClipItem(item: DropClip) {
    setClipError('');
    if (!seen.has(item.id)) {
      markSeen(demo, [item.id]);
      setSeenTick(v => v + 1);
    }
    void copyText(item.text).then(() => setClipCopied(item.id)).catch(() => setClipError(t('dropCopyFailed')));
  }

  function handleClipKeyDown(e: KeyboardEvent) {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      if (!disabled && !clipBusy && clipText.trim() && !clipOverLimit) void sendInlineClip();
    }
  }

  function handleUnifiedDragOver(e: DragEvent) {
    e.preventDefault();
    const hasFiles = Array.from(e.dataTransfer?.types ?? []).includes('Files');
    const canAccept = canSend || (!disabled && !hasFiles);
    if (e.dataTransfer) e.dataTransfer.dropEffect = canAccept ? 'copy' : 'none';
    if (canAccept) setDrag(true);
  }

  function handleUnifiedDragLeave(e: DragEvent) {
    const current = e.currentTarget as { contains?: (other: unknown) => boolean } | null;
    if (typeof Node === 'undefined' || !(e.relatedTarget instanceof Node) || !current?.contains?.(e.relatedTarget)) {
      setDrag(false);
    }
  }

  function handleUnifiedDrop(e: DragEvent) {
    e.preventDefault(); setDrag(false); setError('');
    if (!e.dataTransfer || disabled) return;
    const droppedText = e.dataTransfer.getData('text/plain');
    void filesFromDrop(e.dataTransfer).then(files => {
      if (files.length > 0) {
        if (!canSend) throw new Error(t('pickReceiver'));
        add(files);
        return;
      }
      if (droppedText.trim()) {
        if (!pasteStateRef.current.clipBusy) {
          setClipText(droppedText);
          setClipError('');
          clipInputRef.current?.focus();
        }
        return;
      }
      throw new Error(t('nothingFound'));
    }).catch(err => setError(errorText(err)));
  }

  function toggleClipExpand(id: string) {
    if (typeof window !== 'undefined' && window.getSelection?.()?.toString()) return;
    const open = expandedClip !== id;
    if (open) markSeen(demo, [id]);
    setExpandedClip(open ? id : null);
  }

  const inlineCompose = <div class="drop-inline-compose" onClick={e => e.stopPropagation()}>
    <div class="drop-inline-row">
      <textarea ref={clipInputRef} class="drop-inline-input" rows={1} value={clipText} disabled={disabled || clipBusy}
        aria-label={t('quickClips')} placeholder={t('clipInlinePlaceholder')}
        onInput={e => { setClipText(e.currentTarget.value); setClipError(''); }}
        onKeyDown={handleClipKeyDown}/>
      <button type="button" class="drop-inline-send" data-sent={clipSent || undefined}
        disabled={disabled || clipBusy || !clipText.trim() || clipOverLimit}
        aria-live="polite" onClick={() => void sendInlineClip()}>
        <Send size={13}/><span>{clipSent ? t('clipSent') : t('send')}</span>
      </button>
    </div>
    {clipOverLimit && <div class="drop-inline-overflow" role="status">
      <button type="button" class="airlock-btn drop-clip-as-file" disabled={!canSend}
        title={!canSend ? t('pickReceiver') : undefined} onClick={sendClipAsFile}>
        <FileText size={13}/>{t('clipSendAsFile')}
      </button>
      {!canSend && <small>{t('pickReceiver')}</small>}
    </div>}
    {!disabled && clipError && <p class="drop-inline-err" role="alert">{clipError}</p>}
  </div>;

  const targetBadge = node ? transportBadge(node, source?.id === node.id) : 'TS';
  const route = offline ? t('offline') : demo ? 'P2P · SIM'
    : source?.id === node?.id && node ? t('localDirect')
    : targetCloud ? (t('reverse') + (node?.ephemeral?.expires_at ? ' · ' + formatTtl(node.ephemeral.expires_at) : ''))
    : node ? nodeAvailability(node) + ' · RTT ' + nodeRtt(node.rtt_ms) : t('waitTarget');
  const sentTotal = jobs.reduce((sum, job) => sum + job.sent, 0);
  const [sentNum, sentUnit] = splitSize(sentTotal);
  const recvFiles = recent?.files ?? [];
  const recvBytes = recvFiles.reduce((sum, file) => sum + file.size, 0);
  const [recvNum, recvUnit] = splitSize(recvBytes);
  const tabs = <div class="log-tabs" role="group" aria-label={t('filterSource')}>
    <button type="button" aria-pressed={recordMode === 'sent'} onClick={() => setRecordMode('sent')}>{t('receiptTab')}</button>
    <button type="button" aria-pressed={recordMode === 'directory'} onClick={() => setRecordMode('directory')}>{t('directoryTab')}</button>
    <button type="button" aria-pressed={recordMode === 'outbox'} onClick={() => setRecordMode('outbox')}>{t('sharedOutbox')}</button>
  </div>;
  const emptyList = recordMode !== 'directory' ? t('noRecords') : offline ? t('offline')
    : recentError || (selected && !recent ? t('loadingInbox') : t('noRecords'));
  const outboxUnavailable = offline ? 'offline' : demo ? 'dropDemo' : switching ? 'readOnly' : !node ? 'waitTarget' : targetCloud ? 'dropNoOutbox' : '';
  const refreshRecords = <RefreshButton aria-label={t('dropRefresh')} disabled={offline || !selected || (!!outboxUnavailable && recordMode === 'outbox')}
    onClick={() => recordMode === 'outbox' ? setOutboxRevision(v => v + 1) : (setRefresh(v => v + 1), setClipRefresh(v => v + 1))}><RefreshCw size={13}/></RefreshButton>;
  const outbox = recordMode === 'outbox' && (outboxUnavailable ? <p class="drop-empty">{t(outboxUnavailable)}</p> :
    <SharedOutbox key={selected} node={selected} query={mobile ? '' : query} epoch={epoch}
      disabled={disabled} canPush={localDesktop} paired={selected !== mesh?.self?.id} revision={outboxRevision + lastDone + recovery}/>);
  const hint = <p class="drop-hint">{t('dropHint')}{demo && <strong role="status"> {t('dropDemo')}</strong>}</p>;

  if (mobile) {
    const activeJob = jobs.find(j => j.stage === 'sending' || j.stage === 'queued');
    const failedJobs = jobs.filter(j => j.stage === 'failed');
    const clearable = jobs.some(row => !row.resumeSessionId && ['done', 'failed', 'cancelled'].includes(row.stage));
    const pct = activeJob ? Math.round((activeJob.sent / Math.max(1, activeJob.size)) * 100) : 0;
    const mobileRows = receipts;
    return <section class="desk-surface channel-surface transfer-surface war-deck mobile-drop-deck" aria-label={t('drop')}>
      <div class={'desk-title war-banner' + (activeJob ? ' is-active' : '')} style={{ '--unit': '#5cd2ff' } as CSSProperties}>
        <Send className="war-banner-art" size={34}/>
        <div class="war-banner-copy">
          <small><Radio size={11}/> {t('airlock')}</small>
          <h2><Send size={17}/> {t('dropTitle')}</h2>
        </div>
      </div>
      {hint}
      <div class="drop-controls">
        {dropNodes.length > 0 && (dropNodes.length <= 2 ? <SegmentedSwitch kind="host" label={t('targetDevice')} count={dropNodes.length}
          active={Math.max(0, dropNodes.findIndex(r => r.id === selected))}>
          {dropNodes.map(row => <button key={row.id} type="button" disabled={Boolean(activeJob)} aria-pressed={row.id === selected}
            data-online={nodeIsOnline(row)} onClick={() => { selectDrop(row.id); setError(''); }}><i aria-hidden="true"/><span title={row.name}>{row.name}</span></button>)}
        </SegmentedSwitch> : <div class="drop-pill-strip" role="group" aria-label={t('targetDevice')}>
          {dropNodes.map(row => {
            const cloud = isEphemeralNode(row);
            return <button key={row.id} type="button" disabled={Boolean(activeJob)} aria-pressed={row.id === selected}
              class={cloud ? 'is-cloud' : undefined} data-online={nodeIsOnline(row)}
              onClick={() => { selectDrop(row.id); setError(''); }}>
              <i aria-hidden="true"/><span title={row.name}>{row.name}</span><small>{transportBadge(row, source?.id === row.id)}</small>
            </button>;
          })}
        </div>)}
        <span class="drop-cap-tag"><ShieldCheck size={12}/> {t(offline ? 'offline' : 'directStream')}</span>
      </div>
      <input ref={fileInput} type="file" hidden multiple disabled={!canSend} onChange={e => { pickFiles(e.currentTarget.files); e.currentTarget.value = ''; }}/>
      <div class="mobile-drop-unified">
        <button type="button" class={'drop-zone' + (activeJob ? ' is-busy' : '')} disabled={!canSend || Boolean(activeJob)}
          onClick={() => fileInput.current?.click()}>
          <UploadCloud size={30}/>
          <strong>{offline ? t('offline') : activeJob ? t('delivering', { pct }) : t('tapSelect', { name: node?.name ?? t('targetNode') })}</strong>
          <small>{activeJob ? `${activeJob.name} · ${activeJob.speed.toFixed(1)} MB/s` : t('chunks')}</small>
          {activeJob && <span class="drop-bar"><i style={{ width: pct + '%' }}/></span>}
        </button>
        {inlineCompose}
      </div>
      {activeJob && <button type="button" class="war-mini-btn" disabled={disabled} onClick={() => void cancel(activeJob, epoch).catch(err => setError(errorText(err)))}>{t('cancelTransfer')}</button>}
      {!!failedJobs.length && <div class="mobile-drop-queue" role="region" aria-label={t('failedTransfers')}>
        {failedJobs.map(row => {
          const rowPct = Math.min(100, Math.round((row.sent / Math.max(1, row.size)) * 100));
          const canResume = !disabled && Boolean(row.resumeSessionId) && dropNodes.some(n => n.id === row.node && n.online !== false);
          return <article key={row.id} class="mobile-drop-job">
            <div class="mobile-drop-job-head">
              <FileMark name={row.receipt?.name || row.name}/>
              <div class="mobile-drop-job-copy">
                <strong>{row.receipt?.name || row.name}</strong>
                <small>{rowPct}% · {formatSize(row.sent)} / {formatSize(row.size)} · {offline ? t('offline') : jobMessage(row)}</small>
              </div>
            </div>
            <div class="mobile-drop-job-ops">
              {row.resumeSessionId && <button type="button" class="war-mini-btn" disabled={!canResume}
                onClick={() => { try { setError(''); resume(row, epoch); } catch (err) { setError(errorText(err)); } }}>{t('resume')}</button>}
              <button type="button" class="war-mini-btn" disabled={disabled}
                onClick={() => void cancel(row, epoch).catch(err => setError(errorText(err)))}>{row.resumeSessionId ? t('cancelResume') : t('remove')}</button>
            </div>
          </article>;
        })}
        {clearable && <button type="button" class="war-mini-btn" onClick={clearFinished}>{t('clearEnded')}</button>}
      </div>}
      {!offline && error && <p class="drop-err" role="alert">{error}</p>}
      <div class="drop-receipts">
        <div class="war-side-head">
          {tabs}
          {recordMode !== 'sent' && refreshRecords}
        </div>
        {handoffControls && <div class="mobile-handoff-bar row wrap">
          <small>{t('handoffTo')}</small>
          {handoffControls}
        </div>}
        {outbox || (visibleClips.length || mobileRows.length ? <ul class="transfer-files">
          {visibleClips.map(item => {
            const unread = !seen.has(item.id);
            const expanded = expandedClip === item.id;
            const clipTime = Number.isFinite(item.created_at) ? new Date(item.created_at * 1000) : undefined;
            const hhmm = clipTime ? `${String(clipTime.getHours()).padStart(2, '0')}:${String(clipTime.getMinutes()).padStart(2, '0')}` : '—';
            return <li key={'clip/' + item.id} class="drop-clip-row" data-unread={unread} data-expanded={expanded}>
              <span class="f-mark drop-clip-mark"><FileText size={16}/></span>
              <div class="drop-clip-body">
                <pre class="drop-clip-text" tabIndex={0} role="button" aria-expanded={expanded}
                  onClick={() => toggleClipExpand(item.id)}
                  onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggleClipExpand(item.id); } }}>{item.text}</pre>
                <small class="drop-clip-meta">
                  <span class="drop-clip-tag">{t('clipTag')}</span>
                  <time>{hhmm}</time>
                  {unread && <i class="drop-clip-dot" aria-label={t('clipUnread', { count: 1 })}/>}
                </small>
              </div>
              <div class="drop-clip-ops">
                <button type="button" class="war-mini-btn drop-clip-copy" aria-live="polite" onClick={() => copyClipItem(item)}>
                  {clipCopied === item.id ? t('clipCopied') : t('clipCopy')}
                </button>
                <button type="button" class="drop-clip-del" disabled={disabled || clipBusy}
                  aria-label={t('clipDelete')} title={t('clipDelete')} onClick={() => void removeClip(item.id)}>
                  <X size={13}/>
                </button>
              </div>
            </li>;
          })}
          {mobileRows.map(r => <li key={r.id}>
            <FileMark name={r.name}/>
            <div><strong>{r.name}</strong><small>{formatSize(r.size)} · {r.node || node?.name || '—'} · {new Date(r.time * 1000).toLocaleTimeString(language)}</small></div>
            {recordMode === 'directory' && chosenTarget && r.size <= MAX_MEDIA_SIZE && <button type="button" class="war-mini-btn" disabled={handoffDisabled || !chosenAdapter}
              onClick={() => void sendToCommander(r)}>{handoffBusy === r.id ? t('handingOff') : t('toCmd')}</button>}
          </li>)}
        </ul> : <div class="drop-empty"><Files size={26}/><span>{emptyList}</span></div>)}
        {recordMode === 'directory' && recent?.truncated && <Notice>{t('truncatedInbox')}</Notice>}
      </div>
    </section>;
  }

  const transferActive = jobs.length > 0 || speed > 0;
  return <section class="freight" aria-label={t('drop')}>
    <section class={'readiness' + (transferActive ? '' : ' is-idle')}>
      <div class="read-link">
        <div class="read-device">
          <DeviceGlyph src={source && (icons?.[source.id] ?? source.icon)}/>
          <div><b>{source?.name ?? t('terminal')}</b><small>{t('localMachine')}</small></div>
        </div>
        <div class="read-route">
          <b>{source?.id === node?.id && node ? t('localTag') : targetBadge === 'COLAB' ? 'COLAB' : targetBadge === 'LAN' ? t('lanDirect') : 'Tailscale'}</b>
          <div class="peer-line"><i/><ArrowLeftRight size={16}/><i/></div>
          <small><i style={{ background: targetCloud ? 'var(--warn)' : canSend ? 'var(--mint-ink)' : 'var(--subtle)' }}/>{route}</small>
        </div>
        <div class={'read-device sink' + (targetCloud ? ' is-cloud' : '')}>
          <DeviceGlyph src={node && (icons?.[node.id] ?? node.icon)} remote cloud={targetCloud}/>
          <div><b>{node?.name ?? '—'}</b><small title={targetCloud ? '/content/hyperade-drop/' : undefined}>{offline ? t('offline') : targetCloud ? t('colabDir') : canSend ? t('peerOnline') : t('targetNode')}</small></div>
        </div>
      </div>
      {transferActive && <div class="read-meters">
        <div class="read-metric out">
          <small><ArrowUp size={13}/> {t('thisSession')}</small>
          <strong>{sentNum} <em>{sentUnit}</em></strong>
        </div>
        <div class="read-metric in">
          <small><FolderOpen size={13}/> {t('directory', { count: recvFiles.length })}</small>
          <strong>{recent ? <>{recvNum} <em>{recvUnit}</em></> : '—'}</strong>
        </div>
        <div class="read-metric instant">
          <div>
            <small><Activity size={13}/> {t('speed')}</small>
            <strong>{speed.toFixed(1)} <em>MB/s</em></strong>
          </div>
          <RateSpark values={rates}/>
        </div>
      </div>}
    </section>

    <div class="freight-work">
      <section class="shipment" aria-label={t('sendFiles')}>
        <div class="freight-title">
          <h2>{t('dropTitle')}</h2>
          <small>{t('dropVersion')}</small>
          {dropNodes.length <= 2 && <div class="freight-target-bar" role="group" aria-label={t('receiver')}>
            {dropNodes.map(row => {
              const cloud = isEphemeralNode(row);
              const badge = transportBadge(row, source?.id === row.id);
              return <button key={row.id} type="button" class={cloud ? 'is-cloud' : undefined}
                aria-pressed={row.id === selected}
                onClick={() => { selectDrop(row.id); setError(''); }}>
                <i class={'t-dot' + (row.online === false ? ' off' : cloud ? ' cloud' : '')}/>
                → {row.name}<small>{badge}</small>{row.online === false ? t('offlineSuffix') : ''}
              </button>;
            })}
            {!dropNodes.length && <small>{t('noReceiver')}</small>}
          </div>}
          <i/>
          <div class="airlock-ops">
            <span class="drop-engine"><i style={{ background: canSend ? 'var(--mint-ink)' : 'var(--subtle)' }}/>{offline ? t('offline') : canSend ? t('streamReady') : t('waitConnect')}</span>
            <button type="button" class="airlock-btn" disabled={!canSend} onClick={pickFolder}><FolderOpen size={11}/>{t('pickFolder')}</button>
          </div>
        </div>
        {dropNodes.length >= 3 && <div class="freight-target-bar is-row" role="group" aria-label={t('receiver')}>
          {dropNodes.map(row => {
            const cloud = isEphemeralNode(row);
            const badge = transportBadge(row, source?.id === row.id);
            return <button key={row.id} type="button" class={cloud ? 'is-cloud' : undefined}
              aria-pressed={row.id === selected}
              onClick={() => { selectDrop(row.id); setError(''); }}>
              <i class={'t-dot' + (row.online === false ? ' off' : cloud ? ' cloud' : '')}/>
              → {row.name}<small>{badge}</small>{row.online === false ? t('offlineSuffix') : ''}
            </button>;
          })}
        </div>}

        {hint}
        <label class="drop-share-option">
          <input type="checkbox" checked={canShare && shareUploads} disabled={!canShare}
            onChange={e => setShareUploads(e.currentTarget.checked)}/>
          {t('shareUploads')}
          {!canShare && !demo && <span>{t('dropLocalOnly')}</span>}
        </label>
        {!disabled && error && <Notice error>{error}</Notice>}
        {pendingFolder && <section class="panel stack" aria-live="polite">
          <strong>{pendingFolder.folderLabel} → {pendingFolder.nodeName}</strong>
          <span>{t('folderSummary', { count: pendingFolder.files.length, size: formatSize(pendingFolder.totalBytes) })}</span>
          <small>{t('folderFlatten', { count: pendingFolder.duplicateCount })}</small>
          <div class="row wrap">
            <button type="button" class="primary" disabled={!canSend || pendingFolder.nodeId !== selected}
              onClick={confirmFolder}>{t('confirmFolder')}</button>
            <button type="button" onClick={() => setPendingFolder(undefined)}>{t('cancel')}</button>
          </div>
        </section>}
        <div class="send-deck">
          <input ref={fileInput} type="file" multiple hidden disabled={!canSend} onChange={e => { pickFiles(e.currentTarget.files); e.currentTarget.value = ''; }}/>
          <input ref={folderInput} type="file" {...{ webkitdirectory: true, directory: true }} multiple hidden disabled={!canSend} onChange={e => {
            const files = Array.from(e.currentTarget.files ?? []);
            e.currentTarget.value = '';
            const summary = node && summarizeFolder(node, files);
            setError(files.length && !summary ? t('folderPickerDowngraded') : '');
            setPendingFolder(summary);
          }}/>
          <div class="drop-zone-unified" data-drag={drag}
            onDragOver={handleUnifiedDragOver}
            onDragLeave={handleUnifiedDragLeave}
            onDrop={handleUnifiedDrop}>
            <svg class="dash-cut" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
              <rect x=".5" y="1" width="99" height="98" fill="none" stroke="currentColor" strokeWidth="1.2" strokeDasharray="6 6" vectorEffect="non-scaling-stroke"/>
            </svg>
            <button class="drop-pad" type="button" disabled={!canSend} onClick={() => fileInput.current?.click()}>
              <AirlockArt source={source?.name} target={node?.name} ephemeral={targetCloud}/>
              <strong>{!canSend ? t('waitStream') : drag ? t('release', { name: node?.name ?? t('targetNode') }) : t('dropFiles')}</strong>
              <span>{drag ? t('directly') : targetCloud ? t('tempDir', { name: node?.name ?? 'Colab' }) : t('flat', { name: node?.name ?? t('targetNode') })}</span>
              <span class="drop-cap-pill"><b>{t('transfer')}</b> {t('maxFile')}</span>
              <b><FolderOpen size={16}/>{t('chooseFiles')}</b>
            </button>
            {inlineCompose}
          </div>

          {transferActive && <div class="job-bin" data-empty={!jobs.length}>
            <div class="jobs-head">
              <Activity size={14}/>
              <strong>{t('queue')}</strong>
              <b>{jobs.length}</b>
              {jobs.some(row => !row.resumeSessionId && ['done', 'failed', 'cancelled'].includes(row.stage))
                ? <button type="button" class="airlock-btn" onClick={clearFinished}>{t('clearDone')}</button>
                : <span>{jobs.length ? t('progress') : t('dropIdle')}</span>}
            </div>
            {!!jobs.length && <div class="job-stack stack" role="region" aria-label={t('jobs')} tabIndex={0}>
              {jobs.map(row => {
                const pct = Math.min(100, Math.round((row.sent / Math.max(1, row.size)) * 100));
                return <article class="transit-job" key={row.id}>
                  <div class="job-cap">
                    <FileMark name={row.receipt?.name || row.name}/>
                    <strong title={row.receipt?.name || row.name}>{row.receipt?.name || row.name}</strong>
                    <span class="job-node-tag">→ {row.nodeName}</span>
                    {row.stage === 'failed' && row.resumeSessionId && <button type="button" aria-label={t('resume')} title={t('resume')}
                      disabled={disabled || !dropNodes.some(n => n.id === row.node && n.online !== false)}
                      onClick={() => { try { resume(row, epoch); } catch (err) { setError(errorText(err)); } }}><RefreshCw size={13}/></button>}
                    {(row.stage === 'sending' || row.stage === 'queued' || (row.stage === 'failed' && row.resumeSessionId)) &&
                      <button type="button" disabled={disabled} aria-label={t('cancelFile', { name: row.name })} title={t('cancel')}
                        onClick={() => void cancel(row, epoch).catch(err => setError(errorText(err)))}><X size={13}/></button>}
                  </div>
                  <div class="line-meter"><i style={{ width: pct + '%' }}/></div>
                  <div class="job-status">
                    <b>{pct}%</b>
                    <span>{formatSize(row.sent)} / {formatSize(row.size)}</span>
                    <small>{offline ? t('offline') : row.stage === 'sending' ? `${row.speed.toFixed(1)} MB/s` : jobMessage(row)}</small>
                  </div>
                </article>;
              })}
            </div>}
          </div>}
        </div>
      </section>

      <section class="flight-log" aria-label={t('history')}>
        <div class="freight-title">
          <h2>{t('logHistory')}</h2>
          <small>{t('logTag')}</small>
          <i/>
          {tabs}
          {searchOpen
            ? <div class="file-search"><Search size={13}/><input autoFocus value={query} onInput={e => setQuery(e.currentTarget.value)} placeholder={t('searchFile')}/><button type="button" aria-label={t('closeSearch')} onClick={() => { setQuery(''); setSearchOpen(false); }}><X size={13}/></button></div>
            : <button type="button" class="query-go" aria-label={t('searchLog')} onClick={() => setSearchOpen(true)}><Search size={14}/></button>}
          {refreshRecords}
        </div>
        <div class="log-box" data-mode={recordMode}>
          {outbox || <>
          <div class="log-grid log-columns">
            <span>{t('fileName')}</span><span>{t('size')}</span><span>{t('direction')}</span><span>{t('status')}</span><span>{t('time')}</span><span/>
          </div>
          <ul class="log-scroll">
            {visibleClips.map(item => {
              const unread = !seen.has(item.id);
              const expanded = expandedClip === item.id;
              const clipTime = Number.isFinite(item.created_at) ? new Date(item.created_at * 1000) : undefined;
              const hhmm = clipTime ? `${String(clipTime.getHours()).padStart(2, '0')}:${String(clipTime.getMinutes()).padStart(2, '0')}` : '—';
              return <li key={'clip/' + item.id} class="log-row drop-clip-row" data-unread={unread} data-expanded={expanded}>
                <span class="f-mark drop-clip-mark"><FileText size={16}/></span>
                <div class="drop-clip-body">
                  <pre class="drop-clip-text" tabIndex={0} role="button" aria-expanded={expanded}
                    onClick={() => toggleClipExpand(item.id)}
                    onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggleClipExpand(item.id); } }}>{item.text}</pre>
                  <div class="drop-clip-meta">
                    <span class="drop-clip-tag">{t('clipTag')}</span>
                    <time>{hhmm}</time>
                    {unread && <i class="drop-clip-dot" aria-label={t('clipUnread', { count: 1 })}/>}
                  </div>
                </div>
                <div class="drop-clip-ops">
                  <button type="button" class="airlock-btn drop-clip-copy" aria-live="polite" onClick={() => copyClipItem(item)}>
                    {clipCopied === item.id ? t('clipCopied') : t('clipCopy')}
                  </button>
                  <button type="button" class="drop-clip-del" disabled={disabled || clipBusy}
                    aria-label={t('clipDelete')} title={t('clipDelete')} onClick={() => void removeClip(item.id)}>
                    <X size={13}/>
                  </button>
                </div>
              </li>;
            })}
            {receipts.map(row => {
              const open = openRow === row.id;
              const date = new Date(row.time * 1000);
              const hhmm = `${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;
              const which = recordMode === 'sent' ? 'out' : 'in';
              return <li key={row.id} class="log-row" data-which={which} data-open={open}>
                <div class="drop-file-actions">
                <button type="button" class="log-grid log-target" aria-expanded={open} onClick={() => setOpenRow(open ? null : row.id)}>
                  <span class="filename"><FileMark name={row.name}/><strong title={row.name}>{row.name}</strong></span>
                  <span class="f-size">{formatSize(row.size)}</span>
                  <span class="f-way"><ArrowUp size={13}/>{which === 'out' ? '→ ' + airlockLabel(row.node) : t('receive')}</span>
                  <span class="f-state" data-state="done"><i/>{t('complete')}</span>
                  <time>{hhmm}</time>
                  <ChevronRight size={13}/>
                </button>
                {recordMode === 'directory' && <button type="button" class="airlock-btn" disabled={!canShare || Boolean(sharing)}
                  title={!canShare ? t('dropLocalOnly') : row.name} onClick={() => void share(row)}>
                  {sharing === row.id ? t('sharingDrop') : t('shareDrop')}
                </button>}
                </div>
                {open && <div class="log-more">
                  <span><strong>{t('nodePrefix')}</strong>{row.node || node?.name || '—'}</span>
                  {handoffControls}
                  {recordMode === 'directory' && chosenTarget && row.size <= MAX_MEDIA_SIZE && <button type="button" disabled={handoffDisabled || !chosenAdapter}
                    onClick={() => void sendToCommander(row)}>{handoffBusy === row.id ? t('handingOff') : t('toCmd')}</button>}
                </div>}
              </li>;
            })}
            {!visibleClips.length && !receipts.length && <li class="log-empty"><Files size={18}/><span>{emptyList}</span></li>}
          </ul>
          {recordMode === 'directory' && recent?.truncated && <Notice>{t('truncatedInbox')}</Notice>}
          </>}
        </div>
      </section>
    </div>
  </section>;
}
