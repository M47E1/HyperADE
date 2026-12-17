"""Managed Git worktrees, hidden checkpoints and controlled Git writes."""

from .actions import (DISCARD_THREAD, abort_merge, action_path_allowed, commit_changes, create_pr, discard_paths, main_worktree,
                      merge_worktree, pr_status, push_branch, stage_paths, undo_discard, unstage_paths)
from .checkpoint import (checkpoint_diff, cleanup_thread_checkpoints, create_checkpoint,
                         list_checkpoints, restore_checkpoint, snapshot_tree)
from .runner import GitOpError
from .worktree import Worktrees, task_id

__all__ = ["GitOpError", "Worktrees", "task_id", "checkpoint_diff", "cleanup_thread_checkpoints",
           "create_checkpoint", "list_checkpoints", "restore_checkpoint", "snapshot_tree",
           "DISCARD_THREAD", "stage_paths", "unstage_paths", "discard_paths", "undo_discard", "commit_changes",
           "merge_worktree", "abort_merge", "main_worktree", "push_branch", "pr_status", "create_pr", "action_path_allowed"]
