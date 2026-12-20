"""Git worktree operations. No adapter or transport dependencies."""

from .runner import GitOpError
from .worktree import (create_worktree, delete_worktree, list_worktrees, prune_merged_worktrees,
                       worktree_path, worktree_runtime_env)
from .checkpoint import checkpoint_diff, create_checkpoint, list_checkpoints, restore_checkpoint, snapshot_tree
from .actions import (abort_merge, commit, create_pr, discard, merge, merge_status, merge_target, pr_status, push,
                      stage, undo_discard, unstage)

__all__ = ["GitOpError", "create_worktree", "delete_worktree", "list_worktrees", "worktree_path",
           "prune_merged_worktrees", "worktree_runtime_env",
           "checkpoint_diff", "create_checkpoint", "list_checkpoints", "restore_checkpoint", "snapshot_tree",
           "stage", "unstage", "discard", "undo_discard", "commit", "merge_target", "merge", "abort_merge",
           "merge_status", "push", "pr_status", "create_pr"]
