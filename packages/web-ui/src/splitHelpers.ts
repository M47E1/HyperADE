// Pure helpers for Split View, SSE pane isolation, handoff formatting, and Fan-out settlement.
// Kept free of runtime imports so node --test can execute directly without a DOM or stubs.

export const SPLIT_MOBILE_MAX = 890;
export const SPLIT_TWO_MIN = 1280;
export const SPLIT_THREE_MIN = 1720;
export const HANDOFF_MAX_ITEMS = 64;
export const HANDOFF_MAX_ITEM_CHARS = 4096;
export const HANDOFF_MAX_NEXT_CHARS = 8192;

export interface PaneIdentity {
  nodeId: string;
  adapterId: string;
  threadId: string;
}

export interface PaneEventLike {
  node_id?: string | null;
  adapter_id?: string | null;
  thread_id?: string | null;
}

export interface RaceMeta {
  raceId: string;
  taskId: string;
  parentWorkspaceId: string;
  workspaceId?: string;
  branch: string;
  label?: string;
}

export interface SplitPaneState extends PaneIdentity {
  paneId: string;
  workspaceId: string;
  raceMeta?: RaceMeta;
}

export interface FanoutTarget {
  nodeId: string;
  adapterId: string;
  workspaceId: string;
  label?: string;
}

export interface FanoutFailure {
  index: number;
  target: FanoutTarget;
  reason: string;
}

export interface FanoutSummary<T> {
  succeeded: T[];
  failed: FanoutFailure[];
  allFailed: boolean;
  partial: boolean;
}

export type HandoffStage = 'prepare' | 'apply';

export type HandoffErrorKey =
  | 'handoffErrRepoMismatch'
  | 'handoffErrPrepareMismatch'
  | 'handoffErrPatchMismatch'
  | 'handoffErrSensitive'
  | 'handoffErrTooLarge'
  | 'handoffErrPrepareTooLarge'
  | 'handoffErrTurnRejected'
  | 'handoffErrNotGit'
  | 'handoffErrForbidden';

export function maxSplitColumns(width: number): 1 | 2 | 3 {
  if (!Number.isFinite(width) || width < SPLIT_TWO_MIN) return 1;
  return width >= SPLIT_THREE_MIN ? 3 : 2;
}

export function clampSplitPanes<T>(panes: readonly T[], maxCols: 1 | 2 | 3): T[] {
  return panes.slice(0, maxCols);
}

export function clampExtraPanes<T>(extras: readonly T[], maxCols: 1 | 2 | 3): T[] {
  return extras.slice(0, Math.max(0, maxCols - 1));
}

export function matchesPaneEvent(pane: PaneIdentity, event: PaneEventLike | null | undefined): boolean {
  if (!event || !pane.nodeId || !pane.adapterId || !pane.threadId) return false;
  return event.node_id === pane.nodeId && event.adapter_id === pane.adapterId && event.thread_id === pane.threadId;
}

export function filterPaneEvents<E extends PaneEventLike>(pane: PaneIdentity, events: readonly E[]): E[] {
  return events.filter(event => matchesPaneEvent(pane, event));
}

export function summarizeFanoutResults<T>(
  settled: readonly PromiseSettledResult<T>[],
  targets: readonly FanoutTarget[],
  formatError: (reason: unknown) => string = reason => (reason instanceof Error ? reason.message : String(reason)),
): FanoutSummary<T> {
  const succeeded: T[] = [];
  const failed: FanoutFailure[] = [];
  for (let i = 0; i < settled.length; i++) {
    const entry = settled[i];
    if (entry.status === 'fulfilled') {
      succeeded.push(entry.value);
    } else {
      failed.push({ index: i, target: targets[i], reason: formatError(entry.reason) });
    }
  }
  return {
    succeeded,
    failed,
    allFailed: settled.length > 0 && succeeded.length === 0,
    partial: succeeded.length > 0 && failed.length > 0,
  };
}

export function makeRaceTaskId(raceId: string, index: number): string {
  const clean = raceId.toLowerCase().replace(/[^a-z0-9_-]/g, '').slice(0, 32) || 'run';
  return `race-${clean}-${index + 1}`;
}

export function sliceCodePoints(text: string, max: number): string {
  return text.length <= max ? text : [...text].slice(0, max).join('');
}

export function parseHandoffLines(text: string): string[] {
  return text
    .split(/\r?\n/)
    .map(line => line.trim())
    .filter(Boolean)
    .slice(0, HANDOFF_MAX_ITEMS)
    .map(line => sliceCodePoints(line, HANDOFF_MAX_ITEM_CHARS));
}

