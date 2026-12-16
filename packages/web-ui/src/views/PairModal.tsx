import { useEffect, useState } from '../kit';
import { discoverMesh, errorText, pairPeer, unpairPeer } from '../api';
import { RefreshButton } from '../RefreshButton';
import { RefreshCw } from '../IconsExtra';
import { beginWrite, getState, refreshMesh, useStore } from '../state';
import type { DiscoveredPeer, Discovery } from '../types';
import { Modal, NodeIcon, Notice } from '../ui';

function discoveredPeer(peer: DiscoveredPeer) {
  const current = 'hostname' in peer;
  const ip = peer.tailscale_ip;
  const port = peer.port ?? 18090;
  return {
    key: `${ip}/${port}`, id: current ? peer.node_id : peer.id,
    name: (current ? peer.hostname : peer.name) || ip, ip, port,
    online: current ? peer.online : undefined, paired: current && peer.paired,
  };
}

type PairTarget = ReturnType<typeof discoveredPeer>;

function PairDialog({ peer, close, success }: { peer: PairTarget; close: () => void; success: (transport?: string) => void }) {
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
      success(result.transport);
      void refreshMesh();
    } catch (err) { setError(errorText(err)); }
    finally { end?.(); setBusy(false); }
  }
  return <Modal title="配对节点" close={close} busy={busy}>
    <form class="stack" onSubmit={event => { event.preventDefault(); void submit(); }}>
      <p>确认对端是 <strong>{peer.name}</strong>，再输入对端显示的 6 位代码。</p>
      <label class="field"><span>节点 IP</span><input type="text" value={peer.ip} readOnly/></label>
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

