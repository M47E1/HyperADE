import { t, withScope } from '../i18n';
import { lazy, Suspense } from 'preact/compat';
import { useEffect, useState, useMedia } from '../kit';
import { Activity, LayoutGrid, ShieldCheck, Sparkles } from '../icons';
import { useTopology } from '../topologyData';
import { nodeRtt } from '../hud';
import { focusFleetNode, useStore } from '../state';
import { Notice } from '../uiCore';

const DesktopBoard = lazy(() => withScope('board', import('../DesktopBoard')).then(m => ({ default: m.DesktopBoard })));
const DesktopCloud = lazy(() => withScope('mesh', import('../DesktopCloud')).then(m => ({ default: m.DesktopCloud })));
const MobileHome = lazy(() => withScope('mesh', import('../MobileHome')).then(m => ({ default: m.MobileHome })));
const QrModal = lazy(() => withScope('modals', import('./QrModal')));
const PairModal = lazy(() => withScope('modals', import('./PairModal')));
const ColabModal = lazy(() => withScope('modals', import('./ColabModal')));
const ComputeModal = lazy(() => withScope('modals', import('./ComputeModal')));
const AgentManagerModal = lazy(() => withScope('modals', import('./AgentManagerModal')));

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
  const linkTag = state.demo ? 'SIM' : state.connection === 'live' ? 'SSE' : state.connection === 'offline' ? t('offlineTag') : t('syncTag');
  const missionText = (running ? t('activeAgents', { running }) : t('allIdle', { online }))
    + (pending ? t('pendingCount', { pending }) : '');
  return <div class="statusline">
    <div><span class="sig-bars" aria-hidden="true"><i/><i/><i/><i/></span><b>{state.demo ? t('sandboxTag') : t('telemetryTag')}</b><i/>
      {state.demo ? t('sandbox') : state.connection === 'live' ? t('loopback') : state.connection === 'offline' ? t('retrying') : t('connectingNow')}
      <span class="dim">/</span> {state.demo ? t('simMesh') : single ? t('soloMode') : t('mesh')}</div>
    <div class="status-center"><span class="mission-pill" data-idle={!running}><i/><b>{running ? t('activeTag') : t('idleTag')}</b>
      <span>{missionText}</span></span></div>
    <div><span class="dim">{t('clock')}</span><LiveClock/><span title={t('rtt')}><Activity size={13}/> {linkTag} {t('getRtt')}</span>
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

  return <section class="topology-page" aria-label={t('topology')}>
    {!mobile && <>
      <div class="mast refined"><div class="mast-photo"/><div class="mast-grid"/><div class="mast-ruler" aria-hidden="true"/>
        <div class="mast-text"><div class="eyebrow"><span>///</span> {t('controlRoom')}</div><h1>Hyper <strong>{t('room')}</strong></h1>
          <p><span>{data.singleNode ? t('soloHint') : data.fleetMode ? t('fleetHint', { count: data.nodes.length }) : t('meshHint')}</span></p></div>
        <div class="edition"><small>{t('openCore')}</small><b>0<span>4</span></b><small>{t('edition')}</small></div>
      </div>
      <Statusline online={data.online} running={activeCount} single={data.singleNode}/>
    </>}
    {notice && <Notice>{notice}</Notice>}
    <Suspense fallback={<Notice>{t('loadTopology')}</Notice>}>
      {mobile ? <MobileHome {...props}/> : <div class="view-deck" data-view={view}>
        {view === 'cloud'
          ? <DesktopCloud {...props} onSelectHost={id => { focusFleetNode(id); setView('board'); }}/>
          : <DesktopBoard {...props} onQr={() => setQrOpen(true)} onColab={() => setColabOpen(true)} onCompute={setComputeNode}
            onManage={setAgentNode} pairOpen={discovering}/>}
        <div class="mode-rail"><i class="rail-cap"/><div class="topo-mode-switch" role="group" aria-label={t('topologyMode')}>
          <button type="button" aria-pressed={view === 'board'} onClick={() => setView('board')}><LayoutGrid size={14}/>{t('board')}</button>
          <button type="button" aria-pressed={view === 'cloud'} onPointerEnter={() => void import('../DesktopCloud').catch(() => {})}
            onClick={() => setView('cloud')}><Sparkles size={14}/>{t('cloud')}</button>
        </div><i class="rail-cap"/></div>
      </div>}
    </Suspense>
    {!mobile && <footer class="page-foot">
      <span><ShieldCheck size={13}/> {data.demo ? t('demoTag') : t('loopTag')}</span>
      <span>{t('meshTag')} {data.online}/{data.nodes.length} {t('onlineTag')}</span>
      <span>{t('footer')}</span>
    </footer>}
    {discovering && <Suspense fallback={null}><PairModal close={() => setDiscovering(false)} onNotice={setNotice}
      onOpenColab={() => { setDiscovering(false); setColabOpen(true); }}/></Suspense>}
    {colabOpen && <Suspense fallback={null}><ColabModal close={() => setColabOpen(false)} onNotice={setNotice}/></Suspense>}
    {computeNode && <Suspense fallback={null}><ComputeModal nodeId={computeNode} close={() => setComputeNode('')}/></Suspense>}
    {agentNode && <Suspense fallback={null}><AgentManagerModal nodeId={agentNode} close={() => setAgentNode('')}/></Suspense>}
    {qrOpen && <Suspense fallback={null}><QrModal close={() => setQrOpen(false)}/></Suspense>}
  </section>;
}
