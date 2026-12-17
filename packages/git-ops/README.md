# Git worktrees

`hyperade_git_ops` is a stdlib-only backend for Git worktree creation, listing and removal.
It is separate from `hyperade_git_diff`. Select a registered local Git workspace by ID;
clients cannot supply a destination. The node checks out the selected commit on
`hyperade/<task-id>` under its data directory, partitioned by the Git common directory.

Agent routes: `GET /worktrees?workspace_id=…`, `POST /worktrees` with `workspace_id`
and optional `task_id`, `base_ref`, `allow_env_include`, and
`DELETE /worktrees/<task-id>?workspace_id=…&force=0&delete_branch=0`.
List divergence is against the branch upstream when configured, otherwise the primary
worktree's HEAD. Unavailable status or divergence is `null`. POST returns the new workspace
ID and the copied and skipped paths. An optional UTF-8 `.worktreeinclude` accepts explicit
relative plain files (no globs or overwrites), with a 64 KiB manifest and 16 MiB total copy
budget. Environment files require explicit opt-in. These rules apply to extra copies,
not files already tracked in the selected commit.

Removal checks status before invoking Git. A dirty worktree returns `409 dirty_worktree`
with at most 50 `dirty_paths`. This includes staged gitlink changes and edits to ignored
files brought in by `.worktreeinclude`. The node keeps a size and SHA-256 baseline outside
the worktree, not copies of the file contents. If that baseline is missing or invalid,
ordinary deletion fails closed. `force=1` is for authenticated local desktop ingress only;
main and unmanaged worktrees are never removable. Branch deletion is a separate opt-in;
check `branch_deleted` on a successful removal. Demo mode does not access real worktrees.

Use trusted local repositories and a node-controlled data directory. This is not a sandbox
against another process that can rewrite Git metadata or race filesystem operations.
After an I/O failure or lost receipt, list before retrying: a Git mutation may already have
completed even when workspace registration or the response failed.