export default function PairModal({ close, onNotice, onOpenColab }: {
  close: () => void;
  onNotice: (msg: string) => void;
  onOpenColab?: () => void;
}) {
  const nodes = useStore(state => state.nodes);
  const self = useStore(state => state.mesh?.self?.id);
  const peers = useStore(state => state.mesh?.peers);
  const demo = useStore(state => state.demo);
  const epoch = useStore(state => state.epoch);
  const ready = useStore(state => Boolean(state.mesh));
  const [discovery, setDiscovery] = useState<Discovery>();
  const [scan, setScan] = useState(0);
  const [scanning, setScanning] = useState(false);
  const [error, setError] = useState('');
  const [paired, setPaired] = useState('');
  const [target, setTarget] = useState<PairTarget>();
  const [revoke, setRevoke] = useState<{ id: string; name: string }>();
  const [revoking, setRevoking] = useState(false);
  const [revokeError, setRevokeError] = useState('');
  const [lanIp, setLanIp] = useState('');
  const [lanPort, setLanPort] = useState('18090');

  useEffect(() => {
    if (!ready || demo) return;
    const abort = new AbortController();
    setError(''); setScanning(true);
    void discoverMesh(abort.signal).then(result => { if (!abort.signal.aborted) setDiscovery(result); })
      .catch(err => { if (!abort.signal.aborted) setError(errorText(err)); })
      .finally(() => { if (!abort.signal.aborted) setScanning(false); });
    return () => abort.abort();
  }, [scan, ready, demo]);

  async function unpair() {
    if (revoking || !revoke || getState().demo || getState().mesh?.self?.id === revoke.id ||
        !getState().mesh?.peers?.some(peer => peer.id === revoke.id)) return;
    setRevoking(true); setRevokeError(''); onNotice('');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      const result = await unpairPeer(revoke.id);
      if (result?.unpaired !== true || result.node_id !== revoke.id || typeof result.remote_revoked !== 'boolean') {
        throw new Error('未收到有效的解除配对回执。');
      }
      onNotice(result.remote_revoked ? `已解除与 ${revoke.name} 的配对，并确认远端撤销。`
        : `已在本地移除 ${revoke.name}；远端离线或未确认撤销。`);
      setRevoke(undefined); setPaired('');
      await refreshMesh();
      setScan(v => v + 1);
    } catch (err) { setRevokeError(errorText(err)); }
    finally { end?.(); setRevoking(false); }
  }

  const nearby = discovery?.peers.map(discoveredPeer).filter(peer =>
    !peer.paired && peer.key !== paired && peer.ip !== discovery.self?.tailscale_ip && !(peer.id && peer.id === self) &&
    !nodes.some(node => node.id === peer.id || node.tailscale_ip === peer.ip));

  if (target) {
    return <PairDialog key={target.key} peer={target} close={() => setTarget(undefined)} success={transport => {
      setPaired(target.key); setTarget(undefined); close();
      onNotice(transport === 'lan' ? '已确认局域网节点配对（LAN）。' : '已确认节点配对。');
    }}/>;
  }
  if (revoke) {
    return <Modal title="解除配对" close={() => setRevoke(undefined)} busy={revoking}>
      <div class="stack">
        <p>解除与 <strong>{revoke.name}</strong> 的配对？对端不可达时仅移除本地记录，无法确认远端撤销。</p>
        {revokeError && <Notice error>{revokeError}</Notice>}
        <div class="row wrap">
          <button type="button" disabled={revoking} onClick={() => setRevoke(undefined)}>返回</button>
          <button type="button" disabled={revoking} class="primary" onClick={() => void unpair()}>{revoking ? '正在解除…' : '确认解除配对'}</button>
        </div>
      </div>
    </Modal>;
  }

  return <Modal title="节点发现与配对" close={close}>
    <div class="stack">
      <div class="row spread">
        <span class="eyebrow">PATCH BAY / DISCOVERY</span>
        <RefreshButton disabled={scanning} onClick={() => { setDiscovery(undefined); setScan(v => v + 1); }}>
          <RefreshCw size={14}/>{scanning ? '扫描中…' : '重新扫描'}
        </RefreshButton>
      </div>
      {error && <Notice error>{error}</Notice>}
      {!scanning && !error && !nearby?.length && <p class="empty">未发现新的 Tailscale 节点。可在下方填内网 IP 直连配对，或接入临时云算力。</p>}
      {peers?.filter(peer => peer.id !== self).map(peer => <div class="peer-row row spread wrap" key={peer.id}>
        <div class="row"><NodeIcon/><div><strong>{peer.name}</strong><br/><small>已配对 · {peer.tailscale_ip}</small></div></div>
        <button type="button" onClick={() => { setRevokeError(''); setRevoke(peer); }}>解除配对</button>
      </div>)}
      {nearby?.map(peer => <div class="peer-row row spread wrap" key={peer.key}>
        <div class="row"><NodeIcon/><div><strong>{peer.name}</strong><br/><small>{peer.ip} · {peer.online === false ? '离线' : '可尝试连接'}</small></div></div>
        <button type="button" disabled={peer.online === false} onClick={() => setTarget(peer)}>输入配对码</button>
      </div>)}
      <form class="peer-row stack" onSubmit={event => {
        event.preventDefault();
        const ip = lanIp.trim();
        const port = Number(lanPort);
        if (!ip || !Number.isInteger(port) || port < 1024 || port > 65535) return;
        setTarget({ key: `${ip}/${port}`, id: null, name: `LAN · ${ip}`, ip, port, online: true, paired: false });
      }}>
        <small>TIER 2 // 局域网直连配对（需在 nodes.json 配置 hub.lan_pair_cidrs）</small>
        <div class="row wrap">
          <input type="text" placeholder="内网 IP，如 192.168.1.20" value={lanIp} onInput={e => setLanIp(e.currentTarget.value)} style={{ flex: 1, minWidth: '140px' }}/>
          <input type="number" min={1024} max={65535} value={lanPort} onInput={e => setLanPort(e.currentTarget.value)} style={{ width: '90px' }} aria-label="端口"/>
          <button type="submit" disabled={!lanIp.trim()}>局域网配对</button>
        </div>
      </form>
      {onOpenColab && <div class="peer-row row spread wrap">
        <div><strong>Colab / 临时云 GPU 算力</strong><br/><small>5 分钟短码 + 3 行 Python 出站连接 · 零公网开端口</small></div>
        <button type="button" class="primary" onClick={onOpenColab}>生成接入短码</button>
      </div>}
    </div>
  </Modal>;
}
