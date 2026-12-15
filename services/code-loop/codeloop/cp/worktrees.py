"""Read-only worktree ownership evidence from the coordinator store."""
import time


def worktree_owners(store, path):
    """Return exact-path binding history, including worker and lease state.

    Paths can coincide on different machines. Callers must compare worker
    identity and Git registration before drawing conclusions about ownership.
    An expired lease does not prove that its process has exited.
    """
    if not isinstance(path, str) or not path or '\x00' in path:
        raise ValueError('INVALID_WORKTREE_PATH')
    rows = store.db.execute(
        'SELECT id,worker,state,expires_at,worktree,branch FROM executions '
        'WHERE worktree=? ORDER BY created_at DESC', (path,)).fetchall()
    now = time.time()
    return [dict(row, lease_active=row['state'] in ('RUNNING', 'VERIFYING')
                 and row['expires_at'] > now) for row in rows]


def inspect_worktree(repo, path, owners, worker, git):
    """Classify without deleting anything. Unknown evidence fails closed."""
    from pathlib import Path
    path = Path(path)
    result = {'path': str(path), 'state': 'unknown', 'owners': owners}
    try:
        if path.is_symlink() or not path.is_dir():
            return dict(result, reason='missing directory or symbolic link')
        target = path.resolve()
        listing = git(repo, 'worktree', 'list', '--porcelain')
        registered = {Path(line[9:]).resolve() for line in listing.splitlines()
                      if line.startswith('worktree ')}
        if target not in registered:
            return dict(result, reason='not registered in this repository')
        common = git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        actual = git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        if Path(common).resolve() != Path(actual).resolve():
            return dict(result, reason='different repository')
        if git(path, 'status', '--porcelain', '--untracked-files=all'):
            return dict(result, state='dirty', reason='uncommitted changes')
        matching = [o for o in owners if o.get('worker') == worker]
        if not matching or len(matching) != len(owners):
            return dict(result, reason='owner unknown or belongs to another worker')
        if any(o.get('lease_active') for o in matching):
            return dict(result, state='active', reason='live control-plane lease')
        terminal = ('SUCCEEDED', 'FAILED', 'BLOCKED', 'CANCELLED')
        if all(o.get('state') in terminal for o in matching):
            return dict(result, state='clean_residual',
                        reason='terminal owner; confirm process exit before manual removal')
        return dict(result, reason='lease expired or execution state uncertain')
    except (OSError, RuntimeError, ValueError) as exc:
        return dict(result, reason='inspection failed: %s' % exc)
