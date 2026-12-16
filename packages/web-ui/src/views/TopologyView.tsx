import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState, useMedia } from '../kit';
import { Activity, LayoutGrid, ShieldCheck, Sparkles } from '../icons';
import { useTopology } from '../topologyData';
import { nodeRtt } from '../hud';
import { focusFleetNode, useStore } from '../state';
import { Notice } from '../ui';

const DesktopBoard = lazy(() => import('../DesktopBoard').then(m => ({ default: m.DesktopBoard })));
const DesktopCloud = lazy(() => import('../DesktopCloud').then(m => ({ default: m.DesktopCloud })));
const MobileHome = lazy(() => import('../MobileHome').then(m => ({ default: m.MobileHome })));
const QrModal = lazy(() => import('./QrModal'));
const PairModal = lazy(() => import('./PairModal'));
const ColabModal = lazy(() => import('./ColabModal'));
const ComputeModal = lazy(() => import('./ComputeModal'));
const AgentManagerModal = lazy(() => import('./AgentManagerModal'));

function LiveClock() {
  const [time, setTime] = useState(() => new Date());
  useEffect(() => {
    const id = setInterval(() => setTime(new Date()), 1000);
    return () => clearInterval(id);
  }, []);
  return <time>{time.toLocaleTimeString('en-GB', { hour12: false })}</time>;
}

function Statusline({ online, running, single }: { online: number; running: number; single: boolean }) {
  const state = useStore(s => s);
  const pending = state.pendingApprovals;
  const linkTag = state.demo ? 'SIM' : state.connection === 'live' ? 'SSE' : state.connection === 'offline' ? 'OFFLINE' : 'SYNC';
  const missionText = running
    ? `${running} 路 Agent 运行中${pending ? ` · ${pending} 待审批` : ''}`
    : `${online} 节点在线 · 全节点待命${pending ? ` · ${pending} 待审批` : ''}`;
  return <div class="statusline">
    <div><span class="sig-bars" aria-hidden="true"><i/><i/><i/><i/></span><b>{state.demo ? 'SANDBOX' : 'TELEMETRY'}</b><i/>
      {state.demo ? '隔离演示' : state.connection === 'live' ? '本机回环' : state.connection === 'offline' ? '重连中' : '正在连接'}
      <span class="dim">/</span> {state.demo ? '多机模拟模式' : single ? '单机核心模式' : '多机协同'}</div>
    <div class="status-center"><span class="mission-pill" data-idle={!running}><i/><b>{running ? 'ACTIVE' : 'IDLE'}</b>
      <span>{missionText}</span></span></div>
    <div><span class="dim">LOCAL TIME</span><LiveClock/><span title="状态接口往返时间"><Activity size={13}/> {linkTag} · GET RTT</span>
      {state.demo ? 'SIM' : nodeRtt(state.connection === 'offline' ? undefined : state.hubRtt)}</div>
  </div>;
}

export default function TopologyView() {
  const mobile = useMedia('(max-width:890px)');
  const data = useTopology(mobile);
  const [view, setViewState] = useState<'board' | 'cloud'>(() => {
    try { return localStorage.getItem('hyperade-topo-view') === 'cloud' ? 'cloud' : 'board'; } catch { return 'board'; }
  });
  const setView = (next: 'board' | 'cloud') => {
    setViewState(next);
    try { localStorage.setItem('hyperade-topo-view', next); } catch { /* Storage can be unavailable. */ }
  };
  const [discovering, setDiscovering] = useState(false);
  const [colabOpen, setColabOpen] = useState(false);
  const [computeNode, setComputeNode] = useState('');
  const [agentNode, setAgentNode] = useState('');
  const [notice, setNotice] = useState('');
  const [qrOpen, setQrOpen] = useState(false);

  const openDiscovery = () => setDiscovering(true);
  const props = { data, onPair: openDiscovery };
  const activeCount = data.demo
    ? data.nodes.reduce((n, row) => n + row.adapters.filter(a => data.running(row, a)).length, 0)
    : data.observedCount;

  return <section class="topology-page" aria-label="多机拓扑图">
    {!mobile && <>
      <div class="mast refined"><div class="mast-photo"/><div class="mast-grid"/><div class="mast-ruler" aria-hidden="true"/>
        <div class="mast-text"><div class="eyebrow"><span>///</span> CONTROL ROOM</div><h1>Hyper <strong>ADE 控制室</strong></h1>
          <p><span>{data.singleNode ? '单机核心 · 零依赖开箱即用' : data.fleetMode ? `舰队协同 · ${data.nodes.length} 节点控制平面` : '多节点协同 · 联机作战终端'}</span></p></div>
        <div class="edition"><small>OPEN CORE</small><b>0<span>4</span></b><small>STAGE EDITION</small></div>
      </div>
      <Statusline online={data.online} running={activeCount} single={data.singleNode}/>
    </>}
    {notice && <Notice>{notice}</Notice>}
    <Suspense fallback={<Notice>正在加载拓扑…</Notice>}>
      {mobile ? <MobileHome {...props}/> : <div class="view-deck" data-view={view}>
        {view === 'cloud'
          ? <DesktopCloud {...props} onSelectHost={id => { focusFleetNode(id); setView('board'); }}/>
          : <DesktopBoard {...props} onQr={() => setQrOpen(true)} onColab={() => setColabOpen(true)} onCompute={setComputeNode}
            onManage={setAgentNode} pairOpen={discovering}/>}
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
      <span>Hyper ADE　·　v0.4.1</span>
    </footer>}
    {discovering && <Suspense fallback={null}><PairModal close={() => setDiscovering(false)} onNotice={setNotice}
      onOpenColab={() => { setDiscovering(false); setColabOpen(true); }}/></Suspense>}
    {colabOpen && <Suspense fallback={null}><ColabModal close={() => setColabOpen(false)} onNotice={setNotice}/></Suspense>}
    {computeNode && <Suspense fallback={null}><ComputeModal nodeId={computeNode} close={() => setComputeNode('')}/></Suspense>}
    {agentNode && <Suspense fallback={null}><AgentManagerModal nodeId={agentNode} close={() => setAgentNode('')}/></Suspense>}
    {qrOpen && <Suspense fallback={null}><QrModal close={() => setQrOpen(false)}/></Suspense>}
  </section>;
}
