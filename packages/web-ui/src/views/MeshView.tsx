import { useEffect, useState } from 'preact/hooks';
import { discoverMesh, errorText, pairPeer, unpairPeer } from '../api';
import { AgentIcon, RadarIcon } from '../icons';
import { beginWrite, getState, refreshMesh, useStore } from '../state';
import { agentDisplay } from '../types';
import type { DiscoveredPeer, Discovery } from '../types';
import { Modal, NodeIcon, Notice, PageHeading } from '../ui';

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

export default function MeshView() {
  const nodes = useStore(state => state.nodes);
  const self = useStore(state => state.mesh?.self?.id);
  const peers = useStore(state => state.mesh?.peers);
  const demo = useStore(state => state.demo);
  const epoch = useStore(state => state.epoch);
  const ready = useStore(state => Boolean(state.mesh));
  const icons = useStore(state => state.theme.node_icons);
  const [discovery, setDiscovery] = useState<Discovery>();
  const [scan, setScan] = useState(0);
  const [scanning, setScanning] = useState(false);
  const [error, setError] = useState('');
  const [paired, setPaired] = useState('');
  const [target, setTarget] = useState<PairTarget>();
  const [revoke, setRevoke] = useState<{ id: string; name: string }>();
  const [revoking, setRevoking] = useState(false);
  const [revokeError, setRevokeError] = useState('');
  const [notice, setNotice] = useState('');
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
    if (!ready) return;
    const abort = new AbortController();
    setError(''); setScanning(true);
    void discoverMesh(abort.signal).then(result => { if (!abort.signal.aborted) setDiscovery(result); })
      .catch(error => { if (!abort.signal.aborted) setError(errorText(error)); })
      .finally(() => { if (!abort.signal.aborted) setScanning(false); });
    return () => abort.abort();
  }, [scan, ready]);
  const nearby = discovery?.peers.map(discoveredPeer).filter(peer =>
    !peer.paired && peer.key !== paired && peer.ip !== discovery.self?.tailscale_ip && !(peer.id && peer.id === self) &&
    !nodes.some(node => node.id === peer.id || node.tailscale_ip === peer.ip));

  return <section class="page stack">
    <PageHeading index="03 · MESH" title="节点组网">查看已配对节点、连接状态和代理，也可以发现同一 Tailscale 网络中的新节点。</PageHeading>
    {notice && <Notice>{notice}</Notice>}
    <div class="row spread"><h2>已配对节点</h2><span class="badge">{nodes.length} 个节点</span></div>
    <div class="node-grid">
      {nodes.map(node => <article class="panel node-card stack" key={node.id}>
        <header class="row spread"><NodeIcon src={icons?.[node.id] ?? node.icon}/>
          <span class={`badge ${node.online === true ? 'good' : ''}`}><i class={node.online === true ? 'dot online' : 'dot'}/>{node.online === true ? '在线' : node.online === false ? '离线' : '状态未知'}</span>
        </header>
        <div><h3>{node.name}</h3><small class="muted">{node.tailscale_ip ?? node.id}{node.id === self ? ' · 本机' : ''}</small></div>
        <div class="row wrap"><span class="badge">RTT {Number.isFinite(node.rtt_ms) && node.rtt_ms != null ? `${node.rtt_ms} ms` : '—'}</span>
          {node.drop_enabled && <span class="badge">Drop v2</span>}</div>
        <div class="row wrap">{node.adapters.length ? node.adapters.map(({ id, online, display_name }) =>
          <span class="badge" key={id}><AgentIcon id={id}/>{agentDisplay(id, display_name)}{online === false ? ' · 离线' : ''}</span>) : <small class="muted">未报告启用的代理</small>}</div>
        {!demo && node.id !== self && peers?.some(peer => peer.id === node.id) &&
          <button type="button" onClick={() => { setRevokeError(''); setRevoke(node); }}>解除配对</button>}
      </article>)}
      {!nodes.length && <div class="empty panel">暂时没有节点。</div>}
    </div>
    <section class="panel stack">
      <header class="row spread wrap"><div class="row"><RadarIcon/><h2>Tailscale 发现</h2></div>
        <button type="button" disabled={scanning || !ready} onClick={() => setScan(value => value + 1)}>{scanning ? '扫描中…' : '重新扫描'}</button></header>
      {error && <Notice error>{error}</Notice>}
      {paired && <Notice>已确认节点配对。</Notice>}
      {!ready ? <p class="empty">连接网关后即可发现节点。</p> : !scanning && !error && !nearby?.length ? <p class="empty">未发现新的可配对节点。</p> : null}
      {nearby?.map(peer => <div class="peer-row row spread wrap" key={peer.key}>
        <div class="row"><NodeIcon/><div><strong>{peer.name}</strong><br/><small class="muted">{peer.ip} · {peer.online === true ? '在线' : peer.online === false ? '离线' : '状态未知'}</small></div></div>
        <button type="button" disabled={peer.online === false} onClick={() => setTarget(peer)}>输入配对码</button>
      </div>)}
    </section>
    {target && <PairDialog key={target.key} peer={target} close={() => setTarget(undefined)} success={() => { setPaired(target.key); setTarget(undefined); }}/>}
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
