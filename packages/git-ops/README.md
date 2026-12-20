# HyperADE Git Ops

Python 3.10+ standard library and a local Git CLI with `worktree list --porcelain -z`.
This package owns worktree writes. Include the read-only `git-diff` package on the
import path: checkpoints and diffs share `hyperade_git_diff.provenance`.

```python
from hyperade_git_ops import create_worktree, delete_worktree, list_worktrees

task = create_worktree(repo, data_dir, "fix-42", base_ref="HEAD")
trees = list_worktrees(repo, data_dir)
delete_worktree(repo, data_dir, task["task_id"], delete_branch=True)
```

Use a registered Git root and a private node data directory. A task ID matches
`[a-z0-9][a-z0-9_-]{0,47}` or is generated when omitted. The branch is
`hyperade/<task-id>`; the directory is `<data-dir>/worktrees/<repo-hash>/<task-id>`.
The hash identifies the primary checkout even when called from a linked checkout.
Use `worktree_path(repo, data_dir, task_id)` to plan a registration without writing.
Writes check the Git directories and destination against protected CLI homes.
Checkout runs only after disabling filters in the new branch's own Git context.
List entries report `path`, `branch`, `head`, `task_id`, `is_hyperade`, `dirty`,
`dirty_count`, and `ahead`/`behind` relative to the primary checkout's HEAD. A failed
probe or invalid baseline leaves that entry unmanaged with unknown (`null`) status.

An optional UTF-8 `.worktreeinclude` in the source checkout lists one literal relative
file per line, using `/`. Blank lines and comments starting with `#` are ignored.
No globs, directory walks, indirect sources, overwrites, parent traversal, Git/SSH metadata,
CLI identity or SQLite files. Only set `allow_env_include=True` to opt into `.env*` copies.
The list is limited to 64 KiB and copies to 16 MiB total. The result reports
`copied_files` and `skipped_files`. A sibling `.<task-id>.json` stores SHA-256
digests for copies and `null` for missing sources. Later creation, modification or
removal counts as dirty even for ignored files. The baseline is published atomically.

`@link node_modules` or `@link packages/web-ui/node_modules` shares a plain directory
from the primary checkout via a Windows junction or POSIX symlink. Edits affect the
source. Successful links take precedence over overlapping file copies. Check
`linked_dirs` and `skipped_links`. Removal preflights all links before detaching
any; a Git lock blocks deletion even with `force=True`.

New baselines store `files`, `linked_dirs` and a node-wide `slot_id` (1–64).
Unreadable or invalid baselines block allocation. `worktree_runtime_env(path, data_dir)`
returns `HYPERADE_WORKTREE_ID`, `HYPERADE_WORKTREE_SLOT` and `HYPERADE_PORT_BASE`
(`19000 + 10 * slot_id`) as key/value pairs, or `()` for flat v1 baselines and
unmanaged paths.

Both deletion and initialization rollback run `git status --porcelain` before
removal and refuse local changes. Rollback includes ignored files in the check.
Before checkout completes, force removal requires a clean status or only
staged deletions with an empty index confirmed by `git ls-files -z --`.
After checkout, rollback checks the index and never uses `--force`. Immediately
before unlinking each copy, it verifies that the path is still untracked or
ignored and its hash is unchanged. After removing the copies, rollback rechecks
the entire worktree (including ignored files) and index immediately before
`git worktree remove`. Only successful removal permits deleting the branch
if it still points to the initial commit.

If rollback is refused before baseline publication, the checkout and branch
remain without an external baseline. Even `delete_worktree(force=True)` will
refuse removal; inspect and clean up the checkout manually.

`delete_worktree` defaults to `force=False` and requires an actual boolean.
Only the authenticated local desktop owner on the primary loopback Hub may
explicitly request `force=True` (`force=1` over HTTP). The caller must enforce
this authorization. It overrides dirty refusal only, never the identity, status,
index or baseline checks.

## Agent API

Append to `/api/nodes/{node}/agents/{adapter}` (Hub) or
`/node/v1/agents/{adapter}` (authenticated Node):

- `GET /worktrees?workspace_id=...` returns the list.
- `POST /worktrees` with `workspace_id` and optional `task_id`, `base_ref`,
  `allow_env_include` returns 201 with task details and the newly registered
  `workspace` and `workspace_id`. The node checks registry capacity before Git writes.
- Node: `POST /worktrees/prune` with `workspace_id` and optional `target_ref` calls
  `prune_merged_worktrees(repo, data_dir, target_ref="HEAD")`. Only clean, unlocked,
  managed checkouts merged into the target are removed. Inspect `pruned` and
  `skipped`; if `branch -d` refuses, the checkout is gone but the branch remains.
- `DELETE /worktrees/{task_id}?workspace_id=...&force=0&delete_branch=0` removes
  only a managed linked checkout. A dirty checkout returns 409
  `dirty_worktree` with at most 50 `dirty_paths` by default. Branch deletion
  uses Git's merged-only `branch -d`; check `branch_deleted` in the result.
  Removal clears the node's registrations for the checkout across adapters.

Demo mode never writes worktrees. Nodes without this package return 503
`git_ops_unavailable`. Python callers receive `GitOpError` with `status`, `code`,
`message` and `details`; raw Git diagnostics are not sent to clients.