export function handoffErrorKey(status: number, code: unknown, stage: HandoffStage = 'apply'): HandoffErrorKey | undefined {
  if (code === 'patch_too_large' || code === 'git_output_limit') return 'handoffErrTooLarge';
  if (status === 413 || code === 'payload_too_large') {
    return stage === 'prepare' ? 'handoffErrPrepareTooLarge' : 'handoffErrTooLarge';
  }
  if (code === 'sensitive_patch_file') return 'handoffErrSensitive';
  if (code === 'not_git_repository') return 'handoffErrNotGit';
  if (status === 403 && code === 'forbidden') return 'handoffErrForbidden';
  if (status === 409) {
    if (code === 'repo_ref_mismatch') return stage === 'prepare' ? 'handoffErrPrepareMismatch' : 'handoffErrRepoMismatch';
    if (code === 'patch_sha256_mismatch') return 'handoffErrPatchMismatch';
    if (code === 'turn_rejected') return 'handoffErrTurnRejected';
  }
  return undefined;
}

export function formatPatchSummary(sha256: string | null | undefined, bytes: number): { shortHash: string; sizeLabel: string } | null {
  if (!sha256 || !Number.isFinite(bytes) || bytes <= 0) return null;
  const sizeLabel = bytes >= 2 ** 20 ? `${(bytes / 2 ** 20).toFixed(1)} MiB`
    : bytes >= 1024 ? `${(bytes / 1024).toFixed(1)} KiB` : `${bytes} B`;
  return { shortHash: sha256.slice(0, 12), sizeLabel };
}

export function eligibleHostNodes<T extends {
  id: string;
  kind?: string;
  transport?: string;
  ephemeral?: unknown;
  online?: boolean;
  adapters: readonly unknown[];
}>(nodes: readonly T[], selfId?: string): T[] {
  return nodes.filter(node =>
    (!node.kind || node.kind === 'host') &&
    node.transport !== 'reverse_tunnel' &&
    !node.ephemeral &&
    node.adapters.length > 0 &&
    node.online !== false &&
    (node.online === true || node.transport === 'loopback' || (Boolean(selfId) && node.id === selfId)),
  );
}

export function resolveRedirectThread(
  target: { node: string; adapter: string },
  threadId: string,
  lookup: (node: string, adapter: string, id: string) => string | undefined,
): string {
  let current = threadId;
  const seen = new Set<string>();
  while (current && !seen.has(current)) {
    seen.add(current);
    const next = lookup(target.node, target.adapter, current);
    if (!next || next === current) break;
    current = next;
  }
  return current;
}

// GitDiffModal keys a session by [node, adapter, workspace, thread, checkpoint].
// Preserve session identity (including in-flight callbacks), and leave both sides of a collision intact.
export function migrateDiffSessions<T>(
  reviews: Map<string, T>, target: { node: string; adapter: string }, fromThread: string, toThread: string,
) {
  if (!fromThread || !toThread || fromThread === toThread) return reviews;
  let next = reviews;
  for (const [key, session] of reviews) {
    let parts: unknown;
    try { parts = JSON.parse(key); } catch { continue; }
    if (!Array.isArray(parts) || parts.length !== 5 ||
      parts[0] !== target.node || parts[1] !== target.adapter || parts[3] !== fromThread) continue;
    parts[3] = toThread;
    const destination = JSON.stringify(parts);
    if (next.has(destination)) continue;
    if (next === reviews) next = new Map(reviews);
    next.delete(key);
    next.set(destination, session);
  }
  return next;
}

export function isSplitDiffValid(
  diff: { paneId: string; epoch: number; nodeId: string; adapterId: string; threadId: string; workspaceId: string } | undefined,
  visibleExtras: readonly SplitPaneState[],
  epoch: number,
  resolvedWorkspaceId?: string,
): boolean {
  if (!diff || diff.epoch !== epoch || !diff.workspaceId) return false;
  const source = visibleExtras.find(p => p.paneId === diff.paneId);
  if (!source) return false;
  if (source.nodeId !== diff.nodeId || source.adapterId !== diff.adapterId || source.threadId !== diff.threadId) return false;
  if (resolvedWorkspaceId !== undefined) return resolvedWorkspaceId === diff.workspaceId;
  if (source.workspaceId && source.workspaceId !== diff.workspaceId) return false;
  return true;
}
