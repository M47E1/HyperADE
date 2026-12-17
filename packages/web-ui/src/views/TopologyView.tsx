import { t } from '../i18n';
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
    ? (pending ? t('topo.agentsRunningPending', { running, pending }) : t('topo.agentsRunning', { running }))
    : (pending ? t('topo.allStandbyPending', { online, pending }) : t('topo.allStandby', { online }));
  return <div class="statusline">
    <div><span class="sig-bars" aria-hidden="true"><i/><i/><i/><i/></span><b>{state.demo ? 'SANDBOX' : 'TELEMETRY'}</b><i/>
      {state.demo ? t('topo.connDemo') : state.connection === 'live' ? t('topo.connLive') : state.connection === 'offline' ? t('topo.connOffline') : t('topo.connConnecting')}
      <span class="dim">/</span> {state.demo ? t('topo.modeDemo') : single ? t('topo.modeSingle') : t('topo.modeMulti')}</div>
    <div class="status-center"><span class="mission-pill" data-idle={!running}><i/><b>{running ? 'ACTIVE' : 'IDLE'}</b>
      <span>{missionText}</span></span></div>
    <div><span class="dim">LOCAL TIME</span><LiveClock/><span title={t('topo.rttTitle')}><Activity size={13}/> {linkTag} · GET RTT</span>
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

  return <section class="topology-page" aria-label={t('nav.topology')}>
    {!mobile && <>
      <div class="mast refined"><div class="mast-photo"/><div class="mast-grid"/><div class="mast-ruler" aria-hidden="true"/>
        <div class="mast-text"><div class="eyebrow"><span>///</span> CONTROL ROOM</div><h1>Hyper <strong>{t('topo.controlRoomTitle')}</strong></h1>
          <p><span>{data.singleNode ? t('topo.subtitleSingle') : data.fleetMode ? t('topo.subtitleFleet', { count: data.nodes.length }) : t('topo.subtitleMulti')}</span></p></div>
        <div class="edition"><small>OPEN CORE</small><b>0<span>4</span></b><small>STAGE EDITION</small></div>
      </div>
      <Statusline online={data.online} running={activeCount} single={data.singleNode}/>
    </>}
    {notice && <Notice>{notice}</Notice>}
    <Suspense fallback={<Notice>{t('topo.loading')}</Notice>}>
      {mobile ? <MobileHome {...props}/> : <div class="view-deck" data-view={view}>
        {view === 'cloud'
          ? <DesktopCloud {...props} onSelectHost={id => { focusFleetNode(id); setView('board'); }}/>
          : <DesktopBoard {...props} onQr={() => setQrOpen(true)} onColab={() => setColabOpen(true)} onCompute={setComputeNode}
            onManage={setAgentNode} pairOpen={discovering}/>}
        <div class="mode-rail"><i class="rail-cap"/><div class="topo-mode-switch" role="group" aria-label={t('topo.viewSwitchAria')}>
          <button type="button" aria-pressed={view === 'board'} onClick={() => setView('board')}><LayoutGrid size={14}/>{t('topo.viewBoard')}</button>
          <button type="button" aria-pressed={view === 'cloud'} onPointerEnter={() => void import('../DesktopCloud').catch(() => {})}
            onClick={() => setView('cloud')}><Sparkles size={14}/>{t('topo.viewCloud')}</button>
        </div><i class="rail-cap"/></div>
      </div>}
    </Suspense>
    {!mobile && <footer class="page-foot">
      <span><ShieldCheck size={13}/> {data.demo ? 'SANDBOX DEMO' : 'LOOPBACK ONLY'}</span>
      <span>OPEN CORE // MESH · {data.online}/{data.nodes.length} ONLINE</span>
      <span>HyperADE · v0.4.1</span>
    </footer>}
    {discovering && <Suspense fallback={null}><PairModal close={() => setDiscovering(false)} onNotice={setNotice}
      onOpenColab={() => { setDiscovering(false); setColabOpen(true); }}/></Suspense>}
    {colabOpen && <Suspense fallback={null}><ColabModal close={() => setColabOpen(false)} onNotice={setNotice}/></Suspense>}
    {computeNode && <Suspense fallback={null}><ComputeModal nodeId={computeNode} close={() => setComputeNode('')}/></Suspense>}
    {agentNode && <Suspense fallback={null}><AgentManagerModal nodeId={agentNode} close={() => setAgentNode('')}/></Suspense>}
    {qrOpen && <Suspense fallback={null}><QrModal close={() => setQrOpen(false)}/></Suspense>}
  </section>;
}
