import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState, useMedia } from '../kit';
import { discoverMesh, errorText, pairPeer, unpairPeer } from '../api';
import { Activity, LayoutGrid, ShieldCheck, Sparkles } from '../icons';
import { RefreshButton } from '../RefreshButton';
import { RefreshCw } from '../IconsExtra';
import { useTopology } from '../topologyData';
import { nodeRtt } from '../hud';
import { beginWrite, getState, refreshMesh, useStore } from '../state';
import type { DiscoveredPeer, Discovery } from '../types';
import { Modal, NodeIcon, Notice } from '../ui';

const DesktopBoard = lazy(() => import('../DesktopBoard').then(m => ({ default: m.DesktopBoard })));
const DesktopCloud = lazy(() => import('../DesktopCloud').then(m => ({ default: m.DesktopCloud })));
const MobileHome = lazy(() => import('../MobileHome').then(m => ({ default: m.MobileHome })));
const QrModal = lazy(() => import('./QrModal'));

function LiveClock() {
  const [time, setTime] = useState(() => new Date());
  useEffect(() => {
    const id = setInterval(() => setTime(new Date()), 1000);
    return () => clearInterval(id);
  }, []);
  return <time>{time.toLocaleTimeString('en-GB', { hour12: false })}</time>;
}

function Statusline({ online, running }: { online: number; running: number }) {
  const state = useStore(s => s);
  const pending = state.pendingApprovals;
  const linkTag = state.demo ? 'SIM' : state.connection === 'live' ? 'SSE' : state.connection === 'offline' ? 'OFFLINE' : 'SYNC';
  const missionText = running
    ? `${running} 路 Agent 运行中${pending ? ` · ${pending} 待审批` : ''}`
    : `${online} 节点在线 · 全节点待命${pending ? ` · ${pending} 待审批` : ''}`;
  return <div class="statusline">
    <div><span class="sig-bars" aria-hidden="true"><i/><i/><i/><i/></span><b>{state.demo ? 'SANDBOX' : 'TELEMETRY'}</b><i/>
      {state.demo ? '隔离演示' : state.connection === 'live' ? '本机回环' : state.connection === 'offline' ? '重连中' : '正在连接'}
      <span class="dim">/</span> {state.demo ? '多机模拟模式' : '多机协同'}</div>
    <div class="status-center"><span class="mission-pill" data-idle={!running}><i/><b>{running ? 'ACTIVE' : 'IDLE'}</b>
      <span>{missionText}</span></span></div>
    <div><span class="dim">LOCAL TIME</span><LiveClock/><span title="状态接口往返时间"><Activity size={13}/> {linkTag} · GET RTT</span>
      {state.demo ? 'SIM' : nodeRtt(state.connection === 'offline' ? undefined : state.hubRtt)}</div>
  </div>;
}

function discoveredPeer(peer: DiscoveredPeer) {
  const current = 'hostname' in peer;
  const ip = peer.tailscale_ip;
  const port = peer.port ?? 18090;
  return { key: `${ip}/${port}`, id: current ? peer.node_id : peer.id,
    name: (current ? peer.hostname : peer.name) || ip, ip, port,
    online: current ? peer.online : undefined, paired: current && peer.paired };
}

type PairTarget = ReturnType<typeof discoveredPeer>;

function PairDialog({ peer, close, success }: { peer: PairTarget; close: () => void; success: () => void }) {
  const epoch = useStore(state => state.epoch);
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function submit() {
    if (!/^[0-9]{6}$/.test(code) || busy) return;
    setBusy(true);
    setError('');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      const result = await pairPeer({ code, tailscale_ip: peer.ip, port: peer.port });
      if (!result?.paired) throw new Error(result?.error || '配对没有成功。请确认对端代码后重试。');
      success();
      void refreshMesh();
    } catch (error) { setError(errorText(error)); }
    finally { end?.(); setBusy(false); }
  }
  return <Modal title="配对节点" close={close} busy={busy}>
    <form class="stack" onSubmit={event => { event.preventDefault(); void submit(); }}>
      <p>确认对端是 <strong>{peer.name}</strong>，再输入对端显示的 6 位代码。</p>
      <label class="field"><span>Tailscale IP</span><input type="text" value={peer.ip} readOnly/></label>
      <label class="field"><span>端口</span><input type="text" value={peer.port} readOnly/></label>
      <label class="field"><span>6 位配对码</span>
        <input class="pair-code" type="text" value={code} inputMode="numeric" autoComplete="one-time-code" autoFocus
          pattern="[0-9]{6}" maxLength={6} required disabled={busy}
          onInput={event => { const input = event.currentTarget; input.value = input.value.replace(/\D/g, ''); setCode(input.value); }}/>
      </label>
      {error && <Notice error>{error}</Notice>}
      <button type="submit" class="primary" disabled={busy || code.length !== 6}>{busy ? '正在配对…' : '确认配对'}</button>
    </form>
  </Modal>;
}

