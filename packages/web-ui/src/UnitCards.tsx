
import { useLayoutEffect, useRef, useState } from './kit';
import { readAgent, errorText } from './api';
import { Card } from './Effects';
import { ArrowUpRight, ScanLine } from './IconsExtra';
import { cardId, openCommander } from './topologyData';
import type { TopologyNode } from './topologyData';
import { agentDisplay, spriteFamily } from './types';
import type { CSSProperties } from './kit';
import type { AgentTarget, MeshAdapter } from './types';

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
      const health = await readAgent(target, task.signal);
      if (active.current === task && !task.signal.aborted)
        setResult(health.online === true ? '代理在线' : health.online === false ? '代理离线' : '状态未报告');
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
const roleHint: Record<string, string> = {
  codex: 'OpenAI · 代码执行终端',
  'agy-acp': 'Antigravity · 多端指挥席',
  'claude-code': 'Claude Code · 协作代理',
  dsh: 'DeepSeek · 推理代理',
};
export function AgentCard({ node, agent, active, simulated, demo, code, capped }: {
  node: TopologyNode; agent: MeshAdapter; active: boolean; simulated: boolean; demo: boolean; code: string; capped?: boolean;
}) {
  const target = { node: node.id, adapter: agent.id };
  const offline = node.online === false || agent.online === false;
  const running = active && !offline;
  const state = offline ? '离线' : running ? (simulated ? '演示运行' : '工作中')
    : demo || (node.online === true && agent.online === true) ? '待命' : '状态未知';
  const features = [agent.capabilities?.models && '模型', agent.capabilities?.approvals && '审批', agent.capabilities?.media && '附件'].filter(Boolean);
  return <div class={capped ? 'unit-cap' : undefined} style={capped ? { display: 'contents' } : undefined}>
    <Card id={cardId(node, agent)} family={agent.id} title={agentDisplay(agent.id, agent.display_name)} code={code}
      sub={features.join(' · ') || roleHint[agent.id] || node.name} active={running} status={state} onOpen={() => openCommander(target)}>
      {running && <div class="agent-brief"><i/><span>{simulated ? 'SIM // 跨机协同演示' : 'ACTIVE // 已观测运行'}</span></div>}
      <div class="chips"><ProbeButton target={target}/>
        {running && <button type="button" class="chip chip-cmd" onClick={() => openCommander(target)}><ArrowUpRight size={12}/>直达总指挥</button>}</div>
    </Card>
  </div>;
}

export function MicroAgentCard({ node, agent, demo }: { node: TopologyNode; agent: MeshAdapter; demo: boolean }) {
  const target = { node: node.id, adapter: agent.id };
  const offline = node.online === false || agent.online === false;
  const state = offline ? '离线' : demo || (node.online === true && agent.online === true) ? '待命' : '未知';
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
    <div class="micro-ops"><ProbeButton target={target}/></div>
  </article>;
}
