"""Worker-local command journal prevents duplicate runtime invocations."""
import sys
import tempfile
import unittest
from pathlib import Path

for _p in (str(Path(__file__).resolve().parents[1]),
           str(Path(__file__).resolve().parents[1] / 'scripts')):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from codeloop.worker_task_store import WorkerTaskRunStore


class WorkerTaskRunStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = WorkerTaskRunStore(Path(self.tmp.name) / 'worker-tasks.sqlite')

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_begin_is_idempotent_and_terminal_result_is_durable(self):
        first, created = self.store.begin('command-1', 'pr.repair', 'org__repo', now=10)
        self.assertTrue(created)
        again, created = self.store.begin('command-1', 'pr.repair', 'org__repo', now=11)
        self.assertFalse(created)
        self.assertEqual(first['command_id'], again['command_id'])
        self.store.update('command-1', 'RUNNING', session_id='session-1', now=12)
        done = self.store.update('command-1', 'SUCCEEDED',
                                 result={'summary': 'done'}, now=13)
        self.assertEqual('SUCCEEDED', done['state'])
        self.assertEqual({'summary': 'done'}, done['result'])
        replay, created = self.store.begin('command-1', 'pr.repair', 'org__repo', now=14)
        self.assertFalse(created)
        self.assertEqual('SUCCEEDED', replay['state'])

    def test_failure_is_terminal_and_cannot_be_overwritten(self):
        self.store.begin('command-2', 'worker.project_diagnose', 'org__repo', now=10)
        failed = self.store.update('command-2', 'FAILED', fail_reason='runtime missing', now=11)
        self.assertEqual('FAILED', failed['state'])
        self.assertIsNone(self.store.update('command-2', 'SUCCEEDED', result={}, now=12))

    def test_failed_claim_fence_is_persisted_for_duplicate_terminal_report(self):
        self.store.begin('command-3', 'pr.repair', 'org__repo', now=10)
        failed = self.store.update('command-3', 'FAILED', execution_id='exec-3',
                                   claim_token=17, fail_reason='runtime missing', now=11)
        replay, created = self.store.begin('command-3', 'pr.repair', 'org__repo', now=12)
        self.assertFalse(created)
        self.assertEqual(('exec-3', 17),
                         (replay['execution_id'], replay['claim_token']))

    def test_running_runtime_process_identity_is_durable_for_restart_recovery(self):
        self.store.begin('command-4', 'worker.project_diagnose', 'org__repo', now=10)
        running = self.store.update('command-4', 'RUNNING', runtime_pid=1234,
                                    log_path='/tmp/task.log', now=11)
        self.assertEqual((1234, '/tmp/task.log'),
                         (running['runtime_pid'], running['log_path']))

    def test_quarantined_run_remains_active_and_cannot_be_overwritten(self):
        self.store.begin('command-5', 'pr.repair', 'org__repo', now=10)
        self.store.update('command-5', 'RUNNING', execution_id='exec-5',
                          claim_token=5, runtime_pid=1234,
                          worktree='/tmp/worktree', now=11)

        quarantined = self.store.quarantine(
            'command-5', 'runtime exited; descendants are unproven', now=12)

        self.assertEqual('QUARANTINED', quarantined['state'])
        self.assertEqual([quarantined], self.store.active_runs())
        self.assertIsNone(self.store.update('command-5', 'FAILED', now=13))

    def test_quarantine_requires_explicit_operator_evidence_to_resolve(self):
        self.store.begin('command-6', 'pr.repair', 'org__repo', now=10)
        self.store.update('command-6', 'RUNNING', execution_id='exec-6',
                          claim_token=6, now=11)
        self.store.quarantine('command-6', 'descendant state unknown', now=12)

        with self.assertRaisesRegex(ValueError, 'EVIDENCE_REQUIRED'):
            self.store.resolve_quarantine('command-6', '  ', now=13)
        resolved = self.store.resolve_quarantine(
            'command-6', 'host process inventory checked; no writers remain', now=14)

        self.assertEqual('FAILED', resolved['state'])
        self.assertIn('OPERATOR_RESOLVED_AFTER_PROCESS_TREE_CHECK',
                      resolved['fail_reason'])


if __name__ == '__main__':
    unittest.main()