export default function TopologyView() {
  const nodes = useStore(state => state.nodes);
  const self = useStore(state => state.mesh?.self?.id);
  const peers = useStore(state => state.mesh?.peers);
  const demo = useStore(state => state.demo);
  const epoch = useStore(state => state.epoch);
  const ready = useStore(state => Boolean(state.mesh));
  const mobile = useMedia('(max-width:890px)');
  const data = useTopology(mobile);
  const [view, setViewState] = useState<'board' | 'cloud'>(() => {
    try { return localStorage.getItem('hyperade-topo-view') === 'cloud' ? 'cloud' : 'board'; } catch { return 'board'; }
  });
  const setView = (next: 'board' | 'cloud') => {
    setViewState(next);
    try { localStorage.setItem('hyperade-topo-view', next); } catch { /* Storage can be unavailable. */ }
  };
  const [discovery, setDiscovery] = useState<Discovery>();
  const [discovering, setDiscovering] = useState(false);
  const [scan, setScan] = useState(0);
  const [scanning, setScanning] = useState(false);
  const [error, setError] = useState('');
  const [paired, setPaired] = useState('');
  const [target, setTarget] = useState<PairTarget>();
  const [revoke, setRevoke] = useState<{ id: string; name: string }>();
  const [revoking, setRevoking] = useState(false);
  const [revokeError, setRevokeError] = useState('');
  const [notice, setNotice] = useState('');
  const [qrOpen, setQrOpen] = useState(false);
  async function unpair() {
    if (revoking || !revoke || getState().demo || getState().mesh?.self?.id === revoke.id ||
        !getState().mesh?.peers?.some(peer => peer.id === revoke.id)) return;
    setRevoking(true); setRevokeError(''); setNotice('');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      const result = await unpairPeer(revoke.id);
      if (result?.unpaired !== true || result.node_id !== revoke.id || typeof result.remote_revoked !== 'boolean') throw new Error('未收到有效的解除配对回执。');
      setNotice(result.remote_revoked ? `已解除与 ${revoke.name} 的配对，并确认远端撤销。`
        : `已在本地移除 ${revoke.name}；远端离线或未确认撤销。`);
      setRevoke(undefined); setPaired('');
      await refreshMesh();
      setScan(value => value + 1);
    } catch (error) { setRevokeError(errorText(error)); }
    finally { end?.(); setRevoking(false); }
  }
  useEffect(() => {
    if (!ready || !discovering || demo) return;
    const abort = new AbortController();
    setError(''); setScanning(true);
    void discoverMesh(abort.signal).then(result => { if (!abort.signal.aborted) setDiscovery(result); })
      .catch(error => { if (!abort.signal.aborted) setError(errorText(error)); })
      .finally(() => { if (!abort.signal.aborted) setScanning(false); });
    return () => abort.abort();
  }, [scan, ready, discovering, demo]);
  const nearby = discovery?.peers.map(discoveredPeer).filter(peer =>
    !peer.paired && peer.key !== paired && peer.ip !== discovery.self?.tailscale_ip && !(peer.id && peer.id === self) &&
    !nodes.some(node => node.id === peer.id || node.tailscale_ip === peer.ip));

  const openDiscovery = () => { setDiscovery(undefined); setDiscovering(true); setScan(value => value + 1); };
  const props = { data, onPair: openDiscovery };
  const activeCount = data.demo
    ? data.nodes.reduce((n, row) => n + row.adapters.filter(a => data.running(row, a)).length, 0)
    : data.observedCount;

  return <section class="topology-page" aria-label="多机拓扑图">
    {!mobile && <>
      <div class="mast refined"><div class="mast-photo"/><div class="mast-grid"/><div class="mast-ruler" aria-hidden="true"/>
        <div class="mast-text"><div class="eyebrow"><span>///</span> CONTROL ROOM</div><h1>Hyper <strong>ADE 控制室</strong></h1>
          <p><span>多节点协同 · 联机作战终端</span></p></div>
        <div class="edition"><small>OPEN CORE</small><b>0<span>3</span></b><small>STAGE EDITION</small></div>
      </div>
      <Statusline online={data.online} running={activeCount}/>
    </>}
    {notice && <Notice>{notice}</Notice>}
    <Suspense fallback={<Notice>正在加载拓扑…</Notice>}>
      {mobile ? <MobileHome {...props}/> : <div class="view-deck" data-view={view}>
        {view === 'cloud' ? <DesktopCloud {...props}/> : <DesktopBoard {...props} onQr={() => setQrOpen(true)} pairOpen={discovering}/>}
        <div class="mode-rail"><i class="rail-cap"/><div class="topo-mode-switch" role="group" aria-label="拓扑视图切换">
          <button type="button" aria-pressed={view === 'board'} onClick={() => setView('board')}><LayoutGrid size={14}/>板状</button>
          <button type="button" aria-pressed={view === 'cloud'} onPointerEnter={() => void import('../DesktopCloud').catch(() => {})}
            onClick={() => setView('cloud')}><Sparkles size={14}/>云状</button>
        </div><i class="rail-cap"/></div>
      </div>}
    </Suspense>
    {!mobile && <footer class="page-foot">
      <span><ShieldCheck size={13}/> {data.demo ? 'SANDBOX DEMO' : 'LOOPBACK ONLY'}</span>
      <span>OPEN CORE // MESH · {data.online}/{data.nodes.length} ONLINE</span>
      <span>Hyper ADE　·　v0.3.6</span>
    </footer>}
    {discovering && !target && <Modal title="Tailscale 发现与配对" close={() => setDiscovering(false)}>
      <div class="stack">
        <div class="row spread"><span class="eyebrow">PATCH BAY / DISCOVERY</span>
          <RefreshButton disabled={scanning} onClick={openDiscovery}><RefreshCw size={14}/>{scanning ? '扫描中…' : '重新扫描'}</RefreshButton></div>
        {error && <Notice error>{error}</Notice>}
        {!scanning && !error && !nearby?.length && <p class="empty">未发现可配对的新节点。请确认两端已加入同一 Tailscale 网络。</p>}
        {peers?.filter(peer => peer.id !== self).map(peer => <div class="peer-row row spread wrap" key={peer.id}>
          <div class="row"><NodeIcon/><div><strong>{peer.name}</strong><br/><small>已配对 · {peer.tailscale_ip}</small></div></div>
          <button type="button" onClick={() => { setRevokeError(''); setRevoke(peer); }}>解除配对</button>
        </div>)}
        {nearby?.map(peer => <div class="peer-row row spread wrap" key={peer.key}>
          <div class="row"><NodeIcon/><div><strong>{peer.name}</strong><br/><small>{peer.ip} · {peer.online === false ? '离线' : '可尝试连接'}</small></div></div>
          <button type="button" disabled={peer.online === false} onClick={() => setTarget(peer)}>输入配对码</button>
        </div>)}
      </div>
    </Modal>}
    {target && <PairDialog key={target.key} peer={target} close={() => setTarget(undefined)} success={() => {
      setPaired(target.key); setTarget(undefined); setDiscovering(false); setNotice('已确认节点配对。');
    }}/>}
    {revoke && <Modal title="解除配对" close={() => setRevoke(undefined)} busy={revoking}>
      <div class="stack">
        <p>解除与 <strong>{revoke.name}</strong> 的配对？对端不可达时仅移除本地记录，无法确认远端撤销。</p>
        {revokeError && <Notice error>{revokeError}</Notice>}
        <div class="row wrap"><button type="button" disabled={revoking} onClick={() => setRevoke(undefined)}>返回</button>
          <button type="button" disabled={revoking} class="primary" onClick={() => void unpair()}>{revoking ? '正在解除…' : '确认解除配对'}</button></div>
      </div>
    </Modal>}
    {qrOpen && <Suspense fallback={null}><QrModal close={() => setQrOpen(false)}/></Suspense>}
  </section>;
}
