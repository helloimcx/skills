import sqlite3
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codeloop.cp.worktrees import worktree_owners as _worktree_owners


class WorktreeOwnersTests(unittest.TestCase):
    def test_returns_bound_owners_and_lease_evidence_for_exact_path(self):
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE executions(id TEXT,worker TEXT,state TEXT,expires_at REAL,
              token INTEGER,worktree TEXT,branch TEXT,created_at REAL);
            INSERT INTO executions VALUES('one','host/handler','RUNNING',9999999999,1,'/wt/a','fix/a',1);
            INSERT INTO executions VALUES('two','other/handler','CANCELLED',1,2,'/wt/a','fix/b',2);
            INSERT INTO executions VALUES('three','host/handler','RUNNING',9999999999,3,'/wt/ab','fix/c',3);
        """)
        service = SimpleNamespace(store=SimpleNamespace(db=db))
        owners = _worktree_owners(service.store, '/wt/a')
        self.assertEqual({r['id'] for r in owners}, {'one', 'two'})
        self.assertEqual({r['id']: r['lease_active'] for r in owners},
                         {'one': True, 'two': False})
        self.assertNotIn('token', owners[0])
        with self.assertRaises(ValueError):
            _worktree_owners(service.store, '')

    def test_inspection_preserves_unknown_dirty_and_active_paths(self):
        import subprocess
        import tempfile
        from codeloop.cp.worktrees import inspect_worktree
        from codeloop.cp.runtime import git
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'repo'
            root.mkdir()
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            subprocess.run(['git', '-C', str(root), '-c', 'user.name=Test',
                            '-c', 'user.email=test@example.com', 'commit',
                            '--allow-empty', '-qm', 'initial'], check=True)
            wt = Path(tmp) / 'issue-48-test'
            subprocess.run(['git', '-C', str(root), 'worktree', 'add',
                            '--detach', str(wt), 'HEAD'], check=True,
                           capture_output=True)
            owner = {'id': 'e', 'worker': 'host/handler', 'lease_active': True, 'state': 'RUNNING'}
            self.assertEqual('active', inspect_worktree(root, wt, [owner], 'host/handler', git)['state'])
            owner['lease_active'] = False
            owner['state'] = 'CANCELLED'
            self.assertEqual('clean_residual', inspect_worktree(root, wt, [owner], 'host/handler', git)['state'])
            self.assertEqual('unknown', inspect_worktree(root, wt, [owner], 'other/handler', git)['state'])
            (wt / 'local').write_text('uncommitted')
            self.assertEqual('dirty', inspect_worktree(root, wt, [owner], 'host/handler', git)['state'])
            alias = Path(tmp) / 'alias'
            alias.symlink_to(wt, target_is_directory=True)
            self.assertEqual('unknown', inspect_worktree(root, alias, [owner], 'host/handler', git)['state'])
            self.assertTrue((wt / 'local').exists())
