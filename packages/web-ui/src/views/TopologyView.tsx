import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { discoverMesh, errorText, pairPeer, unpairPeer } from '../api';
import { RadarIcon, TerminalIcon, UploadIcon } from '../icons';
import { ExtensionHost, extensionSlots } from '../extensions';
import { nodeRtt, Portrait } from '../hud';
import { beginWrite, getState, nodeAvailability, nodeIsOnline, observedRunning, refreshMesh, selectCommander, useStore } from '../state';
import { agentDisplay, spriteFamily } from '../types';
import type { DiscoveredPeer, Discovery } from '../types';
import { Modal, NodeIcon, Notice } from '../ui';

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

type Node = ReturnType<typeof getState>['nodes'][number];
type Edges = Pick<DOMRect, 'left' | 'right' | 'top' | 'height'>;

export function corridorBeams(deck: Edges, left: Edges, orb: Edges, right: Edges) {
  const y = orb.top - deck.top + orb.height / 2;
  function path(start: number, end: number, flip = false) {
    const width = flip ? start - end : end - start;
    if (width <= 2) return '';
    const a = start - deck.left, b = end - deck.left;
    const step = Math.min(12, width / 3);
    const mid = (a + b) / 2, incline = flip ? -step : step;
    return [-4, 4].map(d => `M${a} ${y + d - step}H${mid - incline / 2}L${mid + incline / 2} ${y + d}H${b}`).join(' ');
  }
  return { left: path(left.right, orb.left), right: path(right.left, orb.right, true) };
}

function Unit({ node, agent, stage, code }: { node: Node; agent: Node['adapters'][number]; stage: boolean; code: string }) {
  const [hover, setHover] = useState(false);
  const demo = useStore(state => state.demo);
  const running = useStore(state => {
    const prefix = JSON.stringify([node.id, agent.id]).slice(0, -1) + ',';
    for (const key of state.threads.keys()) if (key.startsWith(prefix) && observedRunning(state, key)) return true;
    for (const key of state.runningLists.keys()) if (key.startsWith(prefix) && observedRunning(state, key)) return true;
    return false;
  });
  const online = nodeIsOnline(node) && (agent.online === true || (demo && agent.online === undefined));
  const capabilities = [agent.capabilities?.models && '模型', agent.capabilities?.approvals && '审批',
    agent.capabilities?.media && '附件'].filter(Boolean).join(' · ');
  return <button type="button" class={`unit ${stage ? 'stage' : 'strip'}`} style={{ '--unit': spriteFamily(agent.id)[1] }}
    onPointerEnter={() => setHover(true)} onPointerLeave={() => setHover(false)}
    onClick={() => {
      const current = getState().selection;
      if (current.node !== node.id || current.adapter !== agent.id)
        selectCommander({ node: node.id, adapter: agent.id, workspace: '', thread: '' });
      location.hash = '#commander';
    }}>
    <span class="unit-surface"/><span class="unit-copy"><small>{code} / {agent.id.toUpperCase()}</small>
      <strong>{agentDisplay(agent.id, agent.display_name)}</strong>
      <span class="unit-caption">{capabilities || '点击直达总指挥'}</span>
      <span class="unit-meta"><span class="badge"><i class={online ? 'dot online' : 'dot'}/>
        {running && nodeIsOnline(node) ? '已观测运行' : online ? '待命' : node.online === undefined ? '状态未知'
          : agent.online === false || node.online === false ? '离线' : '未报告'}</span>
        <span class="unit-enter">进入指挥 ↗</span></span></span>
    <Portrait adapter={agent.id} mood={running ? (stage ? 'full' : 'focus') : hover ? 'happy' : 'smile'} className="character"/>
  </button>;
}

