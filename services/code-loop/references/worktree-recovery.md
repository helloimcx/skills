# Worktree recovery

Each prepared review or repair uses a path derived from its execution ID.
Temporary repair branches are created with `git worktree add -b` so an
existing branch is never reset. Preparation tries at most three candidate
paths. Existing directories, symlinks and Git registrations are preserved.
A successful creation is recorded in the worker's
`state_dir/worktree-events.jsonl`. Bind and execution transitions are also
recorded by the control plane. Normal completion and failed preparation
remove only the newly created worktree using Git without force. A failed
removal is recorded locally for inspection.

After a crash or restart, inspect the exact absolute path on its worker.

```bash
python services/code-loop/scripts/control_plane.py worktree-inspect \
  --worktree /absolute/path/to/worktree --worker 'host/handler'
git worktree list --porcelain
git -C /absolute/path/to/worktree status --short --untracked-files=all
```

The worker identity must match the control-plane record. The inspection
reports active leases, dirty worktrees, clean residuals with terminal owners,
and unknown paths. An expired lease alone does not establish process exit.
A path created before binding can have no owner in the control plane. Consult
the local lifecycle log and the worker's process logs in that case.

For an active owner, leave the worktree in place and inspect its execution.
For dirty, unknown, external or symlink paths, preserve the contents and
investigate ownership manually. For a clean residual, confirm that the owning
process has exited and that no new execution uses the path, then remove it
with `git worktree remove /absolute/path/to/worktree`. Git may refuse removal
if changes appeared since inspection. Do not force removal. Keep the
inspection output and removal result with the incident record. A subsequent
claim uses its own path.
