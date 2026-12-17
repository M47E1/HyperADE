
import { lazy, Suspense } from 'preact/compat';
import { useLayoutEffect, useRef, useState } from './kit';
import { errorText } from './api';
import { Card } from './Effects';
import { ArrowUpRight, ScanLine } from './IconsExtra';
import { cardId, openCommander } from './topologyData';
import type { TopologyNode } from './topologyData';
import { agentDisplay, probeLabel, spriteFamily } from './types';
import type { CSSProperties } from './kit';
import type { AgentTarget, MeshAdapter } from './types';
import { agentDescription } from './agentDescription';
import { useStore } from './state';

const InlineDescription = lazy(() => import('./views/InlineDescription'));

export function ProbeButton({ target }: { target: AgentTarget }) {
  // Each node/adapter pair owns its result and request lifetime, including in popovers.
  return <AgentProbe key={JSON.stringify([target.node, target.adapter])} target={target}/>;
}

function AgentProbe({ target }: { target: AgentTarget }) {
  const active = useRef<AbortController>();
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState('');
  useLayoutEffect(() => () => {
    const task = active.current;
    active.current = undefined;
    task?.abort();
  }, []);
  async function probe() {
    if (active.current) return;
    const task = active.current = new AbortController();
    setBusy(true); setResult('');
    try {
      const health = await (await import('./views/setupApi')).probeAgent(target, task.signal);
      if (active.current === task && !task.signal.aborted)
        setResult(health.probe_status === 'ready' ? `已连通 · ${health.latency_ms}ms` :
          health.probe_status === 'error' ? health.message : probeLabel[health.probe_status]);
    } catch (error) {
      if (active.current === task && !task.signal.aborted && !(error instanceof DOMException && error.name === 'AbortError'))
        setResult(errorText(error));
    } finally {
      if (active.current === task) {
        active.current = undefined;
        setBusy(false);
      }
    }
  }
  return <><button type="button" class="chip" onClick={() => void probe()} disabled={busy}><ScanLine size={12}/>{busy ? '检测中…' : '实测'}</button>
    {result && <small role="status">{result}</small>}</>;
}
export function AgentCard({ node, agent, active, simulated, demo, code }: {
  node: TopologyNode; agent: MeshAdapter; active: boolean; simulated: boolean; demo: boolean; code: string;
}) {
  const target = { node: node.id, adapter: agent.id };
  const descriptions = useStore(state => state.theme.agent_descriptions);
  const [editing, setEditing] = useState(false);
  const offline = node.online === false || agent.online === false;
  const running = active && !offline;
  const state = node.online === false ? '离线' : demo ? (simulated && running ? '演示运行' : '待命')
    : running && agent.probe_status === 'ready' ? '工作中' : probeLabel[agent.probe_status ?? 'unverified'];
  const features = [agent.capabilities?.models && '模型', agent.capabilities?.approvals && '审批', agent.capabilities?.media && '附件']
    .filter((feature): feature is string => typeof feature === 'string');
  const sub = agentDescription(descriptions, node.id, agent.id, features, node.name);
  return <Card id={cardId(node, agent)} family={agent.id} title={agentDisplay(agent.id, agent.display_name)} code={code}
    sub={sub} active={running} status={state} onOpen={() => openCommander(target)}
    extra={!demo && <button type="button" class="chip" title="编辑描述" aria-label="编辑描述" disabled={editing} onClick={() => setEditing(true)}>✎</button>}
    subEditor={!demo && editing ? <Suspense fallback={<p>{sub}</p>}>
      <InlineDescription descKey={node.id + ':' + agent.id} fallback={sub} close={() => setEditing(false)}/>
    </Suspense> : undefined}>
    {running && <div class="agent-brief"><i/><span>{simulated ? 'SIM // 跨机协同演示' : 'ACTIVE // 已观测运行'}</span></div>}
    <div class="chips">{!demo && <ProbeButton target={target}/>}
      {running && <button type="button" class="chip chip-cmd" onClick={() => openCommander(target)}><ArrowUpRight size={12}/>直达总指挥</button>}</div>
  </Card>;
}

export function MicroAgentCard({ node, agent, demo, active }: { node: TopologyNode; agent: MeshAdapter; demo: boolean; active?: boolean }) {
  const target = { node: node.id, adapter: agent.id };
  const offline = node.online === false || agent.online === false;
  const state = node.online === false ? '离线' : demo ? '待命'
    : active && agent.probe_status === 'ready' ? '工作中' : probeLabel[agent.probe_status ?? 'unverified'];
  const name = agentDisplay(agent.id, agent.display_name);
  const [, color] = spriteFamily(agent.id);
  return <article class="micro-card" data-node={cardId(node, agent)} style={{ '--unit': color } as CSSProperties} onClick={e => {
    if ((e.target as Element).closest('button,a')) return;
    openCommander(target);
  }}>
    <div class="micro-copy">
      <strong><i class={'micro-dot' + (offline ? ' off' : '')}/>{name}</strong>
      <small>{state}</small>
    </div>
    {!demo && <div class="micro-ops"><ProbeButton target={target}/></div>}
  </article>;
}