export default function TopologyView() {
  const nodes = useStore(state => state.nodes);
  const self = useStore(state => state.mesh?.self?.id);
  const peers = useStore(state => state.mesh?.peers);
  const demo = useStore(state => state.demo);
  const epoch = useStore(state => state.epoch);
  const ready = useStore(state => Boolean(state.mesh));
  const extensions = useStore(state => state.extensions);
  const icons = useStore(state => state.theme.node_icons);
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
  const deck = useRef<HTMLDivElement>(null);
  const [beams, setBeams] = useState({ left: '', right: '' });
  useLayoutEffect(() => {
    const root = deck.current!;
    const orb = root.querySelector('.orb')!;
    const left = root.querySelector('.local-column')!;
    const right = root.querySelector('.remote-column')!;
    const measure = () => {
      const next = corridorBeams(root.getBoundingClientRect(), left.getBoundingClientRect(), orb.getBoundingClientRect(), right.getBoundingClientRect());
      setBeams(old => old.left === next.left && old.right === next.right ? old : next);
    };
    const observer = new ResizeObserver(measure);
    for (const item of [root, orb, left, right]) observer.observe(item);
    measure();
    return () => observer.disconnect();
  }, []);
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


  const local = (demo ? undefined : nodes.find(node => node.id === self)) ?? nodes[0];
  const remotes = nodes.filter(node => node !== local);
  const online = nodes.filter(nodeIsOnline).length;
  const onlineRemote = remotes.find(node => nodeIsOnline(node) && nodeRtt(node.rtt_ms) !== '—');
  const openDiscovery = () => { setDiscovery(undefined); setDiscovering(true); setScan(value => value + 1); };

  function device(node: Node, isLocal: boolean, index: number) {
    const live = nodeIsOnline(node);
    const code = index < 26 ? String.fromCharCode(65 + index) : String(index + 1);
    const metrics = <span class={`badge ${live ? 'good' : ''}`}><i class={live ? 'dot online' : 'dot'}/>
      {nodeAvailability(node)} · RTT {nodeRtt(node.rtt_ms)}</span>;
    return <article class="device-col" key={node.id}>
      <header class="device" data-scope={isLocal ? 'local' : 'remote'}>
        <NodeIcon src={icons?.[node.id] ?? node.icon}/>
        <div class="device-name"><small>NODE {code} / {isLocal ? 'LOCAL COMPUTE' : 'REMOTE COMPUTE'}</small>
          <h2>{node.name}</h2></div>
        <div class="device-metrics">{!demo && extensions.length && extensionSlots(extensions, { kind: 'topology_header_widget', local: isLocal }).length
          ? <ExtensionHost kind="topology_header_widget" extensions={extensions} nodeId={node.id} local={isLocal}/> : metrics}</div>
      </header>
      <ExtensionHost kind="topology_node_card" extensions={extensions} nodeId={node.id} local={isLocal} position="before_agents"/>
      <div class="section-label"><b>///</b> AGENT ROSTER <i/> {String(node.adapters.length).padStart(2, '0')}</div>
      {node.adapters.length ? node.adapters.map((agent, i) => <Unit key={agent.id} node={node} agent={agent} stage={i === 0}
        code={`${code}.${String(i + 1).padStart(2, '0')}`}/>)
        : <div class="panel empty">节点尚未报告代理。</div>}
      <ExtensionHost kind="topology_node_card" extensions={extensions} nodeId={node.id} local={isLocal} position="after_agents"/>
      {!demo && !isLocal && peers?.some(peer => peer.id === node.id) &&
        <button type="button" class="unpair" onClick={() => { setRevokeError(''); setRevoke(node); }}>解除配对</button>}
    </article>;
  }

  return <section class="page stack" aria-label="拓扑大屏">
    {notice && <Notice>{notice}</Notice>}
    <div class="topology" ref={deck}>
      <svg class="beams" aria-hidden="true" fill="none">
        {local && beams.left && <path d={beams.left} class={nodeIsOnline(local) ? 'beam-live' : ''}/>}
        {remotes.length > 0 && beams.right && <path d={beams.right} class={remotes.some(nodeIsOnline) ? 'beam-live' : ''}/>}
      </svg>
      <div class="local-column">{local ? device(local, true, 0) : <div class="panel empty">等待本机节点接入</div>}</div>
      <section class="relay">
        <header class="row spread wrap"><h2>PATCH BAY</h2><span class="badge">{demo ? 'LIVE DEMO' : '1-RTT MESH'}</span></header>
        <div class="orb" aria-label="Tailscale 路由">
          <div class="tickring"/><div class="orb-sweep"/>
          <div class="orb-core"><div class="dots-nine" aria-hidden="true">{Array.from({ length: 9 }, (_, i) => <i key={i}/>)}</div>
            <b>TAILSCALE</b><small>{online} / {nodes.length} ONLINE</small><small>{demo ? 'SIM' : `RTT ${nodeRtt(onlineRemote?.rtt_ms)}`}</small></div>
        </div>
        <div class="route-note"><span class="route-leds" aria-hidden="true"><i/><i/><i/></span>
          {demo ? '模拟路由' : remotes.some(nodeIsOnline) ? '已报告在线对端' : '等待对端上线'}</div>
        <div class="patch-actions">
          <button type="button" disabled={!ready || demo} onClick={openDiscovery}><RadarIcon/><span>Tailscale 发现与配对</span></button>
          <a href="#commander"><TerminalIcon/><span>总指挥</span></a>
          <a href="#drop"><UploadIcon/><span>文件投递</span></a>
          <ExtensionHost kind="patch_bay_item" extensions={extensions}/>
        </div>
        <footer class="bus"><i aria-hidden="true"/>BUS // 001 · OPEN CORE</footer>
      </section>
      <div class="remote-column">
        {remotes.length ? remotes.map((node, i) => device(node, false, i + 1))
          : <article class="panel stack standby"><span class="eyebrow">NODE B / STANDBY</span>
            <h2>等待对端接入</h2><p class="muted">{demo ? '暂无其他演示节点' : '通过 Tailscale 发现节点后输入配对码。'}</p>
            {!demo && <button type="button" disabled={!ready} onClick={openDiscovery}>发现并配对</button>}</article>}
      </div>
    </div>
    {discovering && !target && <Modal title="Tailscale 发现与配对" close={() => setDiscovering(false)}>
      <div class="stack">
        <div class="row spread"><span class="eyebrow">PATCH BAY / DISCOVERY</span>
          <button type="button" disabled={scanning} onClick={openDiscovery}>{scanning ? '扫描中…' : '重新扫描'}</button></div>
        {error && <Notice error>{error}</Notice>}
        {!scanning && !error && !nearby?.length && <p class="empty">未发现可配对的新节点。请确认两端已加入同一 Tailscale 网络。</p>}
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
  </section>;
}
