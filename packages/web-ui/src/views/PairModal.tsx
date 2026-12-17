import { useId } from 'preact/hooks';
import { useEffect, useRef, useState } from '../kit';
import { discoverMesh, errorText, pairPeer, unpairPeer } from '../api';
import { RefreshButton } from '../RefreshButton';
import { RefreshCw } from '../IconsExtra';
import { beginWrite, getState, refreshMesh, subscribePeerPaired, useStore, type PairedPeer } from '../state';
import type { DiscoveredPeer, Discovery, PairResponse } from '../types';
import { Modal, NodeIcon, Notice } from '../ui';
import { changeHostNode, readHostNode, setupError } from './setupApi';
import type { HostNode } from './setupApi';
import './pair.css';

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

function PairDialog({ peer, close, success, localSetup }: {
  peer: PairTarget; close: () => void; success: (receipt: PairResponse) => void; localSetup: boolean;
}) {
  const epoch = useStore(state => state.epoch);
  const [code, setCode] = useState('');
  const [mutual, setMutual] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function submit() {
    if (!/^[0-9]{6}$/.test(code) || busy) return;
    setBusy(true);
    setError('');
    let end: (() => void) | undefined;
    try {
      end = beginWrite(epoch);
      const result = await pairPeer({ code, tailscale_ip: peer.ip, port: peer.port, mutual: localSetup && mutual });
      if (!result?.paired) throw new Error(result?.error || '配对没有成功。请确认对端代码后重试。');
      success(result);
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
      {localSetup && <label class="row"><input type="checkbox" checked={mutual} disabled={busy}
        onChange={event => setMutual(event.currentTarget.checked)}/>双向互控（配对后两台电脑自动互通）</label>}
      {error && <Notice error>{error}</Notice>}
      <button type="submit" class="primary" disabled={busy || code.length !== 6}>{busy ? '正在配对…' : '确认配对'}</button>
    </form>
  </Modal>;
}

function HostNodePanel({ setWorking, close }: { setWorking: (value: boolean) => void; close: () => void }) {
  const [host, setHost] = useState<HostNode>();
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState('');
  const [deadline, setDeadline] = useState(0);
  const [now, setNow] = useState(0);
  const attempt = useRef<string>();
  const mutation = useRef(0);
  const updating = useRef(false);
  const [paired, setPaired] = useState<PairedPeer>();
  const closeRef = useRef(close);
  closeRef.current = close;

  useEffect(() => {
    if (paired) return;
    return subscribePeerPaired(peer => {
      if (!updating.current && peer.challenge_id === attempt.current) setPaired(current => current ?? peer);
    });
  }, [paired]);

  useEffect(() => {
    if (paired) return;
    const abort = new AbortController();
    let timer: number;
    const read = async () => {
      const version = mutation.current;
      if (!updating.current) {
        try {
          const next = await readHostNode(abort.signal);
          if (!abort.signal.aborted && version === mutation.current) show(next);
        } catch (err) {
          if (!abort.signal.aborted && version === mutation.current) setError(setupError(errorText(err)));
        } finally {
          if (!abort.signal.aborted && version === mutation.current) setBusy(false);
        }
      }
      if (!abort.signal.aborted) timer = window.setTimeout(() => void read(), 2000);
    };
    void read();
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, [paired]);

  useEffect(() => {
    if (!paired) return;
    const timer = window.setTimeout(() => {
      void refreshMesh();
      closeRef.current();
    }, 1500);
    return () => window.clearTimeout(timer);
  }, [paired]);

  function show(next: HostNode) {
    const time = Date.now();
    const id = next.active_code?.challenge_id ?? next.pending_challenge_id;
    const receipt = next.pair_receipt;
    if (receipt?.challenge_id && receipt.challenge_id === attempt.current) setPaired(current => current ?? receipt);
    const unchanged = id === attempt.current;
    attempt.current = id;
    setHost(next); setNow(time); setError('');
    const expires = time + 1000 * (next.active_code?.expires_in ?? 0);
    setDeadline(previous => unchanged && previous ? Math.min(previous, expires) : expires);
  }

  const seconds = Math.max(0, Math.ceil((deadline - now) / 1000));
  useEffect(() => {
    if (!deadline || paired) return;
    const timer = window.setInterval(() => {
      const time = Date.now();
      setNow(time);
      if (time >= deadline) window.clearInterval(timer);
    }, 250);
    return () => window.clearInterval(timer);
  }, [deadline, paired]);

  async function update(action: 'enable' | 'code' | 'disable') {
    if (busy || updating.current) return;
    updating.current = true;
    mutation.current++;
    attempt.current = undefined;
    setBusy(true); setWorking(true); setError('');
    try { show(await changeHostNode(action)); }
    catch (err) { setError(setupError(errorText(err))); }
    finally { updating.current = false; setBusy(false); setWorking(false); }
  }

  if (paired) return <div class="panel stack" role="status">
    <strong>已与 {paired.name} 配对成功</strong>
    <p class="muted">即将刷新节点拓扑并关闭窗口。</p>
  </div>;

  return <div class="stack peer-row">
    <p>开启后，同一 Tailscale 私网内的电脑可用 6 位配对码连接你；双方支持时，一次配对即可互控。</p>
    {error && <Notice error>{error}</Notice>}
    {host?.error && !error && <Notice error>{host.error}</Notice>}
    {!busy && host && !host.tailscale_available && !host.running &&
      <Notice>未检测到 Tailscale IPv4。请先打开并连接 Tailscale，再试一次。</Notice>}
    {host?.running && <>
      <p><strong>{host.name}</strong> · <code>{host.tailscale_ip}:{host.port}</code></p>
      <div class="panel stack host-code" data-expired={!seconds || !host.active_code}>
        {seconds > 0 && host.active_code ? <>
          <strong class="pair-code">{host.active_code.code}</strong>
          <small>剩余 {seconds} 秒 · 单次有效</small>
        </> : host.pending_challenge_id ? <span role="status">配对码已使用，正在等待对端确认…</span>
          : <button type="button" class="primary" disabled={busy} onClick={() => void update('code')}>已过期 · 重新生成</button>}
      </div>
      {host.fingerprint && <div><small>Ed25519 公钥指纹（SHA-256）</small><br/>
        <code style={{ overflowWrap: 'anywhere', userSelect: 'all' }}>{host.fingerprint}</code></div>}
    </>}
    <div class="row wrap">
      {host?.running ? (seconds > 0 || host.pending_challenge_id) &&
        <button type="button" disabled={busy} onClick={() => void update('code')}>刷新配对码</button>
        : <button type="button" class="primary" disabled={busy || !host} onClick={() => void update('enable')}>允许配对并生成配对码</button>}
      {host && (host.running || host.enabled) &&
        <button type="button" disabled={busy} onClick={() => void update('disable')}>关闭配对监听</button>}
    </div>
  </div>;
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
  const localSetup = useStore(state => state.mesh?.local_setup === true) && !demo;
  const tabId = useId();
  const [discovery, setDiscovery] = useState<Discovery>();
  const [scan, setScan] = useState(0);
  const [scanning, setScanning] = useState(false);
  const [error, setError] = useState('');
  const [paired, setPaired] = useState('');
  const [target, setTarget] = useState<PairTarget>();
  const [revoke, setRevoke] = useState<{ id: string; name: string }>();
  const [revoking, setRevoking] = useState(false);
  const [revokeError, setRevokeError] = useState('');
  const [hostTab, setHostTab] = useState(false);
  const [hostWorking, setHostWorking] = useState(false);
  const [lanIp, setLanIp] = useState('');
  const [lanPort, setLanPort] = useState('18090');

  useEffect(() => {
    if (!ready || demo || hostTab) return;
    const abort = new AbortController();
    setError(''); setScanning(true);
    void discoverMesh(abort.signal).then(result => { if (!abort.signal.aborted) setDiscovery(result); })
      .catch(err => { if (!abort.signal.aborted) setError(errorText(err)); })
      .finally(() => { if (!abort.signal.aborted) setScanning(false); });
    return () => abort.abort();
  }, [scan, ready, demo, hostTab]);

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
    return <PairDialog key={target.key} peer={target} localSetup={localSetup} close={() => setTarget(undefined)} success={receipt => {
      setPaired(target.key); setTarget(undefined); close();
      onNotice(receipt.host_confirmed === false ? '本机已保存双向配对，但未收到被控端的最终确认回执。'
        : receipt.mutual ? '已完成双向配对，两台电脑现已互相连接。' : '已完成单向配对。');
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

  return <Modal title="节点发现与配对" close={close} busy={hostWorking}>
    <div class="stack">
      {localSetup && <div class="pair-tabs" role="tablist" aria-label="配对方向" onKeyDown={event => {
        if (hostWorking || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        const next = event.key === 'Home' ? false : event.key === 'End' ? true : !hostTab;
        setHostTab(next);
        document.getElementById(tabId + (next ? '-host' : '-join'))?.focus();
      }}>
        {[false, true].map(host => <button key={String(host)} type="button" role="tab" disabled={hostWorking}
          id={tabId + (host ? '-host' : '-join')} aria-controls={tabId + '-panel'} tabIndex={hostTab === host ? 0 : -1}
          aria-selected={hostTab === host} onClick={() => setHostTab(host)}>
          {host ? '被连接 · 生成配对码' : '连接设备 · 输入配对码'}
        </button>)}
      </div>}
      <div class="stack" id={tabId + '-panel'} role={localSetup ? 'tabpanel' : undefined}
        aria-labelledby={localSetup ? tabId + (hostTab ? '-host' : '-join') : undefined}>
      {hostTab && localSetup ? <HostNodePanel setWorking={setHostWorking} close={close}/> : <>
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
        setTarget({ key: `${ip}/${port}`, id: null, name: ip, ip, port, online: true, paired: false });
      }}>
        <small>可填写对端 Tailscale IP；局域网地址仅在网关已授权时可用。</small>
        <div class="row wrap">
          <input type="text" placeholder="对端 IP，如 100.64.0.2" value={lanIp} onInput={e => setLanIp(e.currentTarget.value)} style={{ flex: 1, minWidth: '140px' }}/>
          <input type="number" min={1024} max={65535} value={lanPort} onInput={e => setLanPort(e.currentTarget.value)} style={{ width: '90px' }} aria-label="端口"/>
          <button type="submit" disabled={!lanIp.trim()}>按地址配对</button>
        </div>
      </form>
      {localSetup && onOpenColab && <div class="peer-row row spread wrap">
        <div><strong>Colab / 临时云 GPU 算力</strong><br/><small>5 分钟短码 + 3 行 Python 出站连接 · 零公网开端口</small></div>
        <button type="button" class="primary" onClick={onOpenColab}>生成接入短码</button>
      </div>}
      </>}
      </div>
    </div>
  </Modal>;
}
