"""A lost CP response can be retried before local quarantine is resolved."""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

for _path in (str(Path(__file__).resolve().parents[1]),
              str(Path(__file__).resolve().parents[1] / 'scripts')):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from codeloop.cp import server
from codeloop.cp.registry import Registry
from codeloop.dash import store as dash_store
from codeloop.worker_task_store import WorkerTaskRunStore
import resolve_worker_task


class ResolveWorkerTaskTests(unittest.TestCase):
    def test_response_lost_after_cp_failed_is_idempotently_retried(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            dashboard_db = root / 'dashboard.sqlite'
            worker_db = dashboard_db.with_name('worker-tasks.sqlite')

            dashboard = dash_store.connect(dashboard_db)
            dashboard.execute(
                'INSERT INTO projects(org_repo,repo_cwd) VALUES (?,?)',
                ('org__repo', str(root)))
            dashboard.commit()
            dashboard.close()

            registry = Registry(str(root / 'registry.sqlite'))
            remote, _ = registry.worker_tasks.enqueue(
                'pr.repair', target_machine_id='machine-1', project='org__repo',
                payload={'number': 42}, source_event_id='pr:42', now=1)
            registry.worker_tasks.mark_dispatched(remote['id'], 'machine-1', now=2)
            task_id = remote['id']

            journal = WorkerTaskRunStore(worker_db)
            journal.begin(task_id, 'pr.repair', project='org__repo', now=1)
            journal.update(task_id, 'RUNNING', execution_id='exec-42',
                           claim_token=17, worktree=str(root / 'repair-wt'), now=2)
            journal.quarantine(task_id, 'supervisor response lost', now=3)
            journal.close()

            class DbHandle:
                def execute(self, sql, args):
                    return type('Cursor', (), {
                        'fetchone': lambda self: {'key': 'repair:42'}})()

                def close(self):
                    pass

            class StoreHandle:
                db = DbHandle()

                def guard(self, execution, token):
                    if (execution, token) != ('exec-42', 17):
                        raise ValueError('stale fence')
                    return {'item_id': 'item-42'}

            class ProjectService:
                store = StoreHandle()

                def abandon(self, execution, token):
                    self.last_abandon = (execution, token)

            class Coordinator:
                def __init__(self):
                    self.project = ProjectService()

                def service_for(self, project):
                    self.asserted_project = project
                    return self.project

            coordinator = Coordinator()

            class Client:
                lost_response = True
                calls = 0

                def call(self, method, path, body):
                    self.calls += 1
                    result = server._invoke_worker_task_report(
                        registry, body, {'id': 'machine-1', 'name': 'worker-1'},
                        now=10 + self.calls, coordinator=coordinator)
                    if result.get('task_event_id') is not None:
                        server._release_worker_task_claim(
                            coordinator, result, body['execution_id'], body['token'])
                    if self.lost_response:
                        self.lost_response = False
                        raise OSError('CP committed report but response was lost')
                    return result

            client = Client()

            class WorkerService:
                def __init__(self, cfg):
                    self.client = client

            args = ['--task', task_id, '--evidence', 'process tree inspected',
                    '--confirm-process-tree-stopped', '--db', str(dashboard_db)]
            try:
                with patch.object(resolve_worker_task, 'load_global_worker_config',
                                  return_value={'server': 'local'}), \
                        patch.object(resolve_worker_task, 'WorkerService', WorkerService):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        first_result = resolve_worker_task.main(args)
                    self.assertEqual(2, first_result, output.getvalue())
                    self.assertEqual(1, client.calls)

                    journal = WorkerTaskRunStore(worker_db)
                    self.assertEqual('QUARANTINED', journal.get(task_id)['state'])
                    journal.close()
                    self.assertEqual(
                        ('FAILED', 'exec-42', 17,
                         'OPERATOR_RESOLVED_AFTER_PROCESS_TREE_CHECK: process tree inspected'),
                        tuple(registry.worker_tasks.get(remote['id'])[key] for key in
                              ('state', 'execution_id', 'claim_token', 'fail_reason')),
                        output.getvalue())

                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        result = resolve_worker_task.main(args)
                    self.assertEqual(0, result, output.getvalue())

                journal = WorkerTaskRunStore(worker_db)
                self.assertEqual('FAILED', journal.get(task_id)['state'])
                self.assertEqual(2, client.calls)
                self.assertEqual('FAILED', registry.worker_tasks.get(remote['id'])['state'])
                self.assertEqual(17, registry.worker_tasks.get(remote['id'])['claim_token'])
            finally:
                registry.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
