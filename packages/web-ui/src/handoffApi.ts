import { ApiError, errorText, post } from './api';
import { t } from './i18n';
import {
  clampExtraPanes, clampSplitPanes, eligibleHostNodes, filterPaneEvents, formatPatchSummary,
  HANDOFF_MAX_ITEM_CHARS, HANDOFF_MAX_ITEMS, HANDOFF_MAX_NEXT_CHARS, handoffErrorKey,
  makeRaceTaskId, matchesPaneEvent, maxSplitColumns, parseHandoffLines, sliceCodePoints,
  SPLIT_MOBILE_MAX, SPLIT_THREE_MIN, SPLIT_TWO_MIN, summarizeFanoutResults,
} from './splitHelpers';

export {
  clampExtraPanes, clampSplitPanes, eligibleHostNodes, filterPaneEvents, formatPatchSummary,
  HANDOFF_MAX_ITEM_CHARS, HANDOFF_MAX_ITEMS, HANDOFF_MAX_NEXT_CHARS, handoffErrorKey,
  makeRaceTaskId, matchesPaneEvent, maxSplitColumns, parseHandoffLines, sliceCodePoints,
  SPLIT_MOBILE_MAX, SPLIT_THREE_MIN, SPLIT_TWO_MIN, summarizeFanoutResults,
};
export type {
  FanoutFailure, FanoutSummary, FanoutTarget, HandoffErrorKey, HandoffStage, PaneEventLike, PaneIdentity,
  RaceMeta, SplitPaneState,
} from './splitHelpers';

export interface HandoffRepoRef {
  remote: string;
  branch: string;
  base_commit: string;
}

export interface HandoffRecord {
  schema_version: 1;
  handoff_id: string;
  created_at: string;
  repo_ref: HandoffRepoRef;
  patch_sha256: string | null;
  patch_bytes: number;
  done_items: string[];
  next_step: string;
  open_questions: string[];
  constraints: string[];
  source_summary: { adapter_id: string; turn_count: number };
}

export interface HandoffPrepareRequest {
  node_id: string;
  adapter_id: string;
  thread_id: string;
  done_items: string[];
  next_step: string;
  workspace_id?: string;
  open_questions?: string[];
  constraints?: string[];
  include_patch?: boolean;
}

export interface HandoffPrepareResponse {
  handoff: HandoffRecord;
  patch: string | null;
  warnings: string[];
}

export interface HandoffApplyRequest {
  target_node_id: string;
  adapter_id: string;
  workspace_id: string;
  handoff: HandoffRecord;
  patch?: string | null;
  use_worktree?: boolean;
  allow_base_mismatch?: boolean;
}

export interface HandoffApplyResponse {
  handoff_id: string;
  workspace_id: string;
  thread_id: string;
  warnings: string[];
  worktree_branch?: string;
  turn_id?: string;
}

export interface HandoffSource {
  preferredAdapterId?: string;
  paneId: string;
  nodeId: string;
  adapterId: string;
  threadId: string;
  workspaceId?: string;
  workspaceName?: string;
  title?: string;
}

export function prepareHandoff(req: HandoffPrepareRequest, signal?: AbortSignal) {
  return post<HandoffPrepareResponse>('/api/handoff/prepare', {
    node_id: req.node_id,
    adapter_id: req.adapter_id,
    thread_id: req.thread_id,
    done_items: req.done_items,
    next_step: req.next_step,
    workspace_id: req.workspace_id?.trim() || undefined,
    open_questions: req.open_questions,
    constraints: req.constraints,
    include_patch: req.include_patch,
  }, signal);
}

export function applyHandoff(req: HandoffApplyRequest, signal?: AbortSignal) {
  return post<HandoffApplyResponse>('/api/handoff/apply', {
    target_node_id: req.target_node_id,
    adapter_id: req.adapter_id,
    workspace_id: req.workspace_id,
    handoff: req.handoff,
    patch: req.patch == null ? undefined : req.patch,
    use_worktree: req.use_worktree,
    allow_base_mismatch: req.allow_base_mismatch,
  }, signal);
}

export function handoffErrorMessage(error: unknown, stage: 'prepare' | 'apply' = 'apply'): string {
  if (error instanceof ApiError) {
    const key = handoffErrorKey(error.status, error.code, stage);
    if (key) return t(key);
  }
  return errorText(error);
}
